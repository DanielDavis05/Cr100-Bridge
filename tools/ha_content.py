"""Home Assistant content for the CR100's Music menu (a content.ContentSource): browse
through HA's media browser, play through HA.

Home Assistant's Sonos media browser uses the CR100's own Sonos IDs for favourites, the
library and playlists, so most object IDs are also Home Assistant media_content_ids (a
Node's ref; its kind is the media_content_type). Anything else (Radio Browser stations;
library tracks, whose HA ID is their URI) gets an ID derived under its parent.
Playing follows content.py's URI conventions; Home Assistant plays PLAIN_SCHEMES URIs as
they are.
"""
from __future__ import annotations

import dataclasses
import threading
import time
import weakref
from contextlib import contextmanager
from urllib.parse import unquote

from backends import track_revision
from content import (BROADCAST_CLASS, CACHE_TTL, PAGE_LIMIT, PLAIN_SCHEMES, TRACK_CLASS, ContentError,
                     ContentSource, Node, derived_id, item_resource)
from sonos_queue_art import SonosQueueArt, queue_target
from room_capabilities import RoomBinding

QUEUE_TTL = 2.0           # the CR100 asks for Q:0 metadata many times in a row
BROWSE_TIMEOUT = 30

# CR100 object ID -> (title, parent, Home Assistant media_content_id, media_content_type)
TOP = {
    'FV:2': ('Sonos Favorites', 'FV:', None, None),          # flattened from HA's folders
    'A:': ('Music Library', '0', 'library', 'library'),
    'A:ARTIST': ('Contributing Artists', 'A:', 'A:ARTIST', 'contributing_artist'),
    'A:ALBUMARTIST': ('Artists', 'A:', 'A:ALBUMARTIST', 'artist'),
    'A:ALBUM': ('Albums', 'A:', 'A:ALBUM', 'album'),
    'A:GENRE': ('Genres', 'A:', 'A:GENRE', 'genre'),
    'A:COMPOSER': ('Composers', 'A:', 'A:COMPOSER', 'composer'),
    'A:TRACKS': ('Tracks', 'A:', 'A:TRACKS', 'track'),
    'A:PLAYLISTS': ('Playlists', 'A:', 'A:PLAYLISTS', 'playlist'),
    'SQ:': ('Sonos Playlists', '0', 'SQ:', 'playlist'),
    'S:': ('Folders', '0', 'S:', 'directory'),
    'R:0/0': ('Radio Stations', 'R:0', 'media-source://radio_browser', 'music'),
    'AI:': ('Line-In', '0', None, None),
    'Q:0': ('Queue', 'Q:', None, None),
}
# Library levels below each category, for IDs the registry no longer has (bridge restart).
LIBRARY_LEVELS = {'ALBUM': ['album'], 'ALBUMARTIST': ['artist', 'album'], 'ARTIST': ['contributing_artist', 'album'],
                  'GENRE': ['genre', 'artist', 'album'], 'COMPOSER': ['composer', 'album'],
                  'TRACKS': ['track'], 'PLAYLISTS': ['playlist']}
NATIVE_PREFIXES = ('A:', 'SQ:', 'S:', 'FV:')
CONTAINER_CLASS = {'album': 'object.container.album.musicAlbum', 'artist': 'object.container.person.musicArtist',
                   'contributing_artist': 'object.container.person.musicArtist',
                   'composer': 'object.container.person.composer', 'genre': 'object.container.genre.musicGenre',
                   'playlist': 'object.container.playlistContainer'}


def guess(object_id):
    """(media_content_id, media_content_type) from the shape of a Sonos ID alone."""
    # FV:2/ also contains derived IDs for playlists and other HA favorites.
    # Only the favorites listing knows the corresponding media ID and type.
    if object_id.startswith('SQ:'): return object_id, 'playlist'
    if object_id.startswith('A:'):
        category, _, rest = object_id[2:].partition('/')
        levels = LIBRARY_LEVELS.get(category)
        if levels and rest: return object_id, levels[min(rest.count('/'), len(levels) - 1)]
    return None


@dataclasses.dataclass
class GenericNode(Node):
    # Keep ownership and the opaque reference together through caching and LRU eviction.
    owner: str = ''


@dataclasses.dataclass(frozen=True)
class HAQueueRevision:
    """Identity of an HA queue page, including its group and registry bindings."""
    source: tuple
    revision: int


class Content(ContentSource):
    """The household's content, browsed through any Sonos room's media_player entity
    (the room key is its entity_id)."""

    def __init__(self, ha, art=None, log=print, binding=None):
        super().__init__(art, log)
        self.ha = ha
        self.library_locks = weakref.WeakValueDictionary()
        self.queue_locks = {}
        self.queue_writers = {}   # physical leader -> writer count, or None during positional removal
        self.queue_generations = {}
        self.signatures = {}
        self.revisions = {}
        self.watches = {}
        self.closed = False
        self.on_queue_change = None
        self.binding = binding or (lambda entity: RoomBinding())
        self.queue_art = SonosQueueArt(ha, log, binding=self.binding) if art else None

    # --- Home Assistant -------------------------------------------------------------
    def browse_ha(self, entity, ha_id=None, ha_type=None):
        try:
            attributes = (self.ha.state(entity).get('attributes') or {})
            if not int(attributes.get('supported_features') or 0) & 131072:
                raise ContentError(720, 'Media browsing is unavailable for this Home Assistant player')
            request = {'type': 'media_player/browse_media', 'entity_id': entity}
            if ha_id is not None:
                request.update(media_content_id=ha_id, media_content_type=ha_type)
            return self.ha.call(request, BROWSE_TIMEOUT)
        except Exception as error:
            self.log({'event': 'browse-failed', 'entity': entity, 'id': ha_id, 'error': str(error)})
            raise ContentError(720, 'Cannot process the request: %s' % error) from error

    def close(self):
        with self.lock:
            self.closed = True
            for _, timer in self.watches.values(): timer.cancel()
            self.watches.clear()

    def watch_queue(self, entity, until):
        # HA exposes the count but no queue revision. Only poll recently viewed queues.
        with self.lock:
            if self.closed or not self.on_queue_change: return
            if entity in self.watches:
                self.watches[entity] = until, self.watches[entity][1]
                return
            timer = threading.Timer(QUEUE_TTL, self.refresh_queue, (entity,))
            timer.daemon = True
            self.watches[entity] = until, timer
            timer.start()

    def refresh_queue(self, entity):
        try:
            self.queue(entity, refresh=True)
        except Exception as error:
            self.log({'event': 'queue-refresh-failed', 'entity': entity, 'error': str(error)})
        finally:
            with self.lock:
                until, _ = self.watches.pop(entity, (0, None))
                if until > time.monotonic(): self.watch_queue(entity, until)

    def queue_page(self, key, start, count, *, fresh=False):
        nodes, revision = self._queue_snapshot(key, fresh)
        if self.binding(key).is_sonos and not fresh: self.watch_queue(key, time.monotonic() + 60)
        return nodes[start:start + min(count or PAGE_LIMIT, PAGE_LIMIT)], len(nodes), revision

    def queue(self, entity, refresh=False):
        """The room's queue as Q:0/<n> items (1-based, as the CR100 numbers tracks)."""
        return self._queue_snapshot(entity, refresh)[0]

    def queue_changed(self, key):
        with self.lock:
            self.queue_generations[key] = self.queue_generations.get(key, 0) + 1
            super().queue_changed(key)

    def _queue_source(self, entity):
        target = queue_target(self.ha, self.binding, entity)
        if not target: raise ContentError(720, 'Cannot verify the Home Assistant queue coordinator')
        return (*target, getattr(self.ha, 'connection_generation', None),
                self.queue_generations.get(entity, 0), self.queue_generations.get(target[0], 0))

    @contextmanager
    def queue_write(self, entity, *, positional=False):
        """Only index-based removal needs exclusive access. Never wait under the cache lock."""
        with self.lock:
            leader = self._queue_source(entity)[0]
            writers = self.queue_writers.get(leader, 0)
            if self.closed or writers is None or (positional and writers):
                raise ContentError(720, 'The Home Assistant queue is busy. Refresh and try again.')
            self.queue_writers[leader] = None if positional else writers + 1
        try:
            yield
        finally:
            with self.lock:
                if positional or self.queue_writers[leader] == 1:
                    del self.queue_writers[leader]
                else:
                    self.queue_writers[leader] -= 1
                if leader != entity:
                    self.queue_changed(leader)

    def added_revision(self, entity, observed):
        """Pin an insertion after queue_version publishes our own new signature.

        A first read of the newly added item can advance the signature and
        invalidate the prior page cache. Only the two cache generations can
        change here. Renderer, binding, connection and content must all match.
        The actual seek still requires a completely fresh page.
        """
        if not isinstance(observed, HAQueueRevision): return observed
        with self.lock:
            source = self._queue_source(entity)
            if (self.closed or observed.source[:-2] != source[:-2]
                    or self.revisions.get(entity, 0) != observed.revision):
                raise ContentError(720, 'The Home Assistant queue changed during insertion.')
            return HAQueueRevision(source, observed.revision)

    def checked_queue_row(self, entity, number, expected, *, refresh=False):
        """Check the controller's snapshot again at the point of a positional write."""
        if refresh:
            self._queue_snapshot(entity, True)
        with self.lock:
            current = HAQueueRevision(self._queue_source(entity), self.revisions.get(entity, 0))
            rows = self.signatures.get(entity, ())
            if self.closed or current != expected or not 1 <= number <= len(rows):
                raise ContentError(720, 'The Home Assistant queue changed. Refresh and try again.')
            return len(rows), rows[number - 1]

    def _queue_snapshot(self, entity, refresh):
        provider = getattr(self, 'queue_provider', None)
        snapshot = provider(entity) if callable(provider) else None
        if snapshot is not None:   # a bridge-owned queue (non-Sonos player)
            entries, revision = snapshot
            return [Node('Q:0/%d' % number, 'Q:0', entry.title, entry.ref, 'track', False, TRACK_CLASS,
                         uri=entry.ref, artist=entry.artist, album=entry.album, thumbnail=entry.art)
                    for number, entry in enumerate(entries, 1)], revision
        with self.lock:
            lock = self.queue_locks.setdefault(entity, threading.Lock())
        with lock:
            for _ in range(2):
                with self.lock:
                    if self.closed: return [], None
                    source = self._queue_source(entity)
                    cached = None if refresh else self.cached((entity, 'Q:0'), QUEUE_TTL)
                    if cached and cached[0] == source:
                        return cached[1], HAQueueRevision(source, self.revisions.get(entity, 0))
                try:
                    nodes = self.read_queue(source[0])
                except ContentError:
                    with self.lock:
                        if not self.closed and source != self._queue_source(entity): continue
                    raise
                signature = tuple((n.uri, n.title, n.artist, n.album) for n in nodes)
                with self.lock:
                    if self.closed: return [], None
                    if source != self._queue_source(entity): continue
                    changed = self.signatures.get(entity, signature) != signature
                    self.signatures[entity] = signature
                    if changed: self.revisions[entity] = self.revisions.get(entity, 0) + 1
                    self.store((entity, 'Q:0'), (source, nodes))
                    revision = HAQueueRevision(source, self.revisions.get(entity, 0))
                    break
            else:
                raise ContentError(720, 'Queue changed during Browse')
        if changed and self.on_queue_change and not self.closed: self.on_queue_change(entity)
        return nodes, revision

    def read_queue(self, entity):
        try:
            response = self.ha.call_service('sonos', 'get_queue', entity, response=True, timeout=BROWSE_TIMEOUT) or {}
        except Exception as error:
            self.log({'event': 'queue-failed', 'entity': entity, 'error': str(error)})
            raise ContentError(720, 'Cannot process the request: %s' % error) from error
        tracks = response.get(entity) if isinstance(response, dict) else None
        if not isinstance(tracks, list) or not all(isinstance(track, dict) for track in tracks):
            raise ContentError(720, 'Cannot verify the Home Assistant queue')
        return [Node('Q:0/%d' % number, 'Q:0', track.get('media_title') or '', track.get('media_content_id'), 'track',
                     False, TRACK_CLASS, uri=track.get('media_content_id') or '',
                     artist=track.get('media_artist') or '', album=track.get('media_album_name') or '',
                     thumbnail=next((track[k] for k in ('thumbnail', 'media_image_url', 'album_art_uri')
                                     if isinstance(track.get(k), str) and track[k]), ''))
                for number, track in enumerate(tracks, 1)]

    def decorate_queue(self, entity, nodes, start):
        """Recover artwork only for rows being returned, including hover metadata."""
        if not self.queue_art or not nodes: return nodes
        if not self.binding(entity).is_sonos: return nodes   # bridge queue rows carry their own art
        # Current-track proxy art changes as playback advances. Keep it out of
        # the cached queue nodes so a later hover cannot inherit another track's
        # image. Native page results have their own URI-validated helper cache.
        nodes = [dataclasses.replace(node) for node in nodes]
        if not all(node.thumbnail for node in nodes):
            pictures = self.queue_art.lookup(entity, [node.uri for node in nodes], start)
            for index, picture in pictures.items():
                if not nodes[index].thumbnail: nodes[index].thumbnail = picture
        # A current-track HA proxy is useful when the native endpoint is absent,
        # but never put the playing track's image on other queue entries.
        attributes = (self.ha.state(entity).get('attributes') or {})
        position = attributes.get('queue_position')
        if type(position) is not int or not start < position <= start + len(nodes): return nodes
        node = nodes[position - start - 1]
        current_uri = attributes.get('media_content_id')
        if current_uri != node.uri or not current_uri: return nodes
        picture = attributes.get('entity_picture')
        if not node.thumbnail and isinstance(picture, str): node.thumbnail = picture
        if node.thumbnail and (node.thumbnail == picture or '/api/media_player_proxy/' in node.thumbnail):
            node.art_revision = track_revision('%s:%s' % (entity, current_uri),
                                               attributes.get('media_title') or node.title,
                                               attributes.get('media_artist') or attributes.get('media_album_artist')
                                               or node.artist,
                                               attributes.get('media_album_name') or node.album,
                                               attributes.get('media_duration'))
        return nodes

    def node_from(self, parent, child, favourite=False, scope=None):
        ha_id, ha_type = child['media_content_id'], child['media_content_type']
        # A favourite keeps an FV:2 ID even when it is a playlist (SQ:2): the same playlist
        # under Sonos Playlists is a container and must not be confused with it.
        native = not scope and (ha_id.startswith('FV:2/') if favourite else ha_id.startswith(NATIVE_PREFIXES))
        object_id = ha_id if native else derived_id(parent + ('@' + scope if scope else ''), ha_id, ha_type)
        media_class = child.get('media_class') or ''
        # Favourites play at once, whatever they are (Home Assistant replaces the queue for them).
        # HA can label the native "All" child of a genre as neither playable
        # nor expandable. Its trailing slash is an actual browse level. Keep
        # the supplied media type for the next request and never send this
        # non-playable selector to the controller as a radio station.
        genre_all = (native and parent.startswith('A:GENRE/') and ha_id == parent + '/'
                     and ha_type == 'genre' and not child.get('can_play'))
        container = (bool(child.get('can_expand')) or genre_all) and not favourite
        node_type = GenericNode if scope else Node
        node = node_type(object_id, parent, child.get('title') or '', ha_id, ha_type, container,
                    CONTAINER_CLASS.get(media_class, 'object.container') if container
                    else TRACK_CLASS if media_class == 'track' and not favourite else BROADCAST_CLASS,
                    playable=bool(child.get('can_play')), thumbnail=child.get('thumbnail') or '')
        if scope: node.owner = scope
        if not container:
            node.uri = item_resource(node, ha_id)
        return node

    def favourites(self, entity):
        root = self.browse_ha(entity, '', 'favorites')
        found = []
        for folder in root.get('children') or []:
            if folder.get('can_expand'):
                found += self.browse_ha(entity, folder['media_content_id'], folder['media_content_type']).get('children') or []
            else:
                found.append(folder)
        nodes, seen = [], set()
        for child in found:
            node = self.node_from('FV:2', child, favourite=True)
            if node.object_id not in seen: seen.add(node.object_id); nodes.append(node)
        return nodes

    def playlists_changed(self, entity):
        scope = self.library_scope(entity)
        with self.lock:
            for key in list(self.cache):
                if key[0] == scope and key[1].startswith('SQ:'): del self.cache[key]
            for key, node in list(self.nodes.items()):
                if key[0] == scope and (key[1].startswith('SQ:') or node.parent_id.startswith('SQ:')):
                    self._forget_uri(scope, node)
                    del self.nodes[key]

    def library_scope(self, entity):
        """Sonos rooms in one HA config entry share a catalog. Other trees belong to one player."""
        binding = self.binding(entity)
        if binding.is_sonos and binding.group_key:
            return 'sonos', binding.group_key
        return 'entity', entity, binding.platform, binding.group_key, binding.device_id, binding.native_id

    def lookup(self, object_id, scope):
        """(media_content_id, media_content_type) to browse for a container ID."""
        if object_id in TOP and TOP[object_id][2] is not None: return TOP[object_id][2:]
        with self.lock: node = self.nodes.get((scope, object_id))
        if node and node.container: return node.ref, node.kind
        found = guess(object_id)
        if found: return found
        raise ContentError(701, 'No such object: %s' % object_id)

    def page(self, entity, object_id, start, count):
        limit = min(count or PAGE_LIMIT, PAGE_LIMIT)
        nodes = self._children(entity, object_id, start, limit)
        return nodes[start:start + limit], len(nodes)

    def children(self, entity, object_id):
        """Direct callers can open the first page without going through Browse."""
        return self._children(entity, object_id, 0, PAGE_LIMIT)

    def _children(self, entity, object_id, start=0, count=0):
        if object_id == 'Q:0': return self.queue(entity)
        scope = self.library_scope(entity)
        # The CR100 sends a Browse on A:TRACKS:<text> (and peer categories),
        # not a UPnP Search. Sonos matches substrings and keeps the original
        # parent and item IDs. Reuse the same HA snapshot for every query.
        query = ''
        if self.binding(entity).is_sonos and object_id.startswith('A:'):
            category, separator, term = object_id[2:].partition(':')
            if separator and category in LIBRARY_LEVELS:
                object_id = 'A:' + category
                query = unquote(term).casefold()
        key = scope, object_id
        with self.lock:
            lock = self.library_locks.setdefault(key, threading.Lock())
        # Coalesce identical reads only. The lock expires with the last caller.
        with lock:
            nodes = self.cached(key, CACHE_TTL)
            fresh = nodes is None
            if fresh: nodes = self._read_children(entity, object_id, scope)
            matches = [node for node in nodes if query in node.title.casefold()] if query else nodes
            with self.lock:
                if self.closed or self.library_scope(entity) != scope:
                    raise ContentError(720, 'Media source changed during Browse')
                if fresh:
                    if object_id == 'FV:2':
                        # Each HA response is the whole favorites list, including deletions.
                        for old_key, old in list(self.nodes.items()):
                            if old_key[0] == scope and old.parent_id == object_id:
                                self._forget_uri(scope, old)
                                del self.nodes[old_key]
                    self.store(key, nodes)
                for node in matches[start:start + count]: self.register(node, scope)
            return matches

    def _read_children(self, entity, object_id, scope):
        if object_id == 'AI:': return []
        if self.binding(entity).is_sonos:
            if object_id == 'FV:2': return self.favourites(entity)
            ha_id, ha_type = self.lookup(object_id, scope)
            result = self.browse_ha(entity, ha_id, ha_type)
            return [self.node_from(object_id, child) for child in result.get('children') or []]

        # HA's opaque browse tree, without inventing Sonos catalog categories.
        with self.lock: node = self.nodes.get((scope, object_id))
        if object_id != 'A:' and (not isinstance(node, GenericNode) or node.owner != entity or not node.container):
            raise ContentError(701, 'This player has no such media collection')
        result = self.browse_ha(entity) if object_id == 'A:' else self.browse_ha(entity, node.ref, node.kind)
        return [self.node_from(object_id, child, scope=entity) for child in result.get('children') or []]

    # --- CR100 side -------------------------------------------------------------------
    def metadata(self, entity, object_id):
        scope = self.library_scope(entity)
        if not self.binding(entity).is_sonos and not object_id.startswith('Q:'):
            if object_id == 'AI:':
                return Node('AI:', '0', 'Line-In', None, None, True, 'object.container', child_count=0)
            if object_id == 'A:':
                return Node('A:', '0', 'Home Assistant Media', None, None, True, 'object.container',
                            child_count=len(self._children(entity, object_id)))
            with self.lock: node = self.nodes.get((scope, object_id))
            if isinstance(node, GenericNode) and node.owner == entity: return node
            raise ContentError(701, 'This player has no such media collection')
        if object_id in TOP:
            title, parent, _, _ = TOP[object_id]
            count = len(self._children(entity, object_id))
            if object_id == 'A:TRACKS' and count:
                # R40 jumps straight to BrowseMetadata, without browsing A:.
                # HA advertises whether the entire list is playable on its
                # parent row, not on the expanded container. Register that
                # real row so "All Tracks" resolves to the same HA selection.
                try: categories = self.children(entity, parent)
                except ContentError: categories = ()
                if self.library_scope(entity) != scope:
                    raise ContentError(720, 'Media source changed during Browse')
                for node in categories:
                    if node.object_id == object_id and node.container and node.playable:
                        return dataclasses.replace(node, title=title, child_count=count)
            return Node(object_id, parent, title, None, None, True, 'object.container', child_count=count)
        if object_id.startswith('Q:0/'):
            for node in self.queue(entity):
                if node.object_id == object_id: return node
        elif object_id.startswith('FV:2/'):
            for node in self._children(entity, 'FV:2'):
                if node.object_id == object_id: return node
        else:
            with self.lock: node = self.nodes.get((scope, object_id))
            if node: return node
        raise ContentError(701, 'No such object: %s' % object_id)

    def resolve_for(self, key, uri, metadata=''):
        return self.resolve(uri, metadata, key=key)

    def resolve(self, uri, metadata='', *, key=None):
        """Use the same library as Browse, including a configured shared library."""
        if key is None:
            # Legacy direct callers without a room can only use an unambiguous registry.
            with self.lock: scopes = {scope for scope, _ in self.nodes if scope is not None}
            scope = next(iter(scopes)) if len(scopes) == 1 else None
        else:
            scope = self.library_scope(key)
        node, candidates = self.registered_item(uri, metadata, scope)
        if node and (key is None or node.parent_id != 'FV:2'): return node
        if uri.startswith(PLAIN_SCHEMES): return Node(uri, '', '', uri, 'music', False, TRACK_CLASS, uri=uri)
        if key is not None and not self.binding(key).is_sonos: return None
        for object_id in candidates:
            if key is not None and object_id.startswith('FV:2/'):
                # Rebuild the original mapping after LRU eviction or restart. Never
                # send a derived FV:2 ID to HA as a native favorite_item_id.
                try: return self.metadata(key, object_id)
                except ContentError: return None
            found = guess(object_id)
            if found: return Node(object_id, '', '', found[0], found[1], True, '')
        return None
