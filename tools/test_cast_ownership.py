"""Deterministic receiver, controller and renderer interleavings, without devices."""
from concurrent.futures import ThreadPoolExecutor
from itertools import product
import threading
import unittest
from types import MethodType, SimpleNamespace as NS
from unittest.mock import ANY, Mock

from alarm_runtime import HouseholdAlarmExecutor, RadioAlarmProvider
from alarms import AlarmProviderRegistry, AlarmService, AlarmStore
from backends import BackendError
from cast_airplay import ShairportMetadataParser
from cast_playback import CastPlayback, TAKEOVER_GRACE, PAUSE_PARK_SECONDS
from cast_stream import CastStreamError, CastStreamer
from radio_playback import RadioPlayback, radio_uri
from radio_store import RadioStore
from test_alarms import Clock
from test_bridge_player import FakeSpeaker, FakeStreamer, service
from test_cast_airplay import _FakeAirPlayManager, _shairport_item, _wait_until
from test_radio_playback_review import Catalog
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
        self.house.group_target = lambda key: (self.house.coordinator.get(key, key), None)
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
        def cancel(key, *, expected):
            self.assertIs(expected, sessions[key])
            sessions.pop(key)
        radio.cancel.side_effect = cancel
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
        radio.play.assert_called_once_with('b', 'jazz', position=None, before_dispatch=ANY)

    def install_radio(self):
        self.a.require = Mock()
        self.a.supports = lambda op: op in ('pause', 'seek', 'stop')
        self.a.play_episode = lambda node: self.a.play_uri(node.uri, 'podcast')
        self.a.pause = Mock()
        radio = self.house.radio_playback = RadioPlayback(self.house, Catalog(), RadioStore(), log=self.logs.append)
        self.addCleanup(radio.close)
        radio.art.path_for = Mock(return_value='/art/unused.jpg')
        radio.refresh_profile = Mock()
        return radio

    def install_sonos(self, uri='x-rincon-queue:room#0'):
        self.a.avt = {'AVTransportURI': uri, 'TransportState': 'PLAYING',
                      'CurrentTrack': '2', 'CurrentPlayMode': 'SHUFFLE'}

        def transport(action, args=(), ignore=()):
            if action == 'GetMediaInfo':
                return {'CurrentURI': self.a.avt['AVTransportURI']}
            if action.startswith('Get'):
                return {}
            self.a.calls.append(action)
            if action == 'SetAVTransportURI':
                self.a.avt['AVTransportURI'] = dict(args)['CurrentURI']
            return {}

        def play_radio(uri, metadata):
            transport('SetAVTransportURI', [('CurrentURI', uri)])
            transport('Play')

        self.a.transport_call = transport
        self.a.play_radio = play_radio
        return transport

    def schedule_alarm(self, provider='radio'):
        radio = self.install_radio()
        self.a.available = self.b.available = True
        self.a.binding = NS(is_sonos=True)
        self.a.send_volume = Mock()
        self.house.coordinator['b'] = 'a'
        clock = self.cast.clock = Clock()
        store = AlarmStore(':memory:')
        runtime = self.house.alarm_runtime = HouseholdAlarmExecutor(self.house, store, clock=clock)
        providers = AlarmProviderRegistry({'radio': RadioAlarmProvider(radio.catalog, radio.store)})
        alarms = self.house.alarms = AlarmService(store, providers=providers, executor=runtime.callbacks(),
                                                 clock=clock, group_id_resolver=runtime.group_id, log=self.logs.append)
        self.addCleanup(alarms.close)
        item = 'station:s1' if provider == 'radio' else 'default'
        alarm = alarms.save({'room': 'b', 'include_linked': True, 'time': '12:00:00', 'duration': 30,
                             'media_ref': {'provider': provider, 'content_id': item}})
        return alarms, clock, alarm['id']

    def test_disconnect_does_not_restart_a_superseded_deleted_alarm(self):
        for provider, uri in (('radio', 'https://example.org/station:s1.mp3'), ('chime', 'x-rincon-buzzer:0')):
            with self.subTest(provider=provider):
                self.install_sonos()
                alarms, clock, alarm_id = self.schedule_alarm(provider)
                clock.advance(10)
                alarms.tick()
                self.assertEqual(alarms.store.runs()[-1]['status'], 'playing')
                self.assertEqual(self.a.avt['AVTransportURI'], uri)
                session = self.start('b')
                alarms.tick()
                self.assertEqual(alarms.store.runs()[-1]['status'], 'superseded')
                alarms.delete(alarm_id)
                clock.advance(100)
                alarms.tick()
                self.a.calls.clear()
                self.event('session_end', 'b')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                self.assertEqual(self.a.calls, ['Stop', 'SetAVTransportURI'])
                self.assertEqual(self.a.avt['AVTransportURI'], '')
                self.assertIsNone(self.house.radio_playback.session('a'))
                self.assertEqual(session.previous_state.kind, 'empty')

    def test_radio_alarm_wins_while_sonos_restore_stop_reply_is_pending(self):
        transport = self.install_sonos()
        alarms, clock, _ = self.schedule_alarm()
        session = self.start()
        self.assertEqual(session.previous_state.kind, 'sonos')
        self.a.calls.clear()
        entered, release = threading.Event(), threading.Event()

        def delayed(action, args=(), ignore=()):
            result = transport(action, args, ignore)
            if action == 'Stop':
                entered.set()
                if not release.wait(3):
                    raise AssertionError('Unreleased Stop reply')
            return result

        self.a.transport_call = delayed
        self.event('session_end')
        try:
            self.assertTrue(entered.wait(2))
            clock.advance(10)
            alarms.tick()
            self.assertEqual(alarms.store.runs()[-1]['status'], 'playing')
            self.assertFalse(self.cast._restoring)
        finally:
            release.set()
        # Cancellation removes the reservation before the old worker exits.
        with self.cast._speaker_lock('a'):
            self.assertEqual(self.a.calls, ['Stop', 'SetAVTransportURI', 'Play'])
            self.assertEqual(self.a.avt['AVTransportURI'], 'https://example.org/station:s1.mp3')
            self.assertFalse(any(row['event'] == 'airplay-restore-failed' for row in self.logs))
        clock.advance(30)
        alarms.tick()
        self.assertIn('stop', self.a.calls)

    def test_manual_selection_of_the_alarm_station_can_still_be_restored(self):
        alarms, clock, _ = self.schedule_alarm()
        clock.advance(10)
        alarms.tick()
        self.assertEqual(alarms.store.runs()[-1]['status'], 'playing')
        radio = self.house.radio_playback
        radio.play('a', 'station:s1')
        radio.transport_action(self.players['a'].state, 'AVTransport', 'Stop', {})
        # The journal still says playing until tick, but this is a new selection.
        session = self.start('b')
        self.assertEqual(session.previous_state.kind, 'radio')
        self.a.calls.clear()
        self.event('session_end', 'b')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertEqual(self.a.calls, ['stop'])
        self.assertEqual(radio.session('a').state, 'STOPPED')

    def test_sonos_restore_rechecks_every_command_including_seek_retry(self):
        commands = ['Stop', 'SetAVTransportURI', 'SetPlayMode', 'Seek', 'Seek', 'Play', 'Seek']
        for reason, count in product(('cancel', 'external'), range(1, len(commands) + 1)):
            with self.subTest(reason=reason, interrupt_after=count):
                transport = self.install_sonos()
                self.start()
                self.a.calls.clear()

                def interrupted(action, args=(), ignore=()):
                    result = transport(action, args, ignore)
                    if not action.startswith('Get') and len(self.a.calls) == count:
                        if reason == 'cancel':
                            self.cast.cancel('a')
                        else:
                            self.a.avt['AVTransportURI'] = 'x-rincon-queue:external#0'
                    if action == 'Seek' and dict(args)['Unit'] == 'REL_TIME' and not ignore:
                        raise BackendError('Seek requires playback')
                    return result

                self.a.transport_call = interrupted
                self.event('session_end')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                with self.cast._speaker_lock('a'):
                    self.assertEqual(self.a.calls, commands[:count])

    def test_empty_sonos_restore_does_not_clear_a_new_selection_during_stop(self):
        transport = self.install_sonos('')
        self.start()
        self.a.calls.clear()

        def replaced(action, args=(), ignore=()):
            result = transport(action, args, ignore)
            if action == 'Stop':
                self.a.avt['AVTransportURI'] = 'x-rincon-queue:external#0'
            return result

        self.a.transport_call = replaced
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertEqual(self.a.calls, ['Stop'])
        self.assertEqual(self.a.avt['AVTransportURI'], 'x-rincon-queue:external#0')

    def test_ha_restore_rechecks_after_loading_and_checking_seek_support(self):
        play = self.a.play_uri
        for state, takeover in (('playing', 'load'), ('playing', 'supports'), ('paused', 'supports'),
                                ('playing', None)):
            with self.subTest(state=state, takeover=takeover):
                self.a.play_uri = play
                self.a.state['state'] = state
                self.a.attributes.update(media_duration=180, media_content_id='http://previous/a')
                self.start()
                self.a.seek = Mock()

                def load(url, media_type):
                    play(url, media_type)
                    if takeover == 'load':
                        self.cast.cancel('a')

                def supports(op):
                    if takeover == 'supports':
                        self.cast.cancel('a')
                    return op == 'seek'

                self.a.play_uri, self.a.supports = load, supports
                self.event('session_end')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                if state == 'paused':
                    self.assertEqual(self.cast.transport_action(self.players['a'].state, 'AVTransport', 'Play', {}), {})
                with self.cast._speaker_lock('a'):
                    self.assertEqual(self.a.calls[-1], 'http://previous/a')
                    if takeover:
                        self.a.seek.assert_not_called()
                    else:
                        self.a.seek.assert_called_once_with(39)

    def test_cancel_during_failed_stop_prevents_pause_fallback_and_saved_selection(self):
        self.a.state['state'] = 'paused'
        self.start()
        self.a.pause = Mock()

        def failed_stop():
            self.cast.cancel('a')
            raise BackendError('Stop failed')

        self.a.stop = failed_stop
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        with self.cast._speaker_lock('a'):
            self.a.pause.assert_not_called()
            self.assertFalse(self.cast._saved_ha)

    def test_cancel_during_bridge_select_prevents_play_and_seek(self):
        playback = service(streamer=FakeStreamer())
        self.addCleanup(playback.close)
        bridge = self.a.bridge = playback.player('a', FakeSpeaker())
        bridge.enqueue('spotify:album:%022d' % 1, 'album')
        bridge.play()
        bridge.seek(39)
        self.start()
        bridge.select = Mock(side_effect=lambda number: self.cast.cancel('a'))
        bridge.play, bridge.seek = Mock(), Mock()
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        with self.cast._speaker_lock('a'):
            bridge.select.assert_called_once_with(1)
            bridge.play.assert_not_called()
            bridge.seek.assert_not_called()

    def test_cancel_during_silent_radio_lookup_prevents_reselection(self):
        for native in (False, True):
            with self.subTest(native=native):
                if native:
                    self.install_sonos()
                radio = self.install_radio()
                radio.play('a', 'station:s1')
                radio.transport_action(self.players['a'].state, 'AVTransport', 'Stop', {})
                self.start()
                radio.catalog.blocked = 'station:s1'
                self.event('session_end')
                try:
                    self.assertTrue(radio.catalog.entered.wait(2))
                    self.cast.cancel('a')
                    calls = list(self.a.calls)
                finally:
                    radio.catalog.release.set()
                with self.cast._speaker_lock('a'):
                    self.assertEqual(self.a.calls, calls)
                    self.assertIsNone(radio.session('a'))

    def test_first_radio_lookup_loses_to_group_member_before_airplay_metadata(self):
        self.house.coordinator['b'] = 'a'
        radio = self.install_radio()
        radio.catalog.blocked = 'station:s1'
        self.cast.initial_metadata_wait = 3
        with ThreadPoolExecutor(1) as worker:
            lookup = worker.submit(radio.play, 'a', radio.catalog.blocked)
            try:
                self.assertTrue(radio.catalog.entered.wait(2))
                self.event('play_start', 'b')
                session = self.cast.session('a')
            finally:
                radio.catalog.release.set()
            with self.assertRaisesRegex(BackendError, 'superseded'):
                lookup.result(timeout=2)
        self.cast.on_pcm(session.room_key, b'abcd')
        self.assertTrue(_wait_until(lambda: session.speaker_playing, step=.005))
        self.assertEqual(self.a.calls, [session.stream_url])
        self.assertIsNone(radio.session('a'))
        self.assertIs(self.cast.session('b'), session)

    def test_handoff_resume_yields_to_new_selection_before_monitor(self):
        self.start('b')
        session = self.move()
        self.b.play_uri('http://external/selected', 'music')
        calls = list(self.b.calls)
        self.event('resume')
        self.assertTrue(_wait_until(lambda: session.closed, step=.005))
        self.assertEqual(self.b.calls, calls)
        self.assertIsNone(self.cast.session('b'))

    def test_paused_move_onto_noncasting_room_yields_to_later_external_selection(self):
        session = self.move()
        self.assertIsNone(session.previous_state)
        self.b.play_uri('http://external/selected', 'music')
        self.cast.transport_action(self.players['b'].state, 'AVTransport', 'Play', {})
        self.assertTrue(_wait_until(lambda: session.closed, step=.005))
        self.assertEqual(self.b.calls, ['http://external/selected'])
        self.assertFalse(self.manager.commands)

    def test_handoff_rechecks_selection_after_playback_policy_runs(self):
        old = self.start('b')
        session = self.move()
        self.house.before_playback_action = lambda room, *args: room.play_uri('http://external/new', 'music')
        self.cast.transport_action(self.players['b'].state, 'AVTransport', 'Play', {})
        self.assertTrue(_wait_until(lambda: session.closed or session.speaker_playing, step=.005))
        self.assertTrue(session.closed)
        self.assertEqual(self.b.calls, [old.stream_url, 'http://external/new'])
        self.assertFalse(self.manager.commands)

    def test_handoff_defers_play_until_live_sonos_read_confirms_inherited_url(self):
        old = self.start('b')
        session = self.move()
        self.b.avt = {'AVTransportURI': old.stream_url}
        self.b.transport_call = Mock()
        for response in (TimeoutError(), {}, {'CurrentURI': ''}, {'CurrentURI': 'NOT_IMPLEMENTED'}):
            with self.subTest(response=response):
                self.b.transport_call.reset_mock()
                self.b.transport_call.side_effect = [response]
                self.cast.transport_action(self.players['b'].state, 'AVTransport', 'Play', {})
                self.assertTrue(_wait_until(lambda: session.state == 'PAUSED_PLAYBACK', step=.005))
                self.assertEqual([c.args[0] for c in self.b.transport_call.call_args_list], ['GetMediaInfo'])
                self.assertFalse(self.manager.commands)
                self.assertEqual(self.b.calls, [old.stream_url])
        self.b.transport_call.reset_mock()
        rewritten = old.stream_url.replace('http://', 'x-rincon-mp3radio://') + '?m=4'
        self.b.transport_call.side_effect = [{'CurrentURI': rewritten}, {}, {}]
        self.cast.transport_action(self.players['b'].state, 'AVTransport', 'Play', {})
        self.assertTrue(_wait_until(lambda: ('media_player.a', 'play') in self.manager.commands, step=.005))
        calls = self.b.transport_call.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['GetMediaInfo', 'SetAVTransportURI', 'Play'])
        self.assertEqual(dict(calls[1].args[1])['CurrentURI'], session.stream_url)

    def test_parked_sonos_resume_does_not_trust_a_failed_live_read(self):
        session = self.start()
        self.event('pause')
        session.paused_at -= PAUSE_PARK_SECONDS + 1
        self.cast._check_session(session)
        self.assertFalse(session.speaker_playing)
        self.a.avt = {'AVTransportURI': session.stream_url}
        self.a.transport_call = Mock(side_effect=TimeoutError())
        self.event('play_start')
        self.assertTrue(_wait_until(lambda: session.state == 'PAUSED_PLAYBACK', step=.005))
        self.assertEqual(self.a.calls, [session.stream_url, 'stop'])
        self.assertEqual([c.args[0] for c in self.a.transport_call.call_args_list], ['GetMediaInfo'])

    def test_pause_during_initial_setup_can_resume_the_untouched_destination(self):
        entered, release = threading.Event(), threading.Event()
        def before(*args):
            entered.set()
            release.wait(3)
        self.house.before_playback_action = before
        self.event('play_start')
        try:
            self.assertTrue(entered.wait(2))
            session = self.cast.session('a')
            self.event('pause')
        finally:
            release.set()
        with self.cast._speaker_lock('a'):
            self.assertFalse(self.a.calls)
        self.event('resume')
        self.assertTrue(_wait_until(lambda: session.speaker_playing, step=.005))
        self.assertEqual(self.a.calls, [session.stream_url])

    def test_unequal_group_volume_caps_each_speaker_before_unmuting(self):
        session = self.start()
        self.house.members = lambda key, source_ip=None: list(self.players.values())
        self.house.group_action = MethodType(Household.group_action, self.house)
        self.house.group_volume = MethodType(Household.group_volume, self.house)
        self.cast.max_volume = 40
        writes = []
        for room, volume in ((self.a, 10), (self.b, 30)):
            room.volume, room.mute = volume, True
            room.require = Mock()
            room.set_volume = lambda value, room=room: (writes.append(value), setattr(room, 'volume', value))
            room.set_mute = lambda value, room=room: (writes.append('mute'), setattr(room, 'mute', value))
        self.event('volume', airplay_db=0)
        self.assertTrue(_wait_until(lambda: not self.b.mute, step=.005))
        self.assertEqual(writes, [30, 40, 'mute', 'mute'])
        self.assertEqual((self.a.volume, self.b.volume), (30, 40))
        self.assertEqual(session.last_airplay_vol[:2], (40, False))
        self.house.group_action('a', 'SetGroupVolume', {'DesiredVolume': '65'})
        self.assertEqual((self.a.volume, self.b.volume), (60, 70))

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

    def test_paused_bridge_keeps_occurrence_and_offset_across_two_interruptions(self):
        playback = service(streamer=FakeStreamer())
        self.addCleanup(playback.close)
        speaker = FakeSpeaker()
        bridge = self.a.bridge = playback.player('a', speaker)
        bridge.enqueue('spotify:album:%022d' % 1, 'album')
        bridge.select(2)
        bridge.play()
        bridge.seek(39)
        bridge.pause()
        before = list(speaker.calls)
        for reason in ('session_end', 'receiver_exit'):
            session = self.start()
            self.assertFalse(bridge.queue_selected)
            self.assertEqual(session.previous_state.transport_state, 'PAUSED_PLAYBACK')
            self.event(reason)
            self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
            self.assertEqual(speaker.calls, before)
            self.assertTrue(bridge.queue_selected)
            self.assertEqual(bridge.queue.numbers(), (2, 3))
            self.assertEqual(bridge.transport(), 'PAUSED_PLAYBACK')
            self.assertEqual(bridge.position(), 39)
        bridge.play()
        self.assertEqual(bridge.position(), 39)
        self.assertEqual(speaker.calls[-1][0], 'play_url')

    def test_stopped_bridge_retains_selection_and_does_not_play_a_different_row(self):
        playback = service(streamer=FakeStreamer())
        self.addCleanup(playback.close)
        speaker = FakeSpeaker()
        bridge = self.a.bridge = playback.player('a', speaker)
        bridge.enqueue('spotify:album:%022d' % 1, 'album')
        bridge.select(2)
        selected = bridge.queue.current
        session = self.start()
        self.assertEqual(session.previous_state.transport_state, 'STOPPED')
        bridge.remove(1)
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertFalse(speaker.calls)
        self.assertTrue(bridge.queue_selected)
        self.assertIs(bridge.queue.current, selected)
        self.assertEqual(bridge.queue.numbers(), (1, 2))
        self.assertEqual(bridge.transport(), 'STOPPED')

    def test_paused_episode_and_stopped_station_restore_silently_until_play(self):
        radio = self.install_radio()
        radio.resume_episode = Mock()
        self.a.transport_actions = lambda: 'Play,Stop,Pause,Seek'
        state = self.players['a'].state
        for item, action, expected, position in (('episode:t1', 'Pause', 'PAUSED_PLAYBACK', 39),
                                                  ('station:s1', 'Stop', 'STOPPED', 0)):
            with self.subTest(item=item):
                self.a.position = lambda: 39
                radio.catalog.episode = item.startswith('episode:')
                radio.play('a', item)
                radio.transport_action(state, 'AVTransport', action, {})
                self.a.position = lambda: 0   # A stopped renderer can lose the bookmark.
                session = self.start()
                self.assertIsNone(radio.session('a'))
                self.assertEqual(session.previous_state.position, position)
                before = list(self.a.calls)
                self.event('receiver_exit')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                self.assertEqual(self.a.calls, before + ['stop'])
                restored = radio.session('a')
                self.assertEqual((restored.item_id, restored.state, restored.last_position),
                                 (item, expected, position))
                values = Household.source_values(self.house, 'a', {})
                self.assertEqual(values['AVTransportURI'], radio_uri(item))
                self.assertEqual(values['TransportState'], expected)
                self.assertEqual(Household.source_action(self.house, state, 'AVTransport', 'Play', {}), {})
                self.assertEqual(self.a.calls[-1], 'https://example.org/' + item + '.mp3')
                if position:
                    self.assertTrue(_wait_until(lambda: radio.resume_episode.called, step=.005))
                    radio.resume_episode.assert_called_once_with(radio.session('a'), position)
                radio.cancel('a')

    def test_playing_radio_restore_checks_the_cast_uri_only_before_set_uri(self):
        radio = self.install_radio()
        self.a.avt = {'AVTransportURI': ''}
        calls = []
        cancel_after_set = False

        def transport(action, args, ignore=()):
            if action == 'GetMediaInfo':
                return {'CurrentURI': self.a.avt['AVTransportURI']}
            calls.append(action)
            if action == 'SetAVTransportURI':
                self.a.avt['AVTransportURI'] = dict(args)['CurrentURI']
                if cancel_after_set:
                    self.cast.cancel('a')
            return {}

        self.a.transport_call = transport
        radio.play('a', 'station:s1')
        for cancel in (False, True):
            with self.subTest(cancel_after_set=cancel):
                self.start()
                calls.clear()
                cancel_after_set = cancel
                self.event('session_end')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                with self.cast._speaker_lock('a'):  # Let the second guard finish even on cancellation.
                    self.assertEqual(calls, ['SetAVTransportURI'] if cancel else ['SetAVTransportURI', 'Play'])
                    self.assertEqual(self.a.avt['AVTransportURI'], 'https://example.org/station:s1.mp3')
                    self.assertEqual(radio.session('a') is None, cancel)

    def test_playing_radio_restore_yields_to_external_selection_during_resolution(self):
        radio = self.install_radio()
        radio.play('a', 'station:s1')
        self.start()
        radio.catalog.blocked = 'station:s1'
        self.event('session_end')
        try:
            self.assertTrue(radio.catalog.entered.wait(2))
            self.a.play_uri('http://external/new', 'music')
        finally:
            radio.catalog.release.set()
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertEqual(self.a.calls[-1], 'http://external/new')
        self.assertIsNone(radio.session('a'))

    def test_ha_selection_restores_metadata_silently_and_retries_failed_play(self):
        uri = 'media-source://podcasts/chapter?private=1'
        self.a.attributes.update(media_content_id=uri, media_content_type='podcast', media_title='Chapter 9',
                                 media_artist='Reader', media_album_name='Book', media_duration=360)
        self.a.supports = lambda op: op == 'seek'
        self.a.seek = Mock()
        state = self.players['a'].state
        for ha_state, expected in (('paused', 'PAUSED_PLAYBACK'), ('idle', 'STOPPED')):
            with self.subTest(ha_state=ha_state):
                self.a.state['state'] = ha_state
                self.a.seek.reset_mock()
                for _ in range(2):
                    session = self.start()
                    before = list(self.a.calls)
                    self.cast.transport_action(state, 'AVTransport', 'Stop', {})
                    self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                    self.assertNotIn(session.stream_token, self.stream.feeds)
                    self.assertEqual(self.a.calls, before + ['stop'])
                    self.a.seek.assert_not_called()
                    values = Household.source_values(self.house, 'a', {})
                    self.assertEqual(values['TransportState'], expected)
                    self.assertEqual((values['RelTime'], values['TrackDuration']), ('0:00:39', '0:06:00'))
                    self.assertIn('Chapter 9', values['TrackMetaData'])
                    self.assertNotIn('/cast/', str(values))
                    self.assertNotIn('private=1', str(values))
                play_uri = self.a.play_uri
                self.a.play_uri = Mock(side_effect=BackendError('load failed'))
                with self.assertRaisesRegex(BackendError, 'load failed'):
                    Household.source_action(self.house, state, 'AVTransport', 'Play', {})
                self.a.seek.assert_not_called()
                self.a.play_uri = Mock(wraps=play_uri)
                self.assertEqual(Household.source_action(self.house, state, 'AVTransport', 'Play', {}), {})
                self.a.play_uri.assert_called_once_with(uri, 'podcast')
                self.a.seek.assert_called_once_with(39)
                self.assertIsNone(Household.source_action(self.house, state, 'AVTransport', 'Play', {}))
                self.a.play_uri = play_uri

    def test_deferred_ha_play_yields_to_external_alarm_or_queue_selection(self):
        self.cast.volume_sync = False
        for reason in ('external', 'alarm', 'queue'):
            with self.subTest(reason=reason):
                self.a.state['state'] = 'paused'
                self.a.attributes.update(media_content_id='http://previous/a')
                self.start()
                self.event('session_end')
                self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
                self.assertIn('a', self.cast._saved_ha)
                if reason == 'alarm':
                    self.cast.cancel('a')
                elif reason == 'queue':
                    self.cast.after_transport_action('a', 'AVTransport', 'Seek', {'Unit': 'TRACK_NR'})
                else:
                    self.a.play_uri('bluetooth:external', 'music')
                    self.cast._on_backend_changed('ha', 'media_player.a')
                    self.a.attributes.clear()
                    self.a.stop()
                calls = list(self.a.calls)
                self.assertEqual(self.cast.values('a', {}), {})
                self.assertIsNone(self.cast.transport_action(self.players['a'].state, 'AVTransport', 'Play', {}))
                self.assertEqual(self.a.calls, calls)

    def test_deferred_ha_play_does_not_seek_a_new_owner_during_load(self):
        self.a.state['state'] = 'paused'
        self.a.seek = Mock()
        self.a.supports = lambda op: op == 'seek'
        self.start()
        self.event('session_end')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        entered, release = threading.Event(), threading.Event()
        play = self.a.play_uri
        def blocked(url, media_type):
            play(url, media_type)
            self.cast._on_backend_changed('ha', 'media_player.a')
            entered.set()
            if not release.wait(3):
                raise AssertionError('Unreleased play_media')
        self.a.play_uri = blocked
        with ThreadPoolExecutor(1) as worker:
            pending = worker.submit(self.cast.transport_action, self.players['a'].state, 'AVTransport', 'Play', {})
            try:
                self.assertTrue(entered.wait(2))
                self.cast.cancel('a')
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2), {})
        self.a.seek.assert_not_called()
        self.assertFalse(self.cast._saved_ha)

    def test_paused_bridge_does_not_reclaim_new_selection_during_stop(self):
        playback = service(streamer=FakeStreamer())
        self.addCleanup(playback.close)
        bridge = self.a.bridge = playback.player('a', FakeSpeaker())
        bridge.enqueue('spotify:album:%022d' % 1, 'album')
        bridge.select(2)
        bridge.play()
        bridge.pause()
        self.start()
        entered, release = threading.Event(), threading.Event()
        def stop():
            entered.set()
            release.wait(3)
        self.a.stop = stop
        self.event('session_end')
        try:
            self.assertTrue(entered.wait(2))
            self.a.play_uri('http://external/selected', 'music')
        finally:
            release.set()
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertFalse(bridge.queue_selected)
        self.assertEqual(self.a.calls[-1], 'http://external/selected')

    def test_parser_replacement_resets_sender_partial_bundle_and_artwork(self):
        parser = ShairportMetadataParser(lambda kind, payload: self.cast.on_event('media_player.a', kind, payload))
        self.cast.art.store_bytes = Mock(return_value=('/art/cover.jpg', b'jpeg'))
        self.stream.put_art = Mock(return_value='http://local/cast/art/cover.jpg')
        def send(code, data=b'', kind='ssnc'):
            parser.feed(_shairport_item(kind, code, data))
        send('conn', b'192.0.2.10')
        send('pbeg')
        session = self.cast.session('a')
        self.assertTrue(_wait_until(lambda: session.speaker_playing, step=.005))
        send('snam', b'First phone')
        send('minm', b'First song', 'core')
        send('asar', b'First singer', 'core')
        send('asal', b'First album', 'core')
        send('PICT', b'cover')
        send('conn', b'192.0.2.10')  # repeated connection for the same sender
        self.assertTrue(session.art_path and session.lan_art_url)
        self.assertIn('First singer', self.cast.values('a', {})['TrackMetaData'])
        first_id = session.session_id
        send('mdst')
        send('asar', b'Unfinished singer', 'core')
        send('conn', b'192.0.2.11')
        send('pbeg')
        send('mden')
        send('mdst')
        send('minm', b'Second song', 'core')
        send('disc', b'192.0.2.10')  # late disconnect must not lose the new bundle
        send('mden')
        self.assertIs(self.cast.session('a'), session)
        self.assertNotEqual(session.session_id, first_id)
        self.assertEqual((session.client_name, session.artist, session.album), ('', '', ''))
        self.assertEqual((session.art_path, session.lan_art_url), ('', ''))
        self.assertEqual(session.title, 'Second song')
        self.assertNotIn('First', self.cast.values('a', {})['TrackMetaData'])
        send('PICT', b'cover')
        self.assertTrue(session.art_path and session.lan_art_url)
        send('PICT')
        self.assertEqual((session.art_path, session.lan_art_url), ('', ''))
        send('disc', b'192.0.2.11')
        self.assertTrue(_wait_until(lambda: not self.cast._restoring, step=.005))
        self.assertEqual(self.a.calls, [session.stream_url, 'http://previous/a'])

    def test_clip_before_pbeg_identifies_sender_without_an_airplay2_connection(self):
        parser = ShairportMetadataParser(lambda kind, payload: self.cast.on_event('media_player.a', kind, payload))
        parser.feed(_shairport_item('ssnc', 'clip', b'192.0.2.10') + _shairport_item('ssnc', 'pbeg'))
        session = self.cast.session('a')
        self.assertEqual(session.client_ip, '192.0.2.10')
        self.assertFalse(session.airplay2_connected)
        parser.feed(_shairport_item('ssnc', 'snam', b'Old phone') + _shairport_item('core', 'asar', b'Old artist'))
        parser.feed(_shairport_item('ssnc', 'clip', b'192.0.2.11'))
        self.assertEqual((session.client_ip, session.client_name, session.artist), ('192.0.2.11', '', ''))
        parser.feed(_shairport_item('ssnc', 'pend') + _shairport_item('ssnc', 'aend'))
        self.assertTrue(session.closed)

    def test_late_cover_cannot_overwrite_new_sender_track_or_explicit_art_clear(self):
        self.event('client_connect', ip='192.0.2.1')
        session = self.start()
        self.stream.put_art = lambda key, data: 'http://local/cast/art/' + key + '.jpg'
        with ThreadPoolExecutor(1) as worker:
            for change in ('track', 'sender', 'clear', 'replacement'):
                with self.subTest(change=change):
                    entered, release = threading.Event(), threading.Event()
                    def convert(data):
                        if data == b'late':
                            entered.set()
                            if not release.wait(3):
                                raise AssertionError('Artwork conversion was never released')
                        return '/art/' + data.decode() + '.jpg', b'jpeg'
                    self.cast.art.store_bytes = convert
                    self.event('metadata', title='Song', artist='One')
                    self.event('artwork', data=b'first')
                    self.event('metadata', title='Song')
                    self.assertEqual(session.art_path, '/art/first.jpg')
                    pending = worker.submit(self.event, 'artwork', data=b'late')
                    try:
                        self.assertTrue(entered.wait(2))
                        if change == 'sender':
                            self.event('client_connect', ip='192.0.2.2')
                        elif change == 'track':
                            self.event('metadata', title='Another song')
                        elif change == 'clear':
                            self.event('artwork', data=b'')
                        else:
                            self.event('artwork', data=b'new')
                    finally:
                        release.set()
                    pending.result(timeout=2)
                    expected = '/art/new.jpg' if change == 'replacement' else ''
                    self.assertEqual(session.art_path, expected)
                    self.assertEqual(session.lan_art_url, 'http://local/cast' + expected if expected else '')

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
