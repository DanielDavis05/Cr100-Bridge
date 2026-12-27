#!/usr/bin/env python3
"""GitHub release checker, downloader, and atomic installer for CR100 Bridge self-updates."""
from __future__ import annotations

from contextlib import ExitStack, suppress
import fcntl
import gzip
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import NamedTuple
import urllib.error
from urllib.parse import quote
import urllib.request
import zlib

import build_info
from bridge_config import update_config_file, write_json
import release_install

DEFAULT_REPO = 'DanielDavis05/Cr100-Bridge'
DEFAULT_BRANCH = 'master'
DEV_BRANCH = 'dev'
DEFAULT_INSTALL_ROOT = Path('/opt/cr100-bridge')
HOST_INSTALL_LOCK = Path('/run/cr100-bridge-install.lock')  # also used by install.sh
PENDING = '.restart-pending.json'
OUTCOMES = '.restart-outcomes.json'
SERVICES = ('cr100-webui.service', 'cr100-bridge.service')
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
CHECK_CACHE_TTL = 15.0
API_TIMEOUT = 5.0
DOWNLOAD_TIMEOUT = 30.0
REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')
BRANCH_RE = re.compile(r'^[A-Za-z0-9_./-]+\Z')
SHA_RE = re.compile(r'^[0-9a-f]{40}\Z')


class UpdateSource(NamedTuple):
    repo: str
    release_branch: str
    explicit_branch: bool
    channel: str
    return_after: str = ''

    @property
    def branches(self):
        if self.channel == 'dev':
            return (DEV_BRANCH,)
        return (self.release_branch,) if self.explicit_branch else (DEFAULT_BRANCH, 'HEAD')


def _remove_group_other_write(root):
    for current, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            path = Path(current) / name
            if path.is_symlink():
                continue
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o022)
    root.chmod(stat.S_IMODE(root.stat().st_mode) & ~0o022)


def _extract_archive(archive_path, destination):
    """Safely extract a GitHub source tarball and return the directory with tools/distribution.py."""
    dest = Path(destination).resolve()
    total_bytes = 0
    with gzip.open(archive_path, 'rb') as stream, tarfile.open(fileobj=stream, mode='r:') as bundle:
        for member in bundle:
            if member.isdev() or member.isfifo() or member.islnk() or member.issym():
                raise ValueError('Unsupported archive entry type: ' + member.name)
            if not (member.isdir() or member.isfile()):
                raise ValueError('Unsupported archive entry: ' + member.name)
            rel = Path(member.name)
            if rel.is_absolute() or '..' in rel.parts:
                raise ValueError('Unsafe archive path: ' + member.name)
            target = (dest / rel).resolve()
            if target != dest and dest not in target.parents:
                raise ValueError('Archive entry escapes staging directory: ' + member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total_bytes += member.size
            if total_bytes > MAX_EXTRACTED_BYTES:
                raise ValueError('Extracted archive exceeds size limit')
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, target.open('wb') as output:
                shutil.copyfileobj(source, output, 65536)
            mode = (member.mode & 0o777) or 0o644
            target.chmod(mode & ~0o022)
        # Tar ends at the first zero block. Read through the gzip trailer too,
        # so a truncated final response cannot pass as a complete archive.
        while stream.read(65536):
            if stream.tell() > MAX_EXTRACTED_BYTES + MAX_ARCHIVE_BYTES:
                raise ValueError('Extracted archive exceeds size limit')
    candidates = [path for path in dest.iterdir()
                  if path.is_dir() and not path.is_symlink() and (path / 'tools/distribution.py').is_file()]
    if len(candidates) != 1:
        raise ValueError('Unexpected archive layout; missing tools/distribution.py')
    return candidates[0]


def _swap_current_symlink(install_root, release_dir):
    current_link = install_root / 'current'
    previous = current_link.resolve() if current_link.exists() else None
    temp_link = install_root / '.current-new'
    temp_link.unlink(missing_ok=True)
    temp_link.symlink_to(release_dir)
    try:
        os.replace(temp_link, current_link)
    finally:
        temp_link.unlink(missing_ok=True)
    return previous


def _outcomes(root):
    try:
        entries = json.loads((root / OUTCOMES).read_text())
        if isinstance(entries, list):
            return [entry for entry in entries if isinstance(entry, dict)]
    except (OSError, ValueError, RecursionError):
        pass
    return []


class _Activation:
    """The installer and its independent restart worker share one transaction.

    All writes are serialized by the host installer lock. Before touching any
    live file we persist the plan, then hard-link every old file beside its
    target. Those links must survive both service shutdown and a worker crash.
    """

    def __init__(self, root, record):
        self.root, self.record = root, record
        self.release = root / 'releases' / record['release']
        self.current = root / 'current'
        self.previous = root / record['previous'] if record['previous'] else None
        self.files = {Path(path): existed for path, existed in record['files'].items()}

    @classmethod
    def load(cls, root):
        try:
            data = json.loads((root / PENDING).read_text())
        except FileNotFoundError:
            return None
        if (not isinstance(data, dict)
                or not re.fullmatch(r'release-[A-Za-z0-9_-]+', data.get('release', ''))
                or not SHA_RE.fullmatch(data.get('target_commit', ''))
                or not isinstance(data.get('token'), str)
                or data.get('origin') not in ('controller', 'web')
                or not isinstance(data.get('previous'), str)
                or data.get('phase') not in ('preparing', 'switching', 'scheduled', 'checking',
                                             'rolling-back', 'recovery-required', 'completed', 'failed')
                or not isinstance(data.get('error'), str)
                or not isinstance(data.get('failure', ''), str)
                or (data.get('pending_restarts') is not None
                    and (not isinstance(data['pending_restarts'], list)
                         or any(service not in SERVICES for service in data['pending_restarts'])))
                or not isinstance(data.get('files'), dict)
                or any(not Path(path).is_absolute() or type(existed) is not bool
                       for path, existed in data['files'].items())):
            raise ValueError('Invalid bridge restart record')
        return cls(root, data)

    def save(self, phase, error='', **fields):
        record = dict(self.record, phase=phase, error=error[:256], **fields)
        write_json(self.root / PENDING, record, mode=0o600)
        self.record = record

    def receipt(self):
        phase = self.record['phase']
        status = 'restarting'
        if phase in ('failed', 'recovery-required'):
            status = 'failed'
        elif phase == 'completed':
            status = 'completed'
        result = {key: self.record[key] for key in ('token', 'origin', 'target_commit')}
        result.update(status=status, percent=100)
        if status == 'failed':
            result['error'] = self.record['error']
        return result

    def work(self, target):
        return target.parent / f'.cr100-{self.release.name}-{target.name}'

    def replace_files(self, targets):
        for target, (source, mode) in targets.items():
            work = self.work(target)
            work.mkdir(mode=0o700)
            if self.files[target]:
                os.link(target, work / 'old', follow_symlinks=False)
            new = work / 'new'
            new.write_bytes(source.read_bytes())
            new.chmod(mode)
        self.save('switching')
        for target in self.files:
            os.replace(self.work(target) / 'new', target)

    def _restore_file(self, target, existed):
        if not existed:
            target.unlink(missing_ok=True)
            return
        # Keep the original link until every restore and reload has succeeded.
        # A second worker can safely repeat a partially completed rollback.
        work = self.work(target)
        new = work / 'new'
        new.unlink(missing_ok=True)
        os.link(work / 'old', new, follow_symlinks=False)
        os.replace(new, target)

    def finish(self, error=''):
        self.save('failed' if error else 'completed', error)
        self.cleanup()

    def cleanup(self):
        # The terminal record is durable before any recovery material goes
        # away. Repeating cleanup after an interruption is safe.
        receipt = self.receipt()
        history = [r for r in _outcomes(self.root) if r.get('token') != receipt['token']]
        write_json(self.root / OUTCOMES, [receipt, *history[:31]], mode=0o600)
        for target in self.files:
            shutil.rmtree(self.work(target), ignore_errors=True)
        if receipt['status'] == 'completed':
            (self.release / '.preparing').unlink(missing_ok=True)
            (self.release / '.restart-now').unlink(missing_ok=True)
            with suppress(OSError):
                release_install.prune_releases(self.release, self.previous)
        elif self.current.resolve() != self.release.resolve():
            shutil.rmtree(self.release, ignore_errors=True)
        (self.root / PENDING).unlink(missing_ok=True)

    def rollback(self, reason, reload_units, *, restart, retry=False):
        if self.record['phase'] == 'preparing':
            self.finish(reason)
            return
        selected = self.current.resolve()
        if selected not in (self.release.resolve(), self.previous.resolve() if self.previous else self.current):
            # An operator selected a different release. A stale worker must
            # neither switch it back nor restart unrelated software.
            self.finish('Bridge activation was superseded.')
            return
        reason = self.record.get('failure') or reason
        recovering = self.record['phase'] == 'recovery-required'
        errors = []

        def attempt(func, *args):
            try:
                func(*args)
                return True
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                errors.append(str(error))
                return False

        # A list means the old files and units are restored. An empty list
        # leaves only readiness to check, even if the worker died mid-check.
        pending = self.record.get('pending_restarts')
        if pending is None or selected == self.release.resolve():
            # Try every restore even if the journal filesystem is full.
            if not recovering or pending is not None:
                with suppress(OSError):
                    self.save('rolling-back', reason, failure=reason[:256], pending_restarts=None)
            if selected == self.release.resolve():
                if self.previous:
                    attempt(_swap_current_symlink, self.root, self.record['previous'])
                else:
                    attempt(self.current.unlink)
            for target, existed in self.files.items():
                attempt(self._restore_file, target, existed)
            if any(path.suffix == '.service' for path in self.files):
                attempt(reload_units)
            pending = None if errors else list(SERVICES)
        if restart and self.previous and self.current.resolve() == self.previous.resolve():
            if pending is None:
                # Still try to restore availability once. Don't keep bouncing
                # either service while a host file or daemon-reload is broken.
                if not recovering:
                    for service in SERVICES:
                        attempt(_restart_services, service)
            else:
                # A broken supervisor must not keep restarting the Web UI.
                for service in SERVICES:
                    if service in pending and attempt(_restart_services, service):
                        pending = [name for name in pending if name != service]
                        with suppress(OSError):
                            self.save(self.record['phase'], self.record['error'], pending_restarts=pending)
                if not errors:
                    attempt(release_install.wait_ready, self.previous)
        if errors or retry:
            message = f'Rollback incomplete: {errors[0]}. {reason}' if errors else reason
            self.save('recovery-required', message, failure=reason[:256], pending_restarts=pending)
        else:
            self.finish(reason)


def _restart_services(*services):
    subprocess.run(['systemctl', 'restart', *services], check=True, timeout=60)


def _wait_for_restart(release, delay):
    deadline = time.monotonic() + delay
    while time.monotonic() < deadline:
        if (release / '.restart-now').exists():
            # Allow the DoPostUpdateTasks response to leave the player.
            time.sleep(min(1, max(0, deadline - time.monotonic())))
            break
        time.sleep(0.1)


def _restart_release(release, delay):
    """Return the exit status of the independent systemd restart worker."""
    with HOST_INSTALL_LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        transaction = _Activation.load(DEFAULT_INSTALL_ROOT.resolve())
        if transaction is None or transaction.release != release:
            return 0
        phase = transaction.record['phase']
        if phase in ('completed', 'failed'):
            transaction.cleanup()
            return 0

        def reload_units():
            subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=15)

        def rollback(reason):
            transaction.rollback(reason, reload_units, restart=True)
            # Both restored processes can miss startup recovery while we own
            # the lock. Keep Restart=on-failure armed until rollback is verified.
            return 1 if transaction.record['phase'] == 'recovery-required' else 0

        if phase != 'scheduled':
            reason = transaction.record.get('error') or 'The bridge restart worker was interrupted.'
            return rollback(reason)
        _wait_for_restart(release, delay)
        if transaction.current.resolve() != release.resolve():
            transaction.finish('Bridge activation was superseded.')
            return 0
        try:
            transaction.save('checking')
            _restart_services(*SERVICES)
            release_install.wait_ready(release)
            if (transaction.current.resolve() != release.resolve()
                    or build_info.read(release)['commit'] != transaction.record['target_commit']):
                raise RuntimeError('The running bridge build does not match the requested update.')
        except Exception as error:
            return rollback(f'Bridge restart failed: {error}')
        transaction.finish()
        return 0


def _lock_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        os.close(fd)
        raise
    return fd


class _TokenJob:
    def __init__(self, target_commit):
        self.target_commit = target_commit
        self.condition = threading.Condition()
        self.download_state = 'pending'
        self.download_percent = 0
        self.install_state = 'pending'
        self.install_percent = 0
        self.staged_root = None
        self.source_dir = None
        self.error = None
        self.stage_fd = None
        self.release_dir = None
        self.previous_release = None
        self.install_lock = None
        self.discarded = False

    def clean_download(self):
        if self.staged_root:
            shutil.rmtree(self.staged_root, ignore_errors=True)
            self.staged_root = None
        if self.stage_fd is not None:
            os.close(self.stage_fd)
            self.stage_fd = None

    def clean_release(self):
        if self.release_dir:
            shutil.rmtree(self.release_dir, ignore_errors=True)
            self.release_dir = None
        if self.install_lock:
            self.install_lock.close()
            self.install_lock = None


class BridgeReleaseUpdater:
    """Checks GitHub for bridge updates, stages archives, and installs new releases."""

    def __init__(self, config_path=None, *, storage=None, install_root=DEFAULT_INSTALL_ROOT,
                 current_root=None, bin_dir=Path('/usr/local/bin'),
                 systemd_dir=Path('/etc/systemd/system'),
                 compatible_path=Path('/proc/device-tree/compatible'),
                 opener=urllib.request.urlopen, command_runner=subprocess.run,
                 restart_callback=None, clock=time.monotonic,
                 wall_clock=time.time, cache_ttl=CHECK_CACHE_TTL):
        self.config_path = Path(config_path).resolve() if config_path else None
        base = self.config_path.parent if self.config_path else Path.cwd()
        self.storage = Path(storage or base / 'controller-updates').resolve()
        self.install_root = Path(install_root).resolve()
        self.current_root = Path(current_root).resolve() if current_root else build_info.ROOT
        self.bin_dir = Path(bin_dir) if bin_dir else None
        self.systemd_dir = Path(systemd_dir) if systemd_dir else None
        self.compatible_path = Path(compatible_path) if compatible_path else None
        self.opener = opener
        self.command_runner = command_runner
        self.restart_callback = restart_callback
        self.clock = clock
        self.wall_clock = wall_clock
        self.cache_ttl = float(cache_ttl)
        self._lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._jobs = {}
        self._cached_check = None
        self._cached_source = None
        self._cached_current = None
        self._cached_at = 0.0
        self.installed_commit = None
        self._restart_timer = None
        self._restart_pending = False
        self._closed = False
        self._scheduled_release = None
        self._install_lock_path = (HOST_INSTALL_LOCK if self.install_root == DEFAULT_INSTALL_ROOT.resolve()
                                   else self.install_root / '.install.lock')
        self._recover_staging()

    def activation_status(self, token=None):
        """A private, token-scoped restart receipt, or the latest if omitted."""
        try:
            pending = _Activation.load(self.install_root)
            if pending and (token is None or pending.record['token'] == token):
                return pending.receipt()
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return None
        return next((entry for entry in _outcomes(self.install_root)
                     if token is None or entry.get('token') == token), None)

    def _system_restart(self):
        return self.restart_callback is None and self.install_root == DEFAULT_INSTALL_ROOT.resolve()

    def _recover_staging(self):
        # The Web UI and player share storage. Serialize creation with scans,
        # and skip any tree that still has an owner in either process.
        root = self.storage / 'bridge-staging'
        with suppress(OSError), ExitStack() as stack:
            stack.callback(os.close, _lock_directory(root))
            for path in root.glob('stage-*'):
                with suppress(OSError), ExitStack() as stage:
                    stage.callback(os.close, _lock_directory(path))
                    shutil.rmtree(path)

        # FLASHWRITE builds the venv at its final absolute path. Only reclaim
        # marked, unselected builds after the installer has released its lock.
        releases = self.install_root / 'releases'
        with suppress(OSError, ValueError, TypeError, KeyError, RecursionError):
            if not (self.install_root / PENDING).exists() and not any(releases.glob('release-*/.preparing')):
                return
            with self._install_lock_path.open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                transaction = _Activation.load(self.install_root)
                if transaction:
                    # Normally the independent worker owns the lock. On boot
                    # or after a crash, have systemd resume the recorded phase.
                    if transaction.record['phase'] in ('completed', 'failed'):
                        transaction.cleanup()
                    elif self._system_restart():
                        try:
                            self._schedule_system_restart(transaction.release, 0)
                        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                            # We may be running from the candidate ourselves.
                            # Restore host files, keep both trees and let a
                            # later worker restart and verify the old build.
                            transaction.rollback(f'Cannot schedule bridge recovery: {error}',
                                                 self._reload_units, restart=False, retry=True)
                    return
                active = (self.install_root / 'current').resolve()
                for marker in releases.glob('release-*/.preparing'):
                    if not marker.parent.is_symlink() and marker.parent.resolve() != active:
                        shutil.rmtree(marker.parent, ignore_errors=True)

    def discard(self, token, *, expected=None):
        with self._lock:
            if expected is not None and self._jobs.get(token) is not expected:
                return
            job = self._jobs.pop(token, None)
        if job:
            with job.condition:
                job.discarded = True
                if 'running' not in (job.download_state, job.install_state):
                    job.clean_download()
                    job.clean_release()
                job.condition.notify_all()

    @staticmethod
    def _source_from_config(config):
        repo, branch, explicit_branch = DEFAULT_REPO, DEFAULT_BRANCH, False
        updates = config.get('updates') if isinstance(config, dict) else None
        if not isinstance(updates, dict):
            updates = {}
        raw_repo = updates.get('repo')
        raw_branch = updates.get('branch')
        if isinstance(raw_repo, str) and REPO_RE.fullmatch(raw_repo.strip()):
            repo = raw_repo.strip()
        if isinstance(raw_branch, str):
            candidate = raw_branch.strip()
            if (BRANCH_RE.fullmatch(candidate) and not candidate.startswith('/')
                    and not candidate.endswith('/') and '..' not in candidate.split('/')):
                branch, explicit_branch = candidate, True
        legacy_channel = 'dev' if branch == DEV_BRANCH else 'release'
        if legacy_channel == 'dev':
            branch, explicit_branch = DEFAULT_BRANCH, False
        channel = updates.get('channel')
        if channel not in ('release', 'dev'):
            channel = legacy_channel
        return_after = updates.get('return_after')
        if channel != 'dev' or not isinstance(return_after, str) or not SHA_RE.fullmatch(return_after):
            return_after = ''
        return UpdateSource(repo, branch, explicit_branch, channel, return_after)

    def _source(self):
        try:
            config = json.loads(self.config_path.read_text()) if self.config_path else {}
        except (OSError, ValueError):
            config = {}
        return self._source_from_config(config)

    @staticmethod
    def _channel_status(source):
        return {'repo': source.repo, 'branch': source.branches[0], 'channel': source.channel,
                'return_to_release': bool(source.return_after)}

    def settings(self):
        source = self._source()
        return source.repo, source.branches[0]

    def channel_status(self):
        return self._channel_status(self._source())

    @staticmethod
    def _save_channel(config, channel, return_after=''):
        updates = config.get('updates')
        if not isinstance(updates, dict):
            updates = config['updates'] = {}
        branch = updates.get('branch')
        if isinstance(branch, str) and branch.strip() == DEV_BRANCH:
            updates.pop('branch')
        updates['channel'] = channel
        if return_after:
            updates['return_after'] = return_after
        else:
            updates.pop('return_after', None)

    def set_channel(self, channel, *, after_merge=False):
        if (channel not in ('dev', 'release') or not isinstance(after_merge, bool)
                or (after_merge and channel != 'release')):
            raise ValueError('Choose a valid update channel.')
        source = self._source()
        return_after = ''
        if after_merge and source.channel == 'dev':
            return_after = source.return_after or self._branch_head(source)[1]
            channel = 'dev'

        def save(config):
            if self._source_from_config(config) != source:
                raise RuntimeError('The update channel changed. Try again.')
            self._save_channel(config, channel, return_after)

        update_config_file(self.config_path, save)

    @staticmethod
    def _validate_offer_source(source, offer):
        repo, branch = offer.get('repo'), offer.get('branch')
        if (repo and repo != source.repo) or (branch and branch not in source.branches):
            raise RuntimeError('The update channel changed. Check for updates again.')

    def current_commit(self):
        active = self.install_root / 'current'
        if active.is_dir():
            commit = build_info.read(active).get('commit')
            if commit:
                return commit
        with self._lock:
            if self.installed_commit:
                return self.installed_commit
        return build_info.read(self.current_root).get('commit', '')

    def _github_json(self, repo, path):
        req = urllib.request.Request(f'https://api.github.com/repos/{repo}/{path}', headers={
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'cr100-bridge',
        })
        try:
            with self.opener(req, timeout=API_TIMEOUT) as response:
                return json.loads(response.read(1024 * 1024).decode('utf-8'))
        except http.client.HTTPException as error:
            raise OSError('Incomplete response from GitHub') from error

    def _branch_head(self, source):
        for ref in source.branches:
            try:
                # Listing one commit gives us the SHA and message without file patches.
                commits = self._github_json(source.repo, f'commits?per_page=1&sha={quote(ref, safe="")}')
                break
            except urllib.error.HTTPError as error:
                if error.code not in (404, 422) or ref == source.branches[-1]:
                    raise
        payload = commits[0] if isinstance(commits, list) and commits else None
        sha = payload.get('sha') if isinstance(payload, dict) else None
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise ValueError('Invalid commit SHA returned by GitHub')
        commit = payload.get('commit')
        message = commit.get('message') if isinstance(commit, dict) else None
        summary = message.splitlines()[0].strip()[:120] if isinstance(message, str) and message.strip() else ''
        return ref, sha, summary

    def _compare(self, repo, base, head):
        if base == head:
            return 'identical'
        # GitHub includes comparison status on every page and changed files only on page one.
        payload = self._github_json(repo, f'compare/{base}...{head}?per_page=1&page=2')
        status = payload.get('status') if isinstance(payload, dict) else None
        if status not in ('ahead', 'behind', 'identical', 'diverged'):
            raise ValueError('Invalid commit comparison returned by GitHub')
        return status

    def _release_if_promoted(self, source, current):
        if not SHA_RE.fullmatch(current):
            return None
        release = source._replace(channel='release', return_after='')
        try:
            head = self._branch_head(release)
            for commit in dict.fromkeys((source.return_after, current)):
                if self._compare(source.repo, commit, head[1]) not in ('ahead', 'identical'):
                    return None
        except (OSError, ValueError):
            # A failed Release check must not block updates on Dev.
            return None

        def promote(config):
            if self._source_from_config(config) == source and self.current_commit() == current:
                self._save_channel(config, 'release')

        config = update_config_file(self.config_path, promote)
        if self._source_from_config(config) == release:
            return release, head
        return None

    def check_for_update(self, force=False):
        source = self._source()
        current = self.current_commit()
        with self._lock:
            if (not force and self._cached_check is not None
                    and self._cached_source == source
                    and self._cached_current == current
                    and self.clock() - self._cached_at < self.cache_ttl):
                return dict(self._cached_check)
        try:
            promoted = self._release_if_promoted(source, current) if source.return_after else None
            if promoted:
                source, head = promoted
            else:
                head = self._branch_head(source)
            branch, sha, summary = head
            available = sha != current
            if source.channel == 'dev' and available and SHA_RE.fullmatch(current):
                available = self._compare(source.repo, current, sha) in ('ahead', 'diverged')
            result = {
                **self._channel_status(source),
                'available': available,
                'branch': branch,
                'current_commit': current,
                'current_short': current[:8] if current else 'unknown',
                'target_commit': sha,
                'target_short': sha[:8],
                'summary': summary,
                'checked_at': self.wall_clock(),
            }
            with self._lock:
                self._cached_check = dict(result)
                self._cached_source = source
                self._cached_current = current
                self._cached_at = self.clock()
            return result
        except (OSError, ValueError, TypeError) as error:
            return {
                **self._channel_status(source),
                'available': False,
                'current_commit': current,
                'current_short': current[:8] if current else 'unknown',
                'target_commit': '',
                'target_short': '',
                'summary': '',
                'checked_at': self.wall_clock(),
                'error': str(error)[:256],
            }

    def _job_for(self, token, target_commit):
        if not isinstance(target_commit, str) or not SHA_RE.fullmatch(target_commit):
            raise ValueError('Missing or invalid target commit SHA')
        with self._lock:
            if self._closed:
                raise RuntimeError('Bridge updater closed')
            job = self._jobs.get(token)
            if job is None:
                job = _TokenJob(target_commit)
                self._jobs[token] = job
            elif job.target_commit != target_commit:
                raise ValueError('Bridge update target changed')
            return job

    def _wait_phase(self, job, state_attr, percent_attr, progress, fail_message):
        emitted = 0
        progress(0)
        while True:
            with job.condition:
                if job.discarded:
                    raise RuntimeError(job.error or 'Bridge update cancelled')
                state = getattr(job, state_attr)
                percent = getattr(job, percent_attr)
                error = job.error
                if state == 'running':
                    job.condition.wait(timeout=0.5)
            for milestone in (25, 75):
                if percent >= milestone > emitted:
                    progress(milestone)
                    emitted = milestone
            if state == 'done':
                if emitted < 100:
                    progress(100)
                return
            if state == 'failed':
                raise RuntimeError(error or fail_message)

    def download(self, token, offer, progress):
        target_commit = offer.get('target_commit')
        repo = offer.get('repo') or self.settings()[0]
        branch = offer.get('branch') or self.settings()[1]
        if not REPO_RE.fullmatch(repo):
            raise ValueError('Invalid repository name')
        job = self._job_for(token, target_commit)
        with job.condition:
            if job.discarded:
                raise RuntimeError('Bridge update cancelled')
            if job.download_state == 'done':
                leader = False
                already_done = True
            elif job.download_state == 'failed':
                raise RuntimeError(job.error or 'Bridge download failed')
            elif job.download_state == 'running':
                leader = False
                already_done = False
            else:
                job.download_state = 'running'
                job.download_percent = 0
                leader = True
                already_done = False
        if already_done:
            for percent in (0, 25, 75, 100):
                progress(percent)
            return
        if not leader:
            self._wait_phase(job, 'download_state', 'download_percent', progress, 'Bridge download failed')
            return
        try:
            staging_root = self.storage / 'bridge-staging'
            staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with ExitStack() as stack:
                fd = os.open(staging_root, os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
                staged = job.staged_root = Path(tempfile.mkdtemp(prefix='stage-', dir=str(staging_root)))
                job.stage_fd = _lock_directory(staged)
            archive_path = staged / 'source.tar.gz'

            def set_percent(value):
                with job.condition:
                    if job.discarded:
                        raise RuntimeError('Bridge update cancelled')
                    job.download_percent = value
                    job.condition.notify_all()
                progress(value)

            set_percent(0)
            url = f'https://codeload.github.com/{repo}/tar.gz/{target_commit}'
            req = urllib.request.Request(url, headers={'User-Agent': 'cr100-bridge'})
            emitted_25, emitted_75 = False, False
            with self.opener(req, timeout=DOWNLOAD_TIMEOUT) as response:
                raw_length = response.headers.get('Content-Length') if response.headers else None
                expected_length = int(raw_length) if raw_length and raw_length.isdigit() else None
                if expected_length is not None and expected_length > MAX_ARCHIVE_BYTES:
                    raise ValueError('Bridge archive exceeds maximum size')
                downloaded = 0
                with archive_path.open('wb') as out:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_ARCHIVE_BYTES:
                            raise ValueError('Bridge archive exceeds maximum size')
                        out.write(chunk)
                        if expected_length:
                            ratio = downloaded / expected_length
                            if ratio >= 0.25 and not emitted_25:
                                set_percent(25)
                                emitted_25 = True
                            if ratio >= 0.75 and not emitted_75:
                                set_percent(75)
                                emitted_75 = True
                if expected_length is not None and downloaded != expected_length:
                    raise RuntimeError('Incomplete bridge archive download')
            if not emitted_25:
                set_percent(25)
            if not emitted_75:
                set_percent(75)
            extract_dir = staged / 'extracted'
            extract_dir.mkdir(mode=0o700)
            source_dir = _extract_archive(archive_path, extract_dir)
            archive_path.unlink(missing_ok=True)
            stamp = {
                'version': branch,
                'commit': target_commit,
                'short_commit': target_commit[:8],
                'description': f'{target_commit[:8]} ({branch})',
                'dirty': False,
                'tag': '',
            }
            (source_dir / build_info.STAMP).write_text(json.dumps(stamp, indent=2, sort_keys=True) + '\n')
            progress(100)
            with job.condition:
                if job.discarded:
                    raise RuntimeError('Bridge update cancelled')
                job.source_dir = source_dir
                job.download_state = 'done'
                job.download_percent = 100
                job.condition.notify_all()
        except Exception as error:
            interrupted = isinstance(error, (http.client.HTTPException, EOFError, gzip.BadGzipFile,
                                             tarfile.TarError, zlib.error))
            message = 'Incomplete or invalid bridge archive download' if interrupted else str(error)[:256]
            with job.condition:
                job.clean_download()
                job.download_state = 'failed'
                job.error = message
                job.condition.notify_all()
            self.discard(token, expected=job)
            if interrupted:
                raise RuntimeError(message) from error
            raise

    def install(self, token, offer, progress, *, defer_activation=False):
        target_commit = offer.get('target_commit')
        with self._lock:
            job = self._jobs.get(token)
        if not job or job.target_commit != target_commit:
            raise ValueError('Bridge update package was not downloaded')
        with job.condition:
            if job.discarded or job.download_state != 'done' or not job.source_dir:
                raise ValueError('Bridge update package was not downloaded')
            if job.install_state == 'done':
                leader = False
                already_done = True
            elif job.install_state == 'failed':
                raise RuntimeError(job.error or 'Bridge installation failed')
            elif job.install_state == 'running':
                leader = False
                already_done = False
            else:
                job.install_state = 'running'
                job.install_percent = 0
                leader = True
                already_done = False
        if already_done:
            for percent in (0, 25, 75, 100):
                progress(percent)
            return
        if not leader:
            self._wait_phase(job, 'install_state', 'install_percent', progress, 'Bridge installation failed')
            return

        try:
            lock_path = self._install_lock_path
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            install_lock = job.install_lock = lock_path.open('a')
            try:
                fcntl.flock(install_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another bridge installer is running. Try again when it finishes.') from None
            if (self.install_root / PENDING).exists():
                raise RuntimeError('The prior bridge update is awaiting restart verification or recovery.')
            active = self.install_root / 'current'
            job.previous_release = active.resolve()
            current = build_info.read(active).get('commit') if active.is_dir() else None
            if current and offer.get('current_commit') and current != offer['current_commit']:
                raise RuntimeError('The installed bridge changed. Check for updates again.')
            self._validate_offer_source(self._source(), offer)
            releases_dir = self.install_root / 'releases'
            releases_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
            release_dir = job.release_dir = Path(tempfile.mkdtemp(prefix='release-', dir=str(releases_dir)))
            (release_dir / '.preparing').touch()
            release_dir.chmod(0o755)

            def set_percent(value):
                with job.condition:
                    if job.discarded:
                        raise RuntimeError('Bridge update cancelled')
                    job.install_percent = value
                    job.condition.notify_all()
                progress(value)

            set_percent(0)
            source_dir = job.source_dir
            self.command_runner(
                [sys.executable, str(source_dir / 'tools/distribution.py'), '--copy', str(release_dir)],
                check=True,
                timeout=60,
            )
            _remove_group_other_write(release_dir)

            set_percent(25)
            venv_dir = release_dir / '.venv'
            venv_python = venv_dir / 'bin/python'
            self.command_runner([sys.executable, '-m', 'venv', str(venv_dir)], check=True, timeout=120)
            self.command_runner(
                [str(venv_python), '-m', 'pip', 'install', '--disable-pip-version-check',
                 '-r', str(release_dir / 'requirements.txt')],
                check=True,
                timeout=300,
            )

            set_percent(75)
            release_install.check_imports(release_dir, self.command_runner)
            if build_info.read(release_dir)['commit'] != target_commit:
                raise RuntimeError('The prepared bridge build does not match the requested update.')
            with job.condition:
                if job.discarded:
                    raise RuntimeError('Bridge update cancelled')
                job.clean_download()
                # Keep the installer lock until all controller participants
                # reboot or abandon the job. Manual Web UI installs commit now.
                if not defer_activation:
                    self._activate(job, offer, token)
                job.install_state = 'done'
                job.install_percent = 100
                job.condition.notify_all()
            progress(100)
        except Exception as error:
            with job.condition:
                job.clean_download()
                job.clean_release()
                job.install_state = 'failed'
                job.error = str(error)[:256]
                job.condition.notify_all()
            self.discard(token, expected=job)
            raise

    def activate(self, offer, delay):
        with self._lock:
            job = self._jobs.get(offer['token'])
        if not job:
            raise RuntimeError('Missing staged bridge release')
        with job.condition:
            if job.discarded or job.install_state != 'done' or not job.release_dir:
                raise RuntimeError('Bridge release is not ready')
            self._activate(job, offer, offer['token'], delay)

    def _activate(self, job, offer, token, delay=None):
        release = job.release_dir
        managed = self._system_restart()

        def activate(config):
            self._validate_offer_source(self._source_from_config(config), offer)
            current = self.install_root / 'current'
            if current.resolve() != job.previous_release or offer.get('target_commit') != job.target_commit:
                raise RuntimeError('The bridge update changed during preparation. Check for updates again.')
            if managed and not (current.is_symlink() and current.is_dir()):
                raise RuntimeError('The installed bridge has no rollback release.')
            targets = self._host_targets(release)
            transaction = _Activation(self.install_root, {
                'token': token, 'origin': 'web' if delay is None else 'controller',
                'target_commit': job.target_commit, 'release': release.name,
                'previous': os.readlink(current) if current.is_symlink() else '',
                'files': {str(path): path.exists() or path.is_symlink() for path in targets},
            })
            self._maybe_patch_firmware(release, release / '.venv/bin/python')
            transaction.save('preparing')
            job.release_dir = None  # Only the transaction may remove it now.
            try:
                transaction.replace_files(targets)
                if any(path.suffix == '.service' for path in targets):
                    self._reload_units()
                if managed:
                    self._schedule_system_restart(release, 5 if delay is None else delay)
                _swap_current_symlink(self.install_root, release)
                transaction.save('scheduled')
            except Exception as error:
                transaction.rollback(str(error) or 'Bridge activation failed.', self._reload_units, restart=False)
                raise
            if not managed:
                # Isolated installs and injected restart callbacks do not
                # control the two host services.
                transaction.finish()

        if self.config_path and self.config_path.is_file():
            update_config_file(self.config_path, activate)
        else:
            activate({})
        with self._lock:
            if not managed:
                self.installed_commit = job.target_commit
            self._cached_check = None
        if delay is not None and self.restart_callback is not None:
            self.schedule_restart(delay)
        job.clean_release()

    def _maybe_patch_firmware(self, release_dir, venv_python):
        if not self.compatible_path or not self.compatible_path.is_file():
            return
        try:
            board = self.compatible_path.read_bytes().split(b'\0')[0].decode('ascii', 'replace')
        except OSError:
            return
        if not board:
            return
        platform_script = release_dir / 'tools/radio_platform.py'
        if not platform_script.is_file():
            return
        probe = self.command_runner(
            [str(venv_python), str(platform_script), '--board', board, '--field', 'firmware_patch'],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if probe.returncode != 0:
            return
        patch_rel = (probe.stdout or '').strip()
        if not patch_rel:
            return
        patch_script = (release_dir / patch_rel).resolve()
        if release_dir.resolve() not in patch_script.parents or not patch_script.is_file():
            return
        self.command_runner([str(venv_python), str(patch_script), '--apply'], check=True, timeout=30)

    def _reload_units(self):
        if self.systemd_dir == Path('/etc/systemd/system') and Path('/run/systemd/system').is_dir():
            self.command_runner(['systemctl', 'daemon-reload'], check=True, timeout=15)

    def _host_targets(self, release_dir):
        targets = {}
        cli = release_dir / 'scripts/cr100-bridge'
        if self.bin_dir and self.bin_dir.is_dir() and cli.is_file():
            targets[self.bin_dir / cli.name] = (cli, 0o755)
        if self.systemd_dir and self.systemd_dir.is_dir():
            for service in sorted((release_dir / 'systemd').glob('*.service')):
                targets[self.systemd_dir / service.name] = (service, 0o644)
        return targets

    def _schedule_system_restart(self, release, delay):
        self.command_runner(['systemd-run', '--collect', '--property=Type=exec',
                             '--property=Restart=on-failure', '--property=RestartSec=15',
                             '/usr/bin/python3', str(Path(__file__).resolve()),
                             '--restart-release', str(release), str(delay)], check=True, timeout=15)
        with self._restart_lock:
            self._scheduled_release = release

    def schedule_restart(self, delay=5.0):
        # Production activation already handed off to systemd before the swap.
        # Only injected callbacks use a local timer.
        with self._restart_lock:
            if self._closed or self.restart_callback is None:
                return
            self._restart_pending = True
            self._arm_restart_timer_locked(delay)

    def expedite_restart(self, delay=1.0):
        with self._restart_lock:
            if self._scheduled_release:
                with suppress(OSError):
                    (self._scheduled_release / '.restart-now').touch()
                return
            if self._closed or not self._restart_pending:
                return
            self._arm_restart_timer_locked(delay)

    def _arm_restart_timer_locked(self, delay):
        if self._restart_timer is not None:
            self._restart_timer.cancel()
        timer = threading.Timer(max(0.0, float(delay)), self._run_restart)
        timer.daemon = True
        self._restart_timer = timer
        timer.start()

    def _run_restart(self):
        with self._restart_lock:
            if not self._restart_pending:
                return
            self._restart_pending = False
            self._restart_timer = None
            callback = self.restart_callback
        if callable(callback):
            callback()

    def close(self):
        with self._lock:
            self._closed = True
            tokens = list(self._jobs)
        for token in tokens:
            self.discard(token)


if __name__ == '__main__' and len(sys.argv) == 4 and sys.argv[1] == '--restart-release':
    # systemd normally treats SIGTERM/SIGHUP as successful service exits. A
    # killed worker must instead trigger Restart=on-failure to resume recovery.
    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    raise SystemExit(_restart_release(Path(sys.argv[2]), float(sys.argv[3])))
