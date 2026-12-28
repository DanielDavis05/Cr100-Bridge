"""Spotify catalogue exposed through the original CR100's SMAPI 1.1 interface.

Spotify supplies metadata only. Playback is routed by the virtual player to a
real Sonos player; this service neither downloads nor invents audio streams.
OAuth remains on the bridge, while the legacy controller sees an anonymous
service. Request logging deliberately excludes SOAP headers and credentials.
"""
from __future__ import annotations

import collections
from contextlib import contextmanager
from concurrent.futures import Future
from functools import cache, wraps
import hashlib
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from smapi_service import ART_BYTES, IssuedItems, SmapiService, artwork_jpeg, collection, text
from spotify_client import SpotifyError
from spotify_playback import owns, resolve_playback
from spotify_menu import (ALIAS_PREFIX, FeatureLocked, LOCK_MESSAGE, menu_for_controller,
                          scoped_id, unscoped_id)


ID = re.compile(r'^spotify:(track|album|artist|playlist):([A-Za-z0-9]{22})$')
SEARCH = {'tracks': 'track', 'albums': 'album', 'artists': 'artist', 'playlists': 'playlist'}
PAGE_LIMIT = 50
SEARCH_LIMIT = 10
SEARCH_WINDOW = 50
SEARCH_SNAPSHOT_TTL = 300
SEARCH_SNAPSHOT_LIMIT = 64
CACHE_TTL = 30
POLL_INTERVAL = 300
CACHE_LIMIT = 128
NODE_LIMIT = 4000
SCOPED_CONTEXT_LIMIT = 16000
ART_LIMIT = 128
IMAGE_HOSTS = frozenset(('i.scdn.co', 'mosaic.scdn.co', 'image-cdn-ak.spotifycdn.com',
                         'image-cdn-fa.spotifycdn.com'))


class CatalogueError(Exception):
    """A safe message that may be displayed by the legacy controller."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Spotify image URLs are direct. Never allow a permitted image host to
        # redirect the bridge into a local address or another unchecked host.
        raise ValueError('Image redirects are not supported')


def _account_bound(method):
    """Pin nested browse calls to one login, including slow API requests."""
    @wraps(method)
    def call(self, *args, **kwargs):
        if hasattr(self.request, 'grant'):
            return method(self, *args, **kwargs)
        with self.lock:
            self.request.grant = self.sync_grant()
            self.request.catalog_version = self.catalog_version
        try:
            result = method(self, *args, **kwargs)
            self.sync_grant()
            return result
        finally:
            del self.request.grant
            del self.request.catalog_version
    return call


class SpotifyService(SmapiService):
    response_event = 'spotify-smapi'

    def __init__(self, host, port, client, service_id=240, name='Spotify', log=print, capabilities='1', *,
                 menu_settings=None, controller_resolver=None, folder_provider=None, on_locked=None,
                 playback_policy=None):
        self.client = client
        self._grant = self._active_grant()
        self.menu_settings = menu_settings
        self.controller_resolver = controller_resolver
        self.folder_provider = folder_provider
        self.playback_policy = playback_policy
        self.on_locked = on_locked
        self.issued_contexts = IssuedItems()
        self.lock = threading.RLock()
        self.cache = collections.OrderedDict()
        self.search_snapshots = collections.OrderedDict()
        self.search_continuations = collections.OrderedDict()
        self.search_flights = {}
        self.catalog_version = 1
        self.images = collections.OrderedDict()
        self.image_sources = collections.OrderedDict()
        # The CR100 opens its keyboard only through the native Search insertion.
        # A service-supplied itemType="search" remains an ordinary container in
        # this firmware, so Search keeps its native label/position. Its category
        # requests and callbacks still use the controller's own lock policy.
        super().__init__(host, port, service_id, name, log, '1' if menu_settings is not None else capabilities)
        self.nodes = collections.OrderedDict()
        from spotify_ui_actions import SpotifyUIActions
        self.ui_actions = SpotifyUIActions(self)
        self.root_nodes = [collection('library:playlists', 'My Playlists'),
                           collection('library:albums', 'Saved Albums'),
                           collection('library:tracks', 'Liked Songs')]
        self.search_nodes = [collection(key, key.title(), 'search') for key in SEARCH]
        self.static_nodes = [collection('root', name), collection('search', 'Search'),
                             *self.root_nodes, *self.search_nodes]
        self._remember(*self.static_nodes)

    def _active_grant(self):
        return getattr(self.client, 'grant_id', lambda: 'fixed')()

    def sync_grant(self):
        with self.lock:
            active = self._active_grant()
            if active != self._grant:
                self._grant = active
                self.invalidate_catalog()
                self.issued_contexts.clear()
                self.images.clear()
                self.image_sources.clear()
                self.nodes.clear()
                self.nodes.update((node['id'], node) for node in self.static_nodes)
                with self.ui_actions.lock:
                    self.ui_actions.contexts.clear()
            self._check_grant()
            return active

    def _check_grant(self):
        if getattr(self.request, 'grant', self._grant) != self._grant:
            raise CatalogueError('Spotify sign-in changed. Reopen Spotify from the Music menu.')
        if getattr(self.request, 'catalog_version', self.catalog_version) != self.catalog_version:
            raise CatalogueError('The Spotify catalog changed. Reopen Spotify from the Music menu.')

    def descriptor(self):
        values = super().descriptor()
        values['AvailableServiceListVersion'] = '5' if self.menu_settings is not None else '3'
        services = ET.fromstring(values['AvailableServiceDescriptorList'])
        services.find('./Service/Policy').set('PollInterval', str(POLL_INTERVAL))
        values['AvailableServiceDescriptorList'] = ET.tostring(services, encoding='unicode')
        return values

    def ui_event_handlers(self):
        """Provider actions for the optional custom native controller interface."""
        return self.ui_actions.handlers()

    def owns(self, uri, metadata=''):
        return owns(uri, metadata, service_id=self.service_id)

    def playback_policy_for(self, uri, metadata=''):
        return self.playback_policy if self.owns(uri, metadata) else None

    def resolve_playback(self, uri, metadata='', controller_ip=None):
        result, revalidate = self.prepare_playback(uri, metadata, controller_ip)
        revalidate()
        return result

    def prepare_playback(self, uri, metadata='', controller_ip=None):
        """Resolve the selection once and retain its controller and menu route."""
        address = controller_ip if controller_ip is not None else getattr(self.request, 'address', None)
        preview = getattr(self.request, 'preview', None) if controller_ip is None else None
        entry = None

        @contextmanager
        def playback_request():
            with self.request_context(address, preview):
                try:
                    yield
                except (LookupError, CatalogueError) as error:
                    # Use the player's safe UPnP fault path. FeatureLocked is
                    # already a ValueError and must remain identifiable.
                    raise ValueError(str(error)) from None

        @cache  # The URI and DIDL id/res can repeat the same alias in this request.
        def decode(value):
            nonlocal entry
            current, raw = self._resolve_scope(value)
            if entry is not None and current['id'] != entry['id']:
                raise ValueError('Playback metadata has inconsistent menu context.')
            entry = current
            if not ID.fullmatch(raw):
                raise ValueError('This menu item cannot be played.')
            return raw

        with playback_request():
            if self._closed:
                raise ValueError('Music service is closed.')
            client, service_id = self.client, self.service_id
            caller = self.caller()[1]
            with self.lock:
                grant = self.sync_grant()
                version = self.catalog_version
            if grant is None:
                raise ValueError('Sign in to Spotify before playing this item.')
            result = resolve_playback(uri, metadata, service_id=service_id,
                                      item_decoder=decode if self.menu_settings is not None else None)
            folders = self.folder_provider if entry and entry['kind'] == 'folder' else None
            revision = getattr(folders, 'revision', None)

        def revalidate():
            with playback_request():
                if (self._closed or self.client is not client or self.service_id != service_id
                        or self.caller()[1] != caller or (self.menu_settings is None) != (entry is None)):
                    raise ValueError('Spotify or controller changed. Reopen Spotify from the Music menu.')
                if entry is not None:
                    current = self._entry(entry['id'])
                    if current['kind'] != entry['kind'] or current['target'] != entry['target']:
                        raise ValueError('This menu item changed. Refresh Spotify from the Music menu.')
                    if current['kind'] == 'folder' and (self.folder_provider is not folders
                                                       or getattr(folders, 'revision', None) != revision):
                        raise ValueError('This folder changed. Refresh Spotify from the Music menu.')
                    if result[0] != self._entry_target(current) and not self._was_issued(current, result[0]):
                        raise ValueError('This cached menu item is unavailable. Refresh Spotify from the Music menu.')
                if self.sync_grant() != grant or self.catalog_version != version:
                    raise ValueError('Spotify changed. Reopen Spotify from the Music menu.')

        return result, revalidate

    def start(self):
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError('Music service is closed')
            if self._http_thread is not None:
                return
            if self.folder_provider is not None:
                self.folder_provider.start()
            if self.playback_policy is not None:
                self.playback_policy.start()
            self._start_http_server()
            self.log({'event': 'spotify-service', 'uri': self.uri, 'id': self.service_id,
                      'type': self.service_type})

    def close(self):
        # Runtime policies stop scheduling first; their finalizers must never
        # outlive the provider's HTTP listener or credential reader.
        with self._lifecycle_lock:
            if self._closed:
                return
            try:
                if self.playback_policy is not None:
                    self.playback_policy.close()
            finally:
                try:
                    if self.folder_provider is not None:
                        self.folder_provider.close()
                finally:
                    super().close()

    @contextmanager
    def _scope(self, entry_id):
        old = getattr(self.request, 'entry', None)
        self.request.entry = entry_id
        try:
            yield
        finally:
            self.request.entry = old

    def caller(self):
        """(controller MAC or None, identity) of the current request.

        A web UI preview names its controller explicitly and gets an identity of its own,
        so browsing a preview never adds to what the real controller was issued.
        """
        preview = getattr(self.request, 'preview', None)
        if preview:
            return preview, 'preview:' + preview
        address = getattr(self.request, 'address', None)
        mac = self.controller_resolver(address) if self.controller_resolver and address else None
        # An unresolved caller must not inherit another anonymous caller's issued
        # descendants merely because both currently use the default profile.
        return mac, mac.lower() if isinstance(mac, str) else address

    def _menu(self):
        settings = self.menu_settings() if callable(self.menu_settings) else self.menu_settings
        return menu_for_controller(settings, self.caller()[0])

    def _context_key(self, entry, raw):
        return self.caller()[1], entry['id'], entry['kind'], entry['target'], raw

    def _issue(self, entry, raw):
        key = self._context_key(entry, raw)
        with self.lock:
            self._check_grant()
            self.issued_contexts.remember(key, None, SCOPED_CONTEXT_LIMIT)

    def _was_issued(self, entry, raw):
        key = self._context_key(entry, raw)
        with self.lock:
            if key not in self.issued_contexts:
                return False
            self.issued_contexts.move_to_end(key)
            return True

    def _entry(self, entry_id):
        entry = next((n for n in self._menu() if n['id'] == entry_id), None)
        if entry is None:
            raise LookupError('This menu shortcut is no longer available. Refresh Spotify.')
        if entry['locked']:
            if self.on_locked and not getattr(self.request, 'preview', None):
                try:
                    self.on_locked(getattr(self.request, 'address', None), LOCK_MESSAGE)
                except Exception:
                    # Notification delivery cannot turn a denial into an allowed
                    # request or expose transport/internal exception details.
                    self.log({'event': 'spotify-lock-notice-failed'})
            raise FeatureLocked()
        return entry

    @staticmethod
    def _entry_target(entry):
        if entry['kind'] == 'builtin':
            return 'search' if entry['target'] == 'search' else 'library:' + entry['target']
        if entry['kind'] == 'folder':
            return 'folder:' + entry['target']
        return entry['target']

    def _resolve_scope(self, item_id):
        entry_id, raw = unscoped_id(item_id)
        entry = self._entry(entry_id)
        if raw.startswith('library:') and raw != self._entry_target(entry):
            raise ValueError('Invalid library menu context.')
        if raw == 'search' or raw.startswith('category:'):
            if entry['kind'] != 'builtin' or entry['target'] != 'search':
                raise ValueError('Invalid search menu context.')
        elif not (raw.startswith('folder:') or raw.startswith('library:') or ID.fullmatch(raw)):
            raise ValueError('Invalid Spotify menu item.')
        if raw.startswith('folder:') and entry['kind'] != 'folder':
            raise ValueError('Invalid folder menu context.')
        if raw.startswith('folder:'):
            folder = self._folder(entry['target'])
            def contains(node):
                return node.get('kind') == 'folder' and (node.get('id') == raw[7:]
                    or any(contains(child) for child in node.get('children', [])))
            if not contains(folder):
                raise ValueError('This folder is outside the selected shortcut.')
        elif raw != self._entry_target(entry) \
                and not (entry['kind'] == 'builtin' and entry['target'] == 'search'
                         and raw.startswith('category:') and raw[9:] in SEARCH) \
                and not self._was_issued(entry, raw):
            raise LookupError('This cached menu item is unavailable. Refresh Spotify from the Music menu.')
        return entry, raw

    def _check_scope(self):
        entry = getattr(self.request, 'entry', None)
        if entry is not None:
            self._entry(entry)

    def _scoped_node(self, node, entry_id):
        entry = self._entry(entry_id)
        scoped = dict(node)
        if not scoped['id'].startswith(ALIAS_PREFIX):
            self._issue(entry, scoped['id'])
            scoped['id'] = scoped_id(entry_id, scoped['id'])
        if scoped.get('albumId') and not scoped['albumId'].startswith(ALIAS_PREFIX):
            self._issue(entry, scoped['albumId'])
            scoped['albumId'] = scoped_id(entry_id, scoped['albumId'])
        return scoped

    def _menu_node(self, raw, label):
        if raw.startswith('spotify:'):
            kind = raw.split(':', 2)[1]
            if kind == 'track':
                return {'id': raw, 'title': label, 'itemType': 'track', 'mimeType': 'audio/mpeg',
                        'artist': '', 'album': '', 'albumId': '', 'duration': 0, 'canPlay': True, '_stub': True}
            return {**collection(raw, label, kind, can_play=kind in ('playlist', 'album')), '_stub': True}
        return collection(raw, label)

    def _root_menu(self):
        nodes = []
        for entry in self._menu():
            if entry['kind'] == 'builtin' and entry['target'] == 'search':
                # Capabilities=1 supplies this row before the root response.
                continue
            raw = self._entry_target(entry)
            # Do not fetch locked content merely to decorate its visible shortcut.
            node = collection(raw, entry['label']) if entry['locked'] else self._menu_node(raw, entry['label'])
            node['id'] = scoped_id(entry['id'], raw)
            nodes.append(node)
        return nodes

    def _folder(self, ident):
        if self.folder_provider is None:
            raise CatalogueError('Connect Spotify folders in bridge setup.')
        node = self.folder_provider.find(ident)
        if node is None:
            raise CatalogueError('This Spotify folder is unavailable. Refresh folders in bridge setup.')
        return node

    def _folder_nodes(self, ident):
        result = []
        for child in self._folder(ident).get('children', []):
            if child.get('kind') == 'folder':
                result.append(collection('folder:' + child['id'], child['name']))
            elif child.get('kind') in ('playlist', 'album', 'track'):
                result.append(self._menu_node(child['uri'], child.get('name') or 'Spotify ' + child['kind']))
        return result

    def _remember(self, *nodes):
        with self.lock:
            self._check_grant()
            for node in nodes:
                self.nodes[node['id']] = node
                self.nodes.move_to_end(node['id'])
            while len(self.nodes) > NODE_LIMIT:
                self.nodes.popitem(last=False)

    @_account_bound
    def _get(self, path, params=None, *, cache_context=None):
        self._check_scope()
        key = (path, tuple(sorted((params or {}).items())), cache_context)
        with self.lock:
            hit = self.cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL:
                self.cache.move_to_end(key)
                return hit[1]
        result = self.client.get(path, params=params)
        self._check_scope()
        if not isinstance(result, dict):
            raise CatalogueError('Spotify returned an unreadable response. Try again.')
        with self.lock:
            self._check_grant()
            self.cache[key] = (time.monotonic(), result)
            self.cache.move_to_end(key)
            while len(self.cache) > CACHE_LIMIT:
                self.cache.popitem(last=False)
        return result

    @staticmethod
    def _paging(args, limit=PAGE_LIMIT):
        try:
            index, count = int(args.get('index') or 0), int(args.get('count') or limit)
        except (TypeError, ValueError):
            raise CatalogueError('Invalid browse page.') from None
        if index < 0 or count < 0 or index > 1_000_000:
            raise CatalogueError('Invalid browse page.')
        return index, min(count or limit, limit)

    def _page(self, nodes, index, total, wrapper):
        self._check_scope()
        self._remember(*nodes)
        entry = getattr(self.request, 'entry', None)
        if entry is not None:
            nodes = [self._scoped_node(n, entry) for n in nodes]
        return ('<%s><index>%d</index><count>%d</count><total>%d</total>%s</%s>'
                % (wrapper, index, len(nodes), total, ''.join(self.entry(n) for n in nodes), wrapper))

    def _api_page(self, path, args, kind, wrapper='getMetadataResult', params=None, album=None, collection_id=None):
        index, count = self._paging(args)
        snapshot = self.ui_actions.browse_snapshot(collection_id or '')
        data = self._get(path, {**(params or {}), 'offset': index, 'limit': count}, cache_context=snapshot)
        if snapshot is not None and self.ui_actions.browse_snapshot(collection_id) != snapshot:
            snapshot = None  # Ordinary browse works; occurrence actions require verified provenance.
        return self._result(data, kind, index, wrapper, album=album, collection_id=collection_id,
                            collection_snapshot=snapshot, requested_count=count)

    def _result(self, data, kind, index, wrapper, album=None, collection_id=None, collection_snapshot=None,
                requested_count=None):
        items, total = data.get('items'), data.get('total')
        if not isinstance(items, list) or not isinstance(total, int) or total < 0:
            raise CatalogueError('Spotify cannot provide this list. Check access in bridge setup.')
        nodes = []
        for raw in items:
            item = raw
            if kind == 'playlist_item':
                item = (raw.get('item') or raw.get('track')) if isinstance(raw, dict) else None
            elif kind in ('saved_track', 'saved_album'):
                item = raw.get(kind[6:]) if isinstance(raw, dict) else None
            expected = 'track' if kind in ('playlist_item', 'saved_track') else 'album' if kind == 'saved_album' else kind
            # Preserve truthful SMAPI counts and offsets. Silently dropping null,
            # local, or episode entries can make the CR100 repeat the same page.
            # A mixed/unavailable page therefore has an explicit error instead.
            nodes.append(self._node(item, expected, album=album))
        if collection_id is not None:
            with self.lock:
                self._check_grant()
                self.ui_actions.record(collection_id, index, total, nodes, snapshot=collection_snapshot,
                                       requested_count=requested_count)
        return self._page(nodes, index, total, wrapper)

    def _node(self, item, kind=None, album=None):
        if not isinstance(item, dict):
            raise CatalogueError('This Spotify list contains unavailable items.')
        kind = kind or item.get('type')
        item_id = item.get('id')
        if kind not in ('track', 'album', 'artist', 'playlist') or not isinstance(item_id, str) \
                or not re.fullmatch('[A-Za-z0-9]{22}', item_id) or item.get('is_local'):
            raise CatalogueError('This Spotify list contains an unsupported or unavailable item.')
        if item.get('type') and item['type'] != kind:
            raise CatalogueError('This Spotify list contains an unsupported item type.')
        uri = 'spotify:%s:%s' % (kind, item_id)
        title = item.get('name')
        if not isinstance(title, str):
            raise CatalogueError('Spotify returned an item without a title.')
        artists = item.get('artists') or []
        artist = ', '.join(a['name'] for a in artists if isinstance(a, dict) and isinstance(a.get('name'), str))
        if kind == 'track':
            album = item.get('album') or album or {}
            node = {'id': uri, 'itemType': 'track', 'title': title, 'mimeType': 'audio/mpeg',
                    'artist': artist, 'album': album.get('name') or '',
                    'albumId': 'spotify:album:' + album['id'] if re.fullmatch('[A-Za-z0-9]{22}', album.get('id') or '') else '',
                    'duration': max(0, int(item.get('duration_ms') or 0) // 1000),
                    'canPlay': item.get('is_playable', True) is not False,
                    'image': self._image_url(album.get('images') or [])}
        else:
            node = collection(uri, title, kind, can_play=kind in ('album', 'playlist'), artist=artist)
            node['image'] = self._image_url(item.get('images') or [])
        return node

    def _raw_node(self, item_id):
        with self.lock:
            node = self.nodes.get(item_id)
            if node and not node.get('_stub'):
                self.nodes.move_to_end(item_id)
                return node
        match = ID.fullmatch(item_id or '')
        if not match:
            raise LookupError('No such Spotify item.')
        kind, ident = match.groups()
        node = self._node(self._get('/%ss/%s' % (kind, ident)), kind)
        self._remember(node)
        return node

    @_account_bound
    def node(self, item_id):
        if self.menu_settings is None:
            return self._raw_node(item_id)
        if isinstance(item_id, str) and item_id.startswith(ALIAS_PREFIX):
            entry, raw = self._resolve_scope(item_id)
            with self._scope(entry['id']):
                if raw.startswith('folder:'):
                    node = collection(raw, self._folder(raw[7:])['name'])
                elif raw in ('search', 'library:playlists', 'library:albums', 'library:tracks'):
                    node = collection(raw, entry['label'])
                else:
                    node = self._raw_node(raw)
                if raw == self._entry_target(entry):
                    node = {**node, 'title': entry['label']}
                return self._scoped_node(node, entry['id'])
        if getattr(self.request, 'entry', None) is not None:
            self._check_scope()
            return self._raw_node(item_id)
        raise ValueError('Refresh Spotify from the Music menu before opening this item.')

    @_account_bound
    def get_metadata(self, args):
        if self.menu_settings is None:
            return self._get_metadata_raw(args)
        item_id = args.get('id') or ''
        index, count = self._paging(args)
        if item_id == 'root':
            nodes = self._root_menu()
            with self._scope(None):
                return self._page(nodes[index:index + count], index, len(nodes), 'getMetadataResult')
        if item_id == 'search' or item_id in ('library:playlists', 'library:albums', 'library:tracks'):
            # Old cached standard-section IDs remain policy checked during the
            # upgrade. Raw arbitrary Spotify IDs cannot bypass route context.
            builtin = 'search' if item_id == 'search' else item_id[8:]
            entry = self._entry(builtin)
            raw = item_id
        else:
            entry, raw = self._resolve_scope(item_id)
        with self._scope(entry['id']):
            if raw == 'search':
                nodes = [collection('category:' + key, key.title(), 'search') for key in SEARCH]
                return self._page(nodes[index:index + count], index, len(nodes), 'getMetadataResult')
            if raw.startswith('folder:'):
                nodes = self._folder_nodes(raw[7:])
                return self._page(nodes[index:index + count], index, len(nodes), 'getMetadataResult')
            return self._get_metadata_raw({**args, 'id': raw})

    def _get_metadata_raw(self, args):
        item_id = args.get('id') or ''
        index, count = self._paging(args)
        if item_id in ('root', 'search'):
            # Capabilities=1 makes the CR100 add Search itself to the root menu.
            nodes = self.root_nodes if item_id == 'root' else self.search_nodes
            return self._page(nodes[index:index + count], index, len(nodes), 'getMetadataResult')
        libraries = {'library:playlists': ('/me/playlists', 'playlist'),
                     'library:albums': ('/me/albums', 'saved_album'),
                     'library:tracks': ('/me/tracks', 'saved_track')}
        if item_id in libraries:
            path, kind = libraries[item_id]
            return self._api_page(path, args, kind)
        match = ID.fullmatch(item_id)
        if not match:
            raise LookupError('No such Spotify collection.')
        kind, ident = match.groups()
        if kind == 'album':
            # A cached search result already carries album title/art; no per-track
            # requests. Only direct IDs need the single album metadata lookup.
            album_node = self.node(item_id)
            album = {'id': ident, 'name': album_node['title'],
                     'images': [{'url': album_node['image']}] if album_node.get('image') else []}
            return self._api_page('/albums/%s/tracks' % ident, args, 'track', album=album, collection_id=item_id)
        if kind == 'artist':
            return self._api_page('/artists/%s/albums' % ident, args, 'album',
                                  params={'include_groups': 'album,single'})
        if kind == 'playlist':
            return self._api_page('/playlists/%s/items' % ident, args, 'playlist_item', collection_id=item_id)
        raise LookupError('A track is not a browsable collection.')

    @_account_bound
    def search(self, args):
        if self.menu_settings is None:
            return self._search_raw(args)
        category = args.get('id') or ''
        if category.startswith(ALIAS_PREFIX):
            entry, raw = self._resolve_scope(category)
            if not raw.startswith('category:'):
                raise LookupError('No such Spotify search category.')
            category = raw[9:]
        else:
            entry = self._entry('search')
        with self._scope(entry['id']):
            return self._search_raw({**args, 'id': category})

    def _search_raw(self, args):
        category = args.get('id') or ''
        kind = SEARCH.get(category)
        if not kind:
            raise LookupError('No such Spotify search category.')
        index, count = self._paging(args, SEARCH_WINDOW)
        term = (args.get('term') or '').strip()
        if not term:
            return self._page([], index, 0, 'searchResult')
        if len(term) > 500:
            raise CatalogueError('Search text is too long.')
        nodes = self._search_snapshot(category, term, refresh=index == 0)
        # node() exposes the metadata cache to callers. Keep those dictionaries
        # independent of the pinned search window.
        page = [dict(node) for node in nodes[index:index + count]]
        return self._page(page, index, len(nodes), 'searchResult')

    @_account_bound
    def _search_snapshot(self, category, term, refresh=True):
        """A stable first-50-slot search window, shared by concurrent requests.

        Spotify's search total can grow with every requested offset. Passing it
        to the CR100 makes its initial 500-item cache fill chase a moving end.
        Materialize this bounded window, remove unavailable/duplicate entries,
        then expose the exact size of that window as the SMAPI total. Users can
        refine their search to find items outside the first 50 Spotify slots.
        """
        key = (category, term)
        caller_key = (self.caller()[1], key)
        owner = False
        with self.lock:
            self._check_grant()
            if not refresh:
                # Never splice a newer ordering into an evicted or cold page.
                future = self.search_continuations.get(caller_key)
                if future is None:
                    raise CatalogueError('These search results expired. Search again.')
            else:
                hit = self.search_snapshots.get(key)
                if hit and time.monotonic() - hit[0] < SEARCH_SNAPSHOT_TTL:
                    self.search_snapshots.move_to_end(key)
                    future = hit[1]
                else:
                    future = self.search_flights.get(key)
                    if future is None:
                        owner = True
                        future = self.search_flights[key] = Future()
                # Pin even a pending result so overlapping ranges see the same
                # ordering. A refresh replaces only this caller's reference.
                self.search_continuations[caller_key] = future
            self.search_continuations.move_to_end(caller_key)
            while len(self.search_continuations) > SEARCH_SNAPSHOT_LIMIT:
                self.search_continuations.popitem(last=False)
        if not owner:
            return future.result()
        try:
            snapshot = self._load_search_window(category, term)
            with self.lock:
                self._check_grant()
                self.search_snapshots[key] = (time.monotonic(), future)
                self.search_snapshots.move_to_end(key)
                while len(self.search_snapshots) > SEARCH_SNAPSHOT_LIMIT:
                    self.search_snapshots.popitem(last=False)
                del self.search_flights[key]
        except BaseException as error:
            # Remove this flight before waking waiters so a retry can start
            # immediately, even if the previous failure is still unwinding.
            with self.lock:
                if self.search_flights.get(key) is future:
                    del self.search_flights[key]
                for caller, pending in list(self.search_continuations.items()):
                    if pending is future:
                        del self.search_continuations[caller]
            future.set_exception(error)
            raise
        future.set_result(snapshot)
        return snapshot

    def _load_search_window(self, category, term):
        nodes, seen, offset, pages, raw_count = [], set(), 0, 0, 0
        for _ in range(SEARCH_WINDOW // SEARCH_LIMIT):
            data = self._get('/search', {'q': term, 'type': SEARCH[category],
                                         'offset': offset, 'limit': SEARCH_LIMIT})
            page = data.get(category)
            items = page.get('items') if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise CatalogueError('Spotify could not return these search results.')
            pages += 1
            items = items[:min(SEARCH_LIMIT, SEARCH_WINDOW - raw_count)]
            raw_count += len(items)
            for item in items:
                try:
                    node = self._node(item, SEARCH[category])
                except (CatalogueError, AttributeError, TypeError, ValueError, OverflowError):
                    continue
                if node['id'] not in seen:
                    seen.add(node['id'])
                    nodes.append(node)
            # Neither the provider's total nor next URL is trusted as a
            # global item count or a URL to fetch. Follow fixed API offsets
            # only while the provider says there is a next page.
            if not items or not page.get('next') or raw_count >= SEARCH_WINDOW:
                break
            offset += len(items)
        snapshot = tuple(nodes)
        self.log({'event': 'spotify-search-window', 'category': category,
                  'api_pages': pages, 'raw_slots': raw_count, 'results': len(snapshot)})
        return snapshot

    def invalidate_catalog(self):
        """Explicitly invalidate controller caches after a catalogue mutation."""
        with self.lock:
            self.catalog_version += 1
            self.cache.clear()
            self.search_snapshots.clear()
            self.search_continuations.clear()
            self.search_flights.clear()

    @_account_bound
    def dispatch(self, method, args):
        if method == 'getLastUpdate':
            # A clock-based version invalidates active native search caches
            # while they are being filled. Reads leave this sequence stable;
            # explicit catalogue mutations may call invalidate_catalog().
            context = ()
            if self.menu_settings is not None:
                revision = self.folder_provider.revision if self.folder_provider is not None else ''
                context = (self.caller()[1], self._menu(), revision)
            # One expired occurrence must not evict another controller's
            # lists or interrupt a search. Ordinary reads remain stable.
            refresh = self.ui_actions.cache_revision()
            if refresh: context += ('track-lists', refresh)
            with self.lock:
                version = self.issued_contexts.revision(self.catalog_version, self._grant, *context)
            return ('<getLastUpdateResult><catalog>%s</catalog><favorites>%s</favorites>'
                    '<pollInterval>%d</pollInterval></getLastUpdateResult>'
                    % (version, version, POLL_INTERVAL))
        if method == 'getMediaURI':
            if self.menu_settings is not None and isinstance(args.get('id'), str) \
                    and args['id'].startswith(ALIAS_PREFIX):
                self._resolve_scope(args['id'])
            raise CatalogueError('Play this item through a Sonos room linked to Spotify.')
        if method == 'getSessionId':
            raise CatalogueError('Connect Spotify in bridge setup.')
        return super().dispatch(method, args)

    @staticmethod
    def _image_url(images):
        candidates = [i for i in images if isinstance(i, dict) and isinstance(i.get('url'), str)]
        # Spotify normally returns largest first. Prefer a small original before
        # converting it to the CR100's 200-pixel baseline JPEG.
        candidates.sort(key=lambda i: i.get('width') or 10000)
        for candidate in candidates:
            try:
                uri = urlsplit(candidate['url'])
                if uri.scheme == 'https' and uri.hostname in IMAGE_HOSTS and uri.port in (None, 443) \
                        and not uri.username and not uri.password and not uri.fragment:
                    return candidate['url']
            except ValueError:
                continue
        return ''

    def _art_path(self, source):
        if not source:
            return ''
        key = hashlib.sha256(source.encode()).hexdigest()[:24]
        with self.lock:
            self._check_grant()
            self.image_sources[key] = source
            self.image_sources.move_to_end(key)
            while len(self.image_sources) > ART_LIMIT:
                self.image_sources.popitem(last=False)
        return 'http://%s:%d/art/%s.jpg' % (self.host, self.port, key)

    def entry(self, node, wrap=True):
        art = self._art_path(node.get('image'))
        image_field = '<albumArtURI>%s</albumArtURI>' % text(art) if art else ''
        fields = '<id>%s</id><itemType>%s</itemType><title>%s</title>' % (
            text(node['id']), node['itemType'], text(node['title']))
        playable = 'true' if node.get('canPlay') else 'false'
        if node['itemType'] == 'track':
            fields += ('<mimeType>audio/mpeg</mimeType><trackMetadata><artist>%s</artist><album>%s</album>'
                       '<albumId>%s</albumId><duration>%d</duration>%s<canPlay>%s</canPlay>'
                       '<canSkip>true</canSkip><canAddToFavorites>false</canAddToFavorites></trackMetadata>'
                       % (text(node['artist']), text(node['album']), text(node['albumId']), node['duration'],
                          image_field, playable))
            tag = 'mediaMetadata'
        else:
            fields += ('<canPlay>%s</canPlay><canEnumerate>true</canEnumerate><canScroll>false</canScroll>'
                       '<canAddToFavorites>false</canAddToFavorites>%s' % (playable, image_field))
            tag = 'mediaCollection'
        return '<%s>%s</%s>' % (tag, fields, tag) if wrap else fields

    def _fetch_art(self, source):
        if not self._image_url([{'url': source}]):
            raise ValueError('Unapproved image source')
        request = urllib.request.Request(source, headers={'User-Agent': 'CR100-Bridge/1.0'})
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=5) as response:
            if not response.headers.get('Content-Type', '').lower().startswith('image/'):
                raise ValueError('Not an image')
            if int(response.headers.get('Content-Length') or 0) > ART_BYTES:
                raise ValueError('Image too large')
            data = response.read(ART_BYTES + 1)
        return artwork_jpeg(data)

    def handle_get(self, request):
        match = re.fullmatch(r'/art/([a-f0-9]{24})\.jpg', urlsplit(request.path).path)
        if not match:
            self.reply(request, 404, b'Not found', 'text/plain')
            return
        key = match[1]
        with self.lock:
            grant = self.sync_grant()
            image = self.images.get(key)
            source = self.image_sources.get(key)
        if image is None and source:
            try:
                image = self._fetch_art(source)
            except (OSError, ValueError, ImportError):
                image = None
            if image:
                with self.lock:
                    if self.sync_grant() != grant:
                        return self.reply(request, 404, b'Not found', 'text/plain')
                    self.images[key] = image
                    self.images.move_to_end(key)
                    while len(self.images) > ART_LIMIT:
                        self.images.popitem(last=False)
        if image:
            self.reply(request, 200, image, 'image/jpeg')
        else:
            self.reply(request, 404, b'Not found', 'text/plain')

    def error_fault(self, error):
        if isinstance(error, FeatureLocked):
            return 'Client.FeatureLocked', LOCK_MESSAGE
        if isinstance(error, SpotifyError):
            code = 'Server.ServiceUnavailable'
            if error.status in (401, 403):
                # Controller auth is anonymous; OAuth is repaired on the bridge.
                message = 'Check Spotify authorization and access in bridge setup.'
            elif error.status == 429:
                message = 'Spotify is busy. Wait a little and try again.'
            elif error.status == 404:
                code, message = 'Client.ItemNotFound', 'This Spotify item is unavailable.'
            else:
                message = 'Spotify is unavailable. Try again shortly.'
            return code, message
        if isinstance(error, CatalogueError):
            return 'Client.InvalidRequest', str(error)
        if isinstance(error, (IndexError, AttributeError, TypeError, ValueError, OverflowError)):
            return 'Client.InvalidRequest', 'Invalid request or Spotify response.'
        if isinstance(error, LookupError):
            return 'Client.ItemNotFound', 'This Spotify item is unavailable.'
        return super().error_fault(error)
