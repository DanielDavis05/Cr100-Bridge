"""Explicit, versioned controller UI events over native SystemProperties SOAP.

Only SetString(CR100_UIEvent) executes handlers. Result/capability reads never
dispatch an action. The protocol contains no Python names, scripts, or URLs.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import re
import os
import json
from pathlib import Path
import threading
import time
from urllib.parse import quote, unquote

EVENT_VARIABLE = 'CR100_UIEvent'
RESULT_PREFIX = 'CR100_UIResult:'
CAPABILITIES_VARIABLE = 'CR100_UICapabilities'
SESSION_VARIABLE = 'CR100_UISession'
ROOM_CAPABILITIES_VARIABLE = 'CR100_RoomCapabilities'
AUTOPLAY_VARIABLE = 'CR100_SpotifyAutoplay'
# Now Playing icon state for the addressed room: off, armed or active (R13 firmware).
AUTOPLAY_NOW_VARIABLE = 'CR100_SpotifyAutoplayNow'
QUEUE_SOURCE_VARIABLE = 'CR100_QueueSource'
MAX_WIRE_BYTES = 4096
MAX_PARAMS = 16
MAX_ACTION_LIST_BYTES = 1024
NAME = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,63}\Z')
REQUEST_ID = re.compile(r'[A-Za-z0-9_.:-]{1,64}\Z')


class UIEventError(ValueError):
    """An expected action failure whose message is safe for the controller."""
    def __init__(self, code, message):
        # Bound provider-supplied failures too: even a bad handler must produce
        # a retainable receipt after it may have changed a device.
        message = str(message).encode('utf-8', errors='replace')[:512].decode('utf-8', errors='ignore')
        super().__init__(message)
        self.code = code if isinstance(code, str) and NAME.fullmatch(code) else 'action_failed'


@dataclass(frozen=True)
class UIResult:
    message: str = 'Done'
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class UIContext:
    request_id: str
    action: str
    controller_id: str
    controller_ip: str
    room_udn: str
    player: object
    household: object
    generation: object = field(default_factory=object, repr=False)

    @property
    def state(self): return self.player.state

    @property
    def room(self): return self.state.backend


@dataclass
class _Receipt:
    fingerprint: tuple
    generation: object
    ready: threading.Event = field(default_factory=threading.Event)
    wire: str | None = None
    expires: float = 0

    def read(self):
        self.ready.wait()
        return self.wire


def _decode(value):
    if re.search(r'%(?![0-9a-fA-F]{2})', value):
        raise UIEventError('invalid_request', 'Invalid percent encoding')
    try:
        decoded = unquote(value, encoding='utf-8', errors='strict')
    except UnicodeError:
        raise UIEventError('invalid_request', 'Invalid UTF-8') from None
    if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        raise UIEventError('invalid_request', 'Control characters are not allowed')
    return decoded


def encode_params(params):
    if not isinstance(params, dict) or len(params) > MAX_PARAMS:
        raise UIEventError('invalid_result', 'Too many result values')
    parts = []
    for key, value in params.items():
        if not isinstance(key, str) or not NAME.fullmatch(key):
            raise UIEventError('invalid_result', 'Invalid result field')
        if isinstance(value, bool): value = 'true' if value else 'false'
        elif isinstance(value, int): value = str(value)
        if not isinstance(value, str) or len(value.encode('utf-8')) > 1024:
            raise UIEventError('invalid_result', 'Invalid result value')
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise UIEventError('invalid_result', 'Invalid result value')
        parts.append(quote(key, safe='') + '=' + quote(value, safe=''))
    return '&'.join(parts)


def decode_params(value):
    if not value: return {}
    parts = value.split('&')
    if len(parts) > MAX_PARAMS:
        raise UIEventError('invalid_request', 'Too many parameters')
    result = {}
    for part in parts:
        if part.count('=') != 1:
            raise UIEventError('invalid_request', 'Invalid parameter')
        key, val = map(_decode, part.split('=', 1))
        if not NAME.fullmatch(key) or key in result or len(val.encode('utf-8')) > 1024:
            raise UIEventError('invalid_request', 'Invalid or duplicate parameter')
        result[key] = val
    return result


def encode_request(request_id, action, room_udn='', params=None):
    """Reference encoder; SWF uses escape on these same five field values."""
    return '|'.join(quote(value, safe='') for value in
                    ('v1', request_id, action, room_udn, encode_params(params or {})))


def parse_request(wire):
    if not isinstance(wire, str) or len(wire.encode('utf-8')) > MAX_WIRE_BYTES:
        raise UIEventError('invalid_request', 'UI request is too large')
    parts = wire.split('|')
    if len(parts) != 5:
        raise UIEventError('invalid_request', 'Expected five UI request fields')
    version, request_id, action, room_udn, params = map(_decode, parts)
    if version != 'v1':
        raise UIEventError('unsupported_version', 'Unsupported UI event version')
    if not REQUEST_ID.fullmatch(request_id) or not NAME.fullmatch(action) or len(room_udn) > 128:
        raise UIEventError('invalid_request', 'Invalid request identity, action, or room')
    return request_id, action, room_udn, decode_params(params)


def response(request_id, ok, code, message, data=None):
    if not isinstance(message, str) or len(message.encode('utf-8')) > 512:
        raise UIEventError('invalid_result', 'Invalid result message')
    fields = ('v1', request_id, 'ok' if ok else 'error', code, message, encode_params(data or {}))
    wire = '|'.join(quote(value, safe='') for value in fields)
    if len(wire.encode('utf-8')) > MAX_WIRE_BYTES:
        raise UIEventError('invalid_result', 'UI result is too large')
    return wire


class UIEventGateway:
    """Named handlers and a bounded retry/result cache, shared by all players."""
    def __init__(self, household, *, capacity=256, ttl=600, clock=time.monotonic,
                 require_controller=False):
        if not 1 <= capacity <= 4096 or not 1 <= ttl <= 3600:
            raise ValueError('Invalid UI receipt bounds')
        self.household, self.capacity, self.ttl, self.clock = household, capacity, ttl, clock
        self.require_controller = require_controller
        self.handlers, self.receipts = {}, OrderedDict()
        self._inflight, self._mutation_tails = {}, {}
        self.autoplay_config_path = None
        self.lock = threading.RLock()
        self.register('bridge.ping', self._ping, scope='bridge', mutates=False)
        self.register('bridge.info', self._info, scope='bridge', mutates=False)
        self.register('bridge.status', self._status, scope='bridge', mutates=False)
        self.register('radio.setting.apply', self._radio_setting_apply)
        self.register('queue.repeat.set', self._set_repeat)
        self.register('alarm.stop', self._stop_alarm)
        for name in ('queue.clear', 'queue.remove', 'queue.move'):
            self.register(name, self._edit_queue)

    def register(self, name, handler, *, scope='room', mutates=True):
        if not isinstance(name, str) or not NAME.fullmatch(name) or not callable(handler):
            raise ValueError('Invalid UI event handler')
        if scope not in ('room', 'bridge') or not isinstance(mutates, bool):
            raise ValueError('Invalid UI event handler policy')
        with self.lock:
            if name in self.handlers: raise ValueError('Duplicate UI event action: ' + name)
            if len(','.join([*self.handlers, name]).encode('ascii')) > MAX_ACTION_LIST_BYTES:
                raise ValueError('UI event action registry is full')
            self.handlers[name] = (handler, scope, mutates)

    def register_provider(self, provider):
        factory = getattr(provider, 'ui_event_handlers', None)
        if not callable(factory): return
        handlers = factory()
        if not isinstance(handlers, dict): raise ValueError('UI event handlers must be a mapping')
        for name, spec in handlers.items():
            if isinstance(spec, dict): self.register(name, **spec)
            else: self.register(name, spec)

    @staticmethod
    def _no_params(params):
        if params: raise UIEventError('invalid_parameters', 'This action takes no parameters')

    def _ping(self, context, params):
        self._no_params(params)
        return UIResult('Bridge connected', {'version': '1'})

    def _info(self, context, params):
        self._no_params(params)
        build = self.household.build
        data = {'build': str(build.get('version') or build.get('display') or 'dev')[:128],
                'revision': str(build.get('software') or build.get('sw') or '')[:128],
                'room': context.player.config.room[:128],
                'actions': ','.join(sorted(self.handlers))}
        # The deployed native UI displays only the result message, and its
        # percent decoder accepts printable ASCII. Keep full metadata in data
        # while making the original controller's small dialog useful too.
        def display(value, limit):
            return ''.join(char if 32 <= ord(char) <= 126 else '?' for char in value)[:limit]
        version = display(data['build'], 64)
        revision = display(data['revision'], 32)
        room = display(data['room'], 64)
        message = 'CR100 Bridge. Build: ' + version
        if revision: message += ' (' + revision + ')'
        message += '. Room: ' + room + '.'
        return UIResult(message, data)

    def _status(self, context, params):
        self._no_params(params)
        room = context.room
        backend = getattr(room, 'backend', None)
        name = str(getattr(backend, 'name', 'simulated' if room is None else 'unknown'))
        available = bool(getattr(room, 'available', False)) if room is not None else False
        provider_for = getattr(room, 'native_settings_provider', None)
        provider = provider_for() if callable(provider_for) else None
        caps = sorted(provider.capabilities(room.key)) if provider is not None else []
        radio = getattr(self.household, 'radio_service', None) is not None
        safe_name = ''.join(c if 32 <= ord(c) <= 126 else '?' for c in name)[:32]
        message = ('Backend: ' + safe_name + '. Room: ' + ('available' if available else 'unavailable')
                   + '. Speaker settings: ' + ('supported' if caps else 'unavailable')
                   + '. Radio: ' + ('enabled' if radio else 'disabled') + '.')
        return UIResult(message, {'backend': name[:32], 'available': available,
                                  'speaker_settings': bool(caps), 'radio': radio})

    def _radio_setting_apply(self, context, params):
        if set(params) != {'token'} or not params['token']:
            raise UIEventError('invalid_parameters', 'Choose an explicit Radio setting')
        service = self.household.radio_service
        if service is None:
            raise UIEventError('unavailable', 'Radio is not enabled')
        from native_radio import canonical_id
        from radio_catalog import _decoded
        identity = canonical_id(params['token'])
        expected = None
        if identity.startswith('settings-apply:'):
            try:
                expected = _decoded(identity[len('settings-apply:'):])
                if set(expected) != {'name', 'value'} or not isinstance(expected['name'], str):
                    raise ValueError('Invalid Radio setting')
            except (ValueError, TypeError, KeyError):
                raise UIEventError('invalid_parameters', 'Invalid Radio setting token') from None
        elif identity not in ('settings-action:refresh', 'settings-action:clear_cache',
                              'settings-action:clear_history', 'settings-action:clear_searches',
                              'settings-action:reset'):
            raise UIEventError('invalid_parameters', 'Choose an explicit Radio setting action')
        try:
            handled = service.native_action('SystemProperties', 'SetString',
                {'VariableName': 'CR100_RadioAction', 'StringValue': params['token']}, context.state)
        except ValueError:
            raise UIEventError('invalid_parameters', 'Radio setting could not be applied') from None
        if handled is None:
            raise UIEventError('unavailable', 'Radio setting action is unavailable')
        snapshot = service.store.snapshot()
        data = {'revision': snapshot['revision']}
        if expected is not None:
            name = expected['name']
            if name not in snapshot['settings'] or snapshot['settings'][name] != expected['value']:
                raise UIEventError('readback_failed', 'Radio setting readback did not confirm the requested value')
            data.update(setting=name, value=snapshot['settings'][name])
        return UIResult('Radio setting applied', data)

    def _identity(self, address):
        identity = self.household.controller_resolver(address) if address is not None else None
        if identity: return str(identity)
        if self.require_controller or address is None:
            raise UIEventError('unknown_controller', 'Controller identity is unavailable')
        # Standalone emulator/tests without pairing have only their source IP.
        return 'ip:' + address

    def _prune(self):
        now = self.clock()
        for key in list(self.receipts):
            if self.receipts[key].expires <= now: self.receipts.pop(key)
        while len(self.receipts) > self.capacity: self.receipts.popitem(last=False)

    def _mutation_target(self, scope, context):
        # Radio settings use a room's native route, but their store and
        # readback are shared across the household.
        if scope == 'bridge' or context.action == 'radio.setting.apply': return None
        udn = context.player.config.udn
        return getattr(self.household, 'coordinator', {}).get(udn, udn)

    def dispatch(self, wire, player, address):
        request_id, action, room_udn, params = parse_request(wire)
        identity = self._identity(address)
        context = UIContext(request_id, action, identity, address, room_udn or player.config.udn,
                            player, self.household)
        key = (identity, request_id)
        fingerprint = (action, room_udn, tuple(sorted(params.items())), player.config.udn)
        # Active reservations are never evicted by TTL or unrelated results.
        # Only a retry of this exact request waits for its original receipt.
        with self.lock:
            self._prune()
            previous = self._inflight.get(key) or self.receipts.get(key)
            if previous:
                if previous.fingerprint != fingerprint:
                    raise UIEventError('request_conflict', 'Request ID was already used for another action')
            else:
                handler, scope, mutates = self.handlers.get(action, (None, None, False))
                # Chain mutations in reservation order per coordinator, with a
                # separate chain for household settings. Reads skip both.
                target = self._mutation_target(scope, context) if mutates else None
                receipt = self._inflight[key] = _Receipt(fingerprint, context.generation)
                predecessor = self._mutation_tails.get(target) if mutates else None
                if mutates:
                    self._mutation_tails[target] = receipt.ready
        if previous: return previous.read()

        result = None
        try:
            if predecessor: predecessor.wait()
            if handler is None:
                raise UIEventError('unsupported_action', 'This UI action is not supported')
            if room_udn and room_udn != player.config.udn:
                raise UIEventError('room_mismatch', 'UI action room does not match the selected player')
            if scope == 'room' and player.state.informational:
                raise UIEventError('unsupported_room', 'Choose a playback room for this action')
            if mutates and target != self._mutation_target(scope, context):
                raise UIEventError('room_changed', 'This room changed groups. Select it again.')
            value = handler(context, params)
            if value is None: value = UIResult()
            if isinstance(value, dict): value = UIResult(data=value)
            if not isinstance(value, UIResult):
                raise UIEventError('invalid_result', 'UI action returned an invalid result')
            result = response(request_id, True, 'done', value.message, value.data)
        except UIEventError as error:
            result = response(request_id, False, error.code, str(error))
        except Exception as error:
            self.household.log({'event': 'ui-event-failed', 'action': action,
                                'error_type': type(error).__name__})
        finally:
            with self.lock:
                # A fast async worker may already have published its final
                # result. Never overwrite that with the handler's pending flag.
                receipt.wire = receipt.wire or result or response(
                    request_id, False, 'action_failed', 'The action could not be completed')
                receipt.expires = self.clock() + self.ttl
                self.receipts[key] = self._inflight.pop(key)
                self._prune()
                if mutates and self._mutation_tails[target] is receipt.ready:
                    del self._mutation_tails[target]
                receipt.ready.set()
        return receipt.wire

    def _repeat_target(self, player):
        if player.state.informational or player.state.backend is None:
            return None, None
        udn = self.household.coordinator.get(player.config.udn, player.config.udn)
        room = self.household.by_udn[udn].state.backend
        if room is None or not room.available:
            return None, None
        for source in (self.household.radio_playback, self.household.cast_playback):
            if source and source.session(udn):
                return None, None
        for policy in self.autoplay_policies():
            reader = getattr(policy, 'finite_repeat', None)
            if reader and reader(room) is not None:
                return room, policy
        if room.binding.is_sonos:
            avt = getattr(room, 'avt', None)
            if avt is not None:
                if not room.playing_queue(avt): return None, None
            elif not room.attributes.get('queue_position') or (room.attributes.get('media_content_id') or '').startswith('x-sonos-vli:'):
                return None, None
        elif not getattr(room, 'playing_bridge', lambda: None)():
            return None, None
        return (room, None) if room.supports('repeat') else (None, None)

    def repeat_now(self, player):
        room, policy = self._repeat_target(player)
        if room is None: return 'unavailable'
        return policy.finite_repeat(room) if policy else room.shuffle_repeat()[1]

    def _active_alarm(self, udn):
        from alarms import AlarmError
        service = getattr(self.household, 'alarms', None)
        if service is None: return None
        try:
            runs = [run for run in service.active(udn, controls=True)
                    if run['status'] in ('playing', 'snoozed', 'uncertain')]
        except AlarmError:
            return None
        return runs[-1] if runs else None

    def _edit_queue(self, context, params):
        from backends import BackendError
        keys = {'queue.clear': set(), 'queue.remove': {'row'}, 'queue.move': {'row', 'before'}}[context.action]
        if (set(params) != keys | {'ticket'} or not re.fullmatch('[0-9a-f]{24}', params['ticket'])
                or any(not re.fullmatch('[1-9][0-9]{0,9}', params[k]) or int(params[k]) > 0xffffffff
                       for k in keys)):
            raise UIEventError('invalid_parameters', 'Review the queue before editing it.')
        try:
            source = context.state.confirm_queue_edit(context.controller_ip, context.controller_id, **params)
        except BackendError as error:
            raise UIEventError('queue_changed', 'Could not confirm the edit. Check the queue.') from error
        if context.action == 'queue.remove': return UIResult('Song removed.')
        if context.action == 'queue.move': return UIResult('Song moved.')
        return UIResult('Added songs cleared.' if source == 'spotify' else 'Queue cleared.')

    def _stop_alarm(self, context, params):
        # Stop Alarm is distinct from a transport Pause. After snoozing,
        # the renderer may already have released the native alarm or the
        # user may have started something else. Never pause that new source.
        from alarms import AlarmError
        if set(params) != {'run'} or not re.fullmatch(r'[0-9a-f]{32}', params['run']):
            raise UIEventError('invalid_parameters', 'Choose a running alarm.')
        current = self._active_alarm(context.room_udn)
        if not current or current['id'] != params['run']:
            raise UIEventError('alarm_changed', 'Alarm changed. Check the clock.')
        try:
            if self.household.alarms.stop(context.room_udn, run_id=current['id']):
                return UIResult('Alarm stopped.')
        except AlarmError:
            pass
        raise UIEventError('alarm_changed', 'Could not confirm that the alarm stopped.')

    def _set_repeat(self, context, params):
        from backends import BackendError
        if set(params) != {'repeat'} or params['repeat'] not in ('one', 'off', 'all'):
            raise UIEventError('invalid_parameters', 'Choose a repeat mode')
        room, policy = self._repeat_target(context.player)
        if room is None or (policy and params['repeat'] == 'all'):
            raise UIEventError('unsupported_room', 'Repeat is unavailable for this source')
        desired = params['repeat']
        try:
            if policy:
                if policy.finite_repeat(room, desired) != desired:
                    raise BackendError('Playback changed. Reopen Play Mode.')
            else:
                room.set_play_mode(room.shuffle_repeat()[0], desired)
        except BackendError as error:
            raise UIEventError('play_mode_failed', str(error)) from None
        room.backend.changed(room.key)
        return UIResult({'one': 'Repeat Track', 'all': 'Repeat Queue', 'off': 'Repeat off'}[desired])

    def autoplay_preference(self):
        """The saved household Spotify Autoplay setting: on, off or unavailable."""
        if self.autoplay_config_path is None: return 'unavailable'
        from music_service_registry import provider_settings
        try:
            config = json.loads(Path(self.autoplay_config_path).read_text())
            settings = provider_settings(config, 'spotify')
            if settings and settings.get('enabled', True) is True:
                return 'on' if settings.get('autoplay', False) is True else 'off'
        except (OSError, ValueError, TypeError):
            pass
        return 'unavailable'

    def autoplay_policies(self):
        service = getattr(self.household, 'music_service', None)
        services = getattr(service, 'services', None)
        if services is None: services = [service] if service is not None else []
        return [policy for policy in (getattr(s, 'playback_policy', None) for s in services)
                if callable(getattr(policy, 'status', None))]

    def autoplay_now(self, player):
        """Now Playing Autoplay icon state for one virtual player: off, armed or active.

        armed: Spotify is playing (or paused) and Autoplay will continue after it.
        active: the current track was started by Autoplay. Read-only; never
        changes playback, configuration or receipts.
        """
        state = getattr(player, 'state', None)
        room = getattr(state, 'backend', None)
        if room is None or getattr(state, 'informational', False) or self.autoplay_preference() != 'on':
            return 'off'
        try:
            own = getattr(room, 'spotify_autoplay_status', None)
            if callable(own):                      # bridge-owned queue (non-Sonos speakers)
                status = own()
                if status in ('armed', 'active'): return status
            for policy in self.autoplay_policies():
                status = policy.status(room)
                if status in ('armed', 'active'): return status
        except Exception:
            pass
        return 'off'

    def native_action(self, player, service, action, args, address):
        if service != 'SystemProperties': return None
        variable = args.get('VariableName', '')
        if variable == 'CR100_UIActiveAlarm':
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Alarm status is read-only')
            self._identity(address)
            run = self._active_alarm(player.config.udn)
            value = 'v1|%s|%s|' % (run['id'], run['status']) if run else 'v1|idle|'
            return {'StringValue': value}
        if variable == 'CR100_UILineInPreset':
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Line-In status is read-only')
            self._identity(address)
            room = player.state.backend
            settings = room.settings_values() if room else {}
            keys = ('LeftLineInLevel', 'RightLineInLevel', 'Icon', 'AudioInputName')
            # setIntSetting echoes the argument even after a failed SOAP
            # operation. Use the provider's confirmed, healthy readback.
            if not all(k in settings for k in keys): return {'StringValue': 'v1|unavailable|'}
            return {'StringValue': 'v1|' + '|'.join(str(settings[k]) for k in keys)}
        if variable in ('CR100_UIQueueInfo', 'CR100_UIReplaceQueue', 'CR100_UIGroupTargets', 'CR100_UIClearQueue') or \
                variable.startswith(('CR100_UIQueueCheck:', 'CR100_UIEditQueue:')):
            from backends import BackendError
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Controller status is read-only')
            identity = self._identity(address)
            state = player.state
            try:
                if variable == 'CR100_UIGroupTargets':
                    targets = self.household.group_targets(player.config.udn, address)
                    value = 'v1|' + ''.join(udn + '|' for udn in targets)
                elif variable == 'CR100_UIClearQueue':
                    value = state.controller_queue.prepare_edit(address, identity, state.queue_source())
                elif variable.startswith('CR100_UIEditQueue:'):
                    value = state.controller_queue.prepare_edit(address, identity, state.queue_source(),
                                                                variable.split(':', 1)[1])
                elif variable == 'CR100_UIQueueInfo':
                    value = state.controller_queue.flags(address, state.queue_source())
                elif variable.startswith('CR100_UIQueueCheck:'):
                    value = state.controller_queue.check(address, state.queue_source(), variable.split(':', 1)[1])
                else:
                    value = '' if state.queue_source() == 'spotify' else state.controller_queue.reserve(
                        address, self.household.controller_resolver(address))
            except BackendError:
                value = 'v1|unavailable|'
            return {'StringValue': value}
        if variable.startswith('CR100_DevicesFeedback:'):
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Device feedback status is read-only')
            identity = self._identity(address)
            request_id = variable.split(':', 1)[1]
            if not REQUEST_ID.fullmatch(request_id):
                raise UIEventError('invalid_request', 'Invalid feedback request ID')
            devices = getattr(self.household, 'smart_devices', None)
            return {'StringValue': devices.feedback_for(identity, request_id) if devices else 'deferred'}
        if variable in ('CR100_DevicesAvailable', 'CR100_DevicesAvailable:climate', 'CR100_DevicesFeedback'):
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Device status is read-only')
            self._identity(address)
            devices = getattr(self.household, 'smart_devices', None)
            if variable.startswith('CR100_DevicesAvailable'):
                climate = variable == 'CR100_DevicesAvailable:climate'
                value = '1' if devices and devices.available(climate=climate, address=address) and not player.state.informational else '0'
            else:
                value = devices.feedback(player, address) if devices else 'deferred'
            return {'StringValue': value}
        if variable in (ROOM_CAPABILITIES_VARIABLE, AUTOPLAY_VARIABLE, AUTOPLAY_NOW_VARIABLE, QUEUE_SOURCE_VARIABLE,
                        'CR100_UIRepeat', 'CR100_UIPlaybackIcon'):
            if action != 'GetString':
                raise UIEventError('invalid_request', 'Controller settings status is read-only')
            self._identity(address)
            if variable in ('CR100_UIRepeat', 'CR100_UIPlaybackIcon'):
                repeat = self.repeat_now(player)
                if variable == 'CR100_UIRepeat' or repeat == 'one':
                    return {'StringValue': repeat}
                return {'StringValue': self.autoplay_now(player)}
            if variable == AUTOPLAY_VARIABLE:
                return {'StringValue': self.autoplay_preference()}
            if variable == AUTOPLAY_NOW_VARIABLE:
                return {'StringValue': self.autoplay_now(player)}
            if variable == QUEUE_SOURCE_VARIABLE:
                return {'StringValue': player.state.queue_source()}
            # Native hardware personas are compatibility identities, not proof
            # of capabilities. Read the verified provider for this exact room.
            room = player.state.backend
            provider_for = getattr(room, 'native_settings_provider', None)
            provider = provider_for() if callable(provider_for) else None
            caps = set(provider.capabilities(room.key)) if provider is not None else set()
            allowed = {'bass', 'treble', 'loudness', 'led', 'output_fixed',
                       'line_in_settings', 'line_in_level', 'crossfade', 'playlist_alarm'}
            values = sorted(caps & allowed)
            if 'channel_volume' in caps:
                values.append('balance')
            return {'StringValue': 'v1|' + ''.join(value + '|' for value in sorted(values))}
        if variable == EVENT_VARIABLE:
            if action != 'SetString':
                raise UIEventError('invalid_request', 'UI events require an explicit SetString')
            self.dispatch(args.get('StringValue', ''), player, address)
            return {}
        if variable == CAPABILITIES_VARIABLE:
            if action != 'GetString':
                raise UIEventError('invalid_request', 'UI capabilities are read-only')
            data = {'actions': ','.join(sorted(self.handlers))}
            if getattr(self.household, 'smart_devices', None): data['features'] = 'devices.v1,devices.climate.v1'
            return {'StringValue': response('', True, 'capabilities', 'UI events v1', data)}
        if variable == SESSION_VARIABLE:
            if action != 'GetString':
                raise UIEventError('invalid_request', 'UI session identifiers are read-only')
            self._identity(address)
            # A fresh movie must not reuse a timer/VM-RandomNumber-derived ID
            # while the bridge still retains its earlier mutation receipts.
            # This is uniqueness, not a replacement authentication mechanism.
            return {'StringValue': os.urandom(12).hex()}
        if variable.startswith(RESULT_PREFIX):
            if action != 'GetString':
                raise UIEventError('invalid_request', 'UI results are read-only')
            request_id = variable[len(RESULT_PREFIX):]
            if not REQUEST_ID.fullmatch(request_id):
                raise UIEventError('invalid_request', 'Invalid result request ID')
            identity = self._identity(address)
            with self.lock:
                self._prune()
                key = (identity, request_id)
                receipt = self._inflight.get(key) or self.receipts.get(key)
            result = receipt.read() if receipt else response(request_id, False, 'not_found',
                                                            'No retained result for this request')
            return {'StringValue': result}
        return None

    def complete(self, context, result=None, error=None):
        """Complete only this invocation, even if its request ID is reused."""
        with self.lock:
            self._prune()
            key = (context.controller_id, context.request_id)
            receipt = self._inflight.get(key) or self.receipts.get(key)
            if receipt is None or receipt.generation is not context.generation: return
            if error is not None:
                wire = response(context.request_id, False, error.code, str(error))
            else:
                result = result or UIResult()
                wire = response(context.request_id, True, 'done', result.message, result.data)
            receipt.wire = wire
            receipt.generation = None


def register_spotify_autoplay(gateway, config_path):
    """Save the shared preference without restarting players or issuing transport."""
    if config_path is None: return
    gateway.autoplay_config_path = config_path
    from bridge_config import update_config_file
    from music_service_registry import provider_settings
    def apply(context, params):
        if set(params) != {'desired'} or params['desired'] not in ('true', 'false'):
            raise UIEventError('invalid_parameters', 'Autoplay requires desired=true or desired=false')
        desired = params['desired'] == 'true'
        def change(config):
            settings = provider_settings(config, 'spotify')
            if not settings or settings.get('enabled', True) is not True:
                raise UIEventError('unavailable', 'Spotify is not enabled')
            settings['autoplay'] = desired
        update_config_file(config_path, change)
        return UIResult('Autoplay ' + ('On' if desired else 'Off') + '. Current track keeps playing.',
                        {'desired': desired, 'scope': 'household', 'saved': True})
    gateway.register('spotify.autoplay.set', apply, scope='bridge')
