"""Tests for Sonos SMAPI forwarding, Spotify bridge/Sonos mode, and Home Assistant mode."""
from __future__ import annotations

import http.client
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backends import BackendError
import bridge_runtime
import ha_backend
import sonos_smapi
from music_service_registry import ServiceContext, load_services, service_specs
from music_services import MusicServices
from provider_playback import QueueItem
from room_capabilities import RoomBinding
import sonos_backend
from sonos_smapi import (
    NativeSmapiPlan,
    SPOTIFY_UPSTREAM_ID,
    SonosSmapiService,
    build_forwarded_services,
    resolve_sonos_speaker,
)
import sonos_upnp
from test_backends import MemoryBackend
from test_smapi_stub import HOUSEHOLD, IV, decode_accounts
from test_zoneplayers import soap, zoneplayers, zp
import webui


def quiet(_):
    pass


class FakeItem:
    def __init__(
        self,
        item_id,
        title,
        kind='mediaMetadata',
        item_type='track',
        artist='',
        album_art_uri='',
        source_transport='smapi',
        raw=None,
    ):
        self.item_id = item_id
        self.title = title
        self.kind = kind
        self.item_type = item_type
        self.artist = artist
        self.summary = ''
        self.album_art_uri = album_art_uri
        self.source_transport = source_transport
        self.raw = raw or {}


class FakeResult:
    def __init__(self, items, index=0, total=None, transport='smapi'):
        self.items = list(items)
        self.index = index
        self.count = len(self.items)
        self.total = len(self.items) if total is None else total
        self.transport = transport


class FakeBrowser:
    def __init__(self, service_id, service_name, tree, *, search_categories=('artists', 'tracks', 'all'),
                 search_results=None, serial=7, udn=None, root_transport='smapi'):
        self.service_id = str(service_id)
        self.service_name = service_name
        self.available_search_categories = list(search_categories)
        self.tree = tree
        self.search_results = search_results or {}
        self.account = SimpleNamespace(
            service_id=service_id,
            serial_number=serial,
            udn=udn or f'SA_RINCON{service_id * 256 + 7}_X_#Svc{service_id * 256 + 7}-0-Token',
        )
        self.music_service = SimpleNamespace(desc=self.account.udn)
        self.root_transport = root_transport
        self.calls = []

    def get_metadata(self, item='root', index=0, count=100):
        self.calls.append(('get_metadata', item, index, count))
        key = item.item_id if hasattr(item, 'item_id') else item
        items = self.tree.get(key, [])
        if self.root_transport == 'content' and key == 'root':
            return FakeResult(items, index=0, total=len(items), transport='content')
        return FakeResult(items[index:index + count], index=index, total=len(items), transport='smapi')

    def search(self, category, term='', index=0, count=100):
        self.calls.append(('search', category, term, index, count))
        items = self.search_results.get((category, term.lower()), [])
        return FakeResult(items[index:index + count], index=index, total=len(items), transport='smapi')


def smapi_call(service, method, body_xml=''):
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<s:Body><{method} xmlns="http://www.sonos.com/Services/1.1">{body_xml}</{method}></s:Body>'
        '</s:Envelope>'
    ).encode('utf-8')
    conn = http.client.HTTPConnection(service.host, service.port, timeout=5)
    try:
        conn.request('POST', '/smapi', body=envelope, headers={'Content-Type': 'text/xml; charset="utf-8"'})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def fake_playback_builder(browser, item):
    sid = int(browser.service_id)
    sn = browser.account.serial_number
    desc = browser.account.udn
    item_type = item.item_type.rsplit('.', 1)[-1].lower()
    if item_type in ('stream', 'program'):
        scheme = 'x-sonosapi-radio' if item_type == 'program' else 'x-sonosapi-stream'
        uri = f'{scheme}:{item.item_id}?sid={sid}&flags=104&sn={sn}'
    else:
        uri = f'x-sonos-http:{item.item_id}.mp3?sid={sid}&flags=32&sn={sn}'
    didl = (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        f'<item id="10030020{item.item_id}" restricted="true">'
        f'<dc:title>{escape(item.title)}</dc:title>'
        '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
        f'<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">{escape(desc)}</desc>'
        '</item></DIDL-Lite>'
    )
    return QueueItem(uri, didl), item_type


class SonosSmapiServiceTests(unittest.TestCase):
    def setUp(self):
        self.album = FakeItem('plex:album:1', 'Brandenburg Concertos', kind='mediaCollection', item_type='album')
        self.folder = FakeItem('plex:dir:1', 'By Album', kind='mediaCollection', item_type='container')
        self.track = FakeItem(
            'plex:track:42',
            'Concerto No. 1',
            kind='mediaMetadata',
            item_type='track',
            artist='Bach',
            raw={'trackMetadata': {'artist': 'Bach', 'album': 'Brandenburg Concertos', 'duration': 245}},
        )
        self.program = FakeItem('plex:shuffle:1', 'Shuffle All', kind='mediaMetadata', item_type='program')
        self.browser = FakeBrowser(
            212,
            'Plex',
            tree={
                'root': [self.folder, self.program],
                'plex:dir:1': [self.album],
                'plex:album:1': [self.track],
            },
            search_categories=('artists', 'tracks', 'all'),
            search_results={('tracks', 'bach'): [self.track]},
        )
        self.service = SonosSmapiService(
            '127.0.0.1',
            0,
            260,
            'Plex',
            212,
            'Plex',
            lambda: self.browser,
            log=quiet,
            playback_builder=fake_playback_builder,
        )
        self.service.start()
        self.addCleanup(self.service.close)

    def test_search_pages_each_soco_variant_independently(self):
        from soco.music_services.browser import MusicServiceBrowser
        browser = MusicServiceBrowser.__new__(MusicServiceBrowser)
        browser.music_service = SimpleNamespace(
            available_search_categories=['tracks'],
            available_search_variants={'tracks': ['SearchTitle', 'LibrarySearchTitle']},
            _get_search_variants=lambda: {'tracks': [('SearchTitle', 'A'), ('LibrarySearchTitle', 'B')]})
        def search(key, term, index, count):
            return {'total': 2, 'items': [{'id': key + str(i), 'title': key + str(i), 'itemType': 'track'}
                                        for i in range(index, min(index + count, 2))]}
        browser._scoped_client = lambda: SimpleNamespace(search=search)
        self.service._browser = browser
        categories = self.service._get_search_categories()
        self.assertEqual([label for _, label in categories], ['Tracks (Catalog)', 'Tracks (Library)'])
        for (key, _), prefix in zip(categories, 'AB'):
            for index in range(2):
                result = ET.fromstring(self.service.search(dict(id=key, term='x', index=index, count=1)))
                self.assertEqual(result.findtext('total'), '2')
                self.assertEqual(result.findtext('.//title'), prefix + str(index))

    def test_invalid_artwork_does_not_break_browse(self):
        self.track.album_art_uri = 'https://example.org:bad/cover'
        self.assertNotIn('albumArtURI', self.service.entry(self.track))

    def test_artwork_pins_addresses_and_checks_redirects(self):
        from socket import AF_INET, SOCK_STREAM
        public = (AF_INET, SOCK_STREAM, 6, '', ('8.8.8.8', 80))
        private = (AF_INET, SOCK_STREAM, 6, '', ('192.168.1.20', 32400))
        redirect = Mock(status=302)
        redirect.getheader.return_value = 'http://local:32400/cover'
        with patch('sonos_smapi.socket.getaddrinfo', side_effect=[[public], [private], [private]]), \
                patch('sonos_smapi.socket.socket') as sock, \
                patch('http.client.HTTPConnection.request'), \
                patch('http.client.HTTPConnection.getresponse') as response:
            response.return_value.__enter__.return_value = redirect
            with self.assertRaises(ValueError):
                sonos_smapi._read_art('http://public/cover', ())
            sock.return_value.connect.assert_called_once_with(public[-1])
            conn = sonos_smapi._art_connection(sonos_smapi.urlsplit('http://local:32400/cover'),
                                               {'http://192.168.1.20:32400'})
            conn.close()
            sock.return_value.connect.assert_called_with(private[-1])

    def test_expansion_rejects_mixed_oversized_or_slow_pages(self):
        for page in (FakeResult([self.track, self.folder]), FakeResult([self.track], total=1001)):
            self.browser.get_metadata = Mock(return_value=page)
            with self.assertRaises(ValueError):
                self.service._expand_container_tracks(self.album)
        self.browser.get_metadata = Mock(return_value=FakeResult([self.track]))
        with patch('sonos_smapi.time.monotonic', side_effect=[0, 31]), self.assertRaises(ValueError):
            self.service._expand_container_tracks(self.album)

    def test_album_fallback_paginates_and_rejects_incomplete_pages(self):
        tracks = [FakeItem('track:%d' % i, 'Track') for i in range(212)]
        self.browser.tree[self.album.item_id] = tracks
        entries = self.service._expand_container_tracks(self.album)
        self.assertEqual(len(entries), len(tracks))
        self.assertIn('track:211', entries[-1].uri)
        self.assertEqual([call[2] for call in self.browser.calls], [0, 100, 200])
        self.browser.get_metadata = Mock(return_value=FakeResult([], total=212))
        with self.assertRaisesRegex(ValueError, 'Could not load all tracks'):
            self.service._expand_container_tracks(self.album)

    def test_browse_search_and_metadata_round_trip(self):
        # Root browse
        status, body = smapi_call(self.service, 'getMetadata', '<id>root</id><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        root = ET.fromstring(body)
        ns = {'m': 'http://www.sonos.com/Services/1.1'}
        collections = root.findall('.//m:mediaCollection', ns)
        metas = root.findall('.//m:mediaMetadata', ns)
        self.assertEqual(len(collections), 1)
        self.assertEqual(collections[0].find('m:title', ns).text, 'By Album')
        self.assertEqual(collections[0].find('m:canPlay', ns).text, 'false')
        folder_token = collections[0].find('m:id', ns).text
        self.assertTrue(folder_token.startswith('sm_'))

        self.assertEqual(len(metas), 1)
        self.assertEqual(metas[0].find('m:itemType', ns).text, 'program')
        program_token = metas[0].find('m:id', ns).text

        # Drill into folder -> album (passes original FakeItem back to browser!)
        status, body = smapi_call(self.service, 'getMetadata', f'<id>{folder_token}</id><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        self.assertIs(self.browser.calls[-1][1], self.folder)
        album_node = ET.fromstring(body).find('.//m:mediaCollection', ns)
        self.assertEqual(album_node.find('m:itemType', ns).text, 'album')
        self.assertEqual(album_node.find('m:canPlay', ns).text, 'true')
        album_token = album_node.find('m:id', ns).text

        # Drill into album -> track
        status, body = smapi_call(self.service, 'getMetadata', f'<id>{album_token}</id><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        track_node = ET.fromstring(body).find('.//m:mediaMetadata', ns)
        self.assertEqual(track_node.find('m:title', ns).text, 'Concerto No. 1')
        self.assertEqual(track_node.find('.//m:artist', ns).text, 'Bach')
        self.assertEqual(track_node.find('.//m:duration', ns).text, '245')
        track_token = track_node.find('m:id', ns).text

        # Search categories omit generic "all" when specific categories exist
        status, body = smapi_call(self.service, 'getMetadata', '<id>search</id><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        cats = [n.find('m:id', ns).text for n in ET.fromstring(body).findall('.//m:mediaCollection', ns)]
        self.assertEqual(cats, ['artists', 'tracks'])

        # Search execution
        status, body = smapi_call(self.service, 'search', '<id>tracks</id><term>bach</term><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        self.assertEqual(ET.fromstring(body).find('.//m:mediaMetadata/m:title', ns).text, 'Concerto No. 1')

        # Resolve playback for track (queued), program (direct), and album (container + expand fallback)
        track_uri = f'x-sonos-http:{track_token}.mp3?sid=260&flags=0'
        self.assertTrue(self.service.owns(track_uri))
        resolved_uri, plan = self.service.resolve_playback(track_uri)
        self.assertIsInstance(plan, NativeSmapiPlan)
        self.assertFalse(plan.direct)
        self.assertIn('plex:track:42', resolved_uri)
        self.assertIsNone(plan.fallback_uri)

        prog_uri = f'x-sonosapi-radio:{program_token}?sid=260&flags=0'
        self.assertTrue(self.service.owns(prog_uri))
        _, prog_plan = self.service.resolve_playback(prog_uri)
        self.assertTrue(prog_plan.direct)
        self.assertTrue(prog_plan.candidates[0].uri.startswith('x-sonosapi-radio:'))

        album_uri = f'x-rincon-cpcontainer:1004206c{album_token}'
        album_didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            f'<container id="1004206c{album_token}">'
            f'<desc id="cdudn">SA_RINCON{self.service.service_type}_bridge</desc>'
            '</container></DIDL-Lite>'
        )
        self.assertTrue(self.service.owns(album_uri, album_didl))
        _, album_plan = self.service.resolve_playback(album_uri, album_didl)
        self.assertFalse(album_plan.direct)
        self.assertTrue(album_plan.candidates[0].uri.startswith('x-rincon-cpcontainer:1004206c'))
        expanded = album_plan.expand_tracks()
        self.assertEqual(len(expanded), 1)
        self.assertIn('plex:track:42', expanded[0].uri)

        # Non-playable folder rejects playback cleanly
        folder_uri = f'x-rincon-cpcontainer:1006206c{folder_token}'
        folder_didl = album_didl.replace(album_token, folder_token)
        with self.assertRaisesRegex(ValueError, 'cannot be played directly'):
            self.service.resolve_playback(folder_uri, folder_didl)

    def test_sonos_managed_spotify_populates_canonical_fallback_for_non_sonos_rooms(self):
        sp_track = FakeItem(
            'spotify:track:4cOdK2wGLETKBW3PvgPWqT',
            'Never Gonna Give You Up',
            kind='mediaMetadata',
            item_type='track',
            source_transport='content',
        )
        sp_browser = FakeBrowser(
            SPOTIFY_UPSTREAM_ID,
            'Spotify',
            tree={'root': [sp_track]},
            root_transport='content',
        )
        svc = SonosSmapiService(
            '127.0.0.1',
            0,
            261,
            'Spotify',
            SPOTIFY_UPSTREAM_ID,
            'Spotify',
            lambda: sp_browser,
            log=quiet,
            playback_builder=fake_playback_builder,
        )
        svc.start()
        self.addCleanup(svc.close)

        status, body = smapi_call(svc, 'getMetadata', '<id>root</id><index>0</index><count>10</count>')
        self.assertEqual(status, 200)
        ns = {'m': 'http://www.sonos.com/Services/1.1'}
        token = ET.fromstring(body).find('.//m:mediaMetadata/m:id', ns).text
        _, plan = svc.resolve_playback(f'x-sonos-http:{token}.mp3?sid=261&flags=0')
        self.assertEqual(plan.fallback_uri, 'spotify:track:4cOdK2wGLETKBW3PvgPWqT')
        self.assertEqual(plan.fallback_kind, 'music')


class RegistryAndSpotifyModeTests(unittest.TestCase):
    def _discovered(self):
        return [
            {'id': 12, 'name': 'Spotify', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False},
            {'id': 212, 'name': 'Plex', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False},
            {'id': 303, 'name': 'Sonos Radio', 'auth_type': 'DeviceLink', 'active': True, 'needs_reauth': False},
            {'id': 204, 'name': 'Apple Music', 'auth_type': 'AppLink', 'active': False, 'needs_reauth': True},
        ]

    def test_discovery_failover_and_recovery(self):
        config = {'sonos': {'hosts': ['first', 'second']}}
        discover = Mock(side_effect=[TimeoutError(), self._discovered()])
        self.assertEqual(sonos_smapi.discover_household(config, {}, quiet, discover)[0], 'second')
        event = Mock()
        event.wait.return_value = False
        with patch('sonos_smapi.discover_household', side_effect=[None, ('second', 'sonos-hosts', [])]):
            sonos_smapi.retry_discovery(config, {}, quiet, event)
        event.set.assert_called_once()
        self.assertEqual(event.wait.call_count, 2)
        event.reset_mock()
        with patch('sonos_smapi.discover_household', return_value=None):
            sonos_smapi.retry_discovery(config, {}, quiet, event)
        event.set.assert_not_called()
        self.assertEqual(event.wait.call_count, 5)

    def test_service_identity_survives_other_account_changes(self):
        config = {'sonos_smapi': {'enabled': True, 'host': 'speaker', 'base_port': 0}}
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: ())
        def build(disabled):
            config['sonos_smapi']['disabled_services'] = disabled
            services = build_forwarded_services(config, ctx, discover=lambda host: self._discovered())
            for service in services:
                self.addCleanup(service.close)
            return services[-1]
        first, second = build([]), build([212])
        self.assertEqual(first.service_id, second.service_id)
        self.assertNotEqual(first.descriptor()['AvailableServiceListVersion'],
                            second.descriptor()['AvailableServiceListVersion'])

    def test_discovery_uses_one_descriptor_read_and_prefers_active_account(self):
        soco, music_service, browser, _ = sonos_smapi._import_soco()
        speaker = Mock()
        speaker.musicServices.ListAvailableServices.return_value = {
            'AvailableServiceDescriptorList': '<Services>' + ''.join(
                '<Service Id="%s" Name="Service %s"><Policy Auth="AppLink"/></Service>' % (i, i)
                for i in range(1, 51)) + '</Services>'}
        accounts = [SimpleNamespace(service_id=12, token=token, serial_number=i)
                    for i, token in enumerate(('needs_reauth', 'valid', 'another'))]
        with patch.object(music_service, '_music_services_data', None), \
                patch.object(sonos_smapi.socket, 'gethostbyname', return_value='10.0.0.4') as resolve, \
                patch.object(soco, 'SoCo', return_value=speaker) as factory, \
                patch.object(browser, 'get_accounts', return_value=accounts):
            result = sonos_smapi.discover_sonos_services('living.local')
        resolve.assert_called_once_with('living.local')
        factory.assert_called_once_with('10.0.0.4')
        speaker.musicServices.ListAvailableServices.assert_called_once()
        speaker.systemProperties.GetString.assert_not_called()
        speaker.deviceProperties.GetHouseholdID.assert_not_called()
        self.assertEqual(len(result), 1)
        self.assertIs(result[0]['_account'], accounts[1])
        self.assertTrue(result[0]['active'])

    def test_sonos_spotify_attaches_real_bridge_queue_without_second_catalogue(self):
        with tempfile.TemporaryDirectory() as root:
            config = {
                'spotify_music_service': {'mode': 'sonos', 'enabled': True, 'client_id': 'a' * 32},
                'sonos_smapi': {'host': '192.168.1.101', 'base_port': 0},
                'bridge_playback': {'relay': False},
            }
            path = Path(root) / 'config.json'
            path.write_text(json.dumps(config))
            with patch.object(sonos_smapi, 'discover_sonos_services', return_value=self._discovered()):
                service = load_services(config, path, '127.0.0.1', log=quiet)
            self.addCleanup(service.close)
            self.assertIsInstance(service, SonosSmapiService)
            house = SimpleNamespace(music_service=service, log=quiet, settings_rooms=lambda: ())
            ha = Mock(listeners=[])
            ha.state.return_value = {'state': 'idle', 'attributes': {'supported_features': ha_backend.PLAY_MEDIA}}
            line_in = Mock()
            line_in.binding.return_value = RoomBinding(platform='cast')
            backend = ha_backend.HABackend(ha, quiet, line_in=line_in, settings=Mock())
            self.addCleanup(backend.close)
            runtime = bridge_runtime.configure(house, [backend], path, '127.0.0.1')
            self.assertIsNotNone(runtime)
            self.assertIs(backend.bridge, runtime)
            self.assertIsNone(backend.spotify_up_next)
            try:
                source = runtime.sources.get('spotify')
                self.assertEqual(source.client.token_file, path.parent / 'spotify-token.json')
                ident = '4cOdK2wGLETKBW3PvgPWqT'
                room = backend.room('media_player.cast')
                item = FakeItem('spotify:track:' + ident, 'Track')
                service._browser = FakeBrowser(12, 'Spotify', {'root': [item]})
                service._playback_builder = fake_playback_builder
                token = service._token_for(item)
                _, plan = service.resolve_playback(f'x-sonos-http:{token}.mp3?sid={service.service_id}')
                with patch.object(source.client, 'get', return_value={'id': ident, 'name': 'Track'}), \
                        patch.object(runtime, 'connect_available', return_value=True):
                    room.enqueue_native_smapi(plan)
                self.assertEqual(room.bridge.queue.snapshot()[0].ref, 'spotify:track:' + ident)
            finally:
                runtime.close()

    def test_bridge_managed_spotify_excludes_upstream_spotify_and_forwards_others(self):
        config = {
            'spotify_music_service': {'enabled': True, 'mode': 'bridge', 'name': 'Spotify', 'client_id': ''},
            'sonos_smapi': {'enabled': True, 'host': '192.168.1.101', 'base_port': 0},
        }
        self.assertEqual([name for name, _ in service_specs(config)], ['spotify'])
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: ())
        services = build_forwarded_services(
            config,
            ctx,
            used_ids=[240],
            discover=lambda ip: self._discovered(),
            browser_builder=lambda entry: FakeBrowser(entry['id'], entry['name'], {'root': []}),
        )
        try:
            self.assertEqual([s.name for s in services], ['Plex', 'Sonos Radio'])
            self.assertEqual([s.upstream_service_id for s in services], [212, 303])
            self.assertEqual([s.service_id for s in services], [260 + 212, 260 + 303])
        finally:
            for s in services:
                s.close()

    def test_sonos_managed_spotify_replaces_bridge_spotify_even_when_forwarding_disabled(self):
        config = {
            'spotify_music_service': {'enabled': True, 'mode': 'sonos', 'name': 'Sonos Spotify'},
            'sonos_smapi': {'enabled': False, 'host': '192.168.1.101', 'base_port': 0},
        }
        # Bridge-managed spotify provider must NOT be emitted when mode == 'sonos'.
        self.assertEqual(service_specs(config), [])
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: ())
        services = build_forwarded_services(
            config,
            ctx,
            discover=lambda ip: self._discovered(),
            browser_builder=lambda entry: FakeBrowser(entry['id'], entry['name'], {'root': []}),
        )
        try:
            self.assertEqual([s.name for s in services], ['Sonos Spotify'])
            self.assertEqual([s.upstream_service_id for s in services], [12])
        finally:
            for s in services:
                s.close()

    def test_disabled_services_filters_individual_forwarded_services(self):
        config = {
            'sonos_smapi': {'enabled': True, 'host': '192.168.1.101', 'disabled_services': [303], 'base_port': 0},
        }
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: ())
        services = build_forwarded_services(
            config,
            ctx,
            discover=lambda ip: self._discovered(),
            browser_builder=lambda entry: FakeBrowser(entry['id'], entry['name'], {'root': []}),
        )
        try:
            self.assertEqual([s.name for s in services], ['Plex'])
        finally:
            for s in services:
                s.close()

    def test_resolve_sonos_speaker_prefers_ha_library_entity_in_ha_mode(self):
        ha_mock = SimpleNamespace(
            line_in=SimpleNamespace(
                bindings={
                    'media_player.cast': RoomBinding(platform='cast'),
                    'media_player.kitchen': RoomBinding(
                        platform='sonos', native_id='RINCON_1', native_url='http://192.168.1.50:1400'
                    ),
                    'media_player.den': RoomBinding(
                        platform='sonos', native_id='RINCON_2', native_url='http://192.168.1.101:1400'
                    ),
                }
            )
        )
        config = {'backend': 'ha', 'music_menu': {'library_entity': 'media_player.den'}}
        ip, source = resolve_sonos_speaker(config, backends={'ha': ha_mock}, allow_ssdp=False)
        self.assertEqual((ip, source), ('192.168.1.101', 'home-assistant'))


class PlaybackRoutingTests(unittest.TestCase):
    def test_no_expansion_on_ambiguous_enqueue_failure(self):
        expand = Mock()
        plan = NativeSmapiPlan((QueueItem('album', ''),), False, 'Plex', expand_tracks=expand)
        room = Mock(attributes={})
        for cause in (TimeoutError(), sonos_upnp.UPnPFault('AddURIToQueue', None),
                      sonos_upnp.UPnPFault('AddURIToQueue', 701)):
            failure = BackendError('failed')
            failure.__cause__ = cause
            room._enqueue_provider_plan.side_effect = room._sonos_upnp_avt.side_effect = failure
            with self.assertRaises(BackendError):
                sonos_backend.SonosRoom._enqueue_native_plan(room, plan)
            with self.assertRaises(BackendError):
                ha_backend.HARoom._ha_enqueue_native_plan(room, 'base', plan)
        expand.assert_not_called()

    def test_incomplete_ha_binding_never_mutates_queue(self):
        backend = Mock()
        backend.binding.return_value = RoomBinding(platform='sonos', native_url='http://192.168.1.2:1400')
        backend.settings_coordinator.return_value = None
        room = ha_backend.HARoom(backend, 'media_player.den', quiet)
        plan = NativeSmapiPlan((QueueItem('track', ''),), False, 'Plex')
        with patch.object(sonos_upnp, 'soap') as soap_call, self.assertRaises(BackendError):
            room.play_native_smapi(plan)
        soap_call.assert_not_called()

    def test_sonos_room_plays_direct_stream_and_falls_back_to_expanded_tracks(self):
        room = sonos_backend.SonosRoom.__new__(sonos_backend.SonosRoom)
        fake_coord = SimpleNamespace(avt={'CurrentTrack': '1', 'NumberOfTracks': '3'})
        room.backend = SimpleNamespace(
            coordinator_of=lambda k: 'RINCON_1',
            speakers={'RINCON_1': fake_coord},
            lock=sonos_backend.threading.RLock(),
        )
        room.key = 'RINCON_1'
        calls = []
        room.transport_call = lambda action, args=(), ignore=(): calls.append((action, dict(args))) or {
            'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '2'
        }
        room.play = lambda: calls.append(('Play', {}))
        room.clear_queue = lambda: calls.append(('ClearQueue', {}))
        room.play_track = lambda n: calls.append(('PlayTrack', {'n': n}))
        room.playing_queue = lambda: True
        room.queue_edited = lambda: None

        # Direct stream uses SetAVTransportURI + Play (never AddURIToQueue)
        stream_plan = NativeSmapiPlan(
            candidates=(QueueItem('x-sonosapi-radio:st1?sid=303&flags=104&sn=13', '<DIDL-Lite/>'),),
            direct=True,
            service_name='Sonos Radio',
        )
        room.play_native_smapi(stream_plan)
        self.assertEqual([c[0] for c in calls], ['SetAVTransportURI', 'Play'])

        # Container falls back to expanded tracks when AddURIToQueue fails on cpcontainer
        calls.clear()
        def fake_add(uri, md, as_next=False):
            calls.append(('AddToQueue', uri))
            if uri.startswith('x-rincon-cpcontainer:'):
                raise BackendError('UPnP 714') from sonos_upnp.UPnPFault('AddURIToQueue', 714)
            return {'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '2'}
        room.add_to_queue = fake_add

        album_plan = NativeSmapiPlan(
            candidates=(QueueItem('x-rincon-cpcontainer:1004206calb1?sid=212&flags=8300&sn=7', '<DIDL-Lite/>'),),
            direct=False,
            service_name='Plex',
            expand_tracks=lambda: (
                QueueItem('x-sonos-http:t1.mp3?sid=212&flags=32&sn=7', '<DIDL-Lite/>'),
                QueueItem('x-sonos-http:t2.mp3?sid=212&flags=32&sn=7', '<DIDL-Lite/>'),
            ),
        )
        room.play_native_smapi(album_plan)
        self.assertIn(('AddToQueue', 'x-sonos-http:t1.mp3?sid=212&flags=32&sn=7'), calls)
        self.assertIn(('AddToQueue', 'x-sonos-http:t2.mp3?sid=212&flags=32&sn=7'), calls)
        self.assertEqual(calls[-1], ('PlayTrack', {'n': 1}))

    def test_ha_room_sonos_uses_native_upnp_and_non_sonos_handles_fallback_or_rejects(self):
        # 1. Sonos speaker in Home Assistant mode plays Plex natively via UPnP
        soap_calls = []
        ha_mock = SimpleNamespace(
            connected=SimpleNamespace(is_set=lambda: True),
            state=lambda e: {'state': 'idle', 'attributes': {'queue_position': 1}},
        )
        sonos_binding = RoomBinding(
            platform='sonos', native_id='RINCON_AMP01400', native_url='http://192.168.1.101:1400'
        )
        cast_binding = RoomBinding(platform='cast')
        backend = SimpleNamespace(
            ha=ha_mock,
            binding=lambda e: sonos_binding if e == 'media_player.amp' else cast_binding,
            settings_coordinator=lambda e: 'media_player.amp' if e == 'media_player.amp' else None,
            bridge_player=lambda e, r=None: fake_bridge if e == 'media_player.cast' else None,
            changed=lambda e: None,
            spotify_up_next=None,
        )
        fake_bridge = SimpleNamespace(
            replace=Mock(),
            enqueue=Mock(return_value={'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '1'}),
        )

        sonos_room = ha_backend.HARoom(backend, 'media_player.amp', quiet)
        sonos_room.queue_edited = Mock()
        plex_plan = NativeSmapiPlan(
            candidates=(QueueItem('x-sonos-http:plex_t1.mp3?sid=212&flags=32&sn=7', '<DIDL-Lite/>'),),
            direct=False,
            service_name='Plex',
        )
        with patch.object(
            sonos_upnp,
            'soap',
            side_effect=lambda base, svc, action, args: soap_calls.append((base, action, dict(args))) or {
                'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '1'
            },
        ):
            sonos_room.play_native_smapi(plex_plan)
        self.assertEqual(
            [a for _, a, _ in soap_calls],
            ['RemoveAllTracksFromQueue', 'AddURIToQueue', 'SetAVTransportURI', 'Seek', 'Play'],
        )
        self.assertEqual(soap_calls[1][0], 'http://192.168.1.101:1400')
        sonos_room.queue_edited.assert_called_once()

        # 2. Non-Sonos HA room cleanly rejects Plex (Sonos-only)
        cast_room = ha_backend.HARoom(backend, 'media_player.cast', quiet)
        with self.assertRaisesRegex(BackendError, 'Plex playback requires a Sonos speaker'):
            cast_room.play_native_smapi(plex_plan)

        # 3. Non-Sonos HA room plays Sonos-managed Spotify via BridgePlayback fallback!
        sp_plan = NativeSmapiPlan(
            candidates=(QueueItem('x-sonos-spotify:spotify%3atrack%3a4cOdK2wGLETKBW3PvgPWqT?sid=12&flags=8224&sn=9', '<DIDL-Lite/>'),),
            direct=False,
            service_name='Spotify',
            fallback_uri='spotify:track:4cOdK2wGLETKBW3PvgPWqT',
            fallback_kind='music',
        )
        cast_room.require = Mock()
        cast_room.queue_edited = Mock()
        cast_room.play_native_smapi(sp_plan)
        fake_bridge.replace.assert_called_once_with('spotify:track:4cOdK2wGLETKBW3PvgPWqT', 'music')

    def test_household_routes_forwarded_smapi_avtransport_to_native_plan(self):
        track = FakeItem('plex:track:7', 'Suite No. 1', kind='mediaMetadata', item_type='track')
        browser = FakeBrowser(212, 'Plex', tree={'root': [track]})
        plex = SonosSmapiService(
            '127.0.0.1', 0, 260, 'Plex', 212, 'Plex', lambda: browser, log=quiet,
            playback_builder=fake_playback_builder,
        )
        services = MusicServices([plex])
        services.start()
        self.addCleanup(services.close)

        status, body = smapi_call(plex, 'getMetadata', '<id>root</id><index>0</index><count>5</count>')
        self.assertEqual(status, 200)
        token = ET.fromstring(body).find('.//{http://www.sonos.com/Services/1.1}mediaMetadata/{http://www.sonos.com/Services/1.1}id').text

        backend = MemoryBackend('memory')
        house = zoneplayers.Household(
            zp, HOUSEHOLD, ['Den'], ['127.0.0.1'], quiet, port=0,
            backends=[backend], refs=[('memory', 'den')], music_service=services,
        )
        self.addCleanup(house.close)
        house.start('127.0.0.1', ssdp=False)
        player = house.players[0]
        room = player.state.backend
        room.require = lambda op: None
        room.enqueue_native_smapi = Mock(return_value={
            'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '1', 'NewQueueLength': '1'
        })
        room.play_native_smapi = Mock()

        uri = f'x-sonos-http:{token}.mp3?sid=260&flags=0'
        args = (
            f'<InstanceID>0</InstanceID><EnqueuedURI>{escape(uri)}</EnqueuedURI>'
            '<EnqueuedURIMetaData></EnqueuedURIMetaData>'
            '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>1</EnqueueAsNext>'
        )
        status, _ = soap(player, '/MediaRenderer/AVTransport/Control', 'AVTransport', 'AddURIToQueue', args)
        self.assertEqual(status, 200)
        room.enqueue_native_smapi.assert_called_once()
        plan, as_next = room.enqueue_native_smapi.call_args[0]
        self.assertIsInstance(plan, NativeSmapiPlan)
        self.assertTrue(as_next)
        self.assertEqual(plan.service_name, 'Plex')

        # Exercise the fork's real playback builder on an unresolved broadcast.
        from soco.music_services.browser.models import MusicServiceBrowseItem
        from soco.exceptions import MusicServiceException
        broadcast = MusicServiceBrowseItem('station', 'News', 'mediaMetadata', item_type='station.broadcast')
        bad_token = plex._token_for(broadcast)
        plex._playback_builder = None
        browser.get_media_metadata = Mock(side_effect=MusicServiceException('private provider detail'))
        status, body = soap(player, '/MediaRenderer/AVTransport/Control', 'AVTransport', 'AddURIToQueue',
                            args.replace(token, bad_token))
        self.assertEqual(status, 500)
        self.assertIn(b'<errorCode>501</errorCode>', body)
        self.assertNotIn(b'private provider detail', body)
        room.enqueue_native_smapi.assert_called_once()


class WebUIMusicServicesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config_path = root / 'bridge-config.json'
        self.state_path = root / 'bridge-state.json'
        self.data_path = root / 'webui-data.json'
        self.pid_path = root / 'players.pid'
        self.config_path.write_text(json.dumps({
            'backend': 'sonos',
            'sonos': {'hosts': ['192.168.1.101']},
            'rooms': [],
        }))
        self.state_path.write_text(json.dumps({
            'household': HOUSEHOLD, 'bssid': '00:11:22:33:44:55', 'freq': 2437,
        }))
        self.discovered = [
            {'id': 12, 'name': 'Spotify', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False,
             'speaker_name': "Daniel's Room"},
            {'id': 212, 'name': 'Plex', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False,
             'speaker_name': "Daniel's Room"},
            {'id': 204, 'name': 'Apple Music', 'auth_type': 'AppLink', 'active': False, 'needs_reauth': True,
             'speaker_name': "Daniel's Room"},
        ]
        self.bridge = webui.Bridge(
            self.config_path,
            self.state_path,
            root,
            self.pid_path,
            webui.DataFile(self.data_path),
            log=quiet,
            smapi_discover=lambda ip: self.discovered,
        )
        self.addCleanup(self.bridge.close)

    def test_spotify_mode_toggle_and_music_services_api(self):
        self.assertEqual(self.bridge.spotify()['mode'], 'bridge')

        # A mode-only save must keep credentials for non-Sonos playback.
        self.bridge.save_spotify({'enabled': True, 'client_id': 'a' * 32})
        self.bridge.save_spotify({'mode': 'sonos'})
        self.assertEqual(self.bridge.spotify()['client_id'], 'a' * 32)
        self.assertEqual(self.bridge.spotify()['mode'], 'sonos')

        # Invalid mode rejected
        with self.assertRaises(webui.ApiError):
            self.bridge.save_spotify({'mode': 'invalid', 'enabled': True, 'name': 'Spotify'})

        # Music services status reports discovered services cleanly (no credentials)
        info = self.bridge.music_services()
        self.assertEqual(info['speaker_ip'], '192.168.1.101')
        self.assertEqual(info['speaker_name'], "Daniel's Room")
        self.assertEqual(info['spotify_mode'], 'sonos')
        self.assertEqual([s['name'] for s in info['services']], ['Spotify', 'Plex', 'Apple Music'])
        for svc in info['services']:
            self.assertNotIn('_account', svc)
            self.assertNotIn('token', svc)

        # Save forwarding config
        self.bridge.save_music_services({'enabled': True, 'host': '192.168.1.101', 'disabled_services': [212]})
        updated = self.bridge.music_services()
        self.assertTrue(updated['enabled'])
        self.assertEqual(updated['host'], '192.168.1.101')
        self.assertEqual(updated['disabled_services'], [212])
        plex = next(s for s in updated['services'] if s['id'] == 212)
        self.assertFalse(plex['enabled'])


if __name__ == '__main__':
    unittest.main()
