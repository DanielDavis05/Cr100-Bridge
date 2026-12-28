import http.client
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
import xml.etree.ElementTree as ET

from content import ContentError
from native_radio import NativeRadioService, canonical_id, is_radio_uri, radio_uri
from radio_catalog import RadioCatalog
from radio_store import RadioStore
from radiotime import RadioTimeClient
from smapi_service import SMAPI_NS, SOAP_NS


class NativeRadioTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / 'radio.json'
        self.events, self.calls = [], []
        def transport(url, **kwargs):
            query = parse_qs(urlsplit(url).query)
            self.calls.append((urlsplit(url).path, query))
            guide = query.get('id', ['s1'])[0]
            if 'Describe' in url:
                body = [dict(element='show' if guide.startswith('p') else 'station', guide_id=guide, name='Program One' if guide.startswith('p') else 'Station One',
                             type='link' if guide.startswith('p') else 'audio', item='show' if guide.startswith('p') else 'station')]
            else:
                body = [dict(type='audio', text='Station One', guide_id='s1', item='station',
                             URL='http://opml.radiotime.com/Tune.ashx?id=s1', image='https://images.test/cover.jpg')]
            return dict(head={'status': '200'}, body=body)
        self.catalog = RadioCatalog(RadioTimeClient(transport, min_request_interval=0), RadioStore(self.path),
            zip_resolver=lambda zipcode: dict(zip=zipcode, label='New York, NY', latlon='40.7484,-73.9967'))
        self.service = NativeRadioService('127.0.0.1', 0, self.catalog, log=lambda row: None, on_change=self.events.append)
        self.addCleanup(self.service.close)

    def test_native_discovery_has_no_generic_music_account_or_routing(self):
        descriptor = ET.fromstring(self.service.descriptor()['AvailableServiceDescriptorList'])[0]
        self.assertEqual(descriptor.get('Id'), '254')
        self.assertEqual(descriptor.get('Capabilities'), '0')
        self.assertEqual(descriptor.find('Policy').get('Auth'), 'Anonymous')
        self.assertEqual(self.service.media_servers(), '<MediaServers/>')
        self.assertFalse(self.service.owns(radio_uri('station:s1')))

    def test_root_omits_firmware_generated_entries_without_eager_directory_request(self):
        result = ET.fromstring(self.service.get_metadata({'id': 'root', 'index': '0', 'count': '499'}))
        titles = [node.findtext('title') for node in result.findall('mediaCollection')]
        self.assertEqual(titles, ['Music', 'Talk', 'Sports', 'Location', 'Podcasts', 'Radio Settings'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.catalog.store.snapshot()['revision'], 0)

    def test_native_radio_folder_survives_cr100_124_byte_return_limit(self):
        long_url = 'Browse.ashx?id=r123&filter=' + 'a' * 150
        first = self.catalog._folder(long_url + '1', 'City')
        second = self.catalog._folder(long_url + '2', 'Suburb')
        self.assertEqual(first.id[:124], second.id[:124])
        def wire(item):
            return ET.fromstring(self.service.entry(item)).findtext('id')
        left, right = wire(first), wire(second)
        self.assertLessEqual(len(quote(left, safe='')), 124)
        self.assertNotEqual(left, right)
        self.assertEqual(wire(first), left)
        self.assertEqual(self.service.node('F00080000' + quote(left, safe='')).id, first.id)
        self.assertIn('Station One', self.service.get_metadata({'id': left[:124]}))
        self.assertEqual(self.calls[-1][1]['filter'], ['a' * 150 + '1'])
        didl = ET.fromstring(self.service.didl([second]))[0]
        self.assertEqual(didl.get('id'), right)
        result = self.service.native_action('ContentDirectory', 'Browse', {'ObjectID': right})
        self.assertEqual(result['TotalMatches'], '1')
        self.assertEqual(self.calls[-1][1]['filter'], ['a' * 150 + '2'])
        self.assertEqual(self.service.node(first.id).id, first.id)
        self.assertEqual(self.catalog.store.snapshot()['revision'], 0)

    def test_radio_browse_refs_are_bounded_and_expired_refs_never_retarget(self):
        with patch('native_radio.FOLDER_LIMIT', 1):
            def add(number):
                item = self.catalog._folder('Browse.ashx?id=r' + '1' * 102 + str(number), 'City')
                return ET.fromstring(self.service.entry(item)).findtext('id')
            first = add(1)
            version = self.service.dispatch('getLastUpdate', {})
            second = add(2)
            self.assertNotEqual(first, second)
            self.assertNotEqual(self.service.dispatch('getLastUpdate', {}), version)
            with self.assertRaises(LookupError):
                self.service.get_metadata({'id': first})
            with self.assertRaises(ContentError) as error:
                self.service.native_action('ContentDirectory', 'Browse', {'ObjectID': first})
            self.assertEqual(error.exception.code, 701)
            self.assertEqual(self.calls, [])
            self.assertEqual(first, add(1))

    def test_native_favorite_add_duplicate_browse_delete_survives_restart(self):
        elements = '<DIDL-Lite><item><title>untrusted label</title><res>%s</res></item></DIDL-Lite>' % radio_uri('station:s1')
        added = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/0', 'Elements': elements})
        self.assertEqual(added['ObjectID'], 'R:0/0/station%3As1')
        self.assertEqual(RadioStore(self.path).favorites()[0]['id'], 'station:s1')
        with self.assertRaises(ContentError) as error:
            self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/0', 'Elements': elements})
        self.assertEqual(error.exception.code, 803)
        listing = self.service.native_action('ContentDirectory', 'Browse', {'ObjectID': 'R:0/0'})
        self.assertEqual(listing['NumberReturned'], '1')
        self.assertIn('audioBroadcast', listing['Result'])
        self.assertIn('Station One', listing['Result'])
        self.service.native_action('ContentDirectory', 'DestroyObject', {'ObjectID': added['ObjectID']})
        self.assertEqual(RadioStore(self.path).favorites(), [])
        self.assertGreater(int(self.service.event_values()['RadioFavoritesUpdateID']), 0)

    def test_native_episode_http_suffix_preserves_canonical_identity(self):
        self.assertEqual(canonical_id('x-sonos-http:episode%3At88.mp3?sid=254&flags=0'), 'episode:t88')
        self.assertEqual(canonical_id('x-sonos-http:t88.mp3?sid=254'), 'episode:t88')

    def test_favorite_accepts_advertised_track_uri_and_browses_saved_alias_offline(self):
        from radio_playback import radio_id
        uri = radio_uri('station:s1') + '?track=abc'
        for resource in (uri, 'x-cr100-radio:station%3As1?track=abc',
                         'x-sonosapi-stream:s1?sid=254', 'x-sonosapi-rtrecent:station%3As1?sid=254'):
            self.assertEqual(canonical_id(resource), 'station:s1')
            self.assertEqual(canonical_id(resource), radio_id(resource))
        self.assertFalse(is_radio_uri('x-sonosapi-stream:s1?sid=240&sid=254'))
        added = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/0',
            'Elements': '<item><res>%s</res></item>' % uri})
        identity = added['ObjectID']
        self.catalog.store.update_favorite('station:s1', title='My Jazz')
        args = dict(ObjectID=identity, BrowseFlag='BrowseMetadata')
        with patch.object(self.catalog, 'metadata', side_effect=AssertionError('unexpected profile lookup')):
            result = self.service.native_action('ContentDirectory', 'Browse', args)
        item = ET.fromstring(result['Result'])[0]
        self.assertEqual((item.get('id'), item.get('parentID')), (identity, 'R:0/0'))
        self.assertEqual(item.findtext('{*}title'), 'My Jazz')
        self.assertEqual(item.findtext('{*}res'), radio_uri('station:s1'))
        self.catalog.store.remove_favorite('station:s1')
        with self.assertRaises(ContentError) as missing:
            self.service.native_action('ContentDirectory', 'Browse', args)
        self.assertEqual(missing.exception.code, 701)

    def test_browse_metadata_retains_native_show_resource_and_parent(self):
        resource = 'x-sonosapi-show:F00080000p17%3afavorite'
        added = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/1',
            'Elements': '<item><res>%s</res></item>' % resource})
        self.catalog.store.update_favorite('show:p17', title='Favorite Show')
        for identity, parent in ((added['ObjectID'], 'R:0/1'), ('R:0/1', 'R:0'), ('R:0', '0')):
            result = self.service.native_action('ContentDirectory', 'Browse',
                                                dict(ObjectID=identity, BrowseFlag='BrowseMetadata'))
            node = ET.fromstring(result['Result'])[0]
            self.assertEqual((node.get('id'), node.get('parentID')), (identity, parent))
            if identity == added['ObjectID']:
                self.assertEqual(node.findtext('{*}title'), 'Favorite Show')
                self.assertEqual(node.findtext('{*}res'), resource)

    def test_favorite_removal_between_page_and_response_keeps_original_revision(self):
        self.catalog.favorite('station:s1')
        old = self.catalog.store.snapshot()['radio_favorites_update_id']
        browse = self.catalog.browse
        def remove_after_read(*args, **kwargs):
            page = browse(*args, **kwargs)
            self.catalog.remove_favorite('station:s1')
            return page
        args = dict(ObjectID='R:0/0')
        with patch.object(self.catalog, 'browse', side_effect=remove_after_read):
            page = self.service.native_action('ContentDirectory', 'Browse', args)
        self.assertEqual((page['NumberReturned'], page['UpdateID']), ('1', str(old)))
        current = self.service.native_action('ContentDirectory', 'Browse', args)
        self.assertEqual((current['NumberReturned'], current['UpdateID']), ('0', str(old + 1)))

    def test_recent_history_add_hide_and_clear_change_revisions_without_provider_requests(self):
        def snapshot():
            page = self.service.native_action('ContentDirectory', 'Browse', {'ObjectID': 'R:0/recent'})
            return page['NumberReturned'], page['UpdateID'], self.service.dispatch('getLastUpdate', {})
        snapshots = [snapshot()]
        self.catalog.store.record_history(dict(id='station:s1', kind='station', title='Jazz'))
        snapshots.append(snapshot())
        for enabled in (False, True):
            self.catalog.store.update_settings({'history': enabled})
            snapshots.append(snapshot())
        self.catalog.store.clear_history()
        snapshots.append(snapshot())
        self.assertEqual([row[0] for row in snapshots], ['0', '1', '0', '1', '0'])
        self.assertEqual(len({row[1] for row in snapshots}), 5)
        self.assertEqual(len({row[2] for row in snapshots}), 5)
        self.assertEqual(self.calls, [])

    def test_show_favorite_uses_original_native_show_resource(self):
        result = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/1',
            'Elements': '<DIDL-Lite><item><res>x-sonosapi-show:show:p17</res></item></DIDL-Lite>'})
        self.assertEqual(result['ObjectID'], 'R:0/1/show%3Ap17')
        self.assertIn('object.container.radioShow', result['Result'])

    def test_native_zip_wire_is_validated_resolved_and_durable(self):
        wire = r'F00080000z10001,New York\, NY'
        self.assertEqual(self.service.native_action('SystemProperties', 'SetString',
            {'VariableName': 'R_RadioLocation', 'StringValue': wire}), {})
        location = RadioStore(self.path).settings()['location']
        self.assertEqual(location['latlon'], '40.7484,-73.9967')
        self.assertEqual(location['zip'], '10001')
        self.assertEqual(self.service.native_action('SystemProperties', 'GetString',
            {'VariableName': 'R_RadioLocation'}), {'StringValue': wire})
        with self.assertRaises(ValueError): self.service._set_location_wire('bad,unescaped,location')
        self.assertEqual(RadioStore(self.path).settings()['location'], location)

    def test_browse_is_read_only_and_explicit_setting_operation_applies(self):
        choices = self.catalog.children('settings:quality')
        chosen = next(item for item in choices if item.metadata.get('value') == 'low')
        before = self.catalog.store.snapshot()
        self.service.get_metadata({'id': 'settings:quality'})
        self.assertEqual(self.catalog.store.snapshot(), before)
        choice = ET.fromstring(self.service.entry(chosen))
        self.assertEqual(choice.findtext('canAddToFavorites'), 'false')
        self.service.dispatch('createItem', {'favorite': chosen.id})
        self.assertEqual(self.catalog.store.settings()['quality'], 'low')
        self.assertEqual(self.catalog.store.favorites(), [])

    def test_explicit_native_settings_writer_is_validated_and_durable(self):
        chosen = next(item for item in self.catalog.children('settings:quality') if item.metadata.get('value') == 'low')
        encoded = 'F00080000' + quote(chosen.id, safe='')
        self.assertEqual(self.service.native_action('SystemProperties', 'SetString',
            {'VariableName': 'CR100_RadioAction', 'StringValue': encoded}), {})
        self.assertEqual(RadioStore(self.path).settings()['quality'], 'low')
        self.assertEqual(self.catalog.store.favorites(), [])
        with self.assertRaises(ValueError):
            self.service.native_action('SystemProperties', 'SetString',
                {'VariableName': 'CR100_RadioAction', 'StringValue': 'station:s1'})

    def test_stock_picker_root_retains_region_context(self):
        self.assertEqual(canonical_id('r0:browse'), 'r0')
        class Page:
            body = [dict(type='link', text='North America', guide_id='r100', URL='https://opml.radiotime.com/Browse.ashx?id=r100')]
        original = self.catalog.client.browse
        self.catalog.client.browse = lambda **kwargs: Page()
        try:
            root = ET.fromstring(self.service.get_metadata({'id': 'r0:browse'}))
            self.assertEqual(root.findtext('mediaCollection/id'), 'r100')
            self.assertEqual(root.findtext('mediaCollection/title'), 'North America')
        finally:
            self.catalog.client.browse = original

    def test_city_picker_shares_web_filters_for_parent_pivots_and_station_leaves(self):
        from test_radio_catalog import station, link
        from radiotime import RadioResponse
        rows = [dict(link('Back to state', id='r12'), key='parent'), link('Self', id='r34'),
                link('Popular', id='r34', filter='s'), link('More', id='r56', offset=20),
                link('Pivot', id='r78', pivot='name'), station(1)]
        response = RadioResponse({'title': 'Boston'}, rows)
        with patch.object(self.catalog.client, 'browse', return_value=response):
            self.assertTrue(self.catalog.location_page('r34')['selectable'])
            page = self.service.picker_page('r34')
            self.assertEqual([(item.id, item.title, item.kind) for item in page.items],
                             [('r34', 'Boston', 'location')])
            rows.extend([link('South', id='r44'), link('East', id='r33'), link('Duplicate', id='r44')])
            web = self.catalog.location_page('r34')
            self.assertFalse(web['selectable'])
            self.assertEqual([node.id for node in self.service.picker_page('r34').items],
                             [node['id'] for node in web['locations']])

    def test_city_picker_only_fetches_opened_region_and_saves_region_selection(self):
        result = ET.fromstring(self.service.get_metadata({'id': 'r102'}))
        collection = result.find('mediaCollection')
        self.assertEqual(collection.findtext('id'), 'r102')
        self.assertEqual(collection.findtext('canEnumerate'), 'false')
        self.assertEqual(collection.findtext('canPlay'), 'false')
        self.service._set_location_wire('F00080004r102,Boston')
        self.assertEqual(self.catalog.store.settings()['location']['region_id'], 'r102')
        self.assertIn('bridge-local,Boston', self.service.location_wire())
        self.assertEqual([path for path, _ in self.calls], ['/Browse.ashx'])

    def test_native_encoded_show_resource_retains_canonical_provider_identity(self):
        result = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/1',
            'Elements': '<DIDL-Lite><item><res>x-sonosapi-show:F00080004show%3ap17:browse</res></item></DIDL-Lite>'})
        self.assertEqual(result['ObjectID'], 'R:0/1/show%3Ap17')

    def test_show_favorite_browse_and_smapi_round_trip_avoid_unescaped_search_colon(self):
        from radio_catalog import RadioItem
        self.assertEqual(ET.fromstring(self.service.entry(RadioItem('show:p17', 'Fresh Air', 'show'))).findtext('id'), 'p17')
        self.service.store.add_favorite({'id': 'show:p17', 'kind': 'show', 'title': 'Fresh Air'})
        listing = self.service.native_action('ContentDirectory', 'Browse', {'ObjectID': 'R:0/1'})
        root = ET.fromstring(listing['Result'])
        container = root.find('{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}container')
        self.assertIsNotNone(container)
        res = container.findtext('{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}res')
        self.assertEqual(res, 'x-sonosapi-show:F00080000p17%3Afavorite')
        self.assertNotIn(':', res.removeprefix('x-sonosapi-show:F00080000'))
        for idx, show_id in enumerate(('p17:favorite', 'p17')):
            result = ET.fromstring(self.service.get_metadata({'id': show_id}))
            self.assertEqual(result.findtext('total'), '1')
            self.assertEqual(result.findtext('mediaMetadata/id'), 'station:s1')
            if idx == 0:
                self.assertTrue(any(query.get('id') == ['p17'] for _, query in self.calls), (show_id, self.calls))
        self.service.native_action('ContentDirectory', 'DestroyObject', {'ObjectID': 'R:0/1/show%3Ap17'})
        added = self.service.native_action('ContentDirectory', 'CreateObject', {'ContainerID': 'R:0/1',
            'Elements': '<DIDL-Lite><item><res>x-sonosapi-show:F00080000p17%3afavorite</res></item></DIDL-Lite>'})
        self.assertEqual(added['ObjectID'], 'R:0/1/show%3Ap17')
        self.assertIn('x-sonosapi-show:F00080000p17%3afavorite', added['Result'])

    def test_media_uri_stays_in_radio_playback_route_without_tuning_during_browse(self):
        value = self.service.dispatch('getMediaURI', {'id': 'station:s1'})
        self.assertIn('x-rincon-mp3radio://bridge-radio/station%3As1', value)
        self.assertFalse(any('Tune' in path for path, _ in self.calls))
        self.assertTrue(is_radio_uri('x-sonosapi-stream:station%3As1?sid=254&flags=32'))
        self.assertFalse(is_radio_uri('x-sonosapi-stream:s1?sid=240'))
        self.assertEqual(canonical_id('R:0/0/station%3As1'), 'station:s1')

    def test_real_namespaced_soap_round_trip_and_xml_escaping(self):
        self.service.start()
        document = ('<s:Envelope xmlns:s="%s"><s:Body><getMetadata xmlns="%s">'
                    '<id>root</id><index>0</index><count>1</count></getMetadata></s:Body></s:Envelope>') % (SOAP_NS, SMAPI_NS)
        connection = http.client.HTTPConnection('127.0.0.1', self.service.port, timeout=3)
        self.addCleanup(connection.close)
        connection.request('POST', '/smapi', document.encode(), {'Content-Type': 'text/xml'})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        result = ET.fromstring(response.read()).find('.//{%s}getMetadataResult' % SMAPI_NS)
        self.assertEqual(result.findtext('{%s}count' % SMAPI_NS), '1')
        self.assertEqual(result.findtext('{%s}total' % SMAPI_NS), '6')


if __name__ == '__main__': unittest.main()
