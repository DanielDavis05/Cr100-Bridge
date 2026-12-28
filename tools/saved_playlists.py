"""Sonos saved queues. Pin writes to a displayed playlist on a verified speaker."""
from __future__ import annotations

from collections import OrderedDict
import html
import re
import threading
import time
import xml.etree.ElementTree as ET

from backends import BackendError
import sonos_upnp

PLAYLIST = re.compile(r'SQ:[0-9]{1,10}')
CHANGED = 'Playlist changed. Reopen Sonos Playlists and try again.'


def _title(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 256
            or value != value.strip() or any(ord(c) < 32 for c in value)):
        raise BackendError('Choose a valid playlist name.')
    return value


def _tag(value):
    # Accept exactly one plain title. Do not forward other metadata changes.
    match = re.fullmatch(r'<dc:title>([^<>]{1,2048})</dc:title>', value or '')
    if not match: raise BackendError('Only playlist titles can be edited.')
    try: return _title(ET.fromstring('<t>' + match[1] + '</t>').text)
    except ET.ParseError as error: raise BackendError('Invalid playlist title.') from error


def _playlist_call(transport, action, fields):
    transport.check()
    try:
        result = sonos_upnp.soap(transport.coordinator.base, 'ContentDirectory', action, fields, timeout=5)
    except (sonos_upnp.UPnPFault, OSError) as error:
        raise BackendError('Could not confirm the playlist operation. Reopen Sonos Playlists.') from error
    transport.check()
    return result


def catalog(transport):
    """Read the native root, including the last page, to confirm deletion or identity."""
    playlists, expected = {}, None
    for _ in range(100):
        result = _playlist_call(transport, 'Browse', [
            ('ObjectID', 'SQ:'), ('BrowseFlag', 'BrowseDirectChildren'), ('Filter', '*'),
            ('StartingIndex', len(playlists)), ('RequestedCount', 100), ('SortCriteria', '')])
        try:
            page = sonos_upnp.parse_didl(result['Result'], strict=True)
            total, version = int(result['TotalMatches']), int(result['UpdateID'])
            returned = int(result['NumberReturned'])
        except (KeyError, ValueError, TypeError) as error:
            raise BackendError('Unreadable Sonos playlist list.') from error
        if (expected is not None and expected != (total, version) or not 0 <= total <= 10000
                or returned != len(page) or len(page) > 100 or len(playlists) + len(page) > total):
            raise BackendError(CHANGED)
        expected = total, version
        for entry in page:
            key = entry['id']
            if (not entry['container'] or not PLAYLIST.fullmatch(key) or key in playlists
                    or entry['parent'] != 'SQ:' or not entry['title']):
                raise BackendError(CHANGED)
            playlists[key] = entry
        if len(playlists) == total: return playlists
        if not page: break
    raise BackendError(CHANGED)


def scope(room):
    if room is None or not room.available or not room.binding.native_sonos or not room.binding.group_key:
        raise BackendError('This room does not support Sonos playlist changes.')
    return room.backend.name, room.binding.group_key


class SavedPlaylists:
    def __init__(self, house):
        self.house = house
        self.views = OrderedDict()
        self.epochs = {}
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()

    def library(self, state):
        if self.house.library is not None:
            library = self.house.by_ref.get(self.house.library)
            if library is None: raise BackendError('The configured music library is unavailable.')
            return library.state.backend
        return state.backend

    def remember(self, state, address, result):
        if not address: return
        try:
            key = scope(self.library(state))
            entries = sonos_upnp.parse_didl(result, strict=True)
        except (ValueError, BackendError): return
        with self.lock:
            for entry in entries:
                if not PLAYLIST.fullmatch(entry['id']) or not entry['container']: continue
                token = address, key, entry['id']
                self.views[token] = entry['title'], time.monotonic()
                self.views.move_to_end(token)
            while len(self.views) > 4096: self.views.popitem(last=False)

    def version(self, ref, base):
        epoch = self.epochs.get(ref, 0)
        if not epoch: return base
        containers, fields = base
        version = (int(fields.get('SavedQueuesUpdateID', 1)) + epoch) & 0xffffffff
        return ({**{k: v for k, v in containers.items() if not k.startswith('SQ:')}, 'SQ:': str(version)},
                {**fields, 'SavedQueuesUpdateID': str(version)})

    def _changed(self, room, key):
        with self.lock:
            for token in list(self.views):
                if token[1] == key: del self.views[token]
            for ref, player in self.house.by_ref.items():
                if player.state.backend.binding.group_key == key[1] and ref[0] == key[0]:
                    self.epochs[ref] = self.epochs.get(ref, 0) + 1
        room.content.playlists_changed(room.key)
        for player in self.house.players:
            player.publish_changed('ContentDirectory')

    def edit(self, state, address, action, args):
        with self.write_lock:
            return self._edit(state, address, action, args)

    def _edit(self, state, address, action, args):
        library = self.library(state)
        key = scope(library)
        room = state.backend if action == 'SaveQueue' else library
        if (not address or scope(room) != key or action == 'SaveQueue' and state.queue_source() != 'sonos'):
            raise BackendError('This queue cannot be saved as a Sonos playlist.')
        transport = room._sonos_transport()
        object_id = args.get('ObjectID', '')
        creating = action == 'SaveQueue' and not object_id
        if not creating and not PLAYLIST.fullmatch(object_id): raise BackendError(CHANGED)
        if action == 'UpdateObject':
            title, old = _tag(args.get('NewTagValue')), _tag(args.get('CurrentTagValue'))
        elif action == 'SaveQueue':
            title = _title(args.get('Title'))
        elif action != 'DestroyObject':
            raise BackendError('Unknown playlist request.')
        before = catalog(transport)
        if not creating:
            with self.lock:
                seen = self.views.get((address, key, object_id))
            if (not seen or time.monotonic() - seen[1] > 1800 or object_id not in before
                    or seen[0] != before[object_id]['title']
                    or action == 'UpdateObject' and old != seen[0]
                    or action == 'SaveQueue' and title != seen[0]):
                raise BackendError(CHANGED)
        if action != 'DestroyObject' and any(
                item['title'].casefold() == title.casefold() for k, item in before.items() if k != object_id):
            raise BackendError('A playlist with that name already exists.')
        if scope(library) != key or scope(room) != key: raise BackendError(CHANGED)
        try:
            if action == 'SaveQueue':
                reply = transport('SaveQueue', [('Title', title), ('ObjectID', object_id)])
                assigned = reply.get('AssignedObjectID', '')
                if (not PLAYLIST.fullmatch(assigned) or (assigned in before if creating else assigned != object_id)):
                    raise BackendError('The speaker did not confirm a playlist ID.')
                object_id = assigned
            else:
                fields = [('ObjectID', object_id)]
                if action == 'UpdateObject':
                    fields += [(name, '<dc:title>%s</dc:title>' % html.escape(value, quote=False))
                               for name, value in (('CurrentTagValue', old), ('NewTagValue', title))]
                _playlist_call(transport, action, fields)
            after = catalog(transport)
            if action == 'DestroyObject':
                if object_id in after: raise BackendError('Playlist deletion was not confirmed.')
            elif object_id not in after or after[object_id]['title'] != title:
                raise BackendError('Playlist name was not confirmed.')
            return {'AssignedObjectID': object_id} if action == 'SaveQueue' else {}
        finally:
            # A lost response can follow a committed write. Never replay it.
            self._changed(library, key)
