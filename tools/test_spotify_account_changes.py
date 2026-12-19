"""Offline account transitions across setup, player, and on-disk folder readers."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from unittest.mock import patch

import spotify_client
import spotify_folders
from spotify_service import CatalogueError, SpotifyService
import test_spotify_folders as folders
import test_spotify_service as catalog
from test_webui_spotify_menu import MenuFixture
import webui


class LoginChanges(MenuFixture):
    def setUp(self):
        super().setUp()
        self.bridge.profile_fetch = lambda *args: {'name': 'Original account'}
        self.path = self.directory / 'spotify-token.json'
        self.client = spotify_client.SpotifyClient('a' * 32, self.path, log=self.logs.append)

    def begin(self):
        self.bridge.spotify_begin()
        return '?code=approved&state=' + self.bridge.spotify_pending['state']

    def test_pending_login_cannot_restore_signout_or_follow_destination(self):
        callback = self.begin()
        self.bridge.spotify_sign_out()
        with self.assertRaises(webui.ApiError):
            self.bridge.spotify_finish(callback)
        callback = self.begin()
        self.bridge.save_spotify({'client_id': 'b' * 32})
        self.bridge.save_spotify({'client_id': 'a' * 32})
        with self.assertRaises(webui.ApiError):
            self.bridge.spotify_finish(callback)
        callback = self.begin()
        config = self.saved()
        config['spotify_music_service']['token_file'] = 'moved.json'
        self.config.write_text(json.dumps(config))
        with self.assertRaises(webui.ApiError):
            self.bridge.spotify_finish(callback)
        self.assertFalse((self.directory / 'moved.json').exists())
        self.assertFalse(self.exchanges)

    def test_only_one_simultaneous_finish_can_exchange(self):
        callback = self.begin()
        barrier = threading.Barrier(2)
        def complete():
            barrier.wait(timeout=3)
            try:
                self.bridge.spotify_finish(callback)
                return True
            except webui.ApiError:
                return False
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(complete) for _ in range(2)]
            self.assertCountEqual([result.result(timeout=5) for result in results], [True, False])
        self.assertEqual(len(self.exchanges), 1)
        self.assertTrue(self.bridge.spotify()['authorized'])

    def test_exchange_in_flight_cannot_overwrite_signout_or_client_change(self):
        for action in ('signout', 'client', 'destination', 'new login'):
            with self.subTest(action=action), ThreadPoolExecutor(1) as pool:
                self.bridge.save_spotify({'client_id': 'a' * 32})
                callback = self.begin()
                started, resume = threading.Event(), threading.Event()
                def delayed(*args):
                    self.exchange(*args)
                    started.set()
                    self.assertTrue(resume.wait(5))
                self.bridge.token_exchange = delayed
                future = pool.submit(self.bridge.spotify_finish, callback)
                self.assertTrue(started.wait(3))
                try:
                    if action == 'signout':
                        self.bridge.spotify_sign_out()
                    elif action == 'client':
                        self.bridge.save_spotify({'client_id': 'b' * 32})
                    elif action == 'destination':
                        self.bridge.update_config(lambda config: config['spotify_music_service'].update(token_file='other.json'))
                    else:
                        self.begin()
                finally:
                    resume.set()
                with self.assertRaises(webui.ApiError):
                    future.result(timeout=3)
                self.assertFalse(self.bridge.spotify()['authorized'])
                self.assertIsNone(self.bridge.spotify()['account'])
                self.assertIsNone(self.client.grant_id())

    def test_catalog_contexts_and_profile_follow_primary_grant_across_processes(self):
        self.bridge.spotify_finish(self.begin())
        service = SpotifyService('127.0.0.1', 0, self.client, log=self.logs.append)
        self.addCleanup(service.close)
        playlist = catalog.item('playlist', catalog.PLAYLIST, 'Private playlist')
        args = {'id': 'library:playlists'}
        entry = {'id': 'list', 'kind': 'builtin', 'target': 'playlists'}
        with patch.object(self.client, 'get', return_value={'items': [playlist], 'total': 1}):
            self.assertIn('Private playlist', service.get_metadata(args))
        service._issue(entry, playlist['uri'])
        service.ui_actions.contexts['old'] = {}
        service.search_snapshots['old'] = ()
        old = service.dispatch('getLastUpdate', {})
        self.assertTrue(service.image_sources)
        self.assertTrue(service._was_issued(entry, playlist['uri']))
        self.bridge.spotify_sign_out()
        with self.assertRaises(spotify_client.SpotifyError):
            service.get_metadata(args)
        self.assertNotEqual(old, service.dispatch('getLastUpdate', {}))
        self.assertFalse(service._was_issued(entry, playlist['uri']))
        self.assertNotIn(playlist['uri'], service.nodes)
        self.assertFalse(service.ui_actions.contexts or service.search_snapshots or service.image_sources)
        self.bridge.spotify_finish(self.begin())
        self.assertEqual(self.bridge.spotify()['account']['name'], 'Original account')
        with patch.object(self.client, 'get', return_value={'items': [playlist], 'total': 1}):
            self.assertIn('Private playlist', service.get_metadata(args))
        spotify_client.save_token_response(self.path, 'a' * 32, {
            'access_token': 'different', 'refresh_token': 'other', 'expires_in': 3600})
        self.assertIsNone(self.bridge.spotify()['account'])
        with patch.object(self.client, 'get', side_effect=spotify_client.SpotifyError(503, 'offline')):
            with self.assertRaises(spotify_client.SpotifyError):
                service.get_metadata(args)

    def test_inflight_catalog_response_is_discarded_on_signout(self):
        self.bridge.spotify_finish(self.begin())
        service = SpotifyService('127.0.0.1', 0, self.client, log=self.logs.append)
        self.addCleanup(service.close)
        def delayed(*args, **kwargs):
            self.bridge.spotify_sign_out()
            service.dispatch('getLastUpdate', {})
            return {'items': [], 'total': 0}
        with patch.object(self.client, 'get', side_effect=delayed):
            with self.assertRaises(CatalogueError):
                service.get_metadata({'id': 'library:playlists'})
        self.assertFalse(service.cache)

    def test_folder_cache_across_signout_failed_refresh_and_rotation(self):
        self.bridge.spotify_finish(self.begin())
        folder_token = self.directory / 'spotify-folders-token.json'
        spotify_client.save_token_response(folder_token, spotify_folders.FOLDER_CLIENT_ID,
            {'access_token': 'stream', 'refresh_token': 'grant', 'expires_in': 3600})
        def reader():
            return spotify_folders.SpotifyFolderLibrary(folder_token, self.directory / 'cache.json',
                                                        self.client, log=self.logs.append)
        player = reader()
        with patch.object(self.client, 'get', return_value={'id': 'original'}), \
                patch.object(spotify_folders, '_json_request', return_value=folders.page()):
            tree = player.refresh()
        other = reader()
        self.assertTrue(tree)
        previous = spotify_client.read_token_file(self.path, 'a' * 32)
        spotify_client.save_token_response(self.path, 'a' * 32, {
            'access_token': 'rotated', 'refresh_token': 'new', 'expires_in': 3600}, previous)
        self.assertEqual(other.get_tree(), tree)
        self.bridge.spotify_sign_out()
        self.assertEqual(other.get_tree(), [])
        self.assertEqual(reader().revision, '')
        self.bridge.spotify_finish(self.begin())
        self.assertEqual(player.get_tree(), [])
        with patch.object(self.bridge, 'spotify_resources', return_value=(self.client, other)), \
                patch.object(self.client, 'get', side_effect=spotify_client.SpotifyError(503, 'offline')):
            self.assertEqual(self.bridge.spotify_folders_refresh()['folders'], [])
            self.assertEqual(self.bridge.spotify_library()['folders'], [])
            self.assertEqual(self.bridge.spotify_folder_snapshot()['folders'], [])
        self.assertEqual(reader().get_tree(), [])
        self.assertEqual(player.get_tree(), [])
