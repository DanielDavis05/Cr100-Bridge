"""Isolated L2 virtual Ethernet bridges, TAP interfaces, and scoped DHCP/DNS for emulator E2E tests.

Creates two completely host-isolated Linux bridges that never attach to the host's LAN NIC:
- Controller segment (default br-cr100-e2e, 192.168.69.1/24): connects Bridge <-> Emulated CR100.
- Virtual LAN segment (default br-lan-e2e, 192.168.77.1/24): connects Bridge <-> Emulated ZP80 + external mocks.

Both segments support real L2 multicast (SSDP 239.255.255.250), broadcast (Netstart 255.255.255.255),
DHCP, and DNS spoofing without leaking any traffic onto the physical network.
"""
from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


def _run(cmd: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        check=check,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
    )


def _sudo(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    if os.geteuid() == 0:
        return _run(cmd, check=check)
    return _run(['sudo', '-n', *cmd], check=check)


def can_create_tap() -> bool:
    """Return True if passwordless sudo (or root) and iproute2 are available."""
    if not shutil.which('ip'):
        return False
    if os.geteuid() == 0:
        return True
    res = _run(['sudo', '-n', 'true'], check=False)
    return res.returncode == 0


class IsolatedNetworkLab:
    """Manages isolated Linux bridges, TAPs, and scoped dnsmasq instances for emulator E2E."""

    def __init__(
        self,
        *,
        cr100_bridge: str = 'br-cr100-e2e',
        cr100_tap: str = 'tap-cr100-e2e',
        cr100_ip: str = '192.168.69.1',
        cr100_mac: str = '02:00:00:09:00:80',
        lan_bridge: str = 'br-lan-e2e',
        lan_tap: str = 'tap-zp80-e2e',
        lan_ip: str = '192.168.77.1',
        zp80_ip: str = '192.168.77.20',
        work_dir: Path | None = None,
    ):
        self.cr100_bridge = cr100_bridge
        self.cr100_tap = cr100_tap
        self.cr100_ip = cr100_ip
        self.cr100_mac = cr100_mac
        self.lan_bridge = lan_bridge
        self.lan_tap = lan_tap
        self.lan_ip = lan_ip
        self.zp80_ip = zp80_ip
        self._owned_dir = work_dir is None
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix='cr100-netlab-'))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._procs: list[subprocess.Popen] = []
        self._started = False
        self.cr100_leases = self.work_dir / 'cr100.leases'
        self.lan_leases = self.work_dir / 'lan.leases'
        atexit.register(self.stop)

    def _delete_link(self, name: str) -> None:
        _sudo(['ip', 'link', 'del', name], check=False)

    def _setup_bridge_and_tap(self, bridge: str, tap: str, cidr: str, mac: str | None = None) -> None:
        self._delete_link(tap)
        self._delete_link(bridge)
        _sudo(['ip', 'link', 'add', bridge, 'type', 'bridge', 'stp_state', '0'])
        if mac:
            _sudo(['ip', 'link', 'set', bridge, 'address', mac])
        # Disable IPv6 on test bridges so no stray RA/ND chatter occurs.
        _sudo(['sysctl', '-qw', f'net.ipv6.conf.{bridge}.disable_ipv6=1'], check=False)
        _sudo(['ip', 'addr', 'add', cidr, 'dev', bridge])
        _sudo(['ip', 'link', 'set', bridge, 'up'])
        # Disable multicast snooping so SSDP multicast always floods to QEMU TAPs reliably.
        mcast = Path(f'/sys/class/net/{bridge}/bridge/multicast_snooping')
        if mcast.exists():
            _sudo(['sh', '-c', f'echo 0 > {mcast}'], check=False)

        user = os.environ.get('USER') or str(os.getuid())
        _sudo(['ip', 'tuntap', 'add', 'dev', tap, 'mode', 'tap', 'user', user])
        _sudo(['sysctl', '-qw', f'net.ipv6.conf.{tap}.disable_ipv6=1'], check=False)
        _sudo(['ip', 'link', 'set', tap, 'master', bridge])
        _sudo(['ip', 'link', 'set', tap, 'up'])

    def start(self, *, enable_cr100_dns: bool = True) -> None:
        if self._started:
            return
        if not can_create_tap():
            raise RuntimeError('Passwordless sudo and iproute2 are required for IsolatedNetworkLab')

        self._setup_bridge_and_tap(
            self.cr100_bridge, self.cr100_tap, f'{self.cr100_ip}/24', mac=self.cr100_mac
        )
        self._setup_bridge_and_tap(
            self.lan_bridge, self.lan_tap, f'{self.lan_ip}/24'
        )
        # Ensure multicast route exists for SSDP discovery on the virtual LAN bridge too.
        _sudo(['ip', 'route', 'replace', '239.255.255.250/32', 'dev', self.lan_bridge], check=False)

        # Start isolated DHCP on br-lan-e2e so the ZP80 emulator always receives a deterministic IP.
        self.lan_leases.write_text('')
        lan_log = self.work_dir / 'dnsmasq-lan.log'
        lan_cmd = [
            'sudo', '-n', 'dnsmasq',
            '--keep-in-foreground',
            '--no-daemon',
            '--conf-file=/dev/null',
            '--bind-interfaces',
            f'--interface={self.lan_bridge}',
            '--except-interface=lo',
            '--port=0',
            f'--dhcp-range={self.zp80_ip},{self.zp80_ip},255.255.255.0,1h',
            f'--dhcp-option=option:router,{self.lan_ip}',
            f'--dhcp-leasefile={self.lan_leases}',
            '--pid-file=',
            '--log-dhcp',
            f'--log-facility={lan_log}',
        ]
        self._procs.append(subprocess.Popen(lan_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

        # Optionally start scoped DNS spoof on br-cr100-e2e (exact production update spoofing).
        if enable_cr100_dns:
            cr100_dns_log = self.work_dir / 'dnsmasq-cr100.log'
            cr100_cmd = [
                'sudo', '-n', 'dnsmasq',
                '--keep-in-foreground',
                '--no-daemon',
                '--conf-file=/dev/null',
                '--bind-interfaces',
                f'--listen-address={self.cr100_ip}',
                '--except-interface=lo',
                '--no-resolv',
                '--no-hosts',
                '--port=53',
                f'--address=/update.sonos.com/{self.cr100_ip}',
                f'--address=/update-firmware.sonos.com/{self.cr100_ip}',
                f'--address=/system-api.sonos.com/{self.cr100_ip}',
                '--pid-file=',
                f'--log-facility={cr100_dns_log}',
            ]
            self._procs.append(subprocess.Popen(cr100_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

        time.sleep(0.3)
        self._started = True

    def write_cr100_lease(self, mac: str, ip: str, hostname: str = 'SonosCR') -> Path:
        """Write a dnsmasq-format lease line so zoneplayers/webui know the CR100's IP <-> MAC."""
        expiry = int(time.time()) + 3600
        self.cr100_leases.write_text(f'{expiry} {mac.lower()} {ip} {hostname} *\n')
        return self.cr100_leases

    def stop(self) -> None:
        for proc in self._procs:
            try:
                _sudo(['kill', '-TERM', str(proc.pid)], check=False)
                proc.wait(timeout=3)
            except Exception:
                _sudo(['kill', '-KILL', str(proc.pid)], check=False)
        self._procs.clear()
        if self._started:
            _sudo(['ip', 'route', 'del', '239.255.255.250/32', 'dev', self.lan_bridge], check=False)
            self._delete_link(self.cr100_tap)
            self._delete_link(self.cr100_bridge)
            self._delete_link(self.lan_tap)
            self._delete_link(self.lan_bridge)
            self._started = False
        if self._owned_dir and self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)

    def __enter__(self) -> 'IsolatedNetworkLab':
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()
