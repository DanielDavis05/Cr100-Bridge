import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backends import BackendError
from content import ContentSource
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

    def test_removing_an_occurrence_preserves_the_context_even_for_duplicate_uris(self):
        self.state.next_tracks.insert(1, track(1, 'queue'))
        self.browse()
        with patch.object(self.up_next, '_set_queue') as write:
            self.up_next.action(self.room, 'controller', 'AVTransport', 'RemoveTrackFromQueue',
                                {'ObjectID': 'Q:0/2'})
        remaining = write.call_args.args[-1]
        self.assertIs(remaining[0], self.state.next_tracks[1])
        self.assertIs(remaining[1], self.state.next_tracks[2])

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
