"""Deterministic receiver, controller and renderer interleavings, without devices."""
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock

from cast_playback import CastPlayback, TAKEOVER_GRACE, PAUSE_PARK_SECONDS
from cast_stream import CastStreamError, CastStreamer
from test_bridge_player import FakeSpeaker, FakeStreamer, service
from test_cast_airplay import _FakeAirPlayManager, _wait_until
from zoneplayers import Household


class Renderer:
    def __init__(self, name):
        self.attributes = {'media_content_id': 'http://previous/' + name}
        self.state = {'state': 'playing', 'attributes': self.attributes}
        self.transport = 'PLAYING'
        self.bridge = None
        self.calls = []

    def position(self):
        return 39

    def play_radio(self, url, metadata):
        if self.bridge:
            self.bridge.release()
        self.play_uri(url, 'music')

    def play_uri(self, url, media_type):
        self.calls.append(url)
        self.attributes['media_content_id'] = url
        self.transport = 'PLAYING'

    def stop(self):
        self.calls.append('stop')
        self.transport = 'STOPPED'


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.players = {}
        for name in ('a', 'b'):
            config = NS(udn=name, advertise_ip='127.0.0.1', port=1400)
            self.players[name] = NS(config=config, state=NS(config=config, backend=Renderer(name)))
        self.house = NS(by_udn=self.players, by_ref={('ha', 'media_player.' + k): v
                        for k, v in self.players.items()}, coordinator={}, members=lambda k: [self.players[k]],
                        alarms=None, alarm_runtime=None, radio_playback=None, radio_service=None)
        self.manager = _FakeAirPlayManager()
        self.stream = CastStreamer('127.0.0.1', host='127.0.0.1', port=0)
        self.stream.url = lambda token, fmt: f'http://local/cast/{token}.{fmt}'
        self.logs = []
        self.cast = CastPlayback(self.house, self.stream, self.manager, log=self.logs.append)
        self.cast.initial_metadata_wait = 0
        self.house.cast_playback = self.cast
        self.addCleanup(self.cast.close)
        self.a, self.b = (self.players[k].state.backend for k in ('a', 'b'))

    def event(self, kind, name='a', **data):
        self.cast.on_event('media_player.' + name, kind, data)

    def start(self, name='a'):
        self.event('play_start', name)
        session = self.cast.by_room['media_player.' + name]
        self.assertTrue(_wait_until(lambda: session.speaker_playing, step=.005))
        return session

    def radio(self, room):
        radio = self.house.radio_playback = Mock()
        sessions = {room: NS(state='PLAYING', item_id='jazz', finite=False, duration=0)}
        radio.session.side_effect = sessions.get
        radio.cancel.side_effect = lambda key: sessions.pop(key, None)
        radio.values.side_effect = lambda *a: {'CurrentTrackURI': 'radio'}
        return radio

    def move(self):
        session = self.start()
        self.event('pause')
        self.house.coordinator['a'] = 'b'
        self.cast._check_session(session)
        session.started_at -= TAKEOVER_GRACE + 1
        self.cast._check_session(session)
        self.assertIs(self.cast.session('b'), session)
        return session

    def test_paused_move_inherits_both_stream_identity_and_destination_snapshot(self):
        old = self.start('b')
        session = self.move()
        self.assertTrue(old.closed)
        self.assertEqual(self.b.calls, [old.stream_url])
        self.event('resume')
        self.assertTrue(_wait_until(lambda: session.speaker_playing))
        self.assertEqual(self.b.calls[-1], session.stream_url)
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: self.b.calls[-1] == 'http://previous/b'))

    def test_paused_move_cr100_play_follows_display_over_radio(self):
        radio = self.radio('b')
        session = self.move()
        values = Household.source_values(self.house, 'b', {})
        self.assertEqual(values['TransportState'], 'PAUSED_PLAYBACK')
        self.assertTrue(values['CurrentTrackURI'].startswith('x-cr100-airplay:'))
        state = self.players['b'].state
        self.assertEqual(Household.source_action(self.house, state, 'AVTransport', 'Play', {}), {})
        Household.source_action_committed(self.house, 'b', 'AVTransport', 'Play', {})
        radio.transport_action.assert_not_called()
        self.assertTrue(_wait_until(lambda: session.speaker_playing))
        self.assertIs(self.cast.session('b'), session)
        self.assertEqual(self.b.calls[-1], session.stream_url)
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: radio.play.called))
        radio.play.assert_called_once_with('b', 'jazz')

    def test_blank_and_transient_idle_then_confirmed_stop(self):
        session = self.start()
        session.started_at -= TAKEOVER_GRACE + 1
        for uri, state in [('', 'STOPPED'), (session.stream_url, 'STOPPED'),
                           (session.stream_url, 'PLAYING'), (session.stream_url, 'STOPPED')]:
            self.a.attributes['media_content_id'] = uri
            self.a.transport = state
            self.cast._check_session(session)
            self.assertEqual(session.state, 'PLAYING')
        self.assertFalse(self.manager.commands)
        self.cast._check_session(session)
        self.assertEqual(session.state, 'PAUSED_PLAYBACK')
        self.assertTrue(_wait_until(lambda: ('media_player.a', 'pause') in self.manager.commands))

    def test_probe_loses_to_resume_new_pause_or_replacement(self):
        for case in ('resume', 'pause_again', 'replace'):
            with self.subTest(case=case):
                self.event('client_connect', ip='192.0.2.1')
                session = self.start()
                self.event('play_end')
                entered, release = threading.Event(), threading.Event()

                def probe(key):
                    entered.set()
                    release.wait(3)
                    return False

                self.manager.has_connected_client = probe
                worker = threading.Thread(target=self.event, args=('active_end',))
                worker.start()
                self.assertTrue(entered.wait(1))
                if case == 'replace':
                    self.cast.cancel('a')
                    self.event('client_connect', ip='192.0.2.2')
                    session = self.start()
                else:
                    self.event('resume')
                    if case == 'pause_again':
                        self.event('play_end')
                release.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertIs(self.cast.session('a'), session)
                self.assertIn('media_player.a', self.cast._connected_clients)
                self.cast.cancel('a')

    def test_cancel_and_receiver_exit_ignore_trailing_callbacks(self):
        for reason in ('queue', 'alarm', 'receiver_exit'):
            with self.subTest(reason=reason):
                self.event('client_connect', ip='192.0.2.1')
                session = self.start()
                if reason == 'queue':
                    self.cast.after_transport_action('a', 'AVTransport', 'Seek', {'Unit': 'TRACK_NR'})
                elif reason == 'alarm':
                    self.cast.cancel('a')
                else:
                    self.event(reason)
                    self.assertTrue(_wait_until(lambda: not self.cast._restoring))
                for event in ('progress', 'client', 'metadata', 'artwork', 'volume', 'resume'):
                    self.event(event, airplay_db=0)
                self.assertTrue(session.closed)
                self.assertFalse(self.cast._connected_clients)
                self.assertFalse(self.cast.by_room)
                self.assertFalse(self.stream.feeds)

    def test_concurrent_group_starts_keep_only_latest_reservation(self):
        self.house.coordinator['a'] = 'b'
        entered, release = threading.Event(), threading.Event()
        url = self.stream.url

        def blocked(token, fmt):
            if not entered.is_set():
                entered.set()
                release.wait(3)
            return url(token, fmt)

        self.stream.url = blocked
        first = threading.Thread(target=self.event, args=('play_start',))
        first.start()
        self.assertTrue(entered.wait(1))
        winner = self.start('b')
        release.set()
        first.join(2)
        self.assertFalse(first.is_alive())
        self.assertEqual(self.cast.by_room, {'media_player.b': winner})
        self.assertEqual(self.cast.sessions, {'b': winner})
        self.assertEqual(list(self.stream.feeds), [winner.stream_token])
        self.assertEqual(self.b.calls, [winner.stream_url])

    def test_ha_queue_restarts_before_seek(self):
        playback = service(streamer=FakeStreamer())
        self.addCleanup(playback.close)
        speaker = FakeSpeaker()
        bridge = self.a.bridge = playback.player('a', speaker)
        bridge.enqueue('spotify:album:%022d' % 1, 'album')
        bridge.select(2)
        bridge.play()
        bridge.seek(39)
        self.a.position = bridge.position
        self.start()
        self.assertFalse(bridge.active)
        self.event('receiver_exit')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring))
        self.assertTrue(bridge.active)
        self.assertEqual(bridge.queue.numbers(), (2, 3))
        self.assertEqual(bridge.position(), 39)
        self.assertEqual(sum(cmd[0] == 'play_url' for cmd in speaker.calls), 2)

    def test_exit_cancels_blocked_stream_setup(self):
        entered, release = threading.Event(), threading.Event()
        url = self.stream.url

        def blocked(token, fmt):
            entered.set()
            release.wait(3)
            return url(token, fmt)

        self.stream.url = blocked
        self.event('client_connect', ip='192.0.2.1')
        worker = threading.Thread(target=self.event, args=('play_start',))
        worker.start()
        self.assertTrue(entered.wait(1))
        self.event('receiver_exit')
        release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.cast.sessions)
        self.assertFalse(self.cast._connected_clients)
        self.assertFalse(self.stream.feeds)
        self.assertFalse(self.a.calls)

    def test_physical_metadata_and_restore_recheck_live_sonos_uri(self):
        session = self.start()
        self.a.avt = {'AVTransportURI': session.stream_url}
        self.a.transport_call = Mock(return_value={'CurrentURI': 'x-rincon-queue:external#0'})
        session.title = 'Late metadata'
        self.cast._push_speaker_metadata(session, 'a')
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring))
        self.assertEqual([c.args[0] for c in self.a.transport_call.call_args_list],
                         ['GetMediaInfo', 'GetMediaInfo'])
        self.assertEqual(self.a.calls, [session.stream_url])

    def test_reconnect_during_sender_stop_invalidates_queued_drop(self):
        self.start()
        entered, release, done = threading.Event(), threading.Event(), threading.Event()

        def blocked(key, cmd):
            entered.set()
            release.wait(3)
            return True

        drop = self.cast._drop_receiver

        def finished(*args):
            drop(*args)
            done.set()

        self.cast._drop_receiver = finished
        self.manager.remote_command = blocked
        self.cast.transport_action(self.players['a'].state, 'AVTransport', 'Stop', {})
        self.assertTrue(entered.wait(1))
        self.event('client_connect', ip='192.0.2.9')
        current = self.start()
        release.set()
        self.assertTrue(done.wait(2))
        self.assertFalse(self.manager.dropped)
        self.assertIs(self.cast.session('a'), current)

    def test_stream_errors_and_renderer_rejection_preserve_radio(self):
        radio = self.radio('a')
        url = self.stream.url
        for error in [CastStreamError('FFmpeg missing'), OSError('listener busy')]:
            self.stream.url = Mock(side_effect=error)
            self.event('play_start')
            self.assertFalse(self.stream.feeds)
            self.assertFalse(self.cast.sessions)
            radio.cancel.assert_not_called()
        self.stream.url = url
        self.a.play_radio = Mock(side_effect=RuntimeError('rejected'))
        self.event('play_start')
        self.assertTrue(_wait_until(lambda: radio.play.called))
        self.assertFalse(self.cast.sessions)
        self.assertFalse(self.stream.feeds)

    def test_delayed_restore_cannot_replace_queue_alarm_or_external_playback(self):
        for reason in ('queue', 'alarm', 'external'):
            with self.subTest(reason=reason):
                self.start()
                with self.cast._speaker_lock('a'):
                    self.event('session_end')
                    if reason == 'queue':
                        self.cast.after_transport_action('a', 'AVTransport', 'SetAVTransportURI', {})
                    elif reason == 'alarm':
                        self.cast.cancel('a')
                    else:
                        self.a.play_uri('external', 'music')
                    expected = list(self.a.calls)
                self.assertTrue(_wait_until(lambda: not self.cast._restoring))
                self.assertEqual(self.a.calls, expected)

    def test_failed_sender_pause_silences_feed_and_park_respects_takeover(self):
        session = self.start()
        self.manager.remote_command = Mock(return_value=False)
        reader = session.feed.subscribe()
        self.cast.on_pcm(session.room_key, b'abcd')
        self.cast.transport_action(self.players['a'].state, 'AVTransport', 'Pause', {})
        self.assertTrue(_wait_until(lambda: any(x['event'] == 'airplay-command-failed' for x in self.logs)))
        for _ in range(50):
            self.cast.on_pcm(session.room_key, b'abcd')
        self.assertIsNone(reader.read(timeout=.01))
        self.a.play_uri('external', 'music')
        session.paused_at -= PAUSE_PARK_SECONDS + 1
        session.started_at -= PAUSE_PARK_SECONDS + 1
        self.cast._check_session(session)
        self.assertEqual(self.a.calls[-1], 'external')
        self.assertTrue(session.closed)
