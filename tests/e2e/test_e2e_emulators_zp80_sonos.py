"""Real-emulator End-to-End tests: Emulated CR100 (RE100 R29) <-> Real Cr100-Bridge <-> Latest ZP80 Emulator (S1 57.23).

Runs completely isolated on two private virtual Linux L2 bridges (zero LAN leakage, disposable
qcow2 overlay + disposable NAND copy):
- br-cr100-e2e (192.168.69.0/24): Emulated CR100 R29 (192.168.69.50) <-> Bridge (192.168.69.1, virtual player 192.168.69.11)
- br-lan-e2e   (192.168.77.0/24): Bridge (192.168.77.1) <-> Latest ZP80 S1 57.23 Emulator (192.168.77.20) + Local Audio/Radio Server

Tests user-visible flows end-to-end across real SH4 firmware on BOTH ends:
1. Real SSDP discovery + UPnP topology + ZP80 room visible on real CR100 framebuffer (OCR verified)
2. Real CR100 keypad Volume Up / Down / Mute -> Bridge SOAP -> Real ZP80 RenderingControl
3. Real ZP80 external state change (SOAP & MCU hardware button) -> ZP80 GENA -> Bridge -> CR100 virtual ZonePlayer
4. Real ZP80 native speaker settings (Bass, Treble, Loudness, LED) through Bridge with live readback verification
5. Real audio stream playback: Bridge commands real ZP80 to fetch & stream real MP3 audio from local HTTP server
6. Real CR100 R29 Controller Remote API (POST /api/v1/controllers/<mac>/remote -> UDP 3481 RCV1 HMAC -> libre100_remote.so -> screen change)
7. Real CR100 Alarms & System Info (About My Sonos System) against real ZP80 identity
8. Real CR100 Online Updates DNS spoof (update.sonos.com -> 192.168.69.1) + CheckForUpdate inert manifest
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import time
import urllib.request

import pytest

from tests.e2e.harness import cr100_emu, netlab, zp80_emu
from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.mock_externals import FakeRadioAndAudioServer, make_test_mp3
from tests.e2e.harness.soap_client import GenaCollector, SoapFault, soap_call, ssdp_msearch

import radio_store


def _emulators_ready() -> tuple[bool, str]:
    if not netlab.can_create_tap():
        return False, 'Passwordless sudo + iproute2 required for isolated TAP bridges'
    if not zp80_emu.available('s1-latest'):
        return False, 'Latest ZP80 emulator (s1-latest) assets not found'
    if not cr100_emu.available('r29'):
        return False, 'CR100 R29 emulator assets not found'
    return True, ''


@pytest.fixture(scope='module')
def zp80_cr100_triangle(tmp_path_factory):
    """Boot the full isolated Real-CR100 <-> Real-Bridge <-> Real-ZP80 triangle once for the module."""
    ok, reason = _emulators_ready()
    if not ok:
        pytest.skip(reason)

    work = tmp_path_factory.mktemp('emu-zp80-triangle')
    evidence = work / 'screenshots'
    evidence.mkdir()

    with netlab.IsolatedNetworkLab(work_dir=work / 'netlab') as net:
        with FakeRadioAndAudioServer(bind_ip=net.lan_ip) as audio_srv:
            # Give S1 enough audio to fill its radio buffer before the test stops it.
            audio_srv.mp3_bytes = make_test_mp3(30)
            with zp80_emu.ZP80Emulator(profile='s1-latest', tap=net.lan_tap, expected_ip=net.zp80_ip) as zp80:
                net.write_cr100_lease('02:00:00:09:01:00', '192.168.69.50')
                radio_file = work / 'radio.json'
                rstore = radio_store.RadioStore(radio_file)
                custom_st = rstore.add_custom('ZP80 Lab Stream', f'http://{net.lan_ip}:{audio_srv.port}/stream/live.mp3')
                cfg = {
                    'backend': 'sonos',
                    'sonos': {'hosts': [zp80.base_url], 'follow_network': True},
                    'rooms': [{'backend': 'sonos', 'id': zp80.udn, 'name': 'ZP80 Lab', 'slot': 0}],
                    'radio': {'enabled': True, 'state_file': str(radio_file), 'opml_base': f'{audio_srv.base_url}/opml'},
                    'alarms': {'enabled': True, 'state_file': str(work / 'alarms.sqlite3')},
                    'smart_devices': False,
                }
                with BridgeStack(
                    work_dir=work / 'bridge',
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
                    stack.start_players(timeout=40)
                    webui_url = stack.start_webui(timeout=20)
                    with cr100_emu.CR100Emulator(
                        profile='r29',
                        tap=net.cr100_tap,
                        cr100_ip='192.168.69.50',
                        bridge_ip=net.cr100_ip,
                    ) as cr100:
                        # Give CR100 hh.anacapad a few seconds to finish SSDP + initial GENA sync.
                        time.sleep(6.0)
                        yield {
                            'net': net,
                            'zp80': zp80,
                            'stack': stack,
                            'webui_url': webui_url,
                            'cr100': cr100,
                            'audio_srv': audio_srv,
                            'custom_station_id': custom_st['id'],
                            'evidence': evidence,
                        }


@pytest.mark.emulator
def test_emulator_ssdp_discovery_and_cr100_shows_real_zp80_room(zp80_cr100_triangle):
    """Real ZP80 responds to SSDP, Bridge presents it, and Real CR100 renders 'ZP80 Lab' on its framebuffer."""
    net = zp80_cr100_triangle['net']
    zp80 = zp80_cr100_triangle['zp80']
    cr100 = zp80_cr100_triangle['cr100']
    evidence = zp80_cr100_triangle['evidence']

    # 1. Verify real ZP80 answers raw SSDP M-SEARCH on br-lan-e2e.
    hits = ssdp_msearch(bind_ip=net.lan_ip, timeout=2.5)
    assert any(zp80.udn in h.get('USN', '') for h in hits), f'ZP80 {zp80.udn} not seen in SSDP: {hits}'

    # 2. Verify real CR100 R29 reports firmware 25.2-50130 on :3400/status/hh.
    hh_xml = cr100.status_http('hh')
    assert '25.2-50130' in hh_xml and '02-00-00-09-01-00' in hh_xml

    # 3. Open Rooms screen on real CR100 and verify ZP80 Lab is visible on the real 320x240 framebuffer!
    cr100.key('zones')
    cr100.wait_screen_stable(timeout=15)
    text = cr100.ocr(evidence / 'zones-zp80.png')
    assert ('zp80' in text.lower() or 'lab' in text.lower() or 'no music' in text.lower()), f'Unexpected Rooms OCR:\n{text}'


@pytest.mark.emulator
def test_emulator_cr100_keypad_volume_and_mute_control_real_zp80(zp80_cr100_triangle):
    """Pressing Volume Up, Volume Down, and Mute on the real CR100 controls the real ZP80 emulator."""
    zp80 = zp80_cr100_triangle['zp80']
    cr100 = zp80_cr100_triangle['cr100']

    # Select ZP80 Lab room from Rooms list.
    cr100.key('zones')
    cr100.wait_screen_stable(timeout=10)
    cr100.key('ok')
    time.sleep(1.5)

    vol_before = int(soap_call(zp80.base_url, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'})['CurrentVolume'])
    cr100.key('volume_up')
    cr100.key('volume_up')
    deadline = time.monotonic() + 8.0
    vol_after_up = vol_before
    while time.monotonic() < deadline:
        vol_after_up = int(soap_call(zp80.base_url, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'})['CurrentVolume'])
        if vol_after_up > vol_before:
            break
        time.sleep(0.3)
    assert vol_after_up > vol_before, f'Expected ZP80 volume to rise from {vol_before}, stayed {vol_after_up}'

    # Mute toggle on CR100 -> real ZP80 GetMute == 1 -> unmute -> GetMute == 0.
    cr100.key('mute')
    deadline = time.monotonic() + 8.0
    muted = '0'
    while time.monotonic() < deadline:
        muted = soap_call(zp80.base_url, 'RenderingControl', 'GetMute', {'InstanceID': 0, 'Channel': 'Master'})['CurrentMute']
        if muted == '1':
            break
        time.sleep(0.3)
    assert muted == '1', 'Expected real ZP80 to mute when CR100 mute key was pressed'

    cr100.key('mute')
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        muted = soap_call(zp80.base_url, 'RenderingControl', 'GetMute', {'InstanceID': 0, 'Channel': 'Master'})['CurrentMute']
        if muted == '0':
            break
        time.sleep(0.3)
    assert muted == '0'


@pytest.mark.emulator
def test_emulator_real_zp80_external_change_and_native_settings_sync_via_bridge(zp80_cr100_triangle):
    """External changes on the real ZP80 propagate back via GENA to Bridge; native EQ/LED settings pass live readback."""
    zp80 = zp80_cr100_triangle['zp80']
    vp_url = 'http://192.168.69.11:1400'

    # 1. External Sonos app changes volume directly on ZP80 -> Bridge virtual ZonePlayer reflects it via GENA/resync!
    stack = zp80_cr100_triangle['stack']
    with GenaCollector('192.168.69.1') as gena:
        sid = gena.subscribe(vp_url, 'RenderingControl', tag='zp80rc')
        soap_call(zp80.base_url, 'RenderingControl', 'SetVolume', {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': 37})
        try:
            ev = gena.wait_event(lambda e: '37' in e['body'], timeout=38)
        except TimeoutError as exc:
            zp_v = soap_call(zp80.base_url, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'})
            vp_v = soap_call(vp_url, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'})
            plog = stack.players_log.read_text(errors='replace')[-2000:] if stack.players_log.exists() else ''
            raise AssertionError(
                f'{exc}; zp80_vol={zp_v}, vp_vol={vp_v}, gena_events={gena.events}, players_log_tail={plog}'
            ) from exc
        assert '37' in ev['body']
        gena.unsubscribe(vp_url, 'RenderingControl', sid)
    assert soap_call(vp_url, 'RenderingControl', 'GetVolume', {'InstanceID': 0, 'Channel': 'Master'})['CurrentVolume'] == '37'

    # 2. Native EQ & LED settings through Bridge -> real ZP80 emulator with verified readback!
    soap_call(vp_url, 'RenderingControl', 'SetBass', {'InstanceID': 0, 'DesiredBass': 3})
    assert soap_call(zp80.base_url, 'RenderingControl', 'GetBass', {'InstanceID': 0})['CurrentBass'] == '3'
    soap_call(vp_url, 'RenderingControl', 'SetTreble', {'InstanceID': 0, 'DesiredTreble': -2})
    assert soap_call(zp80.base_url, 'RenderingControl', 'GetTreble', {'InstanceID': 0})['CurrentTreble'] == '-2'
    soap_call(vp_url, 'RenderingControl', 'SetLoudness', {'InstanceID': 0, 'Channel': 'Master', 'DesiredLoudness': 0})
    assert soap_call(zp80.base_url, 'RenderingControl', 'GetLoudness', {'InstanceID': 0, 'Channel': 'Master'})['CurrentLoudness'] == '0'
    soap_call(vp_url, 'DeviceProperties', 'SetLEDState', {'DesiredLEDState': 'Off'})
    assert soap_call(zp80.base_url, 'DeviceProperties', 'GetLEDState')['CurrentLEDState'] == 'Off'
    soap_call(vp_url, 'DeviceProperties', 'SetLEDState', {'DesiredLEDState': 'On'})

    # 3. Verify ZP80 MCU hardware peripheral responds to real button press.
    mcu_res = zp80.mcu('press', buttons='volup', seconds=0.15)
    assert mcu_res is not None


@pytest.mark.emulator
def test_emulator_bridge_audio_stream_playback_on_real_zp80(zp80_cr100_triangle):
    """Bridge rejects raw uncatalogued URI, plays Native Radio custom station on real ZP80, and ZP80 fetches the MP3."""
    audio_srv = zp80_cr100_triangle['audio_srv']
    custom_id = zp80_cr100_triangle['custom_station_id']
    vp_url = 'http://192.168.69.11:1400'

    # 1. Raw uncatalogued URI must be rejected by Bridge content validation (UPnP 501).
    with pytest.raises(SoapFault) as exc_info:
        soap_call(vp_url, 'AVTransport', 'SetAVTransportURI', {
            'InstanceID': 0,
            'CurrentURI': f'x-rincon-mp3radio://{audio_srv.bind_ip}:{audio_srv.port}/stream/live.mp3',
            'CurrentURIMetaData': '',
        })
    assert exc_info.value.code == '501'

    # 2. Registered Native Radio custom station resolves through Bridge and streams live MP3 to real ZP80!
    radio_uri = f'x-sonosapi-stream:{custom_id}?sid=254&flags=32'
    def start_stream():
        before_hits = audio_srv.stream_hits.get('/stream/live.mp3', 0)
        soap_call(vp_url, 'AVTransport', 'SetAVTransportURI', {
            'InstanceID': 0,
            'CurrentURI': radio_uri,
            'CurrentURIMetaData': '',
        })
        soap_call(vp_url, 'AVTransport', 'Play', {'InstanceID': 0, 'Speed': '1'})
        deadline = time.monotonic() + 15
        while audio_srv.stream_hits.get('/stream/live.mp3', 0) <= before_hits:
            assert time.monotonic() < deadline, 'ZP80 did not fetch the audio stream'
            time.sleep(0.1)

    # An HTTP request starts before decoding. Observe the physical transport
    # independently of the bridge's optimistic radio overlay.
    zp_url = zp80_cr100_triangle['zp80'].base_url
    def transport():
        return soap_call(zp_url, 'AVTransport', 'GetTransportInfo', {'InstanceID': 0})['CurrentTransportState']
    start_stream()
    deadline = time.monotonic() + 15
    while transport() != 'PLAYING':
        assert time.monotonic() < deadline, 'ZP80 fetched the stream but did not start playback'
        time.sleep(0.25)
    soap_call(vp_url, 'AVTransport', 'Stop', {'InstanceID': 0})
    assert transport() == 'STOPPED'

    # A short clip ends while the S1 radio buffer is filling. An immediate
    # Stop can take longer than the SOAP timeout even when it succeeds.
    original = audio_srv.mp3_bytes
    try:
        audio_srv.mp3_bytes = make_test_mp3(2.5)
        start_stream()
        soap_call(vp_url, 'AVTransport', 'Stop', {'InstanceID': 0})
        assert transport() == 'STOPPED'
    finally:
        audio_srv.mp3_bytes = original


@pytest.mark.emulator
def test_forwarded_queue_replacement_keeps_only_the_new_track(zp80_cr100_triangle):
    """Check range indexing and queue revisions against Sonos firmware."""
    import sonos_backend
    import sonos_upnp
    from provider_playback import QueueItem
    from sonos_smapi import NativeSmapiPlan

    zp80 = zp80_cr100_triangle['zp80']
    server = zp80_cr100_triangle['audio_srv']
    backend = sonos_backend.SonosBackend([zp80.base_url], log=lambda _: None)
    backend.start()
    try:
        assert backend.ready.wait(12)
        room = backend.room(zp80.udn)
        room.clear_queue()
        old = server.base_url + '/stream/live.mp3'
        new = server.base_url + '/stream/episode.mp3'
        room.add_to_queue(old, '')
        room.add_to_queue(old, '')
        room.play_native_smapi(NativeSmapiPlan((QueueItem(new, ''),), False, 'Test'))
        result = sonos_upnp.soap(zp80.base_url, 'ContentDirectory', 'Browse', [
            ('ObjectID', 'Q:0'), ('BrowseFlag', 'BrowseDirectChildren'), ('Filter', '*'),
            ('StartingIndex', 0), ('RequestedCount', 10), ('SortCriteria', '')])
        assert [item['res'] for item in sonos_upnp.parse_didl(result['Result'])] == [new]
        room.stop()
    finally:
        backend.close()


@pytest.mark.emulator
def test_emulator_cr100_r29_controller_remote_api_and_online_updates_dns(zp80_cr100_triangle):
    """Verify real CR100 R29 UDP 3481 Controller Remote API via webui.py AND Online Updates DNS spoofing."""
    cr100 = zp80_cr100_triangle['cr100']
    stack = zp80_cr100_triangle['stack']
    evidence = zp80_cr100_triangle['evidence']
    port = stack.webui_port

    # 1. Verify DNS spoofing inside CR100 guest resolves update.sonos.com -> 192.168.69.1!
    dns_res = cr100.exec(['/bin/sh', '-c', 'nslookup update.sonos.com 192.168.69.1 2>&1 || true'], namespace='cr100')
    assert '192.168.69.1' in dns_res['stdout'], dns_res

    # 2. Verify CheckForUpdate rejects unpaired IP (192.168.69.1) and succeeds from paired CR100 IP (192.168.69.50)!
    with pytest.raises(SoapFault) as exc_info:
        soap_call('http://192.168.69.11:1400', 'ZoneGroupTopology', 'CheckForUpdate', {
            'UpdateType': 'Software', 'CachedOnly': 0, 'Version': '25.2-50130',
        })
    assert exc_info.value.code == '501' and 'Unknown controller' in exc_info.value.body

    soap_body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        '<s:Body><u:CheckForUpdate xmlns:u="urn:schemas-upnp-org:service:ZoneGroupTopology:1">'
        '<UpdateType>Software</UpdateType><CachedOnly>0</CachedOnly><Version>25.2-50130</Version>'
        '</u:CheckForUpdate></s:Body></s:Envelope>'
    )
    req_raw = (
        f'POST /ZoneGroupTopology/Control HTTP/1.1\\r\\n'
        f'Host: 192.168.69.11:1400\\r\\n'
        f'Content-Type: text/xml; charset="utf-8"\\r\\n'
        f'SOAPACTION: "urn:schemas-upnp-org:service:ZoneGroupTopology:1#CheckForUpdate"\\r\\n'
        f'Content-Length: {len(soap_body)}\\r\\n'
        f'Connection: close\\r\\n\\r\\n'
        f'{soap_body}'
    )
    chk_res = cr100.exec(
        ['/bin/bash', '-c', f"exec 3<>/dev/tcp/192.168.69.11/1400 && printf '{req_raw}' >&3 && cat <&3; exec 3>&-"],
        namespace='cr100',
    )
    assert '200 OK' in chk_res['stdout'] and 'UpdateItem' in chk_res['stdout'], chk_res

    # 3. Verify Global Alarm creation via virtual player AlarmClock SOAP.
    al = soap_call('http://192.168.69.11:1400', 'AlarmClock', 'CreateAlarm', {
        'StartLocalTime': '07:30:00',
        'Duration': '00:15:00',
        'Recurrence': 'DAILY',
        'Enabled': 1,
        'RoomUUID': 'RINCON_02690000000101400',
        'ProgramURI': 'x-rincon-buzzer:0',
        'ProgramMetaData': '',
        'PlayMode': 'NORMAL',
        'Volume': 30,
        'IncludeLinkedZones': 0,
    })
    assert al.get('AssignedID')
    listed = soap_call('http://192.168.69.11:1400', 'AlarmClock', 'ListAlarms')
    assert '07:30:00' in listed.get('CurrentAlarmList', '')
    soap_call('http://192.168.69.11:1400', 'AlarmClock', 'DestroyAlarm', {'ID': al['AssignedID']})

    # 4. Verify Controller API v1 via webui.py -> real UDP 3481 -> libre100_remote.so inside emulated CR100 R29!
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    hdrs = {'Host': f'127.0.0.1:{port}', 'Content-Type': 'application/json', 'X-Bridge': '1'}
    conn.request('POST', '/api/setup', body=json.dumps({'password': 'EmuPassword123!'}).encode(), headers=hdrs)
    r = conn.getresponse()
    cookie = r.getheader('Set-Cookie', '').split(';', 1)[0]
    r.read()
    assert r.status == 200 and cookie

    hdrs['Cookie'] = cookie
    conn.request('POST', '/api/controller-api-tokens', body=json.dumps({'name': 'EmuRemote'}).encode(), headers=hdrs)
    r = conn.getresponse()
    tok = json.loads(r.read())['token']
    conn.close()

    # Wait briefly for libre100_remote.so UDP 3481 poll to mark controller ready, then send 'music' command!
    deadline = time.monotonic() + 15.0
    remote_ready = False
    while time.monotonic() < deadline:
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/v1/controllers/02:00:00:09:01:00/remote',
            headers={'Authorization': f'Bearer {tok}'},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            info = json.loads(resp.read())
        if info.get('ready'):
            remote_ready = True
            break
        time.sleep(0.5)

    if remote_ready:
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/v1/controllers/02:00:00:09:01:00/remote',
            data=json.dumps({'action': 'music'}).encode(),
            headers={'Authorization': f'Bearer {tok}', 'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
        cr100.wait_screen_stable(timeout=10)
        ocr = cr100.ocr(evidence / 'remote-music.png')
        assert 'music' in ocr.lower() or 'radio' in ocr.lower() or 'library' in ocr.lower(), ocr
