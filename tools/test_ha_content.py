#!/usr/bin/env python3
"""Offline tests for the Music menu from Home Assistant (ha_content.py): Browse over real
SOAP to virtual players, a fake Home Assistant media browser behind them, and the CR100's
play actions turned into play_media and sonos.* calls. Needs websockets and Pillow."""
import sys
import http.client
import io
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import content
import fake_ha
import ha_backend
import ha_content
import zoneplayers
from fake_ha import media
from ha_client import HomeAssistant
from test_ha_backend import AVT, Events, field, playing_kitchen, wait_for
from test_ha_linein import HA as RegistryHA, Listener as InputListener, Inventory as IdentityInventory
from ha_linein import SonosLineIn
from test_zoneplayers import HOUSEHOLD, soap, zp

CD = '/MediaServer/ContentDirectory/Control'
DIDL = {'d': 'urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/', 'dc': 'http://purl.org/dc/elements/1.1/',
        'upnp': 'urn:schemas-upnp-org:metadata-1-0/upnp/'}
TRACK = 'x-file-cifs://nas/Music/So%20What.mp3'


def tree():
    favourites = media('Favorites', '', 'favorites', 'directory', False, children=[
        media('Playlists', 'object.container.playlistContainer', 'favorites_folder', 'playlist', False,
              children=[media('Chill', 'SQ:2', 'favorite_item_id', 'playlist')]),
        media('Radio', 'object.item.audioItem.audioBroadcast', 'favorites_folder', 'genre', False,
              children=[media('WBGO', 'FV:2/23', 'favorite_item_id', 'genre', thumbnail='/api/brands/wbgo.png')]),
        media('Tracks', 'object.item.audioItem.musicTrack', 'favorites_folder', 'track', False,
              children=[media('So What', 'FV:2/20', 'favorite_item_id', 'track')])])
    album = media('Kind of Blue', 'A:ALBUM/Kind%20of%20Blue', 'album', 'album',
                  thumbnail='http://192.168.1.164:1400/getaa?u=x', children=[media('So What', TRACK, 'track', 'track')])
    library = media('Music Library', 'library', 'library', 'directory', False, children=[
        media('Albums', 'A:ALBUM', 'album', 'album', False, children=[album])])
    radio = media('Radio Browser', 'media-source://radio_browser', 'music', 'channel', False, children=[
        media('Station %d' % i, 'media-source://radio_browser/%d' % i, 'audio/mpeg', 'music') for i in range(250)])
    return [media('Sonos', '', 'root', 'directory', False, children=[favourites, library, radio]),
            favourites, library, radio]


def browse(player, object_id, flag='BrowseDirectChildren', start=0, count=500):
    status, body = soap(player, CD, 'ContentDirectory', 'Browse',
                        f'<ObjectID>{object_id}</ObjectID><BrowseFlag>{flag}</BrowseFlag><Filter>dc:title,res</Filter>'
                        f'<StartingIndex>{start}</StartingIndex><RequestedCount>{count}</RequestedCount><SortCriteria></SortCriteria>')
    if status != 200: return status, field(body, '{urn:schemas-upnp-org:control-1-0}errorCode'), None
    result = ET.fromstring(field(body, 'Result'))
    return (int(field(body, 'NumberReturned')), int(field(body, 'TotalMatches')),
            [entry for entry in result if entry.tag in ('{%s}item' % DIDL['d'], '{%s}container' % DIDL['d'])])


def title(entry): return entry.findtext('dc:title', namespaces=DIDL)
def cls(entry): return entry.findtext('upnp:class', namespaces=DIDL)
def res(entry): return entry.findtext('d:res', namespaces=DIDL)


class LargeLibrary(unittest.TestCase):
    def test_first_and_cached_pages_restore_opaque_folders_and_playable_items(self):
        for platform in ('cast', 'sonos'):
            with self.subTest(platform=platform):
                entity = 'media_player.kitchen'
                root = 'A:' if platform == 'cast' else 'R:0/0'
                source = ha_content.Content(Mock(), binding=lambda _: ha_content.RoomBinding(platform=platform))
                size = content.NODE_LIMIT + 1
                folders = [media(str(i), 'folder:%d' % i, 'custom-folder', 'directory', children=[])
                           for i in range(size)]
                track = media('Station', 'provider:123', 'custom-stream', 'music')
                source.browse_ha = Mock(side_effect=[{'children': folders}, {'children': [track]}])

                def page(parent, start=0):
                    didl, returned, total = source.browse(entity, 'udn', parent, 'BrowseDirectChildren', start, 1)
                    self.assertEqual((returned, total), (1, size if parent == root else 1))
                    return ET.fromstring(didl)[0]

                folder = page(root).get('id')
                item = page(folder)
                source.browse_ha.assert_called_with(entity, 'folder:0', 'custom-folder')
                self.assertEqual(source.resolve(res(item)).ref, 'provider:123')
                self.assertEqual(title(page(root, size - 1)), str(size - 1))
                # Evict both entries while retaining the full HA replies in the TTL cache.
                for i in range(content.NODE_LIMIT):
                    source.register(content.Node(str(i), '', '', None, None, False, '', uri='opaque:%d' % i))
                self.assertNotIn((source.library_scope(entity), folder), source.nodes)
                self.assertNotIn((source.library_scope(entity), item.get('id')), source.nodes)
                self.assertEqual(page(root).get('id'), folder)
                self.assertEqual(source.metadata(entity, folder).ref, 'folder:0')
                if platform == 'cast':
                    with self.assertRaises(content.ContentError): source.children('media_player.other', folder)
                    with self.assertRaises(content.ContentError): source.metadata('media_player.other', folder)
                cached = page(folder)
                selected = source.resolve(res(cached))
                self.assertEqual((selected.ref, selected.kind), ('provider:123', 'custom-stream'))
                self.assertEqual(source.browse_ha.call_count, 2)
                self.assertLessEqual(len(source.nodes), content.NODE_LIMIT)
                self.assertLessEqual(len(source.by_uri), content.NODE_LIMIT)

    def test_replacing_item_uri_releases_stale_reverse_mapping(self):
        source = ha_content.Content(Mock())
        for i in range(10):
            source.register(content.Node('same', '', '', None, None, False, '', uri='opaque:%d' % i))
        self.assertEqual(source.by_uri, {(None, 'opaque:9'): 'same'})


class Content(unittest.TestCase):
    def setUp(self):
        self.fake = fake_ha.FakeHA([playing_kitchen(), fake_ha.sonos_state('media_player.patio', 'Patio')])
        for node in tree(): self.fake.add_media(node)
        self.fake.queues['media_player.kitchen'] = [
            {'media_title': 'Track %d' % i, 'media_artist': 'Miles Davis', 'media_album_name': 'Kind of Blue',
             'media_content_id': 'x-file-cifs://nas/Music/%d.mp3' % i} for i in range(1, 10)]
        self.logs = []
        self.ha = HomeAssistant(self.fake.url, fake_ha.TOKEN, self.logs.append)
        self.ha.start()
        self.assertTrue(self.ha.connected.wait(5), self.logs)
        self.house = zoneplayers.Household(zp, HOUSEHOLD, ['Kitchen', 'Patio', 'Spare'], ['127.0.0.1'] * 3,
                                           self.logs.append, port=0, backends=[ha_backend.HABackend(self.ha, self.logs.append)],
                                           refs=[('ha', 'media_player.kitchen'), ('ha', 'media_player.patio'), None])
        self.house.start('127.0.0.1', ssdp=False)
        self.kitchen, self.patio, self.spare = self.house.players
        self.events = Events()

    def tearDown(self):
        self.events.close()
        self.house.close()
        self.house.backends['ha'].close()
        self.fake.close()

    def play_calls(self):
        return [data for service, _, data in self.fake.calls if service == 'play_media']

    def test_line_in_source_browse_and_remote_playback_keep_the_destination_queue(self):
        entity, uuid = 'media_player.kitchen', 'RINCON_000E5800000101400'
        backend = self.house.backends['ha']
        backend.line_in.close()
        backend.line_in = SonosLineIn(self.ha, backend.line_in_changed, self.logs.append,
                                     listener=InputListener(),
                                     reader=lambda base, timeout: {'name': 'Audio Component'},
                                     inventory=IdentityInventory())
        registry = RegistryHA()
        with patch.object(self.ha, 'call', side_effect=registry.call):
            self.assertTrue(backend.line_in.refresh())
        self.fake.queues['media_player.patio'] = [{'media_content_id': TRACK, 'media_title': 'Saved queue track'}]
        returned, total, entries = browse(self.kitchen, 'AI:')
        self.assertEqual((returned, total, title(entries[0])), (1, 1, 'Turntable'))
        self.assertEqual(res(entries[0]), 'x-rincon-stream:' + self.kitchen.config.udn)
        self.assertEqual(browse(self.patio, 'AI:')[:2], (0, 0))
        status, body = soap(self.patio, AVT, 'AVTransport', 'SetAVTransportURI',
                           '<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI>'
                           '<CurrentURIMetaData></CurrentURIMetaData>' % res(entries[0]))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.play_calls()[-1], {'media_content_id': 'x-rincon-stream:' + uuid,
                                                 'media_content_type': 'music'})
        self.assertEqual(len(self.fake.queues['media_player.patio']), 1)
        self.assertTrue(wait_for(lambda: self.patio.state.backend.line_in_source() == entity))
        _, body = soap(self.patio, AVT, 'AVTransport', 'GetMediaInfo', '<InstanceID>0</InstanceID>')
        self.assertEqual(field(body, 'CurrentURI'), 'x-rincon-stream:' + self.kitchen.config.udn)
        _, body = soap(self.patio, AVT, 'AVTransport', 'GetPositionInfo', '<InstanceID>0</InstanceID>')
        self.assertEqual(title(ET.fromstring(field(body, 'TrackMetaData'))[0]), 'Turntable')
        self.assertEqual(field(body, 'RelTime'), 'NOT_IMPLEMENTED')
        # The bridge sends the requested member to HA. HA's Sonos integration
        # owns coordinator routing; the fake models its shared group media state.
        members = ['media_player.patio', entity]
        self.fake.set(entity, group_members=members)
        self.fake.set('media_player.patio', 'paused', group_members=members)
        self.assertTrue(wait_for(lambda: self.house.coordinator[self.kitchen.config.udn] == self.patio.config.udn))
        before = len(self.fake.calls)
        status, body = soap(self.kitchen, AVT, 'AVTransport', 'SetAVTransportURI',
                           '<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI>'
                           '<CurrentURIMetaData></CurrentURIMetaData>' % res(entries[0]))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.calls[before][1], entity)
        self.assertTrue(wait_for(lambda: all(self.ha.state(member).get('state') == 'playing' for member in members)))
        self.assertTrue(all(self.ha.state(member)['attributes']['media_content_id'] == 'x-rincon-stream:' + uuid
                            for member in members))

    def test_library_containers_and_tracks(self):
        returned, total, entries = browse(self.kitchen, 'A:ALBUM', 'BrowseMetadata')
        self.assertEqual((returned, total, title(entries[0]), entries[0].get('childCount')), (1, 1, 'Albums', '1'))
        _, total, (album,) = browse(self.kitchen, 'A:ALBUM')
        self.assertEqual((total, album.get('id'), title(album), cls(album)),
                         (1, 'A:ALBUM/Kind%20of%20Blue', 'Kind of Blue', 'object.container.album.musicAlbum'))
        self.assertEqual(res(album), 'x-rincon-playlist:%s#A:ALBUM/Kind%%20of%%20Blue' % self.kitchen.config.udn)
        self.assertTrue(album.findtext('upnp:albumArtURI', namespaces=DIDL).startswith('/art/'))
        _, _, (track,) = browse(self.kitchen, 'A:ALBUM/Kind%20of%20Blue')
        self.assertEqual((title(track), cls(track), res(track)), ('So What', 'object.item.audioItem.musicTrack', TRACK))
        self.assertTrue(track.get('id').startswith('A:ALBUM/Kind%20of%20Blue/'))
        self.assertEqual(track.find('d:res', DIDL).get('protocolInfo'), 'x-file-cifs:*:audio/mpeg:*')

    def test_saved_service_track_is_a_queue_selection_not_a_radio_station(self):
        uri = 'x-sonos-http:example%3Atrack%3Asong.FLAC?sid=123&flags=32&sn=1'
        self.fake.add_media(media('Saved', 'SQ:7', 'playlist', 'playlist', children=[
            media('Song', uri, 'track', 'track')]))
        _, _, (song,) = browse(self.kitchen, 'SQ:7')
        self.assertEqual(song.find('d:res', DIDL).get('protocolInfo'), 'sonos.com-http:*:audio/flac:*')
        self.assertTrue(res(song).startswith('x-sonos-http:'))
        self.assertNotIn('sid=', res(song))
        self.assertNotEqual(res(song), uri)
        self.assertEqual(soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
                              '<InstanceID>0</InstanceID><EnqueuedURI>' + res(song) + '</EnqueuedURI>'
                              '<EnqueuedURIMetaData/><DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued>'
                              '<EnqueueAsNext>0</EnqueueAsNext>')[0], 200)
        self.assertEqual(self.play_calls()[-1], {'media_content_id': uri, 'media_content_type': 'track', 'enqueue': 'add'})
        source = self.house.backends['ha'].content
        self.assertEqual(source.resolve(res(song)).ref, uri)
        source.nodes.clear()
        self.assertIsNone(source.resolve(res(song), '<item id="SQ:7/1"/>'))

    def test_cr100_search_filters_before_paging_and_preserves_playable_ids(self):
        tracks = [media('Track %03d' % i, 'x-file-cifs://fixture/%d.FLAC' % i, 'track', 'track')
                  for i in range(201)]
        tracks.insert(17, media('Excluded', 'x-file-cifs://fixture/other.mp3', 'track', 'track'))
        self.fake.add_media(media('Tracks', 'A:TRACKS', 'track', 'track', False, children=tracks))
        count, total, rows = browse(self.kitchen, 'A:TRACKS:rACK%20', start=100, count=200)
        self.assertEqual((count, total), (100, 201))
        self.assertEqual(title(rows[0]), 'Track 100')
        self.assertEqual(rows[0].get('parentID'), 'A:TRACKS')
        self.assertEqual(rows[0].find('d:res', DIDL).get('protocolInfo'), 'x-file-cifs:*:audio/flac:*')
        _, _, (hover,) = browse(self.kitchen, rows[0].get('id'), 'BrowseMetadata')
        self.assertEqual((title(hover), res(hover)), ('Track 100', 'x-file-cifs://fixture/100.FLAC'))
        self.assertEqual(browse(self.kitchen, 'A:TRACKS:nothing'), (0, 0, []))
        self.assertEqual(browse(self.kitchen, 'A:TRACKS', count=1)[:2], (1, 202))
        _, _, (album,) = browse(self.kitchen, 'A:ALBUM:of%20BLUE')
        _, _, (track,) = browse(self.kitchen, album.get('id'))
        self.assertEqual(res(track), TRACK)
        self.assertEqual(browse(self.kitchen, 'A:UNKNOWN:foo')[:2], (500, '701'))

    def test_cr100_tracks_metadata_respects_library_playability(self):
        tracks = media('Tracks', 'A:TRACKS', 'track', 'track', children=[media('One', TRACK, 'track', 'track')])
        self.fake.add_media(media('Music Library', 'library', 'library', 'directory', False, children=[tracks]))
        _, _, (entry,) = browse(self.kitchen, 'A:TRACKS', 'BrowseMetadata')
        uri = 'x-rincon-playlist:%s#A:TRACKS' % self.kitchen.config.udn
        self.assertEqual((entry.get('childCount'), res(entry)), ('1', uri))
        status, body = soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
                            f'<InstanceID>0</InstanceID><EnqueuedURI>{uri}</EnqueuedURI><EnqueuedURIMetaData/>'
                            '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>0</EnqueueAsNext>')
        self.assertEqual(status, 200, body)
        self.assertEqual(self.play_calls()[-1], {'media_content_id': 'A:TRACKS',
                                                 'media_content_type': 'track', 'enqueue': 'add'})
        self.assertIsNone(res(browse(self.kitchen, 'A:ALBUM', 'BrowseMetadata')[2][0]))

    def test_genre_all_is_a_browsable_collection_even_when_ha_marks_it_as_a_leaf(self):
        parent = 'A:GENRE/Jazz'
        row = media('All', parent + '/', 'genre', 'genre', False)
        self.fake.add_media(media('Jazz', parent, 'genre', 'genre', children=[row]))
        self.fake.add_media(media('All', parent + '/', 'genre', 'genre', False,
                                  children=[media('All', parent + '//', 'genre', 'genre', children=[])]))
        _, _, (entry,) = browse(self.kitchen, parent)
        self.assertEqual(entry.tag, '{%s}container' % DIDL['d'])
        self.assertIsNone(res(entry))  # non-playable must not become a station
        _, total, (child,) = browse(self.kitchen, entry.get('id'))
        self.assertEqual((total, child.get('id')), (1, parent + '//'))

    def test_cr100_play_next_after_clear_reports_first_track_even_if_position_is_old(self):
        status, body = soap(self.kitchen, AVT, 'AVTransport', 'RemoveAllTracksFromQueue',
                            '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200, body)
        self.assertEqual(self.fake.queues['media_player.kitchen'], [])
        status, body = soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
                            f'<InstanceID>0</InstanceID><EnqueuedURI>{TRACK}</EnqueuedURI><EnqueuedURIMetaData/>'
                            '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>1</EnqueueAsNext>')
        self.assertEqual(status, 200, body)
        self.assertEqual((field(body, 'FirstTrackNumberEnqueued'), field(body, 'NumTracksAdded'),
                          field(body, 'NewQueueLength')), ('1', '1', '1'))

    def test_cr100_power_scroll_uses_the_browsed_order_and_insertion_point(self):
        for prefix, expected in [('A', '0'), ('k', '0'), ('Z', '1')]:
            status, body = soap(self.kitchen, CD, 'ContentDirectory', 'FindPrefix',
                                '<ObjectID>A:ALBUM</ObjectID><Prefix>%s</Prefix>' % prefix)
            self.assertEqual(status, 200, body)
            self.assertEqual(field(body, 'StartingIndex'), expected)
            self.assertEqual(field(body, 'UpdateID'), '1')

    def test_long_lists_are_paged_from_one_home_assistant_answer(self):
        returned, total, entries = browse(self.kitchen, 'R:0/0')
        self.assertEqual((returned, total, title(entries[0])), (content.PAGE_LIMIT, 250, 'Station 0'))
        returned, total, entries = browse(self.kitchen, 'R:0/0', start=200)
        self.assertEqual((returned, total, title(entries[0]), title(entries[-1])), (50, 250, 'Station 200', 'Station 249'))
        self.assertEqual(self.fake.browses.count(('media-source://radio_browser', 'music')), 1)
        # Revisit a cached page after losing the registry and play the selected station.
        source = self.house.backends['ha'].content
        with source.lock:
            source.nodes.clear()
            source.by_uri.clear()
        _, _, (station,) = browse(self.kitchen, 'R:0/0', start=200, count=1)
        self.assertEqual(self.fake.browses.count(('media-source://radio_browser', 'music')), 1)
        self.assertEqual(cls(station), 'object.item.audioItem.audioBroadcast')
        status, _ = soap(self.kitchen, AVT, 'AVTransport', 'SetAVTransportURI',
                         f'<InstanceID>0</InstanceID><CurrentURI>{res(station)}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
        self.assertEqual(status, 200)
        self.assertEqual(self.play_calls()[-1], {'media_content_id': 'media-source://radio_browser/200',
                                                 'media_content_type': 'audio/mpeg'})

    def test_favourites_are_one_list_and_play_at_once(self):
        _, total, entries = browse(self.kitchen, 'FV:2')
        self.assertEqual([title(e) for e in entries], ['Chill', 'WBGO', 'So What'])
        self.assertEqual({cls(e) for e in entries}, {'object.item.audioItem.audioBroadcast'})
        chill = entries[0]
        self.assertTrue(chill.get('id').startswith('FV:2/'))   # not the Sonos Playlists container SQ:2
        for entry, expected in ((entries[1], 'FV:2/23'), (chill, 'SQ:2')):
            status, _ = soap(self.kitchen, AVT, 'AVTransport', 'SetAVTransportURI',
                             f'<InstanceID>0</InstanceID><CurrentURI>{res(entry)}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
            self.assertEqual(status, 200)
            self.assertEqual(self.play_calls()[-1], {'media_content_id': expected, 'media_content_type': 'favorite_item_id'})

    def test_add_to_queue_as_next_then_play_it(self):
        # Not browsed first (a bridge restart): the Sonos ID alone says it is an album.
        uri = 'x-rincon-playlist:%s#A:ALBUM/Kind%%20of%%20Blue' % self.kitchen.config.udn
        status, body = soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
                            f'<InstanceID>0</InstanceID><EnqueuedURI>{uri}</EnqueuedURI><EnqueuedURIMetaData></EnqueuedURIMetaData>'
                            '<DesiredFirstTrackNumberEnqueued>4</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>1</EnqueueAsNext>')
        self.assertEqual(status, 200, body)
        self.assertEqual(self.play_calls()[-1], {'media_content_id': 'A:ALBUM/Kind%20of%20Blue',
                                                 'media_content_type': 'album', 'enqueue': 'next'})
        self.assertEqual((field(body, 'FirstTrackNumberEnqueued'), field(body, 'NumTracksAdded'),
                          field(body, 'NewQueueLength')), ('4', '1', '10'))
        status, _ = soap(self.kitchen, AVT, 'AVTransport', 'Seek',
                         '<InstanceID>0</InstanceID><Unit>TRACK_NR</Unit><Target>4</Target>')
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1], ('play_queue', 'media_player.kitchen', {'queue_position': 3}))
        # A library track goes in by its own URI, at the end.
        soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
             f'<InstanceID>0</InstanceID><EnqueuedURI>{TRACK}</EnqueuedURI><EnqueuedURIMetaData></EnqueuedURIMetaData>'
             '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>0</EnqueueAsNext>')
        self.assertEqual(self.play_calls()[-1], {'media_content_id': TRACK, 'media_content_type': 'music', 'enqueue': 'add'})

    def test_immediate_play_after_add_with_a_warm_queue_keeps_the_inserted_row(self):
        for _ in range(2):
            browse(self.kitchen, 'Q:0')
            status, body = soap(self.kitchen, AVT, 'AVTransport', 'AddURIToQueue',
                                f'<InstanceID>0</InstanceID><EnqueuedURI>{TRACK}</EnqueuedURI><EnqueuedURIMetaData/>'
                                '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued>'
                                '<EnqueueAsNext>1</EnqueueAsNext>')
            self.assertEqual(status, 200, body)
            self.assertEqual(field(body, 'FirstTrackNumberEnqueued'), '4')
            status, body = soap(self.kitchen, AVT, 'AVTransport', 'Seek',
                                '<InstanceID>0</InstanceID><Unit>TRACK_NR</Unit><Target>4</Target>')
            self.assertEqual(status, 200, body)
            self.assertEqual(self.fake.calls[-1], ('play_queue', 'media_player.kitchen', {'queue_position': 3}))
            self.fake.set('media_player.kitchen', queue_position=3)
            self.assertTrue(wait_for(lambda: self.kitchen.state.backend.queue_numbers()[0] == 3))

    def test_queue_selection_pins_display_and_rechecks_at_dispatch(self):
        room = self.kitchen.state.backend
        tracks = self.fake.queues[room.key]
        def choose():
            return soap(self.kitchen, AVT, 'AVTransport', 'Seek',
                        '<InstanceID>0</InstanceID><Unit>TRACK_NR</Unit><Target>2</Target>')[0]
        self.assertEqual(choose(), 500)
        browse(self.kitchen, 'Q:0')
        tracks[1], tracks[2] = tracks[2], tracks[1]
        self.assertEqual(choose(), 500)
        browse(self.kitchen, 'Q:0')
        select = room.select_observed
        def swap(number, row):
            tracks[1], tracks[2] = tracks[2], tracks[1]
            select(number, row)
        with patch.object(room, 'select_observed', side_effect=swap) as attempted:
            self.assertEqual(choose(), 500)
        attempted.assert_called_once()
        self.assertFalse(any(op == 'play_queue' for op, _, _ in self.fake.calls))
        browse(self.kitchen, 'Q:0')
        self.assertEqual(choose(), 200)
        self.assertEqual(self.fake.calls[-1], ('play_queue', room.key, {'queue_position': 1}))

    def test_queue_remove_checks_the_displayed_row_and_revision(self):
        tracks = self.fake.queues['media_player.kitchen']

        def remove(update):
            return soap(self.kitchen, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                        f'<InstanceID>0</InstanceID><ObjectID>Q:0/2</ObjectID><UpdateID>{update}</UpdateID>')[0]

        self.assertEqual(remove(0), 500)  # no view for this controller
        for zero in (True, False):
            browse(self.kitchen, 'Q:0')
            revision = self.kitchen.state.backend.queue_version()
            tracks[1], tracks[5] = tracks[5], tracks[1]
            self.assertEqual(remove(0 if zero else revision), 500)
            self.assertEqual(len(tracks), 9)
        browse(self.kitchen, 'Q:0')
        self.assertEqual(remove(revision), 500)
        self.assertFalse(any(call[0] == 'remove_from_queue' for call in self.fake.calls))

    def test_ha_only_remove_rechecks_after_controller_validation(self):
        room = self.kitchen.state.backend
        tracks = self.fake.queues[room.key]
        browse(self.kitchen, 'Q:0')
        remove = room.remove_track

        def insert_then_remove(number, revision):
            tracks.insert(1, {'media_content_id': 'new', 'media_title': 'New selection'})
            remove(number, revision)

        with patch.object(room, 'remove_track', side_effect=insert_then_remove) as attempted:
            status, _ = soap(self.kitchen, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                             '<InstanceID>0</InstanceID><ObjectID>Q:0/2</ObjectID><UpdateID>0</UpdateID>')
        attempted.assert_called_once()
        self.assertEqual(status, 500)
        self.assertFalse(any(call[0] == 'remove_from_queue' for call in self.fake.calls))
        self.assertEqual([t['media_title'] for t in tracks[1:3]], ['New selection', 'Track 2'])

    def test_ha_only_remove_excludes_a_writer_on_the_same_physical_queue(self):
        room, member = self.kitchen.state.backend, self.patio.state.backend
        members = [room.key, member.key]
        for key in members:
            self.fake.set(key, group_members=members)
        self.assertTrue(wait_for(lambda: all(r.attributes.get('group_members') == members for r in (room, member))))
        _, _, revision = room.content.queue_page(room.key, 1, 1, fresh=True)
        send = room.sonos_call

        def try_concurrent_insert(*args, **kwargs):
            with self.assertRaisesRegex(ha_backend.BackendError, 'busy'):
                member.play_uri(TRACK, 'music', 'next')
            return send(*args, **kwargs)

        with patch.object(room, 'sonos_call', side_effect=try_concurrent_insert) as attempted:
            room.remove_track(2, revision)
        attempted.assert_called_once()
        self.assertEqual([c[0] for c in self.fake.calls], ['remove_from_queue'])
        self.assertEqual(self.fake.queues[room.key][1]['media_title'], 'Track 3')
        member.play_uri(TRACK, 'music', 'next')
        self.assertEqual(self.fake.calls[-1][0], 'play_media')

    def test_queue_reorder_without_count_event(self):
        tracks = self.fake.queues['media_player.kitchen']
        with patch.object(ha_content, 'QUEUE_TTL', 0.25):
            browse(self.kitchen, 'Q:0')
            self.assertEqual(self.events.subscribe(self.kitchen, '/MediaServer/ContentDirectory/Event'), 200)
            def version():
                return field(self.events.get(), 'ContainerUpdateIDs').split(',')[1]
            before = version()
            tracks[1], tracks[5] = tracks[5], tracks[1]
            self.assertTrue(wait_for(lambda: self.kitchen.state.backend.queue_version() != int(before)))
            after = version()
            if after == before: after = version()  # unrelated Line-In discovery
            self.assertNotEqual(after, before)
            self.assertEqual(title(browse(self.kitchen, 'Q:0')[2][1]), 'Track 6')

    def test_both_queue_services_return_the_same_page_and_revision(self):
        pagination = '<StartingIndex>2</StartingIndex><RequestedCount>3</RequestedCount>'
        status, content_page = soap(self.kitchen, CD, 'ContentDirectory', 'Browse',
                                    '<ObjectID>Q:0</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>'
                                    '<Filter>*</Filter>' + pagination + '<SortCriteria></SortCriteria>')
        self.assertEqual(status, 200, content_page)
        status, queue_page = soap(self.kitchen, '/MediaRenderer/Queue/Control', 'Queue', 'Browse',
                                  '<QueueID>0</QueueID>' + pagination)
        self.assertEqual(status, 200, queue_page)
        for key in ('NumberReturned', 'TotalMatches', 'UpdateID', 'Result'):
            self.assertEqual(field(queue_page, key), field(content_page, key), key)
        self.assertEqual(field(queue_page, 'NumberReturned'), '3')
        self.assertEqual(field(queue_page, 'TotalMatches'), '9')
        self.assertEqual(title(ET.fromstring(field(queue_page, 'Result'))[0]), 'Track 3')

    def test_get_system_update_id_matches_the_published_library(self):
        with patch.object(self.house.backends['ha'].content, 'library_state',
                          return_value=({}, {'SystemUpdateID': '38'}), create=True):
            published = self.kitchen.state.event_values('ContentDirectory')['SystemUpdateID']
            status, body = soap(self.kitchen, CD, 'ContentDirectory', 'GetSystemUpdateID')
        self.assertEqual(status, 200)
        self.assertEqual(published, '38')
        self.assertEqual(field(body, 'Id'), published)

    def test_queue_is_browsable_and_edits_reach_the_cr100(self):
        self.assertEqual(self.events.subscribe(self.kitchen, '/MediaServer/ContentDirectory/Event'), 200)
        first = field(self.events.get(), 'ContainerUpdateIDs')
        returned, total, entries = browse(self.kitchen, 'Q:0')
        self.assertEqual((returned, total, entries[1].get('id'), title(entries[1])), (9, 9, 'Q:0/2', 'Track 2'))
        _, _, (meta,) = browse(self.kitchen, 'Q:0', 'BrowseMetadata')
        self.assertEqual(meta.get('childCount'), '9')
        status, _ = soap(self.kitchen, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                         '<InstanceID>0</InstanceID><ObjectID>Q:0/2</ObjectID><UpdateID>0</UpdateID>')
        self.assertEqual(status, 200)
        self.assertEqual(self.fake.calls[-1], ('remove_from_queue', 'media_player.kitchen', {'queue_position': 1}))
        update = field(self.events.get(), 'ContainerUpdateIDs')
        self.assertNotEqual(update, first)
        self.assertTrue(update.startswith('Q:0,'))
        _, total, entries = browse(self.kitchen, 'Q:0')
        self.assertEqual((total, title(entries[1])), (8, 'Track 3'))
        # A change made elsewhere (the Sonos app) also moves the version.
        self.fake.queues['media_player.kitchen'].append({'media_title': 'New', 'media_content_id': 'x-file-cifs://nas/n.mp3'})
        self.fake.set('media_player.kitchen', queue_size=9)
        self.assertNotEqual(field(self.events.get(), 'ContainerUpdateIDs'), update)
        self.assertTrue(wait_for(lambda: browse(self.kitchen, 'Q:0')[1] == 9))

    def test_native_queue_art_reaches_hover_metadata_and_player_jpeg_proxy(self):
        from PIL import Image
        from sonos_queue_art import SonosQueueArt
        from test_sonos_queue_art import HA, Opener, response
        native = 'http://192.168.1.164:1400/getaa?u=track-one&v=1'
        uri = self.fake.queues['media_player.kitchen'][0]['media_content_id']
        registry = HA()
        opener = Opener(response([(1, uri, '/getaa?u=track-one&v=1')]))
        self.house.backends['ha'].content.queue_art = SonosQueueArt(registry, self.logs.append, opener,
                                                                   binding=registry.binding)
        returned, total, (entry,) = browse(self.kitchen, 'Q:0/1', 'BrowseMetadata')
        self.assertEqual((returned, total, entry.get('id'), res(entry)), (1, 1, 'Q:0/1', uri))
        path = entry.findtext('upnp:albumArtURI', namespaces=DIDL)
        self.assertTrue(path.startswith('/art/'), path)
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(self.fake.calls, [])  # metadata inspection made no service mutation
        with patch.object(self.ha, 'fetch', return_value=self.fake.picture) as fetch:
            connection = http.client.HTTPConnection('127.0.0.1', self.kitchen.config.port, timeout=5)
            connection.request('GET', path)
            reply = connection.getresponse()
            data = reply.read(); connection.close()
            self.assertEqual((reply.status, reply.getheader('Content-Type')), (200, 'image/jpeg'))
            fetch.assert_called_once_with(native)
            with Image.open(io.BytesIO(data)) as image:
                self.assertEqual(image.format, 'JPEG')
                self.assertLessEqual(max(image.size), 200)
                self.assertFalse(image.info.get('progressive') or image.info.get('progression'))

    def test_queue_art_looks_up_only_visible_rows_and_not_the_queue_header(self):
        helper = self.house.backends['ha'].content.queue_art = Mock()
        helper.lookup.return_value = {0: 'http://192.168.1.164:1400/getaa?u=first&v=1'}
        browse(self.kitchen, 'Q:0', 'BrowseMetadata')
        helper.lookup.assert_not_called()
        returned, total, entries = browse(self.kitchen, 'Q:0', start=2, count=2)
        self.assertEqual((returned, total), (2, 9))
        helper.lookup.assert_called_once_with('media_player.kitchen',
                                             [track['media_content_id'] for track in self.fake.queues['media_player.kitchen'][2:4]], 2)
        self.assertTrue(entries[0].findtext('upnp:albumArtURI', namespaces=DIDL).startswith('/art/'))
        self.assertIsNone(entries[1].findtext('upnp:albumArtURI', namespaces=DIDL))

    def test_queue_keeps_home_assistant_provided_per_item_art(self):
        helper = self.house.backends['ha'].content.queue_art = Mock()
        source = '/api/media_player_proxy/media_player.kitchen?token=queue-item&cache=1'
        self.fake.queues['media_player.kitchen'][0]['thumbnail'] = source
        _, _, (entry,) = browse(self.kitchen, 'Q:0/1', 'BrowseMetadata')
        path = entry.findtext('upnp:albumArtURI', namespaces=DIDL)
        self.assertTrue(path.startswith('/art/'))
        self.assertEqual(self.house.backends['ha'].art.sources[path[len('/art/'):-len('.jpg')]], source)
        helper.lookup.assert_not_called()

    def test_current_track_fallback_requires_matching_uri_and_does_not_leak_to_other_rows(self):
        helper = self.house.backends['ha'].content.queue_art = Mock()
        helper.lookup.return_value = {}
        tracks = self.fake.queues['media_player.kitchen']
        self.fake.set('media_player.kitchen', media_content_id=tracks[2]['media_content_id'])
        self.assertTrue(wait_for(lambda: self.ha.state('media_player.kitchen')['attributes'].get('media_content_id')
                                == tracks[2]['media_content_id']))
        _, _, entries = browse(self.kitchen, 'Q:0', count=5)
        self.assertEqual([i for i, entry in enumerate(entries)
                          if entry.findtext('upnp:albumArtURI', namespaces=DIDL)], [2])
        self.fake.set('media_player.kitchen', media_content_id=tracks[3]['media_content_id'], queue_position=4,
                      entity_picture='/api/media_player_proxy/media_player.kitchen?token=next&cache=2')
        self.assertTrue(wait_for(lambda: self.ha.state('media_player.kitchen')['attributes'].get('queue_position') == 4))
        _, _, entries = browse(self.kitchen, 'Q:0', count=5)
        self.assertEqual([i for i, entry in enumerate(entries)
                          if entry.findtext('upnp:albumArtURI', namespaces=DIDL)], [3])
        self.fake.set('media_player.kitchen', media_content_id='different-stream')
        self.assertTrue(wait_for(lambda: self.ha.state('media_player.kitchen')['attributes'].get('media_content_id') == 'different-stream'))
        _, _, (entry,) = browse(self.kitchen, 'Q:0/4', 'BrowseMetadata')
        self.assertIsNone(entry.findtext('upnp:albumArtURI', namespaces=DIDL))

    def test_unknown_objects_and_simulated_rooms(self):
        self.assertEqual(browse(self.kitchen, 'X:nothing')[:2], (500, '701'))
        self.assertEqual(browse(self.kitchen, 'AI:')[:2], (0, 0))
        self.assertEqual(browse(self.spare, 'A:ALBUM')[1], 1)    # household content, through a real room
        self.assertEqual(browse(self.spare, 'Q:0')[:2], (0, 0))  # but no queue of its own
        status, _ = soap(self.kitchen, AVT, 'AVTransport', 'SetAVTransportURI',
                         '<InstanceID>0</InstanceID><CurrentURI>x-sonos-dock:nothing</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
        self.assertEqual(status, 500)


if __name__ == '__main__':
    unittest.main(verbosity=2)
