import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backends import BackendError
from content import ContentError, ContentSource
from provider_playback import check_writes
from room_capabilities import RoomBinding
from spotify_up_next import SpotifyUpNext


DEVICE = 'a' * 40
BASE = 'http://192.168.1.20:1400'


def track(index, provider='context'):
    return SimpleNamespace(uri='spotify:track:%022d' % index, uid=str(index), provider=provider,
                           metadata={'title': 'Track %d' % index})


class SpotifyUpNextTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.up_next = SpotifyUpNext(self.client, Mock())
        self.up_next.connect = Mock()
        self.state = SimpleNamespace(track=track(0), next_tracks=[track(1, 'queue'), track(2)],
                                     prev_tracks=[], queue_revision='r1', session_id='session',
                                     playback_id='playback', context_uri='playlist')
        self.cluster = SimpleNamespace(active_device_id=DEVICE, player_state=self.state)
        self.up_next.connect.queue_state.return_value = self.cluster
        self.up_next.connect.receiver_info.return_value = {'deviceID': DEVICE}
        self.room = Mock()
        self.room.key = 'room'
        self.room.group_members.return_value = ['room']
        self.room.backend.binding.return_value = RoomBinding('sonos', native_id='uuid', native_url=BASE)
        self.room.avt = {'AVTransportURI': 'x-sonos-vli:session'}
        self.room.track_reference.return_value = 'ref'
        self.room.queue_version.return_value = 17
        self.room.content = ContentSource()
        media = patch('spotify_up_next.soap', return_value={'CurrentURI': 'x-sonos-vli:session'})
        media.start()
        self.addCleanup(media.stop)
        self.addCleanup(self.up_next.close)
        self.up_next.thread = Mock()

    def browse(self):
        return self.up_next.browse(self.room, 'controller', 'udn', 'Q:0', 'BrowseDirectChildren', 0, 10)

    def test_projects_current_and_upcoming_songs_for_an_app_session(self):
        didl, returned, total = self.browse()
        self.assertEqual((returned, total), (3, 3))
        self.assertIn('id="Q:0/2"', didl)
        self.assertIn('Track 1', didl)
        self.assertNotIn('CR100QueueSource', didl)

    def test_first_verified_count_is_published_once_for_each_group_member(self):
        self.room.group_members.return_value = ['room', 'member']
        self.assertIsNone(self.up_next.count(self.room))
        self.browse()
        self.assertEqual(self.up_next.count(self.room), 3)
        self.assertEqual([c.args[0] for c in self.room.backend.changed.call_args_list], ['room', 'member'])
        self.room.backend.changed.reset_mock()
        self.browse()
        self.room.backend.changed.assert_not_called()
        self.up_next.snapshots.clear()
        self.state.next_tracks.append(track(3))
        self.state.queue_revision = 'r2'
        self.browse()
        self.assertEqual(self.up_next.count(self.room), 4)
        self.assertEqual([c.args[0] for c in self.room.backend.changed.call_args_list], ['room', 'member'])

    def test_queue_container_metadata_identifies_spotify(self):
        didl, returned, total = self.up_next.browse(
            self.room, 'controller', 'udn', 'Q:0', 'BrowseMetadata', 0, 0)
        self.assertEqual((returned, total), (1, 1))
        marker = ET.fromstring(didl).find('.//{urn:schemas-rinconnetworks-com:metadata-1-0/}CR100QueueSource')
        self.assertEqual(marker.get('val'), 'spotify')

    def test_ha_sonos_also_uses_the_verified_local_receiver(self):
        self.room.avt = None
        self.room.attributes = {'media_content_id': 'x-sonos-vli:spotify'}
        self.assertEqual(self.browse()[1:], (3, 3))

    def test_unrelated_account_does_not_expose_or_edit_its_queue(self):
        self.cluster.active_device_id = 'b' * 40
        with self.assertRaisesRegex(BackendError, 'authorized Spotify account'):
            self.up_next.add(self.room, track(4).uri, False)
        self.up_next.connect.queue_command.assert_not_called()

    def test_changes_from_the_app_require_reopening_before_editing(self):
        self.browse()
        self.state.queue_revision = 'r2'
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveTrackFromQueue',
                                {'ObjectID': 'Q:0/2'})
        self.up_next.connect.queue_command.assert_not_called()

    def action(self, action, **args):
        return self.up_next.action(self.room, 'controller', 'AVTransport', action, args)

    def page(self, start, count, controller='controller'):
        return self.up_next.browse(self.room, controller, 'udn', 'Q:0', 'BrowseDirectChildren',
                                   start, count, with_update=True)

    def test_partial_refresh_does_not_authorize_unseen_rows_or_another_controllers_page(self):
        self.state.next_tracks.insert(1, track(3, 'queue'))
        self.browse()
        self.state.next_tracks[0] = track(9, 'queue')
        self.state.queue_revision = 'r2'
        self.room.queue_version.return_value = 18
        self.assertEqual(self.page(0, 1)[1:], (1, 4, 18))
        self.page(0, 4, 'other-controller')
        with patch.object(self.up_next, '_set_queue') as write:
            for action, args in (
                    ('RemoveTrackFromQueue', {'ObjectID': 'Q:0/2'}),
                    ('Seek', {'Unit': 'TRACK_NR', 'Target': '2'}),
                    ('ReorderTracksInQueue', {'StartingIndex': '3', 'NumberOfTracks': '1', 'InsertBefore': '2'}),
                    ('RemoveAllTracksFromQueue', {})):
                for update in ('0', '17', '18'):
                    with self.subTest(action=action, update=update), self.assertRaisesRegex(BackendError, 'Reopen'):
                        self.action(action, UpdateID=update, **args)
            write.assert_not_called()
        self.up_next.connect.queue_command.assert_not_called()

    def test_explicit_update_must_match_even_when_the_row_was_refreshed(self):
        self.state.next_tracks.insert(1, track(3, 'queue'))
        self.assertEqual(self.page(0, 10)[-1], 17)
        with patch.object(self.up_next, '_set_queue') as write:
            for action, args in (
                    ('RemoveTrackFromQueue', {'ObjectID': 'Q:0/2'}),
                    ('Seek', {'Unit': 'TRACK_NR', 'Target': '2'}),
                    ('ReorderTracksInQueue', {'StartingIndex': '3', 'NumberOfTracks': '1', 'InsertBefore': '2'})):
                with self.subTest(action=action), self.assertRaisesRegex(BackendError, 'Reopen'):
                    self.action(action, UpdateID='16', **args)
            self.room.queue_version.return_value = 18
            with self.assertRaisesRegex(BackendError, 'Reopen'):
                self.action('RemoveTrackFromQueue', ObjectID='Q:0/2', UpdateID='18')
            write.assert_not_called()
        self.up_next.connect.queue_command.assert_not_called()

    def test_unidentified_callers_cannot_share_an_observed_queue(self):
        self.page(0, 3, controller=None)
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.up_next.action(self.room, None, 'AVTransport', 'RemoveTrackFromQueue',
                                {'ObjectID': 'Q:0/2', 'UpdateID': '17'})
        self.up_next.connect.queue_command.assert_not_called()

    def test_reorder_requires_the_destination_and_preserves_hidden_delimiters(self):
        delimiter = track(7, 'queue')
        delimiter.uri = 'spotify:delimiter'
        first, second, context = self.state.next_tracks[0], track(3, 'queue'), self.state.next_tracks[1]
        self.state.next_tracks = [first, delimiter, second, context]
        self.page(0, 1)
        self.page(2, 1)
        args = dict(StartingIndex='3', NumberOfTracks='1', InsertBefore='2', UpdateID='17')
        with patch.object(self.up_next, '_set_queue') as write:
            with self.assertRaisesRegex(BackendError, 'Reopen'):
                self.action('ReorderTracksInQueue', **args)
            write.assert_not_called()
            self.page(1, 1)
            self.action('ReorderTracksInQueue', **args)
            write.assert_called_once_with(DEVICE, self.state, [second, delimiter, first, context])
            self.action('RemoveAllTracksFromQueue', UpdateID='17')
            self.assertEqual(write.call_args.args[-1], [delimiter, context])

    def test_invalid_indices_and_an_unversioned_play_next_cannot_mutate_a_queue(self):
        self.browse()
        for target in ('0', '-1', ' 2', '4294967296', None):
            with self.subTest(target=target), self.assertRaises(BackendError):
                self.action('Seek', Unit='TRACK_NR', Target=target)
        with self.assertRaises(BackendError):
            self.action('ReorderTracksInQueue', StartingIndex='2', NumberOfTracks='1')
        self.state.queue_revision = ''
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.up_next.add(self.room, track(4).uri, True)
        self.up_next.connect.queue_command.assert_not_called()

    def test_receiver_and_occurrence_are_checked_after_connect_command_preparation(self):
        self.browse()
        writes = []
        def dispatch(receiver, endpoint, **payload):
            if endpoint == 'skip_next':
                self.state.next_tracks[0] = track(9, 'queue')
                self.state.queue_revision = 'r2'
            else:
                self.room.backend.binding.return_value = RoomBinding('sonos', native_id='other', native_url=BASE)
            check_writes()
            writes.append(endpoint)
        self.up_next.connect.queue_command.side_effect = dispatch
        with patch('spotify_up_next._encode_track', side_effect=vars):
            with self.assertRaisesRegex(BackendError, 'Reopen'):
                self.action('Seek', Unit='TRACK_NR', Target='2')
            self.browse()
            with self.assertRaisesRegex(BackendError, 'Reopen'):
                self.action('RemoveTrackFromQueue', ObjectID='Q:0/2')
        self.assertEqual(writes, [])
        self.room.queue_edited.assert_not_called()

    def test_seek_uses_the_observed_occurrence_and_cannot_guess_between_duplicates(self):
        other = track(1, 'queue')
        self.state.next_tracks.insert(1, other)
        self.browse()
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.action('Seek', Unit='TRACK_NR', Target='3')
        other.uid = 'second-occurrence'
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.action('Seek', Unit='TRACK_NR', Target='3')
        self.up_next.connect.queue_command.assert_not_called()
        self.up_next.browse(self.room, 'controller', 'udn', 'Q:0/3', 'BrowseMetadata', 0, 0)
        with patch('spotify_up_next._encode_track', side_effect=vars):
            self.action('Seek', Unit='TRACK_NR', Target='3', UpdateID='17')
        self.up_next.connect.queue_command.assert_called_once_with(DEVICE, 'skip_next', track=vars(other))

    def test_identical_rows_on_a_new_receiver_or_without_a_queue_revision_are_stale(self):
        self.browse()
        self.room.backend.binding.return_value = RoomBinding('sonos', native_id='other', native_url=BASE)
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.action('RemoveTrackFromQueue', ObjectID='Q:0/2')
        self.state.queue_revision = ''
        self.browse()
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.action('RemoveTrackFromQueue', ObjectID='Q:0/2')
        self.up_next.connect.queue_command.assert_not_called()

    def test_cross_revision_continuation_must_restart_at_the_first_page(self):
        self.page(0, 1)
        self.state.track.uid = 'a-different-current-occurrence'
        with self.assertRaisesRegex(ContentError, 'Reopen'):
            self.page(1, 1)
        self.page(0, 1)
        self.assertEqual(self.page(1, 1)[1:], (1, 3, 17))
        with patch('spotify_up_next._encode_track', side_effect=vars):
            self.action('RemoveTrackFromQueue', ObjectID='Q:0/2', UpdateID='17')
        self.up_next.connect.queue_command.assert_called_once_with(
            DEVICE, 'set_queue', next_tracks=[vars(self.state.next_tracks[1])], prev_tracks=[], queue_revision='r1')

    def test_removing_an_occurrence_preserves_the_context_even_for_duplicate_uris(self):
        self.state.next_tracks.insert(1, track(1, 'queue'))
        self.browse()
        with patch.object(self.up_next, '_set_queue') as write:
            self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveTrackFromQueue',
                                {'ObjectID': 'Q:0/2'})
        remaining = write.call_args.args[-1]
        self.assertIs(remaining[0], self.state.next_tracks[1])
        self.assertIs(remaining[1], self.state.next_tracks[2])

    def test_confirm_clear_binds_original_list_and_never_falls_through_to_another_source(self):
        self.browse()
        def confirm(source, observed):
            self.up_next.confirm_edit(self.room, 'controller', source, observed, 'RemoveAllTracksFromQueue', {})
        before = self.up_next.edit_view(self.room, 'controller')
        self.state.next_tracks.append(track(3, 'queue'))
        self.state.queue_revision = 'r2'
        self.up_next.snapshots.clear()
        self.browse()
        with patch.object(self.up_next, '_set_queue') as write:
            with self.assertRaises(BackendError):
                confirm('spotify', before)
            with self.assertRaises(BackendError):
                confirm('sonos', None)
            after = self.up_next.edit_view(self.room, 'controller')
            confirm('spotify', after)
            self.assertEqual(write.call_args.args[-1], [self.state.next_tracks[1]])
            self.room.avt = {'AVTransportURI': 'x-rincon-queue:room'}
            with self.assertRaises(BackendError):
                confirm('spotify', after)
            self.assertEqual(write.call_count, 1)

    def test_edit_menu_does_not_follow_a_new_occurrence_in_the_same_slot(self):
        self.browse()
        with self.assertRaises(BackendError):
            self.up_next.edit_view(self.room, 'controller', 1)
        with self.assertRaises(BackendError):
            self.up_next.edit_view(self.room, 'controller', 3)
        first = self.up_next.edit_view(self.room, 'controller', 2)
        self.state.next_tracks[0].uid = 'new-occurrence'
        self.state.queue_revision = 'r2'
        self.up_next.snapshots.clear()
        self.browse()
        def remove(view):
            return self.up_next.confirm_edit(self.room, 'controller', 'spotify', view, 'RemoveTrackFromQueue',
                                             {'ObjectID': 'Q:0/2', 'UpdateID': '0'})
        with patch.object(self.up_next, '_set_queue') as write:
            with self.assertRaises(BackendError):
                remove(first)
            write.assert_not_called()
            remove(self.up_next.edit_view(self.room, 'controller', 2))
            self.assertEqual(write.call_args.args[-1], self.state.next_tracks[1:])

    def test_clearing_removes_only_explicit_upcoming_tracks(self):
        self.browse()
        with patch.object(self.up_next, '_set_queue') as write:
            self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveAllTracksFromQueue', {})
        self.assertEqual(write.call_args.args[-1], [self.state.next_tracks[1]])

    def test_normal_queue_is_available_after_browsing_again_on_a_new_source(self):
        self.browse()
        self.room.avt = {'AVTransportURI': 'x-rincon-queue:room'}
        args = {'ObjectID': 'Q:0/2'}
        with self.assertRaisesRegex(BackendError, 'Reopen'):
            self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveTrackFromQueue', args)
        self.assertIsNone(self.browse())
        self.assertIsNone(self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveTrackFromQueue', args))
