"""Read-only device browsing and guarded, queued absolute HA actions.

The catalogue is pure; this owner supplies issued views, event coalescing and
the only explicit device-write path. HA event callbacks only enqueue work.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import secrets
import threading
import time
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

from content import ContentSource, Node, PAGE_LIMIT
from ha_client import HARequestUncertain
from smart_devices import (CLIMATE_TARGETS, ONE_SHOT, UNAVAILABLE, VIEW_TOKEN_BYTES,
                           ClimateTargetSpec, SmartCatalogue, area_container, room_container)
from ui_events import UIEventError, UIResult

EXTERNAL_INTERVAL = 2.0
CONFIRM_TIMEOUT = 3.0
MAX_VIEWS = 512
MAX_PENDING = 64
ACTION_TIMEOUT = 10.0
CLIMATE_ACTION_TIMEOUT = 25.0
UNCERTAIN_LIMIT = 30.0
CLIMATE_UNCERTAIN_LIMIT = 60.0
CLIMATE_ECHO_LIMIT = 60.0  # bound an acknowledged edit if HA never reports a new target
# A controller turning a level slider sends a value every second or so, and
# the light keeps changing for a while after each one. Every list publish makes
# the controller run a blocking Browse, so while a level gesture is in progress
# the target's list changes are held and published once when it goes quiet.
LEVEL_HOLD = 1.5        # seconds after the latest level action (received, started or finished);
                        # a level call still in flight holds its targets throughout
LEVEL_CHANGE_QUIET = 1.0  # seconds after the target's latest state change
LEVEL_HOLD_MAX = 8.0    # never hold a list update longer than this after a gesture's first action


@dataclass
class View:
    key: tuple
    udn: str
    address: str | None
    container: str
    rooms: tuple
    rows: tuple
    signature: tuple
    token: str = ''
    painted: tuple = ()


@dataclass
class Job:
    context: object
    params: dict
    targets: tuple
    feedback: str
    started: float
    held: tuple = ()
    power: tuple = ()
    setpoints: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SetpointEdit:
    value: int
    view: str
    generation: int
    started: float


@dataclass
class AcknowledgedSetpoint:
    spec: ClimateTargetSpec
    generation: int
    history: tuple
    until: float

    def reconcile(self, reported):
        # The first entry is the last HA reading. Keep it until HA moves
        # forward, even for a quick reversal such as 68 -> 69 -> 68.
        if reported not in self.history: return None
        self.history = self.history[self.history.index(reported):]
        return self.history[-1] if len(self.history) > 1 else None


class SmartDeviceService:
    def __init__(self, household, hub, config=None, *, clock=time.monotonic):
        self.household, self.hub, self.client = household, hub, hub.client
        self.config, self.clock = config or {}, clock
        self.enabled = self.config.get('smart_devices', True) is True
        self.condition = threading.Condition(threading.RLock())
        self.views, self.tokens = OrderedDict(), {}
        self.updates, self.last_publish, self.trailing = {}, {}, {}
        self.pending, self.confirmations = [], []
        self.feedback_modes = OrderedDict()
        self.state_versions = {}
        self.controller_climate = {}
        # (expanded targets, HA result acknowledgement, connection generation, deadline)
        self.uncertain = []
        self.snapshot, self.snapshot_revision = hub.snapshot(), hub.revision
        self.changed_entities, self.refresh_all = set(), True
        self.own_until = {}
        self.level_holds, self.deferred = {}, {}
        # Show power presses at once, so another press during a transition
        # reverses the last request even if the light hasn't settled yet.
        self.power_targets = {}
        self.acknowledged_setpoints = {}
        self.changing_modes = {}
        self.notify_batch = None
        self.closed, self.revision = False, 0
        self.catalogue = SmartCatalogue(self.snapshot, dict(self.client.states), config=self.config)
        self.connected = self.client.connected.is_set()
        self._state_listener = self.state_changed
        self._hub_listener = self.hub_changed
        self.client.listeners.append(self._state_listener)
        self.hub.listeners.append(self._hub_listener)
        self.content = ContentSource()
        for action in ('power', 'level', 'activate', 'climate.mode', 'climate.setpoint', 'climate.fan'):
            household.ui_events.register('devices.' + action, self.action, scope='room', mutates=True)
        self.thread = threading.Thread(target=self.run, name='smart-devices', daemon=True)
        self.thread.start()

    def _climate_for(self, address):
        return bool(self.controller_climate.get(address, False))

    def available(self, *, climate=True, address=None):
        if address is not None:
            with self.condition:
                if self.controller_climate.get(address) != bool(climate):
                    self.controller_climate[address] = bool(climate)
                    self.refresh_all = True
                    self.condition.notify()
        return self.enabled and self.client.connected.is_set() and self.catalogue.has_entities(climate=climate)

    def _rooms(self, udn, address):
        # The bridge's topology, rather than controller-supplied members, is
        # authoritative. Refresh its cached backend membership before issuing or
        # checking a view, including the final check immediately before a call.
        self.household.sync_groups()
        entries = self.config.get('rooms') or []
        import backends
        configured = {backends.room_ref(entry): entry for entry in entries if backends.room_ref(entry)}
        rooms = []
        for player in self.household.members(udn, address):
            room = player.state.backend
            ref = room.ref if room else None
            entry = configured.get(ref, {})
            identity = room.backend.identity(room.key) if room else None
            spec = {'backend': ref[0] if ref else '', 'key': ref[1] if ref else player.config.udn,
                    'name': player.config.room, 'identity': identity or {}}
            if 'devices_area' in entry: spec['devices_area'] = entry['devices_area']
            spec['area_id'] = self.catalogue.resolve_area(spec)
            rooms.append(spec)
        return tuple(sorted(rooms, key=lambda room: (room['name'].casefold(), room['key'])))

    @staticmethod
    def _room_signature(rooms):
        return tuple((r['backend'], r['key'], r['name'], r.get('area_id')) for r in rooms)

    def _token(self, view):
        # The native CR100 caches only 100 bytes of upnp:class. An HVAC
        # selector with all seven modes uses 84, including its final dot.
        # The map already binds each opaque ID to room, client and structure.
        # Allocate a fresh ID on every structural change and never accept a
        # truncated ID as a prefix of one that was actually issued.
        while True:
            token = secrets.token_hex(VIEW_TOKEN_BYTES)
            if token != view.token and token not in self.tokens: return token

    def _visible(self, rows):
        if not self.enabled or not self.client.connected.is_set(): return ('disconnected',)
        return tuple((r.row_id, r.title, r.upnp_class, r.folder) for r in rows)

    def _view(self, state, container):
        address = getattr(state.http_source, 'address', None)
        climate = self._climate_for(address)
        rooms = self._rooms(state.config.udn, address)
        key = (state.config.udn, address, self._room_signature(rooms), container)
        view = self.views.get(key)
        try: rows = tuple(self.catalogue.rows(container, rooms, climate=climate))
        except KeyError:
            if self.enabled and self.client.connected.is_set(): raise
            rows = ()
        signature = self.catalogue.structural_signature(rows)
        if view is None:
            view = View(key, state.config.udn, address, container, rooms, rows, signature)
            view.token, view.painted = self._token(view), self._visible(rows)
            self.views[key] = view
            self.tokens[view.token] = view
            while len(self.views) > MAX_VIEWS:
                _, old = self.views.popitem(last=False)
                self.tokens.pop(old.token, None)
        else:
            self._replace_view(view, rows, signature)
            self.views.move_to_end(key)
        return view

    def _replace_view(self, view, rows, signature):
        structural = signature != view.signature
        if structural:
            self.tokens.pop(view.token, None)
            view.token = self._token(view)
            self.tokens[view.token] = view
        visible = self._visible(rows)
        changed = structural or visible != view.painted
        view.rows, view.signature, view.painted = rows, signature, visible
        return changed, structural

    @property
    def entity_index(self):
        return self.catalogue.watched_entities

    def state_changed(self, entity_id, state):
        if entity_id not in self.entity_index: return
        with self.condition:
            self.state_versions[entity_id] = self.state_versions.get(entity_id, 0) + 1
            self.changed_entities.add(entity_id)
            self.condition.notify()

    def hub_changed(self):
        with self.condition:
            self.refresh_all = True
            self.condition.notify()

    def _requested_states(self, states, now):
        """HA states with each pending power request shown as its requested state."""
        for entity, target in list(self.power_targets.items()):
            state = states.get(entity)
            actual = state.get('state') if isinstance(state, dict) else None
            if actual is None or actual in UNAVAILABLE or not target['jobs'] and (
                    actual == ('on' if target['on'] else 'off') or now >= target['until']):
                del self.power_targets[entity]
                continue
            if actual != ('on' if target['on'] else 'off'):
                states[entity] = dict(state, state='on' if target['on'] else 'off')
        return states

    def _remember_setpoints(self, entity, values, generation):
        """Only successful range writes can supply the next edit's other limit."""
        if 'low' not in values or generation != self.client.connection_generation: return
        entity_id = entity['entity_id']
        until = self.clock() + CLIMATE_ECHO_LIMIT
        for target, value in values.items():
            before = entity['setpoints'][target]
            key = (entity_id, target)
            prior = self.acknowledged_setpoints.get(key)
            if before == value:
                if prior: prior.until = until  # both limits were acknowledged again
                continue
            history = prior.history if prior else (before,)
            # Bound intermediate echoes without losing the original reading.
            if len(history) > MAX_PENDING: history = history[:1] + history[2:]
            self.acknowledged_setpoints[key] = AcknowledgedSetpoint(
                entity['target_spec'], generation, history + (value,), until)
        self.changed_entities.add(entity_id)

    def _reconcile_setpoints(self, previous, now):
        for entity_id, (old_mode, generation, until) in list(self.changing_modes.items()):
            entity = self.catalogue.entities.get(entity_id)
            if (not self.connected or generation != self.client.connection_generation or now >= until
                    or not entity or not entity['available'] or entity['hvac_mode'] != old_mode):
                del self.changing_modes[entity_id]
        # HA may report sensor changes, the old pair, or an intermediate write
        # before the newest one. A matching limit confirms it, and a different
        # new limit supersedes it. Never change the client's actual HA snapshot.
        changed = set()
        for key, edit in list(self.acknowledged_setpoints.items()):
            entity_id, field = key
            entity = self.catalogue.entities.get(entity_id)
            if (self.connected and edit.generation == self.client.connection_generation
                    and now < edit.until and entity and entity['available'] and edit.spec == entity['target_spec']):
                value = edit.reconcile(entity['setpoints'][field])
                if value is not None:
                    entity['setpoints'][field] = value
                    if previous.entities.get(entity_id, {}).get('setpoints', {}).get(field) != value:
                        changed.add(entity_id)
                    continue
            del self.acknowledged_setpoints[key]
        return changed

    def _held(self, entity, now):
        hold = self.level_holds.get(entity)
        if not hold or now - hold['first'] >= LEVEL_HOLD_MAX: return False
        if hold.get('busy'): return True
        return now < max(hold['action'] + LEVEL_HOLD, hold['change'] + LEVEL_CHANGE_QUIET if hold['change'] else 0)

    def _hold_level(self, entities, busy=None):
        now = self.clock()
        for entity in entities:
            hold = self.level_holds.get(entity)
            if hold is None or now - hold['first'] >= LEVEL_HOLD_MAX or not self._held(entity, now):
                hold = self.level_holds[entity] = {'first': now, 'action': now, 'change': 0}
            hold['action'] = now
            if busy is not None: hold['busy'] = busy

    def _refresh(self):
        previous = self.catalogue
        now = self.clock()
        states = self._requested_states(dict(self.client.states), now)
        # A mixed callback batch can include our action and an unrelated
        # external update. Only a changed entity still owned by our action can
        # bypass the cap, and only in a view that actually depends on it.
        own_changes = {entity for entity, due in self.own_until.items()
                       if due >= now and previous.states.get(entity) != states.get(entity)}
        for entity, hold in self.level_holds.items():
            if previous.states.get(entity) != states.get(entity): hold['change'] = now
        connected = self.client.connected.is_set()
        availability = connected != self.connected
        self.connected = connected
        # The catalogue only reads the registries, so copy them again only
        # when the hub has published a new revision.
        with self.hub.lock:
            if self.hub.revision != self.snapshot_revision:
                self.snapshot, self.snapshot_revision = self.hub.snapshot(), self.hub.revision
        self.catalogue = SmartCatalogue(self.snapshot, states, previous=previous, config=self.config)
        # A successful range edit may change the displayed pair before the
        # raw HA snapshot changes. Publish it like any other local action.
        own_changes.update(self._reconcile_setpoints(previous, now))
        for key, view in list(self.views.items()):
            rooms = self._rooms(view.udn, view.address)
            climate = self._climate_for(view.address)
            if self._room_signature(rooms) != self._room_signature(view.rooms):
                # Membership changes revoke every issued context, even when a
                # particular area's row set happens to stay identical.
                self.tokens.pop(view.token, None)
                self.views.pop(key, None)
                self._publish(view.udn, view.container, bypass=True)
                continue
            try: rows = tuple(self.catalogue.rows(view.container, rooms, climate=climate))
            except KeyError: rows = ()
            row_availability = tuple((r.row_id, r.available) for r in rows) != \
                tuple((r.row_id, r.available) for r in view.rows)
            old_rows = view.rows
            changed, structural = self._replace_view(view, rows, self.catalogue.structural_signature(rows))
            if changed and self.level_holds and not (structural or availability or row_availability):
                held = {entity for catalogue, candidates in ((previous, old_rows), (self.catalogue, rows))
                        for row in candidates for entity in self._expanded_targets(row, row.targets, catalogue)
                        if entity in self.level_holds and self._held(entity, now)}
                if held:
                    self.deferred.setdefault((view.udn, view.container), set()).update(held)
                    continue
            if changed:
                own = bool(own_changes) and any(
                    own_changes.intersection(self._expanded_targets(row, row.targets, catalogue))
                    for catalogue, candidates in ((previous, old_rows), (self.catalogue, rows))
                    for row in candidates)
                self._publish(view.udn, view.container,
                              bypass=own or availability or row_availability or structural)
        self.revision += 1

    def _publish(self, udn, container, *, bypass=False):
        key, now = (udn, container), self.clock()
        if not bypass and now - self.last_publish.get(key, -EXTERNAL_INTERVAL) < EXTERNAL_INTERVAL:
            self.trailing[key] = self.last_publish[key] + EXTERNAL_INTERVAL
            return
        self.trailing.pop(key, None)
        self.last_publish[key] = now
        self.updates[key] = self.updates.get(key, 1) + 1
        if self.notify_batch is not None: self.notify_batch.add(udn)
        else: self._notify(udn)

    def _notify(self, udn):
        player = self.household.by_udn.get(udn)
        if player: player.publish_changed('ContentDirectory')

    @contextmanager
    def _batched(self):
        # The controller answers nearly every ContentDirectory NOTIFY with its
        # own blocking Browse round, so one pass that bumps several containers
        # of a room (Devices, its room and group folders) sends a single NOTIFY
        # carrying all of their new ContainerUpdateIDs.
        if self.notify_batch is not None:
            yield
            return
        self.notify_batch = set()
        try: yield
        finally:
            batch, self.notify_batch = self.notify_batch, None
            for udn in sorted(batch): self._notify(udn)

    def event_ids(self, udn):
        with self.condition:
            return ','.join('%s,%d' % (container, version) for (room, container), version
                            in sorted(self.updates.items()) if room == udn)

    def browse(self, state, args):
        with self.condition:
            with self._batched(): self._refresh()
            object_id = args['ObjectID']
            flag = args.get('BrowseFlag', 'BrowseDirectChildren')
            address = getattr(state.http_source, 'address', None)
            climate = self._climate_for(address)
            if flag == 'BrowseMetadata' and not object_id.startswith('SD:'):
                candidates = [v for v in reversed(self.views.values()) if v.udn == state.config.udn
                              and v.address == address
                              and any(r.row_id == object_id for r in v.rows)]
                if not candidates: raise self.household.zp.UPnPError(701, 'No such device row')
                view = candidates[0]
                rows = tuple(r for r in view.rows if r.row_id == object_id)
            else:
                if self.enabled and self.client.connected.is_set() \
                        and object_id not in self.catalogue.containers(self._rooms(state.config.udn,
                            address), climate=climate):
                    # Synthetic All Lights ids are leaves and may be requested
                    # as metadata just like the raw entity ids.
                    candidates = [v for v in reversed(self.views.values()) if v.udn == state.config.udn
                                  and v.address == address
                                  and any(r.row_id == object_id for r in v.rows)]
                    if flag != 'BrowseMetadata' or not candidates:
                        raise self.household.zp.UPnPError(701, 'No such device container')
                    view = candidates[0]
                    rows = tuple(r for r in view.rows if r.row_id == object_id)
                else:
                    view = self._view(state, object_id)
                    rows = view.rows
                    if flag == 'BrowseMetadata':
                        title, parent = self._container_metadata(view)
                        node = Node(object_id, parent, title, None, None, True,
                                    'object.container.sdView.' + view.token, playable=False, child_count=len(rows))
                        return self._response(state, view, [node], 1)
            if not self.enabled or not self.client.connected.is_set():
                nodes = [Node('SD:unavailable', view.container, 'Home Assistant unavailable', None,
                              None, False, 'object.item.sdUnavailable.inert.none.' + view.token, playable=False)]
            else:
                nodes = [Node(r.row_id, view.container, r.title, None, None, r.folder,
                              ('object.container.sdView' if r.folder else r.upnp_class) + '.' + view.token,
                              playable=False) for r in rows]
            total = len(nodes)
            if flag != 'BrowseMetadata':
                try: start, count = int(args.get('StartingIndex') or 0), int(args.get('RequestedCount') or 0)
                except ValueError: raise self.household.zp.UPnPError(402, 'Invalid page') from None
                if start < 0 or count < 0: raise self.household.zp.UPnPError(402, 'Invalid page')
                nodes = nodes[start:start + min(count or PAGE_LIMIT, PAGE_LIMIT)]
            return self._response(state, view, nodes, total)

    def _response(self, state, view, nodes, total):
        # Also carry the token on an empty DIDL response. Actionable rows repeat
        # it in their cached class, the native firmware's readable transport.
        didl = self.content.didl(nodes, state.config.udn).replace('>', ' r:sdView="' + view.token + '">', 1)
        return {'Result': didl, 'NumberReturned': str(len(nodes)),
                'TotalMatches': str(total), 'UpdateID': str(self.updates.get((view.udn, view.container), 1))}

    def _container_metadata(self, view):
        for parent in reversed(self.views.values()):
            if parent.udn != view.udn or parent.address != view.address: continue
            row = next((r for r in parent.rows if (r.folder or r.level_kind == 'climate') and r.row_id == view.container), None)
            if row: return row.name, parent.container
        container = view.container
        if container == 'SD:': return 'Devices', '0'
        if container == 'SD:other': return 'Other Rooms', 'SD:'
        if container.startswith('SD:r:'):
            room = next((r for r in view.rooms if room_container(r) == container), {})
            return room.get('name', 'Room'), 'SD:'
        if container.startswith('SD:floor:'):
            floor = self.catalogue.floors.get(unquote(container[len('SD:floor:'):]), {})
            return floor.get('name') or 'No Floor', 'SD:other'
        if container.startswith('SD:a:'):
            area_id, _, kind = container[len('SD:a:'):].partition(':')
            area_id = unquote(area_id)
            if kind: return ('Scenes' if kind == 'scenes' else 'Individual Lights'), area_container(area_id)
            return self.catalogue.areas.get(area_id, {}).get('name') or area_id, 'SD:other'
        if container.startswith('SD:t:'):
            entity_id = container[len('SD:t:'):]
            entity = self.catalogue.entities.get(entity_id, {})
            area_id = entity.get('area_id')
            return entity.get('name') or entity_id, area_container(area_id) if area_id else 'SD:'
        return 'Devices', '0'

    def handles_metadata(self, object_id):
        if object_id not in self.entity_index: return False
        with self.condition:
            return any(any(row.row_id == object_id for row in view.rows) for view in self.views.values())

    def _subscriptions(self, player, address):
        now = self.clock()
        with player.state.lock:
            return [sid for sid, sub in player.state.subscriptions.items()
                    if sub['service'] == 'AVTransport' and sub['expires'] > now
                    and (sub.get('source') or urlsplit(sub.get('callback', '')).hostname) == address]

    def feedback(self, player, address):
        return 'notify' if self._subscriptions(player, address) else 'deferred'

    def feedback_for(self, controller_id, request_id):
        with self.condition:
            hit = self.feedback_modes.get((controller_id, request_id))
            return hit[1] if hit and hit[0] > self.clock() else 'deferred'

    def _error_feedback(self, context, feedback, error):
        if feedback != 'notify': return
        sids = self._subscriptions(context.player, context.controller_ip)
        if not sids: return  # Retained failure remains available to deferred clients.
        # Overrides never alter the room's global AVTransport state. Actual
        # serialization/delivery finishes before its ordered OK reset begins.
        def body(status, message):
            event = ET.Element('Event', {'xmlns': 'urn:schemas-upnp-org:metadata-1-0/AVT/'})
            instance = ET.SubElement(event, 'InstanceID', {'val': '0'})
            ET.SubElement(instance, 'TransportStatus', {'val': status})
            ET.SubElement(instance, 'TransportErrorDescription', {'val': message})
            outer = ET.Element('e:propertyset', {'xmlns:e': 'urn:schemas-upnp-org:event-1-0'})
            ET.SubElement(ET.SubElement(outer, 'e:property'), 'LastChange').text = ET.tostring(event, encoding='unicode')
            return ET.tostring(outer, encoding='utf-8')
        context.player.notify(sids[-1], body('ERROR_DEVICES', str(error)))
        context.player.notify(sids[-1], body('OK', ''))

    @staticmethod
    def _timeout_for(action):
        return CLIMATE_ACTION_TIMEOUT if action.startswith('devices.climate.') else ACTION_TIMEOUT

    @staticmethod
    def _uncertain_limit_for(action):
        return CLIMATE_UNCERTAIN_LIMIT if action.startswith('devices.climate.') else UNCERTAIN_LIMIT

    @staticmethod
    def _parse_tenths(value):
        if not isinstance(value, str) or not value.isascii() or not value:
            return None
        digits = value[1:] if value.startswith('-') else value
        if not digits.isdigit() or len(digits) > 5:
            return None
        return int(value)

    def _current_setpoints(self, job, spec):
        # A merged field keeps its own view and budget, even when the latest
        # gesture was issued under a fresh token or by another controller.
        now = self.clock()
        return {field: edit for field, edit in job.setpoints.items()
                if field in spec.fields and edit.view in self.tokens
                and edit.generation == self.client.connection_generation
                and now - edit.started < CLIMATE_ACTION_TIMEOUT}

    def _validate(self, context, params):
        if self.closed or not self.enabled or not self.client.connected.is_set():
            raise UIEventError('unavailable', 'Home Assistant unavailable')
        with self._batched(): self._refresh()
        view = self.tokens.get(params.get('view'))
        if view is None or view.udn != context.room_udn or view.address != context.controller_ip:
            raise UIEventError('list_changed', 'List changed. Select again.')
        rooms = self._rooms(context.room_udn, context.controller_ip)
        if self._room_signature(rooms) != self._room_signature(view.rooms):
            raise UIEventError('list_changed', 'List changed. Select again.')
        action = context.action[len('devices.'):]
        required_map = {
            'power': {'desired'},
            'level': {'value'},
            'activate': set(),
            'climate.mode': {'mode'},
            'climate.fan': {'fan'},
            'climate.setpoint': {'target', 'value'},
        }
        if action not in required_map:
            raise UIEventError('unsupported_action', 'Unsupported device action')
        allowed = {'view', 'id', 'feedback'} | required_map[action]
        if set(params) - {'feedback'} != allowed - {'feedback'} or params.get('feedback', 'auto') not in ('auto', 'notify', 'deferred'):
            raise UIEventError('invalid_parameters', 'Invalid device action')
        row = next((row for row in view.rows if row.row_id == params.get('id')), None)
        if row is None or row.folder:
            raise UIEventError('list_changed', 'List changed. Select again.')
        if not row.available: raise UIEventError('unavailable', 'Device unavailable')
        if action == 'power':
            if row.domain in ONE_SHOT or row.domain == 'climate' or params['desired'] not in ('on', 'off'):
                raise UIEventError('unsupported_action', 'Device cannot switch power')
        elif action == 'level':
            value = params['value']
            if row.domain == 'climate' or not row.level_kind or not value.isascii() or not value.isdigit() or len(value) > 3 or not 0 <= int(value) <= 100:
                raise UIEventError('unsupported_action', 'Device has no level control')
        elif action == 'activate':
            if row.domain == 'climate' and row.level_kind == 'activate':
                entity = self.catalogue.entities.get(row.targets[0])
                if (not entity or view.container != 'SD:t:%s:fan' % row.targets[0] or
                        len(row.structure) != 1 or row.structure[0] not in entity.get('fan_modes', ())):
                    raise UIEventError('list_changed', 'Fan choices changed. Select again.')
            elif row.domain not in ONE_SHOT:
                raise UIEventError('unsupported_action', 'Device cannot be started')
        elif action == 'climate.mode':
            if row.domain != 'climate' or row.level_kind not in ('hvacMode', 'climate'):
                raise UIEventError('unsupported_action', 'Device cannot change mode')
            entity = self.catalogue.entities.get(row.targets[0]) if row.targets else None
            if not entity or params['mode'] not in entity.get('hvac_modes', ()):
                raise UIEventError('unsupported_action', 'Unsupported climate mode')
        elif action == 'climate.fan':
            if row.domain != 'climate' or row.level_kind != 'fanMode':
                raise UIEventError('unsupported_action', 'Device has no fan mode')
            entity = self.catalogue.entities.get(row.targets[0]) if row.targets else None
            if not entity or params['fan'] not in entity.get('fan_modes', ()):
                raise UIEventError('unsupported_action', 'Unsupported fan mode')
        elif action == 'climate.setpoint':
            if row.domain != 'climate':
                raise UIEventError('unsupported_action', 'Device has no setpoint control')
            if self._parse_tenths(params['value']) is None or params['target'] not in CLIMATE_TARGETS:
                raise UIEventError('unsupported_action', 'Invalid setpoint value')
            entity = self.catalogue.entities.get(row.targets[0]) if row.targets else None
            if (row.level_kind != 'setpoint' or not entity
                    or params['target'] not in entity['target_spec'].fields
                    or row.row_id != f'SD:t:{entity["entity_id"]}:{params["target"]}'):
                raise UIEventError('list_changed', 'List changed. Select again.')
            if entity['entity_id'] in self.changing_modes:
                raise UIEventError('busy', 'Thermostat mode is changing. Try again.')
        # An unanswered call blocks its targets only while its answer can still
        # arrive: until HA answers, the connection is replaced, or a time limit.
        now, generation = self.clock(), self.client.connection_generation
        self.uncertain = [entry for entry in self.uncertain
                          if not entry[1].is_set() and entry[2] == generation and entry[3] > now]
        affected = self._expanded_targets(row, row.targets)
        if any(affected.intersection(entry[0]) for entry in self.uncertain):
            raise UIEventError('busy', 'Device busy. Try again.')
        return row

    def _expanded_targets(self, row, targets, catalogue=None):
        catalogue = catalogue or self.catalogue
        affected, remaining = set(targets), list(row.member_closure or row.members)
        while remaining:
            member = remaining.pop()
            if member in affected: continue
            affected.add(member)
            remaining.extend(catalogue.member_graph.get(member, ()))
        return affected

    def action(self, context, params):
        started = self.clock()
        # Mode is bridge-owned and frozen before validation, including rejected
        # actions. The firmware queries this small flag after SetString, then
        # reads UIResult only when the frozen mode says deferred.
        feedback = 'deferred' if params.get('feedback') == 'deferred' else self.feedback(context.player, context.controller_ip)
        with self.condition:
            now = self.clock()
            for key, (expiry, _) in list(self.feedback_modes.items()):
                if expiry <= now: self.feedback_modes.pop(key, None)
            self.feedback_modes[(context.controller_id, context.request_id)] = (now + 600, feedback)
            while len(self.feedback_modes) > 256: self.feedback_modes.popitem(last=False)
        try:
            with self.condition:
                row = self._validate(context, params)
                if len(self.pending) >= MAX_PENDING:
                    raise UIEventError('busy', 'Device busy. Try again.')
                if context.action == 'devices.level': self._hold_level(self._expanded_targets(row, row.targets))
                job = Job(context, dict(params), tuple(row.targets), feedback, started)
                superseded = []
                if context.action == 'devices.climate.setpoint':
                    spec = self.catalogue.entities[job.targets[0]]['target_spec']
                    for old in self.pending:
                        if old.context.action == 'devices.climate.setpoint' and old.targets == job.targets:
                            job.setpoints.update(self._current_setpoints(old, spec))
                            old.targets = ()
                            superseded.append(old)
                    for old in superseded: self.pending.remove(old)
                    # The last gesture is applied last, including a second edit
                    # of a limit already in the ordered mapping.
                    job.setpoints.pop(params['target'], None)
                    job.setpoints[params['target']] = SetpointEdit(
                        int(params['value']), params['view'], self.client.connection_generation, started)
                elif context.action == 'devices.climate.mode':
                    for old in self.pending:
                        if old.context.action in ('devices.climate.mode', 'devices.climate.setpoint') and old.targets == job.targets:
                            old.targets = ()
                            superseded.append(old)
                    for old in superseded: self.pending.remove(old)
                elif context.action == 'devices.climate.fan':
                    for old in self.pending:
                        if old.context.action == 'devices.climate.fan' and old.targets == job.targets:
                            old.targets = ()
                            superseded.append(old)
                    for old in superseded: self.pending.remove(old)
                elif context.action != 'devices.activate':
                    for old in self.pending:
                        if old.context.action == 'devices.activate': continue
                        old.targets = tuple(target for target in old.targets if target not in job.targets)
                        if not old.targets: superseded.append(old)
                    for old in superseded: self.pending.remove(old)
                self.pending.append(job)
                affected = self._expanded_targets(row, row.targets)
                if context.action == 'devices.power':
                    job.power = tuple(sorted(affected))
                    until = self.clock() + ACTION_TIMEOUT + CONFIRM_TIMEOUT
                    for entity in job.power:
                        target = self.power_targets.setdefault(entity, {'jobs': 0})
                        target.update(on=params['desired'] == 'on', until=until, jobs=target['jobs'] + 1)
                        self.own_until[entity] = until
                    # The service loop publishes the requested state as its next
                    # step. Not here: work inside SetString (or a thread holding
                    # this lock) can push the reply past the controller's ~2 s
                    # deadline ("Device action unavailable.").
                    self.changed_entities.update(job.power)
                elif context.action == 'devices.level':
                    # A level action sets its own state; drop an earlier power request's display.
                    for entity in affected:
                        if entity in self.power_targets and not self.power_targets[entity]['jobs']:
                            del self.power_targets[entity]
                self.condition.notify()
            for old in superseded: self._finish(old, outcome='superseded')
            return UIResult('', {'pending': True})
        except UIEventError as error:
            # Rejections are also caller-scoped and have a retained error result.
            threading.Thread(target=self._error_feedback, args=(context, feedback, error), daemon=True).start()
            self._log(context, 'rejected', started, params.get('id', ''))
            raise

    def _log(self, context, outcome, started, row_id=''):
        self.household.log({'event': 'smart-device-action', 'action': context.action,
                            'room': context.room_udn, 'row_id': row_id,
                            'outcome': outcome, 'duration_ms': round((self.clock() - started) * 1000)})

    def _finish(self, job, error=None, outcome='ok'):
        if job.held:
            with self.condition:
                for entity in job.held:
                    if entity in self.level_holds: self.level_holds[entity]['busy'] = False
        if job.power:
            with self.condition:
                for entity in job.power:
                    target = self.power_targets.get(entity)
                    if target is None: continue
                    target['jobs'] = max(0, target['jobs'] - 1)
                    if error: del self.power_targets[entity]
                    elif not target['jobs']: target['until'] = min(target['until'], self.clock() + CONFIRM_TIMEOUT + 1)
                self.changed_entities.update(job.power)
                self.condition.notify()
        # Scenes and scripts start a task. A fan option is a setting and
        # reflects its result in the refreshed list like other thermostat rows.
        started = job.context.action == 'devices.activate' and not job.params.get('id', '').startswith('SD:t:')
        self.household.ui_events.complete(job.context, UIResult('Started' if started else '',
                                                               {'pending': False}), error)
        self.household.log({'event': 'smart-device-action', 'action': job.context.action,
                            'room': job.context.room_udn, 'row_id': job.params.get('id', ''),
                            'outcome': 'error' if error else outcome,
                            'duration_ms': round((self.clock() - job.started) * 1000)})
        if error:
            with self.condition: self._affected(job.targets)
            self._error_feedback(job.context, job.feedback, error)

    def _execute(self, job):
        row = None
        try:
            with self.condition:
                row = self._validate(job.context, job.params)
                budget = self._timeout_for(job.context.action)
                remaining_budget = budget - (self.clock() - job.started)
                if remaining_budget <= 0:
                    raise UIEventError('busy', 'Device busy. Try again.')
                # Another queued intent may have replaced only overlapping
                # members. The surviving subset still belongs to this issued row.
                targets = tuple(t for t in row.targets if t in job.targets)
                versions = tuple(self.state_versions.get(t, 0) for t in targets)
                affected = self._expanded_targets(row, targets)
                for target in affected: self.own_until[target] = self.clock() + budget + CONFIRM_TIMEOUT
                if job.context.action == 'devices.level':
                    job.held = tuple(affected)
                    self._hold_level(affected, busy=True)
                climate_entity = self.catalogue.entities.get(targets[0]) if targets and row.domain == 'climate' else None
                generation = self.client.connection_generation
                if job.context.action == 'devices.climate.setpoint' and targets:
                    spec = climate_entity['target_spec']
                    edits = self._current_setpoints(job, spec)
                    if job.params['target'] not in edits:
                        raise UIEventError('list_changed', 'List changed. Select again.')
                    observed = self.catalogue.states[targets[0]]
            if not targets: return self._finish(job, outcome='superseded')
            action = job.context.action[len('devices.'):]
            data = {}
            if action == 'power': service = 'turn_' + job.params['desired']
            elif action == 'activate' and row.domain == 'climate':
                # The view and exact option were checked again at dispatch.
                service, data = 'set_fan_mode', {'fan_mode': row.structure[0]}
            elif action == 'activate': service = 'turn_on'
            elif action == 'climate.mode':
                service, data = 'set_hvac_mode', {'hvac_mode': job.params['mode']}
            elif action == 'climate.fan':
                service, data = 'set_fan_mode', {'fan_mode': job.params['fan']}
            elif action == 'climate.setpoint':
                service = 'set_temperature'
                values = spec.resolve(climate_entity['setpoints'], {k: edit.value for k, edit in edits.items()})
                data = {CLIMATE_TARGETS[k]: v / 10 if v % 10 else v // 10 for k, v in values.items()}
                if (generation != self.client.connection_generation or not self.client.connected.is_set()
                        or self.client.states.get(targets[0]) != observed):
                    raise UIEventError('list_changed', 'List changed. Select again.')
            elif row.domain == 'fan': service, data = 'set_percentage', {'percentage': int(job.params['value'])}
            elif int(job.params['value']) == 0: service = 'turn_off'
            else: service, data = 'turn_on', {'brightness_pct': int(job.params['value'])}
            # This single worker is the only sender: overlapping group/member
            # targets can never have concurrent calls, across controllers too.
            self.client.call_service(row.domain, service, list(targets), data, timeout=remaining_budget)
            with self.condition:
                for target in affected: self.own_until[target] = self.clock() + CONFIRM_TIMEOUT
                if job.context.action == 'devices.level': self._hold_level(affected, busy=False)
                if action == 'climate.setpoint':
                    self._remember_setpoints(climate_entity, values, generation)
                elif action == 'climate.mode' and generation == self.client.connection_generation:
                    # An accepted mode command can precede its state event.
                    # Never resolve another edit against the previous mode.
                    self.changing_modes.pop(targets[0], None)
                    if job.params['mode'] != climate_entity['hvac_mode']:
                        self.changing_modes[targets[0]] = (
                            climate_entity['hvac_mode'], generation, self.clock() + CLIMATE_ECHO_LIMIT)
                        for limit in ('low', 'high'):
                            self.acknowledged_setpoints.pop((targets[0], limit), None)
                        self.changed_entities.add(targets[0])
                if all(self.state_versions.get(t, 0) == version for t, version in zip(targets, versions)):
                    self.confirmations.append((self.clock() + CONFIRM_TIMEOUT, targets, versions))
                    if action == 'climate.setpoint' and 'single' in values:
                        self._affected(targets)
                self.condition.notify()
            self._finish(job)
        except UIEventError as error:
            self._finish(job, error)
        except HARequestUncertain as error:
            with self.condition:
                limit = self._uncertain_limit_for(job.context.action)
                self.uncertain.append((affected, error.acknowledged, generation, self.clock() + limit))
            message = 'Light not responding' if row and row.domain == 'light' else 'Device not responding'
            self._finish(job, UIEventError('device_failed', message))
        except Exception:
            message = 'Light not responding' if row and row.domain == 'light' else 'Device not responding'
            self._finish(job, UIEventError('device_failed', message))

    def _affected(self, targets, *, defer=False):
        targets = set(targets)
        now = self.clock()
        held = {t for t in targets if self._held(t, now)} if defer else set()
        with self._batched():
            for view in list(self.views.values()):
                if any(targets.intersection(row.targets) for row in view.rows):
                    if held: self.deferred.setdefault((view.udn, view.container), set()).update(held)
                    else: self._publish(view.udn, view.container, bypass=True)

    def run(self):
        while True:
            with self.condition:
                if self.closed: return
                changed, all_changed = self.changed_entities, self.refresh_all
                self.changed_entities, self.refresh_all = set(), False
                now = self.clock()
                expired = any(not t['jobs'] and now >= t['until'] for t in self.power_targets.values())
                expired |= any(now >= edit.until for edit in self.acknowledged_setpoints.values())
                expired |= any(now >= until for _, _, until in self.changing_modes.values())
                # A confirmation that comes due ends its targets' requested-state
                # display; the refresh below then publishes the actual state once.
                released = set()
                for due, targets, versions in self.confirmations:
                    if due <= now and all(self.state_versions.get(t, 0) == v for t, v in zip(targets, versions)):
                        for target in targets:
                            if target in self.power_targets and not self.power_targets[target]['jobs']:
                                del self.power_targets[target]
                                released.add(target)
                with self._batched():
                    if changed or all_changed or expired or released:
                        self._refresh()
                    now = self.clock()
                    for key, due in list(self.trailing.items()):
                        if due <= now: self._publish(*key, bypass=True)
                    for due, targets, versions in self.confirmations[:]:
                        if any(self.state_versions.get(t, 0) != version for t, version in zip(targets, versions)):
                            self.confirmations.remove((due, targets, versions))
                            continue
                        if due <= now:
                            self.confirmations.remove((due, targets, versions))
                            if not set(targets) <= released: self._affected(targets, defer=True)
                    for key, entities in list(self.deferred.items()):
                        if not any(self._held(e, now) for e in entities):
                            del self.deferred[key]
                            self._publish(*key, bypass=True)
                self.level_holds = {e: h for e, h in self.level_holds.items()
                                    if now - h['first'] < LEVEL_HOLD_MAX and (self._held(e, now) or e in {x for v in self.deferred.values() for x in v})}
                self.own_until = {e: due for e, due in self.own_until.items() if due > now}
                job = self.pending.pop(0) if self.pending else None
                if job is None:
                    self.condition.wait(.1)
                    continue
            self._execute(job)

    def status(self):
        with self.condition:
            rooms = []
            for player in self.household.players:
                specs = self._rooms(player.config.udn, None)
                ref = player.state.backend.ref if player.state.backend else ('', player.config.udn)
                spec = next((r for r in specs if (r['backend'], r['key']) == ref), None)
                area = self.catalogue.areas.get(spec.get('area_id'), {}) if spec else {}
                rooms.append({'room': player.config.room, 'area': area.get('name') or None})
            return {'configured': True, 'enabled': self.enabled, 'connected': self.client.connected.is_set(),
                    'areas': len(self.catalogue.catalogue_areas), 'devices': len(self.catalogue.entities), 'rooms': rooms}

    def close(self):
        with self.condition:
            self.closed = True
            queued, self.pending = self.pending, []
            self.condition.notify_all()
        if self._state_listener in self.client.listeners: self.client.listeners.remove(self._state_listener)
        if self._hub_listener in self.hub.listeners: self.hub.listeners.remove(self._hub_listener)
        for job in queued: self._finish(job, UIEventError('unavailable', 'Home Assistant unavailable'))
        self.thread.join(12)
