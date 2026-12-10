"""Full-stack E2E tests for Online Updates (HTTP 80, TLS 443, Legacy TLS RC4, TCP 4444),
R29 UPD verification, BridgeReleaseUpdater against local GitHub server, StockBootstrap +
RoomIsolation crash recovery, and cr100_flash offline package/backup/server verification.
"""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from tests.e2e.harness.bridge_proc import _python_cmd, free_port
from tests.e2e.harness.mock_externals import FakeGitHubServer

import bridge_updater
import online_updates
import stock_room_mode
import update_transport
from cr100_flash import launcher as flash_launcher, server as flash_server

R29_UPD = Path('/home/daniel/projects/Cr100-Emulator/workspace/projects/cr100-firmware/build/releases/re100-r29/cr100-custom-4.3.2.upd')


@pytest.mark.fullstack
def test_update_acceptance_fixture_self_test(repo_root: Path):
    """Run tools/update_acceptance_fixture.py --self-test (was 0% baseline coverage!)."""
    cmd, env = _python_cmd(
        repo_root / 'tools' / 'update_acceptance_fixture.py',
        ['--self-test'],
        cov_tag='upd_fixture',
    )
    res = subprocess.run(
        cmd,
        cwd=repo_root / 'tools',
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.fullstack
def test_online_updates_r29_package_validation_force_guard_and_tcp4444_transport(tmp_path: Path):
    """Exercise online_updates.validate_firmware + force guard + UpdateTransport (HTTP, TLS 1.0, Legacy RC4, TCP 4444)."""
    # 1. Verify real signed R29 UPD package parsing & CramFS cfwrel1 identity extraction when present!
    if R29_UPD.is_file():
        _data, info = online_updates.validate_firmware(R29_UPD, allow_unverified=True)
        assert info['version'].startswith('25.2-')
        assert info.get('cfw_release') == 'R29' or 'R29' in str(info)

        # Force prompt safety guard: allowed on 4.3 (24.1-*), REFUSED on 4.3.2 (25.2-*)!
        assert online_updates.force_prompt_supported('24.1-69180') is True
        assert online_updates.force_prompt_supported('25.2-50130') is False
        assert online_updates.force_prompt_supported('') is False

    # 2. Verify live UpdateTransport HTTP + TLS (OpenSSL + LegacyRC4) + TCP 4444 upgrade protocol!
    coord = update_transport.BridgeUpdateCoordinator(on_complete=lambda *_a: None, state_path=tmp_path / 'bridge-upd.json')
    offer = coord.offer('02:00:00:09:01:00', ['RINCON_02690000000101400'], '34.16-37101')
    coord.begin('02:00:00:09:01:00', 'RINCON_02690000000101400', offer['token'])

    tr = update_transport.UpdateTransport(
        '127.0.0.1',
        controller_resolver=lambda ip: '02:00:00:09:01:00',
        message_for_mac=lambda mac: {'MessageHeader': 'E2E Update', 'MessageBody': 'Ready to install'},
        coordinator=coord,
        cert_dir=tmp_path / 'tls',
        http_port=0,
        tls_port=0,
        tcp_port=0,
        phase_delay=0.05,
    )
    tr.start({'127.0.0.1': 'RINCON_02690000000101400'})
    try:
        # Resolve actual bound ephemeral ports from started servers (HTTP, TLS, TCP 4444)
        tls_port = tr.servers[1].server_address[1]
        tcp_port = tr.servers[2].server_address[1]

        # OpenSSL HTTPS SOAP endpoint (accepting self-signed cert with not_before=1999-01-01)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection('127.0.0.1', tls_port, context=ctx, timeout=5)
        conn.request('POST', '/UpdateService', body=b'<GetOnlineUpdateMessage/>',
                     headers={'SOAPACTION': '"http://cc.ws#GetOnlineUpdateMessage"', 'Content-Type': 'text/xml'})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status == 200 and b'E2E Update' in body

        # Pure-Python Legacy TLS 1.0 RC4-SHA handshake probe (mimicking pre-4.3 Sonos 3.6 controller!)
        raw_sock = socket.create_connection(('127.0.0.1', tls_port), timeout=5)
        try:
            client_random = b'\x11' * 32
            hello_body = b'\x03\x01' + client_random + b'\x00' + b'\x00\x02\x00\x05' + b'\x01\x00'
            hs = b'\x01' + len(hello_body).to_bytes(3, 'big') + hello_body
            rec = b'\x16\x03\x01' + len(hs).to_bytes(2, 'big') + hs
            raw_sock.sendall(rec)
            srv_hdr = raw_sock.recv(5)
            assert len(srv_hdr) == 5 and srv_hdr[0] == 0x16 and srv_hdr[1:3] == b'\x03\x01'
        finally:
            raw_sock.close()

        # TCP 4444 Sonos Player Update Protocol: happy path HELLO -> DOWNLOAD -> FLASHWRITE -> REBOOT
        with socket.create_connection(('127.0.0.1', tcp_port), timeout=5) as s:
            s.sendall(b'HELLO\n')
            assert b'HELLO?version=1' in s.recv(1024)
            s.sendall(b'DOWNLOAD\n')
            dl_out = b''
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and b'COMPLETE?phase=DOWNLOAD' not in dl_out:
                dl_out += s.recv(4096)
            assert b'COMPLETE?phase=DOWNLOAD' in dl_out
            s.sendall(b'FLASHWRITE\n')
            fw_out = b''
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and b'COMPLETE?phase=FLASHWRITE' not in fw_out:
                fw_out += s.recv(4096)
            assert b'COMPLETE?phase=FLASHWRITE' in fw_out
            s.sendall(b'REBOOT?Delay=0\n')
        # CRLF framing must be rejected with error-code=13
        with socket.create_connection(('127.0.0.1', tcp_port), timeout=5) as s:
            s.sendall(b'HELLO\r\n')
            assert b'ERROR?phase=HELLO' in s.recv(1024)
    finally:
        tr.close()


@pytest.mark.fullstack
def test_bridge_release_updater_check_and_channel_switch_against_local_github(tmp_path: Path, repo_root: Path):
    """Exercise BridgeReleaseUpdater against FakeGitHubServer: check_for_update + channel switch."""
    head_sha = 'a' * 40
    with FakeGitHubServer(head_sha=head_sha, source_root=repo_root) as gh:
        install_root = tmp_path / 'opt' / 'cr100-bridge'
        releases_dir = install_root / 'releases'
        releases_dir.mkdir(parents=True)
        prev_rel = releases_dir / 'release-prev'
        prev_rel.mkdir()
        (prev_rel / 'build-info.json').write_text(json.dumps({
            'commit': 'b' * 40, 'branch': 'master', 'dirty': False,
        }))
        (install_root / 'current').symlink_to(prev_rel)
        bin_dir = tmp_path / 'usr' / 'local' / 'bin'
        systemd_dir = tmp_path / 'etc' / 'systemd' / 'system'
        bin_dir.mkdir(parents=True)
        systemd_dir.mkdir(parents=True)
        cfg_path = tmp_path / 'bridge-config.json'
        cfg_path.write_text(json.dumps({'update_channel': 'release'}))

        def local_opener(req, timeout=10):
            url = req.full_url if hasattr(req, 'full_url') else str(req)
            rewritten = (
                url.replace('https://api.github.com', gh.base_url)
                   .replace('https://codeload.github.com', gh.base_url)
            )
            return urllib.request.urlopen(rewritten, timeout=timeout)

        updater = bridge_updater.BridgeReleaseUpdater(
            cfg_path,
            storage=tmp_path / 'updater-state',
            install_root=install_root,
            current_root=prev_rel,
            bin_dir=bin_dir,
            systemd_dir=systemd_dir,
            opener=local_opener,
            restart_callback=lambda delay: None,
        )
        try:
            status = updater.check_for_update(force=True)
            assert status['available'] is True
            assert status['target_commit'] == head_sha

            updater.set_channel('dev')
            _repo, branch = updater.settings()
            assert branch == 'dev'
        finally:
            updater.close()


@pytest.mark.fullstack
def test_stock_room_mode_crash_recovery_and_payload_server_allowlist(tmp_path: Path):
    """Verify RoomIsolation enter/crash-recovery and PayloadServer IP allowlisting."""
    cfg_path = tmp_path / 'bridge-config.json'
    cfg_path.write_text(json.dumps({
        'backend': 'ha',
        'rooms': [{'name': 'Living Room', 'slot': 0}],
        'controllers': {'02:00:00:00:01:00': {'visible_components': ['sim:0']}},
    }))
    pid_path = tmp_path / 'players.pid'
    recovery = tmp_path / 'stock-room-mode.json'
    reloads = []

    iso = stock_room_mode.RoomIsolation(
        cfg_path,
        pid_path,
        '02:00:00:00:01:00',
        '192.168.69.50',
        'RINCON_0269AA00000101400',
        recovery_path=recovery,
        fetch_topology=lambda: {'RINCON_0269AA00000101400'},
        reload_players=lambda: reloads.append('reload'),
    )
    iso.enter()
    assert recovery.is_file()
    assert json.loads(cfg_path.read_text())['controllers']['02:00:00:00:01:00']['visible_components'] == []
    assert len(reloads) == 1

    # Simulate crash recovery on next boot: recover_pending restores original visible_components!
    recovered = stock_room_mode.recover_pending(
        cfg_path, pid_path, recovery_path=recovery, reload_players=lambda: reloads.append('recover')
    )
    assert recovered is True
    assert not recovery.exists()
    assert json.loads(cfg_path.read_text())['controllers']['02:00:00:00:01:00']['visible_components'] == ['sim:0']

    # Verify cr100_flash PayloadServer enforces exact IP allowlist (200 for allowed IP, 403 for others).
    with flash_server.PayloadServer(
        bind_ip='127.0.0.1',
        allow_ip='127.0.0.1',
        port=free_port(),
        log_path=tmp_path / 'payload.log',
        payloads={'/firmware.upd': b'SONOS-UPD-BYTES'},
    ) as srv:
        with urllib.request.urlopen(f'http://127.0.0.1:{srv.port}/firmware.upd', timeout=5) as r:
            assert r.status == 200 and r.read() == b'SONOS-UPD-BYTES'
        srv.allow_ip = '192.168.69.99'
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f'http://127.0.0.1:{srv.port}/firmware.upd', timeout=5)
        assert exc.value.code == 403

    script = flash_launcher.build_launcher(bank=1, generation=5, bind_ip='192.168.69.1', port=18091)
    assert b'upgrade' in script and b'192.168.69.1:18091' in script
