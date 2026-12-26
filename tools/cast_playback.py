"""AirPlay 2 cast session coordinator for virtual ZonePlayers.

Bridges per-room AirPlay 2 receivers (cast_airplay.py) and live HTTP WAV/MP3
streams (cast_stream.py) onto both real speakers (Sonos S1 via group coordinator
or Home Assistant Sonos / non-Sonos media players) and the CR100 virtual
ZonePlayer overlay (metadata, cover art, transport controls,
and bidirectional volume sync).
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import json
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit
import uuid

from backends import ArtStore, BackendError, TRACK_URI, didl, hms, parse_hms, track_revision
from bridge_config import room_key
from cast_airplay import (
    DEFAULT_BASE_PORT,
    DEFAULT_UDP_BASE,
    AirPlayManager,
    airplay_db_to_percent,
    interface_for_address,
    percent_to_airplay_db,
)
from cast_stream import CastStreamError, CastStreamer, PcmFeed
from provider_playback import check_writes, guard_writes
import sonos_upnp

CAST_URI_PREFIX = 'x-cr100-airplay://'
TAKEOVER_GRACE = 8.0          # s before checking if speaker switched away from our stream URL
PAUSE_PARK_SECONDS = 10.0     # s paused before stopping idle HTTP stream to speaker
VOLUME_ECHO_WINDOW = 1.5      # s to suppress volume feedback loops between AirPlay & speaker
INITIAL_METADATA_WAIT = 0.25  # s to coalesce initial AirPlay metadata/artwork before SetAVTransportURI
METADATA_SYNC_DEBOUNCE = 0.35 # s to collapse track metadata + artwork into one Sonos update


class _RestoreCancelled(Exception):
    """A newer selection took ownership while a restore command was in flight."""


class _MemoryArtSource:
    """In-memory raw image bytes store backing CastArtStore."""

    def __init__(self, limit=64):
        self.limit = limit
        self.lock = threading.Lock()
        self.blobs = collections.OrderedDict()

    def put(self, key, data):
        with self.lock:
            self.blobs[key] = bytes(data)
            self.blobs.move_to_end(key)
            while len(self.blobs) > self.limit:
                self.blobs.popitem(last=False)

    def fetch(self, key):
        with self.lock:
            data = self.blobs.get(key)
        if data is None:
            raise ValueError('Cast artwork is no longer cached')
        return data


class CastArtStore(ArtStore):
    """Converts AirPlay cover art into CR100-safe 200x200 baseline JPEGs."""

    def __init__(self, log=print):
        self.source = _MemoryArtSource()
        super().__init__(self.source, log)

    def store_bytes(self, raw_bytes):
        if not raw_bytes:
            return '', b''
        digest = hashlib.sha1(raw_bytes).hexdigest()[:16]
        self.source.put(digest, raw_bytes)
        path = self.path_for(digest, prefetch=False)
        key = path.rsplit('/', 1)[-1].removesuffix('.jpg')
        jpeg = self.get(key)
        if not jpeg:
            return '', b''
        return path, jpeg


def cast_didl(title, artist='', album='', art_url='', *, uri, fmt='wav'):
    """DIDL-Lite document sent to Sonos S1 with SetAVTransportURI."""
    mime = 'audio/mpeg' if fmt == 'mp3' else 'audio/x-wav'
    md = didl(title or 'AirPlay', artist, album, art_url, None, uri=uri, item_id='-1')
    return md.replace('protocolInfo="http-get:*:audio/mpeg:*"',
                      'protocolInfo="http-get:*:%s:*"' % mime, 1)


def _parse_seconds(text):
    try:
        return parse_hms(text) if text and text != 'NOT_IMPLEMENTED' else 0.0
    except ValueError:
        return 0.0


def _is_cast_url(uri):
    text = str(uri or '')
    if not text:
        return False
    if text.startswith(CAST_URI_PREFIX):
        return True
    path = urlsplit(text).path
    return '/cast/' in path and (path.endswith('.wav') or path.endswith('.mp3'))


def _same_cast_stream(actual_uri, expected_uri):
    """Compare stream URLs ignoring Sonos radio scheme rewrites and ?m=<seq> query params."""
    if not actual_uri or not expected_uri:
        return False
    a = urlsplit(sonos_upnp.normalize_stream_uri(actual_uri))
    b = urlsplit(sonos_upnp.normalize_stream_uri(expected_uri))
    return (a.scheme, a.netloc, a.path) == (b.scheme, b.netloc, b.path)


def _native_sonos_base(room):
    """Direct Sonos http://<ip>:1400 base URL for an HA Sonos room, else ''."""
    if room is None or (hasattr(room, 'transport_call') and hasattr(room, 'avt')):
        return ''
    binding = getattr(room, 'binding', None)
    if binding is not None and getattr(binding, 'native_sonos', False):
        return str(getattr(binding, 'native_url', '') or '').rstrip('/')
    return ''


def _is_sonos_room(room):
    if room is None:
        return False
    return (hasattr(room, 'transport_call') and hasattr(room, 'avt')) or bool(_native_sonos_base(room))


def _sonos_soap(room, action, args=(), ignore=()):
    """Execute an AVTransport SOAP action on a direct or HA-backed Sonos speaker."""
    if hasattr(room, 'transport_call') and hasattr(room, 'avt'):
        return room.transport_call(action, list(args), ignore=ignore)
    base = _native_sonos_base(room)
    if not base:
        raise BackendError('Room does not have a native Sonos UPnP endpoint')
    try:
        return sonos_upnp.soap(base, 'AVTransport', action, [('InstanceID', 0), *args])
    except sonos_upnp.UPnPFault as error:
        if error.code in ignore:
            return {}
        raise BackendError(str(error)) from error
    except Exception as error:
        raise BackendError(str(error)) from error


@dataclasses.dataclass
class PreviousState:
    """Snapshot of a speaker's media and playback state before AirPlay took over.

    Volume and mute are deliberately omitted so AirPlay volume changes persist.
    """
    kind: str                          # 'radio' | 'sonos' | 'ha_bridge' | 'ha' | 'sim' | 'empty'
    transport_state: str = 'STOPPED'   # 'PLAYING' | 'PAUSED_PLAYBACK' | 'STOPPED'
    uri: str = ''
    uri_metadata: str = ''
    track_number: int = 0              # 1-based queue track number
    position: float = 0.0              # seconds into track
    duration: float = 0.0
    play_mode: str = ''
    radio_item_id: str = ''
    radio_finite: bool = False
    ha_content_type: str = 'music'
    ha_state: str = ''
    ha_track: tuple = ('', '', '')     # title, artist, album
    ha_bridge_track: int = 0           # 1-based BridgeQueue track
    ha_bridge_entry: object = None     # the selected occurrence, even if earlier rows move


@dataclasses.dataclass
class _SavedHA:
    """A silent selection for HA players whose only load operation is play_media."""
    previous: PreviousState
    renderer_uri: str
    row: tuple | None
    source: str | None
    resuming: bool = False


@dataclasses.dataclass
class CastSession:
    session_id: str
    room_key: str               # configured room key whose AirPlay receiver owns this session
    target_udn: str             # virtual ZonePlayer UDN of that room
    coordinator_udn: str        # current group coordinator UDN playing the audio
    stream_token: str
    stream_url: str
    stream_format: str
    feed: PcmFeed
    started_at: float
    state: str = 'PLAYING'      # PLAYING, PAUSED_PLAYBACK, STOPPED
    speaker_playing: bool = False
    inherited_url: str = ''  # displaced stream still selected until our first Play
    handoff_selection: tuple | None = None  # destination before the first stream write
    stopped_sample: bool = False
    start_failed: bool = False
    prior_uri: str = ''
    ha_selection: tuple | None = None
    pause_seq: int = 0
    paused_at: float | None = None
    title: str = ''
    artist: str = ''
    album: str = ''
    client_name: str = ''
    client_ip: str = ''
    art_path: str = ''          # relative /art/<key>.jpg for CR100
    lan_art_url: str = ''       # http://<lan>:<port>/cast/art/<key>.jpg for Sonos/HA
    art_seq: int = 0            # invalidates conversions from an older sender, track or PICT
    meta_sync_seq: int = 0
    speaker_meta_sig: tuple | None = None
    speaker_url_seq: int = 0
    airplay2_connected: bool = False
    play_ended_at: float | None = None
    last_airplay_vol: tuple | None = None      # (percent, muted, monotonic)
    last_speaker_vol: tuple | None = None      # (percent, muted, monotonic)
    previous_state: PreviousState | None = None
    remote_capable: bool = True
    closed: bool = False
    ready_event: threading.Event = dataclasses.field(default_factory=threading.Event)

    def clear_art(self):
        self.art_seq += 1
        self.art_path = self.lan_art_url = ''


class CastPlayback:
    """Coordinates AirPlay 2 receivers, live WAV/MP3 HTTP streams, speakers, and CR100."""

    def __init__(self, household, streamer, manager, *, room_formats=None,
                 default_format='wav', volume_sync=True, max_volume=100,
                 clock=time.monotonic, log=print):
        self.household = household
        self.streamer = streamer
        self.manager = manager
        self.room_formats = dict(room_formats or {})
        self.default_format = 'mp3' if str(default_format).lower() == 'mp3' else 'wav'
        self.volume_sync = bool(volume_sync)
        self.max_volume = max(1, min(100, int(max_volume)))
        self.clock = clock
        self.log = log
        self.art = CastArtStore(log)
        self.lock = threading.RLock()
        self._speaker_locks = {}    # coordinator_udn -> Lock serializing start/restore
        self.sessions = {}          # coordinator_udn -> CastSession
        self.by_room = {}           # room_key -> CastSession
        self._pending_drops = {}  # room -> session awaiting a receiver command
        self._preparing = {}  # coordinator -> (room key, unique reservation)
        self._restoring = {}  # coordinator -> retired session pending restore
        self._saved_ha = {}   # coordinator -> paused/stopped selection awaiting Play
        self._connected_clients = {}  # room_key -> client IP from AirPlay 2 conn
        self.initial_metadata_wait = INITIAL_METADATA_WAIT
        self.metadata_sync_debounce = METADATA_SYNC_DEBOUNCE
        self.stop_event = threading.Event()
        self.thread = None
        self._listener_backends = []
        self._room_specs = []
        self.revision = 0

    def start(self, room_specs=None):
        if room_specs is not None:
            self._room_specs = list(room_specs)
        registered = {b for b, _ in self._listener_backends}
        for backend in set(getattr(self.household, 'backends', {}).values()):
            if backend not in registered:
                cb = lambda room_id, b=backend: self._on_backend_changed(b.name, room_id)
                backend.listeners.append(cb)
                self._listener_backends.append((backend, cb))
                registered.add(backend)
        if self.manager is not None and self._room_specs:
            self.manager.sync_rooms(self._room_specs)
            self.revision += 1
        if self.thread is None:
            self.thread = threading.Thread(target=self._monitor_loop, name='cast-monitor', daemon=True)
            self.thread.start()

    def close(self):
        self.stop_event.set()
        for backend, cb in list(self._listener_backends):
            try:
                backend.listeners.remove(cb)
            except ValueError:
                pass
        self._listener_backends.clear()
        with self.lock:
            sessions = list(self.sessions.values())
            self._pending_drops.clear()
            self._preparing.clear()
            self._restoring.clear()
            self._saved_ha.clear()
            self.sessions.clear()
            self.by_room.clear()
        for session in sessions:
            self._teardown_session(session, stop_speaker=False, drop_airplay=False)
        if self.manager is not None:
            self.manager.close()
        if self.streamer is not None:
            self.streamer.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)

    # --- lookups ---------------------------------------------------------------
    def coordinator(self, udn):
        return self.household.coordinator.get(udn, udn)

    def player(self, udn):
        return self.household.by_udn.get(self.coordinator(udn))

    def room(self, udn):
        player = self.player(udn)
        return player.state.backend if player is not None else None

    def _player_for_room_key(self, key):
        if key.startswith('sonos:'):
            ref = ('sonos', key[len('sonos:'):])
        elif key.startswith('media_player.'):
            ref = ('ha', key)
        elif ':' in key:
            backend_name, _, room_id = key.partition(':')
            ref = (backend_name, room_id)
        else:
            ref = None
        if ref is not None:
            player = self.household.by_ref.get(ref)
            if player is not None:
                return player
        # Simulated rooms match by name
        if key.startswith('sim:'):
            target_name = key[len('sim:'):]
            for player in self.household.players:
                if player.state.backend is None and player.config.room == target_name:
                    return player
        return None

    def session(self, udn):
        coord = self.coordinator(udn)
        with self.lock:
            sess = self.sessions.get(coord)
            if sess is not None and not sess.closed:
                return sess
        return None

    def _publish_group(self, coordinator_udn):
        with self.lock:
            self.revision += 1
        members = self.household.members(coordinator_udn)
        for member in members or ([self.household.by_udn[coordinator_udn]] if coordinator_udn in self.household.by_udn else []):
            if getattr(member, 'http_thread', None):
                member.publish_changed('AVTransport')

    @staticmethod
    def _speaker_metadata(session):
        """(title, artist, album, art_url) sent to the real Sonos speaker."""
        fallback = f'AirPlay · {session.client_name}' if session.client_name else 'AirPlay'
        title = session.title or fallback
        artist = session.artist or (session.client_name if session.title else '')
        album = session.album or fallback
        return title, artist, album, session.lan_art_url

    def _schedule_speaker_metadata_sync(self, session):
        """Debounce Sonos DIDL-Lite updates so track metadata + artwork coalesce into one call."""
        with self.lock:
            if session.closed or session.state != 'PLAYING':
                return
            session.meta_sync_seq += 1
            seq = session.meta_sync_seq

        def sync():
            if self.stop_event.wait(self.metadata_sync_debounce):
                return
            with self.lock:
                if session.closed or session.meta_sync_seq != seq:
                    return
                if session.state != 'PLAYING' or not session.speaker_playing:
                    return
                sig = self._speaker_metadata(session)
                if sig == session.speaker_meta_sig:
                    return
                coord_udn = session.coordinator_udn
            self._push_speaker_metadata(session, coord_udn)

        threading.Thread(target=sync, name='cast-meta-sync', daemon=True).start()

    def _push_speaker_metadata(self, session, coord_udn):
        with self._speaker_lock(coord_udn):
            with self.lock:
                if not self._owns(session, coord_udn) or session.state != 'PLAYING' or not session.speaker_playing:
                    return
                sig = self._speaker_metadata(session)
                if sig == session.speaker_meta_sig:
                    return
                fmt = session.stream_format
                session.speaker_url_seq += 1
                meta_url = f'{session.stream_url}?m={session.speaker_url_seq}'
            player = self.household.by_udn.get(coord_udn)
            if player is None:
                return
            room = player.state.backend
            if not _is_sonos_room(room):
                return
            title, artist, album, art_url = sig
            md = cast_didl(title, artist, album, art_url, uri=meta_url, fmt=fmt)
            try:
                if not _same_cast_stream(self._renderer_uri(room), session.stream_url):
                    return
                with self.lock:
                    if (not self._owns(session, coord_udn) or session.state != 'PLAYING'
                            or not session.speaker_playing or sig != self._speaker_metadata(session)):
                        return
                    session.started_at = self.clock()
                    session.stopped_sample = False
                _sonos_soap(room, 'SetAVTransportURI', [('CurrentURI', meta_url), ('CurrentURIMetaData', md)])
                with self.lock:
                    if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                        return
                _sonos_soap(room, 'Play', [('Speed', 1)])
                with self.lock:
                    if not self._owns(session, coord_udn):
                        return
                    session.speaker_meta_sig = sig
                    drifted = sig != self._speaker_metadata(session)
                if drifted:
                    self._schedule_speaker_metadata_sync(session)
            except Exception as error:
                self.log({'event': 'airplay-metadata-sync-failed', 'room': session.room_key,
                          'error': str(error)})

    # --- receiver callbacks (from AirPlayManager) ------------------------------
    def on_pcm(self, key, data):
        """Route live PCM to an active session; discard trailing bytes after Stop/takeover."""
        with self.lock:
            session = self.by_room.get(key)
            if session is not None and not session.closed and session.state == 'PLAYING':
                session.ready_event.set()
                session.feed.write(data)

    def _pause_session(self, session, *, play_ended=False, observed=None):
        now = self.clock()
        with self.lock:
            if session.closed:
                return
            if observed is not None:
                coord, started, seq, playing = observed
                if (not self._owns(session, coord) or session.state != 'PLAYING'
                        or session.started_at != started or session.pause_seq != seq
                        or session.speaker_playing != playing):
                    return
                session.speaker_playing = False
            session.pause_seq += 1
            session.state = 'PAUSED_PLAYBACK'
            session.feed.flush()
            if session.paused_at is None:
                session.paused_at = now
            if play_ended:
                session.play_ended_at = now
            coord = session.coordinator_udn
        session.ready_event.set()
        self._publish_group(coord)
        return True

    def _resume_session(self, session, *, remote=False):
        now = self.clock()
        with self.lock:
            if session.closed:
                return
            paused = session.state == 'PAUSED_PLAYBACK'
            session.pause_seq += 1
            session.stopped_sample = False
            session.state = 'PLAYING'
            session.paused_at = None
            session.play_ended_at = None
            needs_speaker = not session.speaker_playing
            if needs_speaker:
                session.started_at = now
            coord = session.coordinator_udn
        if paused and needs_speaker:
            self._cancel_pending_radio(coord)
        if needs_speaker:
            threading.Thread(target=self._start_speaker, args=(session,),
                             kwargs={'remote_play': remote}, daemon=True).start()
        else:
            if remote:
                self._remote(session, 'play')
            if session.speaker_meta_sig != self._speaker_metadata(session):
                self._schedule_speaker_metadata_sync(session)
        self._publish_group(coord)

    def on_event(self, key, kind, payload):
        payload = payload or {}
        if kind in ('client_connect', 'client'):
            ip = str(payload.get('ip') or '').strip()
            with self.lock:
                if kind == 'client_connect':
                    self._pending_drops.pop(key, None)
                    self._connected_clients[key] = ip or self._connected_clients.get(key, '')
                elif ip and key in self._connected_clients:
                    self._connected_clients[key] = ip
                session = self.by_room.get(key)
                if session is None or session.closed:
                    return
                replaced = bool(ip and session.client_ip and session.client_ip != ip)
                if kind == 'client_connect' or replaced:
                    session.pause_seq += 1
                if kind == 'client_connect':
                    session.airplay2_connected = True
                if replaced:
                    # Keep the speaker and its pre-cast snapshot, but no
                    # buffered audio, controls or metadata from the old client.
                    session.feed.flush()
                    session.session_id = uuid.uuid4().hex
                    session.client_name = session.title = session.artist = session.album = ''
                    session.clear_art()
                    session.last_airplay_vol = session.last_speaker_vol = None
                    session.play_ended_at = None
                if ip:
                    session.client_ip = ip
                name = payload.get('name') or session.client_name
                changed = replaced or name != session.client_name
                session.client_name = name
                coord = session.coordinator_udn
            if replaced:
                self._cancel_pending_radio(coord)
            if changed:
                self._publish_group(coord)
                self._schedule_speaker_metadata_sync(session)
            return
        if kind == 'active_start':
            return
        if kind in ('play_start', 'session_start'):
            with self.lock:
                self._pending_drops.pop(key, None)
                existing = self.by_room.get(key)
            if existing is not None and not existing.closed:
                player = self._player_for_room_key(key)
                coord = self.coordinator(player.config.udn) if player is not None else existing.coordinator_udn
                if existing.coordinator_udn == coord:
                    with self.lock:
                        if key in self._connected_clients:
                            existing.airplay2_connected = True
                    self._resume_session(existing)
                    return
            self._ensure_session(key, client_ip=payload.get('ip', ''))
            return
        if kind in ('session_end', 'receiver_exit'):
            disc_ip = str(payload.get('ip') or '').strip()
            with self.lock:
                current_ip = self._connected_clients.get(key, '')
                session = self.by_room.get(key)
                active_ip = current_ip or (session.client_ip if session is not None else '')
                if disc_ip and active_ip and disc_ip != active_ip:
                    # Stale disconnect from an interrupted earlier AirPlay 2 client.
                    return
                self._pending_drops.pop(key, None)
                self._connected_clients.pop(key, None)
                for coord, reservation in list(self._preparing.items()):
                    if reservation[0] == key:
                        del self._preparing[coord]
            if session is not None:
                self._teardown_session(session, restore_speaker=True)
            return
        if kind in ('play_end', 'pause'):
            with self.lock:
                session = self.by_room.get(key)
            if session is not None and not session.closed:
                self._pause_session(session, play_ended=(kind == 'play_end'))
            return
        if kind == 'active_end':
            with self.lock:
                session = self.by_room.get(key)
                paused_after_pend = (
                    session is not None and not session.closed
                    and session.state == 'PAUSED_PLAYBACK'
                    and session.play_ended_at is not None
                )
                marker = session.pause_seq if paused_after_pend else None
                airplay2_flag = bool(session.airplay2_connected) if session is not None else False
            if paused_after_pend:
                still_connected = airplay2_flag
                if still_connected and self.manager is not None:
                    checker = getattr(self.manager, 'has_connected_client', None)
                    if callable(checker):
                        live = checker(key)
                        if live is False:
                            still_connected = False
                if not still_connected:
                    self._teardown_session(session, restore_speaker=True, ended_seq=marker)
            return
        # Only a fresh pbeg/session_start can acquire playback. Metadata and
        # buffered resume/volume events may arrive after DropSession or exit.
        with self.lock:
            session = self.by_room.get(key)
            if session is None or session.closed:
                return
            if kind == 'artwork':
                session.art_seq += 1
                seq = session.art_seq

        if kind == 'flush':
            session.feed.flush()
            return
        if kind == 'resume':
            self._resume_session(session)
            return
        if kind == 'metadata':
            with self.lock:
                old = (session.title, session.artist, session.album)
                # A bundle can omit fields, and individual core tags can
                # arrive separately. Filling a blank is still the same track.
                if any(field in payload and getattr(session, field)
                       and payload[field] != getattr(session, field)
                       for field in ('title', 'artist', 'album')):
                    session.clear_art()
                if session.title and 'title' in payload and payload['title'] != session.title:
                    session.artist = session.album = ''
                for field in ('title', 'artist', 'album'):
                    if field in payload:
                        setattr(session, field, payload[field] or '')
                new = (session.title, session.artist, session.album)
                if session.title and session.lan_art_url:
                    session.ready_event.set()
                coord = session.coordinator_udn
            if new != old:
                self._publish_group(coord)
                self._schedule_speaker_metadata_sync(session)
            return
        if kind == 'artwork':
            raw = payload.get('data') or b''
            art_path = lan_url = ''
            if raw:
                art_path, jpeg = self.art.store_bytes(raw)
                if not art_path:
                    return
                art_key = art_path.rsplit('/', 1)[-1].removesuffix('.jpg')
                try:
                    lan_url = self.streamer.put_art(art_key, jpeg) if self.streamer is not None else ''
                except CastStreamError:
                    pass
            with self.lock:
                if session.closed or session.art_seq != seq:
                    return
                changed = (art_path != session.art_path) or (lan_url != session.lan_art_url)
                session.art_path = art_path
                session.lan_art_url = lan_url
                if session.title and session.lan_art_url:
                    session.ready_event.set()
                coord = session.coordinator_udn
            if changed:
                self._publish_group(coord)
                self._schedule_speaker_metadata_sync(session)
            return
        if kind == 'progress':
            # AirPlay 2 buffered progress timestamps do not track live Sonos playback accurately;
            # leave CR100 duration/RelTime as NOT_IMPLEMENTED rather than displaying a drifting bar.
            return
        if kind == 'volume':
            if not self.volume_sync:
                return
            db = payload.get('airplay_db')
            percent, muted = airplay_db_to_percent(db, max_volume=self.max_volume)
            self._apply_airplay_volume(session, percent, muted)
            return

    def _speaker_lock(self, coord_udn):
        with self.lock:
            lock = self._speaker_locks.get(coord_udn)
            if lock is None:
                lock = self._speaker_locks[coord_udn] = threading.Lock()
            return lock

    def _cancel_pending_radio(self, coord_udn):
        # A first lookup has no session yet. Invalidate it as soon as the
        # destination is ours, before waiting for metadata or taking a snapshot.
        radio = getattr(self.household, 'radio_playback', None)
        if radio is not None:
            radio.cancel_pending(coord_udn)

    def _capture_radio_snapshot(self, coord_udn, rsess):
        state = rsess.state if rsess.state in ('PLAYING', 'PAUSED_PLAYBACK') else 'STOPPED'
        room = self.room(coord_udn)
        pos = float(getattr(rsess, 'last_position', 0.0) or 0.0) if rsess.finite else 0.0
        if rsess.finite and room is not None and (state == 'PLAYING' or not pos):
            try:
                pos = float(room.position() or pos)
            except Exception:
                pass
        return PreviousState(
            kind='radio',
            transport_state=state,
            uri=self._renderer_uri(room) or self._backend_uri(room),
            radio_item_id=rsess.item_id,
            radio_finite=bool(rsess.finite),
            position=pos,
            duration=float(rsess.duration or 0.0),
        )

    def _capture_speaker_snapshot(self, coord_udn):
        """Capture current speaker media & transport state before AirPlay replaces it."""
        player = self.household.by_udn.get(coord_udn)
        if player is None:
            return PreviousState(kind='empty')
        room = player.state.backend
        if room is None:
            uri = getattr(player.state, 'uri', '') or ''
            if _is_cast_url(uri):
                return PreviousState(kind='empty')
            tstate = getattr(player.state, 'transport', 'STOPPED')
            if tstate == 'TRANSITIONING':
                tstate = 'PLAYING'
            elif tstate not in ('PLAYING', 'PAUSED_PLAYBACK'):
                tstate = 'STOPPED'
            return PreviousState(
                kind='sim',
                transport_state=tstate,
                uri=uri,
                uri_metadata=getattr(player.state, 'metadata', '') or '',
            )
        # Sonos backend (direct UPnP or Home Assistant Sonos with native UPnP URL)
        if _is_sonos_room(room):
            avt = dict(getattr(room, 'avt', {}) or {})
            transport_state = avt.get('TransportState', '')
            uri = avt.get('AVTransportURI', '')
            uri_md = avt.get('AVTransportURIMetaData', '')
            play_mode = avt.get('CurrentPlayMode', '')
            track_nr = avt.get('CurrentTrack', '')
            rel_time = ''
            dur_str = avt.get('CurrentTrackDuration', '')
            sonos_ok = hasattr(room, 'avt')
            try:
                ti = _sonos_soap(room, 'GetTransportInfo')
                mi = _sonos_soap(room, 'GetMediaInfo')
                pi = _sonos_soap(room, 'GetPositionInfo')
                ts = _sonos_soap(room, 'GetTransportSettings')
                transport_state = ti.get('CurrentTransportState', transport_state)
                uri = mi.get('CurrentURI', uri)
                uri_md = mi.get('CurrentURIMetaData', uri_md)
                track_nr = pi.get('Track', track_nr)
                rel_time = pi.get('RelTime', '')
                dur_str = pi.get('TrackDuration', dur_str)
                play_mode = ts.get('PlayMode', play_mode)
                sonos_ok = True
            except Exception:
                pass
            if sonos_ok:
                if _is_cast_url(uri):
                    return PreviousState(kind='empty')
                if not uri or transport_state in ('', 'NO_MEDIA_PRESENT'):
                    return PreviousState(kind='empty')
                if transport_state == 'TRANSITIONING':
                    transport_state = 'PLAYING'
                elif transport_state not in ('PLAYING', 'PAUSED_PLAYBACK'):
                    transport_state = 'STOPPED'
                try:
                    track_int = int(track_nr) if track_nr else 0
                except (TypeError, ValueError):
                    track_int = 0
                position = _parse_seconds(rel_time) if rel_time else float(room.position() or 0.0)
                duration = _parse_seconds(dur_str)
                return PreviousState(
                    kind='sonos',
                    transport_state=transport_state,
                    uri=uri,
                    uri_metadata=uri_md,
                    track_number=track_int,
                    position=position,
                    duration=duration,
                    play_mode=play_mode,
                )
        # Home Assistant backend (bridge-owned queue or direct media player)
        bridge = getattr(room, 'bridge', None)
        if bridge is not None and (bridge.active or bridge.queue_selected):
            current, _ = bridge.queue.numbers()
            tstate = bridge.transport()
            if tstate == 'TRANSITIONING':
                tstate = 'PLAYING'
            elif tstate not in ('PLAYING', 'PAUSED_PLAYBACK'):
                tstate = 'STOPPED'
            return PreviousState(
                kind='ha_bridge',
                uri=self._backend_uri(room),
                transport_state=tstate,
                ha_bridge_track=current,
                ha_bridge_entry=bridge.queue.current,
                position=float(bridge.position() or 0.0),
            )
        saved = self._saved_ha_selection(coord_udn)
        if saved is not None:
            # A second interruption before Play must not capture the expired
            # URL that the physical player may still be reporting.
            return saved.previous
        ha_state_obj = getattr(room, 'state', None)
        if isinstance(ha_state_obj, dict):
            ha_state = str(ha_state_obj.get('state') or '').lower()
            attrs = ha_state_obj.get('attributes') or {}
            uri = str(attrs.get('media_content_id') or '')
            if _is_cast_url(uri):
                return PreviousState(kind='empty')
            ctype = str(attrs.get('media_content_type') or 'music')
            tstate = 'PLAYING' if ha_state in ('playing', 'buffering') else (
                'PAUSED_PLAYBACK' if ha_state == 'paused' else 'STOPPED')
            return PreviousState(
                kind='ha',
                transport_state=tstate,
                uri=uri,
                position=float(room.position() or 0.0),
                duration=float(attrs.get('media_duration') or 0.0),
                ha_content_type=ctype,
                ha_state=ha_state,
                ha_track=(str(attrs.get('media_title') or attrs.get('media_channel') or 'Home Assistant'),
                          str(attrs.get('media_artist') or ''), str(attrs.get('media_album_name') or '')),
            )
        return PreviousState(kind='empty')

    @staticmethod
    def _ha_selection(room):
        # Some HA integrations acknowledge play_media with a new queue row
        # but keep reporting the previous (or blank) media_content_id.
        attrs = getattr(room, 'attributes', None)
        if not isinstance(attrs, dict) or not attrs.get('queue_position'):
            return None
        return tuple(attrs.get(k) for k in ('media_content_id', 'queue_position', 'queue_size',
                                             'media_title', 'media_artist', 'source'))

    def _same_ha_selection(self, session, room, actual):
        return (session.ha_selection is not None and not _is_sonos_room(room) and actual == session.prior_uri
                and self._ha_selection(room) == session.ha_selection)

    def _saved_ha_selection(self, coord):
        with self.lock:
            saved = self._saved_ha.get(coord)
        if saved is None or saved.resuming:
            return None
        room = self.room(coord)
        uri = self._backend_uri(room)
        row = self._ha_selection(room)
        source = (getattr(room, 'attributes', None) or {}).get('source')
        radio = getattr(self.household, 'radio_playback', None)
        # Stop can leave the cast URL selected, clear it, or preserve the
        # queue row that acknowledged play_media without reporting its URL.
        unchanged = ((_is_cast_url(uri) and _same_cast_stream(uri, saved.renderer_uri))
                     or (row is not None and row == saved.row and uri == saved.renderer_uri)
                     or (not uri and not row and self._backend_transport(room) in ('STOPPED', 'PAUSED_PLAYBACK')))
        valid = (room is not None and self.coordinator(coord) == coord and unchanged
                 and (not source or source == saved.source)
                 and not getattr(getattr(room, 'bridge', None), 'queue_selected', False)
                 and (radio is None or radio.session(coord) is None))
        with self.lock:
            if self._saved_ha.get(coord) is saved and not saved.resuming:
                if valid:
                    return saved
                del self._saved_ha[coord]
        return None

    def _renderer_uri(self, room):
        # Sonos event caches may still show our URI after another controller
        # has replaced it. Never act on a stale cache if a live read fails.
        if _is_sonos_room(room):
            try:
                return _sonos_soap(room, 'GetMediaInfo').get('CurrentURI')
            except Exception:
                return None
        return self._backend_uri(room)

    def _restore_speaker(self, session):
        coord = session.coordinator_udn
        try:
            self._restore_if_current(session)
        finally:
            with self.lock:
                if self._restoring.get(coord) is session:
                    del self._restoring[coord]

    def _can_restore(self, session):
        coord = session.coordinator_udn
        with self.lock:
            return (self._restoring.get(coord) is session and coord not in self.sessions
                    and self.coordinator(coord) == coord)

    def _restore_matches(self, session, room, actual):
        if room is None:
            return True
        if (_same_cast_stream(actual, session.stream_url)
                or _same_cast_stream(actual, session.inherited_url)
                or self._same_ha_selection(session, room, actual)):
            return True
        # A rejected start may already have released a bridge route.
        return (session.start_failed and actual == session.prior_uri
                and session.previous_state.kind in ('radio', 'ha_bridge', 'ha', 'sonos'))

    def _resume_radio(self, radio, session, room):
        prev = session.previous_state
        verified = False

        def before_dispatch():
            nonlocal verified
            # Resolve can block, so check the displaced URL just before
            # SetURI. By Play, the renderer should show the radio URL.
            if not verified:
                verified = self._restore_matches(session, room, self._renderer_uri(room))
            return self._can_restore(session) and verified

        radio.play(session.coordinator_udn, prev.radio_item_id,
                   position=prev.position if prev.radio_finite else None, before_dispatch=before_dispatch)

    def _restore_ha_position(self, room, prev, prior_uri):
        # Some players still report the old ID while play_media settles.
        # A different ID or a cancelled restore must never receive our seek.
        check_writes()
        if (prev.position > 0 and room.supports('seek')
                and self._backend_uri(room) in ('', prev.uri, prior_uri)):
            check_writes()
            try:
                room.seek(prev.position)
            except BackendError as error:
                self.log({'event': 'airplay-restore-seek-failed', 'error': str(error)})

    def _restore_if_current(self, session):
        """Return the speaker to its pre-AirPlay media and playback state (volume untouched)."""
        coord_udn = session.coordinator_udn
        prev = session.previous_state
        player = self.household.by_udn.get(coord_udn)
        if player is None or prev is None:
            # A paused handoff has not taken over the destination yet.
            return
        room = player.state.backend

        def verify():
            if not self._can_restore(session) or self.room(coord_udn) is not room:
                raise _RestoreCancelled

        # The speaker lock serializes Cast workers only. Alarms, controllers
        # and other sources can cancel us during any renderer round trip.
        with self._speaker_lock(coord_udn), guard_writes(verify):
            # If a newer AirPlay session already took ownership, never clobber it.
            if not self._can_restore(session):
                return
            radio = getattr(self.household, 'radio_playback', None)
            if radio is not None and radio.session(coord_udn) is not None:
                return
            actual = self._renderer_uri(room)
            if room is not None:
                if not self._restore_matches(session, room, actual):
                    return
                if getattr(getattr(room, 'bridge', None), 'active', False):
                    return
            elif getattr(player.state, 'uri', '') != prev.uri:
                return
            if not self._can_restore(session):
                return
            try:
                # These providers can retain a selection locally without
                # asking the renderer to play it, even briefly.
                silent = (prev.kind in ('radio', 'ha_bridge', 'ha') and prev.transport_state != 'PLAYING'
                          and prev.ha_state != 'off')
                native = prev.kind in ('sonos', 'empty') and _is_sonos_room(room)
                if silent or native:
                    source = (getattr(room, 'attributes', None) or {}).get('source')
                    if native:
                        check_writes()
                        _sonos_soap(room, 'Stop', ignore=(701,))
                    else:
                        self._stop_speaker_unlocked(player, room)
                    # Stop may have blocked while another source took over.
                    check_writes()
                    current = self._renderer_uri(room)
                    if (not self._can_restore(session) or current is None
                            or (current and not self._restore_matches(session, room, current))):
                        return
                if prev.kind == 'radio':
                    if radio is None or not prev.radio_item_id:
                        if not silent:
                            self._stop_speaker_unlocked(player, room)
                    elif silent:
                        check_writes()
                        radio.restore_selection(coord_udn, prev.radio_item_id, prev.transport_state,
                                                position=prev.position)
                    else:
                        check_writes()
                        self._resume_radio(radio, session, room)
                elif prev.kind == 'sim' and room is None:
                    with self.lock:
                        check_writes()
                        player.state.uri = prev.uri
                        player.state.metadata = prev.uri_metadata
                        player.state.transport = prev.transport_state
                elif native:
                    self._restore_sonos(room, prev)
                elif prev.kind == 'ha_bridge' and room is not None:
                    bridge = getattr(room, 'bridge', None)
                    if (bridge is None or prev.ha_bridge_track < 1
                            or bridge.queue.current is not prev.ha_bridge_entry):
                        if not silent:
                            self._stop_speaker_unlocked(player, room)
                    else:
                        number = bridge.queue.numbers()[0]
                        check_writes()
                        if prev.transport_state == 'PAUSED_PLAYBACK':
                            bridge.restore_paused(number, prev.position)
                        else:
                            bridge.select(number)
                        if prev.transport_state == 'PLAYING':
                            check_writes()
                            bridge.play()
                            if prev.position > 0:
                                check_writes()
                                bridge.seek(prev.position)
                elif prev.kind == 'ha' and room is not None:
                    if silent:
                        with self.lock:
                            check_writes()
                            if prev.uri and prev.ha_state in ('paused', 'idle', 'stopped', 'standby'):
                                self._saved_ha[coord_udn] = _SavedHA(prev, actual, session.ha_selection, source)
                    elif prev.ha_state in ('playing', 'buffering') and prev.uri:
                        check_writes()
                        room.play_uri(prev.uri, prev.ha_content_type or 'music')
                        if prev.duration > 0:
                            self._restore_ha_position(room, prev, actual)
                    elif prev.ha_state == 'off' and hasattr(room, 'ha_call') and hasattr(room, 'features') and (room.features() & 256):
                        check_writes()
                        room.ha_call('turn_off', feature=256)
                    else:
                        self._stop_speaker_unlocked(player, room)
                else:
                    self._stop_speaker_unlocked(player, room)
            except _RestoreCancelled:
                return
            except Exception as error:
                self.log({'event': 'airplay-restore-failed', 'room': session.room_key,
                          'previous_kind': prev.kind, 'error': str(error)})
            self._publish_group(coord_udn)

    def _restore_sonos(self, room, prev):
        def send(action, args, ignore=()):
            # An external controller can switch sources without cancelling
            # Cast. After SetURI, confirm the restored source and recheck
            # permission after the potentially blocking live read.
            if action != 'SetAVTransportURI':
                check_writes()
                if not sonos_upnp.same_stream_uri(self._renderer_uri(room), prev.uri):
                    raise _RestoreCancelled
            check_writes()
            return _sonos_soap(room, action, args, ignore=ignore)

        if not prev.uri:
            send('SetAVTransportURI', [('CurrentURI', ''), ('CurrentURIMetaData', '')], ignore=(701, 714, 800))
            return
        send('SetAVTransportURI', [('CurrentURI', prev.uri), ('CurrentURIMetaData', prev.uri_metadata)])
        want_seek = False
        if prev.uri.startswith('x-rincon-queue:'):
            if prev.play_mode:
                send('SetPlayMode', [('NewPlayMode', prev.play_mode)], ignore=(701, 712, 800))
            if prev.track_number >= 1:
                send('Seek', [('Unit', 'TRACK_NR'), ('Target', prev.track_number)], ignore=(701, 711, 800))
            want_seek = prev.position > 0
        elif prev.position > 0 and prev.duration > 0 and not prev.uri.startswith(('x-rincon-stream:', 'x-sonos-htastream:')):
            want_seek = True
        seeked = False
        if want_seek:
            try:
                send('Seek', [('Unit', 'REL_TIME'), ('Target', hms(prev.position))])
                seeked = True
            except BackendError:
                seeked = False
        if prev.transport_state == 'PLAYING':
            send('Play', [('Speed', 1)])
            # Some S1 sources only accept REL_TIME seek once transport enters PLAYING.
            if want_seek and not seeked:
                send('Seek', [('Unit', 'REL_TIME'), ('Target', hms(prev.position))], ignore=(701, 710, 711, 800))

    def _ensure_session(self, key, *, client_ip=''):
        player = self._player_for_room_key(key)
        if player is None:
            return None
        coord_udn = self.coordinator(player.config.udn)
        fmt = self.room_formats.get(key) or self.default_format
        with self.lock:
            existing = self.by_room.get(key)
            if existing is not None and not existing.closed and existing.coordinator_udn == coord_udn:
                return existing
            reservation = (key, object())
            self._preparing[coord_udn] = reservation
        feed = PcmFeed()
        token = None
        try:
            token = self.streamer.register(feed)
            url = self.streamer.url(token, fmt=fmt)
            remote_ok = self.manager is None or bool(self.manager.probe().get('dbus', True))
        except Exception as error:
            with self.lock:
                if self._preparing.get(coord_udn) is reservation:
                    del self._preparing[coord_udn]
            if token is not None:
                self.streamer.unregister(token)
            self.log({'event': 'airplay-stream-unavailable', 'room': key, 'error': str(error)})
            return None
        now = self.clock()
        session = CastSession(
            session_id=uuid.uuid4().hex,
            room_key=key,
            target_udn=player.config.udn,
            coordinator_udn=coord_udn,
            stream_token=token,
            stream_url=url,
            stream_format=fmt,
            feed=feed,
            started_at=now,
            remote_capable=remote_ok,
        )
        with self.lock:
            valid = self._preparing.get(coord_udn) is reservation
            if valid:
                del self._preparing[coord_udn]
            valid = valid and not self.stop_event.is_set() and self.coordinator(player.config.udn) == coord_udn
            if valid:
                old_coord = self.sessions.get(coord_udn)
                old_room = self.by_room.get(key)
                retired = self._restoring.pop(coord_udn, None)
                self._inherit(session, old_coord or retired)
                session.airplay2_connected = key in self._connected_clients
                session.client_ip = self._connected_clients.get(key) or client_ip
                self.sessions[coord_udn] = session
                self.by_room[key] = session
        if not valid:
            self.streamer.unregister(token)
            return None
        self._cancel_pending_radio(coord_udn)
        if old_coord is not None and old_coord is not old_room:
            self._teardown_session(old_coord, drop_airplay=True)
        if old_room is not None:
            self._teardown_session(old_room)
        self.log({'event': 'airplay-session-started', 'room': key, 'coordinator': coord_udn,
                  'format': fmt, 'url': url})
        threading.Thread(target=self._start_speaker, args=(session,), daemon=True).start()
        self._publish_group(coord_udn)
        return session

    @staticmethod
    def _inherit(session, displaced):
        session.previous_state = displaced.previous_state if displaced else None
        session.inherited_url = (displaced.inherited_url or displaced.stream_url) if displaced else ''
        session.handoff_selection = displaced.handoff_selection if displaced else None
        session.prior_uri = displaced.prior_uri if displaced else ''
        session.ha_selection = displaced.ha_selection if displaced else None

    def _owns(self, session, coord):
        return (not session.closed and self.sessions.get(coord) is session
                and self.coordinator(session.target_udn) == coord)

    def _verify_resume(self, session, coord, room):
        # A handoff inherits the destination's stream even before the first
        # metadata push. When no cast was there, compare the untouched row.
        with self.lock:
            expected = session.inherited_url or session.stream_url
            untouched = session.handoff_selection
            observed = (coord, session.started_at, session.pause_seq, False)
        actual = self._renderer_uri(room)
        matches = (_same_cast_stream(actual, expected) or self._same_ha_selection(session, room, actual)
                   or (untouched is not None and actual is not None
                       and (actual, self._ha_selection(room)) == untouched))
        with self.lock:
            if (not self._owns(session, coord) or session.state != 'PLAYING'
                    or session.pause_seq != observed[2]):
                return False
        if matches and actual != 'NOT_IMPLEMENTED' and (actual or not _is_sonos_room(room)):
            return True
        if not actual or actual == 'NOT_IMPLEMENTED':
            # A failed read leaves the selection paused so Play can retry.
            self._pause_session(session, observed=observed)
        else:
            self.cancel(coord, expected=session)
        return False

    def _start_speaker(self, session, *, remote_play=False):
        with self.lock:
            if session.closed or session.state != 'PLAYING':
                return
            should_wait = (
                self.initial_metadata_wait > 0
                and session.speaker_url_seq == 0
                and not (session.title and session.lan_art_url)
            )
        if should_wait:
            session.ready_event.wait(self.initial_metadata_wait)
        with self.lock:
            if session.closed or session.state != 'PLAYING':
                return
            coord_udn = session.coordinator_udn
        with self._speaker_lock(coord_udn):
            with self.lock:
                if not self._owns(session, coord_udn) or session.state != 'PLAYING' or session.speaker_playing:
                    return
                need_snapshot = session.previous_state is None
                verify = not need_snapshot or session.handoff_selection is not None
            player = self.household.by_udn.get(coord_udn)
            if player is None:
                self._teardown_session(session, drop_airplay=True)
                return
            room = player.state.backend
            if room is not None and verify and not self._verify_resume(session, coord_udn, room):
                return
            if need_snapshot:
                try:
                    radio = getattr(self.household, 'radio_playback', None)
                    displaced_radio = radio.session(coord_udn) if radio is not None else None
                    runtime = getattr(self.household, 'alarm_runtime', None)
                    # Check ownership before retiring Radio. Replaying an alarm
                    # as ordinary media would give it no owner or stop timer.
                    if runtime is not None and runtime.owns_playback(coord_udn):
                        snapshot = PreviousState(kind='empty')
                        prior_uri = self._renderer_uri(room) or self._backend_uri(room)
                    else:
                        snapshot = (self._capture_radio_snapshot(coord_udn, displaced_radio)
                                    if displaced_radio is not None else self._capture_speaker_snapshot(coord_udn))
                        prior_uri = self._backend_uri(room) if snapshot.kind in ('ha', 'ha_bridge') else snapshot.uri
                        if (snapshot.uri or '').startswith('x-rincon-buzzer:'):
                            snapshot = PreviousState(kind='empty')
                    prior_row = self._ha_selection(room)
                except Exception as error:
                    self.log({'event': 'airplay-snapshot-failed', 'room': session.room_key, 'error': str(error)})
                    self._teardown_session(session, drop_airplay=True)
                    return
                with self.lock:
                    if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                        return
                    session.previous_state = snapshot
                    session.prior_uri = prior_uri
                    # A Pause can interrupt startup before SetURI. In that
                    # case the original selection is still the one to verify.
                    if session.handoff_selection is None:
                        session.handoff_selection = (prior_uri, prior_row)
                if displaced_radio is not None:
                    # A newer selection may have started during the snapshot.
                    radio.cancel(coord_udn, expected=displaced_radio)
            with self.lock:
                if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                    return
                fmt = session.stream_format
                sig = self._speaker_metadata(session)
                url = (session.stream_url if session.speaker_url_seq == 0
                       else f'{session.stream_url}?m={session.speaker_url_seq}')
            if room is None:
                player.state.transport = 'PLAYING'
                with self.lock:
                    if session.coordinator_udn != coord_udn or session.closed:
                        return
                    session.inherited_url = ''
                    session.speaker_playing = True
                    session.speaker_meta_sig = sig
                if remote_play:
                    self._remote(session, 'play')
                self._publish_group(coord_udn)
                return
            # Notify playback policies (e.g. Spotify Autoplay) that another source took over.
            before = getattr(self.household, 'before_playback_action', None)
            title, artist, album, art_url = sig
            md = cast_didl(title, artist, album, art_url, uri=url, fmt=fmt)
            policy_args = {'InstanceID': '0', 'CurrentURI': url, 'CurrentURIMetaData': md}
            if callable(before):
                try:
                    before(room, 'AVTransport', 'SetAVTransportURI', policy_args)
                except Exception:
                    pass
            try:
                self._wake_ha_room(room)
                # A snapshot or policy hook can block while an external
                # controller chooses another source. Recheck before writing.
                if verify and (need_snapshot or callable(before)) and not self._verify_resume(session, coord_udn, room):
                    return
                with self.lock:
                    if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                        return
                played = False
                if _is_sonos_room(room):
                    try:
                        _sonos_soap(room, 'SetAVTransportURI', [('CurrentURI', url), ('CurrentURIMetaData', md)])
                        with self.lock:
                            if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                                return
                        _sonos_soap(room, 'Play', [('Speed', 1)])
                        played = True
                    except Exception:
                        played = False
                if not played:
                    with self.lock:
                        if not self._owns(session, coord_udn) or session.state != 'PLAYING':
                            return
                    if hasattr(room, 'play_radio'):
                        room.play_radio(url, md)
                    elif hasattr(room, 'play_uri'):
                        room.play_uri(url, 'music')
                    else:
                        raise BackendError('Room does not support HTTP stream playback')
                # Disconnect may have arrived during play_media. The restore
                # worker waits for this speaker lock before inspecting the row.
                session.ha_selection = None if played else self._ha_selection(room)
                with self.lock:
                    if not self._owns(session, coord_udn):
                        return
                    self._saved_ha.pop(coord_udn, None)
                    session.inherited_url = ''
                    session.handoff_selection = None
                    session.speaker_playing = True
                    session.speaker_meta_sig = sig
                    meta_drifted = self._speaker_metadata(session) != sig
                after = getattr(self.household, 'after_playback_action', None)
                if callable(after):
                    try:
                        after(room, 'AVTransport', 'SetAVTransportURI', policy_args, result={})
                    except Exception:
                        pass
                if meta_drifted:
                    self._schedule_speaker_metadata_sync(session)
                if remote_play:
                    self._remote(session, 'play')
            except Exception as error:
                with self.lock:
                    if not self._owns(session, coord_udn):
                        return
                    session.start_failed = True
                self._teardown_session(session, drop_airplay=True, restore_speaker=True)
                self.log({'event': 'airplay-speaker-start-failed', 'room': session.room_key,
                          'error': str(error)})
        self._publish_group(coord_udn)

    @staticmethod
    def _wake_ha_room(room):
        """Turn on an off Home Assistant speaker before calling play_media."""
        if not hasattr(room, 'ha_call') or not hasattr(room, 'features'):
            return
        try:
            state = getattr(room, 'state', None)
            if isinstance(state, dict) and state.get('state') == 'off':
                # Home Assistant MediaPlayerEntityFeature.TURN_ON == 128
                if room.features() & 128:
                    room.ha_call('turn_on', feature=128)
        except Exception:
            pass

    @staticmethod
    def _stop_speaker_unlocked(player, room):
        check_writes()
        if room is None:
            if player is not None:
                player.state.transport = 'STOPPED'
            return
        try:
            room.stop()
        except Exception:
            check_writes()
            try:
                room.pause()
            except Exception:
                pass

    def _stop_speaker(self, session):
        coord = session.coordinator_udn
        with self._speaker_lock(coord):
            player = self.household.by_udn.get(coord)
            if player is None:
                return
            room = player.state.backend
            if room is not None and not _same_cast_stream(self._renderer_uri(room), session.stream_url):
                return
            with self.lock:
                if session.closed:
                    if coord in self.sessions or self.coordinator(coord) != coord:
                        return
                elif not self._owns(session, coord) or session.state != 'PAUSED_PLAYBACK':
                    return
                session.speaker_playing = False
            self._stop_speaker_unlocked(player, room)

    def _teardown_session(self, session, *, stop_speaker=False, drop_airplay=False,
                          restore_speaker=False, ended_seq=None, send_stop=False):
        with self.lock:
            if session.closed:
                return
            if ended_seq is not None:
                if (self.by_room.get(session.room_key) is not session or session.pause_seq != ended_seq
                        or session.state != 'PAUSED_PLAYBACK' or session.play_ended_at is None):
                    return
                self._connected_clients.pop(session.room_key, None)
            session.closed = True
            session.state = 'STOPPED'
            session.speaker_playing = False
            if self.sessions.get(session.coordinator_udn) is session:
                self.sessions.pop(session.coordinator_udn, None)
                if restore_speaker:
                    self._restoring[session.coordinator_udn] = session
            if self.by_room.get(session.room_key) is session:
                self.by_room.pop(session.room_key, None)
            if drop_airplay and session.room_key not in self.by_room:
                self._connected_clients.pop(session.room_key, None)
                if self.manager is not None:
                    self._pending_drops[session.room_key] = session
        session.ready_event.set()
        if self.streamer is not None:
            self.streamer.unregister(session.stream_token)
        else:
            session.feed.close()
        if drop_airplay and self.manager is not None:
            threading.Thread(target=self._drop_receiver, args=(session, send_stop), daemon=True).start()
        if restore_speaker:
            threading.Thread(target=self._restore_speaker, args=(session,), name='airplay-restore', daemon=True).start()
        elif stop_speaker:
            threading.Thread(target=self._stop_speaker, args=(session,), daemon=True).start()
        self._publish_group(session.coordinator_udn)

    def _drop_receiver(self, session, send_stop):
        # A delayed D-Bus call addresses a receiver by room, so a reconnect
        # must invalidate both Stop and DropSession before dispatch.
        key = session.room_key
        if send_stop:
            with self.lock:
                if self._pending_drops.get(key) is not session:
                    return
            try:
                self.manager.remote_command(key, 'stop')
            except Exception as error:
                self.log({'event': 'airplay-command-error', 'error': str(error)})
        with self.lock:
            if self._pending_drops.get(key) is not session:
                return
            del self._pending_drops[key]
        self.manager.drop_session(key)

    def end_room(self, key, *, stop_speaker=True, drop_airplay=False, restore_speaker=True):
        with self.lock:
            session = self.by_room.get(key)
        if session is not None:
            self._teardown_session(session, stop_speaker=stop_speaker, drop_airplay=drop_airplay,
                                   restore_speaker=restore_speaker)

    def cancel(self, udn, *, expected=None, stop_speaker=False, drop_airplay=True, restore_speaker=False):
        coord = udn if expected is not None else self.coordinator(udn)
        with self.lock:
            if expected is None:
                self._preparing.pop(coord, None)
                self._restoring.pop(coord, None)
                self._saved_ha.pop(coord, None)
            session = self.sessions.get(coord)
            if session is None or (expected is not None and session is not expected):
                return
        self._teardown_session(session, stop_speaker=stop_speaker, drop_airplay=drop_airplay,
                               restore_speaker=restore_speaker)

    # --- volume sync -----------------------------------------------------------
    def _apply_airplay_volume(self, session, percent, muted):
        now = self.clock()
        percent = max(0, min(percent, self.max_volume))
        with self.lock:
            pushed = session.last_speaker_vol
            if pushed is not None and now - pushed[2] < VOLUME_ECHO_WINDOW:
                if pushed[1] == muted and abs(pushed[0] - percent) <= 2:
                    return
            session.last_airplay_vol = (percent, muted, now)
            coord_udn = session.coordinator_udn

        def apply():
            try:
                with self.lock:
                    if not self._owns(session, coord_udn):
                        return
                members = [p for p in self.household.members(coord_udn) if p.state.backend]
                if not members:
                    return
                if len(members) > 1:
                    if not muted:
                        self.household.group_action(coord_udn, 'SetGroupVolume', {'DesiredVolume': str(percent)},
                                                    max_volume=self.max_volume)
                    self.household.group_action(coord_udn, 'SetGroupMute', {'DesiredMute': '1' if muted else '0'})
                else:
                    room = members[0].state.backend
                    if not muted and room.supports('volume'):
                        room.set_volume(percent)
                    if room.supports('mute'):
                        room.set_mute(muted)
            except Exception as error:
                self.log({'event': 'airplay-volume-apply-failed', 'room': session.room_key, 'error': str(error)})

        threading.Thread(target=apply, name='airplay-vol-in', daemon=True).start()

    def _on_backend_changed(self, backend_name, room_id):
        player = self.household.by_ref.get((backend_name, room_id))
        if player is None:
            return
        # Forget a displaced HA selection on the first external source
        # change, even if that source is stopped again before CR100 Play.
        self._saved_ha_selection(player.config.udn)
        if not self.volume_sync or self.manager is None:
            return
        coord = self.coordinator(player.config.udn)
        with self.lock:
            session = self.sessions.get(coord)
            if session is None or session.closed:
                return
            now = self.clock()
            volume, muted = self.household.group_volume(coord)
            muted = bool(muted)
            last_in = session.last_airplay_vol
            if last_in is not None and now - last_in[2] < VOLUME_ECHO_WINDOW:
                if last_in[1] == muted and abs(last_in[0] - volume) <= 2:
                    return
            prev = session.last_speaker_vol
            if prev is not None and prev[0] == volume and prev[1] == muted:
                return
            session.last_speaker_vol = (volume, muted, now)
            key = session.room_key
        db = percent_to_airplay_db(volume, muted=muted, max_volume=self.max_volume)
        threading.Thread(target=self.manager.set_volume_db, args=(key, db),
                         name='airplay-vol-out', daemon=True).start()

    # --- CR100 UPnP overlay hooks ---------------------------------------------
    def values(self, udn, values, base_url=''):
        session = self.session(udn)
        if session is None:
            coord = self.coordinator(udn)
            saved = self._saved_ha_selection(coord)
            if saved is None:
                return values
            prev = saved.previous
            # Use the same neutral track reference as the HA backend. The
            # original media_content_id is only for play_media, never DIDL.
            revision = track_revision(prev.uri, *prev.ha_track, prev.duration)
            track_uri = TRACK_URI.replace('/track.mp3', '/track/%s.mp3' % revision)
            md = didl(*prev.ha_track, duration=prev.duration, uri=track_uri, item_id='bridge:' + revision)
            return self._track_values(values, coord, prev.transport_state, track_uri, md, 'Play,Stop',
                                      duration=hms(prev.duration), position=hms(prev.position))
        with self.lock:
            if session.closed:
                return values
            title = session.title or session.client_name or 'AirPlay'
            artist = session.artist or (session.client_name if session.title else '')
            album = session.album or 'AirPlay'
            art = (base_url + session.art_path) if (base_url and session.art_path.startswith('/')) else session.art_path
            coord_udn = session.coordinator_udn
            uri = CAST_URI_PREFIX + session.session_id
            revision = track_revision(uri, title, artist, album, None)
            track_uri = uri + '/' + revision
            md = didl(title, artist, album, art, None, uri=track_uri, item_id='airplay:' + revision)
            state = session.state
            actions = 'Play,Stop,Pause,Next,Previous' if session.remote_capable else 'Play,Stop,Pause'
        return self._track_values(values, coord_udn, state, track_uri, md, actions)

    @staticmethod
    def _track_values(values, coord_udn, state, track_uri, md, actions, *,
                      duration='NOT_IMPLEMENTED', position='NOT_IMPLEMENTED'):
        # Report AVTransportURI as x-rincon-queue:<coord>#0 so CR100 MainUI classifies
        # sourceType as QUEUE (allowing physical Previous/Next instead of blocking Previous
        # with STR_GenericErrorNoSkipBack on unknown URI schemes), while CurrentTrackURI
        # identifies the selected track.
        queue_uri = f'x-rincon-queue:{coord_udn}#0'
        updated = dict(values)
        updated.update(
            TransportState=state, CurrentTransportState=state,
            AVTransportURI=queue_uri, CurrentURI=queue_uri,
            AVTransportURIMetaData='', CurrentURIMetaData='',
            CurrentTrackURI=track_uri, TrackURI=track_uri,
            CurrentTrackMetaData=md, TrackMetaData=md,
            CurrentTrackDuration=duration, TrackDuration=duration,
            CurrentMediaDuration='0:00:00', MediaDuration='0:00:00',
            RelTime=position, AbsTime='NOT_IMPLEMENTED',
            NumberOfTracks='1', NrTracks='1', CurrentTrack='1', Track='1',
            CurrentPlayMode='NORMAL', PlayMode='NORMAL',
            CurrentTransportActions=actions, Actions=actions,
        )
        return updated

    def _saved_ha_action(self, udn, action):
        if action not in ('Play', 'Pause', 'Stop'):
            return None
        coord = self.coordinator(udn)
        with self.lock:
            if coord not in self._saved_ha:
                return None
        with self._speaker_lock(coord):
            if action == 'Play':
                self._cancel_pending_radio(coord)
            saved = self._saved_ha_selection(coord)
            if saved is None:
                return None
            prev = saved.previous
            room = self.room(coord)
            with self.lock:
                if self._saved_ha.get(coord) is not saved or coord in self.sessions:
                    raise BackendError('Home Assistant selection changed')
                if action == 'Stop':
                    prev.transport_state = 'STOPPED'
                elif action == 'Play':
                    saved.resuming = True
            if action == 'Play':
                # The load itself can publish a new row. Ignore that callback,
                # but keep the reservation through the last possible seek.
                def verify():
                    with self.lock:
                        if (self._saved_ha.get(coord) is not saved or coord in self.sessions
                                or self.coordinator(coord) != coord or self.room(coord) is not room):
                            raise _RestoreCancelled

                loaded = False
                try:
                    with guard_writes(verify):
                        check_writes()
                        room.play_uri(prev.uri, prev.ha_content_type)
                        loaded = True
                        self._restore_ha_position(room, prev, saved.renderer_uri)
                except _RestoreCancelled:
                    return {}
                finally:
                    with self.lock:
                        saved.resuming = False
                        if loaded and self._saved_ha.get(coord) is saved:
                            del self._saved_ha[coord]
        self._publish_group(coord)
        return {}

    def _remote(self, session, command):
        if self.manager is None:
            return
        seq = session.pause_seq

        def send():
            with self.lock:
                if (not self._owns(session, session.coordinator_udn) or session.pause_seq != seq
                        or (command == 'pause' and session.state != 'PAUSED_PLAYBACK')
                        or (command == 'play' and session.state != 'PLAYING')):
                    return
            try:
                if self.manager.remote_command(session.room_key, command):
                    return
            except Exception as error:
                self.log({'event': 'airplay-command-error', 'error': str(error)})
            # A failed Pause still leaves the local feed muted.
            self.log({'event': 'airplay-command-failed', 'room': session.room_key, 'command': command})

        threading.Thread(target=send, daemon=True).start()

    def transport_action(self, state, service, action, args):
        if service != 'AVTransport':
            return None
        udn = state.config.udn
        session = self.session(udn)
        if session is None:
            return self._saved_ha_action(udn, action)
        if action in ('SetAVTransportURI', 'AddURIToQueue'):
            return None   # Let normal Sonos/HA/Radio/Spotify handle it; after_transport_action drops AirPlay.
        if action == 'Seek' and args.get('Unit') == 'TRACK_NR':
            return None   # User selected a track from Sonos Q:0; let Sonos take over.
        if action == 'Seek':
            raise BackendError('AirPlay does not support seeking from the controller')
        if action == 'Stop':
            self._teardown_session(session, drop_airplay=True, restore_speaker=True, send_stop=True)
            return {}
        if action in ('Pause', 'Play'):
            if action == 'Pause':
                self._pause_session(session)
                self._remote(session, 'pause')
            else:
                self._resume_session(session, remote=True)
            return {}
        if action in ('Next', 'Previous'):
            if not session.remote_capable:
                raise BackendError('AirPlay remote control is unavailable')
            session.feed.flush()
            with self.lock:
                coord = session.coordinator_udn
            if self.manager is not None:
                cmd = 'next' if action == 'Next' else 'previous'
                self._remote(session, cmd)
            self._publish_group(coord)
            return {}
        return None

    def after_transport_action(self, coordinator_udn, service, action, args):
        if service != 'AVTransport':
            return
        replacement = action == 'SetAVTransportURI' and not str(args.get('CurrentURI', '')).startswith('x-rincon:')
        jumped_queue = action == 'Seek' and args.get('Unit') == 'TRACK_NR'
        radio = getattr(self.household, 'radio_playback', None)
        radio_selected = action == 'AddURIToQueue' and radio is not None and radio.session(coordinator_udn)
        if replacement or jumped_queue or radio_selected:
            self.cancel(coordinator_udn)

    # --- background monitor (external takeover & idle pause park) --------------
    @staticmethod
    def _backend_uri(room):
        if room is None:
            return ''
        avt = getattr(room, 'avt', None)
        if isinstance(avt, dict):
            return avt.get('AVTransportURI', '')
        attrs = getattr(room, 'attributes', None)
        if attrs is None and isinstance(getattr(room, 'state', None), dict):
            attrs = room.state.get('attributes')
        if isinstance(attrs, dict):
            return str(attrs.get('media_content_id') or '')
        return ''

    @staticmethod
    def _backend_transport(room):
        if room is None:
            return ''
        avt = getattr(room, 'avt', None)
        if isinstance(avt, dict):
            return str(avt.get('TransportState') or '')
        transport = getattr(room, 'transport', '')
        if isinstance(transport, str) and transport:
            return transport
        state = getattr(room, 'state', None)
        if isinstance(state, dict):
            raw = str(state.get('state') or '').lower()
            if raw in ('playing', 'buffering'):
                return 'PLAYING'
            if raw == 'paused':
                return 'PAUSED_PLAYBACK'
            if raw in ('idle', 'stopped', 'off', 'standby'):
                return 'STOPPED'
        return ''

    def _stop_room_if_cast(self, udn, expected_url):
        with self._speaker_lock(udn):
            player = self.household.by_udn.get(udn)
            if player is None:
                return
            room = player.state.backend
            if room is None:
                return
            actual = self._renderer_uri(room)
            if self.coordinator(udn) == udn and _same_cast_stream(actual, expected_url):
                self._stop_speaker_unlocked(player, room)

    def _check_session(self, session):
        now = self.clock()
        with self.lock:
            if session.closed:
                return
            coord_udn = session.coordinator_udn
            expected_url = session.inherited_url or session.stream_url
            started = session.started_at
            seq = session.pause_seq
            paused_at = session.paused_at
            speaker_playing = session.speaker_playing
            state = session.state
        # Follow topology changes: if the target room moved to a new coordinator, hand playback over.
        current_coord = self.coordinator(session.target_udn)
        if current_coord != coord_udn:
            untouched = None
            if state == 'PAUSED_PLAYBACK' and self.session(current_coord) is None:
                destination = self.room(current_coord)
                if destination is not None:
                    actual = self._renderer_uri(destination)
                    untouched = (actual if actual is not None else self._backend_uri(destination),
                                 self._ha_selection(destination))
            with self.lock:
                if (session.closed or self.sessions.get(coord_udn) is not session
                        or self.coordinator(session.target_udn) != current_coord):
                    return
                self.sessions.pop(coord_udn)
                displaced = self.sessions.get(current_coord)
                # The previous source belongs to the speaker, not the AirPlay client.
                # Defer a fresh snapshot until resume if we move while paused.
                session.stopped_sample = False
                self._preparing.pop(current_coord, None)
                retired = self._restoring.pop(current_coord, None)
                self._inherit(session, displaced or retired)
                if displaced is None and retired is None:
                    session.handoff_selection = untouched
                session.coordinator_udn = current_coord
                session.started_at = now
                session.speaker_playing = False
                session.speaker_meta_sig = None
                self.sessions[current_coord] = session
                state = session.state
            self._cancel_pending_radio(current_coord)
            if displaced is not None:
                self._teardown_session(displaced, stop_speaker=False, drop_airplay=True, restore_speaker=False)
            threading.Thread(target=self._stop_room_if_cast, args=(coord_udn, expected_url), daemon=True).start()
            if state == 'PLAYING':
                threading.Thread(target=self._start_speaker, args=(session,), daemon=True).start()
            self._publish_group(coord_udn)
            self._publish_group(current_coord)
            return
        # Park speaker stream after prolonged pause so we don't stream silence indefinitely.
        if state == 'PAUSED_PLAYBACK' and speaker_playing and paused_at is not None and now - paused_at >= PAUSE_PARK_SECONDS:
            self._stop_speaker(session)
        # Detect external takeover (Sonos S1 app / Spotify Connect / alarm switched the speaker's URI).
        room = self.room(coord_udn)
        if room is None or now - started < TAKEOVER_GRACE or getattr(room, 'available', True) is False:
            return
        if not speaker_playing and (state != 'PAUSED_PLAYBACK' or session.previous_state is None):
            return
        actual = self._backend_uri(room)
        if self._same_ha_selection(session, room, actual):
            return
        if actual and not _same_cast_stream(actual, expected_url):
            with self.lock:
                if (not self._owns(session, coord_udn) or session.started_at != started
                        or session.pause_seq != seq):
                    return
            self.log({'event': 'airplay-external-takeover', 'room': session.room_key, 'new_uri': actual})
            self.cancel(coord_udn, expected=session, stop_speaker=False, drop_airplay=True)
            return
        # Require a positive stream match. HA can briefly publish idle during
        # a refresh. Confirm it on another poll, or query Sonos directly.
        stopped = (state == 'PLAYING' and speaker_playing and _same_cast_stream(actual, expected_url)
                   and self._backend_transport(room) in ('STOPPED', 'PAUSED_PLAYBACK'))
        with self.lock:
            confirmed = session.stopped_sample
            session.stopped_sample = stopped
        if not stopped:
            return
        if _is_sonos_room(room):
            try:
                transport = _sonos_soap(room, 'GetTransportInfo').get('CurrentTransportState')
            except Exception:
                return
            if transport not in ('STOPPED', 'PAUSED_PLAYBACK') or not _same_cast_stream(
                    self._renderer_uri(room), expected_url):
                return
        elif not confirmed:
            return
        if self._pause_session(session, observed=(coord_udn, started, seq, True)):
            self._remote(session, 'pause')

    def _monitor_loop(self):
        while not self.stop_event.wait(2.0):
            with self.lock:
                active = list(self.sessions.values())
            for session in active:
                try:
                    self._check_session(session)
                except Exception as error:
                    self.log({'event': 'airplay-monitor-error', 'error': repr(error)})

    def status(self):
        base = self.manager.status() if self.manager is not None else {'probe': {'available': False}, 'devices': []}
        with self.lock:
            sessions = {
                s.room_key: {
                    'state': s.state,
                    'title': s.title,
                    'artist': s.artist,
                    'album': s.album,
                    'client_name': s.client_name,
                    'format': s.stream_format,
                    'coordinator': s.coordinator_udn,
                }
                for s in self.by_room.values() if not s.closed
            }
        return {'probe': base['probe'], 'devices': base['devices'], 'sessions': sessions}


def configure_airplay(house, config_path, listen_ip, *, manager=None, streamer=None):
    """Attach AirPlay 2 CastPlayback to a virtual household from bridge-config.json."""
    config_path = Path(config_path)
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    settings = config.get('airplay') or {}
    if settings.get('enabled', True) is False:
        return None
    rooms = config.get('rooms') or []
    room_specs = []
    room_formats = {}
    for index, room_cfg in enumerate(rooms):
        if not room_cfg.get('airplay'):
            continue
        key = room_key(room_cfg)
        slot = int(room_cfg.get('slot', index))
        # Find matching virtual ZonePlayer in household
        player = None
        if room_cfg.get('backend') and room_cfg.get('id'):
            player = house.by_ref.get((room_cfg['backend'], room_cfg['id']))
        elif room_cfg.get('entity'):
            player = house.by_ref.get(('ha', room_cfg['entity']))
        else:
            name = room_cfg.get('name') or ''
            player = next((p for p in house.players if p.state.backend is None and p.config.room == name), None)
        if player is None:
            continue
        display_name = (room_cfg.get('airplay_name') or '').strip() or player.config.room
        room_specs.append({
            'room_key': key,
            'udn': player.config.udn,
            'name': display_name,
            'slot': slot,
        })
        if room_cfg.get('airplay_format') in ('wav', 'mp3'):
            room_formats[key] = room_cfg['airplay_format']
    if not room_specs:
        return None
    from radio_runtime import renderer_stream_host
    host_fn = renderer_stream_host(house, settings, listen_ip)
    if streamer is None:
        streamer = CastStreamer(
            host_fn,
            host=settings.get('stream_bind', '0.0.0.0'),
            port=int(settings.get('stream_port', 8405)),
            log=house.log,
        )
    callbacks = {}
    if manager is None:
        iface = (settings.get('interface') or '').strip()
        if not iface:
            try:
                iface = interface_for_address(host_fn())
            except Exception:
                iface = ''
        run_dir = Path(settings.get('run_dir') or '/run/cr100-bridge/airplay')
        manager = AirPlayManager(
            run_dir, callbacks,
            binary=settings.get('binary') or None,
            interface=iface,
            base_port=int(settings.get('base_port', DEFAULT_BASE_PORT)),
            udp_base=int(settings.get('udp_base', DEFAULT_UDP_BASE)),
            dbus_bus=settings.get('dbus_bus', 'system'),
            log=house.log,
        )
    playback = CastPlayback(
        house, streamer, manager,
        room_formats=room_formats,
        default_format=settings.get('format', 'wav'),
        volume_sync=settings.get('volume_sync', True),
        max_volume=int(settings.get('max_volume', 100)),
        log=house.log,
    )
    callbacks['pcm'] = playback.on_pcm
    callbacks['event'] = playback.on_event
    playback._room_specs = room_specs
    house.cast_playback = playback
    return playback
