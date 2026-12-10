"""Live subprocess runner for real Cr100-Bridge processes (zoneplayers.py & webui.py).

Supports optional subprocess coverage collection when CR100_E2E_COV_DIR is set, so
every line executed inside live zoneplayers.py and webui.py processes contributes
directly to the E2E coverage report.
"""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / 'tools'


def free_port(host: str = '127.0.0.1') -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def _python_cmd(script: Path, args: list[str], *, cov_tag: str) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    env['PYTHONUNBUFFERED'] = '1'
    cov_dir = os.environ.get('CR100_E2E_COV_DIR')
    if cov_dir:
        Path(cov_dir).mkdir(parents=True, exist_ok=True)
        cov_file = Path(cov_dir) / f'.coverage.{cov_tag}.{os.getpid()}.{secrets.token_hex(4)}'
        env['COVERAGE_FILE'] = str(cov_file)
        cmd = [
            sys.executable, '-m', 'coverage', 'run',
            '--source', str(TOOLS_DIR),
            '--omit', '*/test_*.py,*/tests/*,*/__pycache__/*',
            str(script),
            *args,
        ]
        return cmd, env
    return [sys.executable, str(script), *args], env


class BridgeStack:
    """Runs real zoneplayers.py and/or webui.py processes against isolated temp state."""

    def __init__(
        self,
        *,
        work_dir: Path | None = None,
        household: str = 'Sonos_E2E_BRIDGE_LAB',
        bssid: str = '02:00:00:09:00:80',
        freq: int = 2412,
        controllers: list[dict] | None = None,
        config: dict | None = None,
        iface: str = 'lo',
        listen_ip: str = '127.0.0.1',
        base_ip: str = '127.0.0.11',
        no_addresses: bool = True,
        leases_file: Path | None = None,
        webui_port: int | None = None,
        use_sudo_players: bool = False,
    ):
        self._owned_dir = work_dir is None
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix='cr100-stack-'))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir = self.work_dir / 'run'
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.work_dir / 'bridge-config.json'
        self.state_path = self.work_dir / 'bridge-state.json'
        self.webui_data_path = self.work_dir / 'webui.json'
        self.leases_file = leases_file or (self.run_dir / 'leases')
        self.players_pid_file = self.run_dir / 'players.pid'
        self.status_file = self.leases_file.parent / 'players-status.json'
        self.iface = iface
        self.listen_ip = listen_ip
        self.base_ip = base_ip
        self.no_addresses = no_addresses
        self.use_sudo_players = use_sudo_players
        self.webui_port = webui_port if webui_port is not None else free_port()

        state = {
            'household': household,
            'bssid': bssid,
            'freq': freq,
            'controllers': controllers or [
                {
                    'mac': '02:00:00:09:01:00',
                    'key': '00112233445566778899aabbccddeeff',
                    'aid': 1,
                }
            ],
        }
        self.state_path.write_text(json.dumps(state, indent=2) + '\n')
        self.state_path.chmod(0o600)

        cfg = dict(config or {'backend': 'ha', 'rooms': [{'name': 'Living Room', 'slot': 0}]})
        cfg.setdefault('webui', {'port': self.webui_port})
        self.config_path.write_text(json.dumps(cfg, indent=2) + '\n')

        if not self.leases_file.exists():
            self.leases_file.write_text('')

        self.players_proc: subprocess.Popen | None = None
        self.webui_proc: subprocess.Popen | None = None
        self.players_log = self.work_dir / 'zoneplayers.log'
        self.webui_log = self.work_dir / 'webui.log'
        atexit.register(self.stop)

    def write_config(self, config: dict) -> None:
        tmp = self.config_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(config, indent=2) + '\n')
        tmp.replace(self.config_path)

    def read_config(self) -> dict:
        return json.loads(self.config_path.read_text())

    def read_status(self) -> dict | None:
        if not self.status_file.is_file():
            return None
        try:
            return json.loads(self.status_file.read_text())
        except Exception:
            return None

    def start_players(self, *, timeout: float = 30.0) -> dict:
        args = [
            '--state', str(self.state_path),
            '--config', str(self.config_path),
            '--iface', self.iface,
            '--leases-file', str(self.leases_file),
            '--listen-ip', self.listen_ip,
            '--base-ip', self.base_ip,
        ]
        if self.no_addresses:
            args.append('--no-addresses')
        cmd, env = _python_cmd(TOOLS_DIR / 'zoneplayers.py', args, cov_tag='zoneplayers')
        if self.use_sudo_players and os.geteuid() != 0:
            env_args = [f'{k}={v}' for k, v in env.items() if k in ('COVERAGE_FILE', 'PYTHONUNBUFFERED', 'PATH')]
            cmd = ['sudo', '-n', 'env', *env_args, *cmd]
        with self.players_log.open('ab') as log:
            self.players_proc = subprocess.Popen(
                cmd, cwd=TOOLS_DIR, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        self.players_pid_file.write_text(f'{self.players_proc.pid}\n')

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.players_proc.poll() is not None:
                raise RuntimeError(
                    f'zoneplayers.py exited ({self.players_proc.returncode}):\n'
                    f'{self.players_log.read_text(errors="replace")[-3000:]}'
                )
            status = self.read_status()
            if status and status.get('rooms') is not None:
                return status
            time.sleep(0.2)
        raise TimeoutError(
            f'zoneplayers.py did not publish players-status.json within {timeout}s:\n'
            f'{self.players_log.read_text(errors="replace")[-3000:]}'
        )

    def reload_players(self, *, timeout: float = 20.0) -> dict:
        """Send SIGHUP to zoneplayers.py and wait for a fresh players-status.json mtime."""
        if not self.players_proc:
            raise RuntimeError('zoneplayers.py is not running')
        old_mtime = self.status_file.stat().st_mtime_ns if self.status_file.exists() else 0
        if self.use_sudo_players and os.geteuid() != 0:
            subprocess.run(['sudo', '-n', 'kill', '-HUP', str(self.players_proc.pid)], check=True)
        else:
            os.kill(self.players_proc.pid, signal.SIGHUP)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.players_proc.poll() is not None:
                raise RuntimeError(
                    f'zoneplayers.py died after SIGHUP:\n{self.players_log.read_text(errors="replace")[-3000:]}'
                )
            if self.status_file.exists() and self.status_file.stat().st_mtime_ns > old_mtime:
                status = self.read_status()
                if status:
                    return status
            time.sleep(0.2)
        raise TimeoutError('zoneplayers.py did not refresh status after SIGHUP')

    def start_webui(self, *, timeout: float = 20.0) -> str:
        args = [
            '--config', str(self.config_path),
            '--state', str(self.state_path),
            '--run-dir', str(self.run_dir),
            '--players-pid', str(self.players_pid_file),
            '--data', str(self.webui_data_path),
            '--port', str(self.webui_port),
        ]
        cmd, env = _python_cmd(TOOLS_DIR / 'webui.py', args, cov_tag='webui')
        with self.webui_log.open('ab') as log:
            self.webui_proc = subprocess.Popen(
                cmd, cwd=TOOLS_DIR, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        url = f'http://127.0.0.1:{self.webui_port}'
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.webui_proc.poll() is not None:
                raise RuntimeError(
                    f'webui.py exited ({self.webui_proc.returncode}):\n'
                    f'{self.webui_log.read_text(errors="replace")[-3000:]}'
                )
            try:
                with urllib.request.urlopen(url + '/api/session', timeout=1.0) as resp:
                    if resp.status == 200:
                        return url
            except (OSError, urllib.error.URLError):
                time.sleep(0.15)
        raise TimeoutError(f'webui.py did not respond at {url}')

    def _stop_proc(self, proc: subprocess.Popen | None, *, sudo: bool = False) -> None:
        if not proc or proc.poll() is not None:
            return
        try:
            # Send SIGINT to the whole process group so both webui.py and zoneplayers.py
            # exit cleanly through KeyboardInterrupt -> finally -> coverage atexit flush.
            pgid = os.getpgid(proc.pid)
            if sudo and os.geteuid() != 0:
                subprocess.run(['sudo', '-n', 'kill', '-INT', f'-{pgid}'], check=False)
            else:
                os.killpg(pgid, signal.SIGINT)
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                pgid = os.getpgid(proc.pid)
                if sudo and os.geteuid() != 0:
                    subprocess.run(['sudo', '-n', 'kill', '-KILL', f'-{pgid}'], check=False)
                else:
                    os.killpg(pgid, signal.SIGKILL)
            except Exception:
                pass
            proc.wait(timeout=5)
        except Exception:
            pass

    def stop(self) -> None:
        self._stop_proc(self.webui_proc)
        self.webui_proc = None
        self._stop_proc(self.players_proc, sudo=self.use_sudo_players)
        self.players_proc = None
        if self.use_sudo_players and self.work_dir.exists():
            subprocess.run(['sudo', '-n', 'chmod', '-R', 'a+rwX', str(self.work_dir)], check=False, stderr=subprocess.DEVNULL)
        if self._owned_dir and self.work_dir.exists():
            shutil.rmtree(self.work_dir, ignore_errors=True)

    def __enter__(self) -> 'BridgeStack':
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()
