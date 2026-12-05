"""AirPlay 2 cast session coordinator for virtual ZonePlayers.

Bridges per-room AirPlay 2 receivers (cast_airplay.py) and live HTTP WAV/MP3
streams (cast_stream.py) onto both real speakers (Sonos S1 via group coordinator
or Home Assistant Sonos / non-Sonos media players) and the CR100 virtual
ZonePlayer overlay (metadata, cover art, progress clock, transport controls,
and bidirectional volume sync).
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import html
import json
from pathlib import Path
import threading
import time
import uuid

from backends import ArtStore, BackendError, didl, hms, track_revision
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

CAST_URI_PREFIX = 'x-cr100-airplay://'
TAKEOVER_GRACE = 8.0          # s before checking if speaker switched away from our stream URL
PAUSE_PARK_SECONDS = 10.0     # s paused before stopping idle HTTP stream to speaker
VOLUME_ECHO_WINDOW = 1.5      # s to suppress volume feedback loops between AirPlay & speaker
PROGRESS_JUMP_SECONDS = 2.5   # s delta from interpolated clock that triggers CR100 bar reset
TRANSITION_PULSE = 0.25       # s TRANSITIONING pulse so CR100 restarts its progress bar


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
    mime = 'audio/mpeg' if fmt == 'mp3' else 'audio/wav'
    md = didl(title or 'AirPlay', artist, album, art_url, None, uri=uri, item_id='-1')
    return md.replace('protocolInfo="http-get:*:audio/mpeg:*"',
                      'protocolInfo="http-get:*:%s:*"' % mime, 1)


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
    state: str = 'PLAYING'      # PLAYING, PAUSED_PLAYBACK, TRANSITIONING, STOPPED
    speaker_playing: bool = False
    paused_at: float | None = None
    title: str = ''
    artist: str = ''
    album: str = ''
    client_name: str = ''
    client_ip: str = ''
    art_path: str = ''          # relative /art/<key>.jpg for CR100
    lan_art_url: str = ''       # http://<lan>:<port>/cast/art/<key>.jpg for Sonos/HA
    duration: float | None = None
    position: float = 0.0
    position_at: float = 0.0
    transition_until: float = 0.0
    last_airplay_vol: tuple | None = None      # (percent, muted, monotonic)
    last_speaker_vol: tuple | None = None      # (percent, muted, monotonic)
    remote_capable: bool = True
    closed: bool = False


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
        self.sessions = {}          # coordinator_udn -> CastSession
        self.by_room = {}           # room_key -> CastSession
        self.stop_event = threading.Event()
        self.thread = None
        self._listener_backends = []
        self._room_specs = []
        self.revision = 0

    def start(self, room_specs=None):
        if room_specs is not None:
            self._room_specs = list(room_specs)
        for backend in set(getattr(self.household, 'backends', {}).values()):
            if backend not in self._listener_backends:
                cb = lambda room_id, b=backend: self._on_backend_changed(b.name, room_id)
                backend.listeners.append(cb)
                self._listener_backends.append((backend, cb))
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

    def _pulse_transition(self, session):
        """Briefly report TRANSITIONING -> PLAYING so CR100 resets its progress bar."""
        now = self.clock()
        with self.lock:
            if session.closed or session.state != 'PLAYING':
                return
            session.transition_until = now + TRANSITION_PULSE
            coord = session.coordinator_udn
        self._publish_group(coord)

        def finish():
            if self.stop_event.wait(TRANSITION_PULSE + 0.05):
                return
            with self.lock:
                if session.closed:
                    return
                session.transition_until = 0.0
                coord_now = session.coordinator_udn
            self._publish_group(coord_now)

        threading.Thread(target=finish, name='cast-transition', daemon=True).start()

    # --- receiver callbacks (from AirPlayManager) ------------------------------
    def on_pcm(self, key, data):
        """Route live PCM to an active session; discard trailing bytes after Stop/takeover."""
        with self.lock:
            session = self.by_room.get(key)
        if session is not None and not session.closed:
            session.feed.write(data)

    def on_event(self, key, kind, payload):
        if kind == 'session_start':
            self._ensure_session(key)
            return
        if kind == 'session_end':
            self.end_room(key, stop_speaker=True, drop_airplay=False)
            return
        with self.lock:
            session = self.by_room.get(key)
        if session is None or session.closed:
            if kind in ('metadata', 'artwork', 'client', 'resume', 'volume', 'progress'):
                session = self._ensure_session(key)
            else:
                return
        if session is None or session.closed:
            return

        if kind == 'flush':
            session.feed.flush()
            return
        if kind == 'resume':
            was_paused = False
            with self.lock:
                was_paused = session.state != 'PLAYING'
                session.state = 'PLAYING'
                session.paused_at = None
                session.position_at = self.clock()
                needs_speaker = not session.speaker_playing
            if needs_speaker:
                threading.Thread(target=self._start_speaker, args=(session,), daemon=True).start()
            if was_paused:
                self._pulse_transition(session)
            else:
                self._publish_group(session.coordinator_udn)
            return
        if kind == 'client':
            changed = False
            with self.lock:
                if payload.get('name') and payload['name'] != session.client_name:
                    session.client_name = payload['name']
                    changed = True
                if payload.get('ip'):
                    session.client_ip = payload['ip']
            if changed:
                self._publish_group(session.coordinator_udn)
            return
        if kind == 'metadata':
            track_changed = False
            with self.lock:
                old = (session.title, session.artist, session.album)
                for field in ('title', 'artist', 'album'):
                    if field in payload:
                        setattr(session, field, payload[field] or '')
                new = (session.title, session.artist, session.album)
                if new != old:
                    track_changed = True
                    # Reset position clock when a brand-new track arrives before prgr
                    if new[0] and new[0] != old[0]:
                        session.position = 0.0
                        session.position_at = self.clock()
            if track_changed:
                self._pulse_transition(session)
            return
        if kind == 'artwork':
            raw = payload.get('data') or b''
            if not raw:
                return
            art_path, jpeg = self.art.store_bytes(raw)
            if not art_path:
                return
            art_key = art_path.rsplit('/', 1)[-1].removesuffix('.jpg')
            try:
                lan_url = self.streamer.put_art(art_key, jpeg) if self.streamer is not None else ''
            except CastStreamError:
                lan_url = ''
            with self.lock:
                if session.closed:
                    return
                session.art_path = art_path
                session.lan_art_url = lan_url
                coord = session.coordinator_udn
            self._publish_group(coord)
            return
        if kind == 'progress':
            now = self.clock()
            pos = float(payload.get('position') or 0.0)
            dur = payload.get('duration')
            jumped = False
            with self.lock:
                old_dur = session.duration
                interp = self._interpolated_position(session, now)
                if abs(pos - interp) > PROGRESS_JUMP_SECONDS or (dur != old_dur and dur):
                    jumped = True
                session.position = pos
                session.duration = float(dur) if dur and dur > 0 else None
                session.position_at = now
                coord = session.coordinator_udn
            if jumped:
                self._pulse_transition(session)
            else:
                self._publish_group(coord)
            return
        if kind == 'volume':
            if not self.volume_sync:
                return
            db = payload.get('airplay_db')
            percent, muted = airplay_db_to_percent(db, max_volume=self.max_volume)
            self._apply_airplay_volume(session, percent, muted)
            return

    def _ensure_session(self, key):
        player = self._player_for_room_key(key)
        if player is None:
            return None
        coord_udn = self.coordinator(player.config.udn)
        fmt = self.room_formats.get(key) or self.default_format
        with self.lock:
            existing = self.by_room.get(key)
            if existing is not None and not existing.closed and existing.coordinator_udn == coord_udn:
                return existing
            old_coord = self.sessions.get(coord_udn)
            old_room = self.by_room.get(key)
        if old_coord is not None and old_coord is not old_room:
            self._teardown_session(old_coord, stop_speaker=False, drop_airplay=True)
        if old_room is not None:
            self._teardown_session(old_room, stop_speaker=False, drop_airplay=False)
        # Cancel any active Radio overlay on this coordinator so AirPlay cleanly owns it.
        radio = getattr(self.household, 'radio_playback', None)
        if radio is not None:
            radio.cancel(coord_udn)
        feed = PcmFeed()
        token = self.streamer.register(feed)
        try:
            url = self.streamer.url(token, fmt=fmt)
        except CastStreamError as error:
            self.streamer.unregister(token)
            self.log({'event': 'airplay-stream-unavailable', 'room': key, 'error': str(error)})
            return None
        now = self.clock()
        remote_ok = True
        if self.manager is not None:
            probe = self.manager.probe()
            remote_ok = bool(probe.get('dbus', True))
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
            position_at=now,
            remote_capable=remote_ok,
        )
        with self.lock:
            self.sessions[coord_udn] = session
            self.by_room[key] = session
        self.log({'event': 'airplay-session-started', 'room': key, 'coordinator': coord_udn,
                  'format': fmt, 'url': url})
        threading.Thread(target=self._start_speaker, args=(session,), daemon=True).start()
        self._publish_group(coord_udn)
        return session

    def _start_speaker(self, session):
        with self.lock:
            if session.closed:
                return
            coord_udn = session.coordinator_udn
            url = session.stream_url
            fmt = session.stream_format
            label = f'AirPlay · {session.client_name}' if session.client_name else 'AirPlay'
            art_url = session.lan_art_url
        player = self.household.by_udn.get(coord_udn)
        if player is None:
            return
        room = player.state.backend
        if room is None:
            player.state.transport = 'PLAYING'
            with self.lock:
                session.speaker_playing = True
            self._publish_group(coord_udn)
            return
        # Notify playback policies (e.g. Spotify Autoplay) that another source took over.
        before = getattr(self.household, 'before_playback_action', None)
        md = cast_didl(label, '', 'AirPlay', art_url, uri=url, fmt=fmt)
        policy_args = {'InstanceID': '0', 'CurrentURI': url, 'CurrentURIMetaData': md}
        if callable(before):
            try:
                before(room, 'AVTransport', 'SetAVTransportURI', policy_args)
            except Exception:
                pass
        try:
            self._wake_ha_room(room)
            if hasattr(room, 'play_radio'):
                room.play_radio(url, md)
            elif hasattr(room, 'play_uri'):
                room.play_uri(url, 'music')
            else:
                raise BackendError('Room does not support HTTP stream playback')
            with self.lock:
                session.speaker_playing = True
            after = getattr(self.household, 'after_playback_action', None)
            if callable(after):
                try:
                    after(room, 'AVTransport', 'SetAVTransportURI', policy_args, result={})
                except Exception:
                    pass
        except Exception as error:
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

    def _stop_speaker(self, session):
        player = self.household.by_udn.get(session.coordinator_udn)
        if player is None:
            return
        room = player.state.backend
        if room is None:
            player.state.transport = 'STOPPED'
            return
        try:
            room.stop()
        except Exception:
            try:
                room.pause()
            except Exception:
                pass

    def _teardown_session(self, session, *, stop_speaker=False, drop_airplay=False):
        with self.lock:
            if session.closed:
                return
            session.closed = True
            session.state = 'STOPPED'
            session.speaker_playing = False
            if self.sessions.get(session.coordinator_udn) is session:
                self.sessions.pop(session.coordinator_udn, None)
            if self.by_room.get(session.room_key) is session:
                self.by_room.pop(session.room_key, None)
        if self.streamer is not None:
            self.streamer.unregister(session.stream_token)
        else:
            session.feed.close()
        if drop_airplay and self.manager is not None:
            threading.Thread(target=self.manager.drop_session, args=(session.room_key,), daemon=True).start()
        if stop_speaker:
            threading.Thread(target=self._stop_speaker, args=(session,), daemon=True).start()
        self._publish_group(session.coordinator_udn)

    def end_room(self, key, *, stop_speaker=True, drop_airplay=False):
        with self.lock:
            session = self.by_room.get(key)
        if session is not None:
            self._teardown_session(session, stop_speaker=stop_speaker, drop_airplay=drop_airplay)

    def cancel(self, udn, *, expected=None, stop_speaker=False, drop_airplay=True):
        coord = expected.coordinator_udn if expected is not None else self.coordinator(udn)
        with self.lock:
            session = self.sessions.get(coord)
            if session is None or (expected is not None and session is not expected):
                return
        self._teardown_session(session, stop_speaker=stop_speaker, drop_airplay=drop_airplay)

    # --- volume sync -----------------------------------------------------------
    def _apply_airplay_volume(self, session, percent, muted):
        now = self.clock()
        with self.lock:
            pushed = session.last_speaker_vol
            if pushed is not None and now - pushed[2] < VOLUME_ECHO_WINDOW:
                if pushed[1] == muted and abs(pushed[0] - percent) <= 2:
                    return
            session.last_airplay_vol = (percent, muted, now)
            coord_udn = session.coordinator_udn

        def apply():
            try:
                members = [p for p in self.household.members(coord_udn) if p.state.backend]
                if not members:
                    return
                if len(members) > 1:
                    self.household.group_action(coord_udn, 'SetGroupMute', {'DesiredMute': '1' if muted else '0'})
                    if not muted:
                        self.household.group_action(coord_udn, 'SetGroupVolume', {'DesiredVolume': str(percent)})
                else:
                    room = members[0].state.backend
                    if room.supports('mute'):
                        room.set_mute(muted)
                    if not muted and room.supports('volume'):
                        room.set_volume(percent)
            except Exception as error:
                self.log({'event': 'airplay-volume-apply-failed', 'room': session.room_key, 'error': str(error)})

        threading.Thread(target=apply, name='airplay-vol-in', daemon=True).start()

    def _on_backend_changed(self, backend_name, room_id):
        if not self.volume_sync or self.manager is None:
            return
        player = self.household.by_ref.get((backend_name, room_id))
        if player is None:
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
    def _interpolated_position(self, session, now=None):
        now = self.clock() if now is None else now
        elapsed = max(0.0, now - session.position_at) if session.state == 'PLAYING' else 0.0
        pos = session.position + elapsed
        if session.duration and session.duration > 0:
            return min(pos, session.duration)
        return pos

    def values(self, udn, values, base_url=''):
        session = self.session(udn)
        if session is None:
            return values
        now = self.clock()
        with self.lock:
            if session.closed:
                return values
            title = session.title or session.client_name or 'AirPlay'
            artist = session.artist or (session.client_name if session.title else '')
            album = session.album or 'AirPlay'
            duration = session.duration
            position = self._interpolated_position(session, now)
            art = (base_url + session.art_path) if (base_url and session.art_path.startswith('/')) else session.art_path
            uri = CAST_URI_PREFIX + session.session_id
            revision = track_revision(uri, title, artist, album, duration)
            track_uri = uri + '/' + revision
            md = didl(title, artist, album, art, duration, uri=track_uri, item_id='airplay:' + revision)
            context_title = f'AirPlay · {session.client_name}' if session.client_name else 'AirPlay'
            context_md = didl(context_title, '', '', art, None, uri=uri, item_id='airplay-src:' + session.session_id)
            state = 'TRANSITIONING' if (session.state == 'PLAYING' and now < session.transition_until) else session.state
            actions = 'Play,Stop,Pause,Next,Previous' if session.remote_capable else 'Play,Stop,Pause'
            dur_str = hms(duration) if duration and duration > 0 else '0:00:00'
            rel_str = hms(position) if (duration and duration > 0) or position > 0 else '0:00:00'

        updated = dict(values)
        updated.update(
            TransportState=state, CurrentTransportState=state,
            AVTransportURI=uri, CurrentURI=uri,
            AVTransportURIMetaData=context_md, CurrentURIMetaData=context_md,
            CurrentTrackURI=track_uri, TrackURI=track_uri,
            CurrentTrackMetaData=md, TrackMetaData=md,
            CurrentTrackDuration=dur_str, TrackDuration=dur_str,
            CurrentMediaDuration='0:00:00', MediaDuration='0:00:00',
            RelTime=rel_str, AbsTime='NOT_IMPLEMENTED',
            NumberOfTracks='1', NrTracks='1', CurrentTrack='1', Track='1',
            CurrentPlayMode='NORMAL', PlayMode='NORMAL',
            CurrentTransportActions=actions, Actions=actions,
        )
        return updated

    def transport_action(self, state, service, action, args):
        if service != 'AVTransport':
            return None
        udn = state.config.udn
        session = self.session(udn)
        if session is None:
            return None
        if action in ('SetAVTransportURI', 'AddURIToQueue'):
            return None   # Let normal Sonos/HA/Radio/Spotify handle it; after_transport_action drops AirPlay.
        if action == 'Seek' and args.get('Unit') == 'TRACK_NR':
            return None   # User selected a track from Sonos Q:0; let Sonos take over.
        if action == 'Seek':
            raise BackendError('AirPlay does not support seeking from the controller')
        if action == 'Stop':
            if self.manager is not None:
                threading.Thread(target=self.manager.remote_command, args=(session.room_key, 'stop'), daemon=True).start()
            self._teardown_session(session, stop_speaker=True, drop_airplay=True)
            return {}
        if action == 'Pause':
            now = self.clock()
            with self.lock:
                session.position = self._interpolated_position(session, now)
                session.position_at = now
                session.state = 'PAUSED_PLAYBACK'
                session.paused_at = now
                session.transition_until = 0.0
            session.feed.flush()
            if self.manager is not None:
                threading.Thread(target=self.manager.remote_command, args=(session.room_key, 'pause'), daemon=True).start()
            self._publish_group(session.coordinator_udn)
            return {}
        if action == 'Play':
            now = self.clock()
            with self.lock:
                session.state = 'PLAYING'
                session.paused_at = None
                session.position_at = now
                needs_speaker = not session.speaker_playing
            if needs_speaker:
                threading.Thread(target=self._start_speaker, args=(session,), daemon=True).start()
            if self.manager is not None:
                threading.Thread(target=self.manager.remote_command, args=(session.room_key, 'play'), daemon=True).start()
            self._pulse_transition(session)
            return {}
        if action in ('Next', 'Previous'):
            if not session.remote_capable:
                raise BackendError('AirPlay remote control is unavailable')
            now = self.clock()
            session.feed.flush()
            with self.lock:
                session.position = 0.0
                session.position_at = now
            if self.manager is not None:
                cmd = 'next' if action == 'Next' else 'previous'
                threading.Thread(target=self.manager.remote_command, args=(session.room_key, cmd), daemon=True).start()
            self._pulse_transition(session)
            return {}
        return None

    def after_transport_action(self, coordinator_udn, service, action, args):
        if service != 'AVTransport':
            return
        session = self.session(coordinator_udn)
        if session is None:
            return
        replacement = action == 'SetAVTransportURI' and not str(args.get('CurrentURI', '')).startswith('x-rincon:')
        jumped_queue = action == 'Seek' and args.get('Unit') == 'TRACK_NR'
        radio = getattr(self.household, 'radio_playback', None)
        radio_took_over = (radio is not None and radio.session(coordinator_udn) is not None)
        if replacement or jumped_queue or radio_took_over:
            self.cancel(coordinator_udn, expected=session, stop_speaker=False, drop_airplay=True)

    # --- background monitor (external takeover & idle pause park) --------------
    @staticmethod
    def _backend_uri(room):
        if room is None:
            return ''
        avt = getattr(room, 'avt', None)
        if isinstance(avt, dict):
            return avt.get('AVTransportURI', '')
        attrs = getattr(room, 'attributes', None)
        if isinstance(attrs, dict):
            return str(attrs.get('media_content_id') or '')
        return ''

    def _check_session(self, session):
        now = self.clock()
        with self.lock:
            if session.closed:
                return
            coord_udn = session.coordinator_udn
            expected_url = session.stream_url
            started = session.started_at
            paused_at = session.paused_at
            speaker_playing = session.speaker_playing
            state = session.state
        # Follow topology changes: if the target room moved to a new coordinator, move session key.
        current_coord = self.coordinator(session.target_udn)
        if current_coord != coord_udn:
            with self.lock:
                if not session.closed and self.sessions.get(coord_udn) is session:
                    self.sessions.pop(coord_udn, None)
                    session.coordinator_udn = current_coord
                    self.sessions[current_coord] = session
            self._publish_group(coord_udn)
            self._publish_group(current_coord)
            coord_udn = current_coord
        # Park speaker stream after prolonged pause so we don't stream silence indefinitely.
        if state == 'PAUSED_PLAYBACK' and speaker_playing and paused_at is not None and now - paused_at >= PAUSE_PARK_SECONDS:
            with self.lock:
                session.speaker_playing = False
            self._stop_speaker(session)
            return
        # Detect external takeover (Sonos S1 app / Spotify Connect / alarm switched the speaker's URI).
        room = self.room(coord_udn)
        if room is None or not speaker_playing or now - started < TAKEOVER_GRACE:
            return
        actual = self._backend_uri(room)
        if actual and actual != expected_url:
            self.log({'event': 'airplay-external-takeover', 'room': session.room_key, 'new_uri': actual})
            self.cancel(coord_udn, expected=session, stop_speaker=False, drop_airplay=True)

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
