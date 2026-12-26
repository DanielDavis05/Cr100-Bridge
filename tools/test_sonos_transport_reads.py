"""Interleave Sonos events with reads deterministically, without a real player."""
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

from sonos_backend import SonosBackend, Speaker
from sonos_upnp import UPnPFault, didl_entry

UUID = 'RINCON_000E58AAAAAA01400'
SESSION = 'x-sonos-vli:RINCON_SESSION:2,spotify,context-hash'


def metadata(title):
    return didl_entry('-1', '-1', title, 'object.item.audioItem.musicTrack')


def event(**values):
    root = ET.Element('Event')
    instance = ET.SubElement(root, 'InstanceID', val='0')
    for name, value in values.items():
        child = ET.SubElement(instance, name, val=value)
        if name in ('Volume', 'Mute'): child.set('channel', 'Master')
    return {'LastChange': ET.tostring(root, encoding='unicode')}


class TransportReads(unittest.TestCase):
    def setUp(self):
        self.backend = SonosBackend(listener=Mock(), settings=Mock(), log=lambda _: None)
        self.addCleanup(self.backend.close)
        self.backend.settings.values.return_value = {}
        self.speaker = Speaker(UUID, 'http://127.0.0.1:1400', 'Kitchen')
        self.backend.speakers[UUID] = self.speaker
        self.backend.groups = [(UUID, [UUID])]
        self.room = self.backend.room(UUID)
        self.speaker.audio_checked = self.speaker.available = True
        self.speaker.volume = 15
        self.speaker.avt = {'TransportState': 'PLAYING', 'AVTransportURI': SESSION,
                            'CurrentTrack': '1', 'CurrentTrackURI': SESSION,
                            'CurrentTrackMetaData': metadata('First'), 'CurrentTrackDuration': '0:04:00'}
        self.speaker.position, self.speaker.position_at = 150, 100
        self.notices = []
        self.backend.listeners.append(self.notices.append)

    def test_metadata_only_transition_replaces_recent_sample_despite_old_retry_deadline(self):
        self.speaker.position_retry_at = 105
        with patch('sonos_backend.time.monotonic', return_value=101), \
                patch('sonos_backend.soap', return_value={'RelTime': '0:00:01'}) as read:
            self.backend.on_avt(UUID, event(CurrentTrackMetaData=metadata('Second')))
            self.assertEqual(self.room.position(), 1)
            self.assertEqual(self.room.track()[0], 'Second')
            self.assertEqual(self.room.position(), 1)
            self.assertEqual(read.call_count, 1)

    def test_unreadable_new_track_never_interpolates_the_previous_song(self):
        with patch('sonos_backend.time.monotonic', return_value=101), \
                patch('sonos_backend.soap', side_effect=UPnPFault('GetPositionInfo')) as read:
            self.backend.on_avt(UUID, event(CurrentTrackMetaData=metadata('Second')))
            self.assertEqual(self.room.position(), 0)
            self.assertEqual(self.room.position(), 0)
            self.assertEqual(read.call_count, 1)

    def test_late_position_does_not_restore_old_metadata_or_clear_a_new_sample(self):
        def delayed(*args):
            self.backend.on_avt(UUID, event(CurrentTrackMetaData=metadata('Second')))
            with patch('sonos_backend.soap', return_value={'RelTime': '0:00:01'}):
                self.backend.read_position(self.speaker)
            return {'TrackMetaData': metadata('First'), 'RelTime': '0:02:30'}

        with patch('sonos_backend.soap', side_effect=delayed):
            self.backend.read_position(self.speaker)
        self.assertEqual(self.room.track()[0], 'Second')
        self.assertEqual(self.speaker.position, 1)
        self.assertEqual(self.notices, [UUID])

    def test_event_revision_matters_even_when_track_identity_returns_to_original(self):
        def delayed(*args):
            for title in ('Second', 'First'):
                self.backend.on_avt(UUID, event(CurrentTrackMetaData=metadata(title)))
            return {'TrackMetaData': metadata('First'), 'RelTime': '0:02:30'}

        with patch('sonos_backend.soap', side_effect=delayed):
            self.backend.read_position(self.speaker)
        self.assertTrue(self.speaker.position_stale)
        self.assertIsNone(self.speaker.position_at)

    def poll(self, before_mute):
        def read(base, service, action, *args):
            if action == 'GetMute':
                before_mute()
                return {'CurrentMute': '1'}
            return {
                'GetTransportInfo': {'CurrentTransportState': 'PAUSED_PLAYBACK'},
                'GetPositionInfo': {'Track': '1', 'TrackURI': SESSION, 'TrackDuration': '0:04:00',
                                    'TrackMetaData': metadata('First'), 'RelTime': '0:02:30'},
                'GetMediaInfo': {'CurrentURI': SESSION, 'NrTracks': '1'},
                'GetTransportSettings': {'PlayMode': 'NORMAL'},
                'GetCurrentTransportActions': {'Actions': 'Play'},
                'GetVolume': {'CurrentVolume': '20'},
            }[action]

        with patch('sonos_backend.soap', side_effect=read):
            self.backend.read(self.speaker)

    def test_volume_and_track_events_during_mute_read_win_but_mute_still_refreshes(self):
        def changes():
            self.backend.on_rendering(UUID, event(Volume='65'))
            self.backend.on_avt(UUID, event(CurrentTrackMetaData=metadata('Second')))

        self.poll(changes)
        self.assertEqual((self.speaker.volume, self.speaker.mute), (65, True))
        self.assertEqual((self.room.transport, self.room.track()[0]), ('PLAYING', 'Second'))
        self.assertTrue(self.speaker.position_stale)
        self.assertIsNone(self.speaker.position_at)

    def test_same_value_mute_event_protects_only_mute(self):
        self.poll(lambda: self.backend.on_rendering(UUID, event(Mute='0')))
        self.assertEqual((self.speaker.volume, self.speaker.mute), (20, False))
        self.assertEqual(self.room.transport, 'PAUSED_PLAYBACK')

    def test_newer_position_read_confirming_cached_song_wins_over_old_poll_metadata(self):
        self.speaker.avt['CurrentTrackMetaData'] = metadata('Second')
        def read_position():
            response = {'TrackMetaData': metadata('Second'), 'RelTime': '0:02:35'}
            with patch('sonos_backend.soap', return_value=response):
                self.backend.read_position(self.speaker)
        self.poll(read_position)
        self.assertEqual(self.room.track()[0], 'Second')
        self.assertEqual(self.speaker.position, 155)
        self.assertEqual(self.speaker.volume, 20)

    def test_poll_from_previous_endpoint_cannot_publish_after_move(self):
        self.poll(lambda: setattr(self.speaker, 'base', 'http://127.0.0.1:1401'))
        self.assertEqual((self.speaker.volume, self.speaker.mute), (15, False))
        self.assertEqual(self.room.transport, 'PLAYING')
        self.assertEqual(self.notices, [])


if __name__ == '__main__': unittest.main()
