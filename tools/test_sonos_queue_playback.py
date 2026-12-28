"""Offline checks for pinned Sonos playback, staged queue edits and SSDP failures."""
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from backends import BackendError
from controller_queue import ControllerQueue
import ha_backend
from ha_content import Content
from provider_playback import QueueItem, default_sonos_playback, guard_writes
from room_capabilities import RoomBinding
import sonos_backend
from sonos_smapi import NativeSmapiPlan, queue_page
import sonos_upnp
from test_sonos_smapi import QueueSpeaker

LEADER, MEMBER = 'RINCON_000E58AAAAAA01400', 'RINCON_000E58BBBBBB01400'
BASE = 'http://leader:1400'
TRACK = 'spotify:track:' + 'A' * 22
SINGLE = NativeSmapiPlan((QueueItem('requested', ''),), False, 'Fixture')
STREAM = NativeSmapiPlan((QueueItem('stream', ''), QueueItem('alternate', '')), True, 'Fixture')
ALBUM = NativeSmapiPlan((QueueItem('album', ''),), False, 'Fixture',
                        expand_tracks=lambda: (QueueItem('new:one', ''), QueueItem('new:two', '')))
ADD, REMOVE, SELECT = 'AddURIToQueue', 'RemoveTrackRangeFromQueue', 'SetAVTransportURI'


class PlaybackTarget:
    """One addressed member and a separate physical queue owner. All SOAP is intercepted."""
    def __init__(self, mode, failure=None):
        self.mode = mode
        self.speaker = QueueSpeaker(failure)
        self.speaker.current_uri = 'x-rincon-queue:%s#0' % LEADER
        self.initial = list(self.speaker.rows)
        self.calls = []
        self.before = self.after = lambda *args: None
        self.endpoints = {LEADER: BASE, MEMBER: 'http://member:1400'}
        if mode == 'ha':
            self.backend = backend = ha_backend.HABackend.__new__(ha_backend.HABackend)
            self.states = {key: {'state': 'playing', 'attributes': {
                'group_members': [LEADER, MEMBER], 'queue_position': 2}} for key in self.endpoints}
            self.bindings = {key: RoomBinding('sonos', native_id=key, native_url=base)
                             for key, base in self.endpoints.items()}
            backend.binding = self.bindings.get
            backend.ha = SimpleNamespace(connected=threading.Event(), connection_generation=1,
                                         state=self.states.get, call_service=Mock())
            backend.ha.connected.set()
            backend.changed = Mock()
            backend.bridge = None
            self.room = ha_backend.HARoom(backend, MEMBER)
        else:
            self.backend = backend = sonos_backend.SonosBackend.__new__(sonos_backend.SonosBackend)
            backend.lock = threading.RLock()
            backend.speakers = {key: sonos_backend.Speaker(key, base, key) for key, base in self.endpoints.items()}
            backend.speakers[LEADER].avt = {'AVTransportURI': 'x-rincon-queue:%s#0' % LEADER, 'CurrentTrack': '2'}
            backend.groups = [(LEADER, [LEADER, MEMBER])]
            backend.refresh_soon = Mock()
            backend.playback_adapters = default_sonos_playback()
            self.room = sonos_backend.SonosRoom(backend, MEMBER, lambda _: None)
        backend.content = Mock()

    def ungroup(self):
        if self.mode == 'ha':
            for key in self.states:
                self.states[key]['attributes']['group_members'] = [key]
        else:
            self.backend.groups = [(LEADER, [LEADER]), (MEMBER, [MEMBER])]

    def move(self, key):
        if self.mode == 'ha':
            self.bindings[key] = replace(self.bindings[key], native_url='http://moved:1400')
        else:
            self.backend.speakers[key].base = 'http://moved:1400'

    def lose_leader(self):
        if self.mode == 'ha':
            self.states[LEADER]['state'] = 'unavailable'
        else:
            self.backend.speakers.pop(LEADER)

    @property
    def writes(self):
        return [name for name, args in self.calls if name not in ('Browse', 'GetMediaInfo')]

    def soap(self, base, service, action, args):
        if base != BASE:
            raise AssertionError('Contacted an unexpected speaker: ' + base)
        args = dict(args)
        self.calls.append((action, args))
        self.before(action, args)
        result = self.speaker.soap(base, service, action, args)
        self.after(action, result)
        return result

    def __enter__(self):
        self.direct = patch.object(sonos_backend, 'soap', self.soap)
        self.upnp = patch.object(sonos_upnp, 'soap', self.soap)
        self.direct.start()
        self.upnp.start()
        return self

    def __exit__(self, *exc):
        self.upnp.stop()
        self.direct.stop()


class TransportOwnership(unittest.TestCase):
    def test_group_or_endpoint_change_stops_every_remaining_write(self):
        sequence = [ADD, REMOVE, SELECT, 'Seek', 'Play']
        for mode in ('sonos', 'ha'):
            for step in sequence[:-1]:
                for change in ('group', 'member', 'leader', 'unavailable'):
                    with self.subTest(mode=mode, step=step, change=change), PlaybackTarget(mode) as f:
                        def change_target(action, response):
                            if action != step: return
                            if change == 'group': f.ungroup()
                            elif change == 'unavailable': f.lose_leader()
                            else: f.move(MEMBER if change == 'member' else LEADER)
                        f.after = change_target
                        with self.assertRaises(BackendError):
                            f.room.play_native_smapi(SINGLE)
                        self.assertEqual(f.writes, sequence[:sequence.index(step) + 1])
                        self.assertIsNone(f.speaker.played)

    def test_unavailable_leader_never_falls_back_to_member_or_ha(self):
        plan = replace(SINGLE, fallback_uri=TRACK, fallback_kind='music')
        for mode in ('sonos', 'ha'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                f.lose_leader()
                for operation in (f.room.play_native_smapi, f.room.enqueue_native_smapi):
                    with self.assertRaises(BackendError): operation(plan)
                self.assertEqual(f.calls, [])
                if mode == 'ha': f.backend.ha.call_service.assert_not_called()

    def test_inconsistent_topology_does_not_authorize_a_write(self):
        for mode in ('sonos', 'ha'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                if mode == 'ha':
                    f.states[LEADER]['attributes']['group_members'] = [LEADER]
                else:
                    f.backend.groups = []
                with self.assertRaises(BackendError):
                    f.room.play_native_smapi(STREAM)
                self.assertEqual(f.calls, [])

    def test_group_growth_or_ha_reconnect_stops_before_the_next_mutation(self):
        for mode, change in (('sonos', 'group'), ('ha', 'group'), ('ha', 'reconnect')):
            with self.subTest(mode=mode, change=change), PlaybackTarget(mode) as f:
                def change_binding(action, response):
                    if action != ADD: return
                    if change == 'reconnect':
                        f.backend.ha.connection_generation += 1
                    elif mode == 'ha':
                        for state in f.states.values(): state['attributes']['group_members'].append('new')
                    else:
                        f.backend.groups[0][1].append('new')
                f.after = change_binding
                with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                self.assertEqual(f.writes, [ADD])
                self.assertEqual(f.speaker.rows, [*f.initial, 'requested'])

    def test_ha_member_edit_invalidates_the_physical_coordinators_queue_too(self):
        with PlaybackTarget('ha') as f:
            f.room.enqueue_native_smapi(SINGLE)
            self.assertEqual([call.args[0] for call in f.backend.content.queue_changed.call_args_list],
                             [MEMBER, LEADER])
            f.backend.changed.assert_called_once_with(LEADER)

    def test_regroup_between_stream_selection_and_play_never_redirects(self):
        for mode in ('sonos', 'ha'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                f.after = lambda action, response: f.ungroup() if action == SELECT else None
                with self.assertRaises(BackendError): f.room.play_native_smapi(STREAM)
                self.assertEqual(f.writes, [SELECT])

    def test_source_takeover_blocks_stream_play_without_fallback(self):
        for mode in ('sonos', 'ha'):
            for uri in ('', 'x-rincon-stream:' + MEMBER, 'x-sonosapi-stream:s1?sid=9&sn=4'):
                with self.subTest(mode=mode, uri=uri), PlaybackTarget(mode) as f:
                    def take_over(action, response):
                        if action == SELECT: f.speaker.current_uri = uri
                    f.after = take_over
                    candidates = (QueueItem('x-sonosapi-stream:s1?sid=9&sn=3', ''), QueueItem('other', ''))
                    with self.assertRaises(BackendError):
                        f.room.play_native_smapi(replace(STREAM, candidates=candidates))
                    self.assertEqual(f.writes, [SELECT])
                    self.assertIsNone(f.speaker.played)

    def test_stock_radio_aliases_and_alarm_chimes_still_play(self):
        for requested, reported in (
                ('http://radio/live', 'http://radio/live'),
                ('http://radio/live', 'x-rincon-mp3radio:http://radio/live'),
                ('https://radio/live?q=1', 'aac://radio/live?q=1'),
                ('https://radio/live', 'hls-radio://https://radio/live'),
                ('http://bridge/chime.wav', 'http://bridge/chime.wav')):
            with self.subTest(reported=reported), PlaybackTarget('sonos') as f:
                def normalize(action, response):
                    if action == SELECT: f.speaker.current_uri = reported
                f.after = normalize
                f.room.play_radio(requested)
                self.assertEqual(f.writes, [SELECT, 'Play'])
                self.assertEqual(f.speaker.played, reported)

    def test_line_in_takeover_during_selection_never_gets_seek_or_play(self):
        for mode in ('sonos', 'ha'):
            for step in (SELECT, 'Seek'):
                with self.subTest(mode=mode, step=step), PlaybackTarget(mode) as f:
                    def take_over(action, response):
                        if action == step: f.speaker.current_uri = 'x-rincon-stream:' + MEMBER
                    f.after = take_over
                    with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                    self.assertEqual(f.writes[-1], step)
                    self.assertEqual(f.speaker.rows, ['requested'])
                    self.assertIsNone(f.speaker.played)

    def test_existing_queue_selection_also_stops_on_line_in_takeover(self):
        with PlaybackTarget('sonos') as f:
            def take_over(action, response):
                if action == 'Seek': f.speaker.current_uri = 'x-rincon-stream:' + MEMBER
            f.after = take_over
            with self.assertRaises(BackendError): f.room.play_track(2)
            self.assertEqual(f.writes, ['Seek'])
            self.assertEqual(f.speaker.rows, f.initial)

    def test_regroup_stops_ordinary_direct_paths(self):
        node = SimpleNamespace(res='x-sonosapi-radio:station', ref='FV:1', res_md='metadata', container=False,
                               parent_id='FV:', title='Station', upnp_class='object.item.audioItem.audioBroadcast')
        for kind in ('radio', 'line-in', 'episode', 'station', 'queue selection', 'provider', 'library'):
            with self.subTest(kind=kind), PlaybackTarget('sonos') as f:
                f.backend.line_in_sources = lambda: [{'id': LEADER}]
                f.after = lambda action, response: f.ungroup() if action in (SELECT, 'Seek') else None
                actions = {'radio': lambda: f.room.play_radio('http://stream/live'),
                           'line-in': lambda: f.room.play_line_in(LEADER),
                           'episode': lambda: f.room.play_episode(node),
                           'station': lambda: f.room.play_item(node),
                           'queue selection': lambda: f.room.play_track(2),
                           'provider': lambda: f.room.play_provider(TRACK, 'music'),
                           'library': lambda: f.room.replace_queue('http://music/track', '')}
                with self.assertRaises(BackendError): actions[kind]()
                self.assertIn(f.writes[-1], (SELECT, 'Seek'))
                self.assertNotIn('Play', f.writes)

    def test_ha_ordinary_add_rechecks_route_after_queue_read(self):
        for change in ('group', 'endpoint', None):
            with self.subTest(change=change), PlaybackTarget('ha') as f:
                room = ha_backend.HARoom(f.backend, LEADER)
                room.require = Mock()
                f.states[LEADER]['attributes']['supported_features'] = ha_backend.PLAY_MEDIA | ha_backend.MEDIA_ENQUEUE
                def late_read():
                    if change == 'group': f.ungroup()
                    if change == 'endpoint': f.move(LEADER)
                    return 4 if f.backend.ha.call_service.called else 3
                room.queue_length = late_read
                if change:
                    with self.assertRaisesRegex(BackendError, 'coordinator changed'):
                        room.enqueue_provider(TRACK, 'music')
                    f.backend.ha.call_service.assert_not_called()
                else:
                    result = room.enqueue_provider(TRACK, 'music')
                    f.backend.ha.call_service.assert_called_once_with(
                        'media_player', 'play_media', LEADER,
                        {'media_content_id': TRACK, 'media_content_type': 'music', 'enqueue': 'add'})
                    self.assertEqual(result['NewQueueLength'], '4')


class PlayNowSelection(unittest.TestCase):
    """R40 sends a separate positional Seek immediately after the verified Add."""

    def stage(self, f, *, mirror=True):
        f.room.require = Mock()
        f.backend.changed = Mock()
        if f.mode == 'ha':
            f.backend.content = Content(f.backend.ha, binding=f.backend.binding)
            self.addCleanup(f.backend.content.close)
            f.states[MEMBER]['attributes']['queue_size'] = len(f.initial)
            def get_queue(domain, service, entity, **kwargs):
                self.assertEqual((domain, service, entity), ('sonos', 'get_queue', LEADER))
                rows = f.speaker.rows if mirror else f.initial
                return {entity: [{'media_content_id': uri, 'media_title': uri} for uri in rows]}
            f.backend.ha.call_service.side_effect = get_queue
        queue = ControllerQueue(f.room)
        receipt = f.room.enqueue_native_smapi(SINGLE, as_next=True)
        self.assertEqual(receipt['FirstTrackNumberEnqueued'], '3')
        queue.remember_add('controller', receipt)
        return queue

    def seek(self, queue, address='controller', target=3):
        return queue.dispatch(address, 'Seek', {'Unit': 'TRACK_NR', 'Target': str(target)})

    def test_play_now_survives_late_count_and_stale_ha_queue(self):
        for mirror in (True, False):
            for refresh in (False, True):
                with self.subTest(mirror=mirror, refresh=refresh), PlaybackTarget('ha') as f:
                    queue = self.stage(f, mirror=mirror)
                    # The state event and get_queue can catch up in either order.
                    f.states[MEMBER]['attributes']['queue_size'] = len(f.speaker.rows)
                    f.room.queue_version()
                    if refresh:
                        rows, total, revision = f.room.content.queue_page(MEMBER, 0, 1, fresh=True)
                        queue.remember('controller', rows, total, revision, f.room.queue_version())
                    self.seek(queue)
                    self.assertEqual(f.writes, [ADD, 'Seek'])
                    self.assertEqual(f.speaker.rows[f.speaker.position - 1], 'requested')
                    with self.assertRaises(BackendError): self.seek(queue)

    def test_only_the_adding_controller_can_use_the_new_position(self):
        for mode in ('ha', 'sonos'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                queue = self.stage(f)
                with self.assertRaises(BackendError): self.seek(queue, 'other')
                self.seek(queue)
                self.assertEqual(f.writes, [ADD, 'Seek'])
                self.assertEqual(f.speaker.position, 3)
                with self.assertRaises(BackendError): self.seek(queue)

    def test_play_now_refuses_changed_occurrence_or_target_even_with_a_matching_uri(self):
        for mode in ('ha', 'sonos'):
            for change in ('revision', 'swap', 'regroup', 'address', 'wrong-row'):
                with self.subTest(mode=mode, change=change), PlaybackTarget(mode) as f:
                    queue = self.stage(f)
                    if change == 'revision': f.speaker.update += 1
                    if change == 'swap': f.speaker.rows[2] = 'different'
                    if change == 'regroup': f.ungroup()
                    if change == 'address': f.move(MEMBER)
                    with self.assertRaises(BackendError):
                        self.seek(queue, target=2 if change == 'wrong-row' else 3)
                    self.assertEqual(f.writes, [ADD])

    def test_play_now_grant_still_expires(self):
        with PlaybackTarget('ha') as f:
            queue = self.stage(f)
            with patch('controller_queue.time') as clock:
                clock.monotonic.return_value = float('inf')
                with self.assertRaises(BackendError): self.seek(queue)
            self.assertEqual(f.writes, [ADD])

    def test_automatic_browse_cannot_retarget_play_now_but_explicit_queue_choice_can(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit), PlaybackTarget('ha') as f:
                queue = self.stage(f)
                f.speaker.rows[2] = 'replacement'
                f.speaker.update += 1
                f.room.queue_version()
                rows, total, revision = f.room.content.queue_page(MEMBER, 2, 1, fresh=True)
                queue.remember('controller', rows, total, revision, f.room.queue_version())
                if explicit:
                    f.speaker.current_uri = 'radio'
                    self.assertEqual(queue.check('controller', 'sonos', 3), 'v1|ok|')
                    self.seek(queue)
                    self.assertEqual(f.writes, [ADD, SELECT, 'Seek'])
                    self.assertEqual(f.speaker.rows[f.speaker.position - 1], 'replacement')
                else:
                    with self.assertRaises(BackendError): self.seek(queue)
                    self.assertEqual(f.writes, [ADD])

    def test_failed_ha_browse_does_not_lose_verified_sonos_insertion(self):
        with PlaybackTarget('ha') as f:
            queue = self.stage(f, mirror=False)
            queue.browse_result('controller', False)
            self.seek(queue)
            self.assertEqual(f.writes, [ADD, 'Seek'])
            self.assertEqual(f.speaker.position, 3)

    def test_reconnect_or_overlapping_ha_writer_cannot_reuse_a_receipt(self):
        with PlaybackTarget('ha') as f:
            queue = self.stage(f)
            with f.room.content.queue_write(LEADER), self.assertRaises(BackendError):
                self.seek(queue)
            self.assertEqual(f.writes, [ADD])
        with PlaybackTarget('ha') as f:
            queue = self.stage(f)
            f.backend.ha.connection_generation += 1
            with self.assertRaises(BackendError): self.seek(queue)
            self.assertEqual(f.writes, [ADD])


class HAQueueOwnership(unittest.TestCase):
    def test_unselected_leader_receives_provider_commands_and_member_departure_aborts_add(self):
        with PlaybackTarget('ha') as f:
            f.room.require = Mock()
            f.states[LEADER]['attributes']['supported_features'] = ha_backend.PLAY_MEDIA | ha_backend.MEDIA_ENQUEUE
            f.backend.room = lambda entity: ha_backend.HARoom(f.backend, entity)
            writes = []
            def service(domain, command, entity, data=None, **kwargs):
                self.assertEqual(entity, LEADER)
                if command == 'get_queue': return {entity: writes.copy()}
                self.assertEqual(command, 'play_media')
                writes.append(data['enqueue'])
            f.backend.ha.call_service.side_effect = service
            f.room.play_provider(TRACK, 'music')
            added = f.room.enqueue_provider(TRACK, 'music')
            self.assertEqual(writes, ['replace', 'add'])
            self.assertEqual(added['NewQueueLength'], '2')
            self.assertIn(LEADER, [call.args[0] for call in f.backend.content.queue_changed.call_args_list])
            def late_read(domain, command, entity, data=None, **kwargs):
                if command == 'get_queue':
                    f.states[MEMBER]['attributes']['group_members'] = [MEMBER]
                return service(domain, command, entity, data, **kwargs)
            f.backend.ha.call_service.side_effect = late_read
            with self.assertRaises(BackendError):
                f.room.enqueue_provider(TRACK, 'music')
            self.assertEqual(writes, ['replace', 'add'])

    def test_ha_removal_uses_conditional_speaker_write_and_rejects_intervening_edits(self):
        for change in ('none', 'before_browse', 'after_browse', 'regroup', 'reconnect', 'zero'):
            with self.subTest(change=change), PlaybackTarget('ha') as f:
                f.room.require = Mock()
                content = f.backend.content = Content(f.backend.ha, binding=f.backend.binding)
                self.addCleanup(content.close)
                f.backend.ha.call_service.return_value = {LEADER: [
                    {'media_content_id': uri, 'media_title': uri} for uri in f.initial]}
                _, _, revision = content.queue_page(MEMBER, 1, 1, fresh=True)
                def edit(action, args):
                    if change == 'after_browse' and action == REMOVE:
                        f.speaker.rows.insert(1, 'new:one')
                        f.speaker.update += 1
                        self.assertNotEqual(args['UpdateID'], f.speaker.update)
                        raise sonos_upnp.UPnPFault(action, 712)
                f.before = edit
                if change == 'before_browse': f.speaker.rows[1] = 'new:one'
                if change == 'regroup': f.ungroup()
                if change == 'reconnect': f.backend.ha.connection_generation += 1
                if change == 'zero': f.speaker.update = 0
                if change == 'none':
                    f.room.remove_track(2, revision)
                    self.assertEqual(f.writes, [REMOVE])
                    self.assertEqual(f.speaker.rows, ['old:one', 'old:three'])
                else:
                    with self.assertRaises(BackendError): f.room.remove_track(2, revision)
                    self.assertEqual(f.writes, [REMOVE] if change == 'after_browse' else [])
                    self.assertIn('new:one' if change in ('before_browse', 'after_browse') else 'old:two',
                                  f.speaker.rows)
                self.assertEqual(f.backend.ha.call_service.call_count, 1)

    def test_zero_or_invalid_revision_never_disables_native_remove_guard(self):
        with PlaybackTarget('sonos') as f:
            for revision in ('0', 0, '-1', '4294967296', '', 'invalid'):
                with self.subTest(revision=revision), self.assertRaises(BackendError):
                    f.room.remove_track(1, (LEADER, revision))
            self.assertEqual(f.writes, [])


class QueueStaging(unittest.TestCase):
    def test_conflict_during_expansion_or_between_children_stops_batch(self):
        for mode in ('sonos', 'ha'):
            for step in ('expansion', 'first child'):
                with self.subTest(mode=mode, step=step), PlaybackTarget(mode) as f:
                    def edit():
                        f.speaker.rows[1] = 'external'
                        f.speaker.update += 1
                    def expand():
                        if step == 'expansion': edit()
                        return ALBUM.expand_tracks()
                    def after(action, response):
                        if step == 'first child' and action == ADD: edit()
                    f.after = after
                    with self.assertRaises(BackendError):
                        f.room.play_native_smapi(replace(ALBUM, expand_tracks=expand))
                    expected = [] if step == 'expansion' else ['album', 'new:one']
                    self.assertEqual(f.speaker.adds, expected)
                    self.assertEqual(f.writes, [ADD] * len(expected))
                    self.assertEqual(f.speaker.rows[1], 'external')

    def test_invalid_late_encoding_is_rejected_before_any_track_write(self):
        invalid = QueueItem('invalid', None)
        with PlaybackTarget('sonos') as f:
            for plan in (SINGLE, STREAM):
                with self.assertRaises(BackendError):
                    f.room.play_native_smapi(replace(plan, candidates=(*plan.candidates, invalid)))
            self.assertEqual(f.writes, [])
            with self.assertRaises(BackendError):
                f.room.play_native_smapi(replace(ALBUM, expand_tracks=lambda: (QueueItem('first', ''), invalid)))
            self.assertEqual(f.speaker.adds, [])
            self.assertEqual(f.speaker.rows, f.initial)

    def test_failed_replacement_expansion_can_retry_without_stranded_rows(self):
        for mode in ('sonos', 'ha'):
            for failure in ('native', None):
                with self.subTest(mode=mode, failure=failure), PlaybackTarget(mode, failure) as f:
                    expand = Mock(side_effect=[ValueError('incomplete page'), ALBUM.expand_tracks()])
                    plan = replace(ALBUM, expand_tracks=expand)
                    with self.assertRaises(ValueError): f.room.play_native_smapi(plan)
                    self.assertEqual(f.writes, [])
                    self.assertEqual(f.speaker.rows, f.initial)
                    f.room.play_native_smapi(plan)
                    self.assertEqual(expand.call_count, 2)
                    self.assertEqual(f.speaker.adds.count('album'), 1)
                    self.assertEqual(f.speaker.rows, ['new:one', 'new:two'])
                    self.assertEqual(f.speaker.played, 'new:one')

    def test_malformed_empty_page_is_not_evidence_of_an_empty_queue(self):
        for result in ('broken', '<wrong/>', '<DIDL-Lite><unrecognized/></DIDL-Lite>'):
            with self.subTest(result=result), PlaybackTarget('sonos') as f:
                f.speaker.rows.clear()
                def invalidate(action, response):
                    if action == 'Browse': response['Result'] = result
                f.after = invalidate
                with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                self.assertEqual(f.writes, [])

    def test_same_length_replacements_never_authorize_a_delete(self):
        for mode in ('sonos', 'ha'):
            for plan, failure in ((SINGLE, None), (ALBUM, 'native'), (ALBUM, None)):
                for index in (0, -1):
                    with self.subTest(mode=mode, plan=plan.candidates[0].uri, failure=failure, index=index), \
                            PlaybackTarget(mode, failure) as f:
                        def edit(action, response):
                            if action == ADD and (plan is SINGLE or len(f.speaker.rows) == 5):
                                # Keep the reported revision too, to exercise the
                                # actual identity comparison independently.
                                f.speaker.rows[index] = 'external'
                        f.after = edit
                        with self.assertRaises(BackendError):
                            f.room.play_native_smapi(plan)
                        self.assertNotIn(REMOVE, f.writes)
                        self.assertNotIn('Play', f.writes)
                        self.assertIn('external', f.speaker.rows)

    def test_changed_revision_blocks_duplicate_occurrence_and_late_play(self):
        for mode in ('sonos', 'ha'):
            for step in (ADD, REMOVE, SELECT, 'Seek'):
                with self.subTest(mode=mode, step=step), PlaybackTarget(mode) as f:
                    f.speaker.rows = ['requested', 'requested']
                    def edit(action, response):
                        if action == step:
                            # A delete/reinsert of the identical URI is a new occurrence.
                            f.speaker.update += 2
                    f.after = edit
                    with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                    self.assertEqual(f.writes[-1], step)
                    self.assertNotIn('Play', f.writes)

    def test_inconsistent_or_incomplete_browse_never_authorizes_a_write(self):
        for key, value in (('TotalMatches', '4'), ('UpdateID', '20'), ('UpdateID', '-1'),
                           ('NumberReturned', '0'), ('Result', 'broken')):
            with self.subTest(field=key, value=value), PlaybackTarget('sonos') as f:
                def invalidate_page(action, response):
                    if action == 'Browse' and len(f.calls) == 2: response[key] = value
                f.after = invalidate_page
                with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                self.assertEqual(f.writes, [])

    def test_unreadable_staged_page_and_zero_revision_never_delete(self):
        for change in ('missing row', 'zero'):
            with self.subTest(change=change), PlaybackTarget('ha') as f:
                if change == 'zero': f.speaker.update = 0xffffffff
                def damage(action, response):
                    if action == ADD and change == 'zero': f.speaker.update = 0
                    if action == 'Browse' and f.speaker.adds and change == 'missing row':
                        response['Result'] = sonos_upnp.DIDL_OPEN + '<item/></DIDL-Lite>'
                f.after = damage
                with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                self.assertEqual(f.writes, [ADD])

    def test_roll_back_only_the_exact_occurrence_between_unchanged_neighbors(self):
        for mode in ('sonos', 'ha'):
            for index in (0, -1):
                with self.subTest(mode=mode, index=index), PlaybackTarget(mode, 'reject') as f:
                    def change_neighbor(action, args):
                        if action == ADD and args['EnqueuedURI'] == 'new:two':
                            f.speaker.rows[index] = 'external'
                    f.before = change_neighbor
                    with self.assertRaises(BackendError): f.room.enqueue_native_smapi(ALBUM, as_next=True)
                    self.assertNotIn(REMOVE, f.writes)
                    self.assertEqual(f.speaker.rows[index], 'external')
                    self.assertEqual(f.speaker.rows[2], 'new:one')

    def test_committed_prefix_removal_reply_pins_the_exact_replacement_revision(self):
        for actual in (78, 79):
            with self.subTest(actual=actual), PlaybackTarget('sonos') as f:
                def commit(action, response):
                    if action == REMOVE:
                        response['NewUpdateID'] = '78'
                        f.speaker.update = actual
                f.after = commit
                if actual == 78:
                    f.room.play_native_smapi(SINGLE)
                    self.assertEqual(f.speaker.played, 'requested')
                else:
                    with self.assertRaises(BackendError): f.room.play_native_smapi(SINGLE)
                    self.assertNotIn(SELECT, f.writes)

    def test_revision_check_is_conditional_on_the_speaker_too(self):
        with PlaybackTarget('sonos') as f:
            def race(action, args):
                if action == REMOVE:
                    f.speaker.rows.insert(0, 'external')
                    f.speaker.update += 1
                    self.assertNotEqual(args['UpdateID'], f.speaker.update)
                    raise sonos_upnp.UPnPFault(action, 800)
            f.before = race
            with self.assertRaises(BackendError): f.room.play_provider(TRACK, 'music')
            self.assertEqual(f.writes, [ADD, REMOVE])
            self.assertEqual(f.speaker.rows[:4], ['external', *f.initial])

    def test_queued_collection_receipt_preserves_order_and_wire_contract(self):
        for mode in ('sonos', 'ha'):
            for failure in ('native', None):
                with self.subTest(mode=mode, failure=failure), PlaybackTarget(mode, failure) as f:
                    result = f.room.enqueue_native_smapi(ALBUM, as_next=True)
                    self.assertEqual(result, {'FirstTrackNumberEnqueued': '3', 'NumTracksAdded': '2',
                                              'NewQueueLength': '5'})
                    self.assertEqual(result.queue_base, BASE)
                    self.assertEqual(result.queue_revision, str(f.speaker.update))
                    self.assertEqual(result.queue_rows, ('old:one', 'old:two', 'new:one', 'new:two', 'old:three'))
                    self.assertEqual(f.speaker.rows, list(result.queue_rows))

    def test_native_spotify_uri_normalization_preserves_track_identity(self):
        for same in (True, False):
            with self.subTest(same=same), PlaybackTarget('sonos') as f:
                def native(action, response):
                    if action == ADD:
                        raw = TRACK if same else TRACK.replace('A', 'B')
                        f.speaker.rows[-1] = 'x-sonos-spotify:' + raw.replace(':', '%3A') + '?sid=12&sn=3'
                f.after = native
                if same:
                    f.room.play_provider(TRACK, 'music')
                    self.assertEqual(f.speaker.rows, [f.speaker.played])
                else:
                    with self.assertRaises(BackendError): f.room.play_provider(TRACK, 'music')
                    self.assertEqual(f.writes, [ADD])

    def test_browse_caps_are_honored(self):
        with PlaybackTarget('sonos') as f:
            f.speaker.rows = ['long:%d' % i for i in range(121)]
            self.assertEqual(queue_page(BASE, 120, 1)[2][0][0], 'long:120')
            f.room.play_native_smapi(SINGLE)
            removal, = [args for action, args in f.calls if action == REMOVE]
            self.assertEqual(removal['NumberOfTracks'], 121)
            self.assertEqual(removal['UpdateID'], 18)
            self.assertEqual(f.speaker.rows, ['requested'])


class QueueAcknowledgements(unittest.TestCase):
    def test_only_explicit_encoding_rejections_retry_and_never_clear(self):
        for action in (ADD, SELECT):
            for code in (None, 701, 714, 800):
                with self.subTest(action=action, code=code), PlaybackTarget('sonos') as f:
                    def reject(name, args):
                        if name == action: raise sonos_upnp.UPnPFault(name, code)
                    f.before = reject
                    with self.assertRaises(BackendError):
                        if action == ADD: f.room.play_provider(TRACK, 'music')
                        else: f.room.play_native_smapi(STREAM)
                    self.assertEqual(f.writes, [action] * (2 if code in (714, 800) else 1))
                    self.assertEqual(f.speaker.rows, f.initial)

    def test_regroup_on_rejection_prevents_alternate_account_write(self):
        with PlaybackTarget('sonos') as f:
            def reject(action, args):
                if action == ADD:
                    f.ungroup()
                    raise sonos_upnp.UPnPFault(action, 714)
            f.before = reject
            with self.assertRaises(BackendError): f.room.share(TRACK)
            self.assertEqual(f.writes, [ADD])
            self.assertEqual(f.calls[-1][0], ADD)
            self.assertEqual(f.speaker.rows, f.initial)

    def test_revision_change_on_rejection_blocks_alternate_account_write(self):
        with PlaybackTarget('sonos') as f:
            def reject(action, args):
                if action == ADD:
                    f.speaker.update += 1
                    raise sonos_upnp.UPnPFault(action, 800)
            f.before = reject
            with self.assertRaises(BackendError): f.room.share(TRACK)
            self.assertEqual(f.writes, [ADD])
            self.assertEqual(f.speaker.rows, f.initial)

    def test_provider_preparation_cannot_redirect_a_write(self):
        with PlaybackTarget('sonos') as f:
            prepare = f.backend.playback_adapters.prepare
            def regroup(uri, kind):
                f.ungroup()
                return prepare(uri, kind)
            f.backend.playback_adapters.prepare = regroup
            with self.assertRaises(BackendError): f.room.play_provider(TRACK, 'music')
            self.assertEqual(f.calls, [])

    def test_revoked_write_authorization_is_not_a_lost_add_or_cleanup_permission(self):
        for mode in ('sonos', 'ha'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                def verify():
                    if 'new:one' in f.speaker.adds: raise BackendError('Authorization expired')
                with guard_writes(verify), self.assertRaisesRegex(BackendError, 'Authorization expired'):
                    f.room.play_native_smapi(ALBUM)
                self.assertEqual(f.speaker.adds, ['album', 'new:one'])
                self.assertEqual(f.writes, [ADD, ADD])
                self.assertEqual(f.speaker.rows, [*f.initial, 'new:one'])

    def test_inconsistent_positions_are_reconciled_against_the_speaker(self):
        for key, wrong in (('FirstTrackNumberEnqueued', '2'), ('NewQueueLength', '5')):
            with self.subTest(key=key), PlaybackTarget('sonos') as f:
                def contradict(action, response):
                    if action == ADD: response[key] = wrong
                f.after = contradict
                result = f.room.enqueue_provider(TRACK, 'music')
                self.assertEqual(f.writes, [ADD])
                self.assertEqual(result['FirstTrackNumberEnqueued'], '4')
                self.assertEqual(result['NewQueueLength'], '4')
                self.assertEqual(result.queue_rows, tuple(f.speaker.rows))

    def test_timeout_or_incomplete_ack_reconciles_one_committed_append(self):
        for failure in ('timeout', 'malformed'):
            for as_next in (False, True):
                with self.subTest(failure=failure, as_next=as_next), PlaybackTarget('sonos', failure) as f:
                    result = f.room.enqueue_provider(TRACK, 'music', as_next)
                    self.assertEqual(f.writes, [ADD])
                    self.assertEqual(result['FirstTrackNumberEnqueued'], '3' if as_next else '4')
                    self.assertEqual(result.queue_rows, tuple(f.speaker.rows))
                    self.assertEqual(result.queue_revision, '18')

    def test_unknown_replacement_does_not_clear_replay_or_start_music(self):
        with PlaybackTarget('sonos', 'timeout') as f:
            with self.assertRaises(BackendError): f.room.play_provider(TRACK, 'music')
            self.assertEqual(f.writes, [ADD])
            self.assertEqual(f.speaker.rows[:3], f.initial)
            self.assertEqual(f.calls[-1][0], 'Browse')

    def test_ambiguous_append_rejects_an_unrelated_row(self):
        with PlaybackTarget('sonos', 'malformed') as f:
            def unrelated(action, response):
                if action == ADD: f.speaker.rows[-1] = 'external'
            f.after = unrelated
            with self.assertRaises(BackendError): f.room.enqueue_provider(TRACK, 'music')
            self.assertEqual(f.writes, [ADD])
            self.assertEqual(f.speaker.rows, [*f.initial, 'external'])

    def test_play_fault_never_retries_stream_selection(self):
        for mode in ('ha', 'sonos'):
            with self.subTest(mode=mode), PlaybackTarget(mode) as f:
                def reject(action, args):
                    if action == 'Play': raise sonos_upnp.UPnPFault(action, 800)
                f.before = reject
                with self.assertRaises(BackendError): f.room.play_native_smapi(STREAM)
                self.assertEqual(f.writes, [SELECT, 'Play'])


class SoapAcknowledgements(unittest.TestCase):
    def test_only_complete_upnp_faults_are_encoding_rejections(self):
        doc = (b'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
               b'<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>714</errorCode>'
               b'</UPnPError></detail></s:Fault></s:Body></s:Envelope>')
        for data, expected in ((doc, 714), (doc[:-5], None), (b'<errorCode>714</errorCode>', None)):
            error = HTTPError(BASE, 500, 'Fault', {}, BytesIO(data))
            with self.subTest(data=data), patch('sonos_upnp.urllib.request.urlopen', side_effect=error):
                with self.assertRaises(sonos_upnp.UPnPFault) as caught:
                    sonos_upnp.soap(BASE, 'AVTransport', ADD)
                self.assertEqual(caught.exception.code, expected)

    def test_unrelated_success_response_cannot_authorize_play(self):
        with patch('sonos_upnp.urllib.request.urlopen', return_value=BytesIO(b'<unrelated/>')):
            with self.assertRaises(sonos_upnp.UPnPFault) as caught:
                sonos_upnp.soap(BASE, 'AVTransport', SELECT)
            self.assertIsNone(caught.exception.code)


class DiscoveryFailures(unittest.TestCase):
    def test_socket_errors_report_unavailable_and_close_the_socket(self):
        for step in ('socket', 'setsockopt', 'settimeout', 'sendto', 'recvfrom', 'close'):
            with self.subTest(step=step), patch.object(sonos_upnp.socket, 'socket') as create:
                sock = create.return_value
                failure = OSError(101, 'Network is unreachable')
                (create if step == 'socket' else getattr(sock, step)).side_effect = failure
                if step == 'close': sock.recvfrom.side_effect = sonos_upnp.socket.timeout()
                with self.assertRaisesRegex(sonos_upnp.UPnPFault, 'Discovery.*unreachable') as caught:
                    sonos_upnp.discover(timeout=0 if step == 'close' else 1)
                self.assertIs(caught.exception.__cause__, failure)
                if step != 'socket': sock.close.assert_called_once_with()

    def test_host_fallback_reports_discovery_failure(self):
        with patch.object(sonos_upnp, 'topology', side_effect=sonos_upnp.UPnPFault('GetZoneGroupState')), \
                patch.object(sonos_upnp.socket, 'socket', side_effect=OSError('No multicast route')):
            with self.assertRaisesRegex(sonos_upnp.UPnPFault, 'No multicast route'):
                sonos_upnp.household(['host'], discover_fallback=True)


if __name__ == '__main__':
    unittest.main()
