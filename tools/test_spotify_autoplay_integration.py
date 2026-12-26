"""HTTP player routing with the real continuation policy and native Sonos adapter.

Only Spotify Connect itself is injected. Queue encodings, policy ownership,
virtual-player requests and native transport reads/writes use the actual bridge
code and loopback Sonos SOAP fixtures. No credentials or Spotify SDK are used.
"""
import copy
import html
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import fake_sonos
import sonos_backend
import zoneplayers
from music_services import MusicServices
from spotify_autoplay import SpotifyAutoplay
from spotify_service import SpotifyService
from spotify_up_next import SpotifyUpNext
from test_ha_backend import AVT, field, wait_for
from test_sonos_backend import KITCHEN, browse, calls
from test_spotify_autoplay import FakeClient, SEED, NEXT
from test_spotify_up_next import DEVICE, track
from test_zoneplayers import HOUSEHOLD, soap, zp


LIBRARY = 'x-file-cifs://library.example/explicit.mp3'


class Connect:
    def __init__(self, player):
        self.player, self.calls = player, []

    def prepare(self):
        self.calls.append(('prepare',))

    def play_track(self, base, uri, *, before_activate=None, before_play=None):
        if before_activate and not self.player.uri.startswith('x-sonos-vli:'):
            before_activate()
        if before_play:
            before_play()
        self.calls.append(('play_track', base, uri))
        self.player.uri, self.player.uri_metadata = 'x-sonos-vli:finite-test-session', ''
        self.player.transport, self.player.position, self.player.track_number = 'PLAYING', '0:00:00', 1
        self.player.play_track_metadata(FakeClient.names[uri], 'Artist', duration='0:01:40')
        self.player.notify('AVTransport')

    def recommendations(self, seed, recent):
        self.calls.append(('recommendations', seed, list(recent)))
        return [NEXT]

    def close(self):
        pass


class AutoplayRouting(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.fake = fake_sonos.FakeHousehold()
        self.addCleanup(self.fake.close)
        self.speaker = self.fake.add(KITCHEN, 'Kitchen')
        get_position = self.speaker.do_GetPositionInfo
        def position_with_track_uri(args):
            values = get_position(args)
            index = self.speaker.track_number - 1
            values['TrackURI'] = self.speaker.queue[index][0] if self.speaker.uri.startswith('x-rincon-queue:') \
                and 0 <= index < len(self.speaker.queue) else self.speaker.uri
            return values
        # The general fixture omits TrackURI; this policy needs the actual
        # current resource to classify an explicit Spotify versus library tail.
        self.speaker.do_GetPositionInfo = position_with_track_uri
        self.fake.library['A:TRACKS'] = [fake_sonos.entry('A:TRACKS/explicit', 'Explicit library song',
            'A:TRACKS', res=LIBRARY, artist='Library artist')]
        self.backend = sonos_backend.SonosBackend([self.speaker.base], self.logs.append)
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.assertTrue(self.backend.ready.wait(5), self.logs)
        self.assertTrue(wait_for(lambda: all(s.available and s.read_at for s in self.backend.speakers.values())),
                        self.logs)
        self.enabled, self.now = True, 1000
        self.client, self.connection = FakeClient(), Connect(self.speaker)
        self.connection_factory = Mock(return_value=self.connection)
        self.policy = SpotifyAutoplay(self.client, None, lambda: self.enabled, self.logs.append,
            connect_factory=self.connection_factory, clock=lambda: self.now, submit=lambda job: job())
        # Deterministic manual policy ticks while HTTP/SOAP/event transport stays real.
        self.policy.start = Mock()
        self.service = SpotifyService('127.0.0.1', 0, self.client, log=self.logs.append,
                                      playback_policy=self.policy)
        self.services = MusicServices([self.service])
        self.addCleanup(self.services.close)
        self.house = zoneplayers.Household(zp, HOUSEHOLD, ['Kitchen'], ['127.0.0.1'], self.logs.append,
            port=0, backends=[self.backend], refs=[('sonos', KITCHEN)], music_service=self.services)
        self.addCleanup(self.house.close)
        self.services.start()
        self.house.start('127.0.0.1', ssdp=False)
        self.player = self.house.players[0]

    def wire(self, uri=SEED):
        return 'x-sonos-http:%s.mp3?sid=240&flags=0' % uri.replace(':', '%3A')

    def play(self, uri=SEED):
        status, body = soap(self.player, AVT, 'AVTransport', 'SetAVTransportURI',
            '<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>'
            % html.escape(self.wire(uri)))
        self.assertEqual(status, 200, body)
        if self.speaker.uri.startswith('x-rincon-queue:'):
            self.speaker.play_track_metadata(FakeClient.names[uri], 'Artist', duration='0:01:40')

    def enqueue(self, uri, metadata='', as_next=False):
        status, body = soap(self.player, AVT, 'AVTransport', 'AddURIToQueue',
            '<InstanceID>0</InstanceID><EnqueuedURI>%s</EnqueuedURI>'
            '<EnqueuedURIMetaData>%s</EnqueuedURIMetaData><DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued>'
            '<EnqueueAsNext>%d</EnqueueAsNext>' % (html.escape(uri), html.escape(metadata), as_next))
        self.assertEqual(status, 200, body)
        return body

    def tick(self, run, position, transport='PLAYING'):
        self.speaker.position, self.speaker.transport = position, transport
        self.now += 1
        self.policy._tick(run)

    def finish(self, run):
        self.tick(run, '0:01:39')
        self.tick(run, '0:00:00', 'PAUSED_PLAYBACK')
        self.tick(run, '0:00:00', 'PAUSED_PLAYBACK')

    def test_stop_during_native_add_protects_the_old_queue_and_vetoes_play(self):
        self.speaker.queue = [(LIBRARY, '')]
        add = self.speaker.do_AddURIToQueue

        def add_then_stop(args):
            reply = add(args)
            # The speaker committed Add, but the selection thread is still
            # waiting on its reply when the newer controller action arrives.
            self.policy.before_action(self.backend.room(KITCHEN), 'AVTransport', 'Stop', {})
            return reply

        with patch.object(self.speaker, 'do_AddURIToQueue', side_effect=add_then_stop):
            self.play()
        self.assertEqual([uri for uri, _ in self.speaker.queue], [LIBRARY, SEED.replace(':', '%3a')])
        self.assertEqual(len(calls(self.speaker, 'AddURIToQueue')), 1)
        for action in ('RemoveTrackRangeFromQueue', 'RemoveAllTracksFromQueue', 'SetAVTransportURI', 'Seek', 'Play'):
            self.assertEqual(calls(self.speaker, action), [], action)
        self.assertEqual((self.policy.runs, self.policy.pending), ({}, {}))
        self.assertEqual(self.connection.calls, [])

    def test_up_next_soap_update_is_the_revision_that_authorized_the_displayed_rows(self):
        self.speaker.uri, self.speaker.transport = 'x-sonos-vli:external', 'PLAYING'
        self.speaker.play_track_metadata('Track 0', 'Artist', duration='0:01:40')
        self.speaker.notify('AVTransport')
        room = self.backend.room(KITCHEN)
        self.assertTrue(wait_for(lambda: room.avt.get('AVTransportURI') == self.speaker.uri))
        up_next = SpotifyUpNext(self.client, None, self.policy)
        self.addCleanup(up_next.close)
        up_next.connect, up_next.thread = Mock(), Mock()
        state = SimpleNamespace(track=track(0), next_tracks=[track(1, 'queue')], prev_tracks=[],
                                queue_revision='first', session_id='session', playback_id='play', context_uri='album')
        up_next.connect.receiver_info.return_value = {'deviceID': DEVICE}
        up_next.connect.queue_state.return_value = SimpleNamespace(active_device_id=DEVICE, player_state=state)
        self.backend.spotify_up_next = up_next

        def page(count):
            status, body = browse(self.player, 'Q:0', count=count)
            self.assertEqual(status, 200, body)
            self.assertEqual(field(body, 'NumberReturned'), str(count))
            return field(body, 'UpdateID')

        def remove(update):
            return soap(self.player, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                        '<InstanceID>0</InstanceID><ObjectID>Q:0/2</ObjectID><UpdateID>%s</UpdateID>' % update)

        # Only the endpoint validation is substituted. GetMediaInfo goes to
        # the loopback Sonos fixture and the CR100 calls use actual HTTP.
        with patch('spotify_up_next._base', return_value=self.speaker.base):
            first = page(2)
            state.queue_revision, state.next_tracks = 'second', [track(2, 'queue')]
            up_next.snapshots.clear()
            second = page(1)
            self.assertNotEqual(first, second)
            self.assertEqual(remove(second)[0], 500)
            self.assertEqual(page(2), second)
            self.assertEqual(remove(first)[0], 500)
            up_next.connect.queue_command.assert_not_called()
            status, body = remove(second)
            self.assertEqual(status, 200, body)
        up_next.connect.queue_command.assert_called_once_with(
            DEVICE, 'set_queue', next_tracks=[], prev_tracks=[], queue_revision='second')
        self.assertEqual(calls(self.speaker, 'RemoveTrackFromQueue'), [])

    def test_repeat_one_blocks_continuation_and_remains_available_on_recommendations(self):
        self.play()
        run = next(iter(self.policy.runs.values()))
        def avt(action, args=''):
            status, body = soap(self.player, AVT, 'AVTransport', action, '<InstanceID>0</InstanceID>' + args)
            self.assertEqual(status, 200, body)
            return body
        avt('SetPlayMode', '<NewPlayMode>REPEAT_ONE</NewPlayMode>')
        # The fixture's SetPlayMode stores the mode without publishing an
        # event. Deliver it before advancing the deterministic policy ticks.
        self.speaker.notify('AVTransport')
        self.assertTrue(wait_for(lambda: run.room.shuffle_repeat() == (False, 'one')))
        self.finish(run)
        self.assertEqual(self.speaker.play_mode, 'REPEAT_ONE')
        self.assertFalse(any(c[0] == 'play_track' for c in self.connection.calls))
        avt('SetPlayMode', '<NewPlayMode>NORMAL</NewPlayMode>')
        self.speaker.notify('AVTransport')
        self.assertTrue(wait_for(lambda: run.room.shuffle_repeat() == (False, 'off')))
        self.finish(run)
        self.assertEqual(run.mode, 'native')
        avt('SetPlayMode', '<NewPlayMode>REPEAT_ONE</NewPlayMode>')
        self.assertEqual(field(avt('GetTransportSettings'), 'PlayMode'), 'REPEAT_ONE')
        self.finish(run)
        self.assertEqual([c[2] for c in self.connection.calls if c[0] == 'play_track'], [NEXT, NEXT])
        self.assertEqual(len(self.speaker.queue), 1)

    def test_single_is_one_native_row_with_either_preference(self):
        self.play()
        self.assertEqual(len(self.speaker.queue), 1)
        self.assertEqual(self.speaker.uri, 'x-rincon-queue:' + KITCHEN + '#0')
        self.assertEqual(self.connection.calls, [])
        self.finish(next(iter(self.policy.runs.values())))
        self.assertEqual([c[2] for c in self.connection.calls if c[0] == 'play_track'], [NEXT])
        self.assertEqual(len(self.speaker.queue), 1)
        native_calls, catalogue_calls = copy.deepcopy(self.connection.calls), list(self.client.calls)
        self.enabled = False
        self.play()
        self.assertEqual(self.connection.calls, native_calls)
        self.assertEqual(self.client.calls, catalogue_calls)
        self.assertEqual(self.speaker.uri, 'x-rincon-queue:' + KITCHEN + '#0')
        added = calls(self.speaker, 'AddURIToQueue')[-1]
        self.assertEqual(added['EnqueuedURI'], SEED.replace(':', '%3a'))
        self.assertIn('SA_RINCON2311_X_#Svc2311-0-Token', added['EnqueuedURIMetaData'])
        self.assertEqual(len(self.speaker.queue), 1)
        self.assertEqual(self.speaker.track_number, 1)
        self.assertEqual(self.speaker.transport, 'PLAYING')

    def test_provider_add_reaches_actual_policy_once_without_generic_duplicate(self):
        self.play()
        run = next(iter(self.policy.runs.values()))
        self.finish(run)  # now on a recommendation with the seed retained in Q:0
        with patch.object(self.policy, 'queue_added', wraps=self.policy.queue_added) as added, \
                patch.object(self.policy, 'after_action', wraps=self.policy.after_action) as after:
            body = self.enqueue(self.wire(SEED), as_next=True)
        self.assertEqual(field(body, 'FirstTrackNumberEnqueued'), '2')
        added.assert_called_once()
        self.assertEqual(added.call_args.args[1], SEED)
        self.assertTrue(added.call_args.kwargs['as_next'])
        after.assert_not_called()
        self.assertEqual(run.queue, [SEED.replace(':', '%3a')] * 2)
        self.assertEqual(self.speaker.uri, 'x-sonos-vli:finite-test-session')
        self.assertEqual(self.speaker.transport, 'PLAYING')
        self.assertEqual([c[2] for c in self.connection.calls if c[0] == 'play_track'], [NEXT])

    def test_play_next_round_trips_native_receipt_and_retains_add_on_a_revision_conflict(self):
        self.play()
        run = next(iter(self.policy.runs.values()))
        self.finish(run)
        self.enqueue(self.wire(NEXT))
        seed, other = (uri.replace(':', '%3a') for uri in (SEED, NEXT))
        self.assertEqual(run.queue, [seed, other])
        conflict = False
        def reorder(args):
            if conflict:
                # Simulate a second controller editing after the policy's
                # fresh Browse, immediately before the speaker accepts a move.
                self.speaker.queue.insert(0, (LIBRARY, ''))
                self.speaker.queue_update += 1
            if int(args['UpdateID']) != self.speaker.queue_update:
                raise fake_sonos.UPnPError(800)
            source, destination = int(args['StartingIndex']) - 1, int(args['InsertBefore']) - 1
            self.speaker.queue.insert(destination, self.speaker.queue.pop(source))
            self.speaker.queue_update += 1
        self.speaker.do_ReorderTracksInQueue = reorder
        post_add_revision = self.speaker.queue_update + 1
        self.enqueue(self.wire(SEED), as_next=True)
        self.assertEqual(run.queue, [seed, seed, other])
        self.assertEqual(calls(self.speaker, 'ReorderTracksInQueue'), [
            {'InstanceID': '0', 'StartingIndex': '3', 'NumberOfTracks': '1',
             'InsertBefore': '2', 'UpdateID': str(post_add_revision)}])
        conflict = True
        post_add_revision = self.speaker.queue_update + 1
        reply = self.enqueue(self.wire(NEXT), as_next=True)
        self.assertEqual(field(reply, 'NumTracksAdded'), '1')
        moves = calls(self.speaker, 'ReorderTracksInQueue')
        self.assertEqual(len(moves), 2)
        self.assertEqual(moves[-1]['UpdateID'], str(post_add_revision))
        self.assertEqual([row[0] for row in self.speaker.queue], [LIBRARY, seed, seed, other, other])
        self.assertTrue(run.cancelled.is_set())

    def test_native_library_add_has_priority_at_actual_policy_boundary_and_foreign_tail_stops(self):
        self.play()
        run = next(iter(self.policy.runs.values()))
        self.finish(run)  # now on a recommendation with the seed retained in Q:0
        status, body = browse(self.player, 'A:TRACKS')
        self.assertEqual(status, 200, body)
        metadata = field(body, 'Result')
        self.assertIn('Explicit library song', metadata)
        with patch.object(self.policy, 'after_action', wraps=self.policy.after_action) as after:
            self.enqueue(LIBRARY, metadata)
        after.assert_called_once()
        self.assertEqual(run.queue, [SEED.replace(':', '%3a'), LIBRARY])
        self.assertEqual(self.speaker.uri, 'x-sonos-vli:finite-test-session')
        self.finish(run)
        self.assertEqual(self.speaker.uri, 'x-rincon-queue:' + KITCHEN + '#0')
        self.assertEqual(self.speaker.track_number, 2)
        self.assertEqual(self.speaker.transport, 'PLAYING')
        self.assertEqual([c[2] for c in self.connection.calls if c[0] == 'play_track'], [NEXT])
        self.speaker.play_track_metadata('Explicit library song', 'Library artist', duration='0:01:40')
        self.finish(run)
        self.assertTrue(run.foreign)
        self.assertTrue(run.cancelled.is_set())
        self.assertTrue(self.enabled)
        self.assertEqual(self.speaker.transport, 'PAUSED_PLAYBACK')
        self.assertEqual(self.speaker.queue[1][0], LIBRARY)  # retained history is not replayed
        self.assertEqual([c[2] for c in self.connection.calls if c[0] == 'play_track'], [NEXT])


if __name__ == '__main__':
    unittest.main()
