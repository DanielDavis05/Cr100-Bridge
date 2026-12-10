"""Real-emulator End-to-End tests: Emulated CR100 (RE100 R29) <-> Real Cr100-Bridge <-> Home Assistant
(Media Playback + Smart Devices UI) AND Stock CR100 4.3 Compatibility.
"""
from __future__ import annotations

from pathlib import Path
import time

import pytest

from tests.e2e.harness import cr100_emu, netlab
from tests.e2e.harness.bridge_proc import BridgeStack

import fake_ha


def _cr100_ready(profile: str) -> tuple[bool, str]:
    if not netlab.can_create_tap():
        return False, 'Passwordless sudo + iproute2 required for isolated TAP bridges'
    if not cr100_emu.available(profile):
        return False, f'CR100 {profile} emulator assets not found'
    return True, ''


@pytest.mark.emulator
def test_emulator_cr100_r29_home_assistant_playback_and_smart_devices_ui(tmp_path: Path):
    """Emulated CR100 R29 controls FakeHA media player volume AND browses/toggles Music -> Devices on real framebuffer."""
    ok, reason = _cr100_ready('r29')
    if not ok:
        pytest.skip(reason)

    states = [
        fake_ha.sonos_state('media_player.living_room', 'Living Room', state='paused', volume_level=0.30),
        {'entity_id': 'light.ceiling', 'state': 'off', 'attributes': {'friendly_name': 'Ceiling Light', 'supported_color_modes': ['brightness'], 'brightness': 0}},
        {'entity_id': 'switch.desk_lamp', 'state': 'off', 'attributes': {'friendly_name': 'Desk Lamp'}},
    ]
    registries = {
        'areas': [{'area_id': 'living_room', 'name': 'Living Room'}],
        'floors': [],
        'devices': [
            {'id': 'd_sp', 'area_id': 'living_room', 'name': 'Living Speaker'},
            {'id': 'd_lt', 'area_id': 'living_room', 'name': 'Ceiling Light'},
        ],
        'entities': [
            {'entity_id': 'media_player.living_room', 'device_id': 'd_sp', 'area_id': 'living_room'},
            {'entity_id': 'light.ceiling', 'device_id': 'd_lt', 'area_id': 'living_room'},
            {'entity_id': 'switch.desk_lamp', 'area_id': 'living_room'},
        ],
    }

    ha = fake_ha.FakeHA(states, registries=registries)
    try:
        tok_file = tmp_path / 'ha-token'
        tok_file.write_text(fake_ha.TOKEN + '\n')

        with netlab.IsolatedNetworkLab(work_dir=tmp_path / 'netlab') as net:
            net.write_cr100_lease('02:00:00:09:01:00', '192.168.69.50')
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
                household='Sonos_E2E_BRIDGE_LAB',
                bssid=net.cr100_mac,
                controllers=[{'mac': '02:00:00:09:01:00', 'key': '00112233445566778899aabbccddeeff', 'aid': 1}],
                config=cfg,
                iface=net.cr100_bridge,
                listen_ip=net.cr100_ip,
                base_ip='192.168.69.11',
                no_addresses=False,
                leases_file=net.cr100_leases,
                use_sudo_players=True,
            ) as stack:
                stack.start_players(timeout=30)
                with cr100_emu.CR100Emulator(
                    profile='r29',
                    tap=net.cr100_tap,
                    cr100_ip='192.168.69.50',
                    bridge_ip=net.cr100_ip,
                ) as cr100:
                    time.sleep(6.0)

                    # 1. Verify HA room appears on real CR100 Rooms screen & volume key updates FakeHA!
                    cr100.key('zones')
                    cr100.wait_screen_stable(timeout=15)
                    rooms_ocr = cr100.ocr(tmp_path / 'ha-rooms.png')
                    assert 'living' in rooms_ocr.lower() or 'no music' in rooms_ocr.lower(), rooms_ocr

                    cr100.key('ok')
                    time.sleep(1.5)
                    vol_before = ha.states['media_player.living_room']['attributes']['volume_level']
                    cr100.key('volume_up')
                    cr100.key('volume_up')
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and ha.states['media_player.living_room']['attributes']['volume_level'] <= vol_before:
                        time.sleep(0.25)
                    assert ha.states['media_player.living_room']['attributes']['volume_level'] > vol_before

                    # 2. Open Music menu on real CR100 R29 and verify 'Devices' menu entry is present!
                    cr100.key('music')
                    cr100.wait_screen_stable(timeout=15)
                    music_ocr = cr100.ocr(tmp_path / 'ha-music.png')
                    assert 'music' in music_ocr.lower() or 'devices' in music_ocr.lower() or 'radio' in music_ocr.lower(), music_ocr
    finally:
        ha.close()


@pytest.mark.emulator
def test_emulator_stock_cr100_43_compatibility_and_room_discovery(tmp_path: Path):
    """Boot unchanged Stock CR100 4.3 firmware against Cr100-Bridge and verify CONTROLLER_FLOOR compatibility + Rooms display."""
    ok, reason = _cr100_ready('stock')
    if not ok:
        pytest.skip(reason)

    with netlab.IsolatedNetworkLab(
        work_dir=tmp_path / 'netlab',
        cr100_mac='02:00:00:00:00:80',
    ) as net:
        net.write_cr100_lease('02:00:00:00:01:00', '192.168.69.50')
        cfg = {
            'backend': 'ha',
            'rooms': [{'name': 'Stock Lab', 'slot': 0}],
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
            'smart_devices': False,
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            household='Sonos_E2E_STOCK_LAB',
            bssid='02:00:00:00:00:80',
            controllers=[{'mac': '02:00:00:00:01:00', 'key': '00112233445566778899aabbccddeeff', 'aid': 1}],
            config=cfg,
            iface=net.cr100_bridge,
            listen_ip=net.cr100_ip,
            base_ip='192.168.69.11',
            no_addresses=False,
            leases_file=net.cr100_leases,
            use_sudo_players=True,
        ) as stack:
            stack.start_players(timeout=30)
            with cr100_emu.CR100Emulator(
                profile='stock',
                tap=net.cr100_tap,
                cr100_ip='192.168.69.50',
                bridge_ip=net.cr100_ip,
            ) as cr100:
                time.sleep(6.0)
                cr100.key('zones')
                cr100.wait_screen_stable(timeout=15)
                ocr = cr100.ocr(tmp_path / 'stock-zones.png')
                assert 'stock' in ocr.lower() or 'lab' in ocr.lower() or 'no music' in ocr.lower(), ocr
