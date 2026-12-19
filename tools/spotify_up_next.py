"""Present a verified native Spotify Connect session through the CR100 room queue."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import re
import secrets
import threading
import time

from backends import BackendError
from content import ContentError, Node, PAGE_LIMIT, TRACK_CLASS
from sonos_upnp import UPnPFault, soap
from spotify_client import SpotifyError
from spotify_connect import DEVICE, SpotifyConnect, _base

ITEM = re.compile(r'spotify:(track|episode):([A-Za-z0-9]{22})\Z')
ROW = re.compile(r'Q:0/([1-9][0-9]{0,2})\Z')
SOURCE = 'x-sonos-vli:'
UNAVAILABLE = 'Spotify Up Next requires the bridge’s authorized Spotify account to be active in this room.'
STALE = 'Spotify Up Next changed. Reopen the queue and try again.'
CACHE_SECONDS = 3
MAX_QUEUE = 80


def set_up_next(connect, receiver, state, tracks):
    if len(state.next_tracks) >= MAX_QUEUE and state.next_tracks[-1].provider == 'queue':
        raise BackendError('Spotify Up Next is too long to edit safely from the controller.')
    def encode(track):
        if isinstance(track, dict): return track
        from google.protobuf.json_format import MessageToDict
        return MessageToDict(track, preserving_proto_field_name=True)

    connect.queue_command(receiver, 'set_queue', next_tracks=[encode(t) for t in tracks],
                          prev_tracks=[encode(t) for t in state.prev_tracks],
                          queue_revision=state.queue_revision)


class SpotifyUpNext:
    def __init__(self, client, folders, policy=None, *, log=print):
        self.client = client
        self.policy = policy
        device_id = hashlib.sha1(b'cr100-bridge-spotify-up-next').hexdigest()
        self.connect = SpotifyConnect(client, folders, log=log, device_id=device_id)
        self.lock = threading.RLock()
        self.snapshots = {}
        self.views = OrderedDict()
        self.catalog = OrderedDict()
        self.watch = None
        self.thread = None
        self.stop = threading.Event()

    def close(self):
        self.stop.set()
        self.connect.close()

    def applies(self, room):
        if not self._source(room).startswith(SOURCE) or not self._binding(room).native_sonos:
            return False
        return not self.policy or not self.policy.owns_native_queue(room)

    @staticmethod
    def _source(room):
        avt = getattr(room, 'avt', None)
        if avt is not None:
            return avt.get('AVTransportURI') or ''
        return room.attributes.get('media_content_id') or ''

    @staticmethod
    def _binding(room):
        members = room.group_members()
        return room.backend.binding(members[0] if members else room.key)

    def _key(self, room):
        binding = self._binding(room)
        return binding.native_id, binding.native_url

    def _read(self, room, fresh=False):
        if not self.applies(room) or not self.connect.available():
            raise BackendError(UNAVAILABLE)
        key = self._key(room)
        cached = self.snapshots.get(key)
        source = room.track_reference()
        if not fresh and cached and cached[0] > time.monotonic() and cached[1] == source:
            return cached[2:]
        base = _base(key[1])
        info = self.connect.receiver_info(base + '/spotifyzc')
        cluster = self.connect.queue_state()
        receiver = info.get('deviceID', '')
        state = cluster.player_state
        if not DEVICE.fullmatch(receiver) or cluster.active_device_id != receiver or not state.track.uri:
            raise BackendError(UNAVAILABLE)
        # Spotify's receiver ID is a different identifier from the Sonos UUID.
        # Recheck the physical transport and group after the network request.
        try:
            media = soap(base, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)], 4)
        except UPnPFault:
            raise BackendError(UNAVAILABLE) from None
        if not media.get('CurrentURI', '').startswith(SOURCE) or self._key(room) != key:
            raise BackendError(UNAVAILABLE)
        result = (receiver, state)
        self.snapshots[key] = (time.monotonic() + CACHE_SECONDS, source, *result)
        return result

    @staticmethod
    def _rows(state):
        return [state.track] + [track for track in state.next_tracks if track.uri != 'spotify:delimiter']

    @staticmethod
    def _revision(receiver, state):
        return (receiver, state.session_id, state.playback_id, state.context_uri, state.queue_revision,
                state.track.uri, tuple((track.uri, track.uid, track.provider) for track in state.next_tracks))

    def token(self, room):
        cached = self.snapshots.get(self._key(room))
        if self.applies(room) and cached and cached[1] == room.track_reference():
            return self._revision(*cached[2:])
        return None

    def count(self, room):
        cached = self.snapshots.get(self._key(room))
        if self.applies(room) and cached and cached[1] == room.track_reference():
            return len(self._rows(cached[3]))
        return None

    def _metadata(self, rows):
        missing = list(dict.fromkeys(t.uri for t in rows if ITEM.fullmatch(t.uri)
                                     and not t.metadata.get('title') and t.uri not in self.catalog))
        for kind in ('tracks', 'episodes'):
            ids = [uri.rsplit(':', 1)[1] for uri in missing if uri.startswith('spotify:' + kind[:-1] + ':')]
            for start in range(0, len(ids), 50):
                try:
                    items = self.client.get('/' + kind, {'ids': ','.join(ids[start:start + 50])}).get(kind) or []
                except SpotifyError:
                    break
                for item in items:
                    if isinstance(item, dict) and item.get('uri') and item.get('name'):
                        self.catalog[item['uri']] = item
        while len(self.catalog) > 500:
            self.catalog.popitem(last=False)

    def _poll(self):
        while not self.stop.wait(5):
            with self.lock:
                if self.watch is None:
                    continue
                room, until = self.watch
                if until <= time.monotonic() or not self.applies(room):
                    self.watch = None
                    continue
                old = self.token(room)
                try:
                    self._read(room)
                except BackendError:
                    if old is None:
                        continue
                    self.snapshots.pop(self._key(room), None)
                changed = old != self.token(room)
            if changed:
                for key in room.group_members():
                    room.backend.changed(key)

    def _node(self, track, index):
        item = self.catalog.get(track.uri, {})
        title = track.metadata.get('title') or item.get('name') or 'Spotify item'
        artists = ', '.join(artist['name'] for artist in item.get('artists', []) if artist.get('name'))
        upnp_id = 'Q:0/%d' % index
        return Node(upnp_id, 'Q:0', title, track.uri, 'item', False, TRACK_CLASS,
                    uri=track.uri, artist=track.metadata.get('artist_name') or artists,
                    album=track.metadata.get('album_title') or (item.get('album') or {}).get('name', ''))

    def browse(self, room, address, udn, object_id, flag, start, count):
        with self.lock:
            view = (room.key, address)
            if not self.applies(room):
                self.views.pop(view, None)
                return None
            try:
                receiver, state = self._read(room)
            except BackendError as error:
                raise ContentError(720, str(error)) from None
            rows = self._rows(state)
            if flag == 'BrowseMetadata':
                if object_id == 'Q:0':
                    nodes = [Node('Q:0', 'Q:', 'Spotify Up Next', None, None, True,
                                  'object.container', child_count=len(rows))]
                else:
                    match = ROW.fullmatch(object_id)
                    index = int(match[1]) if match else 0
                    if not 1 <= index <= len(rows):
                        raise ContentError(701, 'No such Spotify queue item')
                    self._metadata([rows[index - 1]])
                    nodes = [self._node(rows[index - 1], index)]
                return room.content.didl(nodes, udn, queue_source='spotify'), 1, 1
            if object_id != 'Q:0':
                raise ContentError(701, 'No such Spotify queue container')
            revision = self._revision(receiver, state)
            if start and self.views.get(view) != revision:
                raise ContentError(720, STALE)
            self.views[view] = revision
            self.views.move_to_end(view)
            while len(self.views) > 128:
                self.views.popitem(last=False)
            self.watch = (room, time.monotonic() + 120)
            if self.thread is None:
                self.thread = threading.Thread(target=self._poll, name='spotify-up-next', daemon=True)
                self.thread.start()
            page = rows[start:start + min(count or PAGE_LIMIT, PAGE_LIMIT)]
            self._metadata(page)
            nodes = [self._node(track, i) for i, track in enumerate(page, start + 1)]
            return room.content.didl(nodes, udn), len(nodes), len(rows)

    def _set_queue(self, receiver, state, tracks):
        set_up_next(self.connect, receiver, state, tracks)

    def _edit(self, room, receiver, state, tracks):
        self._set_queue(receiver, state, tracks)
        self.snapshots.clear()
        room.queue_edited()

    def add(self, room, uri, as_next):
        if not ITEM.fullmatch(uri or ''):
            raise BackendError('Spotify Up Next can add individual tracks and episodes.')
        with self.lock:
            receiver, state = self._read(room, fresh=True)
            track = {'uri': uri, 'provider': 'queue', 'metadata': {'is_queued': 'true'}}
            existing = self._rows(state)
            pending = sum(t.provider == 'queue' for t in state.next_tracks)
            if pending >= MAX_QUEUE:
                raise BackendError('Spotify Up Next is full.')
            if as_next and pending:
                track['uid'] = 'q' + secrets.token_hex(8)
                self._edit(room, receiver, state, [track, *state.next_tracks][:MAX_QUEUE])
            else:
                self.connect.queue_command(receiver, 'add_to_queue', track=track)
                self.snapshots.clear()
                room.queue_edited()
            return {'FirstTrackNumberEnqueued': str(2 if as_next else pending + 2), 'NumTracksAdded': '1',
                    'NewQueueLength': str(min(len(existing) + 1, MAX_QUEUE + 1))}

    def action(self, room, address, service, action, args):
        use_queue = action == 'SetAVTransportURI' and args.get('CurrentURI', '').startswith('x-rincon-queue:')
        play_row = action == 'Seek' and args.get('Unit') == 'TRACK_NR'
        remove = action == 'RemoveTrackFromQueue'
        clear = action == 'RemoveAllTracksFromQueue'
        reorder = action == 'ReorderTracksInQueue'
        if service != 'AVTransport' or not (use_queue or play_row or remove or clear or reorder):
            return None
        with self.lock:
            observed = self.views.get((room.key, address))
            if not self.applies(room):
                if observed is not None:
                    raise BackendError(STALE)
                return None
            receiver, state = self._read(room, fresh=True)
            if use_queue:
                return {}
            if observed != self._revision(receiver, state):
                raise BackendError(STALE)
            rows = self._rows(state)
            upcoming = list(state.next_tracks)
            if play_row:
                index = int(args['Target']) - 1
                if index == 0:
                    return {}
                if not 0 < index < len(rows):
                    raise BackendError(STALE)
                from google.protobuf.json_format import MessageToDict
                self.connect.queue_command(receiver, 'skip_next',
                                           track=MessageToDict(rows[index], preserving_proto_field_name=True))
                self.snapshots.clear()
                return {}
            if clear:
                updated = [t for t in upcoming if t.provider != 'queue']
            elif remove:
                match = ROW.fullmatch(args.get('ObjectID', ''))
                index = int(match[1]) - 1 if match else -1
                if not 0 < index < len(rows) or rows[index].provider != 'queue':
                    raise BackendError('Only tracks added to the Spotify queue can be removed.')
                positions = [i for i, t in enumerate(upcoming) if t.uri != 'spotify:delimiter']
                del upcoming[positions[index - 1]]
                self._edit(room, receiver, state, upcoming)
                return {}
            else:
                start = int(args['StartingIndex']) - 1
                count = int(args['NumberOfTracks'])
                before = int(args['InsertBefore']) - 1
                queued_rows = [i for i, t in enumerate(rows) if i and t.provider == 'queue']
                if not queued_rows or count <= 0 or start not in queued_rows or start + count - 1 not in queued_rows \
                        or any(t.provider != 'queue' for t in rows[start:start + count]) \
                        or not queued_rows[0] <= before <= queued_rows[-1] + 1:
                    raise BackendError('Only tracks added to the Spotify queue can be reordered.')
                if start <= before <= start + count:
                    return {}
                moved = rows[start:start + count]
                queued = [rows[i] for i in queued_rows if not start <= i < start + count]
                insert = sum(i < before and not start <= i < start + count for i in queued_rows)
                queued[insert:insert] = moved
                ordered = iter(queued)
                updated = [next(ordered) if t.provider == 'queue' else t for t in upcoming]
            if updated != upcoming:
                self._edit(room, receiver, state, updated)
            return {}
