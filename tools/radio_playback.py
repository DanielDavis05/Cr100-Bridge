"""Direct Radio playback and generation-scoped native metadata/artwork.

Directory requests never run on the metadata/event read path. A room's broadcast
session is independent of its saved queue and belongs to its current coordinator.
"""
from __future__ import annotations

import dataclasses
import collections
import hashlib
import html
import json
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

from backends import ArtStore, BackendError, didl, hms, track_revision
from content import BROADCAST_CLASS, ContentSource, Node
from radio_catalog import radio_id, radio_uri
from radiotime import RadioTimeError, song_fields
from radio_transcode import RadioTranscodeError
from sonos_upnp import container_rejected, same_stream_uri

RETRY_DELAYS = (1, 2, 4)
RECOVERY_SECONDS = 30
USER_AGENT = 'CR100Bridge/1.0 (Radio metadata and artwork)'


class RadioSelectionError(BackendError):
    """Radio could not prepare a source. No renderer command was dispatched."""


class _DirectorySelectionError(RadioSelectionError, RadioTimeError):
    """Keep the public directory error code/status available to callers."""


class _Superseded(BackendError):
    """A newer action owns the destination. Do not try alternatives or a chime."""


def item_value(item, key, default=''):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def item_data(item):
    data = dict(item_value(item, 'metadata', {}) or {})
    for key in ('title', 'artist', 'album', 'image', 'duration', 'kind', 'id'):
        value = item_value(item, key, None)
        if value is not None: data.setdefault(key, value)
    return data


class RadioImages:
    def __init__(self):
        self.prepare = lambda data: data
        self.lock = threading.Lock()
        self.prepared_sources = collections.OrderedDict()

    def backend_picture(self, store, path):
        key = path.rsplit('/', 1)[-1].removesuffix('.jpg')
        identity = 'radio-backend:' + hashlib.sha256(('%s:%s' % (id(store), key)).encode()).hexdigest()[:24]
        with self.lock:
            self.prepared_sources[identity] = lambda: store.get(key)
            self.prepared_sources.move_to_end(identity)
            while len(self.prepared_sources) > 2048: self.prepared_sources.popitem(last=False)
        return identity

    def fetch(self, url):
        candidates = json.loads(url[len('radio-image:'):]) if url.startswith('radio-image:') else [url]
        candidates = list(dict.fromkeys([*candidates, 'radio:fallback']))
        for candidate in candidates:
            try:
                with self.lock: prepared = self.prepared_sources.get(candidate)
                if prepared is not None:
                    data = prepared()
                    if not data: raise ValueError('Backend artwork is unavailable')
                    return data  # The backend's ArtStore already made baseline JPEG.
                if candidate == 'radio:fallback':
                    data = (Path(__file__).parent / 'webui' / 'room-icons' / 'generic.png').read_bytes()
                else:
                    if not str(candidate).startswith(('http://', 'https://')):
                        raise ValueError('Unsupported artwork URL')
                    request = urllib.request.Request(candidate, headers={'User-Agent': USER_AGENT})
                    with urllib.request.urlopen(request, timeout=8) as response:
                        data = response.read(5 * 1024 * 1024 + 1)
                    if len(data) > 5 * 1024 * 1024: raise ValueError('Artwork exceeds size limit')
                # Decode/resize once here so invalid image bodies can try the
                # station logo before falling back to the local Radio image.
                return self.prepare(data)
            except Exception:
                continue
        raise ValueError('Radio artwork and its local fallback are unavailable')


class RadioArtStore(ArtStore):
    def __init__(self, log=print):
        super().__init__(RadioImages(), log)
        self.backend.prepare = lambda data: ArtStore.shrink(self, data)

    def shrink(self, data):
        return data  # RadioImages already decoded and resized the chosen image.

    def path_for(self, picture, prefetch=True, *, revision=None, fallback=None):
        if picture and fallback and picture != fallback:
            # Include the station fallback in the cache identity: two rooms
            # sharing a missing album cover must not receive each other's logo.
            picture = 'radio-image:' + json.dumps([picture, fallback], separators=(',', ':'))
        return super().path_for(picture, prefetch, revision=revision)


class CoverLookup:
    """Conservative, cached public recording/release cover lookup; one MB call/s."""
    def __init__(self, fetch=None, clock=time.monotonic):
        self.fetch = fetch or self._fetch
        self.clock, self.lock, self.cache = clock, threading.Lock(), {}
        self.rate_lock, self.last_request = threading.Lock(), 0

    def _fetch(self, url):
        request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
        with urllib.request.urlopen(request, timeout=6) as response:
            return json.loads(response.read(2 * 1024 * 1024))

    @staticmethod
    def normal(value):
        return ' '.join(''.join(c.casefold() if c.isalnum() else ' ' for c in str(value)).split())

    def lookup(self, artist, title, album=''):
        key = (self.normal(artist), self.normal(title), self.normal(album))
        if not all(key[:2]): return ''
        with self.lock:
            cached = self.cache.get(key)
            if cached and self.clock() - cached[0] < (86400 if cached[1] else 3600): return cached[1]
        cover = ''
        try:
            # Serialize all rooms through the service's public rate limit.
            with self.rate_lock:
                delay = 1.05 - (self.clock() - self.last_request)
                if delay > 0: time.sleep(delay)
                quote = lambda text: str(text).replace('\\', '\\\\').replace('"', '\\"')
                query = 'recording:"%s" AND artist:"%s"' % (quote(title), quote(artist))
                url = 'https://musicbrainz.org/ws/2/recording/?' + urllib.parse.urlencode(
                    {'query': query, 'fmt': 'json', 'limit': 5})
                self.last_request = self.clock()
                data = self.fetch(url)
            matches = []
            for record in data.get('recordings', []):
                credits = record.get('artist-credit', [])
                names = [part.get('name') or part.get('artist', {}).get('name', '')
                         for part in credits if isinstance(part, dict)]
                if self.normal(record.get('title')) != key[1] or key[0] not in map(self.normal, names): continue
                for release in record.get('releases', []):
                    if key[2] and self.normal(release.get('title')) != key[2]: continue
                    if release.get('id'): matches.append(release['id'])
            # Without album identity, multiple releases are ambiguous.
            unique = list(dict.fromkeys(matches))
            if len(unique) == 1:
                candidate = 'https://coverartarchive.org/release/%s' % unique[0]
                art = self.fetch(candidate)
                front = next((x for x in art.get('images', []) if x.get('front') and x.get('approved', True)), None)
                if front: cover = front.get('thumbnails', {}).get('250') or front.get('image', '')
        except Exception:
            pass  # A metadata lookup must never fail playback.
        with self.lock:
            if len(self.cache) > 2048: self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (self.clock(), cover)
        return cover


@dataclasses.dataclass
class RadioSession:
    room: str
    item_id: str
    item: object
    stream: str
    generation: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    started: float = dataclasses.field(default_factory=time.monotonic)
    state: str = 'PLAYING'
    title: str = ''
    artist: str = ''
    album: str = ''
    program: str = ''
    art: str = ''
    song_identity: tuple = ()
    backend_uri: str = ''
    retry_at: float = 0
    retries: int = 0
    duration: float | None = None
    finite: bool = False
    transcoded: bool = False
    revoked: bool = False
    cover_identity: tuple = ()
    cover_art: str = ''
    stream_index: int = 0
    last_position: float = 0
    bookmark_at: float = 0
    profile_at: float = 0
    profile_pending: bool = False
    healthy_since: float | None = None
    deferred: bool = False
    parked_uri: str = ''
    renderer: object = None
    speaker: object = None
    # Alarm ownership follows the selection across stream/decoder replacements,
    # even after a healthy interval has cleared the retry counter.
    selection_generation: str = ''

    def settled(self, now):
        return now - self.started > (2 if self.finite else 8)


@dataclasses.dataclass
class _Selection:
    origin: str
    room: str
    renderer: object
    speaker: object
    generation: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    transport: object = None
    reconnect: RadioSession | None = None
    before_dispatch: Callable[[], bool | None] | None = None
    dispatched: bool = False
    halt: bool = False

    def guard_dispatch(self):
        # The shared renderer helpers also use Radio's URI comparison.
        from provider_playback import check_writes
        try:
            check_writes()
            if self.before_dispatch is None: return
            ready = self.before_dispatch()
        except (BackendError, OSError, ValueError) as error:
            # A caller may already have changed the renderer (e.g. the alarm
            # volume). Do not retry the hook or fall back to a chime.
            raise _Superseded('Radio dispatch could not be confirmed') from error
        if ready is False:
            raise _Superseded('Radio selection was cancelled before dispatch')


class RadioPlayback:
    def __init__(self, household, catalog, store, *, log=print, cover_lookup=None, clock=time.monotonic,
                 transcoder=None):
        self.household, self.catalog, self.store = household, catalog, store
        self.log, self.clock, self.lock = log, clock, threading.RLock()
        self.sessions, self.stop_event = {}, threading.Event()
        self.play_requests, self.transport_locks = {}, {}
        # Lookups may overlap. A failed lookup must not revoke the installed
        # session or a later request. Dispatches serialize independently per room.
        self._pending, self._dispatching, self._controls = {}, {}, {}
        self.art = RadioArtStore(log)
        self.covers = cover_lookup or CoverLookup()
        self.transcoder = transcoder
        self.thread = None

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, name='radio-metadata', daemon=True)
            self.thread.start()

    def close(self):
        self.stop_event.set()
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
            self.play_requests.clear()
            self._pending.clear()
            for request in self._dispatching.values():
                request.halt = True
        for session in sessions:
            self._retire(session)
        if self.thread and self.thread is not threading.current_thread(): self.thread.join(2)

    def coordinator(self, udn):
        return self.household.coordinator.get(udn, udn)

    def player(self, udn):
        return self.household.by_udn[self.coordinator(udn)]

    def room(self, udn):
        return self.player(udn).state.backend

    @staticmethod
    def owns(uri, metadata=''):
        return radio_id(uri) is not None

    def session(self, udn):
        with self.lock: return self.sessions.get(self.coordinator(udn))

    def is_current(self, session):
        return self.sessions.get(session.room) is session

    @staticmethod
    def _speaker(room):
        speaker = getattr(room, 'coordinator', None)
        if speaker is not None and hasattr(speaker, 'uuid'):
            # The same Sonos object can be rediscovered at a different address.
            return speaker.uuid, getattr(speaker, 'base', '')
        return speaker

    def _destination_current(self, owner):
        player = self.household.by_udn.get(owner.room)
        return (player is not None and self.coordinator(owner.room) == owner.room
                and player.state.backend is owner.renderer
                and self._speaker(owner.renderer) == owner.speaker)

    def _check_selection(self, request, reconnect=None):
        with self.lock:
            if (self.stop_event.is_set() or self._pending.get(request.room) is not request
                    or self.coordinator(request.origin) != request.room
                    or not self._destination_current(request)
                    or reconnect is not None and (
                        not self.is_current(reconnect) or not self._owns_stream(reconnect)
                        or not self._request_current(request.room, reconnect.generation))):
                raise _Superseded('Radio selection was superseded')

    def station_metadata(self, item, uri, art='', *, stream_format=None):
        data = item_data(item)
        node = Node(item_value(item, 'id'), '0', item_value(item, 'title') or data.get('name', 'Radio'),
                    item_value(item, 'id'), 'radio', False,
                    'object.item.audioItem.musicTrack' if item_value(item, 'kind') == 'episode' else BROADCAST_CLASS, uri=uri,
                    artist=data.get('host', ''), album=data.get('current_track', ''), thumbnail=art)
        result = ContentSource().didl([node], '')
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme in ('http', 'https'):
            actual = stream_format or parsed.path.rsplit('.', 1)[-1].lower()
            mime = {'mp3': 'audio/mpeg', 'aac': 'audio/aac', 'aacp': 'audio/aacp',
                    'wma': 'audio/x-ms-wma', 'hls': 'application/vnd.apple.mpegurl',
                    'm3u8': 'application/vnd.apple.mpegurl'}.get(actual, '*')
            result = result.replace('protocolInfo="%s:*:*:*"' % parsed.scheme,
                                    'protocolInfo="http-get:*:%s:*"' % mime, 1)
        return result

    def _request_current(self, room, generation):
        return (not self.stop_event.is_set() and self.play_requests.get(room) == generation
                and self.coordinator(room) == room)

    def _episode_node(self, player, item, url):
        node = Node(item_value(item, 'id'), '0', item_value(item, 'title'), url, 'track', False,
                    'object.item.audioItem.musicTrack', uri=url,
                    artist=item_value(item, 'artist'), album=item_value(item, 'album'))
        image = item_value(item, 'image')
        art = self.art.path_for(image or 'radio:fallback', prefetch=False)
        service = getattr(self.household, 'radio_service', None)
        base = getattr(service, 'art_base_url', '')
        if not base and hasattr(player.config, 'advertise_ip') and hasattr(player.config, 'port'):
            base = 'http://%s:%d' % (player.config.advertise_ip, player.config.port)
        node.res = url
        node.res_md = didl(node.title, node.artist, node.album, base + art if base and art else '',
                           item_value(item, 'duration', None), uri=url, item_id=node.object_id)
        return node

    def play(self, udn, item_id, *, start_index=0, retry_count=0, reconnect=None,
             before_dispatch=None, position=None):
        """Resolve first, then run before_dispatch before each renderer command.

        On Sonos the guard runs before SetAVTransportURI and again before Play.
        """
        return self._select(udn, item_id, start_index=start_index, retry_count=retry_count,
                            reconnect=reconnect, before_dispatch=before_dispatch, position=position)

    def restore_selection(self, udn, item_id, state, position=0):
        """Restore a displaced selection silently. Play must reacquire its stream."""
        if state not in ('STOPPED', 'PAUSED_PLAYBACK'):
            raise RadioSelectionError('Only paused or stopped Radio selections can be restored')
        return self._select(udn, item_id, state=state, position=max(0, float(position or 0)))

    def _select(self, udn, item_id, *, state='PLAYING', start_index=0, retry_count=0,
                reconnect=None, before_dispatch=None, position=None):
        restoring = state != 'PLAYING'
        with self.lock:
            if self.stop_event.is_set():
                raise _Superseded('Radio playback is closed')
            player = self.player(udn)
            key, room = player.config.udn, player.state.backend
            if restoring and (key in self._pending or key in self.sessions):
                raise _Superseded('Radio selection was superseded')
            if reconnect is not None and (key in self._pending or not self.is_current(reconnect)
                    or not self._request_current(key, reconnect.generation) or not self._owns_stream(reconnect)):
                raise _Superseded('Radio selection was superseded')
            request = _Selection(udn, key, room, self._speaker(room), reconnect=reconnect,
                                 before_dispatch=before_dispatch)
            self._pending[key] = request
            transport_lock = self.transport_locks.setdefault(key, threading.RLock())
            self._controls.setdefault(key, threading.RLock())
        try:
            prior = self.backend_uri(room) if restoring else ''
            if room is not None: room.require('radio_play')
            transport = getattr(room, 'transport_call', None)
            if callable(transport):
                pin = getattr(room, '_sonos_transport', None)
                request.transport = pin() if callable(pin) else transport
            item = self.catalog.metadata(item_id)
            self._check_selection(request, reconnect)
            if item_value(item, 'kind') not in ('station', 'custom', 'episode'):
                raise RadioSelectionError('Choose a station or an episode to play')
            finite = item_value(item, 'kind') == 'episode'
            data = item_data(item)
            session = RadioSession(key, item_id, item, '', generation=request.generation, state=state,
                                   selection_generation=reconnect.selection_generation if reconnect else request.generation,
                                   finite=finite, renderer=room, speaker=request.speaker,
                                   title=item_value(item, 'title'), duration=item_value(item, 'duration', None),
                                   retries=retry_count, deferred=restoring, last_position=position or 0,
                                   program=data.get('current_track') or data.get('program', ''))
            fallback = self._station_art(item)
            session.art = self.art.path_for(fallback, revision='station:' + item_id, prefetch=not restoring)
            # HA play_media starts audio immediately. Keep a local selection
            # until Play on such renderers. Sonos can select a URI silently.
            if restoring and request.transport is None:
                with transport_lock:
                    request.guard_dispatch()
                    with self._controls[key], self.lock:
                        self._check_selection(request)
                        if self.backend_uri(room) not in ('', prior):
                            raise _Superseded('The renderer source changed during Radio restoration')
                        session.parked_uri = prior
                        previous = self._install(request, session)
            else:
                formats = getattr(room, 'radio_formats', lambda: ('mp3', 'aac', 'hls', 'wma', 'ogg'))()
                try:
                    streams = self.catalog.resolve(item_id, formats=formats)
                except RadioTimeError as error:
                    if error.code not in ('unavailable', 'format'): raise
                    streams = []
                self._check_selection(request, reconnect)
                convert = not streams and self.transcoder is not None and self.transcoder.available
                if convert:
                    streams = self.catalog.resolve(item_id, formats=('wma', 'hls'))
                if not streams: raise RadioSelectionError('No compatible stream is available')
                with transport_lock:
                    previous = self._start_stream(request, player, session, streams, formats, convert,
                                                  start_index, prior)
        except _Superseded:
            raise
        except (BackendError, RadioTimeError, RadioTranscodeError, ValueError, KeyError, OSError) as error:
            self._check_selection(request)
            if request.dispatched:
                # Even an error may mean the renderer applied the command.
                raise BackendError('Station playback failed: %s' % error) from error
            if isinstance(error, RadioTimeError):
                raise _DirectorySelectionError(str(error), error.code, error.status) from error
            raise RadioSelectionError(str(error)) from error
        finally:
            with self.lock:
                if self._pending.get(key) is request:
                    self._pending.pop(key)
        if previous:
            self._retire(previous)
        if not restoring:
            try:
                self.store.record_history(item.as_dict() if hasattr(item, 'as_dict') else data)
            except (AttributeError, TypeError, ValueError, OSError) as error:
                self.log({'event': 'radio-history-error', 'error': str(error)})
            threading.Thread(target=self.refresh_profile, args=(session,), daemon=True).start()
            if finite:
                if position is None and self.store.settings().get('episode_resume', True):
                    bookmark = getattr(self.store, 'bookmark', lambda _: None)(item_id)
                    position = (bookmark or {}).get('position')
                if position and position > 0:
                    threading.Thread(target=self.resume_episode, args=(session, position), daemon=True).start()
        self.changed(key)
        return session.generation

    def _install(self, request, session):
        # Called under self.lock. Only a successful selection changes ownership.
        self._check_selection(request)
        previous = self.sessions.get(session.room)
        session.started = self.clock()
        session.healthy_since = session.started
        session.profile_pending = not session.deferred
        self.sessions[session.room] = session
        self.play_requests[session.room] = session.generation
        self._pending.pop(session.room)
        self._dispatching.pop(session.room, None)
        return previous

    def _start_stream(self, request, player, session, streams, formats, convert, start_index, prior):
        room, reconnect = request.renderer, request.reconnect
        failure = None
        ordered = list(enumerate(streams))
        start_index %= len(ordered)
        for index, stream in ordered[start_index:] + ordered[:start_index]:
            self._check_selection(request, reconnect)
            raw_url = item_value(stream, 'url')
            if not raw_url or not raw_url.startswith(('http://', 'https://', 'mms://', 'mmsh://')):
                continue
            fmt = item_value(stream, 'format') or urllib.parse.urlsplit(raw_url).path.rsplit('.', 1)[-1].lower()
            can_proxy = self.transcoder is not None and self.transcoder.available
            if convert and fmt not in formats:
                alternatives = (True,)
            elif can_proxy and raw_url.startswith('https://') and getattr(room, 'radio_proxy_https', lambda: False)():
                alternatives = (True, False)
            else:
                alternatives = (False, True) if can_proxy else (False,)
            for proxy in alternatives:
                self._check_selection(request, reconnect)
                session.stream_index, session.transcoded = index, proxy
                installed = False
                try:
                    target = self.transcoder.prepare(raw_url, identity=session.generation) if proxy else raw_url
                    self._check_selection(request, reconnect)
                    session.stream = target
                    md = self.station_metadata(session.item, target, stream_format='mp3' if proxy else fmt)
                    node = self._episode_node(player, session.item, target) if session.finite else None
                    policy = {'InstanceID': '0', 'CurrentURI': radio_uri(session.item_id),
                              'CurrentURIMetaData': md}
                    before = getattr(self.household, 'before_playback_action', None)
                    if room is not None and callable(before) and not session.deferred:
                        intercepted, _ = before(room, 'AVTransport', 'SetAVTransportURI', policy)
                        if intercepted is not None:
                            raise _Superseded('Another playback policy intercepted Radio selection')
                    self._check_selection(request, reconnect)
                    request.guard_dispatch()
                    previous = self._dispatch(request, player, session, md, node, prior)
                    installed = True
                except _Superseded:
                    raise
                except (BackendError, ValueError, RadioTranscodeError) as error:
                    if request.dispatched and (request.transport is not None or request.before_dispatch is not None
                                               or isinstance(error.__cause__, OSError)):
                        if not container_rejected(error, 'SetAVTransportURI'):
                            raise
                    failure = error
                    continue
                finally:
                    if proxy and not installed:
                        self.transcoder.stop(session.generation)
                after = getattr(self.household, 'after_playback_action', None)
                if room is not None and callable(after) and not session.deferred:
                    after(room, 'AVTransport', 'SetAVTransportURI', policy, result={})
                return previous
        raise failure or RadioSelectionError('No supported Radio stream')

    def _dispatch(self, request, player, session, md, node, prior):
        key, room = request.room, request.renderer
        # Stop can run while a backend is blocked. This short gate orders the
        # start of each renderer operation against Stop without holding the
        # household lock or making Stop wait on a pending SetURI reply.
        with self._controls[key], self.lock:
            self._check_selection(request, request.reconnect)
            if session.deferred and self.backend_uri(room) not in ('', prior):
                raise _Superseded('The renderer source changed during Radio restoration')
            self._dispatching[key] = request
            request.dispatched = True
        playing = False
        try:
            uri = session.stream
            if room is None:
                player.state.transport = session.state
            elif request.transport is not None:
                # Direct Sonos AVTransport has two separately acknowledged
                # commands. Never send the second one after Stop or a regroup.
                if node is not None:
                    md = node.res_md
                elif uri.startswith('http://') and not urllib.parse.urlsplit(uri).path.lower().endswith('.wav'):
                    uri = 'x-rincon-mp3radio://' + uri[len('http://'):]
                request.transport('SetAVTransportURI', [('CurrentURI', uri), ('CurrentURIMetaData', md)])
                self._check_selection(request)
                verify = getattr(request.transport, 'verify_selection', None)
                if callable(verify):
                    verify(uri)
                    self._check_selection(request)
                request.guard_dispatch()
                self._check_selection(request)
                if not session.deferred:
                    playing = True
                    request.transport('Play', [('Speed', 1)])
            else:
                playing = True
                if node is not None:
                    play_episode = getattr(room, 'play_episode', None) or room.play_item
                    uri = play_episode(node) or uri
                else:
                    uri = room.play_radio(uri, md) or uri
            with self.lock:
                session.backend_uri = uri
                return self._install(request, session)
        finally:
            with self._controls[key]:
                with self.lock:
                    self._dispatching.pop(key, None)
                    correct = request.halt and playing and self._destination_current(request)
                # A single play_media operation may have taken effect *after*
                # Stop. Correct it before the next radio dispatch can proceed.
                if correct:
                    room.stop()

    def refresh_profile(self, session):
        try:
            with self.lock:
                if not self.is_current(session): return
            item = self.catalog.metadata(session.item_id)
            if item_data(item).get('profile_stale'): return
            with self.lock:
                if self.is_current(session): session.item = item; session.profile_at = self.clock()
            self.refresh(session)
        except Exception as error:
            self.log({'event': 'radio-metadata-error', 'error': str(error)})
        finally:
            with self.lock: session.profile_pending = False

    @staticmethod
    def backend_uri(room):
        if room is None: return ''
        avt = getattr(room, 'avt', None)
        if isinstance(avt, dict) and avt.get('AVTransportURI'): return avt['AVTransportURI']
        attrs = getattr(room, 'attributes', None)
        if isinstance(attrs, dict): return str(attrs.get('media_content_id') or '')
        return ''

    def changed(self, udn):
        player = self.household.by_udn.get(udn)
        if player and getattr(player, 'http_thread', None): player.publish_changed('AVTransport')

    @staticmethod
    def _station_art(item):
        data = item_data(item)
        logo = data.get('logo') or data.get('station_image') or data.get('image') or item_value(item, 'image')
        if logo and logo not in (data.get('current_album_art'), data.get('playing_image'), data.get('song_image')):
            return logo
        return 'radio:fallback'

    def _stream_status(self, session):
        """True for our stream, False for a different source, None if unknown."""
        room = session.renderer
        if room is None:
            return True
        actual = self.backend_uri(room)
        if session.deferred and not session.stream:
            # A stopped cast URL may remain visible until Play. It is never
            # a selected radio stream or a source we can reconnect.
            return False if actual and actual != session.parked_uri else None
        if session.finite:
            avt = getattr(room, 'avt', {})
            track = avt.get('CurrentTrackURI', '') if isinstance(avt, dict) else ''
            if track:
                if not self._matches(session, track): return False
                if not actual or actual.startswith('x-rincon-queue:'): return True
        return self._matches(session, actual) if actual else None

    @staticmethod
    def _matches(session, uri):
        return same_stream_uri(uri, session.stream) or same_stream_uri(uri, session.backend_uri)

    def _owns_stream(self, session):
        return self._destination_current(session) and self._stream_status(session) is True

    def cancel_pending(self, udn, *, wait=True):
        """Withdraw outstanding work without retiring the installed selection.

        Source replacements drain any in-flight renderer command. Pause and
        Stop use wait=False so their handlers can still halt a blocked command.
        """
        key = self.coordinator(udn)
        with self.lock:
            pending = self._pending.pop(key, None)
            dispatch = self._dispatching.get(key)
        # A renderer call already past its final check must finish before the
        # replacing source writes. Lookups never hold this lock.
        if wait and dispatch is not None:
            with self.transport_locks[key]:
                pass
        return pending is not None

    def _retire(self, session):
        try:
            self.save_bookmark(session)
        finally:
            if self.transcoder is not None and session.transcoded:
                self.transcoder.stop(session.generation)

    def _cancel_room(self, key, expected=None):
        with self.lock:
            if expected is not None and self.sessions.get(key) is not expected:
                return
            # A monitor retiring an obsolete session cannot withdraw a newer
            # manual choice still resolving for that destination.
            pending = self._pending.get(key)
            if expected is None or pending is not None and pending.reconnect is expected:
                self._pending.pop(key, None)
                if key in self._dispatching: self._dispatching[key].halt = False
            self.play_requests.pop(key, None)
            session = self.sessions.pop(key, None)
        if session:
            self._retire(session)
            self.changed(key)

    def cancel(self, udn, *, expected=None):
        key = expected.room if expected is not None else self.coordinator(udn)
        self._cancel_room(key, expected)

    def _reconcile_topology(self):
        with self.lock:
            for key, request in list(self._pending.items()):
                if not self._destination_current(request) or self.coordinator(request.origin) != key:
                    self._pending.pop(key)
            moved = [s for s in self.sessions.values() if not self._destination_current(s)]
        for session in moved:
            self._cancel_room(session.room, session)

    def save_bookmark(self, session):
        if not session.finite or not self.store.settings().get('episode_resume', True): return
        if not self._destination_current(session): return
        self._commit_bookmark(session)

    def _commit_bookmark(self, session):
        duration = session.duration if session.duration and session.duration > 0 else None
        if duration is not None and session.last_position >= max(0, duration - 2):
            clear = getattr(self.store, 'clear_bookmark', None)
            if clear: clear(session.item_id)
            session.bookmark_at = self.clock()
            return
        writer = getattr(self.store, 'set_bookmark', None)
        if writer and session.last_position > 0:
            writer(session.item_id, session.last_position, duration)
            session.bookmark_at = self.clock()

    def resume_episode(self, session, position):
        room = session.renderer
        if room is None: return
        for _ in range(4):
            if self.stop_event.wait(0.5): return
            with self.transport_locks[session.room]:
                with self.lock:
                    if (not self.is_current(session) or session.room in self._pending
                            or not self._request_current(session.room, session.generation)):
                        return
                if not room.supports('seek') or not self._owns_stream(session): continue
                with self.lock:
                    if not self.is_current(session) or not self._request_current(session.room, session.generation):
                        return
                try:
                    room.seek(position)
                    return
                except BackendError:
                    continue

    def _halt(self, udn, action):
        key = self.coordinator(udn)
        with self.lock:
            control = self._controls.setdefault(key, threading.RLock())
        with control:
            with self.lock:
                self._pending.pop(key, None)
                dispatch = self._dispatching.get(key)
                session = self.sessions.get(key)
                if session is None and dispatch is None:
                    return None
                if dispatch is not None:
                    dispatch.halt = True
                self.play_requests.pop(key, None)
                room = (session or dispatch).renderer
            if not self._destination_current(session or dispatch):
                self._reconcile_topology()
                return None
            deferred = session is not None and session.deferred and dispatch is None
            finite = session is not None and session.finite
            if finite and room is not None and not deferred and dispatch is None and self._owns_stream(session):
                position = room.position()
                with self.lock:
                    if self.is_current(session) and self._owns_stream(session):
                        session.last_position = position
            paused = (action == 'Pause' and finite and dispatch is None
                      and (deferred or room is not None and room.supports('pause')))
            if not self._destination_current(session or dispatch):
                self._reconcile_topology()
                raise _Superseded('Radio destination changed')
            if room is not None and not deferred:
                if paused: room.pause()
                else: room.stop()
            if session is None:
                return {}
            with self.lock:
                if not self.is_current(session): return {}
                session.state = 'PAUSED_PLAYBACK' if paused else 'STOPPED'
                session.retry_at = 0
                if dispatch is not None: session.deferred = True
                if not paused and session.transcoded: session.revoked = True
            self.save_bookmark(session)
            if self.transcoder is not None and session.revoked:
                self.transcoder.stop(session.generation)
            self.changed(key)
            return {}

    def transport_action(self, state, service, action, args):
        udn = state.config.udn
        if service != 'AVTransport': return None
        uri = args.get('CurrentURI') or args.get('EnqueuedURI', '')
        if action in ('SetAVTransportURI', 'AddURIToQueue') and self.owns(uri):
            item_id = radio_id(uri)
            # Live AddURIToQueue selects the station directly. Register it
            # before the first directory read, just like SetAVTransportURI.
            if action == 'AddURIToQueue' and item_id.startswith('episode:'):
                player = self.player(udn)
                room = player.state.backend
                if room is None: raise BackendError('No queue playback backend')
                item = self.catalog.metadata(item_id)
                streams = self.catalog.resolve(item_id, formats=('mp3', 'aac'))
                if not streams: raise RadioSelectionError('No compatible episode stream is available')
                node = self._episode_node(player, item, item_value(streams[0], 'url'))
                if self.player(udn) is not player or player.state.backend is not room:
                    raise _Superseded('Radio queue destination changed')
                return room.enqueue_item(node, args.get('EnqueueAsNext') in ('1', 'true'))
            self.play(udn, item_id)
            return {'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '1'} \
                if action == 'AddURIToQueue' else {}
        if action == 'SetAVTransportURI':
            return None  # Release the old source only after the ordinary route succeeds.
        if action in ('Stop', 'Pause'):
            return self._halt(udn, action)
        session = self.session(udn)
        if session is None: return None
        if action == 'Play':
            if session.revoked or session.deferred:
                self.play(udn, session.item_id, position=session.last_position if session.finite else None)
            elif session.finite and session.renderer is not None:
                with self.transport_locks[session.room], self._controls[session.room]:
                    with self.lock:
                        if (not self.is_current(session) or session.room in self._pending
                                or not self._owns_stream(session)):
                            raise _Superseded('The episode is no longer selected')
                    session.renderer.play()
                    with self.lock:
                        if self.is_current(session):
                            session.state = 'PLAYING'
                            self.play_requests[session.room] = session.generation
                    self.changed(session.room)
            elif session.state != 'PLAYING': self.play(udn, session.item_id)
            return {}
        if action in ('Seek', 'Next', 'Previous') and not session.finite:
            raise BackendError('Live radio does not support seeking or skipping')
        return None

    def after_transport_action(self, udn, service, action, args):
        """Release an overlay after a successful ordinary source/track selection.

        udn is the coordinator captured before dispatch; a group operation may
        have changed the household mapping by the time its backend acknowledges.
        Failed or denied selections never reach this hook.
        """
        if service != 'AVTransport': return
        uri = args.get('CurrentURI', '')
        if (action == 'BecomeCoordinatorOfStandaloneGroup'
                or action == 'SetAVTransportURI' and str(uri).startswith('x-rincon:')):
            self._reconcile_topology()
            return
        with self.lock: session = self.sessions.get(udn)
        replacement = action == 'SetAVTransportURI' and not self.owns(uri)
        skipped = session is not None and session.finite and (
            action in ('Next', 'Previous') or action == 'Seek' and args.get('Unit') == 'TRACK_NR')
        if replacement or skipped: self._cancel_room(udn)

    def refresh(self, session):
        with self.lock:
            if not self.is_current(session): return
        if not self._destination_current(session):
            self._cancel_room(session.room, session)
            return
        room = session.renderer
        if room is None: return
        status = self._stream_status(session)
        if status is False:
            # During an acknowledged retune, the renderer can already show
            # our next URI while the installed session still names the old one.
            with self.lock:
                if session.room in self._dispatching: return
            if session.settled(self.clock()):
                self._cancel_room(session.room, session)
            return
        with self.lock:
            if (session.deferred or session.revoked or session.room in self._dispatching
                    or not self._request_current(session.room, session.generation)):
                return
        if session.finite and not status: return
        track = room.track()
        reported_state = getattr(room, 'transport', None)
        failed = self._transport_failed(room)
        position = room.position() if session.finite and self._owns_stream(session) else None
        bookmark_due = (position is not None and self.clock() - session.bookmark_at > 20
                        and self.store.settings().get('episode_resume', True))
        # Both position() and the cross-process settings read may block.
        # Recheck room and track before committing a new position.
        if not self._destination_current(session):
            self._cancel_room(session.room, session)
            return
        changed = False
        with self.lock:
            if (not self.is_current(session) or not self._request_current(session.room, session.generation)
                    or session.room in self._dispatching):
                return
            if session.finite and (position is None or not self._owns_stream(session)):
                return
            if (reported_state in ('PLAYING', 'STOPPED', 'PAUSED_PLAYBACK', 'TRANSITIONING')
                    and not failed and self.clock() - session.started > 2):
                state = 'STOPPED' if not session.finite and reported_state == 'PAUSED_PLAYBACK' else reported_state
                if state != session.state:
                    session.state = state
                    changed = True
            if session.finite:
                if track and len(track) > 4 and track[4] and track[4] > 0:
                    session.duration = track[4]
                session.last_position = position
                if bookmark_due: self._commit_bookmark(session)
            item = session.item
        data = item_data(item)
        station = item_value(item, 'title')
        program = data.get('current_track') or data.get('program') or data.get('current_show') or ''
        title = artist = album = art = ''
        if track and track[0] not in (station, session.stream, 'Internet Radio', 'Radio'):
            title, artist, album, art = track[:4]
            if not artist and ' - ' in title: artist, title = title.split(' - ', 1)
        supplied_title, supplied_artist, supplied_album = song_fields(data)
        supplied_art = data.get('current_album_art') or data.get('playing_image') or data.get('song_image')
        if not title:
            title, artist, album, art = supplied_title, supplied_artist, supplied_album, supplied_art
        elif (artist and CoverLookup.normal(supplied_title) == CoverLookup.normal(title)
              and CoverLookup.normal(supplied_artist) == CoverLookup.normal(artist)):
            art = supplied_art or art
        identity = (title or '', artist or '', album or '')
        fallback = self._station_art(item)
        if not art and session.cover_identity == identity and session.cover_art: image = session.cover_art
        elif art and art.startswith('/art/'):
            backend_art = getattr(getattr(room, 'backend', None), 'art', None)
            if backend_art is not None and isinstance(self.art, RadioArtStore):
                source = self.art.backend.backend_picture(backend_art, art)
                image = self.art.path_for(source, revision=repr(identity), fallback=fallback)
            else: image = art
        else: image = self.art.path_for(art or fallback, revision=repr(identity) if title else session.item_id,
                                       fallback=fallback if art else None)
        with self.lock:
            if (not self.is_current(session) or session.item is not item or not self._destination_current(session)
                    or not self._request_current(session.room, session.generation)):
                return
            if art:
                session.cover_identity, session.cover_art = identity, image
            if session.song_identity != identity or session.art != image or session.program != program:
                session.program = program
                session.song_identity = identity
                session.title, session.artist, session.album = title or station, artist or '', album or ''
                session.art = image; changed = True
        if changed:
            self.changed(session.room)
            settings = self.store.settings()
            if (title and artist and not art and session.cover_identity != identity
                    and settings.get('cover_lookup', True)):
                threading.Thread(target=self.lookup_cover, args=(session, identity), daemon=True).start()

    def lookup_cover(self, session, identity):
        title, artist, album = identity
        url = self.covers.lookup(artist, title, album)
        if not url: return
        fallback = self._station_art(session.item)
        image = self.art.path_for(url, revision=repr(identity), fallback=fallback)
        with self.lock:
            if (not self.is_current(session) or session.song_identity != identity
                    or session.cover_identity == identity and session.cover_art):
                return
            session.art = image
            session.cover_identity, session.cover_art = identity, image
        self.changed(session.room)

    @staticmethod
    def _transport_failed(room):
        avt = getattr(room, 'avt', {})
        attrs = getattr(room, 'attributes', {})
        return (isinstance(avt, dict) and avt.get('TransportStatus') in ('ERROR_OCCURRED', 'ERROR')
                or isinstance(attrs, dict) and bool(attrs.get('media_error')))

    def _reconnect(self, session):
        with self.lock:
            if (not self.is_current(session) or session.room in self._pending
                    or not self._request_current(session.room, session.generation)
                    or not self._destination_current(session)):
                return
            status = self._stream_status(session)
            # A backend may clear its media ID when the stream fails. Once
            # startup has settled, honor Stop without retuning an unknown URI.
            stopped = (status is None and getattr(session.renderer, 'transport', None) == 'STOPPED'
                       and session.settled(self.clock()))
            if stopped or session.retries >= len(RETRY_DELAYS):
                session.state = 'STOPPED'
                session.retry_at = 0
                exhausted = True
            elif status is not True:
                return
            else:
                exhausted = False
                if not session.retry_at:
                    session.retry_at = self.clock() + RETRY_DELAYS[session.retries]
                if self.clock() < session.retry_at: return
                session.retries += 1
        if exhausted:
            self.changed(session.room)
            return
        try:
            self.play(session.room, session.item_id, start_index=session.stream_index + 1,
                      retry_count=session.retries, reconnect=session)
        except Exception:
            with self.lock:
                if self.is_current(session) and self._request_current(session.room, session.generation):
                    if session.retries < len(RETRY_DELAYS):
                        session.retry_at = self.clock() + RETRY_DELAYS[session.retries]
                    else:
                        session.state = 'STOPPED'
                        exhausted = True
            if exhausted: self.changed(session.room)
            raise

    def _monitor(self, session):
        self.refresh(session)
        with self.lock:
            if (not self.is_current(session) or session.room in self._dispatching
                    or not self._destination_current(session)
                    or not self._request_current(session.room, session.generation) or session.deferred):
                return
            now = self.clock()
            profile = now - session.profile_at > 60 and not session.profile_pending
            if profile:
                session.profile_pending, session.profile_at = True, now
        if profile:
            threading.Thread(target=self.refresh_profile, args=(session,), daemon=True).start()
        failed = self._transport_failed(session.renderer)
        if not failed:
            with self.lock:
                session.retry_at = 0
                if session.state == 'PLAYING' and self._owns_stream(session):
                    if session.healthy_since is None:
                        session.healthy_since = now
                    elif now - session.healthy_since >= RECOVERY_SECONDS:
                        session.retries = 0
                else:
                    session.healthy_since = None
            return
        with self.lock:
            session.healthy_since = None
            if not self.is_current(session) or session.state != 'PLAYING': return
        if self.store.settings().get('automatic_reconnect', True):
            self._reconnect(session)
        else:
            with self.lock:
                if not self.is_current(session) or session.state != 'PLAYING': return
                session.state = 'STOPPED'
                session.retry_at = 0
            self.changed(session.room)

    def run(self):
        while not self.stop_event.wait(2):
            with self.lock: sessions = list(self.sessions.values())
            for session in sessions:
                try:
                    self._monitor(session)
                except Exception as error: self.log({'event': 'radio-refresh-error', 'error': str(error)})

    def values(self, udn, values, base_url=''):
        session = self.session(udn)
        if not session: return values
        with self.lock:
            if not self.is_current(session): return values
            uri = radio_uri(session.item_id)
            art = base_url + session.art if session.art.startswith('/') else session.art
            revision = track_revision(session.item_id, session.title, session.artist, session.album, session.duration)
            current_uri = uri + '?track=' + revision
            md = didl(session.title, session.artist, session.album, art, session.duration,
                      uri=current_uri, item_id='radio:' + revision)
            if session.artist:
                md = md.replace('</item>', '<r:streamContent>%s</r:streamContent></item>' % html.escape(
                    session.artist + ' - ' + session.title))
            if session.program:
                md = md.replace('</item>', '<r:radioShowMd>%s</r:radioShowMd></item>' % html.escape(session.program))
            station_md = self.station_metadata(session.item, uri)
            # ContentSource omits art without an ArtStore; insert the already-proxied URI.
            if art: station_md = station_md.replace('</item>', '<upnp:albumArtURI>%s</upnp:albumArtURI></item>' % html.escape(art))
            duration = (hms(session.duration) if session.duration and session.duration > 0 else
                        values.get('CurrentTrackDuration') or values.get('TrackDuration') or 'NOT_IMPLEMENTED') \
                if session.finite else 'NOT_IMPLEMENTED'
            room = session.renderer
            if session.deferred: actions = 'Play,Stop'
            elif session.finite and room is not None: actions = room.transport_actions()
            else:
                actions = 'Play' + (',Stop' if room is None or room.supports('stop') else '')
            updated = dict(values)
            updated.update(TransportState=session.state, CurrentTransportState=session.state,
                           AVTransportURI=uri, CurrentURI=uri,
                           AVTransportURIMetaData=station_md, CurrentURIMetaData=station_md,
                           CurrentTrackURI=current_uri, TrackURI=current_uri,
                           CurrentTrackMetaData=md, TrackMetaData=md,
                           CurrentTrackDuration=duration, TrackDuration=duration,
                           CurrentMediaDuration='0:00:00', MediaDuration='0:00:00',
                           NumberOfTracks='1', NrTracks='1', CurrentTrack='1', Track='1',
                           CurrentPlayMode='NORMAL', PlayMode='NORMAL',
                           CurrentTransportActions=actions, Actions=actions)
            if session.finite:
                for key in ('NumberOfTracks', 'NrTracks', 'CurrentTrack', 'Track', 'CurrentPlayMode', 'PlayMode'):
                    if key in values: updated[key] = values[key]
            if not session.finite: updated.update(RelTime='NOT_IMPLEMENTED', AbsTime='NOT_IMPLEMENTED')
            elif session.deferred: updated.update(RelTime=hms(session.last_position), AbsTime=hms(session.last_position))
            return updated
