"""Global alarm production bindings, including real Sonos HTTP/SOAP callbacks."""
from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from alarm_runtime import (HouseholdAlarmExecutor, RadioAlarmProvider, attach_alarms,
                           chime_wav)
from alarms import AlarmError, AlarmMediaRef, AlarmProviderRegistry, AlarmService, AlarmStore
from backends import BackendError
from radio_catalog import RadioItem
from radio_playback import RadioPlayback, radio_uri
from radio_store import RadioStore
from test_alarms import Clock


class Catalog:
    def __init__(self): self.resolutions = []
    def metadata(self, identity): return RadioItem(identity, 'Alarm station', 'station')
    def resolve(self, identity, formats=()):
        self.resolutions.append(identity)
        return [SimpleNamespace(url='https://station.example/live.mp3')]


class Room:
    def __init__(self, name, *, native=True):
        self.key = name
        self.backend = SimpleNamespace(name='sonos' if native else 'ha')
        self.ref = self.backend.name, name
        self.available = True
        self.binding = SimpleNamespace(is_sonos=native, native_url='http://192.0.2.1:1400')
        self.avt = {'AVTransportURI': 'queue:original'}
        self.calls, self.queue = [], ['saved song one', 'saved song two']
        self.operations = {'radio_play','volume','mute','stop','group','provider_play'}
    def require(self, operation):
        if operation not in self.operations: raise BackendError('Unavailable ' + operation)
    def supports(self, operation): return operation in self.operations
    def send_volume(self, value): self.calls.append(('volume', value))
    def send_mute(self, value): self.calls.append(('mute', value))
    def play_radio(self, uri, metadata):
        self.calls.append(('radio', uri)); self.avt['AVTransportURI'] = uri
    def play_provider(self, uri, kind):
        self.calls.append(('provider', uri, kind)); self.avt['AVTransportURI'] = uri
    def read_group_members(self): return self.members
    def unjoin(self):
        self.calls.append(('unjoin',))
        self.members = [self.key]
    def stop(self): self.calls.append(('stop',))
    def track_reference(self): return self.avt['AVTransportURI']
    def track(self): return None


class Household:
    def __init__(self, grouped=False, *, native=True):
        self.lock = threading.RLock(); self.logs = []; self.log = self.logs.append
        self.players = [SimpleNamespace(config=SimpleNamespace(udn=name), component_key='component:' + name,
            state=SimpleNamespace(backend=Room(name, native=native)), http_thread=None) for name in ('kitchen','patio')]
        self.by_udn = {p.config.udn:p for p in self.players}
        self.coordinator = {'kitchen':'kitchen','patio':'kitchen' if grouped else 'patio'}
        for player in self.players:
            player.state.backend.members = [member.config.udn for member in self.members(player.config.udn)]
    def members(self, udn):
        coordinator = self.coordinator[udn]
        return [p for p in self.players if self.coordinator[p.config.udn] == coordinator]
    def group_id(self, udn):
        with self.lock: return self.coordinator[udn] + ':1'


class Runtime(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / 'bridge.json'; self.config.write_text('{}')
        self.clock = Clock(); self.house = Household(grouped=True)
        self.catalog, self.radio = Catalog(), RadioStore()
        self.radio.add_favorite(RadioItem('station:s1','Station one','station'))
        self.playback = RadioPlayback(self.house,self.catalog,self.radio,log=lambda _:None)
        self.playback.art.path_for = lambda *args,**kwargs:'/art/alarm-fixture.jpg'
        self.addCleanup(self.playback.close)
        self.house.radio_playback = self.playback
        profile = patch.object(self.playback,'refresh_profile')
        profile.start(); self.addCleanup(profile.stop)

    def setup_service(self, config=None):
        store = AlarmStore(Path(self.temp.name) / ('alarms-%d.sqlite' % len(list(Path(self.temp.name).glob('*.sqlite')))))
        runtime = HouseholdAlarmExecutor(self.house,store,config,clock=self.clock)
        registry = AlarmProviderRegistry(); registry.register('radio',RadioAlarmProvider(self.catalog,self.radio))
        service = AlarmService(store,providers=registry,executor=runtime.callbacks(),clock=self.clock,
            log=lambda _:None,room_resolver=runtime.udn,handle_sleep=True,bridge_sleep=runtime.bridge_sleep,
            group_id_resolver=runtime.group_id)
        self.addCleanup(service.close)
        return service,runtime

    def alarm(self,service,**values):
        return service.save({'media_ref':{'provider':'radio','content_id':'station:s1'},'room':'kitchen',
            'time':'12:00:00','duration':30,'include_linked':True,'volume':37,**values})

    def physical_groups(self, *groups):
        # As in Household, a topology update reaches the backend before the
        # virtual map. Only group_target synchronizes that map on demand.
        reports = {}
        for members in groups:
            for member in members:
                reports[member] = (members[0], (members[0], frozenset(members)))
        def group_target(udn):
            self.house.coordinator = {key: report[0] for key, report in reports.items()}
            return reports[udn]
        self.house.group_target = group_target
        return reports

    def test_linked_alarm_rechecks_physical_group_before_selecting_old_leader(self):
        self.physical_groups(('kitchen',), ('patio',))
        self.assertEqual(self.house.coordinator['patio'], 'kitchen')
        service, runtime = self.setup_service()
        alarm = self.alarm(service, room='patio')
        result = service.run_now(alarm['id'])
        self.assertEqual(result['status'], 'playing')
        self.assertEqual(self.house.players[0].state.backend.calls, [])
        self.assertIn(('radio', 'https://station.example/live.mp3'), self.house.players[1].state.backend.calls)
        self.assertTrue(runtime.owns_playback('patio'))
        self.assertFalse(runtime.owns_playback('kitchen'))

    def test_regroup_before_expiry_does_not_stop_the_other_rooms_identical_chime(self):
        self.physical_groups(('kitchen',), ('patio',))
        service, runtime = self.setup_service()
        media = {'provider': 'chime', 'content_id': 'default'}
        early = self.alarm(service, room='kitchen', duration=5, media_ref=media)
        late = self.alarm(service, room='patio', duration=30, media_ref=media)
        service.run_now(early['id'])
        service.run_now(late['id'])
        self.physical_groups(('patio', 'kitchen'))
        self.assertEqual(self.house.coordinator['kitchen'], 'kitchen')
        self.clock.advance(5)
        service.tick()
        self.assertEqual([r['status'] for r in service.store.runs()], ['superseded', 'playing'])
        for player in self.house.players: self.assertNotIn(('stop',), player.state.backend.calls)
        self.assertTrue(runtime.owns_playback('kitchen'))
        self.clock.advance(25)
        service.tick()
        self.assertEqual(self.house.players[1].state.backend.calls.count(('stop',)), 1)
        self.assertFalse(runtime.owns_playback('patio'))

    def test_regroup_at_final_backend_stop_check_revokes_alarm_and_sleep_expiry(self):
        from provider_playback import check_writes
        for kind in ('alarm', 'sleep'):
            with self.subTest(kind=kind):
                self.physical_groups(('kitchen',), ('patio',))
                service, _ = self.setup_service()
                room = self.house.players[0].state.backend
                if kind == 'alarm':
                    alarm = self.alarm(service, duration=5, enabled=False,
                                       media_ref={'provider': 'chime', 'content_id': 'default'})
                    service.run_now(alarm['id'])
                else:
                    service.set_sleep_timer('kitchen', 5)
                def regroup_at_dispatch():
                    self.physical_groups(('patio', 'kitchen'))
                    check_writes()
                    room.calls.append(('stop',))
                self.clock.advance(5)
                with patch.object(room, 'stop', side_effect=regroup_at_dispatch) as pending:
                    service.tick()
                    pending.assert_called_once()
                for player in self.house.players: self.assertNotIn(('stop',), player.state.backend.calls)
                if kind == 'alarm':
                    self.assertEqual(service.store.runs()[0]['status'], 'superseded')
                else:
                    self.assertEqual(service.sleep_timer('kitchen')['RemainingSleepTimerDuration'], '')

    def test_hidden_physical_leader_change_during_radio_lookup_cancels_dispatch(self):
        reports = self.physical_groups(('kitchen',), ('patio',))
        reports['kitchen'] = ('kitchen', ('hidden-one', frozenset(('hidden-one', 'kitchen'))))
        service, _ = self.setup_service()
        alarm = self.alarm(service)
        resolve = self.catalog.resolve
        def move(*args, **kwargs):
            reports['kitchen'] = ('kitchen', ('hidden-two', frozenset(('hidden-two', 'kitchen'))))
            return resolve(*args, **kwargs)
        self.catalog.resolve = move
        self.assertEqual(service.run_now(alarm['id'])['status'], 'uncertain')
        for player in self.house.players: self.assertEqual(player.state.backend.calls, [])
        self.assertIsNone(self.playback.session('kitchen'))

    def test_other_member_moving_and_clearing_saved_queue_keep_live_radio_alarm(self):
        self.physical_groups(('kitchen', 'patio'))
        service, runtime = self.setup_service()
        alarm = self.alarm(service)
        service.run_now(alarm['id'])
        self.assertTrue(runtime.owns_playback('patio'))
        runtime.before_action('kitchen', 'AVTransport', 'SetAVTransportURI',
                              {'CurrentURI': 'x-rincon:other'}, coordinator=False)
        self.physical_groups(('kitchen',), ('patio',))
        runtime.before_action('kitchen', 'AVTransport', 'RemoveAllTracksFromQueue', {}, coordinator=False)
        self.assertTrue(runtime.owns_playback('kitchen'))
        self.assertFalse(runtime.owns_playback('patio'))
        self.clock.advance(30)
        service.tick()
        self.assertEqual(service.store.runs()[0]['status'], 'expired')
        self.assertIn(('stop',), self.house.players[0].state.backend.calls)
        self.assertIsNone(self.playback.session('kitchen'))

    def test_cast_ownership_clears_on_snooze_and_manual_queue_takeover(self):
        service, runtime = self.setup_service()
        alarm = self.alarm(service, media_ref={'provider': 'chime', 'content_id': 'default'})
        service.run_now(alarm['id'])
        self.assertTrue(runtime.owns_playback('patio'))
        service.snooze('kitchen')
        self.assertFalse(runtime.owns_playback('kitchen'))
        service.stop('kitchen')
        for action in ('Stop', 'Pause'):
            with self.subTest(action=action):
                self.clock.advance(1)
                service.run_now(alarm['id'])
                self.assertTrue(runtime.owns_playback('kitchen'))
                room = self.house.players[0].state.backend
                room.avt['AVTransportURI'] = 'x-rincon-queue:manual#0'
                runtime.before_action('kitchen', 'AVTransport', 'SetAVTransportURI',
                                      {'CurrentURI': room.avt['AVTransportURI']})
                self.assertFalse(runtime.owns_playback('kitchen'))
                self.assertIsNone(service.action('AVTransport', action, {}, 'kitchen'))
                self.assertEqual(service.store.runs()[-1]['status'], 'superseded')
                self.assertEqual(room.calls.count(('stop',)), 1)

    def test_external_restore_of_pre_alarm_queue_is_a_takeover_even_during_event_lag(self):
        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                service, runtime = self.setup_service()
                room = self.house.players[0].state.backend
                room.avt['AVTransportURI'] = original = 'x-rincon-queue:kitchen#0'
                alarm = self.alarm(service, media_ref={'provider': 'chime', 'content_id': 'default'})
                if delayed:
                    with patch.object(room, 'play_radio'):
                        service.run_now(alarm['id'])
                    self.assertTrue(runtime.owns_playback('kitchen'))
                    room.avt['AVTransportURI'] = 'x-rincon-buzzer:0'
                    self.assertTrue(runtime.owns_playback('kitchen'))
                else:
                    service.run_now(alarm['id'])
                # An external controller bypasses before_action. This was the
                # previous source only a fraction of a second ago.
                room.avt['AVTransportURI'] = original
                self.assertFalse(runtime.owns_playback('kitchen'))
                self.assertIsNone(service.action('AVTransport', 'Pause', {}, 'kitchen'))
                self.assertEqual(service.store.runs()[0]['status'], 'superseded')
                self.assertNotIn(('stop',), room.calls)

    def test_radio_alarm_round_trips_the_favorite_uri_used_by_the_native_editor(self):
        from xml.etree import ElementTree as ET
        service, _ = self.setup_service()
        self.alarm(service)
        listing = service.action('AlarmClock', 'ListAlarms', {})
        alarm = ET.fromstring(listing['CurrentAlarmList'])[0].attrib
        self.assertEqual(alarm['ProgramURI'], 'x-rincon-mp3radio://bridge-radio/station%3As1')
        self.assertIn('Station one', alarm['ProgramMetaData'])
        alarm['StartLocalTime'] = alarm.pop('StartTime')
        service.action('AlarmClock', 'UpdateAlarm', dict(alarm, Volume='13'))
        saved, = service.list()
        self.assertEqual(saved['volume'], 13)
        self.assertEqual(saved['media_ref'], dict(provider='radio', content_id='station:s1', account_ref=None))

    def test_live_alarm_uses_actual_radio_path_and_group_volume_without_queue_clear(self):
        service,runtime = self.setup_service(); self.alarm(service)
        self.clock.advance(10); service.tick()
        for player in self.house.players:
            self.assertIn(('volume',37),player.state.backend.calls)
            self.assertIn(('mute',False),player.state.backend.calls)
            self.assertEqual(player.state.backend.queue,['saved song one','saved song two'])
        self.assertIn(('radio','https://station.example/live.mp3'),self.house.players[0].state.backend.calls)
        self.assertEqual(service.store.runs()[-1]['status'],'playing')

    def test_selected_room_is_isolated_when_linked_zones_disabled(self):
        service,runtime = self.setup_service(); self.alarm(service,room='patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertIn(('unjoin',),self.house.players[1].state.backend.calls)
        self.assertEqual(self.house.coordinator['patio'],'patio')
        self.assertFalse(any(c[0]=='radio' for c in self.house.players[0].state.backend.calls))
        self.assertIn(('radio','https://station.example/live.mp3'),self.house.players[1].state.backend.calls)

    def test_linked_alarm_is_visible_to_coordinator_and_member(self):
        service,runtime = self.setup_service(); alarm = self.alarm(service,room='patio')
        self.clock.advance(10); service.tick()
        for room in ('kitchen','patio'):
            running = service.action('AVTransport','GetRunningAlarmProperties',{},room)
            self.assertEqual(running['GroupID'],'kitchen:1')
            self.assertEqual(running['AlarmID'],str(alarm['id']))
            self.assertEqual(service.event_values('AVTransport',room)['AlarmRunning'],'1')
        service.snooze('kitchen')
        self.assertEqual(service.active('patio')[0]['status'],'snoozed')
        self.assertEqual(service.action('AVTransport','GetRunningAlarmProperties',{},'patio')['GroupID'],'kitchen:1')
        service.stop('patio')
        self.assertEqual(service.active('kitchen'),[])

    def test_pause_cancels_owned_snooze_without_stopping_speaker_again_or_resuming(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='patio',duration=None,
                   media_ref={'provider':'chime','content_id':'default'})
        self.clock.advance(10); service.tick()
        run = service.store.runs()[-1]
        room = self.house.players[0].state.backend
        service.snooze('kitchen')
        self.assertEqual(room.avt['AVTransportURI'],'x-rincon-buzzer:0')
        self.assertTrue(runtime.owns(run['context'],run['handle']))
        self.assertEqual(service.action('AVTransport','Pause',{},'patio'),{})
        self.assertEqual(service.store.run(run['id'])['status'],'stopped')
        for member in ('kitchen','patio'):
            events = service.event_values('AVTransport',member)
            self.assertEqual((events['AlarmRunning'],events['SnoozeRunning']),('0','0'))
        self.clock.advance(541); service.tick()
        self.assertEqual(service.store.run(run['id'])['status'],'stopped')
        self.assertEqual(len([call for call in room.calls if call[0]=='stop']),1)
        self.assertEqual(len([call for call in room.calls if call[0]=='radio']),1)

    def test_pause_after_manual_selection_during_snooze_is_forwarded(self):
        service,runtime = self.setup_service()
        self.alarm(service,media_ref={'provider':'chime','content_id':'default'})
        self.clock.advance(10); service.tick()
        run = service.store.runs()[-1]
        room = self.house.players[0].state.backend
        service.snooze('kitchen')
        runtime.before_action('component:kitchen','AVTransport','SetAVTransportURI',
                              {'CurrentURI':room.avt['AVTransportURI']})
        self.assertFalse(runtime.owns(run['context'],run['handle']))
        self.assertIsNone(service.action('AVTransport','Pause',{},'kitchen'))
        self.assertEqual(service.store.run(run['id'])['status'],'snoozed')
        self.assertEqual(len([call for call in room.calls if call[0]=='stop']),1)

    def test_unjoined_alarm_is_visible_only_in_its_new_group(self):
        service,runtime = self.setup_service(); self.alarm(service,room='patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertEqual(service.action('AVTransport','GetRunningAlarmProperties',{},'patio')['GroupID'],'patio:1')
        self.assertEqual(service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')['AlarmID'],'0')
        self.assertEqual(service.active('kitchen'),[])

    def test_regrouped_target_revokes_alarm_ownership_without_stopping_previous_group(self):
        service,runtime = self.setup_service(); self.alarm(service,room='patio')
        self.clock.advance(10); service.tick()
        run = service.store.runs()[-1]
        self.house.coordinator['patio'] = 'patio'
        self.assertEqual(service.active('kitchen'),[])
        self.assertFalse(runtime.owns(run['context'],run['handle']))
        self.clock.advance(1); service.tick()
        self.assertEqual(service.store.run(run['id'])['status'],'superseded')
        self.assertNotIn(('stop',),self.house.players[0].state.backend.calls)

    def test_same_group_occurrences_do_not_restart_a_linked_alarm(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='kitchen'); self.alarm(service,room='patio')
        self.clock.advance(10); service.tick()
        plays = [call for player in self.house.players for call in player.state.backend.calls if call[0]=='radio']
        self.assertEqual(len(plays),1)
        self.assertEqual(sorted(run['status'] for run in service.store.runs()),['playing','superseded'])

    def test_standalone_occurrence_can_leave_a_ringing_linked_group(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='kitchen'); self.alarm(service,room='patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertEqual(self.house.coordinator['patio'],'patio')
        self.assertEqual([run['status'] for run in service.store.runs()],['playing','playing'])
        for player in self.house.players:
            self.assertEqual(len([call for call in player.state.backend.calls if call[0]=='radio']),1)
        service.stop('patio')
        self.assertEqual(service.active('kitchen')[0]['status'],'playing')
        self.assertNotIn(('stop',),self.house.players[0].state.backend.calls)

    def test_duplicate_standalone_occurrence_in_same_room_stays_superseded(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='patio',include_linked=False)
        self.alarm(service,room='patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertEqual([run['status'] for run in service.store.runs()],['playing','superseded'])
        self.assertEqual(len([call for call in self.house.players[1].state.backend.calls if call[0]=='radio']),1)

    def test_duplicate_standalone_occurrences_use_canonical_backend_room_alias(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='sonos:patio',include_linked=False)
        self.alarm(service,room='sonos:patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertEqual([run['status'] for run in service.store.runs()],['playing','superseded'])
        self.assertEqual(len([call for call in self.house.players[1].state.backend.calls if call[0]=='radio']),1)

    def test_duplicate_standalone_occurrences_match_mixed_room_aliases(self):
        service,runtime = self.setup_service()
        self.alarm(service,room='component:patio',include_linked=False)
        self.alarm(service,room='patio',include_linked=False)
        self.clock.advance(10); service.tick()
        self.assertEqual([run['status'] for run in service.store.runs()],['playing','superseded'])
        self.assertEqual(len([call for call in self.house.players[1].state.backend.calls if call[0]=='radio']),1)

    def test_alarm_events_do_not_wait_for_household_lock(self):
        service,runtime = self.setup_service(); self.alarm(service,room='patio')
        self.clock.advance(10); service.tick()
        locked,release,done = threading.Event(),threading.Event(),threading.Event()
        result,errors = [],[]
        def hold_household():
            with self.house.lock:
                locked.set(); release.wait(3)
        def read_events():
            try: result.append(service.event_values('AVTransport','kitchen'))
            except Exception as error: errors.append(error)
            finally: done.set()
        holder = threading.Thread(target=hold_household); holder.start()
        self.assertTrue(locked.wait(1))
        reader = threading.Thread(target=read_events); reader.start()
        try: self.assertTrue(done.wait(1),'Alarm event acquired household lock while holding the alarm store')
        finally:
            release.set(); holder.join(2); reader.join(2)
        self.assertEqual(errors,[])
        self.assertEqual(result[0]['AlarmRunning'],'1')

    def test_same_uri_manual_selection_revokes_alarm_duration(self):
        service,runtime = self.setup_service(); self.alarm(service)
        self.clock.advance(10); service.tick()
        room = self.house.players[0].state.backend
        runtime.before_action('component:patio','AVTransport','SetAVTransportURI',{'CurrentURI':room.avt['AVTransportURI']})
        self.clock.advance(30); service.tick()
        self.assertEqual(service.store.runs()[-1]['status'],'superseded')
        self.assertNotIn(('stop',),room.calls)

    def test_radio_lookup_deleted_by_web_sends_no_volume_play_or_chime(self):
        service, _ = self.setup_service()
        alarm = self.alarm(service)
        web = AlarmService(service.store.path, clock=self.clock, log=lambda _: None)
        self.addCleanup(web.close)
        original = self.catalog.resolve
        def delete_during_stream_selection(*args, **kwargs):
            web.delete(alarm['id'])
            return original(*args, **kwargs)
        self.catalog.resolve = delete_during_stream_selection
        self.clock.advance(10)
        service.tick()
        self.assertEqual(service.store.runs()[0]['status'], 'cancelled')
        self.assertIsNone(self.playback.session('kitchen'))
        for player in self.house.players:
            self.assertEqual(player.state.backend.calls, [])

    def test_radio_final_lookup_crossing_grace_sends_no_volume_play_or_chime(self):
        service, _ = self.setup_service()
        self.alarm(service)
        resolve = self.catalog.resolve
        def late(*args, **kwargs):
            self.clock.advance(3)
            return resolve(*args, **kwargs)
        self.catalog.resolve = late
        self.clock.advance(10 + 299)
        service.tick()
        self.assertEqual(self.catalog.resolutions, ['station:s1'])
        self.assertEqual(service.store.runs()[0]['status'], 'missed')
        self.assertIsNone(self.playback.session('kitchen'))
        for player in self.house.players: self.assertEqual(player.state.backend.calls, [])

    def test_linked_radio_retry_never_overrides_successful_same_time_chime(self):
        service, _ = self.setup_service()
        self.alarm(service, room='patio', volume=90)
        self.alarm(service, volume=12, media_ref={'provider': 'chime', 'content_id': 'default'})
        with patch.object(self.catalog, 'metadata', side_effect=BackendError('offline')):
            self.clock.advance(10)
            service.tick()
        self.clock.advance(5)
        service.tick()
        self.assertEqual([run['status'] for run in service.store.runs()], ['superseded', 'playing'])
        self.assertIsNone(self.playback.session('kitchen'))
        for player in self.house.players:
            self.assertEqual([c for c in player.state.backend.calls if c[0] == 'volume'], [('volume', 12)])

    def test_delete_after_sonos_set_uri_prevents_the_separate_play_command(self):
        service, _ = self.setup_service()
        alarm = self.alarm(service)
        web = AlarmService(service.store.path, clock=self.clock, log=lambda _: None)
        self.addCleanup(web.close)
        room = self.house.players[0].state.backend
        dispatched = []
        def transport(action, arguments):
            dispatched.append(action)
            if action == 'SetAVTransportURI':
                room.avt['AVTransportURI'] = dict(arguments)['CurrentURI']
                web.delete(alarm['id'], expected_revision=alarm['revision'])
        room.transport_call = transport
        self.clock.advance(10)
        service.tick()
        self.assertEqual(dispatched, ['SetAVTransportURI'])
        self.assertEqual(service.store.runs()[0]['status'], 'cancelled')
        self.assertIsNone(self.playback.session('kitchen'))
        self.assertFalse(any(call[0] == 'radio' for call in room.calls))

    def test_sonos_second_dispatch_check_does_not_repeat_volume_or_mute(self):
        service, _ = self.setup_service()
        alarm = self.alarm(service)
        room = self.house.players[0].state.backend
        dispatched = []
        def transport(action, arguments):
            dispatched.append(action)
            if action == 'SetAVTransportURI':
                room.avt['AVTransportURI'] = dict(arguments)['CurrentURI']
        room.transport_call = transport
        run = service.run_now(alarm['id'])
        self.assertEqual(run['status'], 'playing')
        self.assertEqual(dispatched, ['SetAVTransportURI', 'Play'])
        for player in self.house.players:
            self.assertEqual(player.state.backend.calls, [('volume', 37), ('mute', False)])

    def test_radio_selection_failure_can_chime_and_manual_selection_releases_controls(self):
        service, runtime = self.setup_service()
        self.alarm(service)
        self.catalog.resolve = lambda *args, **kwargs: []
        self.clock.advance(10)
        service.tick()
        run = service.store.runs()[0]
        self.assertEqual((run['status'], run['fallback']), ('playing', True))
        room = self.house.players[0].state.backend
        self.assertEqual(room.calls.count(('radio', 'x-rincon-buzzer:0')), 1)
        runtime.before_action('kitchen', 'AVTransport', 'SetAVTransportURI', {})
        room.avt['AVTransportURI'] = 'queue:manual'
        service.tick()
        for action in ('Pause', 'Stop'):
            self.assertIsNone(service.action('AVTransport', action, {}, 'kitchen'))
        self.assertNotIn(('stop',), room.calls)
        self.assertIsNone(service.store.get_meta('runtime-handle:' + run['handle']))

    def test_lost_radio_renderer_ack_does_not_chime_or_trap_unowned_controls(self):
        service, _ = self.setup_service()
        alarm = self.alarm(service)
        room = self.house.players[0].state.backend
        def lost_ack(uri, metadata):
            room.calls.append(('radio', uri))
            raise BackendError('renderer acknowledgement lost')
        room.play_radio = lost_ack
        self.clock.advance(10)
        service.tick()
        run = service.store.runs()[0]
        self.assertEqual(run['status'], 'uncertain')
        self.assertIsNone(run['handle'])
        self.assertEqual([c for c in room.calls if c[0] == 'radio'],
                         [('radio', 'https://station.example/live.mp3')])
        for action in ('Stop', 'Pause'):
            self.assertIsNone(service.action('AVTransport', action, {}, 'kitchen'))
        web = AlarmService(service.store.path, clock=self.clock, log=lambda _: None)
        self.addCleanup(web.close)
        web.delete(alarm['id'])
        service.tick()
        self.assertEqual(service.store.run(run['id'])['status'], 'cancelled')
        self.assertNotIn(('stop',), room.calls)

    def test_identical_chimes_have_distinct_owners_even_with_an_older_sleep_timer(self):
        service, runtime = self.setup_service()
        media = {'provider': 'chime', 'content_id': 'default'}
        self.alarm(service, duration=120, media_ref=media)
        self.alarm(service, time='12:01:30', duration=120, media_ref=media)
        self.clock.advance(10)
        service.tick()
        first = service.store.runs()[0]
        service.set_sleep_timer('kitchen', 120)
        timer = service.store.sleep('kitchen')
        self.assertTrue(runtime.owns(first['context'], first['handle']))
        self.clock.advance(90)
        service.tick()
        first, second = service.store.runs()
        self.assertEqual((first['status'], second['status']), ('superseded', 'playing'))
        self.assertFalse(runtime.owns(timer['context'], timer['handle']))
        room = self.house.players[0].state.backend
        self.assertEqual(room.calls.count(('radio', 'x-rincon-buzzer:0')), 2)
        self.clock.advance(30)
        service.tick()
        self.assertNotIn(('stop',), room.calls)
        self.assertTrue(runtime.owns(second['context'], second['handle']))
        self.assertIsNone(service.store.get_meta('runtime-handle:' + timer['handle']))
        self.clock.advance(90)
        service.tick()
        self.assertEqual(room.calls.count(('stop',)), 1)
        self.assertEqual(service.store.db.execute(
            "SELECT count(*) FROM meta WHERE key GLOB 'runtime-handle:*'").fetchone()[0], 0)

    def test_identical_radio_selections_revoke_prior_sleep_handle_and_retain_new_owner(self):
        service, runtime = self.setup_service()
        alarm = self.alarm(service, duration=120)
        service.run_now(alarm['id'])
        first = service.store.runs()[0]
        service.set_sleep_timer('kitchen', 30)
        timer = service.store.sleep('kitchen')
        self.clock.advance(1)
        service.run_now(alarm['id'])
        second = service.store.runs()[-1]
        self.assertFalse(runtime.owns(first['context'], first['handle']))
        self.assertFalse(runtime.owns(timer['context'], timer['handle']))
        self.assertTrue(runtime.owns(second['context'], second['handle']))
        self.clock.advance(29)
        service.tick()
        self.assertNotIn(('stop',), self.house.players[0].state.backend.calls)

    def test_same_chime_is_protected_during_the_renderer_acknowledgement_gap(self):
        service, _ = self.setup_service()
        alarm = self.alarm(service, duration=5, media_ref={'provider': 'chime', 'content_id': 'default'})
        first = service.run_now(alarm['id'])
        self.clock.advance(5)
        room = self.house.players[0].state.backend
        original = room.play_radio
        def tick_before_acknowledging(*args):
            original(*args)
            service.tick()
        with patch.object(room, 'play_radio', side_effect=tick_before_acknowledging):
            second = service.run_now(alarm['id'])
        service.tick()
        self.assertNotIn(('stop',), room.calls)
        self.assertEqual(service.store.run(first['id'])['status'], 'superseded')
        self.assertEqual(service.store.run(second['id'])['status'], 'playing')

    def test_sleep_replaced_during_final_runtime_ownership_check_does_not_stop(self):
        service, runtime = self.setup_service()
        service.set_sleep_timer('kitchen', 10)
        self.clock.advance(10)
        owns = runtime.owns
        def replace(context, handle):
            owned = owns(context, handle)
            service.set_sleep_timer('kitchen', 600)
            return owned
        # The service captured its first ownership callback at construction.
        # This wraps the final check inside the production stop implementation.
        with patch.object(runtime, 'owns', side_effect=replace):
            service.tick()
        self.assertNotIn(('stop',), self.house.players[0].state.backend.calls)
        self.assertEqual(service.sleep_timer('kitchen')['RemainingSleepTimerDuration'], '0:10:00')

    def test_sleep_replacement_and_restart_remove_orphans_without_dropping_live_handles(self):
        service, runtime = self.setup_service()
        alarm = self.alarm(service)
        service.run_now(alarm['id'])
        run = service.store.runs()[0]
        service.set_sleep_timer('kitchen', 600)
        first = service.store.sleep('kitchen')
        service.set_sleep_timer('kitchen', 600)
        second = service.store.sleep('kitchen')
        self.assertIsNone(service.store.get_meta('runtime-handle:' + first['handle']))
        service.store.set_meta('runtime-handle:orphan', {'room': 'removed'})
        service.close()
        store = AlarmStore(service.store.path)
        runtime = HouseholdAlarmExecutor(self.house, store, clock=self.clock)
        restarted = AlarmService(store, executor=runtime.callbacks(), clock=self.clock, log=lambda _: None)
        self.addCleanup(restarted.close)
        self.assertIsNone(store.get_meta('runtime-handle:orphan'))
        self.assertTrue(runtime.owns(run['context'], run['handle']))
        self.assertTrue(runtime.owns(second['context'], second['handle']))

    def test_controlled_radio_reconnect_keeps_alarm_duration_ownership(self):
        service,runtime=self.setup_service();self.alarm(service)
        self.clock.advance(10);service.tick()
        run=service.store.runs()[-1]
        self.playback.play('kitchen','station:s1',retry_count=1,reconnect=self.playback.session('kitchen'))
        self.playback.session('kitchen').retries = 0
        self.assertTrue(runtime.owns(run['context'],run['handle']))
        self.clock.advance(30);service.tick()
        self.assertIn(('stop',),self.house.players[0].state.backend.calls)

    def test_sleep_timer_stops_reconnected_radio_after_stream_and_retry_count_change(self):
        service, runtime = self.setup_service()
        self.playback.play('kitchen', 'station:s1')
        first = self.playback.session('kitchen')
        service.set_sleep_timer('patio', 45)
        timer = service.store.sleep('patio')
        with patch.object(self.catalog, 'resolve', return_value=[SimpleNamespace(url='https://alt.example/live.mp3')]):
            self.playback.play('kitchen', first.item_id, retry_count=1, reconnect=first)
        self.playback.session('kitchen').retries = 0
        self.clock.advance(45)
        self.assertTrue(runtime.owns(timer['context'], timer['handle']))
        service.tick()
        self.assertEqual(self.house.players[0].state.backend.calls.count(('stop',)), 1)
        self.assertIsNone(self.playback.session('kitchen'))
        self.assertIsNone(service.store.get_meta('runtime-handle:' + timer['handle']))

    def test_backend_radio_identity_on_reconnect_and_manual_takeover(self):
        service, runtime = self.setup_service()
        self.alarm(service)
        room = self.house.players[0].state.backend
        def play(uri, metadata):
            # The renderer reports an HTTP equivalent of the returned proxy URI.
            room.avt['AVTransportURI'] = 'http://proxy.example/' + str(len(self.catalog.resolutions))
            return room.avt['AVTransportURI'].replace('http://', 'x-rincon-mp3radio://')
        with patch.object(room, 'play_radio', side_effect=play):
            self.clock.advance(10)
            service.tick()
            run = service.store.runs()[-1]
            self.assertTrue(runtime.owns(run['context'], run['handle']))
            self.playback.play('kitchen', 'station:s1', retry_count=1, reconnect=self.playback.session('kitchen'))
            self.assertTrue(runtime.owns(run['context'], run['handle']))
        room.avt['AVTransportURI'] = 'http://proxy.example/manual'
        self.clock.advance(30)
        service.tick()
        self.assertNotIn(('stop',), room.calls)
        self.assertEqual(service.store.run(run['id'])['status'], 'superseded')

    def test_sleep_capture_and_alarm_follow_reconnect_but_not_another_selection_retry(self):
        service, runtime = self.setup_service()
        alarm = self.alarm(service, duration=120)
        service.run_now(alarm['id'])
        run = service.store.runs()[0]
        original = self.playback.session('kitchen')
        self.playback.play('kitchen', original.item_id, retry_count=1, reconnect=original)
        service.set_sleep_timer('kitchen', 30)
        timer = service.store.sleep('kitchen')
        first_retry = self.playback.session('kitchen')
        self.playback.play('kitchen', first_retry.item_id, retry_count=2, reconnect=first_retry)
        current = self.playback.session('kitchen')
        current.retries = 0
        self.assertEqual(current.selection_generation, original.generation)
        for owner in (timer, run):
            self.assertTrue(runtime.owns(owner['context'], owner['handle']))
        self.playback.play('kitchen', original.item_id)
        manual = self.playback.session('kitchen')
        self.playback.play('kitchen', manual.item_id, retry_count=1, reconnect=manual)
        for owner in (timer, run):
            self.assertFalse(runtime.owns(owner['context'], owner['handle']))
        self.clock.advance(120)
        service.tick()
        self.assertNotIn(('stop',), self.house.players[0].state.backend.calls)

    def test_radio_fixture_without_selection_generation_uses_exact_generation(self):
        service, runtime = self.setup_service()
        alarm = self.alarm(service)
        service.run_now(alarm['id'])
        run = service.store.runs()[0]
        session = self.playback.session('kitchen')
        fixture = SimpleNamespace(generation=session.generation, retries=0)
        with patch.object(self.playback, 'session', return_value=fixture):
            service.set_sleep_timer('kitchen', 30)
            timer = service.store.sleep('kitchen')
            for owner in (run, timer):
                self.assertTrue(runtime.owns(owner['context'], owner['handle']))
            fixture.generation = 'new-selection'
            fixture.retries = 1
            for owner in (run, timer):
                self.assertFalse(runtime.owns(owner['context'], owner['handle']))

    def test_duration_stops_real_bound_backend_and_clears_radio_session(self):
        service,runtime = self.setup_service(); self.alarm(service)
        self.clock.advance(10); service.tick(); self.clock.advance(30); service.tick()
        self.assertIn(('stop',),self.house.players[0].state.backend.calls)
        self.assertIsNone(self.playback.session('kitchen'))

    def test_room_aliases_map_to_stable_virtual_identity(self):
        service,runtime = self.setup_service()
        for alias in ('kitchen','component:kitchen','sonos:kitchen'):
            self.assertEqual(runtime.udn(alias),'kitchen')
        self.assertEqual(runtime.player('component:patio').config.udn,'kitchen')

    def test_native_chime_fallback_starts_real_buzzer_transport(self):
        service,runtime = self.setup_service()
        context = {'run_id':'fixture-run','room':'patio','include_linked':True,'volume':45}
        handle = runtime.fallback(context)
        self.assertEqual(handle,'chime:fixture-run')
        self.assertIn(('radio','x-rincon-buzzer:0'),self.house.players[0].state.backend.calls)
        self.assertTrue(runtime.owns(context,handle))
        runtime.stop(context,handle)
        self.assertIn(('stop',),self.house.players[0].state.backend.calls)

    def test_owned_alarm_stops_without_advertised_stop_action(self):
        service, runtime = self.setup_service()
        context = {'run_id':'no-stop-action','room':'patio','include_linked':True,'volume':20}
        handle = runtime.fallback(context)
        room = self.house.players[0].state.backend
        room.operations.remove('stop')
        self.assertTrue(runtime.stop(context, handle))
        self.assertEqual(room.calls.count(('stop',)), 1)

    def test_stop_backend_failure_has_readable_alarm_error(self):
        service, runtime = self.setup_service()
        context = {'run_id':'stop-error','room':'patio','include_linked':True,'volume':20}
        handle = runtime.fallback(context)
        room = self.house.players[0].state.backend
        with patch.object(room, 'stop', side_effect=BackendError('speaker disconnected')):
            with self.assertRaisesRegex(AlarmError, 'Could not stop alarm playback: speaker disconnected'):
                runtime.stop(context, handle)

    def test_generic_chime_uses_configured_renderer_reachable_wav(self):
        self.house.players[0].state.backend.binding.is_sonos = False
        self.house.players[0].state.backend.backend.name = 'ha'
        service,runtime = self.setup_service({'alarms':{'chime_url':'http://bridge.lan:8080/alarm-chime.wav'}})
        context = {'run_id':'generic','room':'kitchen','include_linked':False,'volume':20}
        runtime.fallback(context)
        self.assertIn(('radio','http://bridge.lan:8080/alarm-chime.wav'),self.house.players[0].state.backend.calls)

    def test_native_sleep_route_is_retained_and_generic_timer_is_real(self):
        service,runtime = self.setup_service()
        self.house.players[0].state.backend.operations.add('sleep_timer')
        self.assertIsNone(service.action('AVTransport','ConfigureSleepTimer',{'NewSleepTimerDuration':'0:01:00'},'kitchen'))
        self.house.players[0].state.backend.operations.remove('sleep_timer')
        self.assertEqual(service.action('AVTransport','ConfigureSleepTimer',{'NewSleepTimerDuration':'0:00:10'},'kitchen'),{})
        self.clock.advance(10); service.tick()
        self.assertIn(('stop',),self.house.players[0].state.backend.calls)

    def test_provider_native_formats_and_deleted_favorite_independence(self):
        provider = RadioAlarmProvider(self.catalog,self.radio)
        for uri in (radio_uri('station:s1'),'x-cr100-radio:station:s1','x-sonosapi-stream:s1?sid=254'):
            self.assertEqual(provider.from_native(uri).content_id,'station:s1')
        self.radio.remove_favorite('station:s1')
        self.assertEqual(provider.describe(AlarmMediaRef('radio','station:s1'))['title'],'Alarm station')

    def test_chime_is_valid_audible_pcm(self):
        data = chime_wav(1)
        with wave.open(io.BytesIO(data),'rb') as source:
            self.assertEqual((source.getnchannels(),source.getsampwidth(),source.getframerate()),(1,2,8000))
            self.assertEqual(source.getnframes(),8000)
            self.assertNotEqual(set(source.readframes(8000)),{0})


class AboutTopologyEvents(unittest.TestCase):
    """Real advertised About/bridge endpoints publish events, never play alarms."""
    def setUp(self):
        import zoneplayers
        from test_about_system import BUILD, IdentityBackend
        from test_zoneplayers import HOUSEHOLD, zp
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.backend = IdentityBackend()
        self.house = zoneplayers.Household(zp, HOUSEHOLD, ['Den', 'Hall'], ['127.0.0.1'] * 2,
            lambda _: None, port=0, backends=[self.backend],
            refs=[('memory', 'den'), ('memory', 'hall')], build=BUILD, bridge_ip='192.0.2.200')
        self.addCleanup(self.house.close)
        config = Path(self.temp.name) / 'bridge.json'; config.write_text('{}')
        self.service = attach_alarms(self.house, config, Catalog(), RadioStore())

    def test_clock_edits_publish_alarm_clock_events_for_subscribed_controllers(self):
        player = self.house.players[0]
        with patch.object(player, 'http_thread', True), patch.object(player, 'publish_changed') as publish:
            self.service.action('AlarmClock', 'SetFormat', {'DesiredTimeFormat':'12H','DesiredDateFormat':'MDY'})
            publish.assert_called_with('AlarmClock')
            self.service.action('AlarmClock', 'SetTimeZone', {'Index':'13','AutoAdjustDst':'1'})
            publish.assert_called_with('AlarmClock')
            self.service.action('AlarmClock', 'SetTimeServer', {'DesiredTimeServer':''})
            publish.assert_called_with('AlarmClock')

    def test_all_advertised_components_publish_topology_without_becoming_alarm_targets(self):
        self.assertGreaterEqual(len(self.house.about_players), 2)  # Bonded Sub and bridge.
        for player in self.house.devices():
            with self.subTest(component=player.component_key):
                values = player.state.event_values('ZoneGroupTopology')
                expected = '%s:%s:0' % (player.config.udn, player.config.boot_sequence)
                self.assertEqual(values['AlarmRunSequence'], expected)
                if player.state.informational:
                    with self.assertRaises(AlarmError): self.service.runtime.udn(player.config.udn)
                    with self.assertRaises(AlarmError): self.service.runtime.player(player.config.udn)
                    self.assertEqual(self.service.event_values('AVTransport', player.config.udn), {})
                    with self.assertRaises(AlarmError):
                        self.service.action('AlarmClock', 'CreateAlarm',
                            {'RoomUUID': player.config.udn}, player.config.udn)
        self.assertEqual(self.service.list(), [])

    def test_stale_alarm_source_uses_advertised_endpoint_and_removed_endpoints_are_safe(self):
        player = next(iter(self.house.about_players.values()))
        self.service.store.set_meta('last_alarm_room', 'removed-room')
        player.config.boot_sequence = 19
        self.assertEqual(self.service.event_values('ZoneGroupTopology', player.config.udn),
                         {'AlarmRunSequence': player.config.udn + ':19:0'})
        self.assertEqual(self.service.event_values('ZoneGroupTopology', 'removed-component'), {})
        room = self.house.players[0]
        self.service.store.set_meta('last_alarm_room', room.config.udn)
        self.service.store.set_meta('alarm_run_sequence', 7)
        self.assertEqual(self.service.event_values('ZoneGroupTopology', player.config.udn),
                         {'AlarmRunSequence': '%s:%s:7' % (room.config.udn, room.config.boot_sequence)})


class SonosHTTP(unittest.TestCase):
    """Actual Household + SonosBackend commands to the local Sonos fixture."""
    def setUp(self):
        from test_sonos_backend import SonosHousehold
        SonosHousehold.setUp(self)
        self.addCleanup(SonosHousehold.tearDown, self)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / 'bridge.json'; config.write_text('{}')
        self.catalog, self.radio = Catalog(), RadioStore()
        self.playback = RadioPlayback(self.house,self.catalog,self.radio,log=lambda _:None)
        self.house.radio_playback = self.playback
        profile = patch.object(self.playback,'refresh_profile'); profile.start(); self.addCleanup(profile.stop)
        self.service = attach_alarms(self.house,config,self.catalog,self.radio)

    def test_saved_playlist_alarm_round_trip_resolution_and_native_ownership(self):
        from fake_sonos import entry
        from test_ha_backend import wait_for
        from test_sonos_backend import calls
        import xml.etree.ElementTree as ET
        self.kitchen.settings = True
        self.backend.settings.request_refresh(self.kitchen.uuid)
        self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.supports('playlist_alarm'), timeout=8))
        library = self.fake.library
        library['SQ:'] = [entry('SQ:7', 'Morning', 'SQ:', 'object.container.playlistContainer', True)]
        library['SQ:7'] = [entry('SQ:7/1', 'First', 'SQ:7', res='x-file-cifs://music/First.mp3')]
        self.kitchen.queue = [('x-file-cifs://music/Existing.mp3', '')]
        udn = self.vkitchen.config.udn
        uri = 'x-rincon-playlist:' + udn + '#SQ:7'
        args = dict(RoomUUID=udn, ProgramURI=uri, StartLocalTime='08:17:00', Duration='00:45:00',
                    Recurrence='DAILY', Enabled='0', IncludeLinkedZones='0', Volume='4', PlayMode='SHUFFLE')
        for bad in (dict(ProgramURI=uri + '/1'), dict(ProgramURI=uri[:-1] + '8'),
                    dict(RoomUUID=self.spare.config.udn)):
            with self.assertRaises(AlarmError):
                self.service.action('AlarmClock', 'CreateAlarm', {**args, **bad}, udn)
        result = self.service.action('AlarmClock', 'CreateAlarm', args, udn)
        saved = self.service.native_list()
        row = ET.fromstring(saved['CurrentAlarmList'])[0]
        self.assertEqual(row.get('ProgramURI'), uri)
        item = ET.fromstring(row.get('ProgramMetaData'))[0]
        self.assertEqual((item.get('id'), item.get('parentID')), ('SQ:7', 'SQ:'))
        self.assertEqual(item.findtext('{*}title'), 'Morning')
        self.assertEqual(item.findtext('{*}class'), 'object.container.playlistContainer')
        self.assertEqual(item.findtext('{*}desc'), 'RINCON_AssociatedZPUDN')
        alarm_id = int(result['AssignedID'])
        run = self.service.run_now(alarm_id)
        self.assertEqual(run['status'], 'playing', run)
        self.assertFalse(run['fallback'])
        self.assertEqual(self.kitchen.volume, 4)
        self.assertEqual(self.kitchen.play_mode, 'SHUFFLE')
        self.assertEqual(calls(self.kitchen, 'RunAlarm')[0]['ProgramURI'],
                         'x-rincon-playlist:' + self.kitchen.uuid + '#SQ:7')
        self.assertEqual(self.kitchen.queue, [('x-file-cifs://music/Existing.mp3', '')])
        run = self.service.store.run(run['id'])
        self.assertTrue(self.service.runtime.owns(run['context'], run['handle']))
        self.kitchen.running_alarm['AlarmID'] = '102'
        self.assertFalse(self.service.runtime.owns(run['context'], run['handle']))
        self.assertFalse(self.service.runtime.stop(run['context'], run['handle']))
        library['SQ:'] = []
        ref = AlarmMediaRef.parse(run['context']['media_ref'])
        with self.assertRaises(AlarmError): self.service.providers.resolve(ref, run['context'])
        self.assertEqual(len(calls(self.kitchen, 'RunAlarm')), 1)

    def _ring_native_playlist(self):
        from fake_sonos import entry
        from test_ha_backend import wait_for
        from test_sonos_backend import calls
        self.kitchen.settings = True
        self.backend.settings.request_refresh(self.kitchen.uuid)
        self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.supports('playlist_alarm'), timeout=8))
        self.fake.library['SQ:'] = [entry('SQ:9', 'Wake', 'SQ:', 'object.container.playlistContainer', True)]
        self.fake.library['SQ:9'] = [entry('SQ:9/1', 'First', 'SQ:9', res='x-file-cifs://music/First.mp3')]
        udn = self.vkitchen.config.udn
        args = dict(RoomUUID=udn, ProgramURI='x-rincon-playlist:' + udn + '#SQ:9',
                    StartLocalTime='07:00:00', Duration='00:30:00', Recurrence='DAILY',
                    Enabled='1', Volume='5', IncludeLinkedZones='0', PlayMode='NORMAL')
        result = self.service.action('AlarmClock', 'CreateAlarm', args, udn)
        run = self.service.run_now(int(result['AssignedID']))
        self.assertEqual(run['status'], 'playing')
        return run, udn

    def test_playlist_alarm_will_not_confirm_an_ignored_stop(self):
        from test_sonos_backend import calls
        run, udn = self._ring_native_playlist()
        self.kitchen.do_Stop = lambda args: None
        with self.assertRaises(AlarmError):
            self.service.stop(udn, run_id=run['id'])
        self.assertNotEqual(self.service.store.run(run['id'])['status'], 'stopped')
        self.assertEqual(len(calls(self.kitchen, 'Stop')), 1)
        self.assertTrue(self.kitchen.running_alarm)

    def test_playlist_alarm_snooze_can_be_cancelled_after_native_release(self):
        from test_sonos_backend import calls
        run, udn = self._ring_native_playlist()
        # A generic HA media_stop acknowledgement is not proof that the
        # native alarm was released. Check the renderer that ran the alarm.
        with patch.object(self.vkitchen.state.backend, 'stop') as generic_stop:
            self.assertEqual(self.service.snooze(udn)['status'], 'snoozed')
            generic_stop.assert_not_called()
        self.assertFalse(self.kitchen.running_alarm)
        stopped = len(calls(self.kitchen, 'Stop'))
        self.assertEqual(stopped, 1)
        self.assertTrue(self.service.stop(udn, run_id=run['id']))
        self.assertEqual(self.service.store.run(run['id'])['status'], 'stopped')
        self.assertEqual(self.service.event_values('AVTransport', udn)['AlarmRunning'], '0')
        self.assertEqual(len(calls(self.kitchen, 'Stop')), stopped)

    def test_stop_pause_or_web_delete_while_chime_set_uri_reply_is_held_prevents_play(self):
        from test_ha_backend import AVT, wait_for
        from test_sonos_backend import calls
        from test_zoneplayers import soap
        web = AlarmService(self.service.store.path, log=lambda _: None)
        self.addCleanup(web.close)
        control = self.kitchen.control
        for action in ('Stop', 'Pause', 'delete'):
            with self.subTest(action=action):
                self.kitchen.transport = 'PLAYING'
                self.kitchen.notify('AVTransport')
                self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.transport == 'PLAYING'))
                alarm = self.service.save({'media_ref': {'provider': 'chime', 'content_id': 'default'},
                    'room': self.vkitchen.config.udn, 'time': '12:00:00', 'duration': 60,
                    'include_linked': True, 'enabled': False})
                entered, release = threading.Event(), threading.Event()
                def hold_reply(path, soap_action, body):
                    result = control(path, soap_action, body)
                    if '#SetAVTransportURI' in soap_action:
                        entered.set()
                        if not release.wait(4): raise AssertionError('Chime acknowledgement was not released')
                    return result
                with patch.object(self.kitchen, 'control', side_effect=hold_reply), ThreadPoolExecutor(1) as pool:
                    starting = pool.submit(self.service.run_now, alarm['id'])
                    try:
                        self.assertTrue(entered.wait(3))
                        self.assertEqual(self.kitchen.uri, 'x-rincon-buzzer:0')
                        if action == 'delete':
                            web.delete(alarm['id'], expected_revision=alarm['revision'])
                        else:
                            status, body = soap(self.vkitchen, AVT, 'AVTransport', action, '<InstanceID>0</InstanceID>')
                            self.assertEqual(status, 200, body)
                            self.assertTrue(calls(self.kitchen, action))
                        self.assertEqual(self.service.store.runs()[-1]['status'], 'cancelled')
                    finally:
                        release.set()
                    self.assertEqual(starting.result(timeout=4)['status'], 'cancelled')
                self.assertEqual(calls(self.kitchen, 'Play'), [])
                self.assertFalse(self.service.runtime.owns_playback(self.vkitchen.config.udn))

    def test_manual_queue_takeover_receives_native_pause_and_stop_before_scheduler_tick(self):
        from test_ha_backend import AVT, wait_for
        from test_sonos_backend import calls
        from test_zoneplayers import soap
        udn = self.vkitchen.config.udn
        self.kitchen.queue = [('http://saved.example/song.mp3', '')]
        alarm = self.service.save({'media_ref': {'provider': 'chime', 'content_id': 'default'},
            'room': udn, 'time': '12:00:00', 'duration': 60, 'include_linked': True, 'enabled': False})
        for action in ('Pause', 'Stop'):
            with self.subTest(action=action):
                run = self.service.run_now(alarm['id'])
                self.assertEqual(run['status'], 'playing')
                select = ('<InstanceID>0</InstanceID><CurrentURI>x-rincon-queue:' + udn +
                          '#0</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
                status, body = soap(self.vkitchen, AVT, 'AVTransport', 'SetAVTransportURI', select)
                self.assertEqual(status, 200, body)
                status, body = soap(self.vkitchen, AVT, 'AVTransport', 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>')
                self.assertEqual(status, 200, body)
                self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.playing_queue()
                                         and self.vkitchen.state.backend.transport == 'PLAYING'))
                self.assertFalse(self.service.runtime.owns_playback(udn))
                before = len(calls(self.kitchen, action))
                status, body = soap(self.vkitchen, AVT, 'AVTransport', action, '<InstanceID>0</InstanceID>')
                self.assertEqual(status, 200, body)
                self.assertEqual(len(calls(self.kitchen, action)), before + 1)
                self.assertEqual(self.service.store.run(run['id'])['status'], 'superseded')

    def test_native_clear_of_saved_queue_preserves_radio_alarm_and_real_deadline(self):
        from test_ha_backend import AVT, wait_for
        from test_sonos_backend import calls
        from test_zoneplayers import soap
        udn = self.vkitchen.config.udn
        self.kitchen.queue = [('http://saved.example/song.mp3', '')]
        alarm = self.service.save({'media_ref': {'provider': 'radio', 'content_id': 'station:s1'},
            'room': udn, 'time': '12:00:00', 'duration': 60, 'include_linked': True, 'enabled': False})
        run = self.service.run_now(alarm['id'])
        self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.avt.get('AVTransportURI') == self.kitchen.uri))
        status, body = soap(self.vkitchen, AVT, 'AVTransport', 'RemoveAllTracksFromQueue', '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200, body)
        self.assertEqual(self.kitchen.queue, [])
        self.assertTrue(self.service.runtime.owns_playback(udn))
        self.service.tick(now=run['deadline'])
        self.assertEqual(self.service.store.run(run['id'])['status'], 'expired')
        self.assertEqual(len(calls(self.kitchen, 'Stop')), 1)

    def test_opaque_time_stamp_faults_instead_of_falling_through_to_peer_clock(self):
        from test_zoneplayers import soap
        import xml.etree.ElementTree as ET
        status, body = soap(self.vkitchen, '/AlarmClock/Control', 'AlarmClock',
                            'GetHouseholdTimeAtStamp', '<TimeStamp>0</TimeStamp>')
        self.assertEqual(status, 500, body)
        root = ET.fromstring(body)
        self.assertEqual(root.findtext('.//{urn:schemas-upnp-org:control-1-0}errorCode'), '501')
        self.assertIsNone(root.find('.//HouseholdUTCTime'))

    def test_running_alarm_group_matches_current_topology_over_soap(self):
        from test_ha_backend import wait_for
        from test_zoneplayers import soap
        import xml.etree.ElementTree as ET
        self.fake.regroup(self.patio.uuid,self.kitchen.uuid)
        self.assertTrue(wait_for(lambda:self.house.coordinator[self.vpatio.config.udn]==self.vkitchen.config.udn))
        alarm = self.service.save({'media_ref':{'provider':'chime','content_id':'default'},
            'room':self.vpatio.config.udn,'time':'12:00:00','duration':60,'include_linked':True})
        self.service.run_now(alarm['id'])
        for player in (self.vkitchen,self.vpatio):
            status,body = soap(player,'/MediaRenderer/AVTransport/Control','AVTransport',
                               'GetRunningAlarmProperties','<InstanceID>0</InstanceID>')
            self.assertEqual(status,200,body)
            root = ET.fromstring(body)
            self.assertEqual(root.findtext('.//AlarmID'),str(alarm['id']))
            self.assertEqual(root.findtext('.//GroupID'),player.state.group_id)

    def test_unjoined_alarm_group_matches_standalone_topology(self):
        from test_ha_backend import wait_for
        self.fake.regroup(self.patio.uuid,self.kitchen.uuid)
        self.assertTrue(wait_for(lambda:self.house.coordinator[self.vpatio.config.udn]==self.vkitchen.config.udn))
        alarm = self.service.save({'media_ref':{'provider':'chime','content_id':'default'},
            'room':self.vpatio.config.udn,'time':'12:00:00','duration':60,'include_linked':False})
        self.service.run_now(alarm['id'])
        running = self.service.action('AVTransport','GetRunningAlarmProperties',{},self.vpatio.config.udn)
        self.assertEqual(running['GroupID'],self.house.group_id(self.vpatio.config.udn))
        self.assertEqual(running['GroupID'],self.vpatio.config.udn+':1')

    def test_hidden_leader_delayed_topology_and_http_radio_deadline_target_only_patio(self):
        from test_sonos_backend import calls
        from test_ha_backend import wait_for
        # Omit Kitchen from the virtual group, but keep it as physical leader.
        self.house.by_ref.pop(('sonos', self.kitchen.uuid))
        self.fake.regroup(self.patio.uuid, self.kitchen.uuid)
        self.assertTrue(wait_for(lambda: self.backend.coordinator_of(self.patio.uuid) == self.kitchen.uuid))
        self.house.sync_groups()
        udn = self.vpatio.config.udn
        self.assertEqual(self.house.coordinator[udn], udn)
        alarm = self.service.save({'media_ref': {'provider': 'radio', 'content_id': 'station:s1'},
            'room': udn, 'time': '12:00:00', 'duration': 30, 'include_linked': False, 'enabled': False})
        # Acknowledge unjoin, then return one stale read and no topology event.
        original = self.patio.do_GetZoneGroupState
        def delayed(args):
            if calls(self.patio, 'BecomeCoordinatorOfStandaloneGroup'):
                result = original(args)
                self.fake.coordinator[self.patio.uuid] = self.patio.uuid
                return result
            return original(args)
        with patch.object(self.patio, 'do_BecomeCoordinatorOfStandaloneGroup', return_value=None), \
             patch.object(self.patio, 'do_GetZoneGroupState', side_effect=delayed), \
             patch.object(self.catalog, 'resolve', return_value=[SimpleNamespace(url='http://station.example/live.mp3')]):
            result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'], 'playing')
        self.assertEqual(self.patio.uri, 'x-rincon-mp3radio://station.example/live.mp3')
        self.assertTrue(wait_for(lambda: self.vpatio.state.backend.avt.get('AVTransportURI') == self.patio.uri))
        self.service.tick(now=self.service.store.runs()[-1]['deadline'])
        for action in ('BecomeCoordinatorOfStandaloneGroup', 'SetVolume', 'SetAVTransportURI', 'Play', 'Stop'):
            self.assertTrue(calls(self.patio, action), action)
            self.assertFalse(calls(self.kitchen, action), action)

    def test_unconfirmed_isolation_sends_no_volume_or_playback_even_for_chime(self):
        from test_sonos_backend import calls
        self.fake.regroup(self.patio.uuid, self.kitchen.uuid)
        alarm = self.service.save({'media_ref': {'provider': 'chime', 'content_id': 'default'},
            'room': self.vpatio.config.udn, 'time': '12:00:00', 'duration': 60, 'include_linked': False})
        with patch.object(self.patio, 'do_BecomeCoordinatorOfStandaloneGroup', return_value=None):
            result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'], 'uncertain')
        self.assertEqual(len(calls(self.patio, 'BecomeCoordinatorOfStandaloneGroup')), 1)
        for player in (self.patio, self.kitchen):
            for action in ('SetVolume', 'SetMute', 'SetAVTransportURI', 'Play'):
                self.assertFalse(calls(player, action), action)

    def test_alarm_reaches_sonos_transport_volume_and_preserves_saved_queue(self):
        from test_sonos_backend import calls
        from test_ha_backend import wait_for
        original = [('http://saved.example/song.mp3','')]
        self.kitchen.queue = list(original)
        alarm = self.service.save({'media_ref':{'provider':'radio','content_id':'station:s1'},
            'room':self.vkitchen.config.udn,'time':'12:00:00','duration':60,
            'include_linked':True,'volume':42})
        result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'],'playing')
        event = __import__('xml.etree.ElementTree',fromlist=['']).fromstring(self.vkitchen.state.last_change())
        rincon = '{urn:schemas-rinconnetworks-com:metadata-1-0/}'
        self.assertEqual(event.find('.//' + rincon + 'AlarmRunning').get('val'),'1')
        sequence = self.service.event_values('ZoneGroupTopology',self.vkitchen.config.udn)['AlarmRunSequence']
        self.assertTrue(sequence.startswith(self.vkitchen.config.udn + ':'))
        self.assertTrue(sequence.endswith(':1'))
        self.assertEqual(self.kitchen.uri,'https://station.example/live.mp3')
        self.assertEqual(self.kitchen.volume,42)
        self.assertEqual(self.kitchen.queue,original)
        self.assertEqual(calls(self.kitchen,'RemoveAllTracksFromQueue'),[])
        self.assertTrue(wait_for(lambda:self.backend.room(self.kitchen.uuid).avt.get('AVTransportURI')==self.kitchen.uri))
        self.assertTrue(self.service.stop(self.vkitchen.config.udn))
        self.assertTrue(calls(self.kitchen,'Stop'))


class HomeAssistantWebSocket(unittest.TestCase):
    def setUp(self):
        from test_ha_backend import HABackend
        HABackend.setUp(self)
        self.addCleanup(HABackend.tearDown,self)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        config = Path(self.temp.name) / 'bridge.json'; config.write_text('{}')
        self.catalog,self.radio = Catalog(),RadioStore()
        self.playback = RadioPlayback(self.house,self.catalog,self.radio,log=lambda _:None)
        self.house.radio_playback = self.playback
        profile = patch.object(self.playback,'refresh_profile'); profile.start(); self.addCleanup(profile.stop)
        self.service = attach_alarms(self.house,config,self.catalog,self.radio)

    def test_unlinked_alarm_waits_for_ha_standalone_state_and_plays_selected_entity(self):
        from test_ha_backend import wait_for
        members = ['media_player.kitchen', 'media_player.patio']
        for entity in members: self.fake.set(entity, group_members=members)
        self.assertTrue(wait_for(lambda: self.patio.state.backend.group_members() == members))
        alarm = self.service.save({'media_ref': {'provider': 'radio', 'content_id': 'station:s1'},
            'room': self.patio.config.udn, 'time': '12:00:00', 'include_linked': False})
        result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'], 'playing')
        self.assertEqual([(action, entity) for action, entity, _ in self.fake.calls
                          if action in ('unjoin', 'volume_set', 'play_media')],
                         [(action, 'media_player.patio') for action in ('unjoin', 'volume_set', 'play_media')])

    def test_alarm_routes_to_ha_play_media_without_enqueue_and_sets_actual_volume(self):
        alarm = self.service.save({'media_ref':{'provider':'radio','content_id':'station:s1'},
            'room':self.kitchen.config.udn,'time':'12:00:00','duration':60,
            'include_linked':True,'volume':38})
        result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'],'playing')
        plays = [(entity,data) for name,entity,data in self.fake.calls if name == 'play_media']
        self.assertEqual(len(plays),1)
        entity,data = plays[0]
        self.assertEqual(entity,'media_player.kitchen')
        self.assertEqual(data['media_content_id'],'https://station.example/live.mp3')
        self.assertNotIn('enqueue',data)
        volumes = [data['volume_level'] for name,entity,data in self.fake.calls if name == 'volume_set']
        self.assertIn(.38,volumes)


if __name__ == '__main__': unittest.main()
