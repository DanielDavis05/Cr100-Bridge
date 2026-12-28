"""Sonos content for the CR100's Music menu (a content.ContentSource): the players' own
ContentDirectory, browsed in the CR100's own object IDs.

A real player already answers the IDs the CR100 browses (FV:2, A:..., SQ:, S:, R:0/0, Q:0),
and pages natively, so a Browse goes to a player page by page; only Line-In (AI:) is the
bridge's. Each entry is rebuilt as the CR100-safe DIDL every backend sends (content.py),
never passed through: modern players add URIs and metadata a 2005 controller never saw.
A Node's ref is the player's object ID; SonosNode keeps the player's own res and r:resMD
so the backend can queue or play it exactly as a Sonos controller would. The queue (Q:)
comes from the room's group coordinator; everything else from the room's own player.
"""
from __future__ import annotations

import dataclasses

from content import (BROADCAST_CLASS, PAGE_LIMIT, PLAIN_SCHEMES, TRACK_CLASS, ContentError,
                     ContentSource, Node, item_resource)
from sonos_upnp import UPnPFault, parse_didl, soap

QUEUE_TTL = 2.0           # the CR100 asks for Q:0 metadata many times in a row
BROWSE_TTL = 10.0         # other pages, while the CR100 scrolls back and forth
BROWSE_TIMEOUT = 15
# CR100 object ID -> (title, parent): the menu's top entries, whatever a player calls them
TOP = {'FV:2': ('Sonos Favorites', 'FV:'), 'A:': ('Music Library', '0'), 'SQ:': ('Sonos Playlists', '0'),
       'S:': ('Folders', '0'), 'R:0/0': ('Radio Stations', 'R:0'), 'AI:': ('Line-In', '0'), 'Q:0': ('Queue', 'Q:')}
LIBRARY_PREFIXES = ('A:', 'SQ:', 'S:')


@dataclasses.dataclass
class SonosNode(Node):
    res: str = ''            # the player's own URI for it
    res_md: str = ''         # its r:resMD (favourites): the metadata to play it with


class SonosContent(ContentSource):
    def __init__(self, backend, art=None, log=print):
        super().__init__(art, log)
        self.backend = backend
        self.generations = {}
        self.library_versions = {}

    def library_changed(self, key, updates, values):
        fields = ('SavedQueuesUpdateID', 'FavoritesUpdateID', 'ShareListUpdateID', 'SystemUpdateID')
        with self.lock:
            containers, properties = self.library_versions.get(key, ({}, {}))
            current = {**containers, **{k: v for k, v in updates.items()
                                        if k.startswith(('SQ:', 'FV:', 'A:', 'S:'))}}
            props = {**properties, **{k: str(values[k]) for k in fields if str(values.get(k)).isdigit()}}
            # A later property-only event must supersede an older container revision.
            for root, field in (('SQ:', 'SavedQueuesUpdateID'), ('FV:2', 'FavoritesUpdateID'),
                                ('S:', 'ShareListUpdateID'), ('A:', 'SystemUpdateID')):
                if props.get(field) != properties.get(field):
                    for key_id in list(current):
                        if key_id.startswith(root) and key_id not in updates: del current[key_id]
            if current == containers and props == properties: return False
            self.library_versions[key] = current, props
            self.invalidate(key, False)
            return True

    def playlists_changed(self, key):
        self.invalidate(key, False)

    def library_state(self, key):
        with self.lock: return self.library_versions.get(key, ({}, {}))

    def invalidate(self, key, queue):
        # One direct backend is one Sonos household. A library event from any
        # member supersedes pages and selections returned by the others, too.
        with self.lock:
            group = key if queue else None
            self.generations[group] = self.generations.get(group, 0) + 1
            for k in list(self.cache):
                if k[1].startswith('Q:') == queue and (not queue or k[0] == key): del self.cache[k]
            if not queue:
                self.nodes.clear()
                self.by_uri.clear()

    def player(self, key, object_id):
        if object_id.startswith('Q:'):
            if self.backend.speaker(key) is None:
                raise ContentError(720, 'The addressed Sonos player is unavailable')
            speaker = self.backend.speaker(self.backend.coordinator_of(key))
        else:
            speaker = self.backend.speaker(key) or self.backend.any_speaker()
        if speaker is None: raise ContentError(720, 'Cannot process the request: no Sonos player is reachable')
        return speaker

    def request(self, speaker, object_id, flag, start=0, count=1):
        """Read one page and its native update ID without holding the catalog lock."""
        try:
            result = soap(speaker.base, 'ContentDirectory', 'Browse', [
                ('ObjectID', object_id), ('BrowseFlag', flag), ('Filter', '*'), ('StartingIndex', start),
                ('RequestedCount', count), ('SortCriteria', '')], BROWSE_TIMEOUT)
        except UPnPFault as error:
            if error.code == 701: raise ContentError(701, 'No such object: %s' % object_id) from error
            self.log({'event': 'browse-failed', 'speaker': speaker.name, 'id': object_id, 'error': str(error)})
            raise ContentError(720, 'Cannot process the request: %s' % error) from error
        return parse_didl(result.get('Result')), int(result.get('TotalMatches') or 0), result.get('UpdateID')

    def _browse(self, key, object_id, flag, start=0, count=1, *, fresh=False):
        queue = object_id.startswith('Q:')
        for _ in range(2):
            speaker = self.player(key, object_id)
            base = speaker.base
            group = speaker.uuid if queue else None
            cache_key = (speaker.uuid, object_id, flag, start, count, base)
            with self.lock:
                generation = self.generations.get(group, 0)
                hit = None if fresh else self.cached(cache_key, QUEUE_TTL if queue else BROWSE_TTL)
            if hit and hit[0] is speaker:
                _, entries, total, revision = hit
            else:
                entries, total, revision = self.request(speaker, object_id, flag, start, count)
            nodes = [self.node_from(entry, speaker) for entry in entries]
            if speaker.base != base or queue and self.player(key, object_id) is not speaker: continue
            # Page and registry writes must be part of the same catalog epoch,
            # including a cached page revisited after an LRU eviction.
            with self.lock:
                if self.generations.get(group, 0) != generation: continue
                if not hit or hit[0] is not speaker:
                    self.store(cache_key, (speaker, entries, total, revision))
                if not queue:
                    for node in nodes: self.register(node)
                return nodes, total, (speaker.uuid, revision)
        raise ContentError(720, 'Content changed during Browse')

    def queue_page(self, key, start, count, *, fresh=False):
        return self._browse(key, 'Q:0', 'BrowseDirectChildren', start, min(count or PAGE_LIMIT, PAGE_LIMIT), fresh=fresh)

    def queue_changed(self, key):
        self.invalidate(self.backend.coordinator_of(key), True)

    def node_from(self, entry, speaker):
        object_id, res = entry['id'], entry['res']
        favourite = object_id.startswith('FV:2/') or entry['parent'] == 'FV:2'
        queued = object_id.startswith('Q:0/')
        # Favourites play at once, whatever they are, as with Home Assistant.
        container = entry['container'] and not favourite
        if container:
            upnp_class = entry['class'] if entry['class'].startswith('object.container') else 'object.container'
        elif queued or (not favourite and (entry['class'].startswith(TRACK_CLASS) or res.startswith(PLAIN_SCHEMES))):
            upnp_class = TRACK_CLASS
        else:
            upnp_class = BROADCAST_CLASS
        node = SonosNode(object_id, entry['parent'], entry['title'], object_id,
                         'favourite' if favourite else 'container' if container else 'item', container, upnp_class,
                         playable=bool(res) or object_id.startswith(LIBRARY_PREFIXES),
                         artist=entry['artist'], album=entry['album'],
                         thumbnail=self.backend.picture_url(speaker.base, entry['art']),
                         child_count=entry['child_count'], res=res, res_md=entry['res_md'])
        if not container:
            node.uri = item_resource(node, res)
        if object_id in TOP: node.title, node.parent_id = TOP[object_id]
        return node

    def top(self, key, object_id):
        """A top entry a player does not answer for itself (Line-In, an empty radio list)."""
        title, parent = TOP[object_id]
        count = 0 if object_id == 'AI:' else self.page(key, object_id, 0, 1)[1]
        return SonosNode(object_id, parent, title, None, None, True, 'object.container', child_count=count)

    def page(self, key, object_id, start, count):
        """(Nodes, TotalMatches) for children start.. of a container."""
        if object_id == 'AI:': return [], 0
        return self._browse(key, object_id, 'BrowseDirectChildren', start, min(count or PAGE_LIMIT, PAGE_LIMIT))[:2]

    def find_prefix(self, key, object_id, prefix):
        # Do not download an entire remote library for one letter jump.
        speaker = self.player(key, object_id)
        try:
            result = soap(speaker.base, 'ContentDirectory', 'FindPrefix',
                          [('ObjectID', object_id), ('Prefix', prefix)], BROWSE_TIMEOUT)
            index = int(result['StartingIndex'])
            if index < 0: raise ValueError
            return index
        except UPnPFault as error:
            raise ContentError(error.code or 720, 'Speaker could not find the prefix') from error
        except (KeyError, ValueError, TypeError) as error:
            raise ContentError(720, 'Invalid speaker prefix result') from error

    # --- ContentSource --------------------------------------------------------------------
    def children(self, key, object_id):
        nodes, total = self.page(key, object_id, 0, PAGE_LIMIT)
        while len(nodes) < total:
            more, _ = self.page(key, object_id, len(nodes), PAGE_LIMIT)
            if not more: break
            nodes += more
        return nodes

    def metadata(self, key, object_id):
        if object_id == 'AI:': return self.top(key, object_id)
        try:
            nodes, _, _ = self._browse(key, object_id, 'BrowseMetadata')
        except ContentError as error:
            if error.code == 701 and object_id in TOP: return self.top(key, object_id)
            raise
        if not nodes: raise ContentError(701, 'No such object: %s' % object_id)
        node = nodes[0]
        # Some players omit the optional childCount in Q:0 metadata.
        # The CR100 shows that omission as a literal -1 in nested menus.
        if object_id == 'Q:0' and (node.child_count is None or node.child_count < 0):
            _, total, _ = self.queue_page(key, 0, 1)
            if total < 0: raise ContentError(720, 'Invalid queue length')
            node = dataclasses.replace(node, child_count=total)
        return node

    def browse(self, key, udn, object_id, flag, start=0, count=0):
        """(DIDL-Lite, NumberReturned, TotalMatches), paged by the player itself."""
        if flag == 'BrowseMetadata':
            return self.didl([self.metadata(key, object_id)], udn), 1, 1
        nodes, total = self.page(key, object_id, start, count)
        return self.didl(nodes, udn), len(nodes), total

    def resolve_for(self, key, uri, metadata=''):
        return self.resolve(uri, metadata, key=key)

    def resolve(self, uri, metadata='', *, key=None):
        node, candidates = self.registered_item(uri, metadata)
        if node: return node
        # After a restart or catalog update, plain tracks still play by URI.
        # Recover a Sonos ID only if the household can still describe it.
        if uri.startswith(PLAIN_SCHEMES):
            return SonosNode(uri, '', '', uri, 'item', False, TRACK_CLASS, uri=uri, res=uri)
        for object_id in candidates:
            if not object_id.startswith(LIBRARY_PREFIXES + ('FV:2/',)): continue
            try:
                node = self.metadata(key, object_id)
            except ContentError:
                continue
            if node.object_id == object_id: return node
        return None
