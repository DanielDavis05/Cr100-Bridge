"""Regressions for asynchronous selections, episode takeover and decoder ownership."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from backends import BackendError
from radio_catalog import RadioCatalog, RadioItem
from radio_playback import RadioPlayback, RadioSelectionError, radio_uri
from radio_store import RadioStore
from radiotime import RadioStream, RadioTimeClient, RadioTimeError
from test_radio_playback import Room


class Catalog:
    def __init__(self):
        self.entered,self.release = threading.Event(),threading.Event()
        self.blocked = None
        self.episode = False
        self.empty = False
        self.wma = False
        self.api_error = None
    def metadata(self, identity):
        if identity == self.blocked:
            self.entered.set()
            if not self.release.wait(3): raise AssertionError('Test did not release slow metadata')
        return RadioItem(identity,identity,'episode' if self.episode else 'station',
                         image='https://example.org/image.jpg',artist='Episode host',album='Show',duration=200)
    def resolve(self, identity, formats=()):
        if self.api_error: raise self.api_error
        if self.empty:return []
        if self.wma:
            if formats != ('wma','hls'): raise RadioTimeError('No matching target format','unavailable',404)
            return [RadioStream('http://example.org/first.wma','wma'),RadioStream('http://example.org/second.wma','wma')]
        return [SimpleNamespace(url='https://example.org/'+identity+'.mp3')]


class Transcoder:
    available = True
    def __init__(self): self.sources,self.prepared,self.stopped = {},[],[]
    def prepare(self,url,identity):
        self.stop(identity)
        result = 'http://bridge.local/converted/%d.mp3' % len(self.prepared)
        self.prepared.append((url,identity,result)); self.sources[result] = identity
        return result
    def stop(self,identity):
        self.stopped.append(identity)
        self.sources = {url:owner for url,owner in self.sources.items() if owner != identity}


class PlaybackReview(unittest.TestCase):
    def setUp(self):
        self.room = Room(); self.catalog = Catalog(); self.store = RadioStore()
        self.room.position = lambda: getattr(self.room,'elapsed',0)
        self.room.elapsed = 60
        self.player = SimpleNamespace(config=SimpleNamespace(udn='room',advertise_ip='192.0.2.1',port=1400),
            state=SimpleNamespace(backend=self.room),http_thread=None)
        self.player.state.config = self.player.config
        self.house = SimpleNamespace(by_udn={'room':self.player},coordinator={'room':'room'},
                                     radio_service=SimpleNamespace(art_base_url='http://bridge.local:8402'))
        self.now = 100.0
        self.playback = RadioPlayback(self.house,self.catalog,self.store,clock=lambda:self.now,log=lambda _:None)
        self.playback.art.path_for = lambda *args,**kwargs:'/art/cover.jpg'
        profile = patch.object(self.playback,'refresh_profile');profile.start();self.addCleanup(profile.stop)
        self.addCleanup(self.playback.close)

    def monitor_tick(self, seconds=0):
        self.now += seconds
        with patch.object(self.playback.stop_event, 'wait', side_effect=[False, True]):
            self.playback.run()

    def failing_station(self):
        self.playback.play('room', 'station:s1')
        session = self.playback.session('room')
        session.profile_at = self.now
        self.room.avt['TransportStatus'] = 'ERROR_OCCURRED'
        self.catalog.api_error = RadioTimeError('Temporary outage', 'http', 503)
        self.monitor_tick()
        return session

    def test_reconnect_failed_resolution_then_recovery(self):
        old = self.failing_station()
        self.monitor_tick(1)
        self.assertEqual(old.retries, 1)
        self.assertIs(self.playback.session('room'), old)
        self.catalog.api_error = None
        self.monitor_tick(1)
        self.assertIs(self.playback.session('room'), old)
        self.monitor_tick(1)
        new = self.playback.session('room')
        self.assertIsNot(old, new)
        self.assertEqual((new.retries, new.state), (2, 'PLAYING'))
        self.assertEqual(self.playback.play_requests['room'], new.generation)
        self.assertEqual(len(self.room.calls), 2)

    def test_reconnect_failed_resolution_exhausts_three_attempts(self):
        session = self.failing_station()
        with patch.object(self.catalog, 'resolve', wraps=self.catalog.resolve) as resolve:
            for elapsed, attempts in [(1, 1), (1, 1), (1, 2), (3, 2), (1, 3), (30, 3)]:
                self.monitor_tick(elapsed)
                self.assertEqual(resolve.call_count, attempts)
        self.assertEqual((session.retries, session.state), (3, 'STOPPED'))
        self.assertEqual(len(self.room.calls), 1)

    def test_reconnect_does_not_reclaim_room_after_manual_selection(self):
        old = self.failing_station()
        original = self.catalog.resolve
        def resolve(identity, formats):
            if identity == old.item_id:
                self.catalog.api_error = None
                self.playback.play('room', 'station:s2')
                raise RadioTimeError('Late failure', 'http', 503)
            return original(identity, formats)
        self.catalog.resolve = resolve
        self.monitor_tick(1)
        new = self.playback.session('room')
        self.assertEqual(new.item_id, 'station:s2')
        self.assertEqual(self.playback.play_requests['room'], new.generation)
        self.assertEqual(len(self.room.calls), 2)

    def test_pause_and_stop_cancel_a_pending_station_even_when_another_owner_handles_them(self):
        from zoneplayers import Household

        self.house.radio_playback = self.playback
        for owner in ('cast', 'alarm'):
            for action in ('Pause', 'Stop'):
                with self.subTest(owner=owner, action=action):
                    calls = []
                    def consume(*args):
                        calls.append(action)
                        return {}
                    self.house.alarms = SimpleNamespace(action=consume) if owner == 'alarm' else None
                    self.house.cast_playback = SimpleNamespace(transport_action=consume) if owner == 'cast' else None
                    def resolve(*args, **kwargs):
                        self.assertEqual(Household.source_action(
                            self.house, self.player.state, 'AVTransport', action, {}), {})
                        return [RadioStream('https://example.org/late.mp3', 'mp3')]
                    self.catalog.resolve = resolve
                    with self.assertRaisesRegex(BackendError, 'superseded'):
                        self.playback.play('room', 'station:s2')
                    self.assertEqual(calls, [action])
                    self.assertIsNone(self.playback.session('room'))
                    self.assertEqual(self.room.calls, [])

    def test_stop_during_reconnect_lookup_blocks_late_success(self):
        session = self.failing_station()
        def resolve(identity, formats):
            self.playback.transport_action(self.player.state, 'AVTransport', 'Stop', {})
            return [RadioStream('https://example.org/late.mp3', 'mp3')]
        self.catalog.resolve = resolve
        self.monitor_tick(1)
        self.monitor_tick(10)
        self.assertEqual(session.state, 'STOPPED')
        self.assertEqual([call[0] for call in self.room.calls], ['radio', 'stop'])

    def test_stop_during_reconnect_preparation_revokes_candidate(self):
        session = self.failing_station()
        self.catalog.api_error = None
        self.catalog.wma = True
        self.room.radio_formats = lambda: ('mp3',)
        self.playback.transcoder = proxy = Transcoder()
        prepare = proxy.prepare
        def prepare_then_stop(url, identity):
            result = prepare(url, identity)
            self.playback.transport_action(self.player.state, 'AVTransport', 'Stop', {})
            return result
        proxy.prepare = prepare_then_stop
        self.monitor_tick(1)
        self.assertEqual(session.state, 'STOPPED')
        self.assertEqual(proxy.sources, {})
        self.assertEqual([call[0] for call in self.room.calls], ['radio', 'stop'])

    def test_media_error_with_stopped_backend_retries_resolution(self):
        session = self.failing_station()
        self.room.avt.clear()
        self.room.transport = 'STOPPED'
        self.room.attributes = {'media_error': True, 'media_content_id': session.stream}
        self.monitor_tick(3)
        self.assertEqual(session.retries, 1)
        self.catalog.api_error = None
        self.monitor_tick(2)
        self.assertIsNot(self.playback.session('room'), session)

    def test_missing_or_external_uri_prevents_reconnect_even_in_startup_grace(self):
        for actual in ('', 'https://example.org/external'):
            with self.subTest(actual=actual):
                self.playback.play('room', 'station:s1')
                self.room.avt.update(AVTransportURI=actual, TransportStatus='ERROR_OCCURRED')
                before = list(self.room.calls)
                self.monitor_tick()
                self.monitor_tick(1)
                self.assertEqual(self.room.calls, before)

    def test_failed_stopped_backend_with_cleared_media_id_is_not_retuned(self):
        self.playback.play('room', 'station:s1')
        self.room.avt.clear()
        self.room.transport = 'STOPPED'
        self.room.attributes = {'media_error': True}
        self.monitor_tick(9)
        self.assertEqual(self.playback.values('room', {})['TransportState'], 'STOPPED')
        self.assertEqual(len(self.room.calls), 1)

    def test_retry_rechecks_uri_after_resolving_alternative(self):
        self.failing_station()
        def resolve(identity, formats):
            self.room.avt['AVTransportURI'] = 'https://example.org/external'
            return [RadioStream('https://example.org/backup.mp3', 'mp3')]
        self.catalog.resolve = resolve
        self.monitor_tick(1)
        self.monitor_tick(9)
        self.assertIsNone(self.playback.session('room'))
        self.assertEqual(len(self.room.calls), 1)

    def test_refresh_between_reconnect_set_uri_and_play_accepts_our_own_new_uri(self):
        self.playback.play('room', 'station:s1')
        old = self.playback.session('room')
        self.now += 15
        self.catalog.resolve = lambda identity, formats: [RadioStream('https://example.org/backup.mp3', 'mp3')]
        commands = []
        def transport(action, args):
            commands.append(action)
            if action == 'SetAVTransportURI':
                self.room.avt['AVTransportURI'] = dict(args)['CurrentURI']
                self.playback.refresh(old)
        self.room.transport_call = transport
        self.playback.play('room', old.item_id, reconnect=old)
        self.assertEqual(commands, ['SetAVTransportURI', 'Play'])
        self.assertEqual(self.playback.session('room').stream, 'https://example.org/backup.mp3')

    def test_failed_selection_does_not_disable_old_session_recovery(self):
        generation = self.playback.play('room', 'station:s1')
        self.catalog.empty = True
        with self.assertRaises(RadioSelectionError):
            self.playback.play('room', 'station:s2')
        self.assertEqual(self.playback.play_requests['room'], generation)
        self.catalog.empty = False
        self.room.avt['TransportStatus'] = 'ERROR_OCCURRED'
        self.monitor_tick()
        self.monitor_tick(1)
        self.assertEqual([row[1] for row in self.room.calls], ['https://example.org/station:s1.mp3'] * 2)

    def test_recovery_budget_resets_only_after_sustained_playback(self):
        original = self.playback.play('room', 'station:s1')
        for _ in range(4):
            self.room.avt['TransportStatus'] = 'ERROR_OCCURRED'
            self.monitor_tick()
            self.monitor_tick(1)
            current = self.playback.session('room')
            self.assertEqual(current.retries, 1)
            self.room.avt['TransportStatus'] = 'OK'
            self.monitor_tick(3)
            self.assertEqual(current.retries, 1)
            self.monitor_tick(120)
            self.assertEqual(current.retries, 0)
            self.assertNotEqual(current.generation, original)
            self.assertEqual(current.selection_generation, original)
        self.assertEqual(len(self.room.calls), 5)
        manual = self.playback.play('room', 'station:s1')
        self.assertNotEqual(manual, original)
        self.assertEqual(self.playback.session('room').selection_generation, manual)

    def test_failed_transport_with_reconnect_off_stops_overlay(self):
        self.store.update_settings({'automatic_reconnect': False})
        self.playback.play('room', 'station:s1')
        self.room.transport = 'STOPPED'
        self.room.avt['TransportStatus'] = 'ERROR_OCCURRED'
        self.monitor_tick(3)
        self.assertEqual(self.playback.values('room', {})['TransportState'], 'STOPPED')
        self.assertEqual(len(self.room.calls), 1)

    def test_selection_failure_can_fall_back_only_before_dispatch(self):
        self.catalog.api_error = RadioTimeError('Offline', 'http', 503)
        with self.assertRaises(RadioSelectionError) as lookup:
            self.playback.play('room', 'station:s1')
        self.assertIsInstance(lookup.exception, RadioTimeError)
        self.assertEqual((lookup.exception.code, lookup.exception.status), ('http', 503))
        self.assertEqual(self.room.calls, [])
        self.catalog.api_error = None
        with patch.object(self.room, 'play_radio', side_effect=BackendError('lost reply')) as play:
            with self.assertRaises(BackendError) as dispatched:
                self.playback.play('room', 'station:s1')
            play.assert_called_once()
        self.assertNotIsInstance(dispatched.exception, RadioSelectionError)

    def test_before_dispatch_revalidates_after_resolution_without_fallback_on_cancellation(self):
        order = []
        def resolve(identity, formats):
            order.append('resolve')
            return [RadioStream('https://example.org/live.mp3', 'mp3')]
        self.catalog.resolve = resolve
        with self.assertRaises(BackendError) as cancelled:
            self.playback.play('room', 'station:s1', before_dispatch=lambda: order.append('check') or False)
        self.assertNotIsInstance(cancelled.exception, RadioSelectionError)
        self.assertEqual(order, ['resolve', 'check'])
        self.assertEqual(self.room.calls, [])
        self.assertEqual(self.store.history(), [])

    def test_native_guard_rechecks_after_set_uri_before_play(self):
        order = []
        self.room.transport_call = lambda action, args: order.append(action)
        def guard():
            order.append('check')
            return 'SetAVTransportURI' not in order
        with self.assertRaises(BackendError) as cancelled:
            self.playback.play('room', 'station:s1', before_dispatch=guard)
        self.assertNotIsInstance(cancelled.exception, RadioSelectionError)
        self.assertEqual(order, ['check', 'SetAVTransportURI', 'check'])
        self.assertIsNone(self.playback.session('room'))
        self.assertEqual(self.store.history(), [])

    def test_pinned_sonos_readback_checks_the_selected_uri_before_play(self):
        from provider_playback import SonosEndpoint, SonosTransport
        target = SonosEndpoint('leader', 'leader', 'http://192.0.2.1')
        commands = []
        def send(speaker, action, args, ignore):
            commands.append(action)
            if action == 'GetMediaInfo': return {'CurrentURI': 'https://example.org/external'}
            return {}
        self.room._sonos_transport = lambda: SonosTransport(lambda: (target, target), send)
        self.room.transport_call = self.room._sonos_transport()
        with self.assertRaises(BackendError) as changed:
            self.playback.play('room', 'station:s1')
        self.assertNotIsInstance(changed.exception, RadioSelectionError)
        self.assertEqual(commands, ['SetAVTransportURI', 'GetMediaInfo'])
        self.assertIsNone(self.playback.session('room'))

    def test_guarded_renderer_failure_does_not_attempt_proxy_or_another_stream(self):
        self.playback.transcoder = proxy = Transcoder()
        with patch.object(self.room, 'play_radio', side_effect=BackendError('lost reply')) as play:
            with self.assertRaises(BackendError) as dispatched:
                self.playback.play('room', 'station:s1', before_dispatch=lambda: True)
            play.assert_called_once()
        self.assertNotIsInstance(dispatched.exception, RadioSelectionError)
        self.assertEqual(proxy.prepared, [])

    def test_native_leader_change_during_set_uri_prevents_play(self):
        self.room.coordinator = SimpleNamespace(uuid='leader', base='http://192.0.2.1')
        def transport(action, args):
            self.room.calls.append(action)
            self.room.coordinator.base = 'http://192.0.2.2'
        self.room.transport_call = transport
        with self.assertRaises(BackendError):
            self.playback.play('room', 'station:s1')
        self.assertEqual(self.room.calls, ['SetAVTransportURI'])
        self.assertIsNone(self.playback.session('room'))

    def test_retiring_expected_session_cancels_its_reconnect_but_not_a_manual_lookup(self):
        self.playback.play('room', 'station:s2')
        old = self.playback.session('room')
        commands = []
        def transport(action, args):
            commands.append(action)
            self.playback.cancel('room', expected=old)
        self.room.transport_call = transport
        with self.assertRaises(BackendError):
            self.playback.play('room', old.item_id, reconnect=old)
        self.assertEqual(commands, ['SetAVTransportURI'])
        self.assertIsNone(self.playback.session('room'))
        del self.room.transport_call
        self.playback.play('room', 'station:s2')
        old = self.playback.session('room')
        worker, errors = self.slow_play()
        self.playback.cancel('room', expected=old)
        self.catalog.release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.playback.session('room').item_id, 'station:s1')

    def test_stop_between_native_set_and_play_blocks_the_second_command(self):
        self.playback.play('room', 'station:s1')
        entered, release = threading.Event(), threading.Event()
        commands = []
        def transport(action, args):
            commands.append(action)
            if action == 'SetAVTransportURI':
                entered.set()
                self.assertTrue(release.wait(3))
        self.room.transport_call = transport
        self.room.stop = lambda: commands.append('Stop')
        with ThreadPoolExecutor(max_workers=1) as pool:
            selection = pool.submit(self.playback.play, 'room', 'station:s2')
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.playback.cancel_pending('room', wait=False))
                self.assertEqual(self.playback.transport_action(self.player.state, 'AVTransport', 'Stop', {}), {})
            finally:
                release.set()
            with self.assertRaises(BackendError):
                selection.result(timeout=2)
        self.assertEqual(commands, ['SetAVTransportURI', 'Stop'])
        self.assertEqual(self.playback.session('room').state, 'STOPPED')
        self.assertEqual([item['id'] for item in self.store.history()], ['station:s1'])

    def test_stop_corrects_late_play_media_before_new_dispatch(self):
        self.playback.play('room', 'station:s1')
        entered, release = threading.Event(), threading.Event()
        play = self.room.play_radio
        def delayed(uri, md):
            if 'station:s2' in uri:
                entered.set()
                self.assertTrue(release.wait(3))
            play(uri, md)
        self.room.play_radio = delayed
        with ThreadPoolExecutor(max_workers=2) as pool:
            second = pool.submit(self.playback.play, 'room', 'station:s2')
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.playback.cancel_pending('room', wait=False))
                self.playback.transport_action(self.player.state, 'AVTransport', 'Stop', {})
                third = pool.submit(self.playback.play, 'room', 'station:s3')
            finally:
                release.set()
            with self.assertRaises(BackendError):
                second.result(timeout=2)
            third.result(timeout=2)
        self.assertEqual([row[0] for row in self.room.calls], ['radio', 'stop', 'radio', 'stop', 'radio'])
        self.assertIn('station:s3', self.room.calls[-1][1])
        self.assertEqual(self.playback.session('room').item_id, 'station:s3')

    def test_cancel_pending_keeps_committed_station_and_allows_later_selections(self):
        self.playback.play('room', 'station:s2')
        current = self.playback.session('room')
        worker, errors = self.slow_play()
        self.assertTrue(self.playback.cancel_pending('room'))
        self.assertFalse(self.playback.cancel_pending('room'))
        self.catalog.release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertNotIsInstance(errors[0], RadioSelectionError)
        self.assertIs(self.playback.session('room'), current)
        self.assertEqual(len(self.room.calls), 1)
        self.playback.play('room', 'station:s3')
        self.assertEqual(self.playback.session('room').item_id, 'station:s3')

    def test_cancel_pending_includes_first_directory_read_for_live_add_to_queue(self):
        self.catalog.blocked = 'station:s1'
        with ThreadPoolExecutor(max_workers=1) as pool:
            selection = pool.submit(self.playback.transport_action, self.player.state,
                                    'AVTransport', 'AddURIToQueue',
                                    {'EnqueuedURI': radio_uri('station:s1')})
            try:
                self.assertTrue(self.catalog.entered.wait(1))
                self.assertTrue(self.playback.cancel_pending('room'))
            finally:
                self.catalog.release.set()
            with self.assertRaises(BackendError):
                selection.result(timeout=2)
        self.assertEqual(self.room.calls, [])
        self.assertIsNone(self.playback.session('room'))

    def test_stopped_converted_episode_replaces_token_and_seeks_to_bookmark(self):
        self.catalog.wma = self.catalog.episode = True
        self.room.radio_formats = lambda: ('mp3',)
        self.playback.transcoder = proxy = Transcoder()
        self.playback.play('room', 'episode:t1')
        old = self.playback.session('room')
        self.playback.transport_action(self.player.state, 'AVTransport', 'Stop', {})
        self.assertEqual(proxy.sources, {})
        self.room.transport = 'PLAYING'
        self.room.elapsed = 12  # A stale backend update must not overwrite the saved position.
        self.now += 3
        self.playback.refresh(old)
        self.assertEqual(old.state, 'STOPPED')
        seeks = []
        sought = threading.Event()
        self.room.supports = lambda operation: operation == 'seek'
        self.room.seek = lambda position: (seeks.append(position), sought.set())
        self.playback.transport_action(self.player.state, 'AVTransport', 'Play', {})
        new = self.playback.session('room')
        self.assertNotEqual(old.stream, new.stream)
        self.assertEqual(proxy.sources, {new.stream: new.generation})
        self.assertEqual(self.room.calls[-1], ('episode', new.stream))
        self.assertTrue(sought.wait(2))
        self.assertEqual(seeks, [60])

    def test_paused_converted_episode_resumes_same_token(self):
        self.catalog.wma = self.catalog.episode = True
        self.room.radio_formats = lambda: ('mp3',)
        self.playback.transcoder = proxy = Transcoder()
        self.playback.play('room', 'episode:t1')
        old = self.playback.session('room')
        for action in ('Pause', 'Play'):
            self.playback.transport_action(self.player.state, 'AVTransport', action, {})
        self.assertIs(self.playback.session('room'), old)
        self.assertEqual(proxy.sources, {old.stream: old.generation})
        self.assertEqual(self.room.calls[-2:], [('pause',), ('play',)])

    def test_nested_custom_playlist_converts_only_without_native_alternative(self):
        playlists = {'list.pls': b'[playlist]\nFile1=other.m3u\n',
                     'other.m3u': b'#EXTM3U\nlive.m3u8\nbackup.wma\n'}
        def transport(url, **kwargs):
            return 200, {}, playlists[url.rsplit('/', 1)[1]]
        self.playback.catalog = RadioCatalog(RadioTimeClient(transport, min_request_interval=0), self.store)
        station = self.store.add_custom('Nested', 'https://example.org/list.pls')
        self.room.radio_formats = lambda: ('mp3',)
        self.playback.transcoder = proxy = Transcoder()
        self.playback.play('room', station['id'])
        self.assertEqual(proxy.prepared[0][0], 'https://example.org/live.m3u8')
        playlists['other.m3u'] += b'native.mp3\n'
        self.playback.play('room', station['id'])
        self.assertEqual(self.room.calls[-1][1], 'https://example.org/native.mp3')
        self.assertEqual(len(proxy.prepared), 1)

    def slow_play(self):
        errors = []
        def play():
            try:self.playback.play('room','station:s1')
            except BackendError as error:errors.append(error)
        self.catalog.blocked = 'station:s1'
        worker = threading.Thread(target=play);worker.start()
        self.addCleanup(self.catalog.release.set)
        self.assertTrue(self.catalog.entered.wait(1))
        return worker,errors

    def test_slow_old_selection_cannot_replace_new_selection(self):
        policies=[]
        self.house.before_playback_action=lambda room,service,action,args:policies.append(('before',args['CurrentURI'])) or (None,None)
        self.house.after_playback_action=lambda room,service,action,args,**kwargs:policies.append(('after',args['CurrentURI']))
        worker,errors = self.slow_play()
        self.playback.play('room','station:s2')
        self.catalog.release.set();worker.join(2)
        self.assertFalse(worker.is_alive());self.assertEqual(len(errors),1)
        self.assertEqual(self.playback.session('room').item_id,'station:s2')
        self.assertEqual([call[1] for call in self.room.calls if call[0]=='radio'],['https://example.org/station:s2.mp3'])
        self.assertEqual(policies,[('before',radio_uri('station:s2')),('after',radio_uri('station:s2'))])

    def test_stop_cancels_a_selection_still_resolving(self):
        worker,errors = self.slow_play()
        self.playback.transport_action(self.player.state,'AVTransport','Stop',{})
        self.catalog.release.set();worker.join(2)
        self.assertEqual(len(errors),1);self.assertIsNone(self.playback.session('room'))
        self.assertEqual(self.room.calls,[])

    def test_unavailable_target_format_reaches_lazy_wma_fallback(self):
        self.catalog.wma = True; proxy = Transcoder();self.playback.transcoder = proxy
        self.room.radio_formats = lambda:('mp3','aac')
        original = self.room.play_radio
        def play(uri,metadata):
            self.assertIn(uri,proxy.sources)
            original(uri,metadata)
        self.room.play_radio = play
        self.playback.play('room','station:s1')
        self.assertEqual(len(proxy.prepared),1)
        self.assertEqual(proxy.prepared[0][0],'http://example.org/first.wma')

    def test_upstream_api_errors_do_not_trigger_conversion(self):
        self.catalog.api_error = RadioTimeError('Server unavailable','http',503)
        proxy = Transcoder();self.playback.transcoder = proxy
        with self.assertRaises(RadioTimeError):self.playback.play('room','station:s1')
        self.assertEqual(proxy.prepared,[])

    def test_wtmc_mislabeled_mp3_hls_uses_proxy_and_mp3_transport_metadata(self):
        source='https://video.deldot.gov/live/WTMC1380.stream/playlist.m3u8'
        def transport(url,**kwargs):
            if urlsplit(url).path.endswith('Describe.ashx'):
                body=[{'element':'station','guide_id':'s342087','name':'WTMC'}]
            else:
                body=[{'element':'audio','url':source,'media_type':'mp3','bitrate':128}]
            return {'head':{'status':'200'},'body':body}
        self.playback.catalog=RadioCatalog(RadioTimeClient(transport,min_request_interval=0),self.store)
        self.room.radio_formats=lambda:('mp3','aac','wma')
        proxy=Transcoder();self.playback.transcoder=proxy
        before=list(self.room.queue)
        self.playback.play('room','station:s342087')
        self.assertEqual(len(proxy.prepared),1)
        self.assertEqual(proxy.prepared[0][0],source)
        played=self.room.calls[-1]
        self.assertEqual(played[1],proxy.prepared[0][2])
        self.assertIn('protocolInfo="http-get:*:audio/mpeg:*"',played[2])
        self.assertNotIn('protocolInfo="https:',played[2])
        self.assertEqual(self.room.queue,before)
        self.assertEqual(self.playback.session('room').item.title,'WTMC')

    def test_native_supported_wma_is_not_converted(self):
        self.catalog.resolve=lambda identity,formats: [RadioStream('https://example.org/native.wma','wma')]
        self.room.radio_formats=lambda:('mp3','aac','wma')
        proxy=Transcoder();self.playback.transcoder=proxy
        self.playback.play('room','station:s1')
        self.assertEqual(proxy.prepared,[])
        self.assertEqual(self.room.calls[-1][1],'https://example.org/native.wma')
        self.assertIn('protocolInfo="http-get:*:audio/x-ms-wma:*"',self.room.calls[-1][2])

    def test_direct_aac_transport_metadata_uses_http_get_and_actual_mime(self):
        self.catalog.resolve=lambda identity,formats: [RadioStream('https://example.org/live','aac')]
        self.room.radio_formats=lambda:('mp3','aac','wma')
        proxy=Transcoder();self.playback.transcoder=proxy
        self.playback.play('room','station:s1')
        self.assertEqual(proxy.prepared,[])
        self.assertIn('protocolInfo="http-get:*:audio/aac:*"',self.room.calls[-1][2])
        values=self.playback.values('room',{})
        self.assertTrue(values['AVTransportURI'].startswith('x-rincon-mp3radio://bridge-radio/'))

    def test_rejected_converted_alternative_revokes_its_decoder_before_retry(self):
        self.catalog.wma=True;proxy=Transcoder();self.playback.transcoder=proxy
        self.room.radio_formats=lambda:('mp3','aac')
        original=self.room.play_radio
        def play(uri,metadata):
            if uri.endswith('/0.mp3'): raise BackendError('Renderer rejected first alternative')
            self.assertEqual(list(proxy.sources),[uri])
            return original(uri,metadata)
        self.room.play_radio=play
        generation=self.playback.play('room','station:s1')
        self.assertEqual(len(proxy.prepared),2)
        self.assertEqual(list(proxy.sources.values()),[generation])

    def test_stop_converted_room_does_not_revoke_another_room(self):
        self.catalog.wma = True;proxy = Transcoder();self.playback.transcoder = proxy
        second = SimpleNamespace(config=SimpleNamespace(udn='second'),state=SimpleNamespace(backend=Room()),http_thread=None)
        second.state.backend.radio_formats = self.room.radio_formats = lambda:('mp3',)
        self.house.by_udn['second']=second;self.house.coordinator['second']='second'
        first = self.playback.play('room','station:s1');other = self.playback.play('second','station:s2')
        self.playback.transport_action(self.player.state,'AVTransport','Stop',{})
        self.assertNotIn(first,proxy.sources.values());self.assertIn(other,proxy.sources.values())

    def test_episode_takeover_does_not_apply_next_track_to_episode_bookmark(self):
        self.catalog.episode = True;self.playback.play('room','episode:t1')
        session = self.playback.session('room')
        self.room.avt['CurrentTrackURI']=session.stream
        self.playback.refresh(session)
        self.assertEqual(self.store.bookmark('episode:t1')['position'],60)
        self.now += 3;self.room.elapsed=150
        self.room.avt['CurrentTrackURI']='https://example.org/next-song.mp3'
        self.playback.refresh(session)
        self.assertIsNone(self.playback.session('room'))
        self.assertEqual(self.store.bookmark('episode:t1')['position'],60)

    def test_member_move_preserves_decoder_but_coordinator_move_retires_it(self):
        self.catalog.wma = True
        self.playback.transcoder = proxy = Transcoder()
        self.room.radio_formats = lambda: ('mp3',)
        generation = self.playback.play('room', 'station:s1')
        self.house.coordinator['member'] = 'other'
        group = dict(CurrentURI='x-rincon:other')
        self.playback.after_transport_action('room', 'AVTransport', 'SetAVTransportURI', group)
        self.assertEqual(self.playback.session('room').generation, generation)
        self.assertIn(generation, proxy.sources.values())
        self.house.coordinator['room'] = 'other'
        self.playback.after_transport_action('room', 'AVTransport', 'SetAVTransportURI', group)
        self.assertEqual(proxy.sources, {})
        self.house.coordinator['room'] = 'room'
        self.assertIsNone(self.playback.session('room'))

    def test_member_lookup_is_not_dispatched_to_old_group_after_move(self):
        self.house.coordinator['member'] = 'room'
        self.catalog.blocked = 'station:s1'
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.playback.play, 'member', self.catalog.blocked)
            try:
                self.assertTrue(self.catalog.entered.wait(1))
                self.house.coordinator['member'] = 'other'
                self.playback.after_transport_action('room', 'AVTransport', 'SetAVTransportURI',
                                                     {'CurrentURI': 'x-rincon:other'})
                self.house.coordinator['member'] = 'room'
            finally:
                self.catalog.release.set()
            with self.assertRaises(BackendError): future.result(timeout=2)
        self.assertEqual(self.room.calls, [])

    def test_episode_regroup_before_or_during_position_read_does_not_corrupt_bookmark(self):
        self.catalog.episode = True
        other = Room()
        other.position = lambda: self.fail('A retired episode read the new room')
        self.house.by_udn['other'] = SimpleNamespace(state=SimpleNamespace(backend=other))
        for during_read, identity in ((False, 'episode:t1'), (True, 'episode:t2')):
            with self.subTest(during_read=during_read):
                self.room.position = lambda: 60
                self.playback.play('room', identity)
                session = self.playback.session('room')
                self.playback.refresh(session)
                self.assertEqual(self.store.bookmark(identity)['position'], 60)
                self.now += 25
                def regroup():
                    self.house.coordinator['room'] = 'other'
                    return 139
                self.room.position = regroup
                if not during_read: regroup()
                self.playback.refresh(session)
                self.house.coordinator['room'] = 'room'
                self.assertIsNone(self.playback.session('room'))
                self.assertEqual(self.store.bookmark(identity)['position'], 60)

    def test_episode_identity_must_still_match_after_position_read(self):
        self.catalog.episode = True
        self.playback.play('room', 'episode:t1')
        session = self.playback.session('room')
        self.playback.refresh(session)
        def replace_track():
            self.room.avt['AVTransportURI'] = 'http://example.org/new-source'
            return 138
        self.room.position = replace_track
        self.now += 25
        self.playback.refresh(session)
        self.assertEqual(session.last_position, 60)
        self.assertEqual(self.store.bookmark('episode:t1')['position'], 60)

    def test_bookmark_commit_rechecks_track_after_waiting_for_store(self):
        self.catalog.episode = True
        self.playback.play('room', 'episode:t1')
        session = self.playback.session('room')
        self.playback.refresh(session)
        self.room.elapsed = 143
        self.now += 25
        def settings():
            self.room.avt['CurrentTrackURI'] = 'http://example.org/other-track'
            return {'episode_resume': True}
        with patch.object(self.store, 'settings', side_effect=settings):
            self.playback.refresh(session)
        self.assertEqual(session.last_position, 60)
        self.assertEqual(self.store.bookmark('episode:t1')['position'], 60)

    def test_silent_restore_reacquires_episode_and_seeks_to_actual_displaced_position(self):
        self.catalog.episode = True
        self.store.update_settings({'episode_resume': False})
        self.room.avt['AVTransportURI'] = 'http://bridge.local/expired-cast'
        self.playback.restore_selection('room', 'episode:t1', 'PAUSED_PLAYBACK', position=39)
        self.monitor_tick(10)
        self.assertEqual(self.room.calls, [])
        self.assertEqual(self.store.history(), [])
        values = self.playback.values('room', {})
        self.assertEqual((values['TransportState'], values['RelTime']), ('PAUSED_PLAYBACK', '0:00:39'))
        self.assertEqual(values['AVTransportURI'], radio_uri('episode:t1'))
        self.room.supports = lambda action: action == 'seek'
        sought, positions = threading.Event(), []
        self.room.seek = lambda position: (positions.append(position), sought.set())
        self.playback.transport_action(self.player.state, 'AVTransport', 'Play', {})
        self.assertTrue(sought.wait(2))
        self.assertEqual(self.room.calls, [('episode', 'https://example.org/episode:t1.mp3')])
        self.assertEqual(positions, [39])

    def test_silent_native_restore_sets_uri_without_play(self):
        def transport(action, args):
            self.room.calls.append(action)
            if action == 'SetAVTransportURI':
                self.room.avt['AVTransportURI'] = dict(args)['CurrentURI']
        self.room.transport_call = transport
        self.playback.restore_selection('room', 'station:s1', 'STOPPED')
        self.assertEqual(self.room.calls, ['SetAVTransportURI'])
        self.assertEqual(self.room.avt['AVTransportURI'], 'https://example.org/station:s1.mp3')
        self.assertEqual(self.playback.values('room', {})['TransportState'], 'STOPPED')
        self.playback.transport_action(self.player.state, 'AVTransport', 'Play', {})
        self.assertEqual(self.room.calls[-1], 'Play')
        self.assertEqual(self.playback.session('room').state, 'PLAYING')

    def test_silent_restore_rechecks_cast_ownership_after_slow_lookup(self):
        from provider_playback import guard_writes
        metadata = self.catalog.metadata
        revoked = threading.Event()
        def resolve(identity):
            revoked.set()
            return metadata(identity)
        def verify():
            if revoked.is_set(): raise BackendError('A new sender took over')
        self.catalog.metadata = resolve
        for native in (False, True):
            with self.subTest(native=native):
                revoked.clear()
                if native:
                    self.room.transport_call = lambda action, args: self.room.calls.append(action)
                with guard_writes(verify), self.assertRaises(BackendError) as cancelled:
                    self.playback.restore_selection('room', 'station:s1', 'STOPPED')
                self.assertNotIsInstance(cancelled.exception, RadioSelectionError)
                self.assertEqual(self.room.calls, [])
                self.assertIsNone(self.playback.session('room'))

    def test_profile_refresh_updates_program_and_clears_old_cover(self):
        self.store.update_settings({'cover_lookup': False})
        self.playback.art.path_for = lambda url, **kwargs: url
        self.playback.play('room', 'station:s1')
        session = self.playback.session('room')
        for song, program, cover in (('First', 'Breakfast', 'album.jpg'), ('Second', 'News', '')):
            session.item.metadata = dict(current_song=song, current_artist='Artist', current_track=program,
                                         current_album_art=cover, logo='station.jpg')
            self.playback.refresh(session)
            self.assertEqual((session.title, session.program, session.art), (song, program, cover or 'station.jpg'))
        metadata = self.playback.values('room', {})['CurrentTrackMetaData']
        self.assertIn('News', metadata)
        self.assertNotIn('Breakfast', metadata)
        self.assertNotIn('album.jpg', metadata)

    def test_same_song_keeps_authoritative_cover_when_only_program_changes(self):
        self.store.update_settings({'cover_lookup': False})
        self.playback.art.path_for = lambda url, **kwargs: url
        self.playback.play('room', 'station:s1')
        session = self.playback.session('room')
        session.item.metadata = dict(current_song='First', current_artist='Artist',
                                     current_track='Breakfast', current_album_art='album.jpg')
        self.playback.refresh(session)
        session.item.metadata.update(current_track='News', current_album_art='')
        self.playback.refresh(session)
        with patch.object(self.playback.covers, 'lookup', return_value='old.jpg'):
            self.playback.lookup_cover(session, session.song_identity)
        self.assertEqual((session.title, session.program, session.art), ('First', 'News', 'album.jpg'))

    def test_manual_episode_next_releases_overlay_only_after_success(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        self.assertIsNone(self.playback.transport_action(self.player.state,'AVTransport','Next',{}))
        self.assertIsNotNone(self.playback.session('room'))
        self.playback.after_transport_action('room','AVTransport','Next',{})
        self.assertIsNone(self.playback.session('room'))

    def test_failed_or_denied_source_selection_preserves_radio_and_decoder(self):
        self.catalog.wma=True;proxy=Transcoder();self.playback.transcoder=proxy
        self.room.radio_formats=lambda:('mp3',)
        generation=self.playback.play('room','station:s1')
        self.assertIsNone(self.playback.transport_action(self.player.state,'AVTransport','SetAVTransportURI',
            {'CurrentURI':'spotify:locked-selection'}))
        self.assertIsNotNone(self.playback.session('room'));self.assertIn(generation,proxy.sources.values())
        self.playback.after_transport_action('room','AVTransport','SetAVTransportURI',{'CurrentURI':'spotify:permitted-selection'})
        self.assertIsNone(self.playback.session('room'));self.assertNotIn(generation,proxy.sources.values())

    def test_queued_episode_keeps_artist_album_and_absolute_proxy_art(self):
        self.catalog.episode=True;captured=[]
        self.room.enqueue_item=lambda node,as_next:captured.append(node) or {'NumTracksAdded':'1'}
        self.playback.transport_action(self.player.state,'AVTransport','AddURIToQueue',
            {'EnqueuedURI':radio_uri('episode:t1'),'EnqueueAsNext':'1'})
        self.assertIn('Episode host',captured[0].res_md)
        self.assertIn('Show',captured[0].res_md)
        self.assertIn('http://bridge.local:8402/art/cover.jpg',captured[0].res_md)
        self.assertIsNone(self.playback.session('room'))

    def test_empty_episode_resolution_is_a_reportable_backend_error(self):
        self.catalog.episode=True;self.catalog.empty=True
        with self.assertRaises(BackendError):self.playback.transport_action(self.player.state,'AVTransport','AddURIToQueue',
            {'EnqueuedURI':radio_uri('episode:t1')})

    def test_old_refresh_cannot_cancel_new_session(self):
        self.playback.play('room','station:s1');old=self.playback.session('room')
        self.playback.play('room','station:s2');new=self.playback.session('room')
        self.now += 30;self.playback.refresh(old)
        self.assertIs(self.playback.session('room'),new)

    def test_episode_metadata_is_a_finite_music_track(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        values = self.playback.values('room',{})
        self.assertIn('object.item.audioItem.musicTrack',values['AVTransportURIMetaData'])
        self.assertNotIn('audioBroadcast',values['AVTransportURIMetaData'])

    def test_unknown_episode_duration_writes_valid_resume_bookmark(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        session=self.playback.session('room');session.duration=0;session.last_position=30
        self.playback.save_bookmark(session)
        self.assertEqual(self.store.bookmark('episode:t1')['position'],30)
        self.assertIsNone(self.store.bookmark('episode:t1')['duration'])

    def test_completed_episode_clears_its_resume_bookmark(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        session=self.playback.session('room');session.last_position=30
        self.playback.save_bookmark(session);self.assertIsNotNone(self.store.bookmark('episode:t1'))
        session.last_position=200;self.playback.save_bookmark(session)
        self.assertIsNone(self.store.bookmark('episode:t1'))

    def test_resume_waits_for_transition_to_expose_seek(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        session=self.playback.session('room');checks=[];seeks=[]
        self.room.supports=lambda operation:checks.append(operation) or len(checks)>1
        self.room.seek=seeks.append
        with patch.object(self.playback.stop_event,'wait',return_value=False):
            self.playback.resume_episode(session,40)
        self.assertEqual(seeks,[40]);self.assertEqual(len(checks),2)

    def test_live_controls_do_not_advertise_unsupported_stop(self):
        self.room.supports=lambda operation:operation=='radio_play'
        self.playback.play('room','station:s1')
        self.assertEqual(self.playback.values('room',{})['CurrentTransportActions'],'Play')

    def test_finite_overlay_keeps_real_queue_count_and_play_mode(self):
        self.catalog.episode=True;self.playback.play('room','episode:t1')
        underlying={'NumberOfTracks':'3','NrTracks':'3','CurrentTrack':'2','Track':'2',
                    'CurrentPlayMode':'REPEAT_ALL','PlayMode':'REPEAT_ALL'}
        values=self.playback.values('room',underlying)
        for key,value in underlying.items():self.assertEqual(values[key],value)


if __name__ == '__main__':unittest.main()
