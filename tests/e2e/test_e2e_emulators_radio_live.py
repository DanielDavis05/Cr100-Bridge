"""Real-emulator End-to-End tests for Native Radio against the REAL live RadioTime API
(https://opml.radiotime.com) and REAL Zippopotam API (https://api.zippopotam.us):

1. Real Sonos ZP80 S1 (57.23):
   - Live RadioTime HTTPS station proactively proxied via RadioPlayback + RadioTranscoder -> ZP80 S1 PLAYING
   - SonosRoom.play_radio() rewrites http:// -> x-rincon-mp3radio://, sending Icy-MetaData: 1 and
     extracting <r:streamContent>Miles Davis - So What</r:streamContent> on real ZP80 S1
   - Direct http:// AAC ADTS playback via SonosRoom.play_radio() -> ZP80 S1 PLAYING
   - SonosRoom.play_episode() on HTTP MP3 plays directly + Seek(REL_TIME) without clearing ZP80 S1 queue
2. Real Emulated CR100 R29:
   - Enter ZIP 02108 on scroll-wheel keyboard -> live Zippopotam -> Local Radio (Boston)
   - Live Search -> Stations ("jazz") -> real opml.radiotime.com results
   - Live Music -> Classical Music -> row 0 is a station (Add to Favorites active without scrolling
     past folder) + live playback, play_pause stop/resume
   - Favorites -> Radio Shows -> on-air show -> Listen now -> live airings (no 'No selections' or loop)
"""
from __future__ import annotations

import http.server
import json
from pathlib import Path
import socketserver
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from tests.e2e.harness import cr100_emu, netlab, zp80_emu
from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.soap_client import soap_call

import content
import fake_sonos
import radio_catalog
import radio_playback
import radio_store
import radio_transcode
import radiotime
import sonos_backend


def _make_mp3(freq: int = 440, duration: int = 15) -> bytes:
    return subprocess.run(
        [
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', f'sine=frequency={freq}:duration={duration}',
            '-codec:a', 'libmp3lame', '-b:a', '128k', '-f', 'mp3', '-',
        ],
        capture_output=True, check=True,
    ).stdout


def _make_aac(freq: int = 523, duration: int = 15) -> bytes:
    return subprocess.run(
        [
            'ffmpeg', '-hide_banner', '-loglevel', 'error',
            '-f', 'lavfi', '-i', f'sine=frequency={freq}:duration={duration}',
            '-codec:a', 'aac', '-b:a', '96k', '-f', 'adts', '-',
        ],
        capture_output=True, check=True,
    ).stdout


def _icy_wrap(audio: bytes, title: str = 'Miles Davis - So What', metaint: int = 8192) -> bytes:
    meta = f"StreamTitle='{title}';".encode('utf-8')
    blocks = (len(meta) + 15) // 16
    padded = bytes([blocks]) + meta.ljust(blocks * 16, b'\x00')
    out = bytearray()
    pos = 0
    while pos < len(audio):
        chunk = audio[pos:pos + metaint]
        if len(chunk) < metaint:
            chunk = chunk + audio[:metaint - len(chunk)]
        out.extend(chunk)
        out.extend(padded)
        pos += metaint
    return bytes(out)


@pytest.mark.emulator
def test_emulator_zp80_live_radiotime_transcode_icy_and_episode_seek(tmp_path: Path):
    """Real ZP80 S1 57.23 plays a real live RadioTime HTTPS station via RadioPlayback +
    RadioTranscoder, parses ICY metadata via SonosRoom.play_radio(), plays AAC ADTS,
    and seeks HTTP episodes via SonosRoom.play_episode() without clearing the queue.
    """
    if not netlab.can_create_tap():
        pytest.skip('Passwordless sudo + iproute2 required for isolated TAP bridges')
    if not zp80_emu.available('s1-latest'):
        pytest.skip('ZP80 s1-latest emulator assets not found')

    mp3 = _make_mp3(440, 15)
    aac = _make_aac(523, 15)
    req_log: list[tuple[str, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *a): pass
        def do_GET(self):
            icy_hdr = self.headers.get('Icy-MetaData') or self.headers.get('icy-metadata')
            req_log.append((self.path, icy_hdr))
            if self.path == '/icy.mp3':
                wants_icy = icy_hdr == '1'
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('icy-name', 'E2E ICY Jazz')
                if wants_icy:
                    self.send_header('icy-metaint', '8192')
                self.end_headers()
                payload = _icy_wrap(mp3) if wants_icy else mp3
                try:
                    for _ in range(3):
                        self.wfile.write(payload)
                        self.wfile.flush()
                        time.sleep(0.3)
                except OSError:
                    pass
                return
            if self.path == '/live.aac':
                self.send_response(200)
                self.send_header('Content-Type', 'audio/aac')
                self.end_headers()
                try:
                    for _ in range(3):
                        self.wfile.write(aac)
                        self.wfile.flush()
                        time.sleep(0.3)
                except OSError:
                    pass
                return
            if self.path == '/episode.mp3':
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Length', str(len(mp3)))
                self.end_headers()
                try:
                    self.wfile.write(mp3)
                except OSError:
                    pass
                return
            self.send_response(404)
            self.end_headers()

    class ThreadedHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    rstore = radio_store.RadioStore(tmp_path / 'radio.json')
    cat = radio_catalog.RadioCatalog(radiotime.RadioTimeClient(), rstore)

    with netlab.IsolatedNetworkLab(work_dir=tmp_path / 'netlab') as net:
        srv = ThreadedHTTP((net.lan_ip, 0), Handler)
        srv_port = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        transcoder = radio_transcode.RadioTranscoder(net.lan_ip, port=0)
        transcoder.start()
        backend = None
        pb = None
        try:
            with zp80_emu.ZP80Emulator(profile='s1-latest', tap=net.lan_tap, expected_ip=net.zp80_ip) as zp:
                zp_url = zp.base_url
                backend = sonos_backend.SonosBackend([zp_url], log=lambda *a: None)
                backend.start()
                assert backend.ready.wait(10.0), 'SonosBackend did not discover ZP80 S1'
                room = backend.room(zp.udn)
                assert room is not None
                player = SimpleNamespace(
                    config=SimpleNamespace(udn=zp.udn, advertise_ip=net.lan_ip, port=1400),
                    state=SimpleNamespace(backend=room, config=SimpleNamespace(udn=zp.udn)),
                    http_thread=None,
                    publish_changed=lambda *a: None,
                )
                house = SimpleNamespace(by_udn={zp.udn: player}, coordinator={zp.udn: zp.udn}, bridge_ip=net.lan_ip)
                pb = radio_playback.RadioPlayback(house, cat, rstore, transcoder=transcoder, log=lambda *a: None)

                # 1. Real live RadioTime HTTPS station s9483 proactively proxied via RadioPlayback -> ZP80 S1 PLAYING!
                pb.play(zp.udn, 'station:s9483')
                sess = pb.session(zp.udn)
                assert sess is not None and sess.stream.startswith(f'http://{net.lan_ip}:')
                time.sleep(5.0)
                ti = soap_call(zp_url, 'AVTransport', 'GetTransportInfo', {'InstanceID': 0})
                assert ti.get('CurrentTransportState') == 'PLAYING', ti
                soap_call(zp_url, 'AVTransport', 'Stop', {'InstanceID': 0})

                # 2. SonosRoom.play_radio() rewrites http:// -> x-rincon-mp3radio://, sending Icy-MetaData: 1
                req_log.clear()
                played_icy = room.play_radio(f'http://{net.lan_ip}:{srv_port}/icy.mp3', '')
                assert played_icy == f'x-rincon-mp3radio://{net.lan_ip}:{srv_port}/icy.mp3'
                time.sleep(4.5)
                pi = soap_call(zp_url, 'AVTransport', 'GetPositionInfo', {'InstanceID': 0})
                assert any(path == '/icy.mp3' and hdr == '1' for path, hdr in req_log), f'Expected Icy-MetaData: 1, got {req_log}'
                assert 'Miles Davis - So What' in (pi.get('TrackMetaData') or ''), pi
                soap_call(zp_url, 'AVTransport', 'Stop', {'InstanceID': 0})

                # 3. Direct http:// AAC ADTS stream via SonosRoom.play_radio() -> ZP80 S1 PLAYING
                req_log.clear()
                room.play_radio(f'http://{net.lan_ip}:{srv_port}/live.aac', '')
                time.sleep(4.5)
                ti_aac = soap_call(zp_url, 'AVTransport', 'GetTransportInfo', {'InstanceID': 0})
                assert ti_aac.get('CurrentTransportState') == 'PLAYING', ti_aac
                soap_call(zp_url, 'AVTransport', 'Stop', {'InstanceID': 0})

                # 4. SonosRoom.play_episode() on HTTP MP3 + Seek(REL_TIME) preserves existing ZP80 queue!
                room.add_to_queue(f'http://{net.lan_ip}:{srv_port}/episode.mp3', '')
                q_before = soap_call(zp_url, 'ContentDirectory', 'Browse', {
                    'ObjectID': 'Q:0', 'BrowseFlag': 'BrowseDirectChildren', 'Filter': '*',
                    'StartingIndex': 0, 'RequestedCount': 10, 'SortCriteria': '',
                })
                assert int(q_before.get('TotalMatches', 0)) >= 1
                ep_url = f'http://{net.lan_ip}:{srv_port}/episode.mp3'
                ep_node = content.Node(
                    'episode:t999', '-1', 'E2E Episode', ep_url, 'track',
                    False, 'object.item.audioItem.musicTrack', uri=ep_url,
                )
                ep_node.res = ep_url
                room.play_episode(ep_node)
                time.sleep(2.5)
                soap_call(zp_url, 'AVTransport', 'Seek', {'InstanceID': 0, 'Unit': 'REL_TIME', 'Target': '0:00:06'})
                time.sleep(1.5)
                pi_ep = soap_call(zp_url, 'AVTransport', 'GetPositionInfo', {'InstanceID': 0})
                rel = pi_ep.get('RelTime', '0:00:00')
                secs = sum(int(p) * m for p, m in zip(rel.split(':'), (3600, 60, 1)))
                assert secs >= 6, f'Expected RelTime >= 6s after seek, got {rel}'
                q_after = soap_call(zp_url, 'ContentDirectory', 'Browse', {
                    'ObjectID': 'Q:0', 'BrowseFlag': 'BrowseDirectChildren', 'Filter': '*',
                    'StartingIndex': 0, 'RequestedCount': 10, 'SortCriteria': '',
                })
                assert int(q_after.get('TotalMatches', 0)) == int(q_before['TotalMatches'])
        finally:
            if pb is not None:
                pb.close()
            if backend is not None:
                backend.close()
            transcoder.close()
            srv.shutdown()


@pytest.mark.emulator
def test_emulator_cr100_r29_live_radiotime_full_flows(tmp_path: Path, live_radio_show):
    """Real CR100 R29 drives live opml.radiotime.com & api.zippopotam.us end-to-end:
    Search ("jazz"), ZIP 02108 entry, Classical Music softkey favoriting + live playback, and
    Favorites -> Radio Shows -> on-air show -> Listen now -> live airings on the real framebuffer.
    """
    if not netlab.can_create_tap():
        pytest.skip('Passwordless sudo + iproute2 required for isolated TAP bridges')
    if not cr100_emu.available('r29'):
        pytest.skip('CR100 R29 emulator assets not found')

    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E5800000101400', 'Living Room')
    try:
        with netlab.IsolatedNetworkLab(work_dir=tmp_path / 'netlab') as net:
            net.write_cr100_lease('02:00:00:09:01:00', '192.168.69.50')
            radio_file = tmp_path / 'radio.json'
            rs = radio_store.RadioStore(radio_file)
            rs.add_favorite(live_radio_show)
            cfg = {
                'backend': 'sonos',
                'sonos': {'hosts': [spk.base], 'follow_network': False},
                'rooms': [{'backend': 'sonos', 'id': spk.uuid, 'name': 'Living Room', 'slot': 0}],
                'radio': {'enabled': True, 'state_file': str(radio_file)},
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
                ) as cr:
                    time.sleep(6.0)

                    def press(k: str, wait: float = 0.7):
                        cr.key(k)
                        time.sleep(wait)

                    def type_word(indices):
                        pos = 0
                        for target in indices:
                            delta = target - pos
                            k = 'wheel_down' if delta > 0 else 'wheel_up'
                            for _ in range(abs(delta)):
                                press(k, 0.08)
                            press('ok', 0.25)
                            pos = target

                    def read_radio_json():
                        r = subprocess.run(['sudo', '-n', 'cat', str(radio_file)], capture_output=True, text=True, check=True)
                        return json.loads(r.stdout)

                    # Select Living Room -> Music -> Radio
                    press('zones', 1.5)
                    press('ok', 1.0)
                    press('music', 1.2)
                    cr.wait_screen_contains('sonos playlists', timeout=20)
                    press('down', 0.35)
                    press('down', 0.35)
                    press('ok', 2.5)
                    root_ocr = cr.wait_screen_contains('local radio', timeout=20,
                                                       save_path=tmp_path / '01-radio-root.png').lower()
                    assert 'local radio' in root_ocr and 'music' in root_ocr, root_ocr

                    # 1. Live Search -> Stations ("jazz") -> real opml.radiotime.com results!
                    press('down', 0.35)  # Search
                    press('ok', 2.0)
                    press('ok', 1.5)     # Stations
                    type_word((9, 0, 25, 25))  # j a z z
                    press('soft3', 4.5)  # Accept/Search
                    search_ocr = cr.wait_screen_contains('results', timeout=20,
                                                         save_path=tmp_path / '02-search-jazz.png').lower()
                    assert 'jazz' in search_ocr and 'results' in search_ocr, search_ocr
                    # Return to Radio root
                    press('back', 1.0)
                    press('soft2', 1.0)
                    press('back', 1.0)

                    # 2. Local Radio -> Change Location (soft2) -> Enter ZIP 02108 -> Boston!
                    press('down', 0.35)  # Local Radio (row 2)
                    press('soft2', 1.5)  # Change Location popup
                    press('ok', 1.2)     # Enter ZIP Code
                    type_word((39, 31, 30, 39, 37))  # 0 2 1 0 8
                    press('soft3', 3.5)  # Accept -> confirmation dialog
                    confirm_ocr = cr.wait_screen_contains('boston', timeout=20,
                                                          save_path=tmp_path / '03-zip-confirm.png').lower()
                    assert 'boston' in confirm_ocr, confirm_ocr
                    press('ok', 2.0)
                    assert read_radio_json()['settings']['location']['city'] == 'Boston'

                    # 3. Music -> Classical Music -> row 0 is a station (Add to Favorites softkey active immediately) + play/stop/resume!
                    press('down', 0.35)  # Music
                    press('ok', 3.0)
                    for _ in range(5):   # Classical Music
                        press('down', 0.25)
                    press('ok', 3.5)
                    classical_shot = tmp_path / '04-classical.png'
                    classical_ocr = cr.ocr(classical_shot).lower()
                    assert 'klassiek' in classical_ocr or 'klossiek' in classical_ocr, classical_ocr
                    from PIL import Image, ImageOps
                    soft3_img = ImageOps.invert(
                        Image.open(classical_shot).crop((160, 222, 320, 240)).convert('L')
                    ).resize((480, 54))
                    soft3_path = tmp_path / '04-classical-soft3.png'
                    soft3_img.save(soft3_path)
                    soft3_ocr = subprocess.check_output(
                        ['tesseract', str(soft3_path), 'stdout', '--psm', '7'], text=True,
                    ).lower()
                    assert 'add to favorites' in soft3_ocr, f'Missing Add to Favorites softkey on row 0: {soft3_ocr!r}'
                    # Add row 0 station directly from Classical Music via soft3 -> ContentDirectory CreateObject
                    press('soft3', 3.5)
                    assert any(f['id'].startswith('station:') for f in read_radio_json()['favorites'])
                    # Play row 0 live station directly
                    press('ok', 4.5)
                    assert spk.transport == 'PLAYING' and spk.uri.startswith(('http://', 'https://', 'x-rincon-mp3radio://'))
                    press('play_pause', 2.5)
                    assert spk.transport == 'STOPPED'
                    press('play_pause', 3.5)
                    assert spk.transport == 'PLAYING'
                    press('play_pause', 2.5)

                    # 4. Favorites -> Radio Shows -> on-air show -> Listen now -> live airings!
                    press('back', 0.9)
                    press('back', 0.9)
                    press('back', 0.9)
                    for _ in range(5):
                        press('up', 0.25)
                    press('ok', 2.0)     # Favorites
                    press('down', 0.35)  # Radio Shows
                    press('ok', 2.0)
                    press('ok', 3.0)     # Open on-air show
                    show_ocr = cr.wait_screen_contains('listen now', timeout=20,
                                                       save_path=tmp_path / '05-on-air-show.png').lower()
                    assert 'no selections' not in show_ocr and 'unable to browse' not in show_ocr, show_ocr
                    assert 'listen now' in show_ocr and 'recent episodes' in show_ocr, (
                        f'Expected Listen now + Recent Episodes in on-air show menu, got: {show_ocr}'
                    )
                    press('ok', 3.5)     # Open Listen now
                    airings_shot = tmp_path / '06-on-air-show-listen-now.png'
                    cr.ocr(airings_shot)
                    list_shot = tmp_path / '06-on-air-show-listen-now-list.png'
                    Image.open(airings_shot).crop((0, 66, 320, 220)).save(list_shot)
                    list_ocr = subprocess.check_output(['tesseract', str(list_shot), 'stdout'], text=True).lower()
                    assert 'no selections' not in list_ocr and 'unable to browse' not in list_ocr, list_ocr
                    assert 'listen now' not in list_ocr, f'Listen now looped: {list_ocr}'
                    # RadioTime sometimes appends the episode folder below live
                    # stations. It must never count toward the two station rows.
                    station_lines = [ln.strip() for ln in list_ocr.splitlines()
                                     if ln.strip() and 'queue' not in ln and 'recent episodes' not in ln]
                    assert len(station_lines) >= 2, f'Expected live airings rows, got: {list_ocr}'
    finally:
        hh.close()
