"""Release checks and retention shared by install.sh and the self-update worker.

Run with the system Python. Only the import check uses the candidate's venv.
"""
from __future__ import annotations

import argparse
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import time


def check_imports(release, runner=subprocess.run):
    # The Release channel may predate Cast support. Check it whenever the
    # candidate ships the service or its installer, including on self-update.
    modules = 'ccmp, ha_client, sonos_backend, spotify_service, netstart_pair, scapy.all, zoneplayers'
    if (release / 'tools/cast_playback.py').is_file() or (release / 'scripts/install-airplay2.sh').is_file():
        modules += ', cast_playback'
    runner([str(release / '.venv/bin/python'), '-c',
            f'import {modules}; zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)'],
           cwd=str(release / 'tools'), check=True, timeout=30)


def _running_from(pid, tools, proc):
    return pid > 1 and (proc / str(pid) / 'cwd').resolve(strict=True) == tools


def _service_running(unit, tools, proc):
    result = subprocess.run(['systemctl', 'show', '-p', 'ActiveState', '-p', 'MainPID', unit],
                            check=True, capture_output=True, text=True, timeout=3)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    return (fields.get('ActiveState') == 'active'
            and _running_from(int(fields.get('MainPID', 0)), tools, proc))


def _ready(release, web_only, run_dir, proc):
    # Both units and the supervisor's player child start with this working
    # directory. Following /proc pins identity to the actual running processes,
    # even for older builds without an HTTP endpoint reporting their commit.
    tools = release / 'tools'
    if not _service_running('cr100-webui.service', tools, proc):
        return False
    connection = http.client.HTTPConnection('127.0.0.1', 8080, timeout=2)
    try:
        connection.request('GET', '/api/session')
        response = connection.getresponse()
        if response.status != 200:
            return False
        session = json.loads(response.read(65536))
        if not isinstance(session, dict) or type(session.get('authenticated')) is not bool:
            return False
    finally:
        connection.close()
    if web_only:
        return True
    if not _service_running('cr100-bridge.service', tools, proc):
        return False
    # The supervisor publishes the PID after bringing up sonos0. The player
    # publishes its own status only after its listeners have started.
    pid = int((run_dir / 'players.pid').read_text())
    status = json.loads((run_dir / 'players-status.json').read_text())
    return (isinstance(status, dict) and status.get('pid') == pid
            and isinstance(status.get('rooms'), list) and _running_from(pid, tools, proc))


def wait_ready(release, *, web_only=False, timeout=90,
               run_dir=Path('/run/cr100-bridge'), proc=Path('/proc')):
    release = release.resolve()
    deadline = time.monotonic() + timeout
    while True:
        try:
            if _ready(release, web_only, run_dir, proc):
                return
        except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
            pass  # A service may be starting or replacing its PID/status files.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            services = 'Web UI' if web_only else 'Web UI and bridge players'
            raise RuntimeError(f'{services} did not become ready on {release.name}. Check the service journal.')
        time.sleep(min(0.5, remaining))


def prune_releases(release, previous=None):
    """Keep the selected release, previous target and two recent completed builds."""
    release = release.resolve()
    root = release.parent
    protected = {release, (root.parent / 'current').resolve()}
    if previous:
        protected.add(previous.resolve())
    candidates = sorted((path for path in root.glob('release-*')
                         if not path.is_symlink() and path.is_dir() and path != release
                         and not (path / '.preparing').exists()),
                        key=lambda path: (path.stat().st_mtime, path.name), reverse=True)
    for path in candidates[2:]:
        if path not in protected:
            shutil.rmtree(path, ignore_errors=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'web', 'ready', 'prune'))
    parser.add_argument('release', type=Path)
    parser.add_argument('previous', nargs='?')
    args = parser.parse_args()
    if args.action == 'check':
        check_imports(args.release)
    elif args.action == 'prune':
        prune_releases(args.release, Path(args.previous) if args.previous else None)
    else:
        web = args.action == 'web'
        try:
            wait_ready(args.release, web_only=web, timeout=30 if web else 90)
        except RuntimeError as error:
            raise SystemExit(str(error)) from error
