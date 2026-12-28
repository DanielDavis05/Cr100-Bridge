"""Production bindings for global alarms, Radio and actual household backends.

``attach_alarms`` constructs but does not start the scheduler. The player process
owns start/close; a separate web process uses RadioAlarmProvider with an executor-
free AlarmService and its persisted command queue. No live Spotify adapter is
installed here: another provider can resolve queue requests through this executor.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import socket
import struct
import threading
import time
from urllib.parse import unquote, urlsplit
import uuid
import wave

from alarms import (AlarmError, AlarmMediaRef, AlarmProviderRegistry, AlarmService,
                    AlarmStore, CallbackAlarmExecutor, ExecutionUncertain,
                    PlaybackRequest, hms)
from backends import BackendError
from provider_playback import guard_writes
from radio_playback import RadioSelectionError
from radio_catalog import radio_id, radio_uri
from sonos_upnp import normalize_stream_uri


class RadioAlarmProvider:
    def __init__(self, catalog, store): self.catalog, self.store = catalog, store

    def native_uri(self, reference):
        # The CR100 alarm editor shows a blank Music row for an unknown
        # scheme, even with a title. Reuse the stable favorite identifier.
        if reference.account_ref is None and reference.content_id.startswith(('station:', 'custom:')):
            return radio_uri(reference.content_id)
        return reference.uri()

    def describe(self, reference):
        identity = reference.content_id
        if not re.fullmatch(r'(?:station:s\d+|episode:t\d+|custom:[\w-]+)', identity):
            raise AlarmError('Choose a Radio station, custom station, or episode', 402)
        if identity.startswith('custom:'):
            item = self.store.custom(identity)
            if item is None: raise AlarmError('Custom alarm station no longer exists', 701)
            return {'title': item['title']}
        saved = next((x for x in self.store.favorites() + self.store.history() if x['id'] == identity), None)
        if saved: return {'title': saved['title']}
        item = self.catalog.metadata(identity)
        return {'title': item.title if hasattr(item, 'title') else item['title']}

    def sources(self):
        seen, result = set(), []
        for item in self.store.favorites() + self.store.custom_stations() + self.store.history():
            identity = item['id']
            if identity in seen or not identity.startswith(('station:', 'custom:', 'episode:')): continue
            seen.add(identity); result.append({'content_id': identity})
        return result

    def resolve(self, reference, context):
        self.describe(reference)
        item = self.catalog.metadata(reference.content_id)
        kind = item.kind if hasattr(item, 'kind') else item['kind']
        # The runtime calls RadioPlayback.play with this canonical ID. That path
        # resolves current compatible streams and retains the Radio art session.
        return PlaybackRequest('track' if kind == 'episode' else 'live',
                               reference.content_id,
                               title=item.title if hasattr(item, 'title') else item['title'],
                               preserve_queue=kind != 'episode')

    def from_native(self, uri, metadata=''):
        identity = radio_id(uri)
        if identity is None and uri.startswith('x-cr100-radio:'):
            identity = unquote(uri[len('x-cr100-radio:'):])
        if identity is None and re.fullmatch(r'(?:station:s\d+|episode:t\d+|custom:[\w-]+)', uri):
            identity = uri
        if identity is None:
            match = re.match(r'x-sonosapi-(?:stream|radio):(s\d+)(?:\?|$)', uri)
            if match: identity = 'station:' + match[1]
        return None if identity is None else AlarmMediaRef('radio', identity)


def make_radio_alarm_provider(catalog, store): return RadioAlarmProvider(catalog, store)


class PlaylistAlarmProvider:
    """Persist only a virtual library endpoint and an SQ id. Resolve at every use."""
    def __init__(self, house):
        self.house = house

    def from_native(self, uri, metadata=''):
        match = re.fullmatch(r'x-rincon-playlist:(RINCON_[A-Za-z0-9]+)#(SQ:[0-9]{1,10})', uri)
        if match: return AlarmMediaRef('sonos_playlist', match[2], match[1])

    def native_uri(self, reference):
        return 'x-rincon-playlist:%s#%s' % (reference.account_ref, reference.content_id)

    @staticmethod
    def native_metadata(reference, title):
        # R40's alarm reader ignores a generic title for a playlist URI.
        # Match the item the controller generates when the source is chosen.
        from sonos_upnp import didl_entry
        return didl_entry(reference.content_id, 'SQ:', title, 'object.container.playlistContainer')

    def _library(self, reference):
        from saved_playlists import PLAYLIST
        source = self.house.by_udn.get(reference.account_ref)
        if source is None or not PLAYLIST.fullmatch(reference.content_id):
            raise AlarmError('Choose a saved Sonos playlist.', 402)
        try: return self.house.saved_playlists.library(source.state)
        except BackendError as error: raise AlarmError(str(error), 701) from error

    def validate_room(self, reference, room):
        from saved_playlists import scope
        target = self.house.by_udn.get(room)
        try:
            if target and scope(self._library(reference)) == scope(target.state.backend) and (
                    target.state.backend.supports('playlist_alarm')):
                return
        except BackendError: pass
        raise AlarmError('Choose a Sonos room that supports playlist alarms.', 402)

    def describe(self, reference):
        from saved_playlists import catalog, scope
        room = self._library(reference)
        try:
            scope(room)
            item = catalog(room._sonos_transport()).get(reference.content_id)
        except BackendError as error: raise AlarmError('Cannot read Sonos Playlists.', 701) from error
        if item is None or item['child_count'] == 0:
            raise AlarmError('Choose an existing, nonempty Sonos playlist.', 701)
        return {'title': item['title']}

    def resolve(self, reference, context):
        self.validate_room(reference, context['room'])
        title = self.describe(reference)['title']
        return PlaybackRequest('queue', reference.content_id, title=title)

    @staticmethod
    def run(room, request, context):
        # RunAlarm is a one-shot transport command. Do not create a second
        # recurring alarm on the speaker, clear its music queue or change
        # the saved playlist. Bind stop/snooze to this specific invocation.
        from sonos_upnp import didl_entry
        room.require('playlist_alarm')
        transport = room._sonos_transport()
        instance = str(0x40000000 | int(context['run_id'][:7], 16))
        stamp = datetime.fromtimestamp(context['occurrence'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        uri = 'x-rincon-playlist:%s#%s' % (transport.coordinator.uuid, request.uri)
        metadata = didl_entry(request.uri, 'SQ:', request.title, 'object.container.playlistContainer',
                              container=True)
        transport('RunAlarm', [('AlarmID', instance), ('LoggedStartTime', stamp),
                  ('Duration', hms(context['duration']) if context['duration'] is not None else ''),
                  ('ProgramURI', uri), ('ProgramMetaData', metadata), ('PlayMode', context['play_mode']),
                  ('Volume', context['volume']), ('IncludeLinkedZones', int(context['include_linked']))])
        if not PlaylistAlarmProvider.running(room, (instance, stamp)):
            raise ExecutionUncertain('The speaker did not confirm the playlist alarm.')
        return instance, stamp

    @staticmethod
    def running(room, expected):
        current = room._sonos_transport()('GetRunningAlarmProperties')
        return (current.get('AlarmID'), current.get('LoggedStartTime')) == tuple(expected)

    @staticmethod
    def stop(room):
        # RunAlarm went directly to this speaker. HA's media_stop can
        # acknowledge without releasing the native alarm. The write guard
        # rechecks the exact alarm instance immediately before the only Stop.
        transport = room._sonos_transport()
        transport('Stop')
        for delay in (0, .12, .3):
            if delay: time.sleep(delay)
            state = transport('GetTransportInfo').get('CurrentTransportState')
            if state not in ('STOPPED', 'NO_MEDIA_PRESENT'): continue
            # An idle Sonos may report 800 instead of an empty AlarmID.
            current = transport('GetRunningAlarmProperties', ignore=(800,))
            if not current or current.get('AlarmID') in ('0', '-1', '4294967295'): return
        raise AlarmError('Speaker did not confirm that the alarm stopped.')


def chime_wav(seconds=60, sample_rate=8000):
    """A locally served audible fallback, without external media dependencies."""
    seconds = max(1, min(int(seconds), 120))
    # One second of an enveloped major triad, repeated; a minute is <1 MiB PCM.
    samples = bytearray()
    for index in range(sample_rate):
        position = index / sample_rate
        envelope = max(0.0, min(1.0, position / .02, (.8 - position) / .25))
        value = sum(math.sin(2 * math.pi * freq * position) for freq in (523.25, 659.25, 783.99))
        samples.extend(struct.pack('<h', int(7000 * envelope * value / 3)))
    output = io.BytesIO()
    with wave.open(output, 'wb') as target:
        target.setnchannels(1); target.setsampwidth(2); target.setframerate(sample_rate)
        target.writeframes(bytes(samples) * seconds)
    return output.getvalue()


def _fingerprint(value): return hashlib.sha256(normalize_stream_uri(value).encode()).hexdigest()


def _radio_selection(session):
    return getattr(session, 'selection_generation', None) or session.generation


@dataclass(frozen=True)
class _Target:
    """The addressed room and its visible and physical coordinators."""
    addressed: str
    leader: str
    physical: str | None


class _OwnershipLost(Exception):
    """The last pre-write check definitively rejected this Stop."""


class HouseholdAlarmExecutor:
    def __init__(self, house, store, config=None, *, clock=time.time):
        self.house, self.store, self.config, self.clock = house, store, config or {}, clock
        self.lock = threading.RLock()
        self._dispatching = {}

    def udn(self, key):
        key = str(key or '')
        if key in self.house.by_udn: return key
        for player in self.house.players:
            room = player.state.backend
            aliases = {str(getattr(player, 'component_key', ''))}
            if room:
                backend, identity = room.ref
                aliases.update((identity, '%s:%s' % (backend, identity)))
            if key in aliases: return player.config.udn
        raise AlarmError('Alarm room is not currently configured: %s' % key, 701)

    def topology_identity(self, key):
        """Event identity covers About endpoints without granting playback access."""
        key = str(key or '')
        # Identity refresh can replace informational endpoints concurrently.
        # Copy its dictionary rather than taking the household lock while an
        # alarm event already holds the alarm store lock.
        informational = getattr(self.house, 'about_players', {}).copy()
        players = tuple(self.house.players) + tuple(informational.values())
        player = next((player for player in players if player.config.udn == key), None)
        if player is None:
            player = self.house.by_udn.get(self.udn(key))
        if player is None: raise AlarmError('Component is no longer advertised', 701)
        return player.config.udn, getattr(player.config, 'boot_sequence', 1)

    def player(self, key, coordinator=True):
        udn = self.udn(key)
        if coordinator: udn = self.house.coordinator.get(udn, udn)
        player = self.house.by_udn.get(udn)
        if player is None or player.state.backend is None or not player.state.backend.available:
            raise AlarmError('Alarm speaker is unavailable')
        return player

    def group_id(self, key):
        udn = self.udn(key)
        # Alarm events hold the store lock; taking the household lock here can
        # deadlock a topology publisher. Full-group identity ignores view masking.
        return self.house.coordinator.copy().get(udn, udn) + ':1'

    def _binding(self, key):
        addressed = self.udn(key)
        group_target = getattr(self.house, 'group_target', None)
        if group_target is None:
            return _Target(addressed, self.house.coordinator.get(addressed, addressed), None)
        leader, report = group_target(addressed)
        # A hidden physical leader can change without changing its visible
        # proxy. Other members joining or leaving do not transfer playback.
        return _Target(addressed, leader, report[0] if report else None)

    def _live_group(self, key):
        try: target = self._binding(key)
        except BackendError as error: raise AlarmError('Speaker group is changing') from error
        return target.leader, target.physical

    def _counter(self, udn): return self.store.get_meta('playback-generation:' + udn, 0)

    def before_action(self, room_key, service, action, args, *, coordinator=True):
        """Revoke timer ownership when a manual source/queue selection commits.

        Volume/mute, normal clock polling and alarm Snooze do not revoke ownership.
        A new selection of the same URI still revokes an old alarm's timer.
        """
        if service != 'AVTransport': return
        # Group joins use SetAVTransportURI on the moving member. Clearing a
        # saved queue also selects no source and leaves a live stream playing.
        if action == 'SetAVTransportURI' and str(args.get('CurrentURI', '')).startswith('x-rincon:'): return
        selection = action in ('SetAVTransportURI', 'Next', 'Previous') or (
            action == 'Seek' and args.get('Unit') == 'TRACK_NR')
        if not selection: return
        udn = self.udn(room_key)
        if coordinator: udn = self.house.coordinator.get(udn, udn)
        with self.lock: self.store.increment('playback-generation:' + udn)

    @staticmethod
    def source(room):
        # Connect receivers can report a title without any HA media ID.
        # A track ID can also change naturally before a sleep timer ends.
        # Prefer the active bridge selection, which checks renderer ownership.
        managed = getattr(room, 'playing_bridge', None)
        bridge = managed() if callable(managed) else None
        if bridge is not None: return bridge.sleep_source()
        avt = getattr(room, 'avt', None)
        if isinstance(avt, dict): return str(avt.get('AVTransportURI') or avt.get('CurrentTrackURI') or '')
        attributes = getattr(room, 'attributes', None)
        if isinstance(attributes, dict): return str(attributes.get('media_content_id') or '')
        return str(room.track_reference() or '')

    def _target(self, context):
        self._check_dispatch(context)
        selected = self.player(context['room'], coordinator=False)
        if not context.get('include_linked'):
            room = selected.state.backend
            if room.read_group_members() != [room.key]:
                original = self._binding(context['room'])
                room.require('group')
                self._check_dispatch(context, original)
                room.unjoin()
                for delay in (0, .1, .25, .5, 1):
                    if delay: time.sleep(delay)
                    if room.read_group_members() == [room.key]: break
                else:
                    raise ExecutionUncertain('Could not confirm standalone alarm speaker')
            if not hasattr(self.house, 'group_target'):
                with self.house.lock:
                    self.house.coordinator[selected.config.udn] = selected.config.udn
        target = self._binding(context['room'])
        if not context.get('include_linked') and (target.leader != target.addressed or
                                                 target.physical not in (None, selected.state.backend.key)):
            raise ExecutionUncertain('Could not confirm standalone alarm speaker')
        return self.player(target.leader, coordinator=False), target

    def _check_dispatch(self, context, target=None, counter=None):
        if target is not None and (self._binding(context['room']) != target or
                                   counter is not None and self._counter(target.leader) != counter):
            raise ExecutionUncertain('Alarm playback was superseded')
        # Direct runtime callers have no journal entry. The scheduler supplies
        # a revision so a deletion during slow speaker or Radio I/O wins.
        if 'alarm_revision' in context and not self.store.dispatch_current(context):
            raise ExecutionUncertain('Alarm dispatch was cancelled')

    def _begin_dispatch(self, target, context, counter):
        # A new buzzer may already be audible before play_radio returns. Do
        # not authorize an old same-URI timer during that acknowledgement gap.
        key = target.leader
        self._check_dispatch(context, target, counter)
        with self.lock:
            if key in self._dispatching and self._dispatching[key] is not context:
                raise ExecutionUncertain('Another alarm is already starting')
            self._dispatching[key] = context

    def _end_dispatch(self, player, context):
        if player is None: return
        with self.lock:
            if self._dispatching.get(player.config.udn) is context:
                self._dispatching.pop(player.config.udn)

    def _volume(self, target, context, counter):
        players = self.house.members(target.leader) if context.get('include_linked') else [
            self.player(target.leader, coordinator=False)]
        for member in players:
            room = member.state.backend
            if room is None or not room.available: raise AlarmError('A linked alarm speaker is unavailable')
            room.require('volume')
            # send_* confirms real backend commands instead of the UI's delayed
            # coalescing sender, whose asynchronous errors cannot confirm volume.
            if self._binding(member.config.udn).leader != target.leader: continue
            self._check_dispatch(context, target, counter)
            room.send_volume(context['volume'])
            if room.supports('mute'):
                if self._binding(member.config.udn).leader != target.leader: continue
                self._check_dispatch(context, target, counter)
                room.send_mute(False)

    def _remember(self, handle, target, context, *, before, expected, counter, session=None, capture=False,
                  native_run=None):
        source, previous = _fingerprint(expected), _fingerprint(before)
        # A renderer may publish the old URI briefly after acknowledging Play.
        # Once we see the new source, returning to that old URI is a takeover.
        room = self.house.by_udn[target.leader].state.backend
        if previous == source or _fingerprint(self.source(room)) == source:
            previous = None
        record = {'room': target.leader, 'addressed': target.addressed, 'physical': target.physical,
                  'created_at': self.clock(),
                  'run_id': context.get('run_id'), 'counter': counter,
                  'source': source, 'previous': previous,
                  'radio_generation': _radio_selection(session) if session else None,
                  'radio_stream_generation': session.generation if session else None}
        if native_run: record['native_run'] = native_run
        with self.lock:
            if capture and target.leader in self._dispatching:
                raise AlarmError('Playback changed while setting the sleep timer')
            if not self.store.remember_handle(handle, record, capture=capture):
                if capture: raise AlarmError('Playback changed while setting the sleep timer')
                raise ExecutionUncertain('A newer playback selection owns this speaker')
        return handle

    def execute(self, request, context):
        player = None
        try:
            player, target = self._target(context)
            room = player.state.backend
            counter = self._counter(player.config.udn)
            before = self.source(room)
            reference = AlarmMediaRef.parse(context['media_ref'])
            prepared = False
            def before_dispatch():
                nonlocal prepared
                self._begin_dispatch(target, context, counter)
                if not prepared:
                    if reference.provider != 'sonos_playlist':
                        self._volume(target, context, counter)
                    if getattr(self.house, 'cast_playback', None) is not None:
                        self.house.cast_playback.cancel(player.config.udn, stop_speaker=False, drop_airplay=True)
                    prepared = True
                self._check_dispatch(context, target, counter)
            native_run = None
            if reference.provider == 'radio':
                try:
                    generation = self.house.radio_playback.play(player.config.udn, reference.content_id,
                                                               before_dispatch=before_dispatch)
                except RadioSelectionError as error:
                    self._check_dispatch(context, target, counter)
                    raise AlarmError('No playable Radio source was selected') from error
                session = self.house.radio_playback.session(player.config.udn)
                if session is None or generation not in (session.generation, _radio_selection(session)):
                    raise ExecutionUncertain('Radio playback did not establish its ownership session')
                expected = session.backend_uri or session.stream
            else:
                before_dispatch()
                self.house.radio_playback.cancel(player.config.udn)
                self._check_dispatch(context, target, counter)
                session = None
                with guard_writes(lambda: self._check_dispatch(context, target, counter)):
                    if reference.provider == 'sonos_playlist':
                        native_run = PlaylistAlarmProvider.run(room, request, context)
                    elif request.kind == 'queue':
                        room.require('provider_play'); room.play_provider(request.uri, 'playlist')
                    elif request.kind == 'live': room.require('radio_play'); room.play_radio(request.uri, request.metadata)
                    else:
                        from content import Node, TRACK_CLASS
                        room.play_item(Node(reference.content_id, '0', request.title, request.uri, 'track', False,
                                            TRACK_CLASS, uri=request.uri))
                expected = self.source(room)
                if not expected or expected == before: expected = request.uri
            return self._remember(context['run_id'], target, context, before=before, expected=expected,
                                  counter=counter, session=session, native_run=native_run)
        except AlarmError: raise
        except ExecutionUncertain: raise
        except BackendError as error:
            # Backends often wrap transport timeouts. Their acknowledgement is
            # ambiguous: don't start a second source/chime on top automatically.
            raise ExecutionUncertain('Alarm renderer acknowledgement failed') from error
        finally:
            self._end_dispatch(player, context)

    def owns(self, context, handle):
        record = self.store.get_meta('runtime-handle:' + handle)
        if not record: return None
        try:
            target = self._binding(context['room'])
            if (record['room'] != target.leader or record.get('addressed', target.addressed) != target.addressed
                    or record.get('physical', target.physical) != target.physical):
                return False
            player = self.player(target.leader, coordinator=False)
            with self.lock:
                if record['room'] in self._dispatching: return None
            if self._counter(record['room']) != record['counter']: return False
            if record.get('native_run'):
                return PlaylistAlarmProvider.running(player.state.backend, record['native_run'])
            session = self.house.radio_playback.session(player.config.udn)
            changed = False
            if record.get('radio_generation') and session is not None:
                # A reconnect replaces the stream, while the selection survives
                # even after Radio clears its retry counter. A manual selection
                # of that station has a different owner, including on retry.
                if _radio_selection(session) != record['radio_generation']: return False
                if session.generation != record.get('radio_stream_generation', record['radio_generation']):
                    record.update(radio_stream_generation=session.generation,
                                  previous=record['source'], source=_fingerprint(session.backend_uri or session.stream),
                                  created_at=self.clock())
                    changed = True
            current = _fingerprint(self.source(player.state.backend))
            if current == record['source'] and record.get('previous') is not None:
                record['previous'] = None
                changed = True
            if changed and not self.store.refresh_handle(handle, record): return False
            if current == record['source']: return True
            if 0 <= self.clock() - record['created_at'] < 8 and current == record['previous']: return True
            return False
        except (AlarmError, BackendError):
            return None

    def owns_playback(self, udn):
        """Cast must not restore a ringing alarm after its timer has ended."""
        try:
            target = self._binding(udn)
            for run in self.store.runs(('playing', 'uncertain', 'stopping', 'cancelling')):
                if not run.get('handle'): continue
                try: origin = self._binding(run['context']['room'])
                except (AlarmError, BackendError): continue
                if ((origin.leader, origin.physical) == (target.leader, target.physical)
                        and self.owns(run['context'], run['handle']) is True):
                    return True
        except (AlarmError, BackendError):
            pass
        return False

    def recover(self, context):
        handle = context.get('run_id')
        if handle and self.owns(context, handle) is True: return handle
        fallback = 'chime:' + str(handle)
        if handle and self.owns(context, fallback) is True: return fallback
        return None

    def stop(self, context, handle):
        def verify():
            owned = self.owns(context, handle)
            if owned is False or ('expiry_generation' in context and
                    self.store.sleep(context['room']).get('generation') != context['expiry_generation']):
                raise _OwnershipLost
            if owned is not True: raise AlarmError('Cannot confirm alarm playback ownership')

        with self.lock:
            try:
                # Always address the recorded renderer. Resolving the room
                # again after an ownership check can select a new leader.
                record = self.store.get_meta('runtime-handle:' + handle)
                if not record: return False
                player = self.player(record['room'], coordinator=False)
                session = self.house.radio_playback.session(record['room'])
                verify()
                # Recheck at the actual Sonos/HA write, after the backend has
                # pinned its route. An owned buzzer may not advertise Stop.
                with guard_writes(verify):
                    if record.get('native_run'):
                        PlaylistAlarmProvider.stop(player.state.backend)
                    else:
                        player.state.backend.stop()
            except _OwnershipLost:
                return False
            except BackendError as error:
                raise AlarmError('Could not stop alarm playback: ' + str(error)) from error
        if session is not None:
            self.house.radio_playback.cancel(player.config.udn, expected=session)
        if getattr(self.house, 'cast_playback', None) is not None:
            self.house.cast_playback.cancel(player.config.udn, stop_speaker=False, drop_airplay=True)
        return True

    def capture(self, context):
        try: target = self._binding(context['room'])
        except BackendError as error: raise AlarmError('Speaker group is changing') from error
        player = self.player(target.leader, coordinator=False)
        counter = self._counter(player.config.udn)
        source = self.source(player.state.backend)
        if not source: raise AlarmError('No active source for a sleep timer')
        handle = 'sleep:' + uuid.uuid4().hex
        session = self.house.radio_playback.session(player.config.udn)
        return self._remember(handle, target, context, before=source, expected=source,
                              counter=counter, session=session, capture=True)

    def chime_url(self, room):
        settings = self.config.get('alarms') or {}
        url = settings.get('chime_url')
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise AlarmError('Configure a renderer-reachable HTTP chime URL')
            return url
        binding = getattr(room, 'binding', None)
        target = urlsplit(getattr(binding, 'native_url', '') or '').hostname
        if not target:
            ha = getattr(getattr(room, 'backend', None), 'ha', None)
            target = urlsplit(getattr(ha, 'url', '') or getattr(ha, 'base', '') or '').hostname
        target = target or '192.0.2.1'
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 9)); host = probe.getsockname()[0]
        except OSError as error: raise AlarmError('No LAN-reachable chime address is configured') from error
        if host.startswith('127.') or host in ('0.0.0.0', '192.168.69.1'):
            raise AlarmError('Chime requires a speaker-reachable LAN address')
        port = int((self.config.get('webui') or {}).get('port', 8080))
        return 'http://%s:%d/alarm-chime.wav' % (host, port)

    def fallback(self, context):
        player = None
        try:
            player, target = self._target(context); room = player.state.backend
            counter = self._counter(player.config.udn)
            binding = getattr(room, 'binding', None)
            native = getattr(binding, 'is_sonos', False) or getattr(room.backend, 'name', '') == 'sonos'
            source = 'x-rincon-buzzer:0' if native else self.chime_url(room)
            room.require('radio_play')
            self._begin_dispatch(target, context, counter)
            self._volume(target, context, counter)
            before = self.source(room)
            self._check_dispatch(context, target, counter)
            self.house.radio_playback.cancel(player.config.udn)
            if getattr(self.house, 'cast_playback', None) is not None:
                self.house.cast_playback.cancel(player.config.udn, stop_speaker=False, drop_airplay=True)
            self._check_dispatch(context, target, counter)
            with guard_writes(lambda: self._check_dispatch(context, target, counter)):
                room.play_radio(source, '')
            return self._remember('chime:' + context['run_id'], target, context, before=before,
                                  expected=source, counter=counter)
        except AlarmError: raise
        except BackendError as error: raise ExecutionUncertain('Fallback renderer acknowledgement failed') from error
        finally:
            self._end_dispatch(player, context)

    def bridge_sleep(self, room_key):
        try: return not self.player(room_key).state.backend.supports('sleep_timer')
        except AlarmError: return False

    def callbacks(self):
        return CallbackAlarmExecutor(self.execute, self.owns, self.stop, fallback=self.fallback,
                                     recover=self.recover, capture=self.capture, live_group=self._live_group)


def attach_alarms(house, config_path, catalog, store):
    """Attach production callbacks; caller starts/closes returned AlarmService."""
    from radio_management import state_paths
    from alarm_timezones import native_timezone, native_timezone_index
    config_path = Path(config_path)
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    settings = config.get('alarms') or {}
    registry = AlarmProviderRegistry(); registry.register('radio', RadioAlarmProvider(catalog, store))
    if hasattr(house, 'saved_playlists'):
        registry.register('sonos_playlist', PlaylistAlarmProvider(house))
    alarm_store = AlarmStore(state_paths(config_path)[1])
    runtime = HouseholdAlarmExecutor(house, alarm_store, config)
    log = getattr(house, 'log', lambda value: None)
    def changed(event):
        for player in house.players:
            if getattr(player, 'http_thread', None):
                player.publish_changed('AlarmClock' if event['event'] in ('alarms-changed', 'alarm-clock-changed') else 'AVTransport')
                if event['event'] == 'alarm-run-changed': player.publish_changed('ZoneGroupTopology')
    zone = settings.get('timezone') or config.get('timezone') or os.environ.get('TZ') or 'UTC'
    service = AlarmService(alarm_store, providers=registry, executor=runtime.callbacks(), timezone=zone,
                           room_resolver=runtime.udn, native_room=runtime.udn, log=log,
                           on_change=changed, handle_sleep=True, bridge_sleep=runtime.bridge_sleep,
                           timezone_from_index=native_timezone,
                           topology_identity=runtime.topology_identity,
                           group_id_resolver=runtime.group_id)
    if alarm_store.get_meta('timezone_index') is None:
        alarm_store.set_meta('timezone_index', native_timezone_index(service.timezone))
        alarm_store.set_meta('timezone_dst', service.timezone not in ('UTC', 'Etc/UTC', 'GMT'))
    service.runtime = runtime
    house.alarm_runtime = runtime
    house.alarms = service
    return service
