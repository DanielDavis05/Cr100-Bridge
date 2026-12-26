"""Offline catalog, queue and artwork races at the HA and Sonos content boundaries."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

import backends
import content
from fake_ha import media, sonos_state
from fake_sonos import entry
from ha_content import Content
from room_capabilities import RoomBinding
from sonos_content import SonosContent

A, B = 'media_player.kitchen', 'media_player.patio'
URL = 'https://media.invalid/song'


class HomeAssistantCatalog(unittest.TestCase):
    def setUp(self):
        self.ha = Mock()
        self.bindings = {key: RoomBinding('sonos', key, group_key=('sonos', key)) for key in (A, B)}
        self.source = Content(self.ha, binding=self.bindings.get)
        self.addCleanup(self.source.close)
        backend = SimpleNamespace(content=self.source, name='ha')
        self.rooms = {key: backends.Room(backend, key) for key in (A, B)}

    def test_same_id_is_scoped_for_browse_metadata_and_playback(self):
        def browse(entity, *args):
            return {'children': [media(entity, 'SQ:1', entity + '-kind', 'playlist', children=[])]}
        self.source.browse_ha = Mock(side_effect=browse)
        for entity in (A, B):
            self.assertEqual(self.source.children(entity, 'SQ:')[0].title, entity)
        for entity in (A, B):
            self.assertEqual(self.source.metadata(entity, 'SQ:1').title, entity)
            item = self.rooms[entity].item('x-rincon-playlist:room#SQ:1', '')
            self.assertEqual((item.title, item.kind), (entity, entity + '-kind'))
            self.source.children(entity, 'SQ:1')
            self.source.browse_ha.assert_called_with(entity, 'SQ:1', entity + '-kind')

    def test_known_sonos_config_entry_shares_opaque_items_but_unknown_entries_do_not(self):
        self.bindings[B] = RoomBinding('sonos', B, group_key=self.bindings[A].group_key)
        self.source.browse_ha = Mock(return_value={'children': [media('Station', 'station:1', 'stream', 'music')]})
        item = self.source.children(A, 'R:0/0')[0]
        self.assertIs(self.source.children(B, 'R:0/0')[0], item)
        self.assertEqual(self.source.browse_ha.call_count, 1)
        self.assertEqual(self.rooms[B].item(item.uri, '').ref, 'station:1')
        self.bindings[B] = RoomBinding('sonos', B)
        with self.assertRaises(backends.BackendError): self.rooms[B].item(item.uri, '')
        self.source.children(B, 'R:0/0')
        self.assertEqual(self.source.browse_ha.call_count, 2)

    def test_generic_media_type_is_local_even_for_identical_urls_and_config_entries(self):
        for entity in (A, B):
            self.bindings[entity] = RoomBinding('cast', entity, group_key=('cast', 'same'))
        self.source.browse_ha = lambda entity: {'children': [media(entity, URL, entity + '-type', 'track')]}
        items = {entity: self.source.children(entity, 'A:')[0] for entity in (A, B)}
        for entity in (A, B):
            self.assertEqual(self.rooms[entity].item(URL, '').kind, entity + '-type')
            self.assertEqual(self.rooms[entity].item(URL, self.source.didl([items[entity]], 'room')).title, entity)
        with self.assertRaises(content.ContentError): self.source.metadata(B, items[A].object_id)

    def test_explicit_household_library_is_used_for_lookup_and_playback(self):
        from test_backends import MemoryBackend
        from test_zoneplayers import HOUSEHOLD, zp
        from zoneplayers import Household
        backend = MemoryBackend('ha')
        backend.content = self.source
        house = Household(zp, HOUSEHOLD, ['Patio'], ['127.0.0.1'], lambda _: None, port=0,
                          backends=[backend], refs=[('ha', B)], library=('ha', A),
                          bridge_ip='127.0.0.1', build={})
        self.addCleanup(house.close)
        self.source.browse_ha = Mock(return_value={'children': [media('Station', 'station:1', 'audio/aac', 'music')]})
        state = house.players[0].state
        result = state.browse(dict(ObjectID='R:0/0', BrowseFlag='BrowseDirectChildren', StartingIndex='0',
                                   RequestedCount='1'))
        uri = ET.fromstring(result['Result']).findtext('.//{*}res')
        self.source.browse_ha.assert_called_once_with(A, 'media-source://radio_browser', 'music')
        state.backend.action('AVTransport', 'SetAVTransportURI', {'CurrentURI': uri})
        self.assertEqual(backend.calls, [(B, 'play_item', 'station:1')])

    def test_evicted_and_restarted_favorites_use_original_mapping_and_respect_deletion(self):
        favorites = [media('Playlist', 'SQ:2', 'playlist', 'playlist'),
                     media('Radio', 'FV:2/23', 'favorite_item_id', 'genre')]
        browse = self.source.browse_ha = Mock(return_value={'children': favorites})
        playlist, radio = self.source.children(A, 'FV:2')
        with patch.object(content, 'NODE_LIMIT', 1):
            self.source.register(content.Node('evict', '', '', None, None, False, ''))
        self.assertEqual(self.rooms[A].item(playlist.uri, '').ref, 'SQ:2')
        self.assertEqual(browse.call_count, 1)
        restarted = Content(self.ha, binding=self.bindings.get)
        self.addCleanup(restarted.close)
        restarted.browse_ha = browse
        self.assertIsNone(restarted.resolve(playlist.uri))
        self.assertEqual(restarted.resolve_for(A, playlist.uri).ref, 'SQ:2')
        self.assertEqual(restarted.resolve_for(A, radio.uri).ref, 'FV:2/23')
        browse.return_value = {'children': []}
        with patch('ha_content.CACHE_TTL', 0):
            self.assertEqual(self.source.children(A, 'FV:2'), [])
        for item in (playlist, radio):
            with self.assertRaises(backends.BackendError): self.rooms[A].item(item.uri, '')
            with self.assertRaises(content.ContentError): self.source.metadata(A, item.object_id)

    def test_rebinding_during_browse_cannot_publish_a_previous_catalog(self):
        def rebind(*args):
            self.bindings[A] = self.bindings[B]
            return {'children': [media('Old', 'SQ:1', 'playlist', 'playlist', children=[])]}
        self.source.browse_ha = rebind
        with self.assertRaises(content.ContentError): self.source.children(A, 'SQ:')
        self.assertFalse(self.source.cache)
        self.assertFalse(self.source.nodes)


class HomeAssistantQueue(unittest.TestCase):
    def setUp(self):
        self.ha = Mock()
        self.states = {key: sonos_state(key, key) for key in (A, B)}
        self.ha.state.side_effect = self.states.get
        self.art = backends.ArtStore(self.ha)
        self.source = Content(self.ha, self.art, binding=lambda key: RoomBinding('sonos', key))
        self.addCleanup(self.source.close)
        self.changes = []
        self.source.on_queue_change = self.changes.append

    @staticmethod
    def rows(title):
        return [{'media_title': title, 'media_content_id': URL}]

    def test_regroup_during_read_discards_old_signature_and_cache(self):
        calls = []
        def read(domain, service, entity, **kwargs):
            calls.append(entity)
            if len(calls) == 1:
                self.states[A]['attributes']['group_members'] = [B, A]
                self.states[B]['attributes']['group_members'] = [B, A]
                return {A: self.rows('Old')}
            return {B: self.rows('Current' if len(calls) == 2 else 'Updated')}
        self.ha.call_service.side_effect = read
        self.assertEqual(self.source.queue(A)[0].title, 'Current')
        self.assertEqual(self.source.queue(A)[0].title, 'Current')
        self.assertEqual(calls, [A, B])
        self.assertEqual(self.changes, [])
        self.assertFalse(self.source.revisions)
        self.source.queue_changed(B)
        self.assertEqual(self.source.queue(A)[0].title, 'Updated')
        self.assertEqual(calls, [A, B, B])
        self.assertEqual(self.changes, [A])
        self.assertEqual(self.source.revisions, {A: 1})

    def test_invalidation_during_every_read_fails_without_cache_or_revision(self):
        def invalidate(*args, **kwargs):
            self.source.queue_changed(A)
            return {A: self.rows('Stale')}
        self.ha.call_service.side_effect = invalidate
        with self.assertRaises(content.ContentError): self.source.queue(A)
        self.assertEqual(self.ha.call_service.call_count, 2)
        self.assertFalse(self.source.cache or self.source.signatures or self.source.revisions or self.changes)

    def test_wrong_speaker_response_is_never_a_fallback_for_empty_or_missing_queue(self):
        self.ha.call_service.return_value = {B: self.rows('Other'), A: []}
        self.assertEqual(self.source.queue(A), [])
        self.ha.call_service.return_value = {B: self.rows('Other')}
        with self.assertRaises(content.ContentError): self.source.queue(A, refresh=True)

    def test_unavailable_or_conflicting_leader_is_not_used_for_queue_or_art(self):
        self.states[A]['attributes']['group_members'] = [B, A]
        self.states[B]['state'] = 'unavailable'
        with self.assertRaises(content.ContentError): self.source.queue(A)
        self.states[B]['state'] = 'playing'
        with self.assertRaises(content.ContentError): self.source.queue(A)  # B no longer lists A
        self.states[B]['attributes']['group_members'] = [A, B]
        with self.assertRaises(content.ContentError): self.source.queue(A)
        self.ha.call_service.assert_not_called()

    def test_stable_proxy_and_media_uri_get_new_art_for_metadata_only_song_change(self):
        picture = '/api/media_player_proxy/media_player.kitchen'
        attrs = self.states[A]['attributes']
        attrs.update(media_content_id=URL, queue_position=1, entity_picture=picture)
        node = content.Node('Q:0/1', 'Q:0', 'Session', URL, 'track', False, content.TRACK_CLASS, uri=URL)
        self.art.shrink = lambda data: data
        self.ha.fetch.side_effect = [b'first cover', b'second cover', b'third cover']
        def cover(title):
            attrs['media_title'] = title
            rows = self.source.decorate_queue(A, [node], 0)
            path = ET.fromstring(self.source.didl(rows, 'room')).findtext('.//{*}albumArtURI')
            return self.art.get(Path(path).stem)
        self.assertEqual(cover('First'), b'first cover')
        self.assertEqual(cover('First'), b'first cover')
        self.assertEqual(cover('Second'), b'second cover')
        self.assertEqual(self.ha.fetch.call_count, 2)
        self.assertEqual((node.thumbnail, node.art_revision), ('', None))
        node.thumbnail = attrs.pop('entity_picture')  # some integrations attach the proxy to the row
        self.assertEqual(cover('Second'), b'second cover')
        self.assertEqual(cover('Third'), b'third cover')


class DirectSonosContent(unittest.TestCase):
    def setUp(self):
        self.speakers = {key: SimpleNamespace(uuid=key, base='http://' + key, name=key) for key in ('a', 'b')}
        self.coordinator = 'a'
        self.backend = SimpleNamespace(speaker=self.speakers.get, coordinator_of=lambda key: self.coordinator,
                                       any_speaker=Mock(return_value=self.speakers['b']),
                                       picture_url=lambda base, art: art)
        self.source = SonosContent(self.backend)
        patcher = patch('sonos_content.soap')
        self.soap = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def response(item='', revision='5'):
        return dict(Result=content.DIDL_OPEN + item + '</DIDL-Lite>',
                    TotalMatches='1' if item else '0', UpdateID=revision)

    def test_missing_room_or_coordinator_never_falls_back_to_a_different_queue(self):
        def removed(*args):
            self.speakers.pop('a')
            return self.response(entry('Q:0/1', 'Old', 'Q:0', res=URL))
        self.soap.side_effect = removed
        with self.assertRaises(content.ContentError): self.source.queue_page('a', 0, 1)
        with self.assertRaises(content.ContentError): self.source.metadata('b', 'Q:0/1')
        self.backend.any_speaker.assert_not_called()
        self.assertFalse(self.source.cache)
        self.assertIs(self.source.player('a', 'FV:2'), self.speakers['b'])

    def test_regroup_mid_read_returns_the_new_coordinators_page_and_revision(self):
        def regroup(base, *args):
            self.coordinator = 'b'
            return self.response(entry('Q:0/1', base, 'Q:0', res=URL), base[-1])
        self.soap.side_effect = regroup
        nodes, total, revision = self.source.queue_page('a', 0, 1)
        self.assertEqual((nodes[0].title, total, revision), ('http://b', 1, ('b', 'b')))
        self.assertEqual(self.soap.call_count, 2)
        self.assertFalse(self.source.nodes or self.source.by_uri)

    def test_deletion_on_another_household_member_invalidates_id_uri_and_pages(self):
        self.soap.return_value = self.response(entry('FV:2/1', 'Jazz', 'FV:2', res='station:old'))
        favorite = self.source.children('a', 'FV:2')[0]
        self.assertEqual(self.source.resolve_for('b', favorite.uri).res, 'station:old')
        self.assertEqual(self.soap.call_count, 1)
        self.source.library_changed('b', {}, {'FavoritesUpdateID': '9'})
        self.assertFalse(self.source.nodes or self.source.by_uri)
        self.soap.return_value = self.response()
        self.assertEqual(self.source.children('a', 'FV:2'), [])
        self.assertIsNone(self.source.resolve_for('a', favorite.uri, self.source.didl([favorite], 'room')))

    def test_valid_favorite_metadata_is_recovered_from_the_selected_speaker(self):
        self.soap.return_value = self.response(entry('FV:2/1', 'New', 'FV:2', res='station:new'))
        node = self.source.resolve_for('a', content.RADIO_PREFIX + 'FV%3A2%2F1')
        self.assertEqual((node.title, node.res), ('New', 'station:new'))
        self.assertEqual(self.soap.call_args.args[0], 'http://a')
        self.backend.any_speaker.assert_not_called()

    def test_late_conversion_of_a_cached_page_cannot_reinstate_a_deleted_favorite(self):
        self.soap.return_value = self.response(entry('FV:2/1', 'Old', 'FV:2', res='station:old'))
        original = self.source.children('a', 'FV:2')[0]
        convert = self.source.node_from
        def deleted(*args):
            self.source.library_changed('a', {'FV:2': '8'}, {})
            self.soap.return_value = self.response()
            return convert(*args)
        with patch.object(self.source, 'node_from', side_effect=deleted):
            self.assertEqual(self.source.children('a', 'FV:2'), [])
        self.assertFalse(self.source.nodes or self.source.by_uri)
        self.assertIsNone(self.source.resolve(original.uri))


if __name__ == '__main__':
    unittest.main()
