import concurrent.futures
import json
import multiprocessing
from pathlib import Path
import tempfile
import unittest

from radio_store import RadioStore


def station(number=1):
    return dict(id='station:s%d' % number, title='Station %d' % number, kind='station',
                metadata={'guide_id': 's%d' % number})


def _process_writes(path, offset):
    store = RadioStore(path)
    for number in range(offset, offset + 5):
        store.add_favorite(station(number))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'radio.json'

    def test_full_favorites_rejects_both_additions_without_committing(self):
        events = []
        store = RadioStore(self.path, on_change=events.append)
        before = store.import_data(dict(version=1, favorites=[station(i) for i in range(10000)]))
        saved = self.path.read_bytes()
        events.clear()
        for add in (lambda: store.add_favorite(station(10000)),
                    lambda: store.add_custom('Extra', 'https://example.org/live.mp3')):
            with self.assertRaisesRegex(ValueError, 'favorites must be a bounded list'):
                add()
            self.assertEqual(store._state, before)
            self.assertEqual(self.path.read_bytes(), saved)
            self.assertEqual(RadioStore(self.path).snapshot(), before)
            self.assertEqual(events, [])

    def test_restart_and_cross_instance_read(self):
        one, two = RadioStore(self.path), RadioStore(self.path)
        one.add_favorite(station())
        two.add_favorite(station(2))
        self.assertEqual([row['id'] for row in one.favorites()], ['station:s1', 'station:s2'])
        self.assertEqual(len(RadioStore(self.path).favorites()), 2)

    def test_concurrent_instances_do_not_lose_updates(self):
        stores = [RadioStore(self.path) for _ in range(6)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda i: stores[i % len(stores)].add_favorite(station(i)), range(30)))
        self.assertEqual(len(RadioStore(self.path).favorites()), 30)
        self.assertEqual(RadioStore(self.path).snapshot()['radio_favorites_update_id'], 30)

    def test_separate_web_and_player_process_writes_do_not_lose_updates(self):
        context = multiprocessing.get_context('spawn')
        processes = [context.Process(target=_process_writes, args=(str(self.path), number * 5)) for number in range(4)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(len(RadioStore(self.path).favorites()), 20)

    def test_favorite_types_duplicates_reorder_and_local_rename(self):
        store = RadioStore(self.path)
        store.add_favorite(station())
        store.add_favorite(station())
        store.add_favorite(dict(id='show:p17', kind='show', title='Fresh Air'))
        self.assertEqual(len(store.favorites()), 2)
        self.assertEqual(store.snapshot()['radio_favorites_update_id'], 2)
        store.update_favorite('station:s1', title='My Station', index=1)
        self.assertEqual(store.favorites()[1]['title'], 'My Station')
        self.assertEqual(len(store.favorites('shows')), 1)
        with self.assertRaises(ValueError):
            store.reorder_favorites(['station:s1', 'station:s1'])

    def test_custom_creation_update_delete_is_atomic_with_favorite(self):
        store = RadioStore(self.path)
        item = store.add_custom('Custom', 'https://station.test/live.mp3', logo='https://station.test/logo.jpg')
        self.assertEqual(store.favorites('stations')[0]['id'], item['id'])
        store.update_custom(item['id'], {'url': 'https://station.test/new.mp3', 'name': 'New Name'})
        self.assertEqual(store.custom(item['id'])['title'], 'New Name')
        self.assertEqual(store.favorites()[0]['url'], 'https://station.test/new.mp3')
        store.delete_custom(item['id'])
        self.assertEqual(store.favorites(), [])
        self.assertEqual(store.custom_stations(), [])

    def test_custom_station_edits_keep_alias_history_and_current_playback_across_restart(self):
        from radio_catalog import RadioCatalog
        store = RadioStore(self.path, clock=lambda: 123)
        item = store.add_custom('Jazz', 'https://station.test/old.mp3')
        store.update_favorite(item['id'], title='Breakfast')
        store.record_history(item)
        url = 'https://station.test/new.mp3'
        store.update_custom(item['id'], {'url': url})
        self.assertEqual(store.favorites()[0]['title'], 'Breakfast')
        store.update_custom(item['id'], {'name': 'New Jazz'})
        self.assertEqual(self.path.read_text().count(url), 1)
        for source in (store, RadioStore(self.path)):
            self.assertEqual((source.favorites()[0]['title'], source.favorites()[0]['url']), ('Breakfast', url))
            recent = source.history()[0]
            self.assertEqual((recent['title'], recent['url'], recent['played_at']), ('New Jazz', url, 123))
            catalog = RadioCatalog(store=source)
            self.assertEqual(catalog.browse('favorites:stations').items[0].title, 'Breakfast')
            self.assertEqual(catalog.browse('recent').items[0].title, 'New Jazz')
            self.assertEqual(catalog.resolve(item['id'])[0].url, url)
        legacy = store.export_data()
        legacy['history'][0]['url'] = legacy['favorites'][0]['url'] = 'https://station.test/stale.mp3'
        self.path.write_text(json.dumps(legacy))
        restarted = RadioStore(self.path)
        self.assertEqual(restarted.favorites()[0]['url'], url)
        self.assertEqual(restarted.history()[0]['url'], url)

    def test_invalid_import_types_leave_saved_rows_browsable_on_repeated_reads(self):
        from radio_catalog import RadioCatalog
        store = RadioStore(self.path)
        store.add_favorite(station())
        catalog = RadioCatalog(store=store)
        original = self.path.read_bytes()
        for merge in (True, False):
            for key, invalid in [('metadata', 'bad'), ('metadata', {'playing_image': []}),
                                 ('metadata', {'current_song': {}}), ('metadata', {'host': 1}),
                                 ('metadata', {'unavailable': 'false'}), ('kind', []),
                                 ('duration', 'unknown'),
                                 ('duration', True), ('artist', ['bad']), ('image', 1), ('url', {})]:
                with self.subTest(key=key, invalid=invalid, merge=merge):
                    item = dict(station(2), **{key: invalid})
                    with self.assertRaises(ValueError):
                        store.import_data({'version': 1, 'favorites': [item]}, merge=merge)
                    self.assertEqual(self.path.read_bytes(), original)
                    for _ in range(2):
                        self.assertEqual([row.id for row in catalog.browse('favorites:stations')], ['station:s1'])

    def test_history_revisions_do_not_evict_provider_cache(self):
        from radiotime import RadioTimeClient
        from radio_catalog import RadioCatalog
        calls = []
        def fetch(url, **kwargs):
            calls.append(url)
            return {'body': []}
        store = RadioStore(self.path)
        catalog = RadioCatalog(RadioTimeClient(fetch, min_request_interval=0), store)
        catalog.children('music')
        other = RadioStore(self.path)
        other.record_history(station())
        other.set_bookmark('episode:t1', 12, 30)
        other.add_search('Jazz')
        catalog.children('music')
        self.assertEqual(len(calls), 1)
        other.refresh()
        catalog.children('music')
        self.assertEqual(len(calls), 2)

    def test_invalid_settings_and_import_leave_existing_file_untouched(self):
        store = RadioStore(self.path)
        store.add_favorite(station())
        original = self.path.read_bytes()
        for data in ({'automatic_reconnect': 'false'}, {'unknown': True}, {'location': {'latlon': '91,0'}},
                     {'location': {'region_id': 'r1', '_native_wire': []}}):
            with self.assertRaises(ValueError):
                store.update_settings(data)
        invalid = store.export_data()
        invalid['favorites'].append(dict(id='bogus', title='Invalid', kind='station'))
        with self.assertRaises(ValueError):
            store.import_data(invalid)
        self.assertEqual(self.path.read_bytes(), original)

    def test_corrupt_persisted_state_is_not_overwritten(self):
        self.path.write_text('{bad json')
        with self.assertRaises(ValueError):
            RadioStore(self.path)
        self.assertEqual(self.path.read_text(), '{bad json')

    def test_history_off_bounds_searches_and_bookmarks(self):
        store = RadioStore()
        for i in range(35):
            store.add_history(station(i))
            store.add_search('query%d' % i)
        self.assertEqual(len(store.history()), 30)
        self.assertEqual(len(store.searches()), 10)
        store.update_settings({'history': False})
        store.add_history(station(99))
        store.add_search('hidden query')
        self.assertEqual(store.history(), [])
        self.assertEqual(store.searches(), [])
        store.set_bookmark('episode:t1', 30, 100)
        self.assertEqual(store.bookmark('episode:t1')['position'], 30)
        with self.assertRaises(ValueError):
            store.set_bookmark('station:s1', 3)
        with self.assertRaises(ValueError):
            store.set_bookmark('episode:t1', 300, 100)
        store.update_settings({'episode_resume': False})
        self.assertIsNone(store.bookmark('episode:t1'))

    def test_export_import_reset_and_refresh_preserve_saved_data(self):
        store = RadioStore(self.path)
        store.add_favorite(station())
        store.set_location({'label': 'Boston', 'latlon': '42.36,-71.06'})
        exported = store.export_data()
        other = RadioStore()
        other.import_data(exported)
        other.reset_settings()
        self.assertEqual(other.favorites()[0]['id'], 'station:s1')
        before = store.snapshot()
        store.refresh()
        after = RadioStore(self.path).snapshot()
        self.assertEqual(after['revision'], before['revision'] + 1)
        self.assertEqual(after['radio_directory_update_id'], before['radio_directory_update_id'] + 1)
        self.assertEqual(after['settings'], before['settings'])

    def test_failed_persistence_does_not_commit_memory(self):
        store = RadioStore()
        def fail(state):
            raise OSError('disk full')
        store._persist = fail
        with self.assertRaises(OSError):
            store.add_favorite(station())
        self.assertEqual(store.favorites(), [])

    def test_merge_import_applies_explicit_preferences_without_losing_sources(self):
        store = RadioStore(self.path)
        store.add_favorite(station(1))
        store.update_settings({'quality': 'low', 'history': False})
        store.import_data({'version': 1, 'settings': {'quality': 'best'}, 'favorites': [station(2)]}, merge=True)
        restarted = RadioStore(self.path)
        self.assertEqual({row['id'] for row in restarted.favorites()}, {'station:s1', 'station:s2'})
        self.assertEqual(restarted.settings()['quality'], 'best')
        self.assertFalse(restarted.settings()['history'])
        restarted.import_data({'version': 1, 'favorites': [station(3)]}, merge=True)
        self.assertEqual(restarted.settings()['quality'], 'best')
        self.assertFalse(restarted.settings()['history'])


if __name__ == '__main__':
    unittest.main()
