#!/usr/bin/env python3
"""A non-Sonos Home Assistant player gets a bridge-owned queue (fake HA, fake Connect)."""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_ha
import bridge_player
from unittest import mock
import ha_backend
from backends import BackendError
from bridge_player import BridgePlayback
from ha_client import HomeAssistant
from media_sources import MediaSources
from test_bridge_player import URL, FakeConnect, FakeSource, FakeStreamer, track

BOSE = 'media_player.bose'
ALBUM = 'spotify:album:' + 'A' * 22


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(): return True
        time.sleep(0.02)
    return False


class HABridgePlayback(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(bridge_player, 'TRANSITION', 0)
        patcher.start(); self.addCleanup(patcher.stop)
        # The SoundTouch integration's real feature set (no queue, no enqueue).
        state = fake_ha.sonos_state(BOSE, 'Bose', 'off', supported_features=151485, source_list=['AUX', 'BLUETOOTH'])
        state['attributes'].pop('group_members', None)
        self.fake = fake_ha.FakeHA([state])
        self.fake.platforms[BOSE] = 'soundtouch'
        self.logs = []
        self.ha = HomeAssistant(self.fake.url, fake_ha.TOKEN, self.logs.append)
        self.ha.start()
        self.assertTrue(self.ha.connected.wait(5), self.logs)
        self.backend = ha_backend.HABackend(self.ha, self.logs.append)
        self.connect = FakeConnect()
        self.playback = BridgePlayback(MediaSources([FakeSource()]), connect=self.connect, streamer=FakeStreamer(),
                                       connect_urls={BOSE: URL}, log=self.logs.append)
        self.room = self.backend.room(BOSE)
        self.assertTrue(wait_for(lambda: self.room.available))

    def tearDown(self):
        self.backend.close()
        self.fake.close()

    def test_without_bridge_playback_the_queue_is_unavailable(self):
        self.assertNotIn('provider_enqueue', self.room.operation_capabilities())
        self.assertNotIn('queue_browse', self.room.operation_capabilities())

    def test_relay_only_offers_pause_while_the_renderer_supports_it(self):
        features = ha_backend.PLAY_MEDIA | ha_backend.PLAY | ha_backend.STOP
        self.fake.set(BOSE, 'idle', supported_features=features)
        self.assertTrue(wait_for(lambda: self.room.features() == features))
        self.playback.connect_urls[BOSE] = False
        self.backend.attach_bridge_playback(self.playback)
        self.room.play_provider(ALBUM, 'album')
        route = self.room.bridge.route
        self.assertIsInstance(route, bridge_player.RelayRoute)
        self.assertNotIn('pause', self.room.operation_capabilities())
        self.assertNotIn('Pause', self.room.transport_actions().split(','))
        with self.assertRaises(BackendError): self.room.action('AVTransport', 'Pause', {})
        with self.assertRaises(BackendError): self.room.pause()
        self.assertEqual(route.state, 'PLAYING')
        self.assertNotIn('media_pause', [call[0] for call in self.fake.calls])
        self.fake.set(BOSE, supported_features=features | ha_backend.PAUSE)
        self.assertTrue(wait_for(lambda: 'Pause' in self.room.transport_actions().split(',')))
        self.room.action('AVTransport', 'Pause', {})
        self.assertEqual(route.state, 'PAUSED_PLAYBACK')
        self.assertEqual(self.fake.calls[-1][:2], ('media_pause', BOSE))

    def test_remove_uses_the_revision_of_the_displayed_page_even_with_duplicate_rows(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.enqueue_provider(ALBUM, 'album')
        player = self.room.bridge
        player.queue.select(1)
        rows, total, revision = self.backend.content.queue_page(BOSE, 1, 1)
        self.assertEqual((rows[0].title, total), ('Track 2', 3))
        player.enqueue_entries([track(2)], as_next=True)
        with self.assertRaises(BackendError): self.room.remove_track(2, revision)
        self.assertEqual([row.title for row in player.queue.snapshot()], ['Track 1', 'Track 2', 'Track 2', 'Track 3'])
        _, _, current = self.backend.content.queue_page(BOSE, 1, 1, fresh=True)
        self.room.remove_track(2, current)
        self.assertEqual([row.title for row in player.queue.snapshot()], ['Track 1', 'Track 2', 'Track 3'])

    def test_restored_player_rejects_prior_instance_revision_and_accepts_new_browse(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.enqueue_provider(ALBUM, 'album')
        original = self.room.bridge
        _, _, revision = self.backend.content.queue_page(BOSE, 0, 3)
        update = self.room.queue_version()
        restored = BridgePlayback(MediaSources([FakeSource()]), connect=FakeConnect(), connect_urls={BOSE: URL})
        self.addCleanup(restored.close)
        restored.saved[BOSE] = original.export()
        self.backend.attach_bridge_playback(restored)
        self.assertEqual(self.room.bridge.queue.version, original.queue.version)
        self.assertNotEqual(self.room.queue_version(), update)
        with self.assertRaises(BackendError): self.room.remove_track(2, revision)
        with self.assertRaises(BackendError): self.room.remove_track(2)
        self.assertEqual(self.room.bridge.queue.snapshot(), original.queue.snapshot())
        _, _, current = self.backend.content.queue_page(BOSE, 1, 1)
        self.room.remove_track(2, current)
        self.assertEqual([row.title for row in self.room.bridge.queue.snapshot()], ['Track 1', 'Track 3'])
        self.assertEqual(len(original.queue), 3)

    def test_move_and_select_are_pinned_to_the_bridge_player_and_version(self):
        from controller_queue import ControllerQueue
        self.backend.attach_bridge_playback(self.playback)
        self.room.enqueue_provider(ALBUM, 'album')
        player = self.room.bridge
        controller = ControllerQueue(self.room)
        def display():
            update = self.room.queue_version()
            controller.remember('test', *self.backend.content.queue_page(BOSE, 0, 3), update)
        display()
        controller.dispatch('test', 'ReorderTracksInQueue',
                            dict(StartingIndex='3', NumberOfTracks='1', InsertBefore='1'))
        self.assertEqual([r.title for r in player.queue.snapshot()], ['Track 3', 'Track 1', 'Track 2'])
        with self.assertRaises(BackendError): controller.dispatch('test', 'Seek', dict(Target='2'))
        display()
        with self.assertRaises(BackendError): controller.dispatch('other', 'Seek', dict(Target='2'))
        display()
        controller.dispatch('test', 'Seek', dict(Target='2'))
        self.assertEqual(player.queue.current.title, 'Track 1')

    def test_idle_room_reports_bridge_queue_size_without_claiming_a_current_track(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.enqueue_provider(ALBUM, 'album')
        for selected in (False, True):
            if selected: self.room.use_queue()
            values = self.room.values('room')
            self.assertEqual(self.backend.content.metadata(BOSE, 'Q:0').child_count, 3)
            self.assertEqual((values['CurrentTrack'], values['NumberOfTracks']), ('0', '3'))
            self.assertEqual((values['Track'], values['NrTracks']), ('0', '3'))
            self.assertFalse(values['CurrentTrackURI'] or values['CurrentTrackMetaData'])
        self.room.clear_queue()
        self.assertEqual(self.room.queue_numbers(), (0, 0))

    def test_external_or_paused_receiver_title_is_not_a_bridge_queue_row(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.play_provider(ALBUM, 'album')
        self.fake.set(BOSE, 'playing', source='SPOTIFY', media_title='Track 1',
                      media_artist='Artist', media_duration=180)
        self.assertTrue(wait_for(lambda: self.room.attributes.get('media_title') == 'Track 1'))
        self.room.clear_queue()
        self.fake.set(BOSE, 'paused')
        self.assertTrue(wait_for(lambda: self.room.transport == 'PAUSED_PLAYBACK'))
        self.assertEqual(self.room.queue_numbers(), (0, 0))
        self.assertEqual(self.backend.content.metadata(BOSE, 'Q:0').child_count, 0)
        self.fake.set(BOSE, 'playing', source='AUX', media_title='Another source')
        self.assertTrue(wait_for(lambda: self.room.track() and self.room.track()[0] == 'Another source'))
        self.room.enqueue_provider(ALBUM, 'album')
        values = self.room.values('room')
        self.assertIn('Another source', values['TrackMetaData'])
        self.assertEqual((values['Track'], values['NrTracks']), ('0', '3'))
        self.assertEqual(self.backend.content.metadata(BOSE, 'Q:0').child_count, 3)

    def test_receiver_duration_correction_does_not_rename_the_occurrence(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.play_provider(ALBUM, 'album')
        before = self.room.values('room')
        self.fake.set(BOSE, 'playing', source='SPOTIFY', media_title='Track 1', media_artist='Artist',
                      media_position=0, media_duration=183)
        self.assertTrue(wait_for(lambda: self.room.attributes.get('media_duration') == 183))
        self.room.bridge.route.commanded_at -= 30
        after = self.room.values('room')
        self.assertEqual((before['TrackDuration'], after['TrackDuration']), ('0:03:00', '0:03:03'))
        self.assertEqual(before['CurrentTrackURI'], after['TrackURI'])
        self.assertEqual(before['CurrentTrackMetaData'].split(' id="')[1].split('"')[0],
                         after['TrackMetaData'].split(' id="')[1].split('"')[0])
        self.room.next()
        self.assertNotEqual(after['TrackURI'], self.room.values('room')['TrackURI'])

    def test_held_receiver_report_is_republished_without_a_second_ha_event(self):
        self.backend.attach_bridge_playback(self.playback)
        self.fake.set(BOSE, 'playing', source='SPOTIFY', media_title='Track 1', media_artist='Artist',
                      media_position=18, media_duration=184)
        self.assertTrue(wait_for(lambda: self.room.attributes.get('media_duration') == 184))
        updates = []
        self.backend.listeners.append(lambda _: updates.append(self.room.values('room')['TrackDuration']))
        with mock.patch.object(bridge_player, 'COMMAND_HOLD', .6):
            self.room.play_provider(ALBUM, 'album')
            self.assertEqual(self.room.values('room')['TrackDuration'], '0:03:00')
            updates.clear()
            self.assertTrue(wait_for(lambda: '0:03:04' in updates, 1.8), updates)
            self.assertEqual(len(self.connect.plays), 1)
            self.assertEqual(self.connect.commands, [])

    def test_spotify_album_queues_and_plays_through_connect(self):
        self.backend.attach_bridge_playback(self.playback)
        operations = self.room.operation_capabilities()
        for operation in ('provider_enqueue', 'provider_play', 'queue_browse', 'queue_play', 'queue_use', 'queue_clear'):
            self.assertIn(operation, operations)
        result = self.room.enqueue_provider(ALBUM, 'album')
        self.assertEqual(result, {'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '3', 'NewQueueLength': '3'})
        self.assertEqual([node.title for node in self.backend.content.queue(BOSE)], ['Track 1', 'Track 2', 'Track 3'])
        self.assertIn('play', self.room.operation_capabilities())

        # The CR100's Play Now: Seek TRACK_NR, SetAVTransportURI x-rincon-queue, Play.
        self.room.play_track(2)
        self.room.use_queue()
        self.room.play()
        self.assertEqual(self.connect.plays[0][2], 1)
        self.assertTrue(wait_for(lambda: ('turn_on', BOSE) in [(s, e) for s, e, _ in self.fake.calls]))
        self.assertEqual(self.room.queue_numbers(), (2, 3))

        self.fake.set(BOSE, 'playing', source='SPOTIFY', media_title='Track 3', media_artist='Artist')
        self.assertTrue(wait_for(lambda: self.room.queue_numbers() == (3, 3)))
        self.assertEqual(self.room.transport, 'PLAYING')
        self.assertEqual(self.room.track()[0], 'Track 3')
        self.room.next()
        self.room.set_play_mode(False, 'all')
        self.assertEqual(self.connect.commands[0][1], 'skip_next')
        self.assertEqual(self.room.shuffle_repeat(), (False, 'all'))

    def test_unknown_speaker_state_still_accepts_the_bridge_queue(self):
        # A SoundTouch left with no source: Home Assistant reports "unknown".
        self.backend.attach_bridge_playback(self.playback)
        self.fake.set(BOSE, 'unknown', source='INVALID_SOURCE')
        self.assertTrue(wait_for(lambda: self.room.state.get('state') == 'unknown'))
        self.assertFalse(self.room.available)
        operations = self.room.operation_capabilities()
        self.assertIn('provider_enqueue', operations)
        self.assertNotIn('volume', operations)
        self.room.enqueue_provider(ALBUM, 'album')
        self.assertIn('play', self.room.operation_capabilities())
        self.room.use_queue()
        self.room.play()
        self.assertEqual(len(self.connect.plays), 1)
        self.assertIn('seek', self.room.operation_capabilities())

    def test_play_after_confirmed_aux_takeover_keeps_aux(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.play_provider(ALBUM, 'album')
        player = self.playback.players[BOSE]
        self.fake.set(BOSE, 'playing', source='SPOTIFY', media_title='Track 1')
        self.assertTrue(wait_for(lambda: player.active and player.route.confirmed))
        self.fake.set(BOSE, 'paused', source='AUX', media_title='')
        self.assertTrue(wait_for(lambda: self.room.attributes.get('source') == 'AUX'))
        with mock.patch.object(bridge_player, 'LOST_GRACE', 0):
            self.assertFalse(player.active)
        self.room.play()
        self.assertTrue(wait_for(lambda: any(s == 'media_play' and e == BOSE for s, e, _ in self.fake.calls)))
        self.assertEqual(len(self.connect.plays), 1)
        self.assertEqual(len(player.queue), 3)

    def test_other_selections_release_the_queue(self):
        self.backend.attach_bridge_playback(self.playback)
        self.room.play_provider(ALBUM, 'album')
        self.assertTrue(self.playback.players[BOSE].active)
        self.room.play_radio('http://radio.example/stream.mp3')
        self.assertFalse(self.playback.players[BOSE].active)
        self.assertEqual(len(self.backend.content.queue(BOSE)), 3)
        self.room.clear_queue()
        self.assertEqual(self.backend.content.queue(BOSE), [])


if __name__ == '__main__':
    unittest.main()
