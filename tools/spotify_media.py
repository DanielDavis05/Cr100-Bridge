"""Spotify as a bridge media source: catalogue expansion and relay audio.

Expansion uses the bridge's read-only Web API client. Relay audio comes from an
isolated librespot helper process (``--audio-worker``) that signs in with the
streaming authorization already used for Connect control, and writes one
track's Ogg Vorbis stream to stdout. Credentials travel only over its stdin;
they never appear in argv, logs or errors.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from backends import BackendError
from bridge_queue import MAX_ENTRIES, QueueEntry
from media_sources import AudioInput

URI = re.compile(r'spotify:(track|album|playlist):([A-Za-z0-9]{22})\Z')
TRACK = re.compile(r'spotify:track:[A-Za-z0-9]{22}\Z')
PAGE = 50
_UNOBSERVED = object()
AUDIO_DEVICE_ID = hashlib.sha1(b'cr100-bridge-relay-audio').hexdigest()
IMAGE_HOSTS = frozenset(('i.scdn.co', 'mosaic.scdn.co', 'image-cdn-ak.spotifycdn.com',
                         'image-cdn-fa.spotifycdn.com'))


class CollectionError(BackendError):
    """A safe, actionable error shared by ordinary playback and controller actions."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def playlist_snapshot(fetch, ident):
    value = fetch('/playlists/' + ident, {'fields': 'snapshot_id'}).get('snapshot_id')
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise CollectionError('unverifiable_collection', 'Spotify could not verify this playlist. Reopen it and try again.')
    return value


def collection_items(fetch, kind, ident, *, first_page=None, expected_snapshot=_UNOBSERVED):
    """Read every raw slot, including unavailable tracks, from one finite collection.

    An occurrence action must still match its displayed revision. Ordinary
    playback can retry the entire read if a playlist changes between pages.
    """
    playlist = kind == 'playlist'
    snapshot = playlist_snapshot(fetch, ident) if playlist else None
    if playlist and expected_snapshot is not _UNOBSERVED and expected_snapshot != snapshot:
        raise CollectionError('collection_changed', 'This playlist changed or could not be verified. Reopen it.')
    path = '/%ss/%s/%s' % (kind, ident, 'items' if playlist else 'tracks')
    items, total = [], None
    while total is None or len(items) < total:
        offset = len(items)
        embedded = not offset and first_page is not None
        page = first_page if embedded else fetch(path, {'offset': offset, 'limit': PAGE})
        if not isinstance(page, dict) or not isinstance(page.get('items'), list):
            raise CollectionError('unsupported_collection', 'Spotify returned an unreadable track list.')
        rows, page_total = page['items'], page.get('total')
        if type(page_total) is not int or not 0 <= page_total <= MAX_ENTRIES:
            raise CollectionError('unsupported_collection', 'Choose a complete collection of up to %s tracks.'
                                  % format(MAX_ENTRIES, ','))
        if total is None:
            total = page_total
        # The album object can embed a smaller first page. Subsequent calls
        # explicitly request PAGE slots, independently of playable row count.
        limit = page.get('limit', len(rows) if embedded and rows else PAGE)
        start = page.get('offset', offset)
        if (type(limit) is not int or not 0 < limit <= PAGE or len(rows) > limit
                or type(start) is not int or start != offset or total != page_total
                or len(rows) != min(limit if embedded else PAGE, total - offset)
                or (playlist and page.get('snapshot_id', snapshot) != snapshot)
                or ('next' in page and bool(page['next']) != (offset + len(rows) < total))):
            raise CollectionError('collection_changed', 'This collection changed or is incomplete. Reopen the track list.')
        if playlist:
            items.extend((row.get('item') or row.get('track')) if isinstance(row, dict) else None for row in rows)
        else:
            items.extend(rows)
    if playlist and playlist_snapshot(fetch, ident) != snapshot:
        raise CollectionError('collection_changed', 'This playlist changed while loading. Try again.')
    return items


def _image(images):
    candidates = [i for i in images or () if isinstance(i, dict) and isinstance(i.get('url'), str)]
    candidates.sort(key=lambda i: i.get('width') or 10000)
    for candidate in candidates:
        if re.match(r'https://([a-z0-9.-]+)/', candidate['url']) and \
                candidate['url'].split('/')[2] in IMAGE_HOSTS:
            return candidate['url']
    return ''


def _entry(item, album=None):
    """A QueueEntry for a Web API track object, or None when it cannot be played."""
    if not isinstance(item, dict) or item.get('type', 'track') != 'track' or item.get('is_local'):
        return None
    if item.get('is_playable') is False: return None
    ident = item.get('id')
    if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9]{22}', ident): return None
    title = item.get('name')
    if not isinstance(title, str) or not title: return None
    album = item.get('album') or album or {}
    artists = ', '.join(a['name'] for a in item.get('artists') or ()
                        if isinstance(a, dict) and isinstance(a.get('name'), str))
    duration = item.get('duration_ms')
    return QueueEntry('spotify', 'spotify:track:' + ident, title, artists,
                      album.get('name') if isinstance(album.get('name'), str) else '',
                      _image(album.get('images')),
                      duration / 1000 if isinstance(duration, (int, float)) and duration > 0 else None)


class SpotifySource:
    name = 'spotify'

    def __init__(self, client, connect, *, log=print, python=None, process_factory=None):
        self.client, self.connect, self.log = client, connect, log
        self.python = python or sys.executable
        self.process_factory = process_factory or subprocess.Popen

    def owns(self, uri):
        return isinstance(uri, str) and URI.fullmatch(uri) is not None

    def available(self):
        return self.client is not None

    def audio_available(self):
        """Relay audio needs the streaming sign-in and the librespot package."""
        try:
            return self.connect is not None and self.connect.available()
        except Exception:
            return False

    # --- catalogue -----------------------------------------------------------------
    def _get(self, path, params=None):
        try:
            result = self.client.get(path, params)
        except Exception:
            raise BackendError('Spotify could not load this selection. Try again.') from None
        if not isinstance(result, dict): raise BackendError('Spotify returned an unreadable selection')
        return result

    def expand(self, uri, kind=None):
        match = URI.fullmatch(uri or '')
        if not match: raise BackendError('Unsupported Spotify item')
        what, ident = match.groups()
        if what == 'track':
            entry = _entry(self._get('/tracks/' + ident))
            if entry is None: raise BackendError('This Spotify track cannot be played')
            return [entry]
        album = self._get('/albums/' + ident) if what == 'album' else {}
        try:
            items = collection_items(self._get, what, ident, first_page=album.get('tracks'))
        except CollectionError as error:
            if what != 'playlist' or error.code != 'collection_changed':
                raise
            # Retry once from offset zero, discarding every slot of the old
            # revision. Provider and authorization failures are not retried.
            items = collection_items(self._get, what, ident)
        # Ordinary playback skips local/unavailable tracks. Occurrence actions
        # instead reject them to preserve every displayed index.
        entries = [entry for item in items if (entry := _entry(item, album)) is not None]
        if not entries: raise BackendError('This Spotify selection has no playable tracks')
        return entries

    # --- relay audio --------------------------------------------------------------
    def open_audio(self, entry):
        if not TRACK.fullmatch(entry.ref or ''): raise BackendError('Unsupported Spotify track')
        if not self.audio_available():
            raise BackendError('Spotify relay playback needs the bridge Spotify playback sign-in')
        account, token = self.connect.credentials()
        process = self.process_factory(
            [self.python, str(Path(__file__).resolve()), '--audio-worker'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            close_fds=True)
        try:
            process.stdin.write(json.dumps({'account': account, 'oauth_token': token,
                                            'device_id': AUDIO_DEVICE_ID, 'track': entry.ref}).encode() + b'\n')
            process.stdin.close()
        except (OSError, ValueError):
            AudioInput(process=process).close()
            raise BackendError('Spotify relay audio could not start') from None
        return AudioInput(process=process, format='ogg')


def _audio_worker():
    """Sign in once and write one track's decrypted Ogg Vorbis audio to stdout."""
    import contextlib
    import logging
    import socket
    logging.disable(logging.CRITICAL)
    socket.setdefaulttimeout(15)
    raw = sys.stdin.buffer.readline(65537)
    if len(raw) > 65536: return 2
    request = json.loads(raw)
    if not TRACK.fullmatch(request.get('track') or ''): return 2
    out = os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0)
    sink = open(os.devnull, 'w')
    session = None
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            from librespot.audio.decoders import AudioQuality, VorbisOnlyAudioQuality
            from librespot.core import Session
            from librespot.metadata import TrackId
            from librespot.proto import Authentication_pb2 as Authentication
            configuration = Session.Configuration.Builder().set_store_credentials(False) \
                .set_cache_enabled(False).build()
            builder = Session.Builder(configuration).set_device_id(request['device_id']) \
                .set_device_name('CR100 bridge relay')
            builder.login_credentials = Authentication.LoginCredentials(
                username=request['account'], typ=Authentication.AuthenticationType.AUTHENTICATION_SPOTIFY_TOKEN,
                auth_data=request['oauth_token'].encode())
            session = builder.create()
            if session.username() != request['account']: return 3
            loaded = session.content_feeder().load(TrackId.from_uri(request['track']),
                                                   VorbisOnlyAudioQuality(AudioQuality.VERY_HIGH), False, None)
            stream = loaded.input_stream.stream()
        while True:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                data = stream.read(32768)
            if not data or data == -1: break
            out.write(bytes(data))
        return 0
    except BrokenPipeError:
        return 0
    except Exception:
        return 4
    finally:
        if session is not None:
            with contextlib.suppress(Exception), contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                session.close()
        sink.close()
        with contextlib.suppress(Exception): out.close()


if __name__ == '__main__':
    if sys.argv[1:] == ['--audio-worker']:
        raise SystemExit(_audio_worker())
    raise SystemExit('This module is used by the bridge.')
