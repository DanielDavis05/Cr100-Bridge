"""Occurrence-aware native Spotify actions for the custom CR100 interface.

Browse only records what this controller actually saw. Explicit UI events fetch
and validate a complete finite collection before the first queue mutation.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import threading
import time
from urllib.parse import unquote

from backends import BackendError
from bridge_queue import MAX_ENTRIES as MAX_COLLECTION
from provider_playback import SpotifyPlaybackAdapter, checked_items
from sonos_smapi import enqueue_native_tracks
from spotify_media import CollectionError, _entry, collection_items, playlist_snapshot
from spotify_menu import FeatureLocked, LOCK_MESSAGE, scoped_id
from ui_events import UIEventError, UIResult

OCCURRENCE_TTL = 300
MAX_CONTEXTS = 256
PLAN_TIMEOUT = 20
NATIVE_HEADER = re.compile(r'^[0-9a-fA-F]{8}(?=bm:|spotify:)')
COLLECTION = re.compile(r'spotify:(album|playlist):([A-Za-z0-9]{22})\Z')


@dataclass(frozen=True)
class OccurrencePlan:
    tracks: tuple
    index: int
    key: tuple
    epoch: int
    entries: tuple

    @property
    def songs(self): return self.tracks[self.index:]


def native_id(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise UIEventError('invalid_parameters', 'Invalid Spotify item identity')
    for _ in range(3):
        if '%' not in value: break
        if re.search(r'%(?![0-9a-fA-F]{2})', value):
            raise UIEventError('invalid_parameters', 'Invalid Spotify item encoding')
        try: value = unquote(value, encoding='utf-8', errors='strict')
        except UnicodeError:
            raise UIEventError('invalid_parameters', 'Invalid Spotify item encoding') from None
    return NATIVE_HEADER.sub('', value, count=1)


class SpotifyUIActions:
    def __init__(self, service, *, clock=time.monotonic):
        self.service, self.clock = service, clock
        self.contexts = OrderedDict()
        self.cache_revisions = OrderedDict()
        self.lock = threading.RLock()
        self.queue_locks = {}
        self.epoch = 0

    def handlers(self):
        prefix = 'spotify.%d.' % self.service.service_id
        return {prefix + 'play_from': self.play_from, prefix + 'queue_from': self.queue_from}

    def identity(self):
        service = self.service
        preview = getattr(service.request, 'preview', None)
        if preview:
            return 'preview:' + preview
        address = getattr(service.request, 'address', None)
        identity = service.controller_resolver(address) if service.controller_resolver and address else None
        return str(identity) if identity else 'ip:' + str(address)

    def cache_revision(self):
        """Revision of the requesting controller's cached track lists."""
        caller = self.identity()
        with self.lock:
            return self.cache_revisions.get(caller, 0)

    def _expired(self, key):
        # Called under self.lock. Back and re-enter reuses the CR100's old
        # rows until getLastUpdate changes. Never renew the selection here.
        caller = key[0]
        self.epoch += 1
        self.cache_revisions[caller] = self.epoch
        self.cache_revisions.move_to_end(caller)
        while len(self.cache_revisions) > MAX_CONTEXTS:
            self.cache_revisions.popitem(last=False)
        return UIEventError('expired_context', 'Reopen Spotify from Music, then open this list again.')

    def browse_snapshot(self, parent):
        """Optional read-only provenance; unavailable metadata never breaks browse."""
        match = COLLECTION.fullmatch(parent)
        if not match or match[1] != 'playlist': return None
        try:
            return playlist_snapshot(self._fresh, match[2])
        except (CollectionError, UIEventError):
            return None

    def record(self, parent, index, total, nodes, snapshot=None, requested_count=None):
        if not COLLECTION.fullmatch(parent) or type(total) is not int or total < 0 \
                or type(index) is not int or not 0 <= index <= total or len(nodes) > total - index:
            return
        entry = getattr(self.service.request, 'entry', None)
        parent_id = scoped_id(entry, parent) if entry is not None else parent
        policy = self.service._entry(entry) if entry is not None else None
        policy = (policy['id'], policy['kind'], policy['target']) if policy else None
        key = (self.identity(), parent_id)
        tracks = {index + n: node['id'] for n, node in enumerate(nodes)} if total <= MAX_COLLECTION else {}
        with self.lock:
            hit = self.contexts.get(key)
            # Native clicktrackcontext asks for row zero alone to prefetch list
            # metadata. It did not replace the displayed list. Preserve only a
            # matching, live finite browse that already showed additional rows;
            # this read must neither authorize new positions nor renew its TTL.
            if index == 0 and requested_count == 1 and len(nodes) == 1 and 1 < total <= MAX_COLLECTION \
                    and hit is not None and hit['expires'] > self.clock() \
                    and hit['total'] == total and hit['snapshot'] == snapshot \
                    and hit['version'] == self.service.catalog_version and hit['policy'] == policy \
                    and len(hit['observed']) > 1 and hit['observed'].get(0) == tracks[0]:
                return
            if hit is None or index == 0 or hit['expires'] <= self.clock() or hit['total'] != total \
                    or hit['snapshot'] != snapshot or hit['version'] != self.service.catalog_version \
                    or hit['policy'] != policy \
                    or any(pos in hit['observed'] and hit['observed'][pos] != uri for pos, uri in tracks.items()):
                hit = {'total': total, 'observed': {}, 'expires': self.clock() + OCCURRENCE_TTL,
                       'snapshot': snapshot, 'version': self.service.catalog_version,
                       'policy': policy, 'epoch': self.epoch}
                self.epoch += 1
                self.contexts[key] = hit
            hit['observed'].update(tracks)
            hit['expires'] = self.clock() + OCCURRENCE_TTL
            self.contexts.move_to_end(key)
            while len(self.contexts) > MAX_CONTEXTS:
                self.contexts.popitem(last=False)

    def _scope(self, ident):
        ident = native_id(ident)
        if self.service.menu_settings is None:
            return None, ident
        try:
            entry, raw = self.service._resolve_scope(ident)
        except FeatureLocked:
            raise UIEventError('feature_locked', LOCK_MESSAGE) from None
        except (LookupError, ValueError):
            raise UIEventError('unavailable_context', 'This menu route changed. Reopen Spotify from Music.') from None
        return entry['id'], raw

    def _check_scope(self):
        try:
            self.service._check_scope()
        except FeatureLocked:
            raise UIEventError('feature_locked', LOCK_MESSAGE) from None
        except (LookupError, ValueError):
            raise UIEventError('unavailable_context', 'This menu route changed. Reopen Spotify from Music.') from None

    def _fresh(self, path, params=None):
        self._check_scope()
        deadline = getattr(self.service.request, 'ui_deadline', None)
        if deadline is not None and self.clock() >= deadline:
            raise UIEventError('loading_timeout', 'This collection took too long to load. Try a shorter selection.')
        try:
            result = self.service.client.get(path, params=params)
        except Exception:
            raise UIEventError('provider_unavailable', 'Spotify could not load this collection. Try again.') from None
        self._check_scope()
        if deadline is not None and self.clock() >= deadline:
            raise UIEventError('loading_timeout', 'This collection took too long to load. Try again.')
        if not isinstance(result, dict):
            raise UIEventError('provider_unavailable', 'Spotify returned an unreadable collection')
        return result

    def plan(self, context, params):
        self.service.sync_grant()
        if set(params) != {'parent', 'index', 'track'} or not re.fullmatch(r'0|[1-9][0-9]{0,5}', params['index']):
            raise UIEventError('invalid_parameters', 'Choose a track in an album or playlist')
        parent_id, track_id = native_id(params['parent']), native_id(params['track'])
        with self.service.request_context(context.controller_ip):
            try:
                entry, parent = self._scope(parent_id)
                track_entry, track = self._scope(track_id)
                if entry != track_entry:
                    raise UIEventError('invalid_context', 'Track and collection menu contexts differ')
            except (LookupError, ValueError) as error:
                if isinstance(error, UIEventError): raise
                raise UIEventError('unavailable_context', str(error)) from None
            match = COLLECTION.fullmatch(parent)
            if not match:
                raise UIEventError('unsupported_collection', 'Open an album or playlist to use Play from here')
            key, index = (self.identity(), parent_id), int(params['index'])
            with self.lock:
                hit = self.contexts.get(key)
                if hit is None or hit['expires'] <= self.clock():
                    raise self._expired(key)
                hit = {**hit, 'observed': dict(hit['observed'])}
            if hit['version'] != self.service.catalog_version:
                raise UIEventError('expired_context', 'Reopen this track list after its catalogue changed')
            if hit['total'] > MAX_COLLECTION:
                raise UIEventError('unsupported_collection', 'This action supports complete collections of up to 1,000 tracks')
            observed = hit['observed']
            if observed.get(index) != track:
                raise UIEventError('unissued_occurrence', 'This track occurrence was not shown to this controller')
            kind, ident = match.groups()
            with self.service._scope(entry):
                try:
                    items = collection_items(self._fresh, kind, ident, expected_snapshot=hit['snapshot'])
                except CollectionError as error:
                    raise UIEventError(error.code, str(error)) from None
                total = len(items)
                if total != hit['total'] or index >= total:
                    raise UIEventError('collection_changed', 'This collection changed. Reopen the track list.')
                nodes, entries = [], []
                for item in items:
                    try:
                        node = self.service._node(item, 'track')
                        queue_entry = _entry(item)
                    except Exception:
                        raise UIEventError('unavailable_track', 'This collection contains an unavailable or unsupported track') from None
                    if not node.get('canPlay') or queue_entry is None:
                        raise UIEventError('unavailable_track', 'This collection contains an unplayable track')
                    nodes.append(node)
                    entries.append(queue_entry)
                if any(pos >= total or nodes[pos]['id'] != uri for pos, uri in observed.items()):
                    raise UIEventError('collection_changed', 'The displayed track order changed. Reopen the track list.')
                self._check_scope()
            return OccurrencePlan(tuple(node['id'] for node in nodes), index, key, hit['epoch'], tuple(entries[index:]))

    def _validate_plan(self, plan):
        self.service.sync_grant()
        with self.lock:
            current = self.contexts.get(plan.key)
            if current is None or current['epoch'] != plan.epoch or current['expires'] <= self.clock() \
                    or current['version'] != self.service.catalog_version:
                raise self._expired(plan.key)
            if any(pos >= len(plan.tracks) or plan.tracks[pos] != uri for pos, uri in current['observed'].items()):
                raise UIEventError('collection_changed', 'The displayed track order changed. Reopen the track list.')

    def _target(self, context, replace):
        room = context.room
        if room is None or not room.available or room.backend.name not in ('sonos', 'ha'):
            raise UIEventError('unsupported_room', 'This room has no supported queue')
        if room.backend.name == 'sonos':
            room = room.backend.room(room.backend.coordinator_of(room.key))
        elif room.bridge is None:
            members = room.group_members()
            if not members or room.key not in members:
                raise UIEventError('unsupported_room', 'Cannot identify the Sonos coordinator')
            room = room.backend.room(members[0])
            if not room.binding.native_sonos or not room._native_sonos_coordinator()[0]:
                raise UIEventError('unsupported_room', 'A verified Sonos coordinator is required')
        if not room.available:
            raise UIEventError('unsupported_room', 'The group coordinator is unavailable')
        for operation in ('provider_enqueue', 'queue_clear', 'queue_play') if replace else ('provider_enqueue',):
            if not room.supports(operation):
                raise UIEventError('unsupported_room', 'This room does not expose the required queue controls')
        return room

    @staticmethod
    def _enqueue_plan(transport, prepared, replace, validate, confirmed):
        """Keep authorization and the original member binding through the final Play."""
        def call(action, args):
            validate()
            return transport(action, args)
        return enqueue_native_tracks(prepared, transport.coordinator.base, call, replace=replace,
                                     queue_uri=transport.queue_uri, confirmed=confirmed)

    def _execute(self, context, params, replace):
        addressed = context.room
        room = self._target(context, replace)
        initial_target = tuple(room.ref)
        bridge = getattr(room, 'bridge', None)
        try:
            transport = None if bridge is not None else addressed._sonos_transport()
        except BackendError:
            raise UIEventError('unsupported_room', 'A verified Sonos coordinator is required') from None
        if transport is not None and transport.coordinator.key != room.key:
            raise UIEventError('room_changed', 'This room changed groups. Select it again before applying.')
        deadline = self.clock() + PLAN_TIMEOUT
        with self.service.request_context(context.controller_ip):
            previous = getattr(self.service.request, 'ui_deadline', None)
            self.service.request.ui_deadline = deadline
            try:
                plan = self.plan(context, params)
            finally:
                self.service.request.ui_deadline = previous
        # Materialize the entire suffix and all its account alternatives before I/O.
        songs = plan.songs
        try:
            if bridge is not None:
                if len(plan.entries) != len(songs) or any(
                        entry is None or entry.ref != song for entry, song in zip(plan.entries, songs)):
                    raise ValueError('Invalid track')
            else:
                adapter = room.backend.playback_adapters if room.backend.name == 'sonos' else SpotifyPlaybackAdapter()
                plans = tuple(checked_items(adapter.prepare(song, 'music')) for song in songs)
        except (BackendError, ValueError):
            raise UIEventError('unsupported_encoding', 'This music cannot be queued on the selected speaker') from None

        def validate():
            if (context.room is not addressed or tuple(self._target(context, replace).ref) != initial_target
                    or getattr(room, 'bridge', None) is not bridge):
                raise UIEventError('room_changed', 'This room changed groups. Select it again before applying.')
            with self.service.request_context(context.controller_ip):
                if self.identity() != plan.key[0]:
                    raise UIEventError('expired_context', 'This controller changed. Reopen Spotify.')
                self._scope(params['parent'])
                self._validate_plan(plan)

        key = initial_target
        with self.lock:
            if key not in self.queue_locks:
                # One lock per active configured room, rather than per request.
                if len(self.queue_locks) >= 128:
                    raise UIEventError('busy', 'Too many active queue targets')
                self.queue_locks[key] = threading.RLock()
            queue_lock = self.queue_locks[key]
        with queue_lock:
            if self.clock() >= deadline:
                raise UIEventError('loading_timeout', 'This collection took too long to load. Try again.')
            validate()
            if transport is not None:
                try: transport.check()
                except BackendError:
                    raise UIEventError('room_changed', 'This room changed. Select it again before applying.') from None
            policy = self.service.playback_policy
            if replace:
                for observer in context.household.playback_policies:
                    callback = getattr(observer, 'before_action', None)
                    if callable(callback): callback(room, 'AVTransport', 'SetAVTransportURI', {})
            added = 0

            def confirmed(count):
                nonlocal added
                added = count

            try:
                if bridge is not None:
                    validate()
                    if replace: bridge.replace_entries(plan.entries)
                    else: bridge.enqueue_entries(plan.entries)
                    added = len(songs)
                    room.queue_edited()
                else:
                    try:
                        result = self._enqueue_plan(transport, plans, replace, validate, confirmed)
                        transport.check()
                    finally:
                        room.queue_edited()
            except Exception:
                raise UIEventError('partial_queue', 'Confirmed %d of %d additions before interruption. '
                                   'Staged rows may have been removed. Playback may also have changed. '
                                   'Check the queue before retrying.' % (added, len(songs))) from None

            # A failed observer must not turn a committed batch into a
            # retryable queue failure and duplicate all its tracks.
            def notify(callback, *args, **kwargs):
                if not callable(callback): return
                try: callback(*args, **kwargs)
                except Exception as error:
                    self.service.log({'event': 'playback-policy-update-failed', 'error_type': type(error).__name__})

            if replace:
                owner = context.household.by_ref.get(initial_target, context.player)
                notify(context.household.source_action_committed, owner.config.udn, 'AVTransport', 'SetAVTransportURI', {})
                notify(getattr(policy, 'after_action', None), room, 'AVTransport', 'Play', {})
            elif bridge is None:
                notify(getattr(policy, 'queue_added', None), room, songs[0], result, as_next=False)
        return UIResult(('Playing' if replace else 'Added') + ' %d tracks from this position' % added,
                        {'tracks': added, 'operation': 'play_from' if replace else 'queue_from'})

    def play_from(self, context, params): return self._execute(context, params, True)
    def queue_from(self, context, params): return self._execute(context, params, False)
