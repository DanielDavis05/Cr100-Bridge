"""Behavioral alarm tests: persistence, scheduler, native adapters and ownership."""
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from alarms import (HISTORY_LIMIT, RECOVERY_SECONDS, AlarmError, AlarmMediaRef, AlarmProviderRegistry, AlarmService,
                    CallbackAlarmExecutor,
                    NativeAlarmProgram, PlaybackRequest, next_occurrence)


def stamp(value): return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


class Clock:
    def __init__(self, value='2026-11-03T11:59:50Z'): self.now = stamp(value)
    def __call__(self): return self.now
    def advance(self, seconds): self.now += seconds


class Provider:
    def __init__(self, name='radio', kind='live'):
        self.name, self.kind, self.calls, self.failure = name, kind, [], None
        self.on_resolve = None
    def describe(self, reference): return {'title': 'Station & Show' if self.name == 'radio' else 'Morning playlist'}
    def sources(self): return [{'content_id': 'station:s1' if self.name == 'radio' else 'spotify:playlist:fixture', 'account_ref': 'fixture-account' if self.name != 'radio' else None}]
    def from_native(self, uri, metadata):
        if self.name == 'radio' and uri.startswith('x-sonosapi-stream:s'):
            return AlarmMediaRef('radio', 'station:' + uri.split(':', 1)[1].partition('?')[0])
    def resolve(self, reference, context):
        self.calls.append((reference, dict(context)))
        if self.on_resolve: self.on_resolve()
        if self.failure: raise self.failure
        return PlaybackRequest(self.kind, 'https://stream.example/live?access_token=DO-NOT-PERSIST',
                               metadata='secret playback metadata', preserve_queue=self.kind == 'live')
    def native_program(self, reference, alarm):
        return NativeAlarmProgram('http://bridge.lan/station/' + reference.content_id,
                                  stable=True, renderer_reachable=True)


class Player:
    def __init__(self): self.current, self.events, self.failure, self.fallback_failure = {}, [], None, None
    def execute(self, request, context):
        self.events.append(('play', request.kind, request.preserve_queue, dict(context)))
        if self.failure: raise self.failure
        handle = context['run_id']; self.current[context['room']] = handle
        return handle
    def owns(self, context, handle): return self.current.get(context['room']) == handle
    def stop(self, context, handle):
        if not self.owns(context, handle): raise AssertionError('Stopped a newer playback generation')
        self.events.append(('stop', handle)); self.current.pop(context['room'], None)
    def fallback(self, context):
        self.events.append(('chime', dict(context)))
        if self.fallback_failure: raise self.fallback_failure
        handle = 'fallback:' + context['run_id']; self.current[context['room']] = handle
        return handle
    def recover(self, context):
        current = self.current.get(context['room'])
        return current if current and context['run_id'] in current else None
    def capture(self, context): return self.current.get(context['room'])
    def executor(self):
        return CallbackAlarmExecutor(self.execute, self.owns, self.stop, fallback=self.fallback,
                                     recover=self.recover, capture=self.capture)


class Native:
    def __init__(self): self.items, self.events, self.refuse_disable = {}, [], False
    def supports(self, alarm, program): return True
    def install(self, alarm, program, *, enabled, idempotency_key):
        self.events.append(('install', enabled, idempotency_key))
        native_id = str(alarm['id'])
        self.items[native_id] = {'enabled': enabled}
        return native_id
    def set_enabled(self, native_id, enabled):
        self.events.append(('enabled', native_id, enabled))
        if enabled or not self.refuse_disable: self.items[native_id]['enabled'] = enabled
    def inspect(self, native_id): return dict(self.items[native_id])
    def remove(self, native_id): self.items.pop(native_id); return True


class Alarms(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'alarms.sqlite'
        self.clock, self.player, self.provider = Clock(), Player(), Provider()
        self.registry = AlarmProviderRegistry(); self.registry.register('radio', self.provider)
        self.services = []
        self.service = self.make()

    def make(self, *, executor=True, **kwargs):
        service = AlarmService(self.path, providers=self.registry,
            executor=self.player.executor() if executor else None,
            clock=self.clock, log=lambda x: None, **kwargs)
        self.services.append(service)
        self.addCleanup(lambda: self.services.remove(service) or service.close() if service in self.services else None)
        return service

    def close_service(self, service):
        service.close(); self.services.remove(service)

    def save(self, **values):
        return self.service.save({'media_ref': {'provider': 'radio', 'content_id': 'station:s1'},
            'room': 'kitchen', 'time': '12:00:00', 'duration': 60, **values})

    def fire(self, **values):
        alarm = self.save(**values); self.clock.advance(10); self.service.tick()
        return alarm, self.service.store.runs()[-1]

    def test_stale_active_room_does_not_hide_another_rooms_active_alarm(self):
        self.fire(room='removed', duration=None)
        second = self.save(room='patio', duration=None)
        self.service.run_now(second['id'])
        def resolve(room):
            if room == 'removed': raise AlarmError('Alarm room is not currently configured: removed', 701)
            return room
        self.service.room_resolver = resolve
        self.assertEqual([run['alarm_id'] for run in self.service.active('patio')], [second['id']])
        with self.assertRaises(AlarmError): self.service.active('removed')
        self.assertEqual(self.service.action('AVTransport', 'GetRunningAlarmProperties', {}, 'patio')['AlarmID'], str(second['id']))

    def test_unavailable_room_does_not_hide_other_native_alarms_or_delete_it(self):
        first = self.save()
        hidden = self.save(room='removed')
        messages = []
        self.service.log = messages.append
        def resolve(room):
            if room == 'removed': raise AlarmError('Alarm room is not currently configured: removed', 701)
            return room
        self.service.native_room = resolve
        native = self.service.action('AlarmClock', 'ListAlarms', {})
        self.assertEqual([int(item.get('ID')) for item in ET.fromstring(native['CurrentAlarmList'])], [first['id']])
        self.assertEqual(messages, [{'event': 'alarm-room-unavailable', 'alarm_id': hidden['id']}])
        self.assertEqual([item['id'] for item in self.service.list()], [first['id'], hidden['id']])
        self.assertTrue(self.service.store.get(hidden['id'])['enabled'])
        self.service.native_room = str
        self.assertEqual(len(ET.fromstring(self.service.native_list()['CurrentAlarmList'])), 2)

    def test_due_alarm_in_unavailable_room_is_recorded_as_failed(self):
        alarm = self.save(room='removed')
        def resolve(room): raise AlarmError('Alarm room is not currently configured: removed', 701)
        self.service.room_resolver = resolve
        self.clock.advance(10); self.service.tick(); self.service.tick()
        run = self.service.store.runs()[-1]
        self.assertEqual((run['alarm_id'], run['status']), (alarm['id'], 'failed'))
        self.assertIn('not currently configured: removed', run['error'])
        self.assertEqual(self.player.events, [])

    def test_running_alarm_room_removal_does_not_break_tick_or_restart(self):
        alarm, run = self.fire()
        def resolve(room): raise AlarmError('Alarm room is not currently configured: kitchen', 701)
        self.service.room_resolver = resolve
        self.clock.advance(1); self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'failed')
        # Recovery also tolerates a room removed while the bridge was stopped.
        self.service.store.update_run(run['id'], status='playing')
        self.close_service(self.service)
        self.service = self.make(room_resolver=resolve)
        self.assertEqual(self.service.store.run(run['id'])['status'], 'uncertain')

    def test_informational_component_has_no_running_alarm(self):
        def resolve(room): raise AlarmError('Not an alarm room', 701)
        self.service.room_resolver = resolve
        self.assertEqual(self.service.action('AVTransport', 'GetRunningAlarmProperties', {}, 'bridge'),
                         {'AlarmID': '0', 'GroupID': '', 'LoggedStartTime': ''})

    def test_pause_stops_playing_or_uncertain_alarm_and_clears_running_event(self):
        for status in ('playing', 'uncertain'):
            with self.subTest(status=status):
                alarm, run = self.fire()
                self.service.store.update_run(run['id'], status=status)
                before = sum(event[0] == 'stop' for event in self.player.events)
                self.assertEqual(self.service.action('AVTransport', 'Pause', {}, 'kitchen'), {})
                self.assertEqual(sum(event[0] == 'stop' for event in self.player.events), before + 1)
                self.assertEqual(self.service.store.run(run['id'])['status'], 'stopped')
                self.assertEqual(self.service.event_values('AVTransport', 'kitchen')['AlarmRunning'], '0')

    def test_pause_without_ringing_alarm_is_forwarded_to_speaker(self):
        self.assertIsNone(self.service.action('AVTransport', 'Pause', {}, 'kitchen'))
        alarm, run = self.fire(); self.service.snooze('kitchen')
        self.assertIsNone(self.service.action('AVTransport', 'Pause', {}, 'kitchen'))
        self.assertEqual(self.service.store.run(run['id'])['status'], 'snoozed')

    def test_pause_does_not_stop_playback_after_manual_takeover(self):
        for action in ('Pause', 'Stop'):
            with self.subTest(action=action):
                alarm = self.save()
                run = self.service.run_now(alarm['id'])
                self.player.current['kitchen'] = 'manual-selection'
                self.assertIsNone(self.service.action('AVTransport', action, {}, 'kitchen'))
                self.assertEqual(self.service.store.run(run['id'])['status'], 'superseded')
                self.assertFalse(any(event[0] == 'stop' for event in self.player.events))

    def test_transport_cancels_a_pending_retry_without_claiming_the_current_source(self):
        self.provider.failure = AlarmError('lookup failed')
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'retry')
        self.assertIsNone(self.service.action('AVTransport', 'Stop', {}, 'kitchen'))
        self.provider.failure = None
        self.clock.advance(5)
        self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'cancelled')
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.player.events, [])

    def test_failed_simultaneous_alarm_cannot_retry_after_short_winner_finishes(self):
        self.save(volume=90)
        self.save(media_ref={'provider': 'chime', 'content_id': 'default'}, volume=12, duration=1)
        self.provider.failure = AlarmError('lookup failed')
        self.clock.advance(10)
        self.service.tick()
        first, winner = self.service.store.runs()
        self.assertEqual((first['status'], winner['status']), ('superseded', 'playing'))
        self.provider.failure = None
        self.clock.advance(1)
        self.service.tick()
        self.clock.advance(4)
        self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual([event[0] for event in self.player.events], ['chime', 'stop'])
        self.assertEqual(self.player.events[0][1]['volume'], 12)

    def test_duplicate_due_alarms_ring_once_without_changing_stored_alarms(self):
        first, duplicate = self.save(), self.save()
        self.clock.advance(10); self.service.tick()
        runs = self.service.store.runs()
        self.assertEqual([run['status'] for run in runs], ['playing', 'superseded'])
        self.assertEqual(runs[1]['error'], 'Another alarm is already ringing in this room')
        self.assertEqual([run['alarm_id'] for run in runs], [first['id'], duplicate['id']])
        self.assertEqual(sum(event[0] == 'play' for event in self.player.events), 1)
        self.assertTrue(all(alarm['enabled'] for alarm in self.service.list()))

    def test_slow_acknowledgement_does_not_defeat_same_occurrence_suppression(self):
        self.save(duration=30)
        self.save(duration=30)
        self.provider.on_resolve = lambda: self.clock.advance(12)
        self.clock.advance(10)
        self.service.tick(now=self.clock())
        first, second = self.service.store.runs()
        self.assertEqual((first['status'], second['status']), ('playing', 'superseded'))
        self.assertEqual(first['deadline'], self.clock() + 30)
        self.assertEqual(len(self.provider.calls), 1)

    def test_recent_alarm_in_another_room_does_not_suppress_due_alarm(self):
        self.save(); self.save(room='patio')
        self.clock.advance(10); self.service.tick()
        self.assertEqual([run['status'] for run in self.service.store.runs()], ['playing', 'playing'])
        self.assertEqual(sum(event[0] == 'play' for event in self.player.events), 2)

    def test_alarm_that_started_over_a_minute_ago_does_not_suppress_due_alarm(self):
        self.save(duration=None); self.save(time='12:01:01', duration=None)
        self.clock.advance(10); self.service.tick()
        self.clock.advance(61); self.service.tick()
        self.assertEqual(sum(event[0] == 'play' for event in self.player.events), 2)

    def test_idle_scheduler_persists_cursor_at_most_twice_per_hundred_ticks(self):
        with patch.object(self.service.store, 'set_meta', wraps=self.service.store.set_meta) as write:
            for _ in range(100):
                self.clock.advance(1); self.service.tick()
            cursor_writes = [call for call in write.call_args_list if call.args[0] == 'scheduler_cursor']
        self.assertLessEqual(len(cursor_writes), 2)
        self.assertGreaterEqual(len(cursor_writes), 1)
        self.assertLess(self.clock() - self.service.store.get_meta('scheduler_cursor'), 60)
        self.assertEqual(self.service.snapshot()['scheduler']['last_tick'], self.clock())

    def test_restart_keeps_last_persist_deadline(self):
        self.service.store.set_meta('scheduler_cursor', self.clock() - 59)
        restarted = self.make()
        self.clock.advance(1); restarted.tick()
        self.assertEqual(restarted.store.get_meta('scheduler_cursor'), self.clock())

    def test_claimed_and_changed_runs_persist_cursor_immediately(self):
        self.save(duration=10)
        with patch.object(self.service.store, 'set_meta', wraps=self.service.store.set_meta) as write:
            self.clock.advance(10); self.service.tick()
            self.assertIn(('scheduler_cursor', self.clock()), [call.args for call in write.call_args_list])
            write.reset_mock()
            self.clock.advance(10); self.service.tick()
            self.assertEqual(self.service.store.runs()[-1]['status'], 'expired')
            self.assertIn(('scheduler_cursor', self.clock()), [call.args for call in write.call_args_list])

    def test_shutdown_flushes_cursor_and_web_reader_does_not_overwrite_it(self):
        web = self.make(executor=False)
        self.clock.advance(7); self.service.tick()
        self.close_service(self.service)
        self.assertEqual(web.store.get_meta('scheduler_cursor'), self.clock())
        self.close_service(web)
        self.service = self.make()
        self.assertEqual(self.service.store.get_meta('scheduler_cursor'), self.clock())

    def test_clock_adjustment_moves_in_memory_scheduler_cursor(self):
        self.save(time='13:00:00')
        self.service.set_clock_offset(3600, time_server='')
        self.service.tick()
        self.assertEqual(self.player.events, [])
        self.assertEqual(self.service.snapshot()['scheduler']['last_tick'], self.service.clock())

    def test_shutdown_waits_for_inflight_event_and_later_events_are_empty(self):
        entered, release, closing, closed = (threading.Event() for _ in range(4))
        errors, events = [], []

        def identity(room):
            entered.set()
            if not release.wait(2): raise AssertionError('Event was never released')
            return 'RINCON_KITCHEN', 1

        def publish():
            try: events.append(self.service.event_values('ZoneGroupTopology', 'kitchen'))
            except Exception as error: errors.append(error)

        self.service.topology_identity = identity
        original_stop = self.service.scheduler.close
        def stop_scheduler():
            original_stop()
            closing.set()
        self.service.scheduler.close = stop_scheduler
        publisher = threading.Thread(target=publish)
        publisher.start()
        self.assertTrue(entered.wait(2))

        def shutdown():
            try: self.service.close()
            except Exception as error: errors.append(error)
            finally: closed.set()

        closer = threading.Thread(target=shutdown)
        closer.start()
        try:
            self.assertTrue(closing.wait(2))
            self.assertFalse(closed.is_set())
        finally:
            release.set()
            publisher.join(2)
            closer.join(2)
        self.assertFalse(publisher.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(events, [{'AlarmRunSequence': 'RINCON_KITCHEN:1:0'}])
        for service in ('AlarmClock', 'ZoneGroupTopology', 'AVTransport'):
            self.assertEqual(self.service.event_values(service, 'kitchen'), {})
        self.service.close()

    def test_crud_persists_versions_and_rejects_stale_edits(self):
        alarm = self.save(); version = self.service.store.version
        changed = self.service.save({'id': alarm['id'], 'volume': 35}, expected_revision=alarm['revision'])
        self.assertEqual(changed['revision'], 2)
        self.assertGreater(self.service.store.version, version)
        with self.assertRaises(AlarmError): self.service.save({'id': alarm['id'], 'volume': 80}, expected_revision=1)
        web = self.make(executor=False)
        self.assertEqual(web.list()[0]['volume'], 35)
        web.delete(alarm['id'], expected_revision=2)
        self.assertEqual(self.service.list(), [])

    def test_credential_fields_and_temporary_urls_are_rejected(self):
        for ref in ({'provider': 'radio', 'content_id': 'https://stream/?token=x'},
                    {'provider': 'spotify', 'content_id': 'playlist:x', 'access_token': 'secret'},
                    {'provider': 'radio', 'content_id': 'station:s1?token=secret'}):
            with self.assertRaises(AlarmError): self.save(media_ref=ref)

    def test_resolved_urls_and_credentials_never_enter_database(self):
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'playing')
        serialized = json.dumps(self.service.store.records() + self.service.store.runs())
        self.assertNotIn('DO-NOT-PERSIST', serialized)
        self.assertNotIn('secret playback metadata', serialized)
        self.assertNotIn('https://stream.example', serialized)

    def test_due_occurrence_resolves_fresh_once_and_preserves_live_queue(self):
        alarm, run = self.fire(include_linked=True, volume=43)
        self.service.tick(); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        event = self.player.events[0]
        self.assertEqual(event[:3], ('play', 'live', True))
        self.assertTrue(event[3]['include_linked']); self.assertEqual(event[3]['volume'], 43)
        self.assertEqual(len(self.service.store.runs()), 1)

    def test_duration_stops_only_matching_playback(self):
        alarm, run = self.fire()
        self.clock.advance(60); self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'expired')
        self.assertEqual(self.player.events[-1], ('stop', run['handle']))

    def test_old_duration_never_stops_new_manual_playback(self):
        alarm, run = self.fire()
        self.player.current['kitchen'] = 'manual-selection'
        self.clock.advance(60); self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'superseded')
        self.assertEqual(self.player.current['kitchen'], 'manual-selection')
        self.assertFalse(any(x[0] == 'stop' for x in self.player.events))

    def test_nine_minute_snooze_persists_and_resolves_again(self):
        alarm, run = self.fire()
        result = self.service.snooze('kitchen')
        self.assertEqual(result['resume_at'], self.clock() + 540)
        self.close_service(self.service); self.service = self.make()
        self.clock.advance(539); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        self.clock.advance(1); self.service.tick()
        self.assertEqual(len(self.provider.calls), 2)
        child = self.service.store.runs()[-1]
        self.assertEqual(child['parent_id'], run['id']); self.assertEqual(child['status'], 'playing')

    def test_stop_cancels_snooze(self):
        alarm, run = self.fire(); self.service.snooze('kitchen'); self.service.stop('kitchen')
        self.clock.advance(541); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)

    def test_disabling_future_alarm_cancels_pending_retry_and_snooze(self):
        self.provider.failure = AlarmError('directory unavailable')
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'retry')
        self.service.save({'id': alarm['id'], 'enabled': False})
        self.clock.advance(20); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)

    def test_confirmed_provider_failure_retries_then_uses_shared_chime(self):
        self.provider.failure = PermissionError('expired future OAuth SECRET')
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'retry')
        self.clock.advance(5); self.service.tick()
        run = self.service.store.run(run['id'])
        self.assertEqual(run['status'], 'playing'); self.assertTrue(run['fallback'])
        self.assertNotIn('SECRET', json.dumps(run))

    def test_confirmed_playback_failure_uses_fallback(self):
        self.player.failure = AlarmError('unsupported stream')
        alarm, run = self.fire()
        self.assertTrue(run['fallback']); self.assertEqual(run['status'], 'playing')

    def test_unconfirmed_playback_failure_is_not_blindly_replayed(self):
        self.player.failure = TimeoutError('speaker may have accepted it')
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'uncertain')
        self.service.tick(); self.clock.advance(10); self.service.tick()
        self.assertEqual([x[0] for x in self.player.events], ['play'])

    def test_missing_executor_handle_is_not_nominal_success(self):
        self.player.execute = lambda request, context: None
        self.close_service(self.service); self.service = self.make()
        alarm, run = self.fire()
        self.assertEqual(run['status'], 'uncertain')

    def test_restart_reconciles_playing_ownership_without_replay(self):
        alarm, run = self.fire()
        self.close_service(self.service); self.service = self.make()
        self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.service.store.run(run['id'])['status'], 'playing')

    def test_web_reader_does_not_recover_or_change_active_run(self):
        alarm, run = self.fire(); web = self.make(executor=False)
        self.assertEqual(web.snapshot()['runs'][-1]['status'], 'playing')
        self.assertEqual(self.service.store.run(run['id'])['status'], 'playing')
        with self.assertRaises(AlarmError): web.tick()

    def test_cross_process_commands_are_durable_and_idempotent(self):
        alarm, run = self.fire(); web = self.make(executor=False)
        cmd = web.command('snooze', room='kitchen', request_id='browser-request-1')
        self.assertEqual(cmd['state'], 'pending')
        self.service.tick()
        self.assertEqual(web.store.command(cmd['id'])['state'], 'complete')
        repeated = web.command('snooze', room='kitchen', request_id='browser-request-1')
        self.assertEqual(repeated['state'], 'complete')
        self.assertEqual(self.service.store.run(run['id'])['status'], 'snoozed')
        self.assertEqual(len([x for x in self.player.events if x[0] == 'stop']), 1)
        with self.assertRaises(AlarmError): web.command('stop', room='kitchen', request_id='browser-request-1')

    def test_global_second_provider_works_without_scheduler_changes(self):
        spotify = Provider('spotify', 'queue'); self.registry.register('spotify', spotify)
        self.save(media_ref={'provider': 'spotify', 'content_id': 'spotify:playlist:fixture', 'account_ref': 'household-account'})
        self.clock.advance(10); self.service.tick()
        self.assertEqual(self.player.events[0][:3], ('play', 'queue', False))
        self.assertEqual(spotify.calls[0][0].account_ref, 'household-account')
        self.assertEqual(len(self.service.sources()), 2)
        self.assertEqual(len(self.service.references('spotify', 'spotify:playlist:fixture')), 1)

    def test_edit_during_resolution_cancels_dispatch(self):
        alarm = self.save()
        self.provider.on_resolve = lambda: self.service.save({'id': alarm['id'], 'enabled': False})
        self.clock.advance(10); self.service.tick()
        self.assertEqual(self.player.events, [])
        self.assertEqual(self.service.store.runs()[-1]['status'], 'cancelled')

    def test_definition_scan_cannot_claim_a_deleted_disabled_or_replaced_alarm(self):
        web = self.make(executor=False)
        self.save()
        deleted, disabled, edited = [self.save(room=room) for room in ('patio', 'hall', 'bedroom')]
        def change_others():
            self.provider.on_resolve = None
            web.delete(deleted['id'])
            web.save({'id': disabled['id'], 'enabled': False})
            web.save({'id': edited['id'], 'room': 'studio'})
        self.provider.on_resolve = change_others
        self.clock.advance(10)
        self.service.tick()
        self.clock.advance(1)
        self.service.tick()
        self.assertEqual([event[-1]['room'] for event in self.player.events], ['kitchen'])
        for stale in (deleted, disabled, edited):
            self.assertIsNone(self.service.store.claim(stale, self.clock(), self.clock()))

    def test_failed_resolution_cannot_revive_a_cancelled_retry_or_fallback(self):
        web = self.make(executor=False)
        for attempts in (1, 2):
            alarm = self.save()
            self.service.max_attempts = attempts
            def cancel():
                web.delete(alarm['id'])
                raise RuntimeError('directory offline')
            self.provider.on_resolve = cancel
            run = self.service.run_now(alarm['id'])
            self.assertEqual(run['status'], 'cancelled')
            self.clock.advance(5)
            self.service.tick()
        self.assertEqual(self.player.events, [])

    def test_edit_between_failed_dispatch_and_chime_cancels_both(self):
        web = self.make(executor=False)
        alarm = self.save()
        def fail(request, context):
            web.save({'id': alarm['id'], 'enabled': False})
            raise AlarmError('renderer refused source')
        with patch.object(self.service.executor, '_execute', side_effect=fail):
            run = self.service.run_now(alarm['id'])
        self.assertEqual(run['status'], 'cancelled')
        self.assertEqual(self.player.events, [])

    def test_cancel_during_renderer_acknowledgement_stops_only_the_late_owner(self):
        web = self.make(executor=False)
        for takeover in (False, True):
            alarm = self.save()
            def acknowledge(request, context):
                handle = self.player.execute(request, context)
                web.delete(alarm['id'])
                if takeover: self.player.current['kitchen'] = 'manual'
                return handle
            with patch.object(self.service.executor, '_execute', side_effect=acknowledge):
                run = self.service.run_now(alarm['id'])
            self.assertEqual(run['status'], 'cancelled')
            self.assertEqual('kitchen' in self.player.current, takeover)
        self.assertEqual([event[0] for event in self.player.events], ['play', 'stop', 'play'])

    def test_late_acknowledgement_after_delete_recovers_a_failed_cleanup_stop_on_restart(self):
        web = self.make(executor=False)
        alarm = self.save()
        def acknowledge_after_delete(request, context):
            handle = self.player.execute(request, context)
            web.delete(alarm['id'], expected_revision=alarm['revision'])
            return handle
        with patch.object(self.service.executor, '_execute', side_effect=acknowledge_after_delete), \
             patch.object(self.service.executor, 'stop', side_effect=TimeoutError('lost Stop reply')):
            run = self.service.run_now(alarm['id'])
        self.assertEqual(run['status'], 'cancelling')
        self.assertEqual(self.service.store.run(run['id'])['handle'], self.player.current['kitchen'])
        self.assertIsNone(self.service.action('AVTransport', 'Pause', {}, 'kitchen'))
        self.close_service(self.service)
        self.service = self.make()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'cancelled')
        self.assertEqual([event[0] for event in self.player.events], ['play', 'stop'])
        self.assertNotIn('kitchen', self.player.current)

    def test_stale_delete_rechecks_revision_inside_the_store_transaction(self):
        web = self.make(executor=False)
        alarm, run = self.fire()
        original = web.store.delete
        def edit_before_delete(alarm_id, **kwargs):
            self.service.save({'id': alarm_id, 'volume': 55})
            return original(alarm_id, **kwargs)
        with patch.object(web.store, 'delete', side_effect=edit_before_delete):
            with self.assertRaises(AlarmError) as error:
                web.delete(alarm['id'], expected_revision=alarm['revision'])
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(web.store.get(alarm['id'])['volume'], 55)
        self.assertEqual(web.store.run(run['id'])['status'], 'playing')

    def test_queued_preview_keeps_revision_even_for_legacy_callers(self):
        web = self.make(executor=False)
        alarm = self.save(volume=5)
        cmd = web.command('test', alarm_id=alarm['id'])
        self.assertEqual(cmd['expected_revision'], alarm['revision'])
        web.save({'id': alarm['id'], 'room': 'patio', 'volume': 90})
        self.service.tick()
        self.assertEqual(web.store.command(cmd['id'])['state'], 'failed')
        self.assertEqual(self.player.events, [])
        with self.assertRaises(AlarmError) as error:
            web.command('test', alarm_id=alarm['id'], expected_revision=alarm['revision'])
        self.assertEqual(error.exception.code, 409)

    def test_web_commands_never_retarget_a_new_alarm_in_the_same_room(self):
        web = self.make(executor=False)
        alarm, run = self.fire()
        second = self.save(time='17:00')
        reviewed = dict(room=alarm['room'], alarm_id=alarm['id'], run_id=run['id'],
                        expected_revision=alarm['revision'])
        controls = [web.command(action, **reviewed) for action in ('snooze', 'stop')]
        controls.append(web.command('stop', room='kitchen'))
        current = self.service.run_now(second['id'])
        for incorrect in (dict(run_id=current['id']), dict(alarm_id=second['id']), dict(room='patio')):
            with self.assertRaises(AlarmError):
                web.command('stop', **{**reviewed, **incorrect})
        self.service.tick()
        self.assertEqual([web.store.command(c['id'])['state'] for c in controls], ['failed'] * 3)
        self.assertEqual(self.player.current['kitchen'], current['id'])
        self.assertEqual(web.store.run(current['id'])['status'], 'playing')

    def test_web_control_checks_revision_again_after_ownership_io(self):
        web = self.make(executor=False)
        for action in ('snooze', 'stop'):
            alarm = self.save()
            run = self.service.run_now(alarm['id'])
            cmd = web.command(action, alarm_id=alarm['id'], run_id=run['id'], expected_revision=1)
            def edit(context, handle):
                if handle == run['id'] and web.store.get(alarm['id'])['revision'] == 1:
                    web.save({'id': alarm['id'], 'volume': 40})
                return self.player.owns(context, handle)
            with patch.object(self.service.executor, 'owns', side_effect=edit):
                self.service.tick()
            self.assertEqual(web.store.command(cmd['id'])['state'], 'failed')
            self.assertEqual(self.player.current['kitchen'], run['id'])
        self.assertFalse(any(event[0] == 'stop' for event in self.player.events))

    def test_web_snooze_cancel_after_resume_cannot_stop_the_child_run(self):
        alarm, parent = self.fire()
        self.service.snooze('kitchen', 10)
        web = self.make(executor=False)
        self.clock.advance(10)
        self.service.tick()
        child = self.service.active('kitchen')[0]
        self.assertNotEqual(child['id'], parent['id'])
        for action in ('stop', 'cancel_snooze', 'snooze'):
            with self.assertRaises(AlarmError) as error:
                web.command(action, room='kitchen', alarm_id=alarm['id'], expected_revision=alarm['revision'],
                            run_id=parent['id'])
            self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.player.current['kitchen'], child['handle'])

    def test_delete_during_stop_uses_the_single_acknowledged_stop(self):
        alarm, run = self.fire()
        web = self.make(executor=False)
        def delete_and_stop(context, handle):
            web.delete(alarm['id'])
            self.player.events.append(('stop', handle))
            # Many Sonos sources retain their URI after Stop.
        with patch.object(self.service.executor, 'stop', side_effect=delete_and_stop) as stop:
            self.service.stop('kitchen')
            self.service.tick()
            stop.assert_called_once()
        self.assertEqual(web.store.run(run['id'])['status'], 'cancelled')

    def test_failed_stop_reconciliation_is_bounded_and_releases_controls(self):
        _, run = self.fire(duration=10)
        self.clock.advance(10)
        with patch.object(self.service.executor, 'stop', side_effect=OSError('stop timed out')) as stop:
            self.service.tick()
            self.assertEqual(self.service.store.run(run['id'])['status'], 'cancelling')
            self.assertIsNone(self.service.action('AVTransport', 'Pause', {}, 'kitchen'))
            self.clock.advance(RECOVERY_SECONDS - 1)
            self.service.tick()
            self.clock.advance(1)
            self.service.tick()
            self.assertEqual(self.service.store.run(run['id'])['status'], 'failed')
            self.assertEqual(stop.call_count, 2)

    def test_recovered_handle_after_lost_acknowledgement_does_not_replay(self):
        def lose_acknowledgement(request, context):
            self.player.execute(request, context)
            raise TimeoutError()
        with patch.object(self.service.executor, '_execute', side_effect=lose_acknowledgement):
            alarm = self.save()
            result = self.service.run_now(alarm['id'])
        self.assertEqual(result['status'], 'uncertain')
        self.clock.advance(5)
        self.service.tick()
        self.service.tick()
        run = self.service.store.run(result['id'])
        self.assertEqual((run['status'], run['handle']), ('playing', run['id']))
        self.assertEqual(run['deadline'], run['dispatch_at'] + alarm['duration'])
        self.assertEqual(self.service.store.get_meta('alarm_run_sequence'), 1)
        self.assertEqual([event[0] for event in self.player.events], ['play'])

    def test_snapshot_identifies_playing_run_even_after_a_later_failed_test(self):
        alarm, run = self.fire()
        self.clock.advance(1)
        self.player.failure = self.player.fallback_failure = AlarmError('refused')
        failed = self.service.run_now(alarm['id'])
        web = self.make(executor=False)
        item = web.snapshot()['alarms'][0]
        self.assertEqual(item['last_run']['id'], failed['id'])
        self.assertEqual(item['run_id'], run['id'])
        self.assertEqual(item['active_run']['room'], 'kitchen')
        cmd = web.command('stop', room='kitchen', alarm_id=item['id'], run_id=item['run_id'],
                          expected_revision=item['revision'])
        self.service.tick()
        self.assertEqual(web.store.command(cmd['id'])['result'], True)
        self.assertEqual(web.store.run(run['id'])['status'], 'stopped')

    def test_unknown_acknowledgement_expires_across_restart_without_claiming_controls(self):
        self.player.failure = TimeoutError('ack lost')
        alarm, run = self.fire(duration=None)
        self.assertEqual(run['status'], 'uncertain')
        self.assertIsNone(self.service.list()[0]['active_run'])
        for action in ('Pause', 'Stop'):
            self.assertIsNone(self.service.action('AVTransport', action, {}, alarm['room']))
        self.clock.advance(RECOVERY_SECONDS - 1)
        self.close_service(self.service)
        self.service = self.make()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'uncertain')
        self.clock.advance(1)
        self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'failed')
        self.assertEqual([event[0] for event in self.player.events], ['play'])
        self.assertFalse(self.service.active('kitchen'))

    def test_recovered_existing_handle_promotes_once_and_preserves_deadline(self):
        alarm, run = self.fire(duration=300)
        self.close_service(self.service)
        handle = self.player.current.pop('kitchen')
        events = []
        self.service = self.make(on_change=events.append)
        self.assertEqual(self.service.store.run(run['id'])['status'], 'uncertain')
        events.clear()
        self.player.current['kitchen'] = handle
        self.clock.advance(15)
        self.service.tick()
        self.service.tick()
        result = self.service.store.run(run['id'])
        self.assertEqual((result['status'], result['deadline']), ('playing', run['deadline']))
        self.assertIsNone(result.get('error'))
        self.assertEqual([event['event'] for event in events], ['alarm-run-changed'])
        self.assertEqual(self.service.event_values('AVTransport', 'kitchen')['AlarmRunning'], '1')
        self.assertEqual(self.service.store.get_meta('alarm_run_sequence'), 1)

    def test_old_missed_alarm_is_journaled_without_late_audio(self):
        self.save(); self.clock.advance(3600); self.service.tick()
        self.assertEqual(self.player.events, [])
        self.assertEqual(self.service.store.runs()[0]['status'], 'missed')

    def test_restart_within_grace_fires_once(self):
        self.save(); self.close_service(self.service)
        self.clock.advance(100); self.service = self.make(); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        self.service.tick(); self.assertEqual(len(self.provider.calls), 1)

    def test_expired_retry_does_not_play_hours_late(self):
        self.provider.failure = AlarmError('temporary')
        alarm, run = self.fire(); self.clock.advance(3600); self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'missed')
        self.assertEqual(self.player.events, [])

    def test_weekday_numbering_and_dst_gap_fold(self):
        alarm = self.save(time='02:30:00', timezone='America/New_York', recurrence='ON_1')
        nxt = next_occurrence(alarm, stamp('2026-11-03T00:00:00Z'))
        self.assertEqual(nxt, stamp('2026-11-09T07:30:00Z'))
        alarm.update(recurrence='DAILY', time='02:30:00')
        self.assertEqual(next_occurrence(alarm, stamp('2026-03-08T05:00:00Z')), stamp('2026-03-09T06:30:00Z'))
        alarm['time'] = '01:30:00'
        first = next_occurrence(alarm, stamp('2026-11-01T04:00:00Z'))
        self.assertEqual(first, stamp('2026-11-01T05:30:00Z'))
        self.assertEqual(next_occurrence(alarm, first), stamp('2026-11-02T06:30:00Z'))

    def test_native_timezone_picker_updates_real_clock_and_existing_alarms(self):
        from alarm_timezones import NATIVE_TIMEZONES, native_timezone
        self.assertEqual(len(NATIVE_TIMEZONES),75)
        for index in range(75): self.assertTrue(native_timezone(index))
        self.service.timezone_from_index = native_timezone
        alarm = self.save()
        self.service.action('AlarmClock','SetTimeZone',{'Index':'13','AutoAdjustDst':'1'})
        self.assertEqual(self.service.timezone,'America/New_York')
        self.assertEqual(self.service.store.get(alarm['id'])['timezone'],'America/New_York')
        self.assertEqual(self.service.action('AlarmClock','GetTimeZone',{})['Index'],'13')
        self.assertEqual(self.service.action('AlarmClock','GetTimeNow',{})['CurrentLocalTime'],'2026-11-03 06:59:50')
        self.service.action('AlarmClock','SetTimeZone',{'Index':'13','AutoAdjustDst':'0'})
        self.assertEqual(self.service.timezone,'UTC-05:00')
        self.assertEqual(self.service.action('AlarmClock','GetTimeZone',{})['AutoAdjustDst'],'0')
        # The picker needs to know the selected zone supports DST, even
        # when GetTimeNow and scheduled alarms use a fixed offset.
        picker = self.service.action('AlarmClock', 'GetTimeZoneAndRule', {})
        self.assertEqual(picker['AutoAdjustDst'], '0')
        self.assertEqual(picker['CurrentTimeZone'], '012c0b000102000003000202ffc4')
        clock = self.service.action('AlarmClock', 'GetTimeNow', {})
        self.assertEqual(clock['CurrentTimeZone'], '012c000000000000000000000000')
        self.assertEqual(self.service.store.get(alarm['id'])['timezone'], 'UTC-05:00')
        self.service.action('AlarmClock', 'SetTimeZone', {'Index': '13', 'AutoAdjustDst': '1'})
        self.assertEqual(self.service.timezone, 'America/New_York')
        self.service.action('AlarmClock','SetTimeZone',{'Index':'49','AutoAdjustDst':'0'})
        self.assertEqual(self.service.timezone,'UTC+05:45')

    def test_native_clock_returns_binary_rules_for_every_picker_zone(self):
        from alarm_timezones import NATIVE_TIMEZONES, native_timezone_rule, native_rule_zone
        # Read-only physical ZP80 responses, not a second copy of our encoder.
        fixtures = {'America/New_York':'012c0b000102000003000202ffc4',
                    'Europe/Berlin':'ffc40a000503000003000502ffc4',
                    'Australia/Adelaide':'fdc60400010300000a000102ffc4'}
        for zone, rule in fixtures.items(): self.assertEqual(native_timezone_rule(zone, 2026), rule)
        for zone in NATIVE_TIMEZONES:
            rule = native_timezone_rule(zone, 2026)
            self.assertRegex(rule, '^[0-9a-f]{28}$')
        self.service.set_timezone('America/New_York')
        rule = fixtures['America/New_York']
        self.assertEqual(self.service.action('AlarmClock','GetTimeNow',{})['CurrentTimeZone'],rule)
        self.assertEqual(self.service.action('AlarmClock','GetTimeZoneAndRule',{})['CurrentTimeZone'],rule)
        self.assertEqual(self.service.event_values('AlarmClock')['TimeZone'],rule)
        self.assertEqual(native_rule_zone(rule,datetime(2026,7,1)).utcoffset(None).total_seconds(),-4*3600)
        self.assertEqual(native_rule_zone(rule,datetime(2026,11,5)).utcoffset(None).total_seconds(),-5*3600)

    def test_cr100_manual_clock_sends_utc_when_time_zone_field_is_empty(self):
        self.service.set_timezone('America/New_York')
        original = self.clock()
        for sent, local in [('2026-12-28 01:28:34', '2026-12-27 20:28:34'),
                            ('2026-07-01 02:30:00', '2026-06-30 22:30:00')]:
            with self.subTest(sent=sent):
                self.service.action('AlarmClock', 'SetTimeNow',
                                    {'DesiredTime': sent, 'TimeZoneForDesiredTime': ''})
                current = self.service.action('AlarmClock', 'GetTimeNow', {})
                self.assertEqual(current['CurrentUTCTime'], sent)
                self.assertEqual(current['CurrentLocalTime'], local)
                self.assertEqual(self.clock(), original)

    def test_manual_native_clock_persists_ticks_and_restores_internet_time(self):
        from alarms import NATIVE_TIME_SERVER
        self.service.set_timezone('America/New_York')
        rule = self.service.action('AlarmClock','GetTimeNow',{})['CurrentTimeZone']
        original = self.clock()
        generation = int(self.service.action('AlarmClock','GetTimeNow',{})['CurrentTimeGeneration'])
        self.service.action('AlarmClock','SetTimeServer',{'DesiredTimeServer':''})
        self.service.action('AlarmClock','SetTimeNow',{'DesiredTime':'2026-11-03 08:00:00',
                                                    'TimeZoneForDesiredTime':rule})
        self.assertEqual(self.clock(),original)  # Host clock remains untouched.
        self.assertEqual(self.service.action('AlarmClock','GetTimeNow',{})['CurrentLocalTime'],'2026-11-03 08:00:00')
        self.assertGreater(int(self.service.action('AlarmClock','GetTimeNow',{})['CurrentTimeGeneration']),generation)
        self.assertEqual(self.service.action('AlarmClock','GetTimeServer',{})['CurrentTimeServer'],'')
        self.clock.advance(12)
        self.close_service(self.service); self.service=self.make()
        self.assertEqual(self.service.action('AlarmClock','GetTimeNow',{})['CurrentLocalTime'],'2026-11-03 08:00:12')
        self.service.action('AlarmClock','SetTimeServer',{'DesiredTimeServer':NATIVE_TIME_SERVER})
        self.assertEqual(self.service.clock(),self.clock())
        self.assertEqual(self.service.action('AlarmClock','GetTimeServer',{})['CurrentTimeServer'],NATIVE_TIME_SERVER)

    def test_native_rule_offsets_match_iana_for_all_picker_zones_through_year(self):
        from alarm_timezones import NATIVE_TIMEZONES, native_timezone_rule, native_rule_zone
        from zoneinfo import ZoneInfo
        # Casablanca in tzdata2026e has three offset transitions, including a
        # change of standard offset. It must not invent a two-transition year.
        for name in NATIVE_TIMEZONES:
            for month in range(1,13):
                instant=datetime(2026,month,15,12,tzinfo=timezone.utc)
                local=instant.astimezone(ZoneInfo(name))
                rule=native_timezone_rule(name,2026,instant=instant.timestamp())
                actual=native_rule_zone(rule,local.replace(tzinfo=None)).utcoffset(None)
                self.assertEqual(actual,local.utcoffset(),(name,month,rule))

    def test_fixed_rule_fallback_uses_household_instant_and_manual_zone(self):
        from unittest.mock import patch
        from alarm_timezones import native_rule_zone
        self.service.set_timezone('America/New_York')
        # Force an unrepresentable year without depending on host tzdata age.
        with patch('alarm_timezones._annual_native_timezone_rule',return_value=None):
            winter=self.service.action('AlarmClock','GetTimeNow',{})
            self.assertEqual(native_rule_zone(winter['CurrentTimeZone'],datetime(2026,11,3)).utcoffset(None).total_seconds(),-5*3600)
            self.service.action('AlarmClock','SetTimeNow',{'DesiredTime':'2026-07-01 08:00:00',
                'TimeZoneForDesiredTime':winter['CurrentTimeZone']})
            summer=self.service.action('AlarmClock','GetTimeNow',{})
            self.assertEqual(summer['CurrentLocalTime'],'2026-07-01 08:00:00')
            self.assertEqual(summer['CurrentUTCTime'],'2026-07-01 12:00:00')
            self.assertEqual(native_rule_zone(summer['CurrentTimeZone'],datetime(2026,7,1)).utcoffset(None).total_seconds(),-4*3600)

    def test_manual_clock_drives_alarm_scheduler_and_preserves_sleep_duration(self):
        self.player.current['kitchen']='owned'
        self.service.set_sleep_timer('kitchen',60)
        self.service.action('AlarmClock','SetTimeNow',{'DesiredTime':'2026-11-03 10:00:00',
                                                    'TimeZoneForDesiredTime':'UTC'})
        self.assertEqual(self.service.sleep_timer('kitchen')['RemainingSleepTimerDuration'],'0:01:00')
        self.save(time='10:00:10')
        self.clock.advance(10); self.service.tick()
        self.assertEqual(len(self.provider.calls),1)
        self.assertEqual(self.service.sleep_timer('kitchen')['RemainingSleepTimerDuration'],'0:00:50')

    def test_invalid_manual_time_does_not_change_clock(self):
        before=self.service.action('AlarmClock','GetTimeNow',{})
        for value, rule in [('no date','UTC'),('2026-02-30 08:00:00','UTC'),
                            ('2026-11-03 08:00:00','ffff0d000102000003000202ffc4')]:
            with self.assertRaises(AlarmError):
                self.service.action('AlarmClock','SetTimeNow',{'DesiredTime':value,'TimeZoneForDesiredTime':rule})
            self.assertEqual(self.service.action('AlarmClock','GetTimeNow',{}),before)

    def test_clock_adjustment_preserves_running_alarm_expiry(self):
        alarm=self.save(duration=30)
        self.service.run_now(alarm['id'])
        self.clock.advance(10)
        self.service.action('AlarmClock','SetTimeNow',{'DesiredTime':'2026-11-03 08:00:00',
                                                    'TimeZoneForDesiredTime':'UTC'})
        self.clock.advance(19); self.service.tick()
        self.assertEqual(self.service.store.runs()[-1]['status'],'playing')
        self.clock.advance(1); self.service.tick()
        self.assertEqual(self.service.store.runs()[-1]['status'],'expired')

    def test_once_alarm_is_not_repeated_next_day(self):
        self.fire(recurrence='ONCE')
        self.clock.advance(86400); self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)

    def test_implicit_once_date_follows_time_zone_rearm_and_web_round_trip(self):
        alarm = self.save(recurrence='ONCE')
        moved = self.service.save({**self.service.list()[0], 'time': '11:30:00'})
        self.assertEqual(moved['once_date'], '2026-11-04')
        shifted = self.service.save({'id': alarm['id'], 'timezone': 'America/Los_Angeles'})
        self.assertEqual(shifted['once_date'], '2026-11-03')
        self.assertEqual(next_occurrence(shifted, self.clock()), stamp('2026-11-03T19:30:00Z'))
        self.service.save({'id': alarm['id'], 'enabled': False})
        self.clock.advance(86400)
        enabled = self.service.save({'id': alarm['id'], 'enabled': True})
        self.assertEqual(enabled['once_date'], '2026-11-04')

    def test_consumed_once_displays_complete_and_can_be_rearmed_at_same_second(self):
        alarm, run = self.fire(recurrence='ONCE')
        item = self.service.list()[0]
        self.assertTrue(item['completed'])
        self.assertIsNone(item['next_occurrence'])
        self.assertEqual(item['active_run']['id'], run['id'])
        entry = ET.fromstring(self.service.native_list()['CurrentAlarmList'])[0]
        self.assertEqual(entry.get('Enabled'), '0')
        changed = self.service.save({'id': alarm['id'], 'volume': 41})
        self.assertEqual(changed['once_date'], alarm['once_date'])
        rearmed = self.service.save({'id': alarm['id'], 'enabled': True})
        self.assertEqual(next_occurrence(rearmed, self.clock()), self.clock() + 86400)
        self.assertFalse(self.service.list()[0]['completed'])

    def test_explicit_once_date_survives_edits_even_beyond_one_year(self):
        alarm = self.save(recurrence='ONCE', once_date='2028-04-04')
        edited = self.service.save({**alarm, 'time': '11:30:00'})
        self.assertEqual(next_occurrence(edited, self.clock()), stamp('2028-04-04T11:30:00Z'))
        self.service.save({'id': alarm['id'], 'enabled': False})
        self.clock.advance(800 * 86400)
        enabled = self.service.save({'id': alarm['id'], 'enabled': True})
        self.assertEqual(enabled['once_date'], '2028-04-04')
        self.assertTrue(self.service.list()[0]['completed'])

    def test_retry_begins_at_resolution_failure_and_duration_at_acknowledgement(self):
        def slow_failure():
            self.provider.on_resolve = None
            self.clock.advance(12)
            raise TimeoutError('provider timeout')
        self.provider.on_resolve = slow_failure
        alarm, run = self.fire(duration=10)
        self.assertEqual(run['retry_at'], self.clock() + 5)
        self.service.set_clock_offset(-3600, time_server='')
        self.clock.advance(4)
        self.service.tick()
        self.assertEqual(len(self.provider.calls), 1)
        def slow_acknowledgement(request, context):
            self.clock.advance(12)
            return self.player.execute(request, context)
        with patch.object(self.service.executor, '_execute', side_effect=slow_acknowledgement):
            self.clock.advance(1)
            self.service.tick()
        playing = self.service.store.run(run['id'])
        self.assertEqual(playing['started_at'], self.service.clock())
        self.assertEqual(playing['deadline'], self.service.clock() + alarm['duration'])

    def test_wall_jumps_do_not_move_live_retry_snooze_sleep_or_duration(self):
        elapsed = [0]
        self.close_service(self.service)
        self.service = self.make(monotonic=lambda: elapsed[0])
        self.provider.failure = OSError()
        _, run = self.fire(duration=10)
        self.provider.failure = None
        self.clock.advance(3600)
        elapsed[0] += 4
        self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'retry')
        self.clock.advance(-7200)
        elapsed[0] += 1
        self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'playing')
        self.service.snooze('kitchen', 30)
        self.player.current['patio'] = 'sleep'
        self.service.set_sleep_timer('patio', 30)
        self.clock.advance(7200)
        elapsed[0] += 29
        self.service.tick()
        self.assertEqual(self.service.sleep_timer('patio')['RemainingSleepTimerDuration'], '0:00:01')
        self.assertEqual(self.service.store.run(run['id'])['status'], 'snoozed')
        elapsed[0] += 1
        self.service.tick()
        self.assertNotIn('patio', self.player.current)
        child = self.service.active('kitchen')[0]
        self.assertEqual(child['parent_id'], run['id'])
        self.clock.advance(-7200)
        elapsed[0] += 10
        self.service.tick()
        self.assertEqual(self.service.store.run(child['id'])['status'], 'expired')

    def test_backward_clock_on_restart_cannot_add_an_hour_to_a_retry_or_timer(self):
        self.provider.failure = OSError()
        _, run = self.fire(duration=10)
        self.player.current['patio'] = 'sleep'
        self.service.set_sleep_timer('patio', 10)
        self.close_service(self.service)
        self.clock.advance(-3600)
        self.service = self.make()
        self.provider.failure = None
        self.clock.advance(5)
        self.service.tick()
        self.assertEqual(self.service.store.run(run['id'])['status'], 'playing')
        self.assertEqual(self.service.sleep_timer('patio')['RemainingSleepTimerDuration'], '0:00:05')
        self.clock.advance(5)
        self.service.tick()
        self.assertNotIn('patio', self.player.current)

    def test_timer_replaced_or_cleared_during_ownership_check_wins_across_connections(self):
        other = self.make()
        self.player.current['kitchen'] = 'same-track'
        for replacement, remaining in ((600, '0:10:00'), (None, '')):
            original = self.service.set_sleep_timer('kitchen', 30)
            self.clock.advance(30)
            def replace(context, handle):
                other.set_sleep_timer('kitchen', replacement)
                return True
            with patch.object(self.service.executor, 'owns', side_effect=replace):
                self.service.tick()
            new = self.service.sleep_timer('kitchen')
            self.assertEqual(new['RemainingSleepTimerDuration'], remaining)
            self.assertEqual(int(new['CurrentSleepTimerGeneration']),
                             int(original['CurrentSleepTimerGeneration']) + 1)
            self.assertEqual(self.player.current['kitchen'], 'same-track')

    def test_retired_runs_remain_deduplicated_and_latest_per_alarm_is_preserved(self):
        alarm, rare = self.save(), self.save(room='patio')
        store = self.service.store
        first = self.clock() - 3600
        rare_run = store.claim(rare, first - 60, first - 60)
        store.update_run(rare_run['id'], status='expired')
        for i in range(HISTORY_LIMIT + 10):
            row = store.claim(alarm, first + i, first + i)
            store.update_run(row['id'], status='expired')
        self.assertLessEqual(len(store.runs()), HISTORY_LIMIT + 1)
        self.assertIsNone(store.occurrence(alarm['id'], first))
        self.close_service(self.service)
        self.service = self.make()
        self.assertIsNone(self.service.store.claim(alarm, first, self.clock()))
        self.assertIsNotNone(self.service.store.claim(alarm, first - 1, self.clock()))
        decoded = []
        loads = json.loads
        def count_history(*args, **kw):
            value = loads(*args, **kw)
            if isinstance(value, dict) and value.get('status') == 'expired': decoded.append(value['id'])
            return value
        with patch('alarms.json.loads', side_effect=count_history):
            self.assertFalse(self.service.active('kitchen'))
            self.assertEqual(decoded, [])
            snapshot = self.service.snapshot()
        self.assertLessEqual(len(decoded), 102)
        self.assertEqual(len(snapshot['runs']), 100)
        self.assertEqual(snapshot['alarms'][1]['last_run']['id'], rare_run['id'])

    def test_retired_command_request_ids_cannot_be_replayed(self):
        web = self.make(executor=False)
        alarm = self.save()
        pending = web.command('test', alarm_id=alarm['id'])
        for i in range(HISTORY_LIMIT + 10):
            cmd = web.command('test', alarm_id=alarm['id'], request_id='request-%d' % i)
            web.store.update_command(cmd['id'], state='complete')
        self.assertEqual(len(web.snapshot()['commands']), 100)
        self.assertEqual(len(web.store.commands()), HISTORY_LIMIT + 1)
        self.assertEqual(web.store.commands('pending'), [pending])
        with self.assertRaises(AlarmError) as error:
            web.command('test', alarm_id=alarm['id'], request_id='request-0')
        self.assertEqual(error.exception.code, 409)

    def test_sleep_event_clears_controller_icon_without_resetting_timer_revision(self):
        self.service.handle_sleep = True
        self.player.current['kitchen'] = 'radio-a'

        def marker():
            return self.service.event_values('AVTransport', 'kitchen')['SleepTimerGeneration']

        self.assertEqual(marker(), '0')
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                armed = self.service.set_sleep_timer('kitchen', 30)
                revision = int(armed['CurrentSleepTimerGeneration'])
                self.assertGreater(revision, 0)
                self.assertEqual(marker(), str(revision))
                if cancel:
                    self.service.set_sleep_timer('kitchen', None)
                else:
                    self.clock.advance(30)
                    self.service.tick()
                idle = self.service.action('AVTransport', 'GetRemainingSleepTimerDuration', {}, 'kitchen')
                self.assertEqual(idle['RemainingSleepTimerDuration'], '')
                self.assertEqual(int(idle['CurrentSleepTimerGeneration']), revision + 1)
                self.assertEqual(marker(), '0')
        self.service.bridge_sleep = lambda room: False
        self.assertNotIn('SleepTimerGeneration', self.service.event_values('AVTransport', 'kitchen'))

    def test_sleep_timer_and_cancellation_share_all_sources(self):
        self.player.current['kitchen'] = 'spotify-playback-generation'
        result = self.service.set_sleep_timer('kitchen', 30)
        self.assertEqual(result['RemainingSleepTimerDuration'], '0:00:30')
        self.service.set_sleep_timer('kitchen', None)
        self.clock.advance(31); self.service.tick()
        self.assertEqual(self.player.current['kitchen'], 'spotify-playback-generation')
        self.service.set_sleep_timer('kitchen', 30)
        self.clock.advance(30); self.service.tick()
        self.assertNotIn('kitchen', self.player.current)

    def test_sleep_timer_never_stops_manual_takeover(self):
        self.player.current['kitchen'] = 'radio-a'
        self.service.set_sleep_timer('kitchen', 30)
        self.player.current['kitchen'] = 'new-track'
        self.clock.advance(30); self.service.tick()
        self.assertEqual(self.player.current['kitchen'], 'new-track')

    def test_native_crud_and_snooze_use_same_records_as_web(self):
        args = {'StartLocalTime':'12:00:00','Duration':'0:01:00','Recurrence':'DAILY',
                'Enabled':'1','RoomUUID':'kitchen','ProgramURI':'x-sonosapi-stream:s1?sid=254',
                'ProgramMetaData':'','PlayMode':'NORMAL','Volume':'30','IncludeLinkedZones':'1'}
        created = self.service.action('AlarmClock', 'CreateAlarm', args, 'kitchen')
        alarm_id = int(created['AssignedID'])
        listing = self.service.action('AlarmClock', 'ListAlarms', {}, 'kitchen')
        entry = ET.fromstring(listing['CurrentAlarmList'])[0]
        self.assertEqual(entry.get('ID'), str(alarm_id)); self.assertEqual(entry.get('Volume'), '30')
        self.service.action('AlarmClock', 'UpdateAlarm', {**args,'ID':str(alarm_id),'Volume':'41'}, 'kitchen')
        self.assertEqual(self.service.list()[0]['volume'], 41)
        self.clock.advance(10); self.service.tick()
        running = self.service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')
        self.assertEqual(running['AlarmID'], str(alarm_id))
        self.service.action('AVTransport','SnoozeAlarm',{'Duration':'0:09:00'},'kitchen')
        self.assertEqual(self.service.active('kitchen')[0]['status'], 'snoozed')
        self.service.action('AlarmClock','DestroyAlarm',{'ID':str(alarm_id)},'kitchen')
        self.assertEqual(self.service.list(), [])

    def test_native_run_event_fields_change_for_start_snooze_stop(self):
        alarm,run = self.fire()
        fields = self.service.event_values('AVTransport','kitchen')
        self.assertEqual((fields['AlarmRunning'],fields['SnoozeRunning'],fields['AlarmIDRunning']),('1','0',str(alarm['id'])))
        self.assertEqual(self.service.event_values('ZoneGroupTopology','kitchen')['AlarmRunSequence'],'kitchen:1:1')
        self.service.snooze('kitchen')
        self.assertEqual(self.service.event_values('AVTransport','kitchen')['SnoozeRunning'],'1')
        self.service.stop('kitchen')
        self.assertEqual(self.service.event_values('AVTransport','kitchen')['AlarmRunning'],'0')

    def test_native_snooze_accepts_unpadded_controller_duration(self):
        for duration, seconds in (('0:9:0', 540), ('0:09:00', 540),
                                  ('0:0:1', 1), ('1:2:3', 3723), ('24:0:0', 86400)):
            with self.subTest(duration=duration):
                alarm = self.save()
                run = self.service.run_now(alarm['id'])
                self.assertEqual(self.service.action('AVTransport', 'SnoozeAlarm',
                                                    {'Duration': duration}, 'kitchen'), {})
                stored = self.service.store.run(run['id'])
                self.assertEqual((stored['status'], stored['resume_at']),
                                 ('snoozed', self.clock() + seconds))
                self.service.stop('kitchen')

    def test_native_snooze_rejects_invalid_or_out_of_range_duration(self):
        alarm, run = self.fire()
        for duration in ('0:60:0', '0:0:60', '25:0:0', '0:0:0', '-1:9:0',
                         '0:009:0', '0:9', '0:9:0x', ' 0:9:0'):
            with self.subTest(duration=duration), self.assertRaises(AlarmError) as caught:
                self.service.action('AVTransport', 'SnoozeAlarm', {'Duration': duration}, 'kitchen')
            self.assertEqual(caught.exception.code, 402)
            self.assertEqual(self.service.store.run(run['id'])['status'], 'playing')

    def test_native_snooze_normalization_does_not_relax_alarm_validation(self):
        with self.assertRaises(AlarmError): self.save(duration='0:9:0')

    def test_running_alarm_properties_identify_a_group_not_a_room(self):
        alarm, run = self.fire()
        running = self.service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')
        self.assertEqual(running['AlarmID'], str(alarm['id']))
        self.assertEqual(running['GroupID'], 'kitchen:1')
        self.service.snooze('kitchen')
        self.assertEqual(self.service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')['GroupID'], 'kitchen:1')
        self.service.stop('kitchen')
        self.assertEqual(self.service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen'),
                         {'AlarmID':'0','GroupID':'','LoggedStartTime':''})

    def test_running_alarm_uses_injected_group_identity(self):
        groups = {'kitchen':'group-current'}
        service = self.make(group_id_resolver=groups.__getitem__)
        alarm = self.save()
        service.run_now(alarm['id'])
        self.assertEqual(service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')['GroupID'], 'group-current')
        groups['kitchen'] = 'group-after-regroup'
        self.assertEqual(service.action('AVTransport','GetRunningAlarmProperties',{},'kitchen')['GroupID'], 'group-after-regroup')

    def test_web_delete_queues_stop_for_active_occurrence(self):
        alarm,run = self.fire(); web = self.make(executor=False)
        web.delete(alarm['id']); self.service.tick()
        self.assertEqual(self.service.list(),[])
        self.assertIn(('stop',run['handle']),self.player.events)

    def test_native_ownership_is_verified_and_bridge_does_not_also_fire(self):
        native = Native()
        self.close_service(self.service); self.service = self.make(native_delegate=native)
        alarm = self.save(execution_owner='native')
        self.assertEqual(alarm['execution_owner'], 'native')
        self.assertEqual(native.events[0][0:2], ('install', False))
        self.clock.advance(10); self.service.tick()
        self.assertEqual(self.player.events, [])
        self.assertEqual(self.service.store.runs()[-1]['status'], 'delegated')
        self.service.save({'id': alarm['id'], 'execution_owner':'bridge'})
        self.clock.advance(1); self.service.tick()
        self.assertEqual(self.player.events, [])

    def test_unconfirmed_old_native_disablement_blocks_new_owner(self):
        native = Native()
        self.close_service(self.service); self.service = self.make(native_delegate=native)
        alarm = self.save(execution_owner='native'); native.refuse_disable = True
        with self.assertRaises(AlarmError): self.service.save({'id':alarm['id'],'execution_owner':'bridge'})
        record = self.service.store.get(alarm['id'])
        self.assertEqual(record['execution_owner'], 'blocked'); self.assertFalse(record['enabled'])
        self.clock.advance(10); self.service.tick(); self.assertEqual(self.player.events, [])
        native.refuse_disable = False; self.service.tick()
        self.assertEqual(self.service.store.get(alarm['id'])['execution_owner'], 'bridge')

    def test_two_services_cannot_claim_one_occurrence_twice(self):
        self.save(); other = self.make()
        self.clock.advance(10)
        barrier = threading.Barrier(2)
        failures = []
        def dispatch(service):
            try: barrier.wait(); service.tick()
            except Exception as error: failures.append(error)
        threads = [threading.Thread(target=dispatch,args=(s,)) for s in (self.service,other)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(failures, []); self.assertEqual(len(self.provider.calls), 1)


if __name__ == '__main__': unittest.main()
