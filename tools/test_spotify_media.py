"""Offline consistency tests for Spotify collection expansion and occurrence plans."""
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from backends import BackendError
from bridge_queue import MAX_ENTRIES
from spotify_media import CollectionError, PAGE, SpotifySource
from spotify_ui_actions import SpotifyUIActions
from ui_events import UIEventError

IDENT = 'p' * 22
PLAYLIST = 'spotify:playlist:' + IDENT


def track(number, **fields):
    return {'id': '%022d' % number, 'name': 'Song %d' % number, 'type': 'track', **fields}


class Playlist:
    def __init__(self, size=51):
        self.rows = [{'item': track(n)} for n in range(1, size + 1)]
        self.snapshot = 'original'
        self.offsets = []
        self.on_page = None

    def get(self, path, params=None):
        if path == '/playlists/' + IDENT and params == {'fields': 'snapshot_id'}:
            return {'snapshot_id': self.snapshot}
        if path != '/playlists/%s/items' % IDENT or params.get('limit') != PAGE:
            raise AssertionError((path, params))
        offset = params['offset']
        self.offsets.append(offset)
        page = {'items': self.rows[offset:offset + PAGE], 'total': len(self.rows), 'offset': offset,
                'next': 'more' if offset + PAGE < len(self.rows) else None}
        if self.on_page:
            self.on_page(page)
        return page


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.client = Playlist()
        self.source = SpotifySource(self.client, None)

    def test_reordered_second_page_discards_first_revision_and_restarts_once(self):
        def move_last_to_front(page):
            if page['offset'] == 0 and self.client.snapshot == 'original':
                self.client.rows.insert(0, self.client.rows.pop())
                self.client.snapshot = 'reordered'
        self.client.on_page = move_last_to_front
        entries = self.source.expand(PLAYLIST)
        self.assertEqual([entry.title for entry in entries], ['Song 51'] + ['Song %d' % n for n in range(1, 51)])
        self.assertEqual(self.client.offsets, [0, 50, 0, 50])

    def test_changed_or_incomplete_playlist_preserves_the_playing_bridge_queue(self):
        from test_bridge_player import FakeConnect, FakeSpeaker, URL, service, track as queued
        connect = FakeConnect()
        playback = service(connect, urls={'room': URL}, source=self.source)
        self.addCleanup(playback.close)
        player = playback.player('room', FakeSpeaker())
        player.replace_entries([queued(88), queued(99)])
        original = player.queue, player.queue.snapshot(), list(connect.plays)
        for failure in ('empty tail', 'repeated change'):
            with self.subTest(failure=failure):
                self.client.offsets.clear()
                def change(page):
                    if page['offset'] == 50:
                        if failure == 'empty tail':
                            page['items'] = []
                        else:
                            self.client.snapshot += '!'
                self.client.on_page = change
                with self.assertRaises(CollectionError):
                    player.replace(PLAYLIST, 'playlist')
                self.assertEqual(self.client.offsets, [0, 50, 0, 50])
                self.assertEqual((player.queue, player.queue.snapshot(), connect.plays), original)
                self.assertTrue(player.active)

    def test_wrong_offsets_totals_snapshot_or_page_size_never_return_a_prefix(self):
        for corrupt in ({'total': 52}, {'offset': 49}, {'offset': True}, {'items': [None, None]},
                        {'snapshot_id': 'other'}, {'next': 'unexpected'}, {'limit': 0},
                        {'limit': True}, {'limit': PAGE + 1}):
            with self.subTest(corrupt=corrupt):
                self.client.offsets.clear()
                self.client.on_page = lambda page: page.update(corrupt) if page['offset'] else None
                with self.assertRaises(CollectionError):
                    self.source.expand(PLAYLIST)
                self.assertEqual(self.client.offsets, [0, 50, 0, 50])

    def test_snapshot_required_and_unavailable_metadata_never_enters_page_loop(self):
        for snapshot in (None, '', '  ', 'a' * 257, 3):
            with self.subTest(snapshot=snapshot):
                self.client.snapshot = snapshot
                with self.assertRaisesRegex(CollectionError, 'verify'):
                    self.source.expand(PLAYLIST)
        self.assertEqual(self.client.offsets, [])

    def test_provider_failure_is_not_retried_as_playlist_churn(self):
        def unavailable(page):
            if page['offset']:
                raise OSError('provider unavailable')
        self.client.on_page = unavailable
        with self.assertRaisesRegex(BackendError, 'could not load'):
            self.source.expand(PLAYLIST)
        self.assertEqual(self.client.offsets, [0, 50])

    def test_total_is_bounded_by_raw_slots_before_filtering(self):
        self.client.rows = [{'item': None}] * (MAX_ENTRIES + 1)
        with self.assertRaisesRegex(CollectionError, '1,000'):
            self.source.expand(PLAYLIST)
        self.assertEqual(self.client.offsets, [0])
        self.client.rows = [{'item': track(1)}] * MAX_ENTRIES
        self.assertEqual(len(self.source.expand(PLAYLIST)), MAX_ENTRIES)
        self.assertEqual(self.client.offsets[1:], list(range(0, MAX_ENTRIES, PAGE)))

    def test_unavailable_rows_still_count_toward_offsets_and_duplicates_remain(self):
        self.client.rows[:4] = [{'item': None}, {'item': track(2, is_playable=False)},
                                {'item': track(3, is_local=True)}, {'item': track(4, type='episode')}]
        self.client.rows[-1] = {'track': track(50)}
        entries = self.source.expand(PLAYLIST)
        self.assertEqual(self.client.offsets, [0, 50])
        self.assertEqual([e.title for e in entries], ['Song %d' % n for n in range(5, 51)] + ['Song 50'])
        self.client.rows = [{'item': None}]
        with self.assertRaisesRegex(BackendError, 'no playable tracks'):
            self.source.expand(PLAYLIST)

    def test_embedded_album_page_can_be_shorter_but_must_still_finish(self):
        first = {'name': 'Album', 'tracks': {'items': [track(1)], 'limit': 1, 'total': 2}}
        for tail in ([], [track(2)]):
            with self.subTest(tail=tail):
                client = Mock()
                client.get.side_effect = [first, {'items': tail, 'total': 2, 'offset': 1}]
                source = SpotifySource(client, None)
                if tail:
                    entries = source.expand('spotify:album:' + IDENT)
                    self.assertEqual([(e.title, e.album) for e in entries], [('Song 1', 'Album'), ('Song 2', 'Album')])
                else:
                    with self.assertRaises(CollectionError):
                        source.expand('spotify:album:' + IDENT)
                client.get.assert_called_with('/albums/%s/tracks' % IDENT, {'offset': 1, 'limit': PAGE})

    def test_controller_plan_rejects_incomplete_or_changed_display_without_rebasing(self):
        context = SimpleNamespace(controller_ip='127.0.0.1')
        service = SimpleNamespace(request=SimpleNamespace(address=context.controller_ip), client=self.client,
            menu_settings=None, controller_resolver=None, catalog_version=1, sync_grant=lambda: None,
            _check_scope=lambda: None, _scope=nullcontext, request_context=nullcontext,
            _node=lambda item, _: {'id': 'spotify:track:' + item['id'], 'canPlay': True})
        ui = SpotifyUIActions(service)
        song = 'spotify:track:' + track(1)['id']
        ui.record(PLAYLIST, 0, 51, [{'id': song}], snapshot='original')
        params = {'parent': PLAYLIST, 'track': song, 'index': '0'}
        for failure in ('empty tail', 'new revision', 'unavailable'):
            with self.subTest(failure=failure):
                self.client.offsets.clear()
                self.client.snapshot = 'original'
                def change(page):
                    if page['offset'] == 50:
                        if failure == 'empty tail':
                            page['items'] = []
                        elif failure == 'new revision':
                            self.client.snapshot = 'updated'
                        else:
                            page['items'] = [{'item': None}]
                self.client.on_page = change
                with self.assertRaises(UIEventError) as error:
                    ui.plan(context, params)
                self.assertEqual(error.exception.code, 'unavailable_track' if failure == 'unavailable' else 'collection_changed')
                self.assertEqual(self.client.offsets, [0, 50])
