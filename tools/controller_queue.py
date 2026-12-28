"""Bind positional CR100 commands to the occurrences the requesting controller saw."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import secrets
import threading
import time

from backends import BackendError
from content import ContentError
from sonos_smapi import NativeQueueSelection

STALE = 'Queue changed. Refresh the queue and select again.'
# CR100's native PlayURI operation carries one integer position. This range
# fits a single-precision ActionScript Number and is outside real queue sizes.
REPLACE_MIN, REPLACE_LIMIT = 10000000, 16000000


@dataclass(frozen=True)
class ObservedRow:
    update: int
    revision: object
    total: int
    identity: tuple


@dataclass(frozen=True)
class PendingSeek:
    number: int
    row: ObservedRow | NativeQueueSelection
    expires: float


def identity(node):
    return (getattr(node, 'res', ''), node.uri, node.title, node.artist, node.album)


def _number(value):
    if not re.fullmatch(r'[1-9][0-9]{0,9}', str(value)) or int(value) > 0xffffffff:
        raise BackendError('Invalid queue position')
    return int(value)


def move_order(total, first, count, before):
    """Map new positions to old zero-based indices. InsertBefore refers to the old list."""
    if not (1 <= first <= total and 1 <= count <= total - first + 1 and 1 <= before <= total + 1):
        raise BackendError('Invalid queue move')
    order = list(range(total))
    if first <= before <= first + count: return order
    block = order[first - 1:first - 1 + count]
    del order[first - 1:first - 1 + count]
    at = before - 1 - (count if before > first else 0)
    order[at:at] = block
    return order


class ControllerQueue:
    def __init__(self, room):
        self.room = room
        self.lock = threading.Lock()
        self.writes = threading.Lock()
        self.views = OrderedDict()
        self.added = {}
        self.reservations = {}
        self.edits = {}
        self.browse_failed = set()
        self.refused_seeks = {}
        self.recent_splits = {}
        self.last_toggle = None

    def _rows(self, address):
        if address not in self.views and len(self.views) >= 32:
            key, _ = self.views.popitem(last=False)
            self.added.pop(key, None)
            self.reservations.pop(key, None)
            self.edits.pop(key, None)
            self.browse_failed.discard(key)
            self.refused_seeks.pop(key, None)
            self.recent_splits.pop(key, None)
        rows = self.views.setdefault(address, OrderedDict())
        self.views.move_to_end(address)
        return rows

    def browse_result(self, address, ok):
        with self.lock:
            self._rows(address)
            if ok:
                self.browse_failed.discard(address)
            else:
                self.browse_failed.add(address)
                self._forget_page_add(address)
                self.views[address].clear()

    def _forget_page_add(self, address):
        # A background Browse can race Play Now. A native insertion is pinned to
        # the speaker's revision and is independent of the controller's pages.
        pending = self.added.get(address)
        if pending and not isinstance(pending.row, NativeQueueSelection):
            del self.added[address]

    def flags(self, address, source):
        room = self.room
        values = ['v1', source]
        with self.lock:
            if address in self.browse_failed: return '|'.join([*values, 'offline', ''])
        if source == 'spotify':
            up_next = room.backend.spotify_up_next
            editable, clear = up_next.editable(room, address)
            values.extend('edit%d' % n for n in editable)
            if len(editable) > 1: values.append('move')
            if clear: values.append('clear')
        elif room:
            for operation in ('move', 'remove', 'clear'):
                if room.supports('queue_' + operation): values.append(operation)
            if source == 'sonos' and room.binding.native_sonos: values.append('save')
        return '|'.join([*values, ''])

    def check(self, address, source, position):
        """Preflight before a controller stops a stream or resumes the current row."""
        number = _number(position)
        room = self.room
        if not room: raise BackendError(STALE)
        if source == 'spotify':
            current = room.backend.spotify_up_next.check(room, address, number)
        else:
            with self.lock:
                # An explicit QueuePanel choice supersedes any automatic Seek.
                self.added.pop(address, None)
                seen = self.views.get(address, {}).get('Q:0/%d' % number)
            try:
                self._fresh(number, seen, '0')
                if room.binding.native_sonos and getattr(room, 'bridge', None) is None:
                    transport = room._sonos_transport()
                    current = (transport('GetMediaInfo').get('CurrentURI') == transport.queue_uri
                               and transport('GetPositionInfo').get('Track') == str(number))
                else:
                    current = room.queue_numbers()[0] == number
            except ContentError as error:
                raise BackendError(STALE) from error
        return 'v1|ok|current|' if current else 'v1|ok|'

    def toggle_target(self, address):
        room = self.room
        if not room or not address or not room.binding.native_sonos: return None
        uri = room.local_queue_uri()
        if not uri: return None
        try:
            receiver = room._sonos_transport()
        except BackendError:
            return None
        return time.monotonic(), address, receiver, uri, room.queue_numbers()

    def transport_readback(self, address):
        """During R40's rapid toggle check the actual renderer may lead the HA/GENA event."""
        sample = self.last_toggle
        if not sample or sample[1] != address or time.monotonic() - sample[0] > 2: return {}
        _, _, receiver, uri, (number, total) = sample
        if not self.room or self.room.local_queue_uri() != uri: return {}
        media = receiver('GetMediaInfo')
        position = receiver('GetPositionInfo')
        state = receiver('GetTransportInfo')
        if (media.get('CurrentURI') != receiver.queue_uri or media.get('NrTracks') != str(total)
                or position.get('TrackURI') != uri or position.get('Track') != str(number)
                or self.room.local_queue_uri() != uri or self.last_toggle is not sample
                or state.get('CurrentTransportStatus') != 'OK' or not state.get('CurrentTransportState')):
            raise BackendError('Playback changed. Check Now Playing before trying again.')
        return {key: state[key] for key in ('CurrentTransportState', 'CurrentTransportStatus')}

    def track_refused(self, address):
        with self.lock:
            self._rows(address)
            self.refused_seeks[address] = time.monotonic()

    def left_group(self, address):
        with self.lock:
            self._rows(address).clear()
            self.edits.pop(address, None)
            self.reservations.pop(address, None)
            self.added.pop(address, None)
            self.recent_splits[address] = time.monotonic()

    def check_followup(self, address, action, args=None):
        # Legacy QueuePanel unconditionally sends Play in the same key
        # handler even after UPnP faults. Consume only that immediate command
        # from the same client. Never defer playback or toggle on a timer.
        with self.lock:
            previous = self.refused_seeks.pop(address, None)
            # Stock Drop Room selects the released room's queue and then
            # erases it without a prompt. Reject both immediate side effects
            # on this player, while allowing the split itself to complete.
            split = self.recent_splits.get(address)
            if split is not None:
                reset = action == 'SetAVTransportURI' and (args or {}).get('CurrentURI', '').startswith('x-rincon-queue:')
                if not reset: self.recent_splits.pop(address, None)
                if time.monotonic() - split < 2 and (reset or action == 'RemoveAllTracksFromQueue'):
                    raise BackendError('Dropping a room does not reset its queue.')
        if action == 'Play' and previous is not None and time.monotonic() - previous < .25:
            raise BackendError('Track selection failed. Choose a track again.')

    def prepare_edit(self, address, controller, source, position=None):
        """A popup can outlive its list. Keep the original view across background refreshes."""
        room = self.room
        if not address or not room: raise BackendError(STALE)
        number = _number(position) if position is not None else None
        if source == 'spotify':
            observed = room.backend.spotify_up_next.edit_view(room, address, number)
        else:
            if number is None: room.require('queue_clear')
            with self.lock:
                rows = self.views.get(address)
                if not rows or address in self.browse_failed: raise BackendError(STALE)
                key = 'Q:0/%d' % number if number is not None else next(reversed(rows))
                if key not in rows: raise BackendError(STALE)
                observed = _number(key.split('/')[-1]), rows[key]
            if observed[1].update != room.queue_version(): raise BackendError(STALE)
        ticket = secrets.token_hex(12)
        with self.lock:
            self._rows(address)
            self.edits[address] = (controller, ticket, number, time.monotonic() + 90, source, observed)
        return 'v1|' + source + '|' + ticket

    def take_edit(self, address, controller, ticket, source, position=None):
        number = _number(position) if position is not None else None
        with self.lock:
            grant = self.edits.get(address)
            if not grant or grant[:3] != (controller, ticket, number): raise BackendError(STALE)
            del self.edits[address]
        if time.monotonic() > grant[3] or grant[4] != source: raise BackendError(STALE)
        return grant[4:]

    def clear(self, observed):
        with self.writes:
            try:
                number, row = observed
                self.room.require('queue_clear')
                self._fresh(number, row, '0')
                self.room.clear_observed(row)
            except ContentError as error:
                raise BackendError(STALE) from error
            finally:
                self._invalidate()
        return {}

    def reserve(self, address, controller):
        """Prepare a one-use conditional replacement without altering the queue."""
        from sonos_smapi import queue_page
        room = self.room
        if not address or not room or not room.supports('queue_clear'): return ''
        bridge = getattr(room, 'bridge', None)
        if bridge is not None:
            snapshot = (bridge, bridge.queue_page()[1])
        elif room.binding.native_sonos:
            transport = room._sonos_transport()
            sample = queue_page(transport.coordinator.base, 0, 1)
            transport.check()
            snapshot = (transport, sample)
        else: return ''
        ticket = REPLACE_MIN + secrets.randbelow(REPLACE_LIMIT - REPLACE_MIN)
        with self.lock:
            self._rows(address)
            self.reservations[address] = (controller, ticket, time.monotonic() + 15, snapshot)
        return 'v1|' + str(ticket)

    def take(self, address, controller, ticket):
        with self.lock: grant = self.reservations.pop(address, None)
        if (not grant or grant[:2] != (controller, ticket) or time.monotonic() > grant[2]
                or not self.room.supports('queue_clear')):
            raise BackendError('Queue replacement expired. Select the music again.')
        return grant[3]

    def replace(self, grant, *, node=None, provider=None):
        """Resolve before mutating. Native Sonos verifies an append before removing the prefix."""
        from provider_playback import QueueItem, default_sonos_playback
        from sonos_smapi import NativeSmapiPlan, enqueue_native_plan
        from sonos_upnp import didl_entry
        room = self.room
        receiver, observed = grant
        bridge = getattr(room, 'bridge', None)
        if bridge is not None:
            if receiver is not bridge or not provider: raise BackendError(STALE)
            uri, kind = provider
            if isinstance(kind, NativeSmapiPlan):
                uri, kind = kind.fallback_uri, kind.fallback_kind
            if not uri or not kind: raise BackendError('This speaker cannot play the selection.')
            entries = bridge.service.sources.expand(uri, kind)
            return bridge.stage_queue(entries, observed)
        if not room.binding.native_sonos or not hasattr(receiver, 'coordinator'): raise BackendError(STALE)
        receiver.check()
        if provider:
            uri, kind = provider
            if isinstance(kind, NativeSmapiPlan):
                plan = kind
            else:
                adapters = getattr(room.backend, 'playback_adapters', None) or default_sonos_playback()
                plan = NativeSmapiPlan(tuple(adapters.prepare(uri, kind)), False, 'Sonos')
        else:
            if not node or not node.playable or node.kind == 'favorite_item_id':
                raise BackendError('This selection cannot replace the queue.')
            if node.container and node.object_id.startswith(('A:', 'S:', 'SQ:')):
                uri = 'x-rincon-playlist:%s#%s' % (receiver.coordinator.uuid, node.object_id)
                metadata = didl_entry(node.object_id, node.parent_id, node.title, node.upnp_class, container=True)
            elif not node.container and node.upnp_class.startswith('object.item.audioItem.musicTrack'):
                uri, metadata = getattr(node, 'res', '') or node.ref, getattr(node, 'res_md', '')
            else:
                raise BackendError('This selection is not a track or a playable collection.')
            plan = NativeSmapiPlan((QueueItem(uri, metadata),), False, 'Sonos')
        if plan.direct: raise BackendError('A stream cannot replace this queue.')
        managed = getattr(room, 'replace_native_queue', None)
        if managed:
            return managed(plan, receiver, observed)
        try:
            return enqueue_native_plan(plan, receiver.coordinator.base, receiver,
                                       replace=True, expected_queue=observed)
        finally:
            room.queue_edited()

    def remember(self, address, nodes, total, revision, update):
        # Never replace a page from a header or a metadata lookup. Different
        # windows of a large list can legitimately be at different revisions.
        with self.lock:
            rows = self._rows(address)
            self._forget_page_add(address)
            for node in nodes:
                rows[node.object_id] = ObservedRow(update, revision, total, identity(node))
                rows.move_to_end(node.object_id)
            while len(rows) > 2048: rows.popitem(last=False)

    def remember_add(self, address, receipt):
        # Play Now follows Add with a positional Seek without displaying Q:0.
        # Grant precisely the first inserted occurrence, once, to this caller.
        room = self.room
        with self.lock:
            self._rows(address)
            self.added.pop(address, None)
            selection = getattr(receipt, 'selection', None)
            if isinstance(selection, NativeQueueSelection):
                # HA's queue_size event can arrive between Add and Seek, even
                # before get_queue reflects the edit. Use Sonos for both checks.
                self.added[address] = PendingSeek(selection.number, selection, time.monotonic() + 5)
                return
        if not receipt or not room or not room.content: return
        try:
            first = _number(receipt['FirstTrackNumberEnqueued'])
            length = _number(receipt['NewQueueLength'])
            if first + _number(receipt['NumTracksAdded']) - 1 > length: return
            room.queue_version()
            nodes, total, revision = room.content.queue_page(room.key, first - 1, 1, fresh=True)
            if total != length or len(nodes) != 1 or nodes[0].object_id != 'Q:0/%d' % first: return
            if hasattr(receipt, 'queue_rows'):
                if (nodes[0].uri != receipt.queue_rows[first - 1] and
                        getattr(nodes[0], 'res', None) != receipt.queue_rows[first - 1]): return
                if isinstance(revision, tuple) and str(revision[1]) != receipt.queue_revision: return
            published = room.queue_version()
            pin = getattr(room.content, 'added_revision', None)
            if pin: revision = pin(room.key, revision)
            observed = ObservedRow(published, revision, total, identity(nodes[0]))
        except (ContentError, BackendError, ValueError, KeyError, IndexError, TypeError):
            # The insertion already committed. Do not report a failed Add
            # and invite a duplicate insertion if verification is unavailable.
            return
        with self.lock:
            if address in self.views:
                self.added[address] = PendingSeek(first, observed, time.monotonic() + 5)

    def _fresh(self, number, seen, update):
        room = self.room
        if (not seen or seen.update != room.queue_version()
                or str(update) not in ('0', str(seen.update))):
            raise BackendError(STALE)
        nodes, total, revision = room.content.queue_page(room.key, number - 1, 1, fresh=True)
        if (len(nodes) != 1 or nodes[0].object_id != 'Q:0/%d' % number or
                seen != ObservedRow(room.queue_version(), revision, total, identity(nodes[0]))):
            raise BackendError(STALE)
        return seen

    def dispatch(self, address, action, args, *, pinned=None):
        room = self.room
        seek = action == 'Seek'
        remove = action == 'RemoveTrackFromQueue'
        room.require('queue_play' if seek else 'queue_remove' if remove else 'queue_move')
        with self.writes:
            try:
                if remove:
                    match = re.fullmatch(r'Q:0/([0-9]+)', args.get('ObjectID', ''))
                    if not match: raise BackendError(STALE)
                    number = _number(match[1])
                else:
                    number = _number(args.get('Target' if seek else 'StartingIndex'))
                with self.lock:
                    rows = self.views.get(address, {})
                    seen = rows.get('Q:0/%d' % number)
                    if pinned is not None and (number, seen) != pinned: raise BackendError(STALE)
                    added = self.added.pop(address, None)
                    if seek and added and number == added.number and time.monotonic() < added.expires:
                        seen = added.row
                    if not seek and not remove:
                        count, before = _number(args.get('NumberOfTracks')), _number(args.get('InsertBefore'))
                        if not seen or count > len(rows): raise BackendError(STALE)
                        # Both the moved block and destination must have been
                        # served at the same revision, including an end anchor.
                        positions = [*range(number, number + count), min(before, seen.total)]
                        for pos in positions:
                            row = rows.get('Q:0/%d' % pos)
                            if not row or (row.update, row.revision, row.total) != (
                                    seen.update, seen.revision, seen.total): raise BackendError(STALE)
                if seek and isinstance(seen, NativeQueueSelection):
                    room.select_added(seen)
                    return {}
                row = self._fresh(number, seen, args.get('UpdateID', '0'))
                if seek:
                    room.select_observed(number, row)
                elif remove:
                    if row.revision is None: room.remove_track(number)
                    else: room.remove_track(number, row.revision)
                else:
                    room.move_observed(number, count, before, row)
            except ContentError as error:
                if seek: self._invalidate()
                raise BackendError(STALE) from error
            except BackendError:
                if seek: self._invalidate()
                raise
            finally:
                if not seek: self._invalidate()
        return {}

    def _invalidate(self):
        self.room.queue_edited()
        self.room.backend.changed(self.room.key)
