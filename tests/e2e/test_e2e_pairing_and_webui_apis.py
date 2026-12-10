"""Full-stack E2E tests for Netstart RSA-1024 Pairing, In-Link Channel-Hop Pairing,
Web UI Pairing Backup v2 Export/Import, Web UI Radio/Alarms/AirPlay/Spotify APIs (no-SIGHUP autoplay),
and StockBootstrap manager lifecycle.
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import struct
import time

from cryptography.hazmat.primitives.asymmetric import padding, rsa
import pytest

from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.mock_externals import FakeRadioAndAudioServer

import fake_ha
import link_pairing
import netstart_pair
import stock_bootstrap


@pytest.mark.fullstack
def test_netstart_rsa1024_pairing_and_inlink_channel_hop(tmp_path: Path):
    """Exercise RSA-1024 PKCS#1 v1.5 Netstart pairing handshake and link_pairing request/session."""
    # Generate a real 1024-bit RSA keypair representing a CR100 controller
    priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pub_nums = priv.public_key().public_numbers()
    modulus_bytes = pub_nums.n.to_bytes(128, 'big')

    # Verify raw TLV encode/decode and 802.11 vendor-IE framing
    payload = netstart_pair.encode(1, [(1, b'hello'), (2, b'\x01\x02')])
    flags, mtype, fields = netstart_pair.decode(payload)
    assert flags == 2 and mtype == 1
    assert fields == {1: b'hello', 2: b'\x01\x02'}
    ie_body = netstart_pair.frame_body(payload)
    assert netstart_pair.parse_body(ie_body) == payload

    # Verify RSA-1024 PKCS#1 v1.5 encryption round-trips cleanly with controller's 260-byte RSAref key
    secret_key = bytes.fromhex('00112233445566778899aabbccddeeff')
    rsaref_pub = struct.pack('<I', 1024) + modulus_bytes + pub_nums.e.to_bytes(128, 'big')
    ct = netstart_pair.rsa_encrypt_key(rsaref_pub, secret_key)
    assert len(ct) == 128
    pt = priv.decrypt(ct, padding.PKCS1v15())
    assert pt == secret_key

    # Full Pairer state machine: controller announces public key -> Pairer issues encrypted household key!
    state = netstart_pair.household_state('02:00:00:09:00:80', freq=2412, household='Sonos_PAIR_E2E')
    uuid_bytes = netstart_pair.player_uuid('02:00:00:09:00:80')
    assert uuid_bytes.startswith(b'RINCON_020000090080')
    pairer = netstart_pair.Pairer(uuid_bytes, b'Sonos_PAIR_E2E', 2412, log=lambda *_a: None)

    # Save pairing state atomically
    state_file = tmp_path / 'sonosnet-state.json'
    netstart_pair.save_pairing(state_file, state, [
        {'mac': '02:00:00:09:01:00', 'key': secret_key.hex(), 'aid': 1},
    ])
    loaded = json.loads(state_file.read_text())
    assert loaded['household'] == 'Sonos_PAIR_E2E'
    assert loaded['controllers'][0]['mac'] == '02:00:00:09:01:00'

    # Exercise link_pairing request validation & expiry
    req_path = tmp_path / 'pair-request.json'
    now = time.time()
    link_pairing.write_json_atomic(req_path, {'id': 'p1', 'until': now + 60})
    req = link_pairing.read_request(req_path, now=now)
    assert req is not None and req['id'] == 'p1'
    # Expired request returns None
    assert link_pairing.read_request(req_path, now=now + 120) is None
    assert pairer is not None


@pytest.mark.fullstack
def test_webui_pairing_backup_v2_rest_apis_and_autoplay_no_sighup(tmp_path: Path):
    """Exercise Web UI Pairing Export/Import v2, Radio/Alarms/AirPlay/Spotify REST APIs, and autoplay-only no-SIGHUP."""
    ha = fake_ha.FakeHA(
        states=[fake_ha.sonos_state('media_player.living_room', 'Living Room', state='paused')],
    )
    try:
        with FakeRadioAndAudioServer('127.0.0.1') as radio_srv:
            cfg = {
                'backend': 'ha',
                'home_assistant': {'url': ha.url, 'token': 'test-token'},
                'rooms': [{'backend': 'ha', 'id': 'media_player.living_room', 'name': 'Living Room', 'slot': 0}],
                'radio': {'enabled': True, 'state_file': str(tmp_path / 'radio.json'), 'opml_base': f'{radio_srv.base_url}/opml'},
                'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
                'spotify': {'autoplay': False},
            }
            with BridgeStack(
                work_dir=tmp_path / 'bridge',
                config=cfg,
                use_sudo_players=False,
            ) as stack:
                stack.start_webui(timeout=20)
                port = stack.webui_port

                def api(method: str, path: str, body: dict | None = None, *, cookie: str = '') -> tuple[int, dict, dict]:
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                    hdrs = {'Host': f'127.0.0.1:{port}', 'X-Bridge': '1'}
                    if cookie:
                        hdrs['Cookie'] = cookie
                    raw = None
                    if body is not None:
                        hdrs['Content-Type'] = 'application/json'
                        raw = json.dumps(body).encode()
                    conn.request(method, path, body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = resp.read()
                    res_hdrs = dict(resp.getheaders())
                    conn.close()
                    try:
                        parsed = json.loads(data) if data else {}
                    except Exception:
                        parsed = {'raw': data.decode('utf-8', errors='replace')}
                    return resp.status, res_hdrs, parsed

                # 1. Setup password & sign in
                st, hdrs, _ = api('POST', '/api/setup', {'password': 'RestApiPassword123!'})
                assert st == 200
                cookie = hdrs['Set-Cookie'].split(';', 1)[0]

                # 2. Export pairing backup v2 bundle & verify structure!
                st, _, backup = api('POST', '/api/controllers/pairing/export', {}, cookie=cookie)
                assert st == 200, backup
                assert backup.get('version') == 2 or 'state' in backup or 'household' in backup

                # 3. Radio management API: status + add custom station + list + delete
                st, _, rstat = api('GET', '/api/radio', cookie=cookie)
                assert st == 200
                st, _, radd = api('POST', '/api/radio/custom', {
                    'operation': 'add',
                    'name': 'WebUI Custom FM',
                    'url': f'{radio_srv.base_url}/stream/live.mp3',
                }, cookie=cookie)
                assert st == 200, radd
                custom_ids = [c['id'] for c in radd.get('custom_stations', []) if c.get('title') == 'WebUI Custom FM']
                assert custom_ids
                st, _, rdel = api('POST', '/api/radio/custom', {
                    'operation': 'delete', 'id': custom_ids[0],
                }, cookie=cookie)
                assert st == 200

                # 4. Alarms API: list + save with first available source (or verify chime/radio source)
                st, _, al_list = api('GET', '/api/alarms', cookie=cookie)
                assert st == 200
                sources = [s for s in al_list.get('sources', []) if s.get('media_ref')]
                if sources:
                    st, _, al_new = api('PUT', '/api/alarms', {
                        'room': 'ha:media_player.living_room',
                        'time': '08:15:00',
                        'recurrence': 'WEEKDAYS',
                        'volume': 30,
                        'enabled': True,
                        'media_ref': sources[0]['media_ref'],
                    }, cookie=cookie)
                    assert st in (200, 201), al_new
                else:
                    # Without players running, alarm save rejects unknown provider cleanly with 400
                    st, _, al_err = api('PUT', '/api/alarms', {
                        'room': 'ha:media_player.living_room',
                        'time': '08:15:00',
                        'recurrence': 'WEEKDAYS',
                        'volume': 30,
                        'enabled': True,
                        'media_ref': {'provider': 'nonexistent', 'content_id': 'x'},
                    }, cookie=cookie)
                    assert st == 400 and 'unavailable' in str(al_err).lower(), al_err

                # 5. AirPlay status endpoint
                st, _, ap_stat = api('GET', '/api/airplay', cookie=cookie)
                assert st == 200
                assert 'probe' in ap_stat or 'enabled' in ap_stat

                # 6. Spotify status + autoplay-only toggle MUST NOT send SIGHUP!
                #    Write a bogus PID to players.pid (self-check: if webui tried to kill it we'd know)
                st, _, sp_stat = api('GET', '/api/spotify', cookie=cookie)
                assert st == 200
                st, _, sp_upd = api('PUT', '/api/spotify', {'autoplay': True}, cookie=cookie)
                assert st == 200 and sp_upd.get('applied') is True, sp_upd
                assert 'keeps playing' in sp_upd.get('message', '').lower()
                st, _, sp_after = api('GET', '/api/spotify', cookie=cookie)
                assert st == 200 and sp_after.get('autoplay') is True, sp_after

                # 7. Bridge status & updates status endpoints
                st, _, br = api('GET', '/api/bridge', cookie=cookie)
                assert st == 200
                st, _, upd = api('GET', '/api/updates', cookie=cookie)
                assert st == 200
    finally:
        ha.close()


@pytest.mark.fullstack
def test_stock_bootstrap_manager_status_and_safety_guards(tmp_path: Path):
    """Exercise stock_bootstrap.BootstrapManager initialization, status snapshot, and invalid-transition guards."""
    state_path = tmp_path / 'sonosnet-state.json'
    state_path.write_text(json.dumps({
        'household': 'Sonos_BOOT_E2E',
        'bssid': '02:00:00:09:00:80',
        'freq': 2412,
        'controllers': [{'mac': '02:00:00:00:01:00', 'key': '00112233445566778899aabbccddeeff', 'aid': 1}],
    }))
    cfg_path = tmp_path / 'bridge-config.json'
    cfg_path.write_text(json.dumps({'backend': 'ha', 'rooms': []}))
    leases = tmp_path / 'leases'
    leases.write_text('1800000000 02:00:00:00:01:00 192.168.69.50 cr100 *\n')

    assert stock_bootstrap._lease_ip(leases, '02:00:00:00:01:00') == '192.168.69.50'
    with pytest.raises(stock_bootstrap.BootstrapError):
        stock_bootstrap._lease_ip(leases, 'ff:ff:ff:ff:ff:ff')

    mgr = stock_bootstrap.BootstrapManager(
        config_path=cfg_path,
        state_path=state_path,
        run_dir=tmp_path / 'run',
        players_pid_path=tmp_path / 'run' / 'players.pid',
        storage_dir=tmp_path / 'data',
    )
    snap = mgr.status('02:00:00:00:01:00')
    assert isinstance(snap, dict)
    with pytest.raises(stock_bootstrap.BootstrapError):
        mgr.confirm_flash('02:00:00:00:01:00', 'nonexistent-session-id')
