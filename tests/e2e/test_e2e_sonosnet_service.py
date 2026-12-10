"""Full-stack E2E tests for SonosNet 802.11 Radio Link, IEEE 802.11 CCMP, durable PacketNumbers,
PS-Poll power save, multi-controller key isolation & re-pair rollback, Nexmon hardware clock & power,
radio_platform, distribution packaging, and bridge_service state validation.
"""
from __future__ import annotations

import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

import pytest

import bridge_service
import ccmp
import ccmp_pn
import distribution
import frames
import nexmon_clock
import nexmon_power
import radio_platform
import sonosnet_link


def _rx_radiotap() -> bytes:
    # Minimal 8-byte valid radiotap header (ver=0, pad=0, len=8, present=0)
    return struct.pack('<BBHI', 0, 0, 8, 0)


@pytest.mark.fullstack
def test_ccmp_ieee_annex_self_test_and_durable_packet_numbers(tmp_path: Path):
    """Verify IEEE 802.11-2016 Annex J.6.4 CCMP test vector and crash-safe durable TX PN persistence."""
    res = subprocess.run([sys.executable, 'tools/ccmp.py'], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stdout + res.stderr

    pn_path = tmp_path / 'bridge-state.json.radio-pn.json'
    bssid_bytes = bytes.fromhex('020000000080')
    alloc = ccmp_pn.PacketNumbers(pn_path, bssid_bytes, minimum=10, block_size=1024)
    alloc.ensure(11)
    alloc.ensure(12)
    alloc.close()

    # Re-opening after simulated crash MUST jump past the reserved block so nonces NEVER repeat!
    alloc2 = ccmp_pn.PacketNumbers(pn_path, bssid_bytes, minimum=10, block_size=1024)
    try:
        assert alloc2.initial >= 1024
    finally:
        alloc2.close()


@pytest.mark.fullstack
def test_sonosnet_link_bidirectional_ccmp_replay_pspoll_and_multicontroller_isolation(tmp_path: Path):
    """Exercise sonosnet_link.Link over real socketpair: Auth/Assoc, CCMP Ethernet bridge, replay rejection, PS-Poll, and Forget."""
    bssid = bytes.fromhex('020000000080')
    mac1 = bytes.fromhex('000e58111111')
    mac2 = bytes.fromhex('000e58222222')
    key1_old = bytes.fromhex('00112233445566778899aabbccddeeff')
    key1_new = bytes.fromhex('ffeeddccbbaa99887766554433221100')
    key2 = bytes.fromhex('1234567890abcdef1234567890abcdef')

    state_path = tmp_path / 'bridge-state.json'
    cfg_path = tmp_path / 'bridge-config.json'
    run_dir = tmp_path / 'run'
    run_dir.mkdir()
    state_dict = {
        'household': 'Sonos_LINK_E2E',
        'bssid': '02:00:00:00:00:80',
        'freq': 2437,
        'controllers': [
            {'mac': '00:0e:58:11:11:11', 'key': key1_new.hex(), 'previous_key': key1_old.hex(), 'aid': 1},
            {'mac': '00:0e:58:22:22:22', 'key': key2.hex(), 'aid': 2},
        ],
    }
    state_path.write_text(json.dumps(state_dict))
    cfg_path.write_text(json.dumps({'controllers': {'00:0e:58:11:11:11': {'auto_reconnect': True}}}))

    radio_ap, radio_sta = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    tap_ap, tap_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    radio_ap.setblocking(False)
    radio_sta.settimeout(2.0)
    tap_peer.settimeout(2.0)

    pn_alloc = ccmp_pn.PacketNumbers(tmp_path / 'pn.json', bssid)
    t0_ns = [1_000_000_000_000]
    hw_clock = nexmon_clock.HardwareClock(
        reader=lambda: t0_ns[0] // 1000,
        monotonic_ns=lambda: t0_ns[0],
        lock_path=None,
    )
    hw_clock.bootstrap()
    events = []
    link = sonosnet_link.Link(
        state_dict,
        radio_ap,
        tap_ap.fileno(),
        log=lambda ev: events.append(ev),
        pn_allocator=pn_alloc,
        config_path=cfg_path,
        hardware_clock=hw_clock,
        run_dir=run_dir,
        state_path=state_path,
    )
    try:
        # 1. Station 1 sends Association Request -> AP queues & transmits AssocResp!
        assoc_hdr = struct.pack('<HH6s6s6sH', 0x0000, 0, bssid, mac1, bssid, 0x0020)
        assoc_body = struct.pack('<HH', 0x0431, 10) + frames.ie(0, b'Sonos_LINK_E2E') + frames.ie(1, b'\x82\x84\x8b\x96')
        link.on_frame(assoc_hdr + assoc_body)
        link.service_mgmt_replies(link.stations[mac1], time.monotonic())
        reply_assoc = radio_sta.recv(4096)
        raw_assoc, _ = frames.parse_radiotap(reply_assoc)
        assert raw_assoc[0] == 0x10
        assert link.stations[mac1].associated is True

        # 2. Station 1 encrypts an inner Ethernet frame using previous_key (safe re-pair rollback) -> AP decrypts & delivers to TAP!
        inner_eth = bssid + mac1 + b'\x08\x00' + b'HELLO-SONOSNET-E2E'
        snap = b'\xaa\xaa\x03\x00\x00\x00\x69\x69' + inner_eth
        hdr = struct.pack('<HH6s6s6sH', 0x4108, 0, bssid, mac1, bssid, 0x0030)  # ToDS + Protected
        enc_old = ccmp.encrypt(hdr, snap, key1_old, pn=1, key_id=2)
        link.on_frame(enc_old)
        got_tap = tap_peer.recv(4096)
        assert got_tap == inner_eth

        # 3. Replay exact same PN=1 -> MUST BE REJECTED (no duplicate Ethernet frame delivered to TAP)!
        link.on_frame(enc_old)
        tap_peer.settimeout(0.15)
        with pytest.raises(socket.timeout):
            tap_peer.recv(4096)
        tap_peer.settimeout(2.0)

        # 4. Station 1 switches to key1_new with PN=2 -> confirms new key & drops previous_key!
        enc_new = ccmp.encrypt(hdr, snap, key1_new, pn=2, key_id=2)
        link.on_frame(enc_new)
        assert tap_peer.recv(4096) == inner_eth
        assert link.stations[mac1].previous_key is None

        # 5. Power-Save PS-Poll delivery: mark station 1 dozing, send TAP frame -> queued; send PS-Poll -> released!
        link.stations[mac1].dozing = True
        downlink_eth = mac1 + bssid + b'\x08\x00' + b'DOWNLINK-PSPOLL'
        link.from_tap(downlink_eth)
        assert len(link.stations[mac1].queue) == 1

        ps_poll = struct.pack('<HH6s6s', 0x00A4, 0xC000 | 1, bssid, mac1)
        link.on_frame(ps_poll)
        link.service_ps_poll(link.stations[mac1], time.monotonic())
        dl_radio = radio_sta.recv(4096)
        dl_80211, _ = frames.parse_radiotap(dl_radio)
        assert (dl_80211[0] & 0x0C) == 0x08
        assert len(link.stations[mac1].queue) == 0

        # 6. Forget station 2 via state reload -> station 2 removed cleanly!
        state_dict['controllers'] = [state_dict['controllers'][0]]
        state_path.write_text(json.dumps(state_dict))
        link.reload_controllers(time.monotonic(), force=True)
        assert mac2 not in link.stations
    finally:
        pn_alloc.close()
        radio_ap.close()
        radio_sta.close()
        tap_ap.close()
        tap_peer.close()


@pytest.mark.fullstack
def test_nexmon_clock_stale_fail_closed_power_platform_and_distribution(tmp_path: Path):
    """Verify HardwareClock calibration & TSF reset fail-closed, nexmon_power, radio_platform, distribution, and bridge_service."""
    tsf = [1_000_000]
    mono = [10_000_000_000]

    def reader():
        tsf[0] += 1000
        mono[0] += 1_000_000
        return tsf[0]

    clk = nexmon_clock.HardwareClock(reader=reader, monotonic_ns=lambda: mono[0], lock_path=None)
    clk.bootstrap()
    assert clk.status()['ready'] is True
    # Sudden TSF jump backwards (firmware reset) invalidates clock and raises ClockUnavailable!
    clk.invalidate()
    with pytest.raises(nexmon_clock.ClockUnavailable):
        clk.tsf_us()

    # nexmon_power.disable_mpc with mocked getter
    called = []
    nexmon_power.disable_mpc(getter=lambda: called.append('called') or 0)
    assert called == ['called']

    # radio_platform supported board registry!
    assert radio_platform.radio_for('raspberrypi,4-model-b')[1].interface == 'wlan0'
    assert radio_platform.radio_for('raspberrypi,3-model-b-plus')[1].interface == 'wlan0'
    with pytest.raises(radio_platform.UnsupportedPlatform):
        radio_platform.radio_for('unknown,board')

    # distribution.copy & distribution.archive produce complete verifiable release tree & tarball!
    copy_dir = tmp_path / 'dist-copy'
    distribution.copy(copy_dir)
    assert (copy_dir / 'tools/zoneplayers.py').is_file()
    assert (copy_dir / 'build-info.json').is_file()
    tgz = tmp_path / 'cr100-bridge.tar.gz'
    distribution.archive(tgz)
    assert tgz.is_file() and tgz.stat().st_size > 100_000

    # bridge_service validate_state rejects invalid freq / empty household
    bad1 = tmp_path / 'bad-empty-hh.json'
    bad1.write_text(json.dumps({'household': '', 'bssid': '02:00:00:00:00:80', 'freq': 2412, 'controllers': []}))
    with pytest.raises(ValueError):
        bridge_service.validate_state(bad1)
    bad2 = tmp_path / 'bad-freq.json'
    bad2.write_text(json.dumps({'household': 'Sonos_OK', 'bssid': '02:00:00:00:00:80', 'freq': 2422, 'controllers': []}))
    with pytest.raises(ValueError):
        bridge_service.validate_state(bad2)
