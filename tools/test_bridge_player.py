#!/usr/bin/env python3
"""Offline tests for bridge-owned playback routes (Connect preferred, relay fallback)."""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_player
from backends import BackendError
from bridge_player import BridgePlayback, ConnectRoute, RelayRoute, spotify_connect_discovery
from bridge_queue import QueueEntry
from media_sources import AudioInput, MediaSources
from provider_playback import guard_writes

URL = 'http://10.0.0.147:8200/zc'
RECEIVER = '037c4c0c3b1e4174712740d9e3a9e4e1c9ddc9e3'


def track(n, title=None):
    return QueueEntry('spotify', 'spotify:track:%022d' % n, title or 'Track %d' % n, 'Artist', 'Album',
                      'https://i.scdn.co/image/%d' % n, 180)


def track_uri(n):
    return SimpleNamespace(uri=track(n).ref)


class FakeSource:
    name = 'spotify'

    def __init__(self, audio=True):
        self.audio, self.opened = audio, []

    def owns(self, uri): return uri.startswith('spotify:')
    def available(self): return True
    def audio_available(self): return self.audio

    def expand(self, uri, kind):
        if kind == 'album': return [track(1), track(2), track(3)]
        return [track(9, 'Single')]

    def open_audio(self, entry):
        self.opened.append(entry.ref)
        return AudioInput(url='http://example.invalid/%s' % entry.ref)


class FakeConnect:
    def __init__(self, available=True):
        self.ok, self.plays, self.commands = available, [], []

    def available(self): return self.ok

    def play_list(self, url, uris, index=0, position_ms=0, *, shuffle=False, repeat='off', autoplay=False):
        self.plays.append((url, list(uris), index, position_ms, shuffle, repeat))
        self.autoplay = autoplay
        return {'device_id': RECEIVER, 'activated': False}

    def command(self, receiver, endpoint, value=None):
        self.commands.append((receiver, endpoint, value))

    def receiver_info(self, url):
        if 'broken' in url: raise BackendError('no')
        return {'deviceID': RECEIVER, 'remoteName': 'Bose'}


class FakeStreamer:
    available = True

    def __init__(self): self.feeds = {}
    def register(self, feed): self.feeds['token'] = feed; return 'token'
    def unregister(self, token): self.feeds.pop(token, None)
    def url(self, token): return 'http://10.0.0.9:8404/relay/%s.mp3' % token
    def close(self): pass


class FakeSpeaker:
    name = 'Bose'

    def __init__(self, url=True):
        self.url_ok, self.calls = url, []
        self.state = {'available': True, 'state': 'off', 'source': '', 'content_id': '', 'title': '',
                      'artist': '', 'album': '', 'picture': '', 'duration': None, 'position': 0}

    def snapshot(self): return dict(self.state)
    def can_play_url(self): return self.url_ok
    def can_pause(self): return True
    def play_url(self, url): self.calls.append(('play_url', url)); self.state.update(state='playing', content_id=url)
    def pause(self): self.calls.append(('pause',)); self.state['state'] = 'paused'
    def resume(self): self.calls.append(('resume',)); self.state['state'] = 'playing'
    def stop(self): self.calls.append(('stop',)); self.state['state'] = 'idle'
    def wake(self): self.calls.append(('wake',))


def service(connect=None, streamer=None, urls=None, source=None, discover=None, relay=True, autoplay=None):
    return BridgePlayback(MediaSources([source or FakeSource()]), connect=connect, streamer=streamer,
                          connect_urls=urls or {}, discover=discover, relay=relay, autoplay=autoplay,
                          log=lambda record: None)


class RouteSelection(unittest.TestCase):
    def test_changed_selection_during_expansion_aborts_before_any_mutation(self):
        for action in ('replace', 'enqueue'):
            with self.subTest(action=action):
                connect, speaker, source = FakeConnect(), FakeSpeaker(), FakeSource()
                player = service(connect, urls={'room': URL}, source=source).player('room', speaker)
                player.enqueue_entries([track(1)])
                old = player.queue_page()
                def verify():
                    if source.expand.called: raise BackendError('selection changed')
                with mock.patch.object(source, 'expand', return_value=[track(2)]), guard_writes(verify):
                    with mock.patch.object(player, 'choose_route', side_effect=AssertionError('late guard')):
                        with self.assertRaisesRegex(BackendError, 'selection changed'):
                            getattr(player, action)(track(2).ref, 'music')
                self.assertEqual(player.queue_page(), old)
                self.assertIsNone(player.route)
                self.assertFalse(speaker.calls or connect.plays)

    def test_changed_selection_while_waking_cancels_connect_and_relay_dispatch(self):
        for native in (True, False):
            with self.subTest(native=native):
                connect, speaker = FakeConnect(native), FakeSpeaker()
                player = service(connect, FakeStreamer(), {'room': URL}).player('room', speaker)
                player.enqueue_entries([track(1)])
                old = player.queue_page()
                def verify():
                    if ('wake',) in speaker.calls: raise BackendError('receiver changed')
                with guard_writes(verify), self.assertRaisesRegex(BackendError, 'receiver changed'):
                    player.replace(track(2).ref, 'music')
                self.assertEqual(player.queue_page(), old)
                self.assertIsNone(player.route)
                self.assertEqual(speaker.calls, [('wake',)])
                self.assertFalse(connect.plays)

    def test_managed_sleep_timer_owns_the_selection_not_the_ha_song_id(self):
        from alarm_runtime import HouseholdAlarmExecutor
        connect, speaker = FakeConnect(), FakeSpeaker()
        player = service(connect, FakeStreamer(), {'room': URL}).player('room', speaker)
        room = SimpleNamespace(attributes={'media_content_id': ''},
                               playing_bridge=lambda: player if player.active else None)
        def source(): return HouseholdAlarmExecutor.source(room)
        self.assertFalse(source())
        player.replace_entries([track(1), track(2)])
        speaker.state.update(state='playing', source='Spotify', title='Track 1')
        first = source()
        self.assertTrue(first)
        speaker.state.update(title='Track 2')
        self.assertEqual(source(), first)
        self.assertEqual(player.queue.numbers(), (2, 2))
        # Replaying the very same selection must supersede the first timer.
        player.replace_entries([track(1), track(2)])
        speaker.state.update(title='Track 1')
        second = source()
        self.assertTrue(second)
        self.assertNotEqual(first, second)
        speaker.state.update(source='Line in', title='Other')
        self.assertFalse(source())
        player.stop()
        self.assertFalse(connect.commands)

    def test_connect_is_preferred_and_sends_the_whole_queue(self):
        connect, speaker = FakeConnect(), FakeSpeaker()
        player = service(connect, FakeStreamer(), {'room': URL}).player('room', speaker)
        player.enqueue('spotify:album:%022d' % 1, 'album')
        player.select(2)
        player.play()
        self.assertIsInstance(player.route, ConnectRoute)
        self.assertEqual(connect.plays, [(URL, [track(n).ref for n in (1, 2, 3)], 1, 0, False, 'off')])
        self.assertEqual(player.position(), 0)        # the speaker has not started audio yet
        self.assertIn(('wake',), speaker.calls)
        self.assertTrue(player.active)
        self.assertEqual(player.queue.numbers(), (2, 3))

    def test_relay_when_speaker_is_not_a_connect_receiver(self):
        speaker = FakeSpeaker()
        player = service(FakeConnect(), FakeStreamer()).player('room', speaker)
        player.replace('spotify:album:%022d' % 1, 'album')
        self.assertIsInstance(player.route, RelayRoute)
        self.assertEqual(speaker.calls[-1], ('play_url', 'http://10.0.0.9:8404/relay/token.mp3'))
        self.assertEqual(player.transport(), 'TRANSITIONING')   # until the speaker connects

    def test_relay_disabled_or_unplayable_gives_a_clear_error(self):
        player = service(FakeConnect(), FakeStreamer(), relay=False).player('room', FakeSpeaker())
        with self.assertRaisesRegex(BackendError, 'cannot play'):
            player.replace('spotify:track:%022d' % 9, 'music')
        player = service(None, FakeStreamer()).player('room', FakeSpeaker(url=False))
        with self.assertRaisesRegex(BackendError, 'not a Spotify Connect speaker'):
            player.replace('spotify:track:%022d' % 9, 'music')
        player = service(None, FakeStreamer(), source=FakeSource(audio=False)).player('room', FakeSpeaker())
        with self.assertRaisesRegex(BackendError, 'sign-in'):
            player.replace('spotify:track:%022d' % 9, 'music')

    def test_discovery_matches_speaker_name(self):
        connect = FakeConnect()
        browse = lambda service, timeout: [
            {'instance': 'Bose', 'host': 'b.local', 'address': '10.0.0.147', 'port': 8200, 'txt': {'CPath': '/zc'}},
            {'instance': 'Other', 'host': 'o.local', 'address': '10.0.0.5', 'port': 1, 'txt': {'CPath': '/broken'}}]
        playback = service(connect, FakeStreamer(), discover=spotify_connect_discovery(browse, connect))
        self.assertEqual(playback.connect_url('room', ' bose '), URL)
        self.assertIsNone(playback.connect_url('room', 'Other'))
        playback.connect_urls['room'] = False
        self.assertIsNone(playback.connect_url('room', 'Bose'))

    def test_discovery_expires_hits_and_misses_per_receiver(self):
        now = [0]
        discover = mock.Mock(side_effect=[{'Bose': URL}, {'Hall': 'hall'}, {}, OSError('no network'),
                                          {'BOSE': 'new'}])
        playback = service(discover=discover)
        playback.clock = lambda: now[0]
        self.assertEqual(playback.connect_url('room', ' Bose '), URL)
        for label in ('No   room', 'no room', 'NO ROOM'):
            self.assertIsNone(playback.connect_url('missing', label))
        self.assertEqual(playback.connect_url('hall', 'Hall'), 'hall')
        self.assertEqual(discover.call_count, 2)
        now[0] += bridge_player.DISCOVERY_RETRY
        self.assertIsNone(playback.connect_url('missing', 'No room'))
        self.assertEqual(playback.connect_url('room', 'Bose'), URL)
        now[0] = bridge_player.CONNECT_CACHE
        for _ in range(2): self.assertIsNone(playback.connect_url('room', 'Bose'))
        self.assertEqual(discover.call_count, 4)
        now[0] += bridge_player.DISCOVERY_RETRY
        self.assertEqual(playback.connect_url('room', 'Bose'), 'new')

    def test_concurrent_discovery_shares_one_scan_even_for_other_names(self):
        entered, searching, finish = threading.Event(), threading.Event(), threading.Event()
        def discover():
            entered.set()
            if not finish.wait(3): raise TimeoutError()
            return {'Bose': URL}
        def clock():
            if entered.is_set(): searching.set()
            return 0
        playback = service(discover=mock.Mock(side_effect=discover))
        playback.clock = clock
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(playback.connect_url, 'room', 'Bose')
            try:
                self.assertTrue(entered.wait(2))
                other = pool.submit(playback.connect_url, 'other', 'Not here')
                self.assertTrue(searching.wait(2))
            finally:
                finish.set()
            self.assertEqual(first.result(timeout=2), URL)
            self.assertIsNone(other.result(timeout=2))
        self.assertIsNone(playback.connect_url('other', 'Not here'))
        playback.discover.assert_called_once()


class Persistence(unittest.TestCase):
    def setUp(self):
        import tempfile
        no_transition(self)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'bridge-queues.json'

    def playback(self, connect):
        playback = BridgePlayback(MediaSources([FakeSource()]), connect=connect, streamer=FakeStreamer(),
                                  connect_urls={'room': URL}, state_file=self.path, log=lambda record: None)
        self.addCleanup(playback.close)
        return playback

    def test_a_restart_resumes_the_connect_session(self):
        speaker = FakeSpeaker()
        first = self.playback(FakeConnect())
        player = first.player('room', speaker)
        player.replace('spotify:album:%022d' % 1, 'album')
        speaker.state.update(state='playing', source='SPOTIFY', title='Artist - Track 2')
        self.assertTrue(player.active)
        player.set_mode(False, 'all')
        position = player.position()
        first.close()                                       # the bridge process exits

        connect = FakeConnect()
        second = self.playback(connect)
        restored = second.player('room', speaker)
        self.assertEqual([entry.title for entry in restored.queue.snapshot()], ['Track 1', 'Track 2', 'Track 3'])
        self.assertEqual(restored.queue.numbers(), (2, 3))
        self.assertEqual(restored.queue.repeat, 'all')
        self.assertTrue(restored.active)
        self.assertEqual(restored.transport(), 'PLAYING')
        self.assertGreaterEqual(restored.position(), position)
        restored.seek(40)                                     # control works without a new Play
        self.assertEqual(connect.commands[-1][1:], ('seek_to', 40000))
        self.assertEqual(connect.plays, [])

    def test_queue_survives_without_a_session_and_bad_files_are_ignored(self):
        first = self.playback(FakeConnect())
        first.player('room', FakeSpeaker()).enqueue('spotify:album:%022d' % 1, 'album')
        first.write()
        second = self.playback(FakeConnect())
        player = second.player('room', FakeSpeaker())
        self.assertEqual(len(player.queue), 3)
        self.assertFalse(player.active)
        self.path.write_text('{"schema": 1, "rooms": {"room": {"entries": [{"source": 1}]}}}')
        third = self.playback(FakeConnect())
        self.assertEqual(len(third.player('room', FakeSpeaker()).queue), 0)
        self.path.write_text('not json')
        self.assertEqual(len(self.playback(FakeConnect()).player('room', FakeSpeaker()).queue), 0)

    def test_release_is_persisted_before_shutdown(self):
        playback = self.playback(FakeConnect())
        player = playback.player('room', FakeSpeaker())
        saved = threading.Event()
        write = playback.write
        def signal():
            write()
            saved.set()
        with mock.patch.object(playback, 'write', side_effect=signal):
            player.replace('spotify:album:x', 'album')
            self.assertTrue(saved.wait(3))
            saved.clear()
            player.release()
            self.assertTrue(saved.wait(3))
        room = json.loads(self.path.read_text())['rooms']['room']
        self.assertFalse(room['queue_selected'])
        self.assertIsNone(room['route'])
        self.assertEqual(len(room['entries']), 3)

    def test_shutdown_joins_inflight_writer_before_final_snapshot_and_teardown(self):
        connect = FakeConnect()
        connect.close = mock.Mock()
        playback = self.playback(connect)
        player = playback.player('room', FakeSpeaker())
        started, finish = threading.Event(), threading.Event()
        write = playback.write
        def delayed_write():
            if threading.current_thread() is playback.writer:
                started.set()
                if not finish.wait(4): raise TimeoutError()
            write()
        with mock.patch.object(playback, 'write', side_effect=delayed_write), ThreadPoolExecutor(1) as pool:
            player.replace('spotify:album:x', 'album')
            try:
                self.assertTrue(started.wait(2))
                closing = pool.submit(playback.close)
                self.assertTrue(playback.dirty.wait(2))
                self.assertFalse(closing.done())
                self.assertIsNotNone(player.route)
            finally:
                finish.set()
            closing.result(timeout=3)
        playback.close()
        self.assertFalse(playback.writer.is_alive())
        self.assertIsNone(player.route)
        self.assertEqual(json.loads(self.path.read_text())['rooms']['room']['route']['receiver'], RECEIVER)
        connect.close.assert_called_once()

    def test_restore_requires_current_route_and_receiver_and_live_source(self):
        speaker = FakeSpeaker()
        player = service(FakeConnect(), urls={'room': URL}).player('room', speaker)
        player.replace_entries([track(1), track(2)])
        speaker.state.update(state='playing', source='SPOTIFY', title='Track 1')
        self.assertTrue(player.active)
        saved = player.export()
        for url, receiver, source, title in (
                (False, RECEIVER, 'SPOTIFY', 'Track 1'), ('new-url', RECEIVER, 'SPOTIFY', 'Track 1'),
                (URL, 'different', 'SPOTIFY', 'Track 1'), (URL, RECEIVER, 'AUX', 'Track 1'),
                (URL, RECEIVER, 'SPOTIFY', 'Unrelated')):
            with self.subTest(url=url, receiver=receiver, source=source, title=title):
                connect = FakeConnect()
                connect.receiver_info = mock.Mock(return_value={'deviceID': receiver})
                speaker.state.update(source=source, title=title)
                other = service(connect, urls={'room': url}).player('room', speaker)
                other.restore(saved)
                self.assertIsNone(other.route)
                self.assertFalse(other.queue_selected)
                with self.assertRaises(BackendError): other.next()
                other.enqueue_entries([track(3)])
                self.assertEqual(other.queue.snapshot(), [track(1), track(2), track(3)])
                self.assertEqual((connect.plays, connect.commands), ([], []))
                if url != URL: connect.receiver_info.assert_not_called()


class TransitionEvents(unittest.TestCase):
    def test_seek_reports_transitioning_then_playing_with_an_event(self):
        # The CR100 restarts its progress bar only from the PLAYING event after a seek.
        events = threading.Semaphore(0)
        speaker = FakeSpeaker()
        player = service(FakeConnect(), FakeStreamer(), {'room': URL}).player('room', speaker,
                                                                             on_change=events.release)
        with mock.patch.object(bridge_player, 'TRANSITION', 0.2):
            player.replace('spotify:album:%022d' % 1, 'album')
            speaker.state.update(state='playing', source='SPOTIFY', title='Track 1')
            self.assertEqual(player.transport(), 'TRANSITIONING')
            while events.acquire(timeout=1):
                if player.transport() == 'PLAYING': break
            self.assertEqual(player.transport(), 'PLAYING')
            player.seek(60)
            self.assertEqual(player.transport(), 'TRANSITIONING')
            self.assertTrue(events.acquire(timeout=1))               # the immediate event
            self.assertTrue(events.acquire(timeout=2))               # the timed PLAYING event
            self.assertEqual(player.transport(), 'PLAYING')


class SlowStart(unittest.TestCase):
    def test_polls_during_a_slow_connect_start_do_not_end_the_session(self):
        # The first Play after a restart signs in to Spotify (9 s on the Pi) while the
        # controller keeps polling position from other threads.
        gate, entered = threading.Event(), threading.Event()
        connect = FakeConnect()
        original = connect.play_list
        def slow(*args, **kwargs):
            entered.set(); gate.wait(5)
            return original(*args, **kwargs)
        connect.play_list = slow
        player = service(connect, FakeStreamer(), {'room': URL}).player('room', FakeSpeaker())
        player.enqueue('spotify:album:%022d' % 1, 'album')
        worker = threading.Thread(target=player.play)
        worker.start()
        self.assertTrue(entered.wait(5))
        results = []
        poller = threading.Thread(target=lambda: results.append(player.active))
        poller.start()
        for _ in range(3): results.append(player.active)       # unlocked readers during the start
        gate.set(); worker.join(5); poller.join(5)
        self.assertTrue(player.active)
        self.assertIsInstance(player.route, ConnectRoute)
        self.assertIn('seek', player.capabilities())


def no_transition(case):
    patcher = mock.patch.object(bridge_player, 'TRANSITION', 0)
    patcher.start(); case.addCleanup(patcher.stop)


class ConnectControl(unittest.TestCase):
    def setUp(self):
        no_transition(self)
        self.connect, self.speaker = FakeConnect(), FakeSpeaker()
        self.player = service(self.connect, FakeStreamer(), {'room': URL}).player('room', self.speaker)
        self.player.replace('spotify:album:%022d' % 1, 'album')

    def test_transport_goes_to_the_receiver(self):
        self.player.next()
        self.player.pause()
        self.player.seek(30)
        self.player.set_mode(True, 'all')
        self.assertEqual([c[1:] for c in self.connect.commands], [
            ('skip_next', None), ('pause', None), ('seek_to', 30000), ('set_shuffling_context', True),
            ('set_repeating_context', True), ('set_repeating_track', False)])
        self.assertEqual(self.player.queue.numbers(), (2, 3))

    def test_speaker_reports_drive_cursor_and_takeover_ends_session(self):
        self.speaker.state.update(state='playing', source='SPOTIFY', title='Track 3', artist='Artist')
        self.assertEqual(self.player.transport(), 'PLAYING')
        self.assertEqual(self.player.queue.numbers(), (3, 3))
        self.assertEqual(self.player.track()[0], 'Track 3')
        self.speaker.state.update(title='Artist - Track 2')       # SoundTouch style
        self.assertTrue(self.player.active)                       # reads follow the speaker
        self.assertEqual(self.player.queue.numbers(), (2, 3))
        self.assertEqual(self.player.track()[:2], ('Track 2', 'Artist'))
        later = bridge_player.time.monotonic() + 30
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            self.assertGreaterEqual(self.player.position(), 27)  # no reported position: track clock
        self.speaker.state.update(source='AUX')
        self.assertTrue(self.player.active)                       # a short gap is tolerated
        with mock.patch.object(bridge_player, 'LOST_GRACE', 0):
            self.assertFalse(self.player.active)
        self.assertIsNone(self.player.route)
        self.assertEqual(len(self.player.queue), 3)    # the queue survives another source

    def test_slow_speaker_reports_do_not_end_a_new_session(self):
        # A SoundTouch waking from standby: HA shows "unknown", then its old source, for a while.
        self.speaker.state.update(available=False, state='unknown', source='BLUETOOTH', title='')
        self.assertTrue(self.player.active)
        self.assertEqual(self.player.transport(), 'PLAYING')
        later = bridge_player.time.monotonic() + 20
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            self.speaker.state.update(available=True, state='playing', title='Old Song')
            self.assertTrue(self.player.active)
            self.assertGreaterEqual(self.player.position(), 17)
            self.assertEqual(self.player.track()[0], 'Track 1')    # not the stale title
            self.player.seek(90)
            self.assertEqual(self.connect.commands[-1][1:], ('seek_to', 90000))
            self.assertEqual(round(self.player.position()), 90)   # counts once the speaker starts
            self.speaker.state.update(title='Artist - Track 1')
            self.assertTrue(self.player.active)
            self.assertTrue(self.player.route.confirmed)
            self.assertEqual(round(self.player.position()), 90)    # same track: clock kept
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later + 61):
            self.assertTrue(self.player.active)                   # confirmed sessions do not time out

    def test_autoplay_setting_and_tracks_past_the_queue(self):
        self.assertFalse(self.connect.autoplay)
        connect, speaker = FakeConnect(), FakeSpeaker()
        player = service(connect, FakeStreamer(), {'room': URL}, autoplay=lambda: True).player('room', speaker)
        player.replace('spotify:album:%022d' % 1, 'album')
        self.assertTrue(connect.autoplay)
        speaker.state.update(state='playing', source='SPOTIFY', title='Artist - Track 3')
        self.assertTrue(player.active)
        later = bridge_player.time.monotonic() + 100
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            speaker.state.update(title='Someone - Related Song', artist='Someone')   # Spotify Autoplay
            self.assertTrue(player.active)
            self.assertEqual(player.queue.numbers(), (3, 3))
            self.assertEqual(player.track()[:2], ('Related Song', 'Someone'))
            self.assertLess(player.position(), 1)                  # a new track: clock restarted
            self.assertIn('next', player.capabilities())
            plays = len(connect.plays)
            state = SimpleNamespace(track=SimpleNamespace(uri=track(4).ref, metadata={'title': 'Related Song'}),
                                    next_tracks=[], prev_tracks=[], queue_revision='revision')
            cluster = SimpleNamespace(active_device_id='different', player_state=state)
            connect.queue_state = lambda: cluster
            connect.queue_command = mock.Mock()
            with self.assertRaises(BackendError): player.enqueue(track(9).ref, 'music')
            self.assertEqual(len(player.queue), 3)
            connect.queue_command.assert_not_called()
            cluster.active_device_id = RECEIVER
            player.enqueue('spotify:track:%022d' % 9, 'music')     # Add to Queue does not interrupt
            self.assertEqual(len(connect.plays), plays)
            self.assertEqual(player.queue.numbers(), (3, 4))
            args, kwargs = connect.queue_command.call_args
            self.assertEqual(args, (RECEIVER, 'set_queue'))
            self.assertEqual(kwargs['queue_revision'], 'revision')
            self.assertEqual(kwargs['next_tracks'][0]['uri'], track(9).ref)
            player.select(4)                                       # Play Now does
            self.assertEqual(connect.plays[-1][2], 3)
            player.play()                                          # ...and its Play adds no restart
            self.assertEqual(len(connect.plays), plays + 1)

    def test_remove_one_duplicate_during_connect_autoplay_after_restart(self):
        connect, speaker = FakeConnect(), FakeSpeaker()
        playback = service(connect, FakeStreamer(), {'room': URL}, autoplay=lambda: True)
        player = playback.player('room', speaker)
        player.replace('spotify:album:a', 'album')
        speaker.state.update(state='playing', source='SPOTIFY', title='Track 3')
        self.assertTrue(player.active)
        speaker.state.update(title='Related Song')
        state = SimpleNamespace(track=SimpleNamespace(uri=track(4).ref, metadata={'title': 'Related Song'}),
                                next_tracks=[], prev_tracks=[], queue_revision='rev')
        connect.queue_state = lambda: SimpleNamespace(active_device_id=RECEIVER, player_state=state)
        connect.queue_command = mock.Mock()
        duplicate = track(9)
        player.enqueue_entries([duplicate, duplicate])
        added = connect.queue_command.call_args.kwargs['next_tracks']
        self.assertNotEqual(added[0]['uid'], added[1]['uid'])
        restored = playback.player('restored', speaker)
        restored.restore(json.loads(json.dumps(player.export())))
        state.next_tracks = [SimpleNamespace(**row) for row in added]
        with mock.patch('spotify_up_next.set_up_next') as update:
            restored.remove(4)
            self.assertEqual(update.call_args.args[-1], [state.next_tracks[1]])
        self.assertEqual(len(restored.queue), 4)

    def test_connect_never_arms_a_finite_context_or_changes_repeat_on_failure(self):
        self.player.service.autoplay = lambda: True
        self.assertIsNone(self.player.autoplay_status())
        self.player.replace('spotify:album:a', 'album')
        self.assertEqual(self.player.autoplay_status(), 'armed')
        self.player.set_mode(False, 'one')
        self.assertIsNone(self.player.autoplay_status())
        with mock.patch.object(self.connect, 'command', side_effect=BackendError('rejected')):
            with self.assertRaises(BackendError):
                self.player.set_mode(True, 'all')
        self.assertEqual(self.player.queue.repeat, 'one')
        self.assertFalse(self.player.queue.shuffle)

    def test_autoplay_status_follows_the_queue_and_tracks_past_it(self):
        connect, speaker = FakeConnect(), FakeSpeaker()
        player = service(connect, FakeStreamer(), {'room': URL}, autoplay=lambda: True).player('room', speaker)
        self.assertIsNone(player.autoplay_status())                     # nothing playing
        player.replace('spotify:album:%022d' % 1, 'album')
        speaker.state.update(state='playing', source='SPOTIFY', title='Artist - Track 3')
        self.assertEqual(player.autoplay_status(), 'armed')
        later = bridge_player.time.monotonic() + 100
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            speaker.state.update(title='Someone - Related Song', artist='Someone')
            self.assertEqual(player.autoplay_status(), 'active')
            speaker.state.update(title='Artist - Track 2', artist='Artist')  # back on the queue
            self.assertEqual(player.autoplay_status(), 'armed')

    def test_relay_without_recommendation_provider_does_not_report_autoplay(self):
        speaker = FakeSpeaker()
        player = service(None, FakeStreamer(), {}, autoplay=lambda: True).player('room', speaker)
        player.replace('spotify:album:%022d' % 1, 'album')
        self.assertEqual(player.route.name, 'relay')
        self.assertIsNone(player.autoplay_status())

    def test_late_track_reports_keep_the_clock(self):
        self.speaker.state.update(state='playing', source='SPOTIFY', title='Track 1', duration=180)
        self.assertTrue(self.player.active)
        start = bridge_player.time.monotonic()
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=start + 30):
            self.player.next()                                     # clock restarts at the command
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=start + 40):
            self.speaker.state.update(title='Track 2')             # reported 10 s later
            self.assertTrue(self.player.active)
            self.assertAlmostEqual(self.player.position(), 8, delta=0.5)
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=start + 40 + 175):
            self.assertAlmostEqual(self.player.position(), 3, delta=0.5)   # ran out: next track
            self.speaker.state.update(title='Track 3', duration=200)
            self.assertTrue(self.player.active)
            self.assertAlmostEqual(self.player.position(), 3, delta=0.5)   # its late report keeps it

    def test_commanded_pause_shows_before_the_speaker_reports_it(self):
        self.speaker.state.update(state='playing', source='SPOTIFY', title='Track 1')
        self.assertEqual(self.player.transport(), 'PLAYING')
        self.player.pause()
        self.speaker.state['state'] = 'playing'                   # Home Assistant has not polled yet
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        position = self.player.position()
        later = bridge_player.time.monotonic() + 5
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            self.assertEqual(self.player.position(), position)    # frozen while paused
        self.speaker.state['state'] = 'paused'
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.player.play()                                        # resume
        self.assertEqual(self.connect.commands[-1][1], 'resume')
        self.assertEqual(self.player.transport(), 'PLAYING')

    def test_unconfirmed_session_ends_after_waiting(self):
        self.speaker.state.update(state='playing', source='BLUETOOTH', title='Phone Song')
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=bridge_player.time.monotonic() + 61):
            self.assertFalse(self.player.active)

    def test_adding_while_playing_restarts_list_in_place(self):
        self.speaker.state.update(state='playing', source='SPOTIFY', title='Track 2', position=42)
        self.player.enqueue('spotify:track:%022d' % 9, 'music')
        url, uris, index, position, *_ = self.connect.plays[-1]
        self.assertEqual((len(uris), index, position), (4, 1, 42000))

    def report(self, n=1, position=27):
        self.speaker.state.update(state='playing', source='SPOTIFY', title=track(n).title, position=position)
        self.assertTrue(self.player.active)

    def test_clear_rejects_a_changed_queue_before_touching_the_receiver(self):
        self.report()
        _, version = self.player.queue_page()
        self.player.enqueue_entries([track(4)], as_next=True)
        snapshot, current = self.player.queue_page()
        with mock.patch.object(self.player, '_stop_owned') as stop:
            with self.assertRaises(BackendError): self.player.clear(revision=version)
            stop.assert_not_called()
        self.assertEqual(self.player.queue_page(), (snapshot, current))
        self.player.clear(revision=current)
        self.assertEqual(self.player.queue.snapshot(), [])

    def test_remove_rejects_old_page_before_sync_or_receiver_writes(self):
        self.report()
        rows, version = self.player.queue_page()
        self.player.enqueue_entries([track(4)], as_next=True)
        self.assertEqual(rows, [track(1), track(2), track(3)])
        with mock.patch.object(self.speaker, 'snapshot', side_effect=AssertionError('late revision check')):
            with self.assertRaisesRegex(BackendError, 'Queue changed'):
                self.player.remove(2, revision=version)
        self.assertEqual(len(self.connect.plays), 2)
        rows, version = self.player.queue_page()
        self.assertEqual(rows[1], track(4))
        self.player.remove(2, revision=version)
        self.assertEqual(self.player.queue.snapshot(), [track(1), track(2), track(3)])

    def test_pending_next_and_seek_survive_consecutive_edits_until_report(self):
        self.report(1, 42)
        self.player.next()
        self.assertEqual(self.player.track()[0], 'Track 2')
        self.player.enqueue_entries([track(4)], as_next=True)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(n).ref for n in (1, 2, 4, 3)], 1, 0))
        self.player.seek(105)
        self.speaker.state.update(position=42.25)
        self.player.remove(1)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(n).ref for n in (2, 4, 3)], 0, 105000))
        self.report(2, 106)
        self.assertEqual(self.player.position(), 106)
        self.player.seek(12)
        self.player.enqueue_entries([track(5)])
        self.assertEqual(self.connect.plays[-1][2:4], (0, 12000))
        self.report(3, 71)                   # an external jump supersedes the pending seek
        self.assertEqual((self.player.queue.current, self.player.position()), (track(3), 71))

    def test_return_to_skipped_track_wins_after_report_grace(self):
        self.report(1, 42)
        self.player.next()
        self.report(1, 3)
        self.assertEqual(self.player.track()[0], 'Track 2')
        later = bridge_player.time.monotonic() + 90
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=later):
            self.assertEqual((self.player.track()[0], self.player.position()), ('Track 1', 3))
            self.player.enqueue_entries([track(4)])
            self.assertEqual(self.connect.plays[-1][2:4], (0, 3000))

    def test_distinct_external_jump_without_position_does_not_inherit_seek(self):
        now = bridge_player.time.monotonic()
        for acknowledged in (False, True):
            with self.subTest(acknowledged=acknowledged), mock.patch.object(bridge_player.time, 'monotonic', return_value=now):
                self.player.replace_entries([track(1), track(2), track(3)])
                self.report(1, 42)
                self.player.seek(105)
                if acknowledged: self.report(1, 105)
                self.report(3, 0)
                self.player.enqueue_entries([track(4)])
                self.assertEqual(self.connect.plays[-1][2:4], (2, 0))

    def test_track_uri_takes_precedence_over_stale_title_during_skip(self):
        self.report(1, 42)
        self.player.next()
        self.speaker.state.update(content_id=track(3).ref, position=4)
        self.assertEqual((self.player.track()[0], self.player.position()), ('Track 3', 4))
        self.assertEqual(self.player.queue.current, track(3))

    def test_clear_does_not_pause_an_unrelated_uri_with_no_title(self):
        for pending, uri in ((False, track(9).ref), (True, track(9).ref), (True, 'spotify:playlist:other')):
            with self.subTest(pending=pending, uri=uri):
                self.speaker.state.update(content_id=track(1).ref)
                self.player.replace_entries([track(1), track(2)])
                self.report()
                if pending: self.player.next()
                self.speaker.state.update(content_id=uri, title='')
                before = list(self.connect.commands)
                self.player.clear()
                self.assertEqual(self.connect.commands, before)
                self.assertFalse(self.player.queue_selected)
                self.assertEqual(len(self.player.queue), 0)

    def test_unconfirmed_receiver_rejects_commands_after_an_unrelated_spotify_report(self):
        self.speaker.state.update(state='playing', source='SPOTIFY', title='', content_id=track(9).ref)
        for command, args in (('pause', ()), ('next', ()), ('previous', ()), ('seek', (55,))):
            with self.subTest(command=command), self.assertRaisesRegex(BackendError, 'playback changed'):
                getattr(self.player, command)(*args)
        self.assertFalse(self.connect.commands)
        self.assertEqual(self.player.queue.current, track(1))

    def test_guard_rechecks_active_enqueue_after_preparing_receiver_command(self):
        self.report()
        old = self.player.queue_page()
        preparing = self.player.service.autoplay = mock.Mock(return_value=False)
        def verify():
            if preparing.called: raise BackendError('receiver changed')
        with guard_writes(verify), self.assertRaisesRegex(BackendError, 'receiver changed'):
            self.player.enqueue(track(4).ref, 'music')
        self.assertEqual(self.player.queue_page(), old)
        self.assertEqual(len(self.connect.plays), 1)
        self.assertIsNone(self.player.route.uncertain)

    def test_delayed_intermediate_skip_does_not_reverse_a_second_next(self):
        self.report(1, 32)
        self.player.next()
        self.player.next()
        self.report(2, 1)
        self.assertEqual(self.player.track()[0], 'Track 3')
        self.player.enqueue_entries([track(4)], as_next=True)
        self.assertEqual(self.connect.plays[-1][2:4], (2, 0))
        self.report(3, 4)
        self.assertEqual(self.player.position(), 4)
        self.report(2, 90)
        self.assertEqual(self.player.queue.current, track(2))

    def test_same_title_occurrences_keep_new_cursor_while_position_is_stale(self):
        self.player.replace_entries([track(1), track(1), track(2)])
        self.report(1, 42)
        self.player.next()
        self.player.enqueue_entries([track(3)], as_next=True)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(n).ref for n in (1, 1, 3, 2)], 1, 0))
        self.report(1, 3)
        self.assertEqual((self.player.queue.numbers(), self.player.position()), ((2, 4), 3))

    def test_rejected_live_edits_preserve_list_cursor_permutation_and_retry(self):
        self.report(2, 42)
        self.player.set_mode(True, 'off')
        old, version = self.player.queue, self.player.queue.version
        before = old.export()
        with mock.patch.object(self.connect, 'play_list', side_effect=BackendError('rejected')):
            for edit in (lambda: self.player.enqueue_entries([track(4)], as_next=True),
                         lambda: self.player.remove(2), lambda: self.player.select(3)):
                with self.assertRaisesRegex(BackendError, 'rejected'): edit()
                self.assertIs(self.player.queue, old)
                self.assertEqual((old.export(), old.version), (before, version))
                self.assertEqual(self.player.position(), 42)
                self.assertIsNone(self.player.route.uncertain)
        self.player.enqueue_entries([track(4)], as_next=True)
        self.assertEqual(self.player.queue.snapshot().count(track(4)), 1)
        self.assertEqual(self.player.queue.version, version + 1)

    def test_lost_append_reply_requires_matching_receiver_evidence_before_retry(self):
        self.report()
        old = self.player.queue_page()
        with mock.patch.object(self.connect, 'play_list', side_effect=TimeoutError()) as send:
            with self.assertRaises(TimeoutError): self.player.enqueue_entries([track(4)])
            with self.assertRaises(BackendError): self.player.enqueue_entries([track(4)])
            self.assertEqual(self.player.queue_page(), old)
            state = SimpleNamespace(track=track_uri(1), prev_tracks=[], next_tracks=[track_uri(n) for n in (2, 3, 4)],
                                    queue_revision='changed')
            cluster = SimpleNamespace(active_device_id='other', player_state=state)
            self.connect.queue_state = lambda: cluster
            with self.assertRaises(BackendError): self.player.enqueue_entries([track(4)])
            self.assertEqual(self.player.queue_page(), old)
            cluster.active_device_id = RECEIVER
            with self.assertRaisesRegex(BackendError, 'applied'): self.player.enqueue_entries([track(4)])
            self.assertEqual(self.player.queue_page(), (old[0] + [track(4)], old[1] + 1))
            send.assert_called_once()

    def test_lost_remove_reply_distinguishes_unchanged_list_from_applied_edit(self):
        self.report(2, 41)
        with mock.patch.object(self.connect, 'play_list', side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError): self.player.remove(2)
        state = SimpleNamespace(track=track_uri(2), prev_tracks=[track_uri(1)], next_tracks=[track_uri(3)],
                                queue_revision='old')
        self.connect.queue_state = lambda: SimpleNamespace(active_device_id=RECEIVER, player_state=state)
        self.player.remove(2)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(1).ref, track(3).ref], 1, 0))
        self.assertEqual(self.player.track()[0], 'Track 3')

    def test_acknowledged_remove_does_not_adopt_removed_rows_stale_offset(self):
        self.report(2, 41)
        with mock.patch.object(self.connect, 'play_list', side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError): self.player.remove(2)
        state = SimpleNamespace(track=track_uri(3), prev_tracks=[track_uri(1)], next_tracks=[], queue_revision='new')
        self.connect.queue_state = lambda: SimpleNamespace(active_device_id=RECEIVER, player_state=state)
        now = bridge_player.time.monotonic()
        with mock.patch.object(bridge_player.time, 'monotonic', return_value=now):
            with self.assertRaisesRegex(BackendError, 'applied'): self.player.remove(2)
            self.assertEqual((self.player.track()[0], self.player.position()), ('Track 3', 0))
        self.report(3, 7)
        self.assertEqual(self.player.position(), 7)
        self.assertEqual(len(self.connect.plays), 1)

    def test_up_next_timeout_matches_occurrences_and_never_resends_duplicate_songs(self):
        self.player.service.autoplay = lambda: True
        self.player.replace_entries([track(1)])
        self.report()
        self.speaker.state.update(title='Related')
        state = SimpleNamespace(track=SimpleNamespace(uri=track(7).ref, metadata={'title': 'Related'}),
                                next_tracks=[], prev_tracks=[], queue_revision='old')
        self.connect.queue_state = lambda: SimpleNamespace(active_device_id=RECEIVER, player_state=state)
        self.connect.queue_command = mock.Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError): self.player.enqueue_entries([track(2), track(2)])
        self.assertEqual(self.player.queue.snapshot(), [track(1)])
        added = self.connect.queue_command.call_args.kwargs['next_tracks']
        state.queue_revision = 'changed'
        state.next_tracks = [SimpleNamespace(**row) for row in added]
        with self.assertRaisesRegex(BackendError, 'applied'): self.player.enqueue_entries([track(2), track(2)])
        self.assertEqual(self.player.queue.snapshot(), [track(1), track(2), track(2)])
        self.assertEqual(self.player.route.pending_uids, {2: added[0]['uid'], 3: added[1]['uid']})
        self.connect.queue_command.assert_called_once()

    def test_autoplay_needs_a_matching_receiver_to_stop_an_outside_track(self):
        self.player.service.autoplay = lambda: True
        self.player.replace_entries([track(1)])
        self.report()
        self.speaker.state.update(title='Other song')
        state = SimpleNamespace(track=SimpleNamespace(uri=track(7).ref, metadata={'title': 'Other song'}),
                                queue_revision='revision')
        self.connect.queue_state = lambda: SimpleNamespace(active_device_id='other', player_state=state)
        self.player.clear()
        self.assertEqual(self.connect.commands, [])
        self.assertEqual(len(self.player.queue), 0)

    def test_clear_and_stop_never_pause_a_foreign_source_even_inside_grace(self):
        for source, title in [('AUX', 'Track 1'), ('SPOTIFY', 'Other selection')]:
            for action in ('clear', 'stop'):
                with self.subTest(source=source, action=action):
                    self.speaker.state.update(source='', title='', state='idle')
                    self.player.replace_entries([track(1), track(2)])
                    self.report()
                    self.speaker.state.update(source=source, title=title)
                    getattr(self.player, action)()
                    self.assertFalse(self.player.queue_selected)
                    self.assertIsNone(self.player.route)
                    self.assertFalse(self.connect.commands)
                    self.assertEqual(len(self.player.queue), 0 if action == 'clear' else 2)

    def test_outside_title_expires_but_a_transient_mismatch_can_recover(self):
        self.report()
        self.speaker.state.update(title='Other selection')
        self.assertTrue(self.player.active)
        self.report(2, 17)
        with mock.patch.object(bridge_player, 'LOST_GRACE', 0):
            self.assertTrue(self.player.active)
            self.speaker.state.update(title='Some external song')
            self.assertFalse(self.player.active)
        self.assertFalse(self.player.queue_selected)
        self.assertEqual(self.player.queue.current, track(2))

    def test_interrupted_route_reads_do_not_dereference_a_released_queue(self):
        for operation, fallback in [('position', 0), ('track', None), ('transport', 'STOPPED')]:
            with self.subTest(operation=operation):
                self.player.replace_entries([track(1), track(2)])
                self.report()
                entered, finish = threading.Event(), threading.Event()
                original = self.player.route.sync
                def delayed(snapshot):
                    if threading.current_thread() is not threading.main_thread():
                        entered.set()
                        if not finish.wait(3): raise TimeoutError()
                    original(snapshot)
                with mock.patch.object(self.player.route, 'sync', side_effect=delayed), ThreadPoolExecutor(1) as pool:
                    worker = pool.submit(getattr(self.player, operation))
                    try:
                        self.assertTrue(entered.wait(2))
                        self.player.clear()
                    finally:
                        finish.set()
                    self.assertEqual(worker.result(timeout=2), fallback)

    def test_turning_shuffle_off_during_recommendations_sends_all_mode_commands(self):
        self.player.service.autoplay = lambda: True
        self.player.replace_entries([track(1), track(2)])
        self.report(2)
        self.player.set_mode(True, 'off')
        self.speaker.state.update(title='Related')
        state = SimpleNamespace(track=SimpleNamespace(uri=track(7).ref, metadata={'title': 'Related'}),
                                next_tracks=[], prev_tracks=[], queue_revision='revision')
        self.connect.queue_state = lambda: SimpleNamespace(active_device_id=RECEIVER, player_state=state)
        self.connect.queue_command = mock.Mock()
        self.player.enqueue_entries([track(4)], as_next=True)
        self.assertTrue(self.player.queue.explicit_order)
        self.connect.commands.clear()
        self.player.set_mode(False, 'one')
        self.assertEqual([cmd[1:] for cmd in self.connect.commands], [
            ('set_shuffling_context', False), ('set_repeating_context', False), ('set_repeating_track', True)])
        self.assertEqual(len(self.connect.plays), 2)

    def test_remove_current_uses_old_occurrence_before_edit(self):
        for row, index in [(1, 0), (2, 1), (3, 1)]:
            with self.subTest(row=row):
                self.speaker.state.update(title='')
                self.player.replace('spotify:album:a', 'album')
                self.report(row)
                self.player.remove(row)
                self.assertEqual(self.connect.plays[-1][1:4],
                                 ([track(i).ref for i in (1, 2, 3) if i != row], index, 0))
                self.assertEqual(self.player.queue.numbers(), (index + 1, 2))
                self.assertEqual(self.player.track()[0], self.player.queue.current.title)

    def test_remove_duplicate_preserves_selected_occurrence(self):
        with mock.patch.object(self.player.service.sources, 'expand', return_value=[track(1), track(2), track(1)]):
            self.player.replace('spotify:album:a', 'album')
        self.player.select(3)
        self.report()
        self.player.remove(1)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(2).ref, track(1).ref], 1, 27000))
        self.player.remove(2)
        self.assertEqual(self.connect.plays[-1][1:4], ([track(2).ref], 0, 0))
        self.player.remove(1)
        self.assertEqual(self.connect.commands[-1][1], 'pause')

    def test_edit_during_autoplay_does_not_restart(self):
        self.player.service.autoplay = lambda: True
        self.connect.plays.clear()
        self.player.replace('spotify:album:a', 'album')
        self.report(3)
        self.speaker.state.update(title='Related')
        self.player.remove(3)
        self.assertEqual(len(self.connect.plays), 1)
        self.assertEqual(self.player.autoplay_status(), 'active')

    def test_paused_select_survives_stale_reports_and_restart(self):
        self.report()
        self.player.pause()
        self.speaker.state.update(state='paused')
        self.player.select(3)
        self.assertEqual(self.player.track()[0], 'Track 3')
        self.assertEqual(self.player.position(), 0)
        self.assertIsNone(self.player.route.uncertain)
        restored = self.player.service.player('restored', self.speaker)
        restored.restore(self.player.export())
        self.assertEqual(restored.track()[0], 'Track 3')
        self.assertEqual(len(self.connect.plays), 1)
        restored.play()
        self.assertEqual(self.connect.plays[-1][2:4], (2, 0))
        self.speaker.state.update(state='playing')
        self.assertEqual(restored.track()[0], 'Track 3')
        self.assertEqual([cmd[1] for cmd in self.connect.commands], ['pause'])

    def test_paused_append_and_remove_before_current_keep_position(self):
        self.report(2)
        self.player.pause()
        self.player.enqueue('spotify:track:b', 'music')
        self.player.remove(1)
        self.assertEqual(self.player.track()[0], 'Track 2')
        self.assertEqual(len(self.connect.plays), 1)
        self.player.play()
        self.assertEqual(self.connect.plays[-1][1:4], ([track(i).ref for i in (2, 3, 9)], 0, 27000))

    def test_paused_navigation_edits_only_the_deferred_list_until_play(self):
        self.report(2)
        self.player.pause()
        self.speaker.state.update(state='paused')
        self.player.remove(2)
        self.player.enqueue_entries([track(4)])
        self.player.previous()
        self.assertEqual(self.player.queue.current, track(1))
        self.player.next()
        self.assertEqual(self.player.queue.current, track(3))
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.assertEqual([cmd[1] for cmd in self.connect.commands], ['pause'])
        self.assertEqual(len(self.connect.plays), 1)
        self.player.play()
        self.assertEqual(self.connect.plays[-1][1:4], ([track(i).ref for i in (1, 3, 4)], 1, 0))

    def test_paused_shuffled_play_next_sends_fixed_order_then_restores_visible_order(self):
        self.report(2)
        self.player.set_mode(True, 'off')
        self.player.pause()
        self.player.enqueue('spotify:track:b', 'music', as_next=True)
        self.assertEqual(len(self.connect.plays), 1)
        self.player.play()
        _, refs, offset, position, shuffle, _ = self.connect.plays[-1]
        self.assertEqual(refs[offset:offset + 2], [track(2).ref, track(9).ref])
        self.assertEqual(position, 27000)
        self.assertFalse(shuffle)
        self.assertTrue(self.player.queue.shuffle)
        self.player.set_mode(False, 'off')
        self.assertEqual(self.connect.plays[-1][1:3], ([track(i).ref for i in (1, 2, 9, 3)], 1))

    def test_paused_remove_current_retries_rejected_play(self):
        self.report(2)
        self.player.pause()
        self.player.remove(2)
        with mock.patch.object(self.connect, 'play_list', side_effect=BackendError('rejected')):
            with self.assertRaises(BackendError): self.player.play()
        self.assertEqual(self.player.track()[0], 'Track 3')
        self.player.play()
        self.assertEqual(self.connect.plays[-1][1:4], ([track(1).ref, track(3).ref], 1, 0))

    def test_rejected_replacement_preserves_active_session(self):
        self.report(2)
        old, route = self.player.queue, self.player.route
        version = old.version
        with mock.patch.object(self.connect, 'play_list', side_effect=BackendError('rejected')):
            with self.assertRaises(BackendError): self.player.replace('spotify:track:x', 'music')
        self.assertIs(self.player.queue, old)
        self.assertIs(self.player.route, route)
        self.assertEqual(old.version, version)
        self.assertEqual(old.numbers(), (2, 3))
        self.assertTrue(self.player.queue_selected)
        self.player.pause()
        self.assertEqual(self.connect.commands[-1][:2], (RECEIVER, 'pause'))

    def test_unavailable_route_and_invalid_replacement_keep_working_queue(self):
        self.report(2)
        previous = self.player.queue.export()
        with mock.patch.object(self.player.service.sources, 'expand', return_value=[track(1)] * 1001):
            with self.assertRaises(ValueError): self.player.replace('spotify:album:a', 'album')
        with mock.patch.object(self.player.service, 'connect_available', return_value=False):
            self.speaker.url_ok = False
            with self.assertRaises(BackendError): self.player.replace('spotify:track:x', 'music')
        self.assertEqual(self.player.queue.export(), previous)
        self.assertTrue(self.player.active)
        self.assertEqual(len(self.connect.plays), 1)

    def test_failed_replacement_does_not_adopt_an_existing_autoplay_title(self):
        self.player.service.autoplay = lambda: True
        self.connect.plays.clear()
        self.player.replace('spotify:album:a', 'album')
        self.report(3)
        self.speaker.state.update(title='Single')
        self.assertEqual(self.player.autoplay_status(), 'active')
        with mock.patch.object(self.connect, 'play_list', side_effect=BackendError('rejected')):
            with self.assertRaises(BackendError): self.player.replace('spotify:track:x', 'music')
        self.assertEqual(self.player.autoplay_status(), 'active')
        self.assertEqual(self.player.queue.numbers(), (3, 3))

    def test_replacement_timeout_followed_by_confirmed_new_song(self):
        self.player.service.autoplay = lambda: True
        self.connect.plays.clear()
        self.player.replace('spotify:album:a', 'album')
        self.report()
        with mock.patch.object(self.connect, 'play_list', side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError): self.player.replace('spotify:track:x', 'music')
        self.assertEqual(self.player.track()[0], 'Track 1')
        self.speaker.state.update(title='Single')
        self.assertEqual(self.player.track()[0], 'Single')
        self.assertEqual(self.player.queue.numbers(), (1, 1))
        self.assertEqual(self.player.autoplay_status(), 'armed')

    def test_release_keeps_queue_but_not_play(self):
        self.player.release()
        self.assertFalse(self.player.active)
        self.assertFalse(self.player.queue_selected)
        self.assertEqual(self.player.capabilities(), frozenset(('play',)))


class RelayFeed(unittest.TestCase):
    def setUp(self):
        no_transition(self)
        self.source, self.speaker = FakeSource(), FakeSpeaker()
        self.player = service(None, FakeStreamer(), source=self.source).player('room', self.speaker)
        self.player.replace('spotify:album:%022d' % 1, 'album')
        self.route = self.player.route

    def station(self, on_fetch=None):
        self.player.service.autoplay = lambda: True
        def batch(**kwargs):
            if on_fetch: on_fetch()
            return [track(1).ref, track(9).ref]
        self.player.service.connect = mock.Mock()
        self.player.service.connect.recommendation_stream.return_value.next_batch.side_effect = batch
        self.player.select(3)

    def test_relay_continues_outside_queue_and_honors_repeat_and_explicit_next(self):
        self.station()
        self.assertEqual(self.player.autoplay_status(), 'armed')
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.autoplay_status(), 'active')
        self.assertEqual(self.player.track()[0], 'Single')
        self.assertEqual(len(self.player.queue), 3)
        self.player.set_mode(False, 'one')
        self.assertIsNone(self.player.autoplay_status())
        self.player.enqueue_entries([track(5)], as_next=True)
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Single')
        self.player.next()
        self.assertEqual(self.player.track()[0], 'Track 5')

    def test_relay_repeat_all_wraps_and_repeat_one_stays_without_recommendations(self):
        self.station()
        self.player.set_mode(False, 'one')
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Track 3')
        self.player.set_mode(False, 'all')
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Track 1')
        self.player.service.connect.recommendation_stream.assert_not_called()

    def test_relay_enqueue_during_lookup_wins(self):
        self.station(lambda: self.player.enqueue_entries([track(7)]))
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Track 7')

    def test_relay_shuffle_during_recommendation_cannot_replay_history(self):
        self.station()
        self.route.finished(self.route.segment().generation)
        self.player.set_mode(True, 'off')
        self.player.enqueue_entries([track(5), track(6)])
        self.player.enqueue_entries([track(5)], as_next=True)
        self.player.remove(5)
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Track 5')
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.player.track()[0], 'Track 6')
        self.player.service.autoplay = lambda: False
        self.assertNotIn('next', self.player.capabilities())
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.route.state, 'STOPPED')

    def test_relay_stop_during_lookup_wins(self):
        self.station(self.player.stop)
        self.route.finished(self.route.segment().generation)
        self.assertEqual(self.route.state, 'STOPPED')
        self.assertIsNone(self.route.segment())

    def test_segments_follow_the_queue_and_end_after_last_track(self):
        segment = self.route.segment()
        self.assertEqual(self.source.opened, [track(1).ref])
        self.assertEqual(self.player.transport(), 'PLAYING')
        self.route.progress(segment.generation, 12.5)
        self.assertEqual(self.player.position(), 12.5)
        self.route.finished(segment.generation)
        self.assertEqual(self.player.queue.numbers(), (2, 3))
        segment = self.route.segment()
        self.assertEqual(segment.start, 0)
        self.route.finished(segment.generation - 1)              # stale: ignored
        self.assertEqual(self.player.queue.numbers(), (2, 3))
        self.player.next()
        self.route.finished(self.route.segment().generation)
        self.assertIsNone(self.route.segment())
        self.assertEqual(self.route.state, 'STOPPED')

    def test_seek_and_previous_restart_audio(self):
        segment = self.route.segment()
        self.player.seek(60)
        self.assertNotEqual(self.route.generation, segment.generation)
        self.assertEqual(self.route.segment().start, 60)
        self.player.previous()                     # >3 s in: restart the track
        self.assertEqual(self.player.queue.numbers(), (1, 3))
        self.assertEqual(self.route.segment().start, 0)

    def test_pause_and_resume_reconnects_when_speaker_dropped_stream(self):
        self.route.segment()
        self.player.pause()
        self.assertEqual(self.speaker.calls[-1], ('pause',))
        self.route.disconnected()
        self.player.play()
        self.assertEqual(self.speaker.calls[-1][0], 'play_url')

    def test_unsupported_or_rejected_pause_leaves_decoder_and_position_live(self):
        generation = self.route.segment().generation
        self.route.progress(generation, 9)
        self.speaker.can_pause = lambda: False
        self.speaker.pause = mock.Mock(side_effect=BackendError('rejected'))
        self.assertNotIn('pause', self.player.capabilities())
        with self.assertRaises(BackendError): self.player.pause()
        self.speaker.pause.assert_not_called()
        self.speaker.can_pause = lambda: True
        self.assertIn('pause', self.player.capabilities())
        with self.assertRaisesRegex(BackendError, 'rejected'): self.player.pause()
        self.assertEqual((self.route.generation, self.player.transport()), (generation, 'PLAYING'))
        self.route.progress(generation, 10)
        self.assertEqual(self.player.position(), 10)

    def test_pause_retires_decoder_and_survives_idle_disconnect_until_resume(self):
        old = self.route.segment().generation
        self.route.progress(old, 51.5)
        self.player.pause()
        self.assertNotEqual(self.route.generation, old)
        self.route.progress(old, 99)
        self.route.finished(old)
        self.route.failed(old, 'late')
        self.route.disconnected()
        self.speaker.state.update(state='idle', content_id='')
        self.route.requested_at -= bridge_player.RELAY_START + 1
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.assertEqual((self.player.position(), self.player.queue.current), (51.5, track(1)))
        with mock.patch.object(self.speaker, 'play_url', side_effect=BackendError('cannot reconnect')):
            with self.assertRaises(BackendError): self.player.play()
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.player.play()
        self.assertEqual(self.route.segment().start, 51.5)

    def test_external_playback_relinquishes_relay_even_before_disconnect(self):
        self.route.segment()
        self.player.pause()
        calls = list(self.speaker.calls)
        self.speaker.state.update(state='playing', source='Bluetooth', content_id='bluetooth:phone')
        self.assertFalse(self.player.active)
        self.assertFalse(self.player.queue_selected)
        self.assertEqual(self.route.state, 'STOPPED')
        self.player.clear()
        self.assertEqual(self.speaker.calls, calls)

    def test_first_fetch_does_not_end_bounded_grace_for_pre_play_media(self):
        for report in ('relay', 'unchanged', 'different', 'source only'):
            with self.subTest(report=report):
                speaker = FakeSpeaker()
                speaker.state.update(source='Bluetooth', state='playing',
                                     content_id='' if report == 'source only' else 'bluetooth:previous')
                speaker.play_url = mock.Mock()  # HA has accepted the call but still has its previous state
                player = service(streamer=FakeStreamer()).player('room', speaker)
                player.replace_entries([track(1)])
                route = player.route
                speaker.play_url.assert_called_once_with(route.url)
                self.assertIsNotNone(route.segment())
                self.assertEqual(player.transport(), 'PLAYING')
                self.assertTrue(player.queue_selected)
                if report == 'different':
                    speaker.state.update(content_id='bluetooth:other')
                else:
                    if report == 'relay': speaker.state.update(source='URL', content_id=route.url)
                    route.requested_at -= bridge_player.RELAY_START + 1
                self.assertEqual(player.active, report == 'relay')
                self.assertEqual(player.queue_selected, report == 'relay')
                self.assertEqual(route.state, 'PLAYING' if report == 'relay' else 'STOPPED')

    def test_takeover_after_an_idle_report_still_deselects_the_old_relay(self):
        self.route.segment()
        self.route.disconnected()
        self.route.requested_at -= bridge_player.RELAY_START + 1
        self.speaker.state.update(state='idle', content_id='')
        self.assertFalse(self.player.active)
        self.assertTrue(self.player.queue_selected)
        self.speaker.state.update(state='playing', source='Bluetooth', content_id='bluetooth:phone')
        self.assertFalse(self.player.active)
        self.assertFalse(self.player.queue_selected)
        self.assertEqual(self.player.queue.current, track(1))

    def test_paused_handoff_retains_offset_across_a_second_interruption_without_play(self):
        self.player.release()
        self.speaker.state.update(state='idle', content_id='old-cast-url')
        calls = list(self.speaker.calls)
        for _ in range(2):
            self.player.restore_paused(2, 39.5)
            self.assertTrue(self.player.active)
            self.assertTrue(self.player.queue_selected)
            self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
            self.assertEqual(self.player.track()[0], 'Track 2')
            self.assertEqual(self.player.position(), 39.5)
            self.assertEqual(self.speaker.calls, calls)
            self.player.release()
        self.player.restore_paused(2, 39.5)
        self.player.enqueue_entries([track(4)])
        self.player.remove(1)
        self.assertEqual(self.speaker.calls, calls)
        self.player.play()
        self.assertEqual(self.route.segment().start, 39.5)
        self.assertEqual(self.source.opened, [track(2).ref])

    def test_paused_restore_routes_only_the_later_play_through_connect(self):
        self.player.release()
        self.speaker.state.update(state='idle')
        self.player.restore_paused(2, 12.25)
        connect = FakeConnect()
        restored = service(connect, urls={'room': URL}).player('room', self.speaker)
        restored.restore(self.player.export())
        self.assertEqual((restored.position(), restored.transport()), (12.25, 'PAUSED_PLAYBACK'))
        self.assertEqual(connect.plays, [])
        restored.play()
        self.assertEqual(connect.plays[-1][2:4], (1, 12250))

    def test_failure_in_flight_cannot_advance_a_replacement_or_restart_after_stop(self):
        for replace in (True, False):
            with self.subTest(replace=replace):
                old = self.route.segment().generation
                entered, resume = threading.Event(), threading.Event()
                prepare = self.route._reset_station
                def delayed():
                    if threading.current_thread() is not threading.main_thread():
                        entered.set()
                        if not resume.wait(3): raise TimeoutError()
                    return prepare()
                with mock.patch.object(self.route, '_reset_station', side_effect=delayed), ThreadPoolExecutor(1) as pool:
                    failure = pool.submit(self.route.failed, old, 'retired decoder')
                    try:
                        self.assertTrue(entered.wait(2))
                        if replace: self.player.replace_entries([track(4), track(5)])
                        else: self.player.stop()
                    finally:
                        resume.set()
                    failure.result(timeout=2)
                self.assertEqual(self.player.queue.current, track(4))
                self.assertEqual(self.route.state, 'PLAYING' if replace else 'STOPPED')
                self.assertEqual(self.route.failures, 0)

    def test_paused_selection_invalidates_decoder_and_resets_offset(self):
        segment = self.route.segment()
        self.route.progress(segment.generation, 45)
        self.player.pause()
        self.player.select(3)
        self.route.finished(segment.generation)
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.player.play()
        self.assertEqual(self.route.segment().start, 0)
        self.assertEqual(self.source.opened[-1], track(3).ref)

    def test_relay_shuffle_play_next_precedes_random_tail(self):
        self.player.set_mode(True, 'off')
        self.player.replace('spotify:album:a', 'album')
        segment = self.route.segment()
        self.player.enqueue('spotify:track:x', 'music', as_next=True)
        self.route.finished(segment.generation)
        self.assertEqual(self.player.queue.current.ref, track(9).ref)

    def test_relay_playing_remove_and_failed_replacement(self):
        segment = self.route.segment()
        self.player.remove(1)
        self.route.finished(segment.generation)
        self.assertEqual(self.route.segment().start, 0)
        self.assertEqual(self.source.opened[-1], track(2).ref)
        self.player.pause()
        with mock.patch.object(self.speaker, 'play_url', side_effect=BackendError('rejected')):
            with self.assertRaises(BackendError): self.player.replace('spotify:track:x', 'music')
        self.assertEqual(self.player.transport(), 'PAUSED_PLAYBACK')
        self.assertEqual(self.player.track()[0], 'Track 2')

    def test_repeated_audio_failures_stop(self):
        failures = []
        self.player.log = failures.append
        with mock.patch.object(self.source, 'open_audio', side_effect=BackendError('gone')):
            self.assertIsNone(self.route.segment())
        self.assertEqual(self.route.state, 'STOPPED')
        self.assertEqual(len(failures), 3)


if __name__ == '__main__':
    unittest.main()
