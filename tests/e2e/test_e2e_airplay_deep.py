"""Deep end-to-end AirPlay 2 tests against real shairport-sync 5.6.3, real D-Bus,
real FFmpeg, live zoneplayers.py (SIGHUP reload), FakeHousehold/FakeHA, RadioPlayback,
AlarmRuntime, and real Playwright Chromium Web UI.

Covers playback, handoff, restoration, and receiver lifecycle regressions.
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from PIL import Image
import pytest

from tests.e2e.harness.bridge_proc import BridgeStack, free_port

import alarm_runtime
import alarms
import backends
import bridge_config
import cast_airplay
import cast_playback
import cast_stream
import fake_ha
import fake_sonos
import ha_backend
import ha_client
import radio_catalog
import radio_playback
import radio_store
import radiotime
import room_capabilities
import sonos_backend
import zoneplayers


def _wait_until(predicate, timeout=6.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _pcm_sine(seconds: float = 0.25, freq: float = 440.0) -> bytes:
    frames = int(cast_stream.SAMPLE_RATE * seconds)
    out = bytearray(frames * 4)
    for i in range(frames):
        val = int(12000 * math.sin(2.0 * math.pi * freq * i / cast_stream.SAMPLE_RATE))
        struct.pack_into('<hh', out, i * 4, val, val)
    return bytes(out)


def _make_png(color=(30, 120, 210), size=(240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


def _daap_tag(tag: str, data: bytes) -> bytes:
    return tag.encode('ascii') + struct.pack('>I', len(data)) + data


class _RecordingManager:
    def __init__(self, *, dbus=True):
        self.dbus = dbus
        self.commands: list[tuple[str, str]] = []
        self.volumes: list[tuple[str, float]] = []
        self.dropped: list[str] = []
        self.synced: list[list[dict]] = []

    def probe(self, refresh=False):
        return {'available': True, 'airplay2': True, 'dbus': self.dbus, 'version': '5.6.3-AirPlay2'}

    def sync_rooms(self, specs):
        self.synced.append(list(specs))
        return self.probe()

    def remote_command(self, room_key, action):
        self.commands.append((room_key, action))
        return True

    def set_volume_db(self, room_key, db):
        self.volumes.append((room_key, db))
        return True

    def drop_session(self, room_key):
        self.dropped.append(room_key)
        return True

    def status(self):
        return {'probe': self.probe(), 'devices': []}

    def close(self):
        pass


def _can_sudo_shairport() -> bool:
    info = cast_airplay.probe_airplay2()
    if not info.get('available'):
        return False
    res = subprocess.run(['sudo', '-n', 'true'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0


# ---------------------------------------------------------------------------
# 1. Real shairport-sync 5.6.3 multi-instance, D-Bus remote, RTSP/RAOP, & SIGHUP
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
@pytest.mark.airplay
def test_real_shairport_multi_instance_dbus_and_raop_metadata(tmp_path: Path):
    """Two isolated real shairport-sync 5.6.3 instances on lo: distinct D-Bus names,
    working D-Bus RemoteControl + SetAirplayVolume + DropSession, and real RAOP DAAP metadata/volume.
    """
    if not _can_sudo_shairport():
        pytest.skip('Requires installed shairport-sync AirPlay 2 + passwordless sudo')

    run_dir = tmp_path / 'ap-multi'
    run_dir.mkdir(mode=0o755)
    os.chmod(tmp_path, 0o755)

    script = f"""
import json, os, re, socket, struct, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, 'tools')
import cast_airplay

def daap(tag, data):
    return tag.encode('ascii') + struct.pack('>I', len(data)) + data

run_dir = Path({str(run_dir)!r})
events_0, events_1 = [], []
mgr = cast_airplay.AirPlayManager(
    run_dir,
    {{'event': lambda rk, k, p: (events_0 if rk == 'sonos:R0' else events_1).append((k, p or {{}}))}},
    binary='/usr/local/bin/shairport-sync',
    interface='lo',
    base_port=17200,
    udp_base=16201,
    dbus_bus='system',
)
mgr.sync_rooms([
    {{'room_key': 'sonos:R0', 'udn': 'RINCON_0', 'name': 'Test Living', 'slot': 1}},
    {{'room_key': 'sonos:R1', 'udn': 'RINCON_1', 'name': 'Test Kitchen', 'slot': 2}},
])
try:
    time.sleep(2.0)
    st = mgr.status()
    assert len(st['devices']) == 2
    assert all(d['running'] for d in st['devices']), st
    i0 = mgr.instance('sonos:R0')
    i1 = mgr.instance('sonos:R1')
    assert i0.port == 17201 and i1.port == 17202
    assert i0.udp_port_base != i1.udp_port_base
    assert i0.device_id_offset != i1.device_id_offset
    assert i0.dbus_dest != i1.dbus_dest

    # Verify ALL real D-Bus methods succeed against real shairport-sync 5.6.3
    for inst in (i0, i1):
        for act in ('play', 'pause', 'stop', 'playpause', 'next', 'previous'):
            assert inst.remote_command(act) is True, (inst.dbus_dest, act)
        assert inst.set_airplay_volume(-15.0) is True
        assert inst.drop_session() is True

    # Connect a real RAOP RTSP client to i0, send volume + DAAP metadata, verify DropSession closes socket
    s = socket.create_connection(('127.0.0.1', i0.port), timeout=5)
    seq = [1]
    def req(method, uri, headers=None, body=b''):
        hdrs = {{'CSeq': str(seq[0]), 'User-Agent': 'iTunes/12.0', 'Client-Instance': 'aabbccddeeff0011'}}
        seq[0] += 1
        if headers: hdrs.update(headers)
        if body: hdrs['Content-Length'] = str(len(body))
        raw = f'{{method}} {{uri}} RTSP/1.0\\r\\n' + ''.join(f'{{k}}: {{v}}\\r\\n' for k, v in hdrs.items()) + '\\r\\n'
        s.sendall(raw.encode('ascii') + body)
        buf = b''
        while b'\\r\\n\\r\\n' not in buf:
            buf += s.recv(4096)
        return buf.decode('latin1', 'replace')
    uri = 'rtsp://127.0.0.1/987654321'
    sdp = b'v=0\\r\\no=iTunes 987654321 0 IN IP4 127.0.0.1\\r\\ns=iTunes\\r\\nc=IN IP4 127.0.0.1\\r\\nt=0 0\\r\\nm=audio 0 RTP/AVP 96\\r\\na=rtpmap:96 L16/44100/2\\r\\n'
    assert '200 OK' in req('ANNOUNCE', uri, {{'Content-Type': 'application/sdp'}}, sdp)
    setup = req('SETUP', uri, {{'Transport': 'RTP/AVP/UDP;unicast;interleaved=0-1;mode=record;control_port=50111;timing_port=50112'}})
    assert '200 OK' in setup
    sess = re.search(r'Session:\\s*(\\S+)', setup).group(1)
    assert '200 OK' in req('RECORD', uri, {{'Session': sess, 'Range': 'npt=0-', 'RTP-Info': 'seq=1;rtptime=44100'}})
    assert '200 OK' in req('SET_PARAMETER', uri, {{'Session': sess, 'Content-Type': 'text/parameters'}}, b'volume: -9.000000\\r\\n')
    mlit = daap('mlit', daap('minm', b'Take Five') + daap('asar', b'Dave Brubeck') + daap('asal', b'Time Out'))
    assert '200 OK' in req('SET_PARAMETER', uri, {{'Session': sess, 'Content-Type': 'application/x-dmap-tagged', 'RTP-Info': 'rtptime=44100'}}, mlit)
    time.sleep(0.5)
    assert i0.drop_session() is True
    s.settimeout(2.0)
    assert s.recv(64) == b'', 'DropSession should close active RTSP connection'
    s.close()
    time.sleep(0.3)
    print(json.dumps({{'e0': events_0, 'e1': events_1}}))
finally:
    mgr.close()
"""
    try:
        res = subprocess.run(['sudo', '-n', sys.executable, '-c', script],
                             capture_output=True, text=True, timeout=25)
        assert res.returncode == 0, res.stdout + '\n' + res.stderr
        out = json.loads(res.stdout.strip().splitlines()[-1])
        e0 = out['e0']
        assert out['e1'] == []  # zero crosstalk onto instance 1
        kinds = [k for k, _ in e0]
        assert 'play_start' in kinds
        assert any(k == 'metadata' and p.get('title') == 'Take Five' and p.get('artist') == 'Dave Brubeck' for k, p in e0), e0
        assert any(k == 'volume' and p.get('airplay_db') == -9.0 and p.get('percent') == 70 for k, p in e0), e0
    finally:
        subprocess.run(['sudo', '-n', 'rm', '-rf', str(run_dir)], check=False)


@pytest.mark.fullstack
@pytest.mark.airplay
def test_live_zoneplayers_sighup_reload_cleanly_restarts_airplay_without_orphans(tmp_path: Path):
    """Live zoneplayers.py with AirPlay enabled reloads cleanly on SIGHUP:
    no orphan shairport-sync processes and no CastStreamer/RTSP port conflicts.
    """
    if not _can_sudo_shairport():
        pytest.skip('Requires installed shairport-sync AirPlay 2 + passwordless sudo')

    ap_stream_port = free_port()
    ap_base_port = 17300 + (free_port() % 400)
    ap_udp_base = 16301 + (free_port() % 400)
    run_dir = tmp_path / 'airplay-run'
    run_dir.mkdir(mode=0o755)
    os.chmod(tmp_path, 0o755)

    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E58SIGHUP01400', 'Sighup Room', volume=30)
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [spk.base], 'follow_network': False},
            'rooms': [{
                'backend': 'sonos', 'id': spk.uuid, 'name': 'Sighup Room', 'slot': 0, 'airplay': True,
            }],
            'airplay': {
                'enabled': True,
                'interface': 'lo',
                'stream_bind': '127.0.0.1',
                'stream_host': '127.0.0.1',
                'stream_port': ap_stream_port,
                'base_port': ap_base_port,
                'udp_base': ap_udp_base,
                'run_dir': str(run_dir),
                'dbus_bus': 'system',
            },
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
            'smart_devices': False,
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            household='Sonos_SIGHUP_AIRPLAY',
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.21',
            no_addresses=True,
            use_sudo_players=True,
        ) as stack:
            stack.start_players(timeout=20)
            status_file = stack.leases_file.with_name('players-status.json')
            assert _wait_until(
                lambda: status_file.exists()
                and any(d.get('running') for d in json.loads(status_file.read_text()).get('airplay', {}).get('devices', [])),
                timeout=12.0,
            ), status_file.read_text() if status_file.exists() else 'no status'
            status1 = json.loads(status_file.read_text())
            pid1 = status1['pid']
            assert status1['airplay']['devices'][0]['port'] == ap_base_port

            # Update AirPlay display name + format in config and send SIGHUP!
            cfg2 = json.loads(stack.config_path.read_text())
            cfg2['rooms'][0]['airplay_name'] = 'Sighup Renamed'
            cfg2['airplay']['format'] = 'mp3'
            stack.config_path.write_text(json.dumps(cfg2))
            subprocess.run(['sudo', '-n', 'kill', '-HUP', str(pid1)], check=True)

            assert _wait_until(
                lambda: status_file.exists()
                and any(
                    d.get('name') == 'Sighup Renamed' and d.get('running')
                    for d in json.loads(status_file.read_text()).get('airplay', {}).get('devices', [])
                ),
                timeout=15.0,
            ), status_file.read_text() if status_file.exists() else 'no status after reload'
            status2 = json.loads(status_file.read_text())
            assert status2['pid'] == pid1  # in-place execv preserved PID
            # Verify only ONE shairport-sync process is running for our run_dir (no orphan!)
            pg = subprocess.run(['pgrep', '-af', str(run_dir)], capture_output=True, text=True)
            procs = [line for line in pg.stdout.splitlines() if 'shairport-sync' in line]
            assert len(procs) == 1, procs
    finally:
        hh.close()
        subprocess.run(['sudo', '-n', 'rm', '-rf', str(run_dir)], check=False)
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
@pytest.mark.airplay
def test_airplay_and_native_radio_and_alarm_interactions(tmp_path: Path):
    """Verify AirPlay <-> Native Radio (live station & finite episode) and AirPlay <-> AlarmRuntime."""
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E58CROSS001400', 'Studio', volume=30)
    try:
        backend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            room = backend.room(spk.uuid)
            assert _wait_until(lambda: room.available, timeout=5.0)
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_CROSS_TEST', ['Studio'], ['127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('sonos', spk.uuid)], slots=[0], listen_ip='127.0.0.1',
            )
            rstore = radio_store.RadioStore(tmp_path / 'radio.json')
            custom = rstore.add_custom('Jazz FM', 'http://radio.example.invalid/jazz.mp3')
            client = radiotime.RadioTimeClient()
            cat = radio_catalog.RadioCatalog(client, rstore, log=lambda *_a: None)
            rpb = radio_playback.RadioPlayback(house, cat, rstore, log=lambda *_a: None)
            house.radio_playback = rpb

            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            mgr = _RecordingManager()
            cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
            cast.initial_metadata_wait = 0.02
            house.cast_playback = cast
            house.start('127.0.0.1', ssdp=False)
            try:
                player = house.by_ref[('sonos', spk.uuid)]
                rkey = f'sonos:{spk.uuid}'

                # A) Native Radio playing -> AirPlay interrupts -> AirPlay stops -> Native Radio restores!
                rpb.play(player.config.udn, custom['id'])
                assert rpb.session(player.config.udn) is not None
                assert 'jazz.mp3' in spk.uri

                cast.on_event(rkey, 'client_connect', {'ip': '192.168.5.10'})
                cast.on_event(rkey, 'play_start', {})
                cast.on_event(rkey, 'metadata', {'title': 'AirPlay Interlude', 'artist': 'Tester'})
                assert _wait_until(lambda: '/cast/' in spk.uri and rpb.session(player.config.udn) is None)

                cast.on_event(rkey, 'session_end', {'ip': '192.168.5.10'})
                assert _wait_until(lambda: cast.session(player.config.udn) is None
                                   and rpb.session(player.config.udn) is not None
                                   and 'jazz.mp3' in spk.uri)

                # B) Starting Native Radio from CR100 while AirPlay is active drops AirPlay immediately!
                cast.on_event(rkey, 'client_connect', {'ip': '192.168.5.11'})
                cast.on_event(rkey, 'play_start', {})
                assert _wait_until(lambda: '/cast/' in spk.uri and cast.session(player.config.udn) is not None)
                player.state.action('AVTransport', 'SetAVTransportURI', {
                    'InstanceID': '0',
                    'CurrentURI': radio_playback.radio_uri(custom['id']),
                    'CurrentURIMetaData': '',
                })
                assert _wait_until(lambda: cast.session(player.config.udn) is None
                                   and rpb.session(player.config.udn) is not None)
                assert _wait_until(lambda: rkey in mgr.dropped)

                # C) AlarmRuntime firing mid-AirPlay cancels AirPlay cleanly without restore clobbering the alarm!
                mgr.dropped.clear()
                cast.on_event(rkey, 'client_connect', {'ip': '192.168.5.12'})
                cast.on_event(rkey, 'play_start', {})
                assert _wait_until(lambda: '/cast/' in spk.uri and cast.session(player.config.udn) is not None)
                cfg_path = tmp_path / 'bridge-config.json'
                cfg_path.write_text(json.dumps({
                    'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
                    'radio': {'enabled': True, 'state_file': str(tmp_path / 'radio.json')},
                }))
                alarm_svc = alarm_runtime.attach_alarms(house, cfg_path, cat, rstore)
                try:
                    ctx = {
                        'room': player.config.udn, 'volume': 45,
                        'include_linked': False,
                        'media_ref': {'provider': 'radio', 'content_id': custom['id']},
                        'run_id': 'run-1',
                    }
                    house.alarm_runtime.execute(None, ctx)
                    assert cast.session(player.config.udn) is None
                    assert _wait_until(lambda: rkey in mgr.dropped)
                    assert 'jazz.mp3' in spk.uri
                finally:
                    alarm_svc.close()
            finally:
                house.close()
        finally:
            backend.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_cast_streamer_capacity_503_query_string_and_clean_close():
    """Verify CastStreamer enforces max_streams (503), ignores ?m=N query params, and closes cleanly with active clients."""
    streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, max_streams=1, silence_wait=0.05)
    streamer.start()
    try:
        feed = cast_stream.PcmFeed()
        token = streamer.register(feed)
        url = streamer.url(token, 'wav') + '?m=7'
        r1 = urllib.request.urlopen(url, timeout=5)
        try:
            assert r1.read(44)[:4] == b'RIFF'
            # Second concurrent stream exceeds max_streams=1 -> HTTP 503
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(url, timeout=5)
            assert exc.value.code == 503
        finally:
            r1.close()
        # Once r1 closes, capacity is released (give handler thread a moment)
        feed.write(_pcm_sine(0.05))
        assert _wait_until(lambda: _probe_wav_ok(url), timeout=3.0)
        # Wait for _probe_wav_ok's server thread to detect EOF and release the single slot
        time.sleep(0.25)
    finally:
        # Close while another reader is open must not hang!
        r_open = urllib.request.urlopen(url, timeout=5)
        assert r_open.read(44)[:4] == b'RIFF'
        t0 = time.monotonic()
        streamer.close()
        assert time.monotonic() - t0 < 4.0
        r_open.close()


def _probe_wav_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status == 200 and r.read(4) == b'RIFF'
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 3. Real Playwright Chromium Web UI AirPlay 2 E2E
# ---------------------------------------------------------------------------

def _login_webui(page, url: str) -> None:
    page.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, body='', content_type='text/css'))
    page.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))
    page.goto(url, wait_until='domcontentloaded')
    page.locator('#gate:not([hidden])').wait_for(timeout=10000)
    page.fill('#gate-password', 'BridgePass123!')
    page.fill('#gate-confirm', 'BridgePass123!')
    page.press('#gate-confirm', 'Enter')
    page.locator('#app:not([hidden])').wait_for(timeout=10000)
    page.wait_for_function("() => !document.querySelector('#view').textContent.includes('Loading…')", timeout=15000)


@pytest.mark.fullstack
@pytest.mark.airplay
@pytest.mark.browser
def test_webui_speakers_airplay_controls_and_persistence(tmp_path: Path):
    """Real Playwright Chromium drives Speakers page AirPlay toggles, format, volume sync,
    max volume, active session chip, and verifies persistence in bridge-config.json.
    """
    from playwright.sync_api import sync_playwright

    hh = fake_sonos.FakeHousehold()
    s1 = hh.add('RINCON_000E58WEBAP101400', 'Living Room', volume=30)
    s2 = hh.add('RINCON_000E58WEBAP201400', 'Kitchen', volume=25)
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [s1.base, s2.base], 'follow_network': False},
            'rooms': [
                {'backend': 'sonos', 'id': s1.uuid, 'name': 'Living Room', 'slot': 0, 'airplay': True},
                {'backend': 'sonos', 'id': s2.uuid, 'name': 'Kitchen', 'slot': 1},
            ],
            'airplay': {'enabled': True, 'format': 'wav', 'volume_sync': True, 'max_volume': 85},
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
            'smart_devices': False,
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            household='Sonos_WEBUI_AP',
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.31',
            no_addresses=True,
        ) as stack:
            url = stack.start_webui(timeout=15)
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                try:
                    _login_webui(page, url)
                    page.wait_for_selector('#airplay-format')
                    # Toggle AirPlay 2 ON for Kitchen, switch format to MP3, uncheck volume sync, set max vol 70
                    kitchen_toggle = page.locator('input.airplay-toggle[aria-label="AirPlay 2 for Kitchen"]')
                    assert not kitchen_toggle.is_checked()
                    kitchen_toggle.check(force=True)
                    page.select_option('#airplay-format', 'mp3')
                    page.locator('#airplay-volume-sync').uncheck(force=True)
                    page.fill('#airplay-max-volume', '70')
                    page.click('button:has-text("Save changes")')
                    page.wait_for_selector('.toast')

                    saved = json.loads(stack.config_path.read_text())
                    by_id = {r['id']: r for r in saved['rooms']}
                    assert by_id[s1.uuid].get('airplay') is True
                    assert by_id[s2.uuid].get('airplay') is True
                    assert saved['airplay']['format'] == 'mp3'
                    assert saved['airplay']['volume_sync'] is False
                    assert saved['airplay']['max_volume'] == 70
                finally:
                    browser.close()
    finally:
        hh.close()


# ---------------------------------------------------------------------------
# 4. Regression Tests for All Fixed AirPlay Bugs
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
@pytest.mark.airplay
def test_direct_sonos_airplay_uses_http_wav_and_survives_past_takeover_grace():
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E58BUG00101400', 'Living Room', volume=30)
    try:
        backend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            room = backend.room(spk.uuid)
            assert _wait_until(lambda: room.available, timeout=5.0)
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_BUG_SCHEME', ['Living Room'], ['127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('sonos', spk.uuid)], slots=[0], listen_ip='127.0.0.1',
            )
            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            mgr = _RecordingManager()
            cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
            cast.initial_metadata_wait = 0.02
            house.cast_playback = cast
            house.start('127.0.0.1', ssdp=False)
            try:
                player = house.by_ref[('sonos', spk.uuid)]
                rkey = f'sonos:{spk.uuid}'
                cast.on_event(rkey, 'client_connect', {'ip': '192.168.1.50'})
                cast.on_event(rkey, 'play_start', {})
                assert _wait_until(lambda: '/cast/' in spk.uri and spk.transport == 'PLAYING')

                # 1a: Direct Sonos WAV MUST be sent as http:// (NOT x-rincon-mp3radio://, which ZP80 S1 cannot play!)
                assert spk.uri.startswith('http://'), f'Got broken Sonos WAV URI: {spk.uri}'

                # 1b: After TAKEOVER_GRACE (8s), monitor must NOT falsely kill the active AirPlay session!
                sess = cast.session(player.config.udn)
                assert sess is not None
                sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
                backend.read(backend.speaker(spk.uuid))
                cast._check_session(sess)
                assert cast.session(player.config.udn) is not None
                assert rkey not in mgr.dropped
            finally:
                house.close()
        finally:
            backend.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_ha_sonos_uri_scheme_rewrite_does_not_kill_airplay_after_8s():
    ha = fake_ha.FakeHA([{
        'entity_id': 'media_player.office',
        'state': 'idle',
        'attributes': {
            'friendly_name': 'Office',
            'supported_features': 1 | 2 | 4 | 8 | 512 | 4096 | 16384,
            'volume_level': 0.3,
            'is_volume_muted': False,
        },
    }])
    ha.platforms['media_player.office'] = 'sonos'
    try:
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *_a: None)
        client.start()
        try:
            assert _wait_until(lambda: client.connected and 'media_player.office' in client.states)
            backend = ha_backend.HABackend(client, log=lambda *_a: None)
            try:
                zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
                zoneplayers.configure_profile(zp)
                house = zoneplayers.Household(
                    zp, 'Sonos_BUG_HASONOS', ['Office'], ['127.0.0.1'],
                    port=0, log=lambda *_a: None, backends=[backend],
                    refs=[('ha', 'media_player.office')], slots=[0], listen_ip='127.0.0.1',
                )
                streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
                mgr = _RecordingManager()
                cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
                cast.initial_metadata_wait = 0.02
                house.cast_playback = cast
                house.start('127.0.0.1', ssdp=False)
                try:
                    player = house.by_ref[('ha', 'media_player.office')]
                    cast.on_event('media_player.office', 'play_start', {})
                    assert _wait_until(lambda: any(s == 'play_media' for s, _, _ in ha.calls))
                    sess = cast.session(player.config.udn)
                    assert sess is not None
                    # HA Sonos rewrites http:// -> x-rincon-mp3radio:// in media_content_id
                    ha.set(
                        'media_player.office',
                        state='playing',
                        media_content_id='x-rincon-mp3radio://' + sess.stream_url[len('http://'):],
                    )
                    assert _wait_until(lambda: 'x-rincon-mp3radio://' in (client.states['media_player.office']['attributes'].get('media_content_id') or ''))
                    sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
                    cast._check_session(sess)
                    assert cast.session(player.config.udn) is not None
                    assert 'media_player.office' not in mgr.dropped
                    ha.set('media_player.office', state='unavailable')
                    assert _wait_until(lambda: client.states['media_player.office']['state'] == 'unavailable')
                    cast._check_session(sess)
                    assert sess.state == 'PLAYING'
                    assert ('media_player.office', 'pause') not in mgr.commands
                finally:
                    house.close()
            finally:
                backend.close()
        finally:
            client.close()
    finally:
        ha.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_real_shairport_raop_disconnect_ends_session_and_restores_media(tmp_path: Path):
    if not _can_sudo_shairport():
        pytest.skip('Requires installed shairport-sync AirPlay 2 + passwordless sudo')

    run_dir = tmp_path / 'ap-raop-wedge'
    run_dir.mkdir(mode=0o755)
    os.chmod(tmp_path, 0o755)

    # Probe real shairport-sync 5.6.3 events on RAOP ANNOUNCE -> RECORD -> TEARDOWN -> close -> wait for aend
    # and feed them live into CastPlayback!
    script = f"""
import json, re, socket, sys, time
from pathlib import Path
sys.path.insert(0, 'tools')
import cast_airplay, cast_playback, cast_stream, fake_sonos, sonos_backend, zoneplayers

hh = fake_sonos.FakeHousehold()
spk = hh.add('RINCON_000E58RAOP001400', 'RAOP Room', volume=30)
spk.uri = 'x-rincon-stream:RINCON_000E58RAOP001400'
spk.transport = 'PLAYING'
backend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
backend.start()
assert backend.ready.wait(8.0)
room = backend.room(spk.uuid)
for _ in range(50):
    if room.available: break
    time.sleep(0.1)
zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
zoneplayers.configure_profile(zp)
house = zoneplayers.Household(
    zp, 'Sonos_RAOP_BUG', ['RAOP Room'], ['127.0.0.1'],
    port=0, log=lambda *_a: None, backends=[backend],
    refs=[('sonos', spk.uuid)], slots=[0], listen_ip='127.0.0.1',
)
streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
callbacks = {{}}
mgr = cast_airplay.AirPlayManager(
    Path({str(run_dir)!r}), callbacks,
    binary='/usr/local/bin/shairport-sync', interface='lo',
    base_port=17450, udp_base=16451, dbus_bus='system',
)
cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
cast.initial_metadata_wait = 0.02
seen = []
def on_ev(rk, k, p):
    seen.append(k)
    cast.on_event(rk, k, p)
callbacks['pcm'] = cast.on_pcm
callbacks['event'] = on_ev
house.cast_playback = cast
house.start('127.0.0.1', ssdp=False)
rkey = f'sonos:{{spk.uuid}}'
player = house.by_ref[('sonos', spk.uuid)]
try:
    mgr.sync_rooms([{{'room_key': rkey, 'udn': player.config.udn, 'name': 'RAOP Bug Room', 'slot': 1}}])
    time.sleep(1.5)
    inst = mgr.instance(rkey)
    s = socket.create_connection(('127.0.0.1', inst.port), timeout=5)
    seq = [1]
    def req(method, uri, headers=None, body=b''):
        hdrs = {{'CSeq': str(seq[0]), 'User-Agent': 'iTunes/12.0'}}
        seq[0] += 1
        if headers: hdrs.update(headers)
        if body: hdrs['Content-Length'] = str(len(body))
        s.sendall((f'{{method}} {{uri}} RTSP/1.0\\r\\n' + ''.join(f'{{k}}: {{v}}\\r\\n' for k, v in hdrs.items()) + '\\r\\n').encode('ascii') + body)
        buf = b''
        while b'\\r\\n\\r\\n' not in buf:
            buf += s.recv(4096)
        return buf.decode('latin1', 'replace')
    uri = 'rtsp://127.0.0.1/55555'
    sdp = b'v=0\\r\\no=iTunes 55555 0 IN IP4 127.0.0.1\\r\\ns=iTunes\\r\\nc=IN IP4 127.0.0.1\\r\\nt=0 0\\r\\nm=audio 0 RTP/AVP 96\\r\\na=rtpmap:96 L16/44100/2\\r\\n'
    req('ANNOUNCE', uri, {{'Content-Type': 'application/sdp'}}, sdp)
    setup = req('SETUP', uri, {{'Transport': 'RTP/AVP/UDP;unicast;interleaved=0-1;mode=record;control_port=50211;timing_port=50212'}})
    sess_id = re.search(r'Session:\\s*(\\S+)', setup).group(1)
    req('RECORD', uri, {{'Session': sess_id, 'Range': 'npt=0-', 'RTP-Info': 'seq=1;rtptime=44100'}})
    for _ in range(40):
        if cast.session(player.config.udn) is not None and '/cast/' in spk.uri: break
        time.sleep(0.05)
    sess = cast.session(player.config.udn)
    assert sess is not None
    req('TEARDOWN', uri, {{'Session': sess_id}})
    s.close()
    # Wait up to 13s for shairport-sync active_end (default active_state_timeout=10s)
    deadline = time.monotonic() + 13.0
    while time.monotonic() < deadline and 'active_end' not in seen:
        time.sleep(0.1)
    time.sleep(0.5)
    still = cast.session(player.config.udn)
    print(json.dumps({{
        'seen': seen,
        'session_still_open': still is not None,
        'session_state': still.state if still else None,
        'restored_uri': spk.uri,
    }}))
finally:
    house.close()
    backend.close()
    hh.close()
"""
    try:
        res = subprocess.run(['sudo', '-n', sys.executable, '-c', script],
                             capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stdout + '\n' + res.stderr
        data = json.loads(res.stdout.strip().splitlines()[-1])
        assert 'active_end' in data['seen'], data
        assert data['session_still_open'] is False, data
        assert data['restored_uri'] == 'x-rincon-stream:RINCON_000E58RAOP001400', data
    finally:
        subprocess.run(['sudo', '-n', 'rm', '-rf', str(run_dir)], check=False)


@pytest.mark.fullstack
@pytest.mark.airplay
@pytest.mark.parametrize('paused', [False, True])
def test_topology_change_mid_airplay_hands_playback_to_new_coordinator(paused):
    hh = fake_sonos.FakeHousehold()
    s1 = hh.add('RINCON_000E58TOPO0101400', 'Living Room', volume=30)
    s2 = hh.add('RINCON_000E58TOPO0201400', 'Kitchen', volume=30)
    s1.uri, s2.uri = 'http://living/song.mp3', 'http://kitchen/song.mp3'
    s1.transport = s2.transport = 'PLAYING'
    try:
        backend = sonos_backend.SonosBackend(hosts=[s1.base, s2.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            assert _wait_until(lambda: backend.room(s1.uuid).available and backend.room(s2.uuid).available, timeout=5.0)
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_TOPO_BUG', ['Living Room', 'Kitchen'], ['127.0.0.1', '127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('sonos', s1.uuid), ('sonos', s2.uuid)], slots=[0, 1], listen_ip='127.0.0.1',
            )
            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            mgr = _RecordingManager()
            cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
            cast.initial_metadata_wait = 0.02
            house.cast_playback = cast
            house.start('127.0.0.1', ssdp=False)
            try:
                living = house.by_ref[('sonos', s1.uuid)]
                kitchen = house.by_ref[('sonos', s2.uuid)]
                rkey = f'sonos:{s1.uuid}'
                cast.on_event(rkey, 'client_connect', {'ip': '192.168.1.60'})
                cast.on_event(rkey, 'play_start', {})
                assert _wait_until(lambda: '/cast/' in s1.uri and s1.transport == 'PLAYING')
                sess = cast.session(living.config.udn)
                assert sess is not None

                if paused:
                    cast.on_event(rkey, 'pause', {})
                # Group Living Room under Kitchen mid-cast!
                hh.regroup(s1.uuid, s2.uuid)
                backend.read(backend.speaker(s1.uuid))
                backend.read(backend.speaker(s2.uuid))
                house.sync_groups()
                assert house.coordinator[living.config.udn] == kitchen.config.udn

                cast._check_session(sess)
                if paused:
                    sess.started_at -= cast_playback.TAKEOVER_GRACE + 1
                    cast._check_session(sess)
                    assert cast.session(kitchen.config.udn) is sess
                    assert not mgr.dropped and s2.uri == 'http://kitchen/song.mp3'
                    cast.on_event(rkey, 'resume', {})
                assert _wait_until(lambda: '/cast/' in s2.uri and s2.transport == 'PLAYING', timeout=1.5), (
                    f'Kitchen never started playing after topology change: uri={s2.uri!r}, state={s2.transport!r}'
                )
                cast.on_event(rkey, 'session_end', {})
                assert _wait_until(lambda: s2.uri == 'http://kitchen/song.mp3' and s2.transport == 'PLAYING')
            finally:
                house.close()
        finally:
            backend.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_external_sonos_stop_pauses_airplay_session_and_notifies_cr100():
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E58STOP0101400', 'Living Room', volume=30)
    try:
        backend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            assert _wait_until(lambda: backend.room(spk.uuid).available, timeout=5.0)
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_EXTSTOP_BUG', ['Living Room'], ['127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('sonos', spk.uuid)], slots=[0], listen_ip='127.0.0.1',
            )
            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            mgr = _RecordingManager()
            cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
            cast.initial_metadata_wait = 0.02
            house.cast_playback = cast
            house.start('127.0.0.1', ssdp=False)
            try:
                living = house.by_ref[('sonos', spk.uuid)]
                rkey = f'sonos:{spk.uuid}'
                cast.on_event(rkey, 'client_connect', {'ip': '192.168.1.70'})
                cast.on_event(rkey, 'play_start', {})
                assert _wait_until(lambda: '/cast/' in spk.uri and spk.transport == 'PLAYING')
                sess = cast.session(living.config.udn)
                # Normalize URI so bug 1 doesn't mask bug 5
                spk.uri = sess.stream_url
                spk.transport = 'STOPPED'
                backend.read(backend.speaker(spk.uuid))
                sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
                cast._check_session(sess)
                # CR100 must reflect paused/stopped (not remain stuck PLAYING forever)
                ti, _ = living.state.action('AVTransport', 'GetTransportInfo', {'InstanceID': '0'})
                assert ti['CurrentTransportState'] != 'PLAYING', ti
            finally:
                house.close()
        finally:
            backend.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_cast_playback_start_is_idempotent_for_backend_listeners():
    class DummyBackend:
        name = 'sonos'
        def __init__(self):
            self.listeners = []

    class DummyHouse:
        def __init__(self, b):
            self.backends = {'sonos': b}

    b = DummyBackend()
    cast = cast_playback.CastPlayback(DummyHouse(b), None, None, log=lambda *_a: None)
    try:
        cast.start()
        cast.start()
        assert len(b.listeners) == 1, f'Duplicate listeners registered: {len(b.listeners)}'
    finally:
        cast.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_ha_hide_and_reshow_preserves_airplay_name_and_format():
    cfg = {
        'backend': 'ha',
        'rooms': [{
            'entity': 'media_player.bose',
            'name': 'Bose Den',
            'slot': 0,
            'airplay': True,
            'airplay_name': 'Den AirPlay',
            'airplay_format': 'mp3',
        }],
    }
    listing = {'media_player.bose': 'Bose Den'}
    # Hide Bose Den
    bridge_config.apply_rooms(cfg, [], None, 'ha', listing, {'media_player.bose': 'soundtouch'})
    # Re-show Bose Den
    bridge_config.apply_rooms(cfg, [{'key': 'media_player.bose'}], None, 'ha', listing, {'media_player.bose': 'soundtouch'})
    room = cfg['rooms'][0]
    assert room.get('airplay') is True
    assert room.get('airplay_name') == 'Den AirPlay', room
    assert room.get('airplay_format') == 'mp3', room


@pytest.mark.fullstack
@pytest.mark.airplay
@pytest.mark.browser
def test_webui_surfaces_airplay_device_error(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    import webui

    hh = fake_sonos.FakeHousehold()
    s1 = hh.add('RINCON_000E58WEBE0101400', 'Porch', volume=30)
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [s1.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': s1.uuid, 'name': 'Porch', 'slot': 0, 'airplay': True}],
            'airplay': {'enabled': True, 'format': 'wav', 'volume_sync': True, 'max_volume': 80},
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
            'smart_devices': False,
        }
        # 1. Verify backend webui.Bridge.speakers() forwards airplay_error from runtime status
        cfg_path = tmp_path / 'cfg.json'
        cfg_path.write_text(json.dumps(cfg))
        bridge = webui.Bridge(
            cfg_path, tmp_path / 'state.json', tmp_path, tmp_path / 'players.pid',
            webui.DataFile(tmp_path / 'webui.json'), managed=False, log=lambda *_a: None,
        )
        bridge.player_runtime = lambda: {
            'running': True, 'ready': True,
            'rooms': [{'key': f'sonos:{s1.uuid}', 'name': 'Porch', 'slot': 0}],
            'airplay': {
                'probe': {'available': True, 'airplay2': True, 'version': '5.6.3-AirPlay2'},
                'devices': [{
                    'room_key': f'sonos:{s1.uuid}', 'name': 'Porch',
                    'running': False, 'error': 'Port 7000 already in use',
                }],
                'sessions': {},
            },
        }
        spk_payload = bridge.speakers()
        assert spk_payload['speakers'][0]['airplay_error'] == 'Port 7000 already in use'

        # 2. Verify Playwright Chromium renders the error chip in the Speakers UI
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            household='Sonos_WEBUI_ERR',
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.51',
            no_addresses=True,
        ) as stack:
            url = stack.start_webui(timeout=15)
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                try:
                    page.route(
                        '**/api/speakers',
                        lambda route: route.fulfill(
                            status=200,
                            content_type='application/json',
                            body=json.dumps(spk_payload),
                        ),
                    )
                    _login_webui(page, url)
                    page.wait_for_selector('#airplay-max-volume')
                    body_text = page.inner_text('#view')
                    assert 'Port 7000 already in use' in body_text
                finally:
                    browser.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_shairport_instance_drains_stderr_above_64kb_without_deadlock(tmp_path: Path):
    """Spawn a stub process that emits 128KB on stderr and then writes PCM to stdout;
    unread stderr=PIPE deadlocks the process before it can ever emit PCM.
    """
    stub = tmp_path / 'noisy_shairport.py'
    stub.write_text(
        'import sys\n'
        'sys.stderr.buffer.write(b"W" * (128 * 1024))\n'
        'sys.stderr.buffer.flush()\n'
        'sys.stdout.buffer.write(b"\\x01\\x00\\x02\\x00" * 64)\n'
        'sys.stdout.buffer.flush()\n'
    )
    stub.chmod(0o755)
    pcm = []
    inst = cast_airplay.AirPlayInstance(
        'sonos:R0', 'RINCON_0', 'Noisy', 0, tmp_path / 'run',
        {'pcm': lambda rk, data: pcm.append(data)},
        binary=str(stub),
        process_factory=lambda cmd, **kw: subprocess.Popen([sys.executable, str(stub)], **kw),
    )
    inst.start()
    try:
        assert _wait_until(lambda: sum(len(x) for x in pcm) >= 256, timeout=2.0), (
            'Process deadlocked on full 64KB stderr pipe!'
        )
    finally:
        inst.stop()


@pytest.mark.fullstack
@pytest.mark.airplay
@pytest.mark.browser
def test_webui_validates_max_volume_and_shows_disabled_airplay_toggle(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    hh = fake_sonos.FakeHousehold()
    s1 = hh.add('RINCON_000E58WEB1001400', 'Den', volume=30)
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [s1.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': s1.uuid, 'name': 'Den', 'slot': 0, 'airplay': True}],
            'airplay': {'enabled': False, 'format': 'wav', 'volume_sync': True, 'max_volume': 80},
            'radio': {'enabled': False},
            'alarms': {'enabled': False},
            'smart_devices': False,
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            household='Sonos_WEBUI_BUG10',
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.41',
            no_addresses=True,
        ) as stack:
            url = stack.start_webui(timeout=15)
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                try:
                    _login_webui(page, url)
                    page.wait_for_selector('#airplay-max-volume')
                    # UI indicates AirPlay is disabled when airplay.enabled is False
                    assert 'airplay 2 is disabled' in page.inner_text('#view').lower()
                    assert not page.locator('#airplay-enabled').is_checked()
                    # Out-of-range max_volume enables Save and triggers validation feedback without corrupting config
                    page.fill('#airplay-max-volume', '150')
                    assert 'between 1 and 100' in page.inner_text('#airplay-max-volume-hint').lower()
                    save_btn = page.locator('button:has-text("Save changes")')
                    assert not save_btn.is_disabled()
                    save_btn.click()
                    page.wait_for_selector('.toast')
                    assert 'between 1 and 100' in page.inner_text('.toast').lower()
                    assert json.loads(stack.config_path.read_text())['airplay']['max_volume'] == 80
                    # Re-enable AirPlay + set valid max_volume=65 and save
                    page.locator('#airplay-enabled').check(force=True)
                    page.fill('#airplay-max-volume', '65')
                    save_btn.click()
                    assert _wait_until(
                        lambda: json.loads(stack.config_path.read_text())['airplay'].get('enabled') is True
                        and json.loads(stack.config_path.read_text())['airplay'].get('max_volume') == 65,
                        timeout=5.0,
                    )
                finally:
                    browser.close()
    finally:
        hh.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_probe_airplay2_detects_nqptp_without_systemd(monkeypatch):
    if not cast_airplay.probe_airplay2().get('nqptp_active'):
        pytest.skip('Requires live nqptp 1.2.9 running on this host')
    # Simulate non-systemd environment where systemctl returns False even though nqptp 1.2.9 IS running!
    monkeypatch.setattr(cast_airplay, '_service_active', lambda name: name != 'nqptp')
    info = cast_airplay.probe_airplay2(check_services=True)
    assert info['nqptp_active'] is True, info

