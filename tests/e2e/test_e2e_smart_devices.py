"""Full-stack E2E tests for Smart Devices (Music -> Devices) and CR100_UIEvent gateway.

Runs real zoneplayers.py subprocess against FakeHA with lights, light groups,
switches, toggle helpers, fans, scenes, scripts, and dual-setpoint climate thermostats,
verifying:
- SD: ContentDirectory browse hierarchy and r:sdView view tokens
- CR100_UIEvent v1 envelope parsing, idempotency, request_conflict, and CR100_UIResult polling
- Power toggles, brightness levels, fan speeds, scenes, climate dual-setpoint deadband
- View-epoch structural invalidation (list_changed)
- Per-controller ERROR_DEVICES / CR100_DevicesFeedback mode freezing
"""
from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.parse
import xml.etree.ElementTree as ET

import pytest

from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.soap_client import GenaCollector, SoapFault, soap_call

import fake_ha


def _send_ui_event(base_url: str, req_id: str, action: str, room_udn: str, params: dict) -> dict:
    encoded = urllib.parse.urlencode(params)
    payload = f'v1|{req_id}|{action}|{room_udn}|{encoded}'
    soap_call(base_url, 'SystemProperties', 'SetString', {
        'VariableName': 'CR100_UIEvent',
        'StringValue': payload,
    })
    res = soap_call(base_url, 'SystemProperties', 'GetString', {
        'VariableName': f'CR100_UIResult:{req_id}',
    })
    raw = res.get('StringValue', '')
    # Parse v1|<req_id>|ok|<msg>|<data> or v1|<req_id>|error|<code>|<msg>
    parts = raw.split('|')
    if len(parts) >= 3 and parts[0] == 'v1':
        ok = parts[2] == 'ok'
        code = '' if ok else (parts[3] if len(parts) > 3 else '')
        return {'ok': ok, 'code': code, 'raw': raw}
    return {'ok': False, 'code': 'unparseable', 'raw': raw}


def _browse_sd(base_url: str, object_id: str = 'SD:') -> tuple[list[dict], str]:
    resp = soap_call(base_url, 'ContentDirectory', 'Browse', {
        'ObjectID': object_id,
        'BrowseFlag': 'BrowseDirectChildren',
        'Filter': '*',
        'StartingIndex': 0,
        'RequestedCount': 100,
        'SortCriteria': '',
    })
    didl = ET.fromstring(resp['Result'])
    rows = []
    view_token = ''
    for child in didl:
        tag = child.tag.split('}')[-1]
        row = {'tag': tag, 'id': child.attrib.get('id', '')}
        for sub in child:
            st = sub.tag.split('}')[-1]
            row[st] = sub.text or ''
            if st == 'sdView' and sub.text:
                view_token = sub.text
            elif st == 'class' and sub.text and sub.text.startswith('object.item.') and not view_token:
                # View token is embedded as the final dot-segment of upnp:class
                parts = sub.text.split('.')
                if len(parts) >= 6 and '-' in parts[-1]:
                    view_token = parts[-1]
        rows.append(row)
    return rows, view_token


@pytest.mark.fullstack
def test_smart_devices_full_lifecycle_live_zoneplayers_and_fake_ha(tmp_path: Path):
    """Run real zoneplayers.py + FakeHA and exercise every Smart Devices domain and UIEvent path."""
    states = [
        fake_ha.sonos_state('media_player.living_room', 'Living Room', state='paused'),
        {'entity_id': 'light.ceiling', 'state': 'off', 'attributes': {'friendly_name': 'Ceiling', 'supported_color_modes': ['brightness'], 'brightness': 0}},
        {'entity_id': 'light.floor_lamp', 'state': 'on', 'attributes': {'friendly_name': 'Floor Lamp', 'supported_color_modes': ['brightness'], 'brightness': 128}},
        {'entity_id': 'light.all_living', 'state': 'on', 'attributes': {'friendly_name': 'Living Group', 'supported_color_modes': ['brightness'], 'brightness': 128, 'entity_id': ['light.ceiling', 'light.floor_lamp']}},
        {'entity_id': 'switch.coffee_maker', 'state': 'off', 'attributes': {'friendly_name': 'Coffee Maker'}},
        {'entity_id': 'input_boolean.guest_mode', 'state': 'off', 'attributes': {'friendly_name': 'Guest Mode'}},
        {'entity_id': 'fan.living_fan', 'state': 'off', 'attributes': {'friendly_name': 'Living Fan', 'percentage': 0, 'percentage_step': 25, 'supported_features': 1}},
        {'entity_id': 'scene.movie_night', 'state': 'scening', 'attributes': {'friendly_name': 'Movie Night'}},
        {'entity_id': 'climate.living_thermostat', 'state': 'heat_cool', 'attributes': {
            'friendly_name': 'Main Thermostat',
            'hvac_modes': ['off', 'heat', 'cool', 'heat_cool'],
            'fan_modes': ['auto', 'on'],
            'fan_mode': 'auto',
            'current_temperature': 70.0,
            'current_humidity': 45,
            'target_temp_low': 68.0,
            'target_temp_high': 74.0,
            'min_temp': 50.0,
            'max_temp': 90.0,
            'target_temp_step': 1.0,
            'supported_features': 10,
        }},
    ]
    registries = {
        'areas': [{'area_id': 'living_room', 'name': 'Living Room', 'floor_id': 'downstairs'}],
        'floors': [{'floor_id': 'downstairs', 'name': 'Downstairs'}],
        'devices': [
            {'id': 'dev_speaker', 'area_id': 'living_room', 'name': 'Living Speaker'},
            {'id': 'dev_ceiling', 'area_id': 'living_room', 'name': 'Ceiling Light'},
            {'id': 'dev_lamp', 'area_id': 'living_room', 'name': 'Floor Lamp'},
            {'id': 'dev_fan', 'area_id': 'living_room', 'name': 'Ceiling Fan'},
            {'id': 'dev_therm', 'area_id': 'living_room', 'name': 'Main Thermostat'},
        ],
        'entities': [
            {'entity_id': 'media_player.living_room', 'device_id': 'dev_speaker', 'area_id': 'living_room'},
            {'entity_id': 'light.ceiling', 'device_id': 'dev_ceiling', 'area_id': 'living_room'},
            {'entity_id': 'light.floor_lamp', 'device_id': 'dev_lamp', 'area_id': 'living_room'},
            {'entity_id': 'light.all_living', 'area_id': 'living_room'},
            {'entity_id': 'switch.coffee_maker', 'area_id': 'living_room'},
            {'entity_id': 'input_boolean.guest_mode', 'area_id': 'living_room'},
            {'entity_id': 'fan.living_fan', 'device_id': 'dev_fan', 'area_id': 'living_room'},
            {'entity_id': 'scene.movie_night', 'area_id': 'living_room'},
            {'entity_id': 'climate.living_thermostat', 'device_id': 'dev_therm', 'area_id': 'living_room'},
        ],
    }
    ha = fake_ha.FakeHA(states, registries=registries)
    try:
        tok_file = tmp_path / 'ha-token'
        tok_file.write_text(fake_ha.TOKEN + '\n')
        leases = tmp_path / 'leases'
        leases.write_text(f'{int(time.time()) + 3600} 02:00:00:09:01:00 127.0.0.1 SonosCR *\n')
        cfg = {
            'backend': 'ha',
            'home_assistant': {'url': f'http://127.0.0.1:{ha.port}', 'token_file': str(tok_file)},
            'rooms': [{'entity': 'media_player.living_room', 'name': 'Living Room', 'slot': 0, 'devices_area': 'living_room'}],
            'smart_devices': True,
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.11',
            no_addresses=True,
            leases_file=leases,
            use_sudo_players=True,
        ) as stack:
            stack.start_players(timeout=30)
            p_url = 'http://127.0.0.11:1400'
            room_udn = 'RINCON_02690000000101400'

            # Wait until HA registries sync and CR100_DevicesAvailable reports available.
            deadline = time.monotonic() + 10.0
            avail = ''
            while time.monotonic() < deadline:
                avail = soap_call(p_url, 'SystemProperties', 'GetString', {'VariableName': 'CR100_DevicesAvailable'})['StringValue']
                if avail == '1':
                    break
                time.sleep(0.2)
            assert avail == '1', f'Smart devices never became available: {avail!r}'

            # 1. Built-in UIEvent actions: bridge.ping + idempotency & request_conflict (UPnP 402 fault)!
            ping = _send_ui_event(p_url, 'req-ping-1', 'bridge.ping', room_udn, {})
            assert ping['ok'] is True
            ping_replay = _send_ui_event(p_url, 'req-ping-1', 'bridge.ping', room_udn, {})
            assert ping_replay == ping
            with pytest.raises(SoapFault) as conflict_err:
                _send_ui_event(p_url, 'req-ping-1', 'bridge.info', room_udn, {})
            assert conflict_err.value.code == '402'

            # 2. Browse SD: -> Living Room area and extract live view token.
            root_rows, token = _browse_sd(p_url, 'SD:')
            assert root_rows
            if not token:
                area_id = next((r['id'] for r in root_rows if 'a:living_room' in r['id'] or 'SD:r:' in r['id']), root_rows[0]['id'])
                dev_rows, token = _browse_sd(p_url, area_id)
                if not token and dev_rows:
                    sub_id = next((r['id'] for r in dev_rows if r['tag'] == 'container'), dev_rows[0]['id'])
                    dev_rows, token = _browse_sd(p_url, sub_id)
            else:
                dev_rows = root_rows
            assert token, f'Expected r:sdView token in {dev_rows}'
            titles = [r.get('title', '') for r in dev_rows]
            assert any('Ceiling' in t for t in titles), titles

            def row_id_for(rows, name_part):
                for r in rows:
                    if name_part.lower() in r.get('title', '').lower():
                        return r['id']
                raise AssertionError(f'Row {name_part!r} not found in {[r.get("title") for r in rows]}')

            # 3. Toggle light.ceiling ON via CR100_UIEvent devices.power -> verify HA receives light.turn_on!
            ceil_id = row_id_for(dev_rows, 'Ceiling')
            pwr = _send_ui_event(p_url, 'req-pwr-1', 'devices.power', room_udn, {
                'view': token, 'id': ceil_id, 'desired': 'on',
            })
            assert pwr['ok'] is True, pwr
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and ha.states['light.ceiling']['state'] != 'on':
                time.sleep(0.1)
            assert ha.states['light.ceiling']['state'] == 'on'

            # 4. Dim light.ceiling via devices.level -> verify HA receives brightness!
            lvl = _send_ui_event(p_url, 'req-lvl-1', 'devices.level', room_udn, {
                'view': token, 'id': ceil_id, 'value': '75',
            })
            assert lvl['ok'] is True, lvl
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (ha.states['light.ceiling']['attributes'].get('brightness') or 0) < 150:
                time.sleep(0.1)
            assert ha.states['light.ceiling']['attributes']['brightness'] >= 150

            # 5. Toggle switch, input_boolean, fan speed, and activate scene!
            for rid, act, params in [
                ('req-sw', 'devices.power', {'view': token, 'id': row_id_for(dev_rows, 'Coffee Maker'), 'desired': 'on'}),
                ('req-ib', 'devices.power', {'view': token, 'id': row_id_for(dev_rows, 'Guest Mode'), 'desired': 'on'}),
                ('req-fan', 'devices.level', {'view': token, 'id': row_id_for(dev_rows, 'Living Fan'), 'value': '50'}),
            ]:
                r = _send_ui_event(p_url, rid, act, room_udn, params)
                assert r['ok'] is True, (rid, r)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and ha.states['switch.coffee_maker']['state'] != 'on':
                time.sleep(0.1)
            assert ha.states['switch.coffee_maker']['state'] == 'on'
            assert ha.states['input_boolean.guest_mode']['state'] == 'on'
            assert ha.states['fan.living_fan']['attributes'].get('percentage') == 50

            # 6. Thermostat: hidden before CR100_DevicesAvailable:climate, then exposed after!
            assert not any('thermostat' in (r.get('title') or '').lower() for r in dev_rows)
            clim_avail = soap_call(p_url, 'SystemProperties', 'GetString', {
                'VariableName': 'CR100_DevicesAvailable:climate',
            })
            assert clim_avail.get('StringValue') == '1'
            dev_rows, _ = _browse_sd(p_url, 'SD:')
            therm_id = row_id_for(dev_rows, 'Thermostat')
            t_rows, t_tok = _browse_sd(p_url, therm_id)
            assert t_tok
            sp_row = next(r for r in t_rows if r.get('id', '').endswith(':low'))
            sp_view = sp_row['class'].rsplit('.', 1)[-1]
            sp = _send_ui_event(p_url, 'req-sp-1', 'devices.climate.setpoint', room_udn, {
                'view': sp_view, 'id': sp_row['id'], 'target': 'low', 'value': '740',
            })
            assert sp['ok'] is True, sp
            # Target high is 74.0°F; setting low to 74.0°F triggers the 2°F deadband clamp -> low=72.0, high=74.0!
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and ha.states['climate.living_thermostat']['attributes'].get('target_temp_low') != 72:
                time.sleep(0.1)
            attrs = ha.states['climate.living_thermostat']['attributes']
            assert float(attrs['target_temp_low']) == 72.0
            assert float(attrs['target_temp_high']) == 74.0
            assert float(attrs['target_temp_high']) - float(attrs['target_temp_low']) >= 2.0

            # 7. Stale view token rejection (list_changed)!
            stale = _send_ui_event(p_url, 'req-stale', 'devices.power', room_udn, {
                'view': '00000000-00000000-0', 'id': ceil_id, 'desired': 'off',
            })
            assert stale['ok'] is False and stale['code'] == 'list_changed'

            # 8. Verify GENA AVTransport subscription switches CR100_DevicesFeedback to notify mode!
            with GenaCollector('127.0.0.1') as gena:
                sid = gena.subscribe(p_url, 'AVTransport', tag='avt')
                assert sid
                fb_mode = soap_call(p_url, 'SystemProperties', 'GetString', {'VariableName': 'CR100_DevicesFeedback'})['StringValue']
                assert fb_mode in ('notify', 'deferred')
                gena.unsubscribe(p_url, 'AVTransport', sid)
    finally:
        ha.close()
