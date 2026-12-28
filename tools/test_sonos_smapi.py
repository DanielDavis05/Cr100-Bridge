"""Tests for Sonos SMAPI forwarding, Spotify bridge/Sonos mode, and Home Assistant mode."""
from __future__ import annotations

import http.client
import io
import json
import os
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
    SPOTIFY_UPSTREAM_IDS,
    SonosSmapiService,
    build_forwarded_services,
    resolve_sonos_speaker,
)
import sonos_upnp
from test_backends import MemoryBackend
from test_smapi_stub import HOUSEHOLD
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

    def test_forwarded_catalog_version_tracks_token_eviction_and_restart(self):
        def revision(service):
            root = ET.fromstring(service.dispatch('getLastUpdate', {}))
            catalog = root.findtext('catalog')
            self.assertEqual(catalog, root.findtext('favorites'))
            self.assertTrue(0 < int(catalog) <= 2147483647)
            return catalog

        descriptor, warm = self.service.descriptor(), revision(self.service)
        token = self.service._token_for(self.track)
        uri = 'x-sonos-http:%s.mp3?sid=260' % token
        self.service.resolve_playback(uri)
        self.assertEqual(warm, revision(self.service))
        self.assertEqual(token, self.service._token_for(self.track))
        self.service.close()

        rebuilt = SonosSmapiService('127.0.0.1', self.service.port, 260, 'Plex', 212, 'Plex',
                                    lambda: self.browser, log=quiet, playback_builder=fake_playback_builder)
        self.addCleanup(rebuilt.close)
        self.assertEqual(rebuilt.descriptor(), descriptor)
        cold = revision(rebuilt)
        self.assertNotEqual(warm, cold)
        with self.assertRaisesRegex(ValueError, 'browse again'):
            rebuilt.resolve_playback(uri)
        with patch('sonos_smapi.TOKEN_LIMIT', 1):
            current = rebuilt._token_for(self.track)
            self.assertNotEqual(current, token)
            self.assertEqual(revision(rebuilt), cold)
            rebuilt._token_for(self.program)
            self.assertNotEqual(revision(rebuilt), cold)
            with self.assertRaisesRegex(ValueError, 'browse again'):
                rebuilt.resolve_playback('x-sonos-http:%s.mp3?sid=260' % current)

    def test_prepared_plan_rechecks_provider_token_account_and_capability_without_rebuilding(self):
        services = MusicServices([self.service])
        self.addCleanup(services.close)
        self.browser.account.username = 'original'
        self.browser.account.token = 'active'
        builder = self.service._playback_builder = Mock(wraps=fake_playback_builder)
        token = self.service._token_for(self.track)
        uri = 'x-sonos-http:%s.mp3?sid=260' % token
        (native, plan), check = services.prepare_playback(uri, controller_ip='192.0.2.1')
        self.assertEqual(native, plan.candidates[0].uri)
        check()
        self.browser.account.token = 'refreshed'
        check()
        for inactive in ('', 'needs_reauth'):
            with patch.object(self.browser.account, 'token', inactive), self.assertRaises(ValueError):
                check()
        with patch.object(self.browser.account, 'username', 'other'), self.assertRaises(ValueError):
            check()
        with patch.object(self.browser.account, 'serial_number', 99), self.assertRaises(ValueError):
            check()
        with patch.object(self.browser.account, 'udn', 'different-account'), self.assertRaises(ValueError):
            check()
        with patch.object(self.track, 'item_id', 'another-track'), self.assertRaises(ValueError):
            check()
        with patch.dict(self.track.raw, canPlay=False), self.assertRaises(ValueError):
            check()
        other = SimpleNamespace(owns=lambda *args: True)
        with patch.object(services, 'services', [other]), self.assertRaises(ValueError):
            check()
        check()
        replacement = FakeItem(self.track.item_id, 'Changed item')
        self.assertEqual(self.service._token_for(replacement), token)
        with self.assertRaises(ValueError):
            check()
        builder.assert_called_once_with(self.browser, self.track)

    def test_inflight_plan_is_discarded_if_token_expires_during_resolution(self):
        token = self.service._token_for(self.track)

        def delayed(browser, item):
            self.service.tokens.clear()
            return fake_playback_builder(browser, item)

        self.service._playback_builder = delayed
        with self.assertRaisesRegex(ValueError, 'Browse again'):
            self.service.prepare_playback('x-sonos-http:%s.mp3?sid=260' % token)

    def test_artwork_accepts_private_networks_without_configuration(self):
        for host in ('10.1.2.3', '172.16.1.2', '192.168.1.20', '[fd00::1]', '[::ffff:192.168.1.20]'):
            with self.subTest(host=host), patch('sonos_smapi.socket.socket') as sock:
                conn = sonos_smapi._art_connection(sonos_smapi.urlsplit(f'http://{host}:32400/cover'))
                conn.close()
                sock.return_value.connect.assert_called_once()

    def test_artwork_follows_redirect_to_local_server_and_converts_cover(self):
        from socket import AF_INET, SOCK_STREAM
        from PIL import Image

        public = (AF_INET, SOCK_STREAM, 6, '', ('8.8.8.8', 80))
        private = (AF_INET, SOCK_STREAM, 6, '', ('192.168.1.20', 32400))
        png = io.BytesIO()
        Image.new('RGB', (400, 300)).save(png, 'PNG')
        first, second = Mock(), Mock()
        first.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 302 Found\r\nLocation: http://plex.local:32400/cover\r\n\r\n')
        second.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n' + png.getvalue())
        with patch('sonos_smapi.socket.getaddrinfo', side_effect=[[public], [private]]), \
                patch('sonos_smapi.socket.socket', side_effect=[first, second]):
            art = self.service._fetch_art('http://public/cover')
        first.connect.assert_called_once_with(public[-1])
        second.connect.assert_called_once_with(private[-1])
        with Image.open(io.BytesIO(art)) as cover:
            self.assertEqual((cover.format, cover.size), ('JPEG', (200, 150)))

    def test_artwork_rechecks_special_addresses_on_redirect(self):
        for host in ('127.0.0.1', '169.254.1.1', '0.0.0.0', '224.0.0.1', '192.0.2.1',
                     '[::1]', '[fe80::1]', '[::ffff:127.0.0.1]'):
            with self.subTest(host=host), patch('sonos_smapi.socket.socket') as sock:
                sock.return_value.makefile.return_value = io.BytesIO(
                    f'HTTP/1.1 302 Found\r\nLocation: http://{host}/cover\r\n\r\n'.encode())
                with self.assertRaisesRegex(ValueError, 'No permitted artwork address'):
                    sonos_smapi._read_art('http://192.168.1.20:32400/cover')
                sock.return_value.connect.assert_called_once_with(('192.168.1.20', 32400))

    def test_unavailable_metadata_is_neither_advertised_nor_resolved(self):
        from soco.music_services.browser.models import MusicServiceBrowseItem
        for kind, raw in [('track', {'canPlay': 'false'}), ('stream', {'canPlay': False}),
                          ('track', {'canPlay': True, 'trackMetadata': {'canPlay': '0'}}),
                          ('program', {'streamMetadata': {'canPlay': False}})]:
            with self.subTest(kind=kind, raw=raw):
                item = MusicServiceBrowseItem('disabled', 'Unavailable', 'mediaMetadata', kind, raw=raw)
                entry = ET.fromstring(self.service.entry(item))
                self.assertEqual(entry.findtext('.//canPlay'), 'false')
                uri = 'x-sonos-http:%s.mp3?sid=260' % entry.findtext('id')
                with self.assertRaisesRegex(ValueError, 'unavailable'):
                    self.service.resolve_playback(uri)
                self.browser.tree[self.album.item_id] = [self.track, item]
                with self.assertRaisesRegex(ValueError, 'Could not load all tracks'):
                    self.service._expand_container_tracks(self.album)

    def test_modern_playback_flags_apply_to_tracks_containers_and_expansion(self):
        from soco.music_services.browser.content import _content_item
        for record, kind in (('track', 'track'), ('container', 'album')):
            for denied in (False, 'false', 0):
                with self.subTest(record=record, denied=denied):
                    raw = {'id': {'objectId': 'blocked'}, 'canPlay': True,
                           'content': {record: {'type': kind, 'name': 'Blocked', 'canPlay': denied}}}
                    item = _content_item(raw)
                    entry = ET.fromstring(self.service.entry(item))
                    self.assertEqual(entry.findtext('.//canPlay'), 'false')
                    token = entry.findtext('id')
                    uri = ('x-sonos-http:%s.mp3' if record == 'track' else 'x-rincon-cpcontainer:%s') % token
                    with self.assertRaises(ValueError):
                        self.service.resolve_playback(uri + '?sid=260')
                    if record == 'track':
                        self.browser.tree[self.album.item_id] = [self.track, item]
                        with self.assertRaisesRegex(ValueError, 'Could not load all tracks'):
                            self.service._expand_container_tracks(self.album)
        # Explicit permission still enables a provider-specific collection.
        allowed = _content_item({'id': {'objectId': 'mix'},
                                 'content': {'container': {'type': 'container', 'canPlay': True}}})
        entry = ET.fromstring(self.service.entry(allowed))
        self.assertEqual(entry.findtext('canPlay'), 'true')
        self.service.resolve_playback('x-rincon-cpcontainer:%s?sid=260' % entry.findtext('id'))

    def test_mixed_album_rejects_expansion_before_first_child_write(self):
        self.browser.tree[self.album.item_id] = [self.track, FakeItem('blocked', 'Blocked', raw={'canPlay': False})]
        token = self.service._token_for(self.album)
        _, plan = self.service.resolve_playback('x-rincon-cpcontainer:%s?sid=260' % token)
        speaker = QueueSpeaker()
        original = speaker.rows.copy()
        write = Mock()
        with patch.object(sonos_upnp, 'soap', speaker.soap), self.assertRaises(ValueError):
            sonos_smapi.enqueue_native_plan(plan, 'base', write, replace=True)
        write.assert_not_called()
        self.assertEqual(speaker.rows, original)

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
    def test_resolver_only_provider_is_prepared_once_and_cannot_outlive_its_service(self):
        from test_music_service_registry import Service

        provider = Service(245, 'example')
        provider.resolve_playback = Mock(wraps=provider.resolve_playback)
        services = MusicServices([provider])
        self.addCleanup(services.close)
        selection, check = services.prepare_playback('example:track:1', controller_ip='192.0.2.1')
        self.assertEqual(selection, ('example:track:1', 'music'))
        check()
        check()
        provider.close()
        with self.assertRaises(ValueError):
            check()
        services.close()
        with self.assertRaises(ValueError):
            check()
        provider.resolve_playback.assert_called_once_with('example:track:1', '')

    def _discovered(self, spotify_id=12):
        return [
            {'id': spotify_id, 'name': 'Spotify', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False},
            {'id': 212, 'name': 'Plex', 'auth_type': 'AppLink', 'active': True, 'needs_reauth': False},
            {'id': 303, 'name': 'Sonos Radio', 'auth_type': 'DeviceLink', 'active': True, 'needs_reauth': False},
            {'id': 204, 'name': 'Apple Music', 'auth_type': 'AppLink', 'active': False, 'needs_reauth': True},
        ]

    @patch.dict(os.environ)
    def test_discovery_rotates_and_reuses_recovered_host_after_reload(self):
        config = {'sonos': {'hosts': ['first', 'second', 'first', 'third', 'fourth']}}
        event = Mock()
        event.wait.return_value = False
        os.environ.pop(sonos_smapi._RECOVERED_HOST, None)
        def probe(host):
            if host == 'fourth':
                return []
            raise TimeoutError()

        with patch('sonos_smapi.discover_sonos_services', side_effect=probe) as discover:
            self.assertIsNone(sonos_smapi.discover_household(config, {}, quiet))
            sonos_smapi.retry_discovery(config, {}, quiet, event)
            event.set.assert_called_once()
            self.assertEqual(sonos_smapi.discover_household(config, {}, quiet)[0], 'fourth')
            self.assertEqual([c.args[0] for c in discover.call_args_list],
                             ['first', 'second', 'third', 'fourth', 'fourth'])
            config['sonos_smapi'] = {'host': 'unreachable'}
            os.environ[sonos_smapi._RECOVERED_HOST] = 'fourth'
            event.reset_mock()
            discover.reset_mock()
            sonos_smapi.retry_discovery(config, {}, quiet, event)
            event.set.assert_not_called()
            self.assertEqual([c.args[0] for c in discover.call_args_list], ['unreachable'] * 5)

    @patch.dict(os.environ)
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

    @patch.dict(os.environ)
    def test_empty_account_list_retries_same_speaker_until_populated(self):
        config = {'sonos_smapi': {'enabled': True, 'host': 'speaker'}}
        event = Mock()
        event.wait.return_value = False
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: (), reload_event=event)
        with patch('sonos_smapi.threading.Thread') as thread:
            self.assertEqual(build_forwarded_services(config, ctx, discover=lambda host: []), [])
            thread.return_value.start.assert_called_once()
            task = thread.call_args.kwargs
        with patch('sonos_smapi.discover_sonos_services',
                   side_effect=[TimeoutError(), [], self._discovered()]) as probe:
            task['target'](*task['args'])
            self.assertEqual([c.args for c in probe.call_args_list], [('speaker',)] * 3)
            event.set.assert_called_once()
            self.assertEqual(os.environ[sonos_smapi._RECOVERED_HOST], 'speaker')
        event.reset_mock()
        with patch('sonos_smapi.discover_sonos_services', return_value=[]) as probe:
            task['target'](*task['args'])
            self.assertEqual(probe.call_count, 5)
            event.set.assert_not_called()
            event.wait.return_value = True
            task['target'](*task['args'])
            self.assertEqual(probe.call_count, 5)

    def test_controller_id_collisions_and_exhaustion(self):
        allocate = sonos_smapi.controller_service_ids
        reserved = sonos_smapi.RESERVED_SERVICE_IDS | {241}
        ids = allocate([335, 80, 95, 96], 160, reserved)
        self.assertEqual(ids, {80: 242, 95: 255, 96: 1, 335: 243})
        self.assertEqual(ids, allocate(reversed(ids), 160, reserved))
        self.assertEqual(allocate([12], 260, range(1, 256)), {})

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
        self.assertEqual(SPOTIFY_UPSTREAM_IDS, {9, 12})
        for sid in (9, 12):
            with self.subTest(sid=sid):
                self._assert_spotify_bridge_queue(sid)

    def _assert_spotify_bridge_queue(self, sid):
        with tempfile.TemporaryDirectory() as root:
            config = {
                'spotify_music_service': {'mode': 'sonos', 'enabled': True, 'client_id': 'a' * 32},
                'sonos_smapi': {'host': '192.168.1.101', 'base_port': 0},
                'bridge_playback': {'relay': False},
            }
            path = Path(root) / 'config.json'
            path.write_text(json.dumps(config))
            with patch.object(sonos_smapi, 'discover_sonos_services', return_value=self._discovered(sid)):
                service = load_services(config, path, '127.0.0.1', log=quiet)
            self.addCleanup(service.close)
            self.assertIsInstance(service, SonosSmapiService)
            self.assertEqual(service.upstream_service_id, sid)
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
                self.assertEqual(source.client.token_file, path.resolve().parent / 'spotify-token.json')
                ident = '4cOdK2wGLETKBW3PvgPWqT'
                room = backend.room('media_player.cast')
                item = FakeItem('spotify:track:' + ident, 'Track')
                service._browser = FakeBrowser(sid, 'Spotify', {'root': [item]})
                service._playback_builder = fake_playback_builder
                token = service._token_for(item)
                resolved, plan = service.resolve_playback(f'x-sonos-http:{token}.mp3?sid={service.service_id}')
                self.assertIn(f'?sid={sid}&', resolved)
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
            discover=lambda ip: [self._discovered(9)[0], *self._discovered()],
            browser_builder=lambda entry: FakeBrowser(entry['id'], entry['name'], {'root': []}),
        )
        try:
            self.assertEqual([s.name for s in services], ['Plex', 'Sonos Radio'])
            self.assertEqual([s.upstream_service_id for s in services], [212, 303])
            self.assertEqual([s.service_id for s in services], [117, 208])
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

    def test_general_forwarding_cannot_enable_or_hide_either_spotify_region(self):
        ctx = ServiceContext(Path('/tmp/cfg.json'), '127.0.0.1', quiet, lambda: ())
        for sid in (9, 12):
            for enabled in (False, True):
                with self.subTest(sid=sid, enabled=enabled):
                    config = {
                        'music_services': [{'provider': 'spotify', 'name': 'My Spotify',
                                            'mode': 'sonos', 'enabled': enabled}],
                        'sonos_smapi': {'enabled': True, 'host': 'speaker', 'base_port': 0,
                                        'disabled_services': [sid] if enabled else []},
                    }
                    services = build_forwarded_services(config, ctx, discover=lambda ip: self._discovered(sid))
                    for service in services:
                        self.addCleanup(service.close)
                    self.assertEqual([s.name for s in services],
                                     (['My Spotify'] if enabled else []) + ['Plex', 'Sonos Radio'])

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


class QueueSpeaker:
    """Stateful AVTransport and ContentDirectory fixture with one-based track numbers."""
    def __init__(self, failure=None):
        self.rows = ['old:one', 'old:two', 'old:three']
        self.update = 17
        self.failure = failure
        self.adds = []
        self.stored_uris = {}
        self.current_uri = ''
        self.played = None
        self.position = 2

    def soap(self, base, service, action, args):
        args = dict(args)
        if action == 'Browse':
            assert service == 'ContentDirectory' and args['ObjectID'] == 'Q:0'
            start = args['StartingIndex']
            # A speaker can cap a browse response below RequestedCount.
            rows = self.rows[start:start + min(1, args['RequestedCount'])]
            xml = ''.join('<item><res>%s</res></item>' % escape(uri) for uri in rows)
            return {'TotalMatches': str(len(self.rows)), 'UpdateID': str(self.update),
                    'Result': sonos_upnp.DIDL_OPEN + xml + '</DIDL-Lite>'}
        assert service == 'AVTransport'
        if action == 'AddURIToQueue':
            uri = args['EnqueuedURI']
            self.adds.append(uri)
            if uri == 'album' and self.failure not in ('native', 'timeout', 'malformed'):
                raise sonos_upnp.UPnPFault(action, 714)
            if uri == 'new:two' and self.failure in ('reject', 'changed'):
                if self.failure == 'changed':
                    self.rows[-1] = 'external'
                    self.update += 1
                raise sonos_upnp.UPnPFault(action, 701)
            rows = ['new:one', 'new:two'] if uri == 'album' else [self.stored_uris.get(uri, uri)]
            first = args['DesiredFirstTrackNumberEnqueued'] or len(self.rows) + 1
            self.rows[first - 1:first - 1] = rows
            self.update += 1
            if self.failure == 'malformed':
                return {}
            if self.failure == 'timeout' or (uri == 'new:two' and self.failure == 'late'):
                raise sonos_upnp.UPnPFault(action, None)
            return {'FirstTrackNumberEnqueued': str(first), 'NumTracksAdded': str(len(rows)),
                    'NewQueueLength': str(len(self.rows))}
        if action == 'RemoveTrackRangeFromQueue':
            assert args['UpdateID'] == self.update
            start = args['StartingIndex'] - 1
            del self.rows[start:start + args['NumberOfTracks']]
            self.update += 1
            if self.failure == 'commit-timeout':
                raise sonos_upnp.UPnPFault(action, None)
        elif action == 'SetAVTransportURI':
            self.current_uri = args['CurrentURI']
        elif action == 'GetMediaInfo':
            return {'CurrentURI': self.current_uri}
        elif action == 'Seek':
            self.position = args['Target']
        elif action == 'Play':
            self.played = (self.rows[self.position - 1] if self.current_uri.startswith('x-rincon-queue:')
                           else self.current_uri)
        else:
            raise AssertionError(action)
        return {}


class PlaybackRoutingTests(unittest.TestCase):
    def queue_room(self, backend, speaker):
        self.enterContext(patch.object(sonos_upnp, 'soap', speaker.soap))
        if backend == 'ha':
            adapter = Mock()
            adapter.ha.state.return_value = {
                'state': 'playing', 'attributes': {'queue_position': 2, 'group_members': ['media_player.amp']}}
            adapter.settings_coordinator.return_value = 'media_player.amp'
            adapter.binding.return_value = RoomBinding(platform='sonos', native_id='RINCON_A',
                                                       native_url='http://speaker:1400')
            room = ha_backend.HARoom(adapter, 'media_player.amp', quiet)
        else:
            self.enterContext(patch.object(sonos_backend, 'soap', speaker.soap))
            room = sonos_backend.SonosRoom.__new__(sonos_backend.SonosRoom)
            room.key = 'RINCON_A'
            room.log = quiet
            room.backend = Mock(lock=sonos_backend.threading.RLock(), groups=[(room.key, [room.key])])
            room.backend.speaker.return_value = SimpleNamespace(
                base='http://speaker:1400', name='Amp', uuid=room.key, available=True, avt={'CurrentTrack': '2'})
            room.backend.coordinator_of.return_value = room.key
            room.playing_queue = lambda: True
        room.queue_edited = Mock()
        return room

    def test_music_vault_flac_readback_keeps_the_speaker_uri_for_play_now(self):
        from soco.music_services.browser.models import MusicServiceBrowseItem
        browser = FakeBrowser(1887, 'Music Vault', {})
        service = SonosSmapiService('127.0.0.1', 0, 7, 'Music Vault', 1887, 'Music Vault',
                                    lambda: browser, log=quiet)
        self.addCleanup(service.close)
        item = MusicServiceBrowseItem('track:42', 'Example', 'mediaMetadata', item_type='track',
                                      raw={'mimeType': 'audio/flac'})
        token = service._token_for(item)
        uri, plan = service.resolve_playback(f'x-sonos-http:{token}.mp3?sid=7&flags=0')
        stored = 'x-sonos-http:track%3a42.flac?sid=1887&flags=8232&sn=7'
        for backend in ('sonos', 'ha'):
            with self.subTest(backend=backend):
                speaker = QueueSpeaker()
                speaker.stored_uris[uri] = stored
                room = self.queue_room(backend, speaker)
                result = room.enqueue_native_smapi(plan, as_next=True)
                self.assertEqual(speaker.adds, [uri])
                self.assertEqual(result['FirstTrackNumberEnqueued'], '3')
                self.assertEqual(result.queue_rows, ('old:one', 'old:two', stored, 'old:three'))
                self.assertIsNone(speaker.played)  # R40 sends its own Seek and Play after the receipt.

    def test_flac_readback_does_not_authorize_replacing_a_different_queue(self):
        uri = 'x-sonos-http:track%3a42.flac?sid=1887&flags=0&sn=7'
        plan = NativeSmapiPlan((QueueItem(uri, ''),), False, 'Music Vault')
        stored = uri.replace('flags=0', 'flags=8232')
        for different in (stored.replace('42.', '43.'), stored.replace('1887', '1888'),
                          stored.replace('sn=7', 'sn=8'), stored.replace('8232', '8233'),
                          stored + '&flags=0', stored + '&extra=1'):
            with self.subTest(different=different):
                speaker = QueueSpeaker()
                original = speaker.rows.copy()
                speaker.stored_uris[uri] = different
                room = self.queue_room('ha', speaker)
                with self.assertRaisesRegex(BackendError, 'queue changed during insertion'):
                    room.play_native_smapi(plan)
                self.assertEqual(speaker.rows, original + [different])
                self.assertIsNone(speaker.played)

    def test_flac_flag_exception_is_scoped_to_the_observed_rewrite_and_one_edit(self):
        uri = 'x-sonos-http:track%3a42.flac?sid=1887&flags=0&sn=7'
        for other in (uri.replace('1887', '123'), uri.replace('.flac', '.mp3'),
                      uri.replace('x-sonos-http:', 'https://'), uri + '&sn=7'):
            with self.subTest(uri=other):
                row = (other.replace('flags=0', 'flags=8232'),)
                self.assertFalse(sonos_smapi._same_track(QueueItem(other, ''), row))
        before = sonos_smapi._Queue(17, ())
        after = sonos_smapi._Queue(19, ((uri.replace('flags=0', 'flags=8232'),),))
        with self.assertRaisesRegex(BackendError, 'queue changed during insertion'):
            sonos_smapi._verify_insertion(before, after, 1, 1, 18, (QueueItem(uri, ''),))

    def test_play_next_after_clear_ignores_a_late_track_position(self):
        plan = NativeSmapiPlan((QueueItem('new:one', ''),), False, 'Sonos')
        for backend in ('sonos', 'ha'):
            with self.subTest(backend=backend):
                speaker = QueueSpeaker()
                speaker.rows.clear()
                room = self.queue_room(backend, speaker)  # still reporting track 2
                receipt = room.enqueue_native_smapi(plan, as_next=True)
                self.assertEqual(speaker.rows, ['new:one'])
                self.assertEqual(receipt['FirstTrackNumberEnqueued'], '1')
                self.assertEqual(receipt['NewQueueLength'], '1')
                self.assertEqual(speaker.adds, ['new:one'])

    def test_play_next_does_not_write_past_a_changed_nonempty_queue(self):
        plan = NativeSmapiPlan((QueueItem('new:one', ''),), False, 'Sonos')
        for backend in ('sonos', 'ha'):
            with self.subTest(backend=backend):
                speaker = QueueSpeaker()
                speaker.rows = ['other:one']
                room = self.queue_room(backend, speaker)
                with self.assertRaisesRegex(BackendError, 'queue changed'):
                    room.enqueue_native_smapi(plan, as_next=True)
                self.assertEqual(speaker.adds, [])
                self.assertEqual(speaker.rows, ['other:one'])

    def test_replacement_preserves_or_commits_queue(self):
        for backend in ('sonos', 'ha'):
            for failure in ('reject', 'late', 'expansion', 'no-fallback', 'changed', 'commit-timeout',
                            'native', None):
                with self.subTest(backend=backend, failure=failure):
                    speaker = QueueSpeaker(failure)
                    original = speaker.rows.copy()
                    room = self.queue_room(backend, speaker)
                    expand = Mock(return_value=(QueueItem('new:one', ''), QueueItem('new:two', '')))
                    if failure == 'expansion':
                        expand.side_effect = ValueError('page unavailable')
                    plan = NativeSmapiPlan((QueueItem('album', ''),), False, 'Plex',
                                           expand_tracks=None if failure == 'no-fallback' else expand)
                    if failure in (None, 'native'):
                        room.play_native_smapi(plan)
                        self.assertEqual(speaker.rows, ['new:one', 'new:two'])
                        self.assertEqual(speaker.played, 'new:one')
                    else:
                        with self.assertRaises(ValueError if failure == 'expansion' else BackendError):
                            room.play_native_smapi(plan)
                        self.assertIsNone(speaker.played)
                        if failure == 'commit-timeout':
                            self.assertEqual(speaker.rows, ['new:one', 'new:two'])
                        else:
                            self.assertEqual(speaker.rows, original + (['external'] if failure == 'changed' else []))
                    self.assertEqual(speaker.adds.count('new:two'), int(failure in
                                     ('reject', 'late', 'changed', 'commit-timeout', None)))
                    if failure == 'expansion':
                        self.assertEqual(speaker.adds, [])
                    if failure != 'no-fallback':
                        expand.assert_called_once_with()

    def test_append_and_play_next_preserve_order_and_rollback(self):
        for backend in ('sonos', 'ha'):
            for as_next in (False, True):
                for failure in (None, 'late', 'reject'):
                    with self.subTest(backend=backend, as_next=as_next, failure=failure):
                        speaker = QueueSpeaker(failure)
                        original = speaker.rows.copy()
                        room = self.queue_room(backend, speaker)
                        plan = NativeSmapiPlan((QueueItem('album', ''),), False, 'Plex',
                                               expand_tracks=lambda: (QueueItem('new:one', ''), QueueItem('new:two', '')))
                        if failure:
                            with self.assertRaises(BackendError):
                                room.enqueue_native_smapi(plan, as_next)
                            self.assertEqual(speaker.rows, original)
                        else:
                            result = room.enqueue_native_smapi(plan, as_next)
                            index = 2 if as_next else 3
                            original[index:index] = ['new:one', 'new:two']
                            self.assertEqual(speaker.rows, original)
                            self.assertEqual(result, {'FirstTrackNumberEnqueued': str(index + 1),
                                                      'NumTracksAdded': '2', 'NewQueueLength': '5'})

    def test_ambiguous_container_write_never_replays(self):
        for backend in ('sonos', 'ha'):
            for failure in ('timeout', 'malformed'):
                for replace in (True, False):
                    with self.subTest(backend=backend, failure=failure, replace=replace):
                        speaker = QueueSpeaker(failure)
                        original = speaker.rows.copy()
                        room = self.queue_room(backend, speaker)
                        expand = Mock(return_value=(QueueItem('new:one', ''), QueueItem('new:two', '')))
                        plan = NativeSmapiPlan((QueueItem('album', ''), QueueItem('other', '')), False, 'Plex',
                                               expand_tracks=expand)
                        play = room.play_native_smapi if replace else room.enqueue_native_smapi
                        with self.assertRaises(BackendError):
                            play(plan)
                        self.assertEqual(expand.call_count, int(replace))
                        self.assertEqual(speaker.adds, ['album'])
                        self.assertEqual(speaker.rows, original + ['new:one', 'new:two'])
                        self.assertIsNone(speaker.played)

    def test_ambiguous_stream_write_never_replays(self):
        plan = NativeSmapiPlan((QueueItem('stream', ''), QueueItem('other', '')), True, 'Plex')
        sequence = ['SetAVTransportURI', 'GetMediaInfo', 'Play']
        for backend in ('sonos', 'ha'):
            for action in sequence:
                speaker = QueueSpeaker()
                dispatch = speaker.soap
                calls = []

                def fail(base, service, name, args):
                    calls.append(name)
                    if name == action:
                        raise sonos_upnp.UPnPFault(name, None)
                    return dispatch(base, service, name, args)

                speaker.soap = fail
                room = self.queue_room(backend, speaker)
                with self.assertRaises(BackendError):
                    room.play_native_smapi(plan)
                self.assertEqual(calls, sequence[:sequence.index(action) + 1])

    def test_no_expansion_on_ambiguous_enqueue_failure(self):
        expand = Mock()
        plan = NativeSmapiPlan((QueueItem('album', ''),), False, 'Plex', expand_tracks=expand)
        for backend in ('sonos', 'ha'):
            for cause in (TimeoutError(), sonos_upnp.UPnPFault('AddURIToQueue', None),
                          sonos_upnp.UPnPFault('AddURIToQueue', 701)):
                with self.subTest(backend=backend, cause=cause):
                    speaker = QueueSpeaker()
                    dispatch = speaker.soap
                    def fail(base, service, action, args):
                        if action == 'AddURIToQueue':
                            speaker.adds.append(dict(args)['EnqueuedURI'])
                            raise cause
                        return dispatch(base, service, action, args)
                    speaker.soap = fail
                    room = self.queue_room(backend, speaker)
                    with self.assertRaises(BackendError): room.enqueue_native_smapi(plan)
                    self.assertEqual(speaker.adds, ['album'])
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

    def test_sonos_room_plays_direct_stream(self):
        speaker = QueueSpeaker()
        speaker.soap = Mock(wraps=speaker.soap)
        room = self.queue_room('sonos', speaker)

        # Select and verify the stream before Play, without adding anything.
        stream_plan = NativeSmapiPlan(
            candidates=(QueueItem('x-sonosapi-radio:st1?sid=303&flags=104&sn=13', '<DIDL-Lite/>'),),
            direct=True,
            service_name='Sonos Radio',
        )
        room.play_native_smapi(stream_plan)
        self.assertEqual([call.args[:3] for call in speaker.soap.call_args_list], [
            ('http://speaker:1400', 'AVTransport', 'SetAVTransportURI'),
            ('http://speaker:1400', 'AVTransport', 'GetMediaInfo'),
            ('http://speaker:1400', 'AVTransport', 'Play'),
        ])
        self.assertEqual(dict(speaker.soap.call_args_list[0].args[3])['CurrentURI'], stream_plan.candidates[0].uri)
        self.assertEqual(speaker.played, stream_plan.candidates[0].uri)

    def test_ha_room_sonos_uses_native_upnp_and_non_sonos_handles_fallback_or_rejects(self):
        # 1. Sonos speaker in Home Assistant mode plays Plex natively via UPnP
        speaker = QueueSpeaker()
        speaker.rows.clear()
        ha_mock = SimpleNamespace(
            connected=SimpleNamespace(is_set=lambda: True),
            state=lambda e: {'state': 'idle', 'attributes': {'queue_position': 1, 'group_members': [e]}},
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
        backend.content = ha_backend.Content(ha_mock, binding=backend.binding)
        self.addCleanup(backend.content.close)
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
        with patch.object(sonos_upnp, 'soap', wraps=speaker.soap) as soap_call:
            sonos_room.play_native_smapi(plex_plan)
        calls = [call.args for call in soap_call.call_args_list]
        self.assertEqual({base for base, *_ in calls}, {sonos_binding.native_url})
        self.assertEqual(calls[0][2], 'Browse')
        self.assertEqual([action for _, _, action, _ in calls if action != 'Browse'],
                         ['AddURIToQueue', 'SetAVTransportURI', 'GetMediaInfo', 'Seek', 'GetMediaInfo', 'Play'])
        self.assertEqual(speaker.current_uri, 'x-rincon-queue:%s#0' % sonos_binding.native_id)
        self.assertEqual(speaker.rows, [plex_plan.candidates[0].uri])
        self.assertEqual(speaker.played, plex_plan.candidates[0].uri)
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
        builder = Mock(wraps=fake_playback_builder)
        plex = SonosSmapiService(
            '127.0.0.1', 0, 260, 'Plex', 212, 'Plex', lambda: browser, log=quiet,
            playback_builder=builder,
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
        builder.assert_called_once_with(browser, track)
        plan, as_next = room.enqueue_native_smapi.call_args[0]
        self.assertIsInstance(plan, NativeSmapiPlan)
        self.assertTrue(as_next)
        self.assertEqual(plan.service_name, 'Plex')

        # A browse can replace the token's item while a policy callback runs.
        def replace_item(*_):
            plex._token_for(FakeItem(track.item_id, 'Replacement'))
            return None, None

        with patch.object(house, 'before_playback_action', side_effect=replace_item) as before:
            status, body = soap(player, '/MediaRenderer/AVTransport/Control', 'AVTransport', 'AddURIToQueue', args)
        before.assert_called_once()
        self.assertEqual(status, 500)
        self.assertIn(b'<errorCode>501</errorCode>', body)
        self.assertEqual(builder.call_count, 2)  # One plan per request, including the rejected one.
        room.enqueue_native_smapi.assert_called_once()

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
        self.enterContext(patch.object(self.bridge, 'sonos_household', return_value={'zones': []}))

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
