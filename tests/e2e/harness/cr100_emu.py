"""Isolated disposable runner for the real SH4 CR100 emulator (RE100 R29 CFW and Stock 4.3).

Prepares a cached read-only host-peer baseline image once from the immutable .ext4.zst
archives under /home/daniel/projects/Cr100-Emulator/images/ (never touching original
archives or disks), then creates a disposable qcow2 overlay for each test session.

Only the CR100 controller firmware (hh.anacapad + Flash UI + RE100 shims) runs in the
SH4 guest; its ath0 interface connects directly over a Linux TAP interface to the host's
isolated controller bridge (192.168.69.0/24) where the real Cr100-Bridge runs natively.
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

from PIL import Image

CR100_EMU_ROOT = Path(os.environ.get('CR100_EMULATOR_ROOT', '/home/daniel/projects/Cr100-Emulator'))
CR100_IMAGES = CR100_EMU_ROOT / 'images'
CR100_KERNEL = CR100_EMU_ROOT / 'workspace/research/cr100-emulator/vm/sh4-fallback/zImage'
CACHE_DIR = Path(os.environ.get('CR100_E2E_CACHE', '/tmp/cr100-e2e-cache'))

FRAME_BYTES = 153600  # 320x240 RGB565
PAGE = 4096

PROFILES = {
    'r29': {
        'archive': CR100_IMAGES / 're100-r29-guest.ext4.zst',
        'crroot': '/crroot432',
        'mgmt_mac': '52:54:00:09:34:56',
        'cr100_mac': '02:00:00:09:01:00',
        'peer_mac': '02:00:00:09:00:80',
        'household': 'Sonos_E2E_BRIDGE_LAB',
        'link_key': '00112233445566778899aabbccddeeff',
    },
    'stock': {
        'archive': CR100_IMAGES / 'native-rootfs.ext4.zst',
        'crroot': '/crroot',
        'mgmt_mac': '52:54:00:12:34:56',
        'cr100_mac': '02:00:00:00:01:00',
        'peer_mac': '02:00:00:00:00:80',
        'household': 'Sonos_E2E_STOCK_LAB',
        'link_key': '00112233445566778899aabbccddeeff',
    },
}

DEFAULT_LAB_TOKEN = 'e2e0123456789abcdef0123456789abcdef0123456789abcdef0123456789abc'


def _find_qemu_sh4() -> tuple[str | None, dict[str, str]]:
    env = dict(os.environ)
    local_qemu = CR100_EMU_ROOT / '.local/qemu/usr'
    explicit = os.environ.get('QEMU_SH4')
    if explicit and os.access(explicit, os.X_OK):
        return explicit, env
    system = shutil.which('qemu-system-sh4')
    if system:
        return system, env
    cand = local_qemu / 'bin/qemu-system-sh4'
    if cand.is_file() and os.access(cand, os.X_OK):
        libs = str(local_qemu / 'lib/x86_64-linux-gnu')
        env['LD_LIBRARY_PATH'] = f'{libs}:{env["LD_LIBRARY_PATH"]}' if env.get('LD_LIBRARY_PATH') else libs
        env.setdefault('QEMU_DATA_DIR', str(local_qemu / 'share/qemu'))
        return str(cand), env
    return None, env


def available(profile: str = 'r29') -> bool:
    qemu, _ = _find_qemu_sh4()
    cfg = PROFILES.get(profile)
    if not qemu or not cfg or not shutil.which('qemu-img'):
        return False
    return CR100_KERNEL.is_file() and cfg['archive'].is_file()


def rgb565_to_image(raw: bytes) -> Image.Image:
    """Convert raw 320x240 little-endian RGB565 CR100 framebuffer into an RGB PIL Image."""
    if len(raw) != FRAME_BYTES:
        raise ValueError(f'Expected {FRAME_BYTES} bytes, got {len(raw)}')
    pixels = struct.unpack('<76800H', raw)
    rgb = bytearray(76800 * 3)
    idx = 0
    for px in pixels:
        r = ((px >> 11) & 0x1F) * 255 // 31
        g = ((px >> 5) & 0x3F) * 255 // 63
        b = (px & 0x1F) * 255 // 31
        rgb[idx] = r
        rgb[idx + 1] = g
        rgb[idx + 2] = b
        idx += 3
    return Image.frombytes('RGB', (320, 240), bytes(rgb))


def ocr_image(img: Image.Image) -> str:
    """Run Tesseract OCR on a 3x upscaled CR100 framebuffer for crisp small-font recognition."""
    if not shutil.which('tesseract'):
        return ''
    big = img.resize((img.width * 3, img.height * 3), Image.Resampling.NEAREST).convert('L')
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tf:
        tmp = Path(tf.name)
    try:
        big.save(tmp)
        res = subprocess.run(
            ['tesseract', str(tmp), 'stdout', '--psm', '6'],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return res.stdout
    finally:
        tmp.unlink(missing_ok=True)


def _sudo(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    if os.geteuid() == 0:
        return subprocess.run(cmd, check=check, capture_output=True, text=True)
    return subprocess.run(['sudo', '-n', *cmd], check=check, capture_output=True, text=True)


def prepare_cached_baseline(
    profile: str,
    *,
    cr100_ip: str = '192.168.69.50',
    bridge_ip: str = '192.168.69.1',
) -> Path:
    """Create a host-peer-ready read-only ext4 baseline image cached under CACHE_DIR.

    Patches ONLY the extracted cached copy (never the original archive):
    - Removes guest-side zp80_peer.py & peer namespace from S98cr100lab / lab_net.py
    - Configures cr100 namespace ath0 to cr100_ip/24 with default route & DNS -> bridge_ip
    - Sets deterministic lab_token and localsettings HouseholdID + wifi.txt WEPKey
    """
    cfg = PROFILES[profile]
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sig = hashlib.sha256(
        f'v3:{profile}:{cr100_ip}:{bridge_ip}:{cfg["household"]}:{cfg["peer_mac"]}:{cfg["cr100_mac"]}'.encode()
    ).hexdigest()[:12]
    target = CACHE_DIR / f'cr100-{profile}-{sig}.ext4'
    if target.is_file():
        return target

    staging = CACHE_DIR / f'.staging-{profile}-{os.getpid()}.ext4'
    mnt = CACHE_DIR / f'.mnt-{profile}-{os.getpid()}'
    mnt.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(['zstd', '-d', '-f', str(cfg['archive']), '-o', str(staging)], check=True, capture_output=True)
        # Replay journal / clean ext4 before mounting rw.
        subprocess.run(['e2fsck', '-p', '-f', str(staging)], check=False, capture_output=True)
        _sudo(['mount', '-o', 'loop', str(staging), str(mnt)])
        try:
            # 1. Patch S98cr100lab so only cr100 namespace is configured and guest zp80_peer is NOT started.
            s98 = mnt / 'etc/init.d/S98cr100lab'
            s98_text = s98.read_text()
            s98_text = s98_text.replace(
                'if [ "$cr100_radio" = 1 ] && [ "$peer_radio" = 1 ]; then',
                'if [ "$cr100_radio" = 1 ]; then',
            )
            s98_text = re.sub(
                r'\n\s*if \[ -f /run/cr100-network-lab\.ready \] && \[ -f /opt/cr100-lab/zp80_peer\.py \]; then\n.*?\n\s*fi\n',
                '\n',
                s98_text,
                flags=re.S,
            )
            _sudo(['tee', str(s98)], check=True) if False else None
            # Write patched files cleanly via helper script under sudo.
            patch_script = f'''
from pathlib import Path
import os, re

mnt = Path({str(mnt)!r})
crroot = mnt / {cfg["crroot"].lstrip("/")!r}

# 1. S98cr100lab: host-peer mode (cr100 namespace only, no guest zp80_peer)
s98 = mnt / 'etc/init.d/S98cr100lab'
s98.write_text({s98_text!r})
os.chmod(s98, 0o755)

# 2. lab_net.py: single cr100 namespace with bridge subnet IP, default route, multicast, broadcast
lab_net = mnt / 'opt/cr100-lab/lab_net.py'
net_src = lab_net.read_text()
net_src = re.sub(
    r"NAMES=\\{{.*?\\}}",
    "NAMES={{'cr100':({cfg['cr100_mac']!r},'ath0','{cr100_ip}/24')}}",
    net_src,
    flags=re.S,
)
if "['route','add','default'" not in net_src:
    net_src = net_src.replace(
        "['route','add','255.255.255.255','dev',target],",
        "['route','add','255.255.255.255','dev',target],\\n        ['route','add','default','via',{bridge_ip!r},'dev',target],",
    )
lab_net.write_text(net_src)
os.chmod(lab_net, 0o644)

# 3. Deterministic lab_token
tok = mnt / 'opt/cr100-lab/lab_token'
tok.write_text({DEFAULT_LAB_TOKEN!r} + '\\n')
os.chmod(tok, 0o600)

# 4. Configure household ID and WEPKey inside chroot jffs
jffs = crroot / 'jffs'
jffs.mkdir(parents=True, exist_ok=True)
ls = jffs / 'localsettings.txt'
ls_text = ls.read_text() if ls.exists() else 'Version: [1.0]\\nNewSortOrder: []\\nHouseholdForgotten: [0]\\n'
ls_text = re.sub(r'HouseholdID: \\[[^\\]]*\\]', 'HouseholdID: [{cfg["household"]}]', ls_text)
ls_text = re.sub(r'HouseholdIDs: \\[[^\\]]*\\]', 'HouseholdIDs: [{cfg["household"]}]', ls_text)
if 'HouseholdID:' not in ls_text:
    ls_text += 'HouseholdID: [{cfg["household"]}]\\nHouseholdIDs: [{cfg["household"]}]\\n'
ls.write_text(ls_text)

wifi = jffs / 'wifi.txt'
wifi.write_text('Version: [1.0]\\nWEPKey: [{cfg["link_key"].upper()}]\\nChannel: [2412]\\n')

# 5. Configure DNS inside chroot to point to bridge_ip (for Online Updates DNS spoof)
etc_dir = crroot / 'etc'
etc_dir.mkdir(parents=True, exist_ok=True)
(etc_dir / 'resolv.conf').write_text('nameserver {bridge_ip}\\n')
# Also write host /etc/resolv.conf inside guest
(mnt / 'etc/resolv.conf').write_text('nameserver {bridge_ip}\\n')
'''
            res = subprocess.run(
                (['sudo', '-n'] if os.geteuid() != 0 else []) + [sys.executable, '-c', patch_script],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f'Failed to patch CR100 baseline: {res.stderr}')
        finally:
            _sudo(['umount', str(mnt)])
        staging.chmod(0o444)
        staging.replace(target)
        return target
    finally:
        if staging.exists():
            staging.unlink(missing_ok=True)
        shutil.rmtree(mnt, ignore_errors=True)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class CR100Emulator:
    """Disposable full-system SH4 CR100 emulator attached directly to an isolated Linux TAP."""

    def __init__(
        self,
        *,
        profile: str = 'r29',
        tap: str,
        cr100_ip: str = '192.168.69.50',
        bridge_ip: str = '192.168.69.1',
        work_dir: Path | None = None,
    ):
        if profile not in PROFILES:
            raise ValueError(f'Unknown CR100 profile {profile!r}')
        self.profile = profile
        self.cfg = PROFILES[profile]
        self.tap = tap
        self.cr100_ip = cr100_ip
        self.bridge_ip = bridge_ip
        self.crroot = self.cfg['crroot']
        self.mac = self.cfg['cr100_mac']
        self.household = self.cfg['household']
        self.link_key = self.cfg['link_key']
        self._owned_dir = work_dir is None
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix='cr100e2e-', dir='/tmp'))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.overlay = self.work_dir / 'overlay.qcow2'
        self.qmp_sock = self.work_dir / 'qmp.sock'
        self.mem_sock = self.work_dir / 'mem.sock'
        self.console_sock = self.work_dir / 'console.sock'
        self.serial_log = self.work_dir / 'serial.log'
        self.qemu_log = self.work_dir / 'qemu.log'
        self.control_port = _free_port()
        self.agent_port = _free_port()
        self.proc: subprocess.Popen | None = None
        self._fb_pages: list[int] | None = None
        self._qmp_lock = threading.Lock()
        atexit.register(self.stop)

    def start(self, *, timeout: float = 180.0) -> dict:
        qemu, env = _find_qemu_sh4()
        if not qemu:
            raise RuntimeError('qemu-system-sh4 unavailable')
        baseline = prepare_cached_baseline(self.profile, cr100_ip=self.cr100_ip, bridge_ip=self.bridge_ip)
        subprocess.run(
            ['qemu-img', 'create', '-f', 'qcow2', '-F', 'raw', '-b', str(baseline), str(self.overlay)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        cmd = [
            qemu,
            '-M', 'r2d', '-cpu', 'sh7785', '-m', '128M',
            '-display', 'none', '-monitor', 'none',
            '-nic', (
                f'user,model=rtl8139,mac={self.cfg["mgmt_mac"]},restrict=on,'
                f'hostfwd=tcp:127.0.0.1:{self.control_port}-:22345,'
                f'hostfwd=tcp:127.0.0.1:{self.agent_port}-:22346'
            ),
            '-kernel', str(CR100_KERNEL),
            '-append', 'printk.time=0 root=/dev/sda console=ttySC1',
            '-drive', f'file={self.overlay},format=qcow2,if=ide,index=0',
            '-chardev', f'socket,id=labconsole,path={self.console_sock},server=on,wait=off,logfile={self.serial_log}',
            '-serial', 'null', '-serial', 'chardev:labconsole',
            '-qmp', f'unix:{self.qmp_sock},server=on,wait=off',
            '-qmp', f'unix:{self.mem_sock},server=on,wait=off',
            '-netdev', f'tap,id=cr100radio,ifname={self.tap},script=no,downscript=no',
            '-device', f'rtl8139,netdev=cr100radio,mac={self.cfg["cr100_mac"]}',
        ]
        if env.get('QEMU_DATA_DIR'):
            cmd[1:1] = ['-L', env['QEMU_DATA_DIR']]

        with self.qemu_log.open('ab') as log:
            self.proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
            )
        return self.wait_ready(timeout=timeout)

    def _agent(self, request: dict, *, timeout: float = 30.0) -> dict:
        payload = dict(request, token=DEFAULT_LAB_TOKEN)
        with socket.create_connection(('127.0.0.1', self.agent_port), timeout=5.0) as sock:
            sock.settimeout(timeout)
            sock.sendall(json.dumps(payload).encode() + b'\n')
            line = sock.makefile('rb').readline(4 * 1024 * 1024 + 1)
        result = json.loads(line)
        if not result.get('ok'):
            raise RuntimeError(result.get('error', 'CR100 guest agent failed'))
        return result

    def exec(self, argv: list[str], *, namespace: str | None = None, timeout: float = 30.0) -> dict:
        res = self._agent({'op': 'exec', 'argv': list(argv), 'namespace': namespace, 'timeout': timeout}, timeout=timeout + 10)
        return {
            'returncode': res['returncode'],
            'stdout': base64.b64decode(res['stdout']).decode('utf-8', errors='replace'),
            'stderr': base64.b64decode(res['stderr']).decode('utf-8', errors='replace'),
        }

    def control(self, operation: dict, *, timeout: float = 30.0) -> tuple[dict, bytes]:
        with socket.create_connection(('127.0.0.1', self.control_port), timeout=5.0) as sock:
            sock.settimeout(timeout)
            sock.sendall(json.dumps(operation).encode() + b'\n')
            stream = sock.makefile('rb')
            header = json.loads(stream.readline(65537))
            if not header.get('ok'):
                raise RuntimeError(header.get('error', 'CR100 control operation failed'))
            data = stream.read(header.get('size', 0))
        return header, data

    def key(self, name: str) -> dict:
        # A nonzero boot framebuffer can precede input readiness. Retry only
        # the controller's explicit refusal before it accepts the first key.
        deadline = time.monotonic() + 30
        while True:
            try:
                return self.control({'key': name})[0]
            except RuntimeError as error:
                if str(error) != 'Waiting for the first completed firmware display' or time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    def wheel(self, steps: int) -> None:
        name = 'wheel_up' if steps < 0 else 'wheel_down'
        for _ in range(abs(int(steps))):
            self.key(name)
            time.sleep(0.15)

    def wait_ready(self, *, timeout: float = 180.0) -> dict:
        """Wait for guest lab_agent, private network, and first live CR100 firmware framebuffer."""
        deadline = time.monotonic() + timeout
        # 1. Wait for lab_agent
        while time.monotonic() < deadline:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f'CR100 QEMU exited during boot: {self.qemu_log.read_text(errors="replace")}')
            try:
                res = self.exec(['/bin/sh', '-c', 'test -f /run/cr100-network-lab.ready && echo READY'], timeout=10)
                if 'READY' in res['stdout']:
                    break
            except Exception:
                pass
            time.sleep(2.0)
        else:
            raise TimeoutError(f'CR100 guest lab agent/network not ready within {timeout}s')

        # 2. Wait for CR100 hh.anacapad HTTP status (:3400) AND live framebuffer
        last_err = ''
        while time.monotonic() < deadline:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError('CR100 QEMU exited while waiting for firmware UI')
            try:
                # Confirm hh.anacapad HTTP status server is responding on the controller network
                self.status_http('uptime', timeout=2.0)
                raw = self.read_framebuffer_raw()
                if len(raw) == FRAME_BYTES and any(b != 0 for b in raw[:4096]):
                    return {
                        'profile': self.profile,
                        'ip': self.cr100_ip,
                        'mac': self.mac,
                        'household': self.household,
                    }
            except Exception as exc:
                last_err = str(exc)
            time.sleep(2.0)
        raise TimeoutError(f'CR100 firmware framebuffer did not become live: {last_err}')

    def locate_framebuffer(self) -> list[int]:
        """Locate guest physical pages backing cr100-fb.raw for zero-CPU QMP memory dumps."""
        query = (
            'for pid in $(pidof hh.anacapad.embedded hh.anacapad); do '
            'line=$(grep ramdisk/tmp/cr100-fb.raw /proc/$pid/maps | head -1); '
            '[ -n "$line" ] || continue; '
            'dd if=/proc/$pid/pagemap bs=8 skip=$((0x${line%%-*} / 4096)) count=38 2>/dev/null '
            '| xxd -p | tr -d "\\n"; break; done'
        )
        raw_hex = self.exec(['/bin/sh', '-c', query])['stdout'].strip()
        if not raw_hex:
            raise RuntimeError('cr100-fb.raw is not mapped')
        raw = bytes.fromhex(raw_hex)
        entries = [int.from_bytes(raw[i:i + 8], 'little') for i in range(0, len(raw), 8)]
        if len(entries) != 38 or not all(e >> 63 for e in entries):
            raise RuntimeError('Framebuffer physical pages not present')
        self._fb_pages = [(e & ((1 << 55) - 1)) * PAGE for e in entries]
        return self._fb_pages

    def read_framebuffer_raw(self) -> bytes:
        """Read 320x240 RGB565 bytes via QMP pmemsave (if mapped) or fallback to control_server snapshot."""
        if self._fb_pages is None:
            try:
                self.locate_framebuffer()
            except Exception:
                self._fb_pages = None
        if self._fb_pages is not None:
            scratch = self.work_dir / f'fb-{os.getpid()}.bin'
            data = bytearray()
            with self._qmp_lock, socket.socket(socket.AF_UNIX) as client:
                client.settimeout(10)
                client.connect(str(self.mem_sock))
                stream = client.makefile('rwb', buffering=0)

                def cmd(name: str, **arguments) -> None:
                    stream.write(json.dumps({'execute': name, 'arguments': arguments}).encode() + b'\n')
                    while True:
                        reply = json.loads(stream.readline())
                        if 'error' in reply:
                            raise RuntimeError(reply['error'].get('desc', 'QMP error'))
                        if 'return' in reply:
                            return

                stream.readline()
                cmd('qmp_capabilities')
                idx = 0
                while idx < len(self._fb_pages):
                    run = 1
                    while idx + run < len(self._fb_pages) and self._fb_pages[idx + run] == self._fb_pages[idx] + run * PAGE:
                        run += 1
                    cmd('pmemsave', val=self._fb_pages[idx], size=run * PAGE, filename=str(scratch))
                    data.extend(scratch.read_bytes())
                    idx += run
            scratch.unlink(missing_ok=True)
            return bytes(data[:FRAME_BYTES])
        # Fallback 1: direct guest file read of cr100-fb.raw (for R29 wrapper where control_server pread fails)
        try:
            res = self._agent({'op': 'get', 'path': f'{self.crroot}/ramdisk/tmp/cr100-fb.raw'}, timeout=15)
            raw = base64.b64decode(res['data'])
            if len(raw) == FRAME_BYTES:
                return raw
        except Exception:
            pass
        # Fallback 2: control_server snapshot (stock 4.3)
        _, data = self.control({'key': 'snapshot'})
        return data

    def capture(self, destination: Path | None = None) -> Image.Image:
        img = rgb565_to_image(self.read_framebuffer_raw())
        if destination is not None:
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            img.save(destination)
        return img

    def ocr(self, save_path: Path | None = None) -> str:
        img = self.capture(save_path)
        return ocr_image(img)

    def wait_screen_stable(self, *, quiet: float = 1.5, timeout: float = 20.0) -> bytes:
        deadline = time.monotonic() + timeout
        prev = self.read_framebuffer_raw()
        stable_since = time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(0.4)
            cur = self.read_framebuffer_raw()
            if cur == prev:
                if time.monotonic() - stable_since >= quiet:
                    return cur
            else:
                prev = cur
                stable_since = time.monotonic()
        return prev

    def wait_screen_contains(self, needle: str, *, timeout: float = 40.0, save_path: Path | None = None) -> str:
        """Poll OCR on the live CR100 framebuffer until needle appears (case-insensitive)."""
        deadline = time.monotonic() + timeout
        needle_l = needle.lower()
        last_text = ''
        while time.monotonic() < deadline:
            last_text = self.ocr(save_path)
            if needle_l in last_text.lower():
                return last_text
            time.sleep(1.5)
        raise AssertionError(f'Expected {needle!r} on CR100 screen within {timeout}s; last OCR:\n{last_text}')

    def status_http(self, path: str, *, timeout: float = 5.0) -> str:
        """Fetch http://<cr100_ip>:3400/status/<path> directly over the isolated controller bridge."""
        url = f'http://{self.cr100_ip}:3400/status/{path.lstrip("/")}'
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read().decode('utf-8', errors='replace')

    def _qmp_quit(self) -> None:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(self.qmp_sock))
            stream = client.makefile('rwb', buffering=0)
            stream.readline()
            stream.write(b'{"execute":"qmp_capabilities"}\n')
            stream.readline()
            stream.write(b'{"execute":"quit"}\n')
            stream.readline()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self._qmp_quit()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None
        if self._owned_dir and self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)

    def __enter__(self) -> 'CR100Emulator':
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()
