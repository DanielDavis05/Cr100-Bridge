"""Isolated disposable runner for the latest ZP80 full-system emulator (ZP80-7.1).

Never modifies original NAND or MDP files in /home/daniel/projects/ZP80-7.1.
Copies the chosen flash image into a per-run temporary directory, connects QEMU's
emulated rtl8139 NIC directly to an isolated Linux TAP interface, starts the M16
MCU peripheral model against run-local sockets, and exposes serial console, MCU
button control, and UPnP readiness helpers.
"""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ZP80_ROOT = Path(os.environ.get('ZP80_EMULATOR_ROOT', '/home/daniel/projects/ZP80-7.1/full-system'))

PROFILES = {
    # Latest Sonos S1 57.23 configured ZP80 image (responds immediately with active room + DSP)
    's1-latest': {
        'nand': ZP80_ROOT / 'run/s1-latest-mfg-nand.bin',
        'mdp': ZP80_ROOT / 'run/s1-latest-mfg-mdp-live.bin',
        'kernel': ZP80_ROOT / 'wifi-lab/s1-latest/zImage',
        'bios': ZP80_ROOT / 'images/zimage/bootrom.bin',
        'mac': '00:0e:58:20:1f:fc',
        'zimage': True,
    },
    # Sonos 7.1 (34.16-37101) configured ZP80 image
    '7.1-paired': {
        'nand': ZP80_ROOT / 'run/backup-hardware-mfg-nand.paired-34.16.bin',
        'mdp': ZP80_ROOT / 'wifi-lab/backup-hardware/mdp-mfg.bin',
        'kernel': ZP80_ROOT / 'original/zImage',
        'bios': ZP80_ROOT / 'images/zimage/bootrom.bin',
        'mac': '00:0e:58:20:1f:fc',
        'zimage': True,
    },
    # Sonos 7.1 (34.16-37101) clean synthetic factory image
    '7.1-factory': {
        'nand': ZP80_ROOT / 'images/zp80-nand.bin',
        'mdp': ZP80_ROOT / 'images/synthetic-mdp.bin',
        'kernel': ZP80_ROOT / 'original/zImage',
        'bios': ZP80_ROOT / 'images/zimage/bootrom.bin',
        'mac': '52:54:00:80:71:01',
        'zimage': True,
    },
}


def available(profile: str = 's1-latest') -> bool:
    """Return True if the custom ZP80 QEMU binary and selected profile assets exist."""
    qemu = Path(os.environ.get('ZP80_QEMU', ZP80_ROOT / 'build/qemu-system-sh4'))
    if not qemu.is_file() or not os.access(qemu, os.X_OK):
        return False
    cfg = PROFILES.get(profile)
    if not cfg:
        return False
    return all(Path(cfg[k]).is_file() for k in ('nand', 'mdp', 'kernel', 'bios'))


class ZP80Emulator:
    """Disposable full-system ZP80 QEMU instance connected to an isolated TAP or user-net."""

    def __init__(
        self,
        *,
        profile: str = 's1-latest',
        tap: str | None = None,
        expected_ip: str = '192.168.77.20',
        user_forward_port: int | None = None,
        work_dir: Path | None = None,
    ):
        if profile not in PROFILES:
            raise ValueError(f'Unknown ZP80 profile {profile!r}; choose from {sorted(PROFILES)}')
        self.profile = profile
        self.cfg = PROFILES[profile]
        self.tap = tap
        self.expected_ip = expected_ip
        self.user_forward_port = user_forward_port
        self._owned_dir = work_dir is None
        # Keep socket directory short for AF_UNIX sun_path limit.
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix='zp80e2e-', dir='/tmp'))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.nand_copy = self.work_dir / 'nand.bin'
        self.qmp_sock = self.work_dir / 'qmp.sock'
        self.console_sock = self.work_dir / 'console.sock'
        self.mcu_sock = self.work_dir / 'mcu.sock'
        self.mcu_control_sock = self.work_dir / 'mcu-control.sock'
        self.serial_log = self.work_dir / 'serial.log'
        self.qemu_log = self.work_dir / 'qemu.log'
        self.process_log = self.work_dir / 'process.log'
        self.mcu_log = self.work_dir / 'mcu.log'
        self.qemu_proc: subprocess.Popen | None = None
        self.mcu_proc: subprocess.Popen | None = None
        self.ip: str | None = None
        self.port: int = 1400
        self.udn: str | None = None
        self.room_name: str | None = None
        atexit.register(self.stop)

    @property
    def base_url(self) -> str:
        if self.tap:
            return f'http://{self.ip or self.expected_ip}:{self.port}'
        return f'http://127.0.0.1:{self.port}'

    def _qmp(self, name: str, arguments: dict | None = None) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(self.qmp_sock))
            stream = sock.makefile('rwb', buffering=0)
            json.loads(stream.readline())
            for msg in ({'execute': 'qmp_capabilities'}, {'execute': name, 'arguments': arguments or {}}):
                stream.write(json.dumps(msg).encode() + b'\n')
                while True:
                    ans = json.loads(stream.readline())
                    if 'error' in ans:
                        raise RuntimeError(ans['error'])
                    if 'return' in ans:
                        break
            return ans['return']

    def start(self, *, timeout: float = 120.0) -> dict:
        if not available(self.profile):
            raise RuntimeError(f'ZP80 emulator assets unavailable for profile {self.profile}')
        shutil.copyfile(self.cfg['nand'], self.nand_copy)

        qemu = Path(os.environ.get('ZP80_QEMU', ZP80_ROOT / 'build/qemu-system-sh4')).resolve()
        if self.tap:
            nic = f'tap,model=rtl8139,ifname={self.tap},script=no,downscript=no,mac={self.cfg["mac"]}'
            self.port = 1400
        else:
            if not self.user_forward_port:
                with socket.socket() as s:
                    s.bind(('127.0.0.1', 0))
                    self.user_forward_port = s.getsockname()[1]
            self.port = self.user_forward_port
            nic = (
                f'user,model=rtl8139,mac={self.cfg["mac"]},restrict=on,'
                f'hostfwd=tcp:127.0.0.1:{self.port}-:1400'
            )

        machine = f'zp80,nand-image={self.nand_copy}' + (',zimage=on' if self.cfg['zimage'] else '')
        cmd = [
            str(qemu),
            '-L', str(ZP80_ROOT / 'qemu-data'),
            '-M', machine,
            '-m', '32M',
            '-cpu', 'sh7751,frchg-pr1=on',
            '-global', 'rtl8139.sonos-external-phy=on',
            '-display', 'none', '-monitor', 'none',
            '-chardev', f'socket,id=console,path={self.console_sock},server=on,wait=off,logfile={self.serial_log}',
            '-serial', 'chardev:console',
            '-chardev', f'socket,id=mcu,path={self.mcu_sock},server=on,wait=off',
            '-serial', 'chardev:mcu',
            '-qmp', f'unix:{self.qmp_sock},server=on,wait=off',
            '-bios', str(self.cfg['bios']),
            '-kernel', str(self.cfg['kernel']),
            '-device', f'loader,file={self.cfg["mdp"]},addr=0x0c000800',
            '-nic', nic,
            '-no-reboot',
            '-d', 'guest_errors,unimp',
            '-D', str(self.qemu_log),
            '-S',
        ]
        with self.process_log.open('ab') as out:
            self.qemu_proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True
            )

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self.qemu_proc.poll() is not None:
                raise RuntimeError(f'ZP80 QEMU exited early: {self.process_log.read_text(errors="replace")}')
            try:
                self._qmp('query-status')
                break
            except (OSError, ValueError):
                time.sleep(0.1)
        else:
            raise TimeoutError('ZP80 QEMU QMP monitor did not appear')

        # Start isolated M16 MCU peripheral model against run-local sockets.
        with self.mcu_log.open('ab') as out:
            self.mcu_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ZP80_ROOT / 'mcu.py'),
                    'serve',
                    '--qemu-socket', str(self.mcu_sock),
                    '--control', str(self.mcu_control_sock),
                    '--trace', str(self.work_dir / 'mcu-trace.jsonl'),
                    '--state', str(self.work_dir / 'mcu-state.json'),
                ],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self.mcu_proc.poll() is not None:
                raise RuntimeError(f'ZP80 MCU exited early: {self.mcu_log.read_text(errors="replace")}')
            if self.mcu_control_sock.exists():
                break
            time.sleep(0.1)
        else:
            raise TimeoutError('ZP80 MCU control socket did not appear')

        self._qmp('cont')
        return self.wait_ready(timeout=timeout)

    def wait_ready(self, *, timeout: float = 120.0) -> dict:
        """Wait until ZP80 anacapad serves /xml/device_description.xml over HTTP."""
        deadline = time.monotonic() + timeout
        target_host = self.expected_ip if self.tap else '127.0.0.1'
        url = f'http://{target_host}:{self.port}/xml/device_description.xml'
        last_err = ''
        while time.monotonic() < deadline:
            if self.qemu_proc and self.qemu_proc.poll() is not None:
                raise RuntimeError(f'ZP80 QEMU exited while booting: {self.serial_log.read_text(errors="replace")[-1500:]}')
            try:
                with urllib.request.urlopen(url, timeout=2.0) as resp:
                    xml = resp.read().decode('utf-8', errors='replace')
                if resp.status == 200 and 'RINCON_' in xml:
                    self.ip = target_host
                    m_udn = re.search(r'<UDN>uuid:(RINCON_[^<]+)</UDN>', xml)
                    m_room = re.search(r'<roomName>([^<]+)</roomName>', xml)
                    self.udn = m_udn.group(1) if m_udn else None
                    self.room_name = m_room.group(1) if m_room else None
                    return {
                        'ip': self.ip,
                        'port': self.port,
                        'udn': self.udn,
                        'room_name': self.room_name,
                        'base_url': self.base_url,
                    }
            except (OSError, urllib.error.URLError) as exc:
                last_err = str(exc)
            time.sleep(1.0)
        tail = self.serial_log.read_text(errors='replace')[-2000:] if self.serial_log.exists() else ''
        raise TimeoutError(f'ZP80 did not become HTTP ready at {url}: {last_err}\nSerial tail:\n{tail}')

    def exec(self, command: str, *, timeout: float = 30.0) -> str:
        """Run a short command over the ZP80 BusyBox serial console."""
        marker = '__ZP80_E2E_' + secrets.token_hex(6) + '__'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(self.console_sock))

            def send_paced(text: str) -> None:
                for b in text.encode() + b'\r':
                    sock.sendall(bytes([b]))
                    time.sleep(0.015)

            def read_until(pred, dl: float) -> bytes:
                buf = bytearray()
                while time.monotonic() < dl:
                    sock.settimeout(min(0.5, max(0.05, dl - time.monotonic())))
                    try:
                        chunk = sock.recv(16384)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if pred(bytes(buf)):
                        return bytes(buf)
                raise TimeoutError(f'Serial timeout; tail: {bytes(buf).decode(errors="replace")[-1000:]}')

            dl = time.monotonic() + timeout
            send_paced('')
            read_until(lambda d: bool(re.search(rb'(?:^|[\r\n])# ', d)), dl)
            send_paced(f'{command}; echo {marker}')
            raw = read_until(lambda d: b'\n' + marker.encode() + b'\r\n' in d, dl)
            return raw.decode('utf-8', errors='replace')

    def mcu(self, action: str, *, buttons: str | None = None, seconds: float = 0.2) -> dict:
        """Send a control command to the ZP80 M16 MCU model (status, press, down, up, release-all)."""
        req: dict = {'action': action}
        if buttons is not None:
            req['buttons'] = buttons
        if action == 'press':
            req['seconds'] = seconds
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(self.mcu_control_sock))
            sock.sendall(json.dumps(req).encode() + b'\n')
            line = sock.makefile('rb').readline()
        resp = json.loads(line)
        if not resp.get('ok'):
            raise RuntimeError(resp.get('error', 'MCU command failed'))
        return resp['result']

    def stop(self) -> None:
        if self.qemu_proc and self.qemu_proc.poll() is None:
            try:
                self._qmp('quit')
            except Exception:
                pass
            try:
                self.qemu_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.qemu_proc.kill()
                self.qemu_proc.wait(timeout=5)
        self.qemu_proc = None
        if self.mcu_proc and self.mcu_proc.poll() is None:
            self.mcu_proc.terminate()
            try:
                self.mcu_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.mcu_proc.kill()
                self.mcu_proc.wait(timeout=5)
        self.mcu_proc = None
        if self._owned_dir and self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)

    def __enter__(self) -> 'ZP80Emulator':
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()
