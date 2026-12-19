"""GitHub release checking, tarball extraction, atomic release swap, and restart timing."""
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.error

import bridge_updater
import build_info
import distribution
import update_service
import update_transport


class _FakeResponse:
    def __init__(self, data, headers=None):
        self._stream = io.BytesIO(data)
        self.headers = headers or {'Content-Length': str(len(data))}

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _make_source_tarball(prefix='DanielDavis05-Cr100-Bridge-1234567'):
    """Build a valid GitHub-style tarball from the repository's distributable tree."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as bundle:
        for path in distribution.files():
            rel = path.relative_to(distribution.ROOT)
            bundle.add(path, arcname=str(Path(prefix) / rel), recursive=False)
    return buf.getvalue()


class ReleaseTransactionTests(unittest.TestCase):
    """Exercise the real phase handler with in-memory streams and a fake build."""

    mac = '00:0e:58:01:02:03'
    offer = {'current_commit': 'a' * 40, 'target_commit': 'b' * 40}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'config.json'
        self.config.write_text('{}')
        self.bin = self.root / 'bin'
        self.units = self.root / 'units'
        self.old = self.root / 'old'
        for path in (self.bin, self.units, self.old):
            path.mkdir()
        (self.old / build_info.STAMP).write_text(json.dumps({'commit': 'a' * 40}))
        self.current = self.root / 'current'
        self.current.symlink_to(self.old)
        self.cli = self.bin / 'cr100-bridge'
        self.cli.write_bytes(b'old cli')
        self.cli.chmod(0o751)
        (self.units / 'a.service').symlink_to('../old/unit')
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as bundle:
            bundle.addfile(tarfile.TarInfo('src/tools/distribution.py'))
        self.archive = buf.getvalue()
        self.restarted = Mock()
        self.runner = Mock(side_effect=self.build)
        self.updater = self.make_updater()
        self.stages = self.updater.storage / 'bridge-staging'
        house = Mock(controller_resolver=lambda _: self.mac, devices=lambda: [], lock=threading.Lock())
        house.zp.PROFILE = {'sw': '34.16-37101'}
        self.service = update_service.UpdateService(house, Mock(storage=self.updater.storage),
            'unused', release_updater=self.updater, recover=False)
        self.addCleanup(self.service.close)
        self.c = self.service.coordinator

    def make_updater(self):
        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.root, bin_dir=self.bin, systemd_dir=self.units,
            compatible_path=None, command_runner=self.runner, restart_callback=self.restarted,
            opener=lambda *a, **kw: _FakeResponse(self.archive))
        self.addCleanup(updater.close)
        return updater

    def build(self, cmd, **kwargs):
        if '--copy' in cmd:
            release = Path(cmd[-1])
            (release / 'scripts').mkdir()
            (release / 'scripts/cr100-bridge').write_bytes(b'new cli')
            (release / 'systemd').mkdir()
            for name in ('a.service', 'b.service'):
                (release / 'systemd' / name).write_bytes(b'new unit')
            (release / build_info.STAMP).write_text(json.dumps({'commit': 'b' * 40}))

    def begin(self, players):
        token = self.c.offer(self.mac, players, '34.16-37101', release=self.offer)['token']
        for p in players:
            self.c.begin(self.mac, p, token)
        return token

    def session(self, commands):
        handler = object.__new__(update_transport._Upgrade)
        handler.connection = Mock()
        handler.server = Mock(transport=self.service.transport, players=['one', 'two'])
        handler.client_address = ('unused', 0)
        handler.rfile = io.BytesIO(b'HELLO\nDOWNLOAD\n' + commands)
        handler.wfile = io.BytesIO()
        handler.handle()
        result = handler.wfile.getvalue()
        self.assertIn(b'COMPLETE?phase=DOWNLOAD\n', result)
        if b'FLASHWRITE' in commands:
            self.assertIn(b'COMPLETE?phase=FLASHWRITE\n', result)
        return result

    def assert_unchanged(self):
        self.assertEqual(self.current.resolve(), self.old)
        self.assertEqual(self.updater.current_commit(), 'a' * 40)
        self.assertEqual(self.cli.read_bytes(), b'old cli')
        self.assertEqual(self.cli.stat().st_mode & 0o777, 0o751)
        self.assertEqual(list(self.bin.iterdir()), [self.cli])
        self.assertEqual(list(self.units.iterdir()), [self.units / 'a.service'])
        self.assertEqual(os.readlink(self.units / 'a.service'), '../old/unit')
        self.assertFalse((self.root / '.current-new').is_symlink())
        self.assertFalse(list((self.root / 'releases').glob('release-*')))
        self.assertFalse(list(self.stages.iterdir()))
        self.assertFalse(self.updater._jobs)
        self.restarted.assert_not_called()

    def test_disconnect_before_last_reboot_abandons_prepared_release(self):
        for players in (['one'], ['one', 'two']):
            with self.subTest(players=players):
                self.begin(players)
                if len(players) == 2:
                    self.session(b'FLASHWRITE\nREBOOT\n')
                    self.assertEqual(self.current.resolve(), self.old)
                self.session(b'FLASHWRITE\n')
                self.assertEqual(self.c.status(self.mac)['status'], 'failed')
                self.assert_unchanged()

    def test_download_disconnect_cancel_expire_and_close(self):
        for commands in (b'', b'CANCEL\n', b'FLASHWRITE\nCANCEL\n'):
            self.begin(['one'])
            self.session(commands)
            self.assert_unchanged()
        for end in ('expire', 'close'):
            token = self.begin(['one'])
            self.updater.download(token, self.offer, Mock())
            if end == 'expire':
                self.c.offers[self.mac]['expires_at'] = 0
                self.c.tick()
            else:
                self.service.close()
            self.assert_unchanged()

    def test_cancel_and_new_process_scan_preserve_another_live_download(self):
        self.updater.download('manual', self.offer, Mock())
        active = self.updater._jobs['manual'].staged_root
        orphan = self.stages / 'stage-abandoned'
        orphan.mkdir()
        (orphan / 'file').touch()
        self.make_updater()
        self.assertFalse(orphan.exists())
        self.begin(['one'])
        self.session(b'CANCEL\n')
        self.assertEqual(list(self.stages.iterdir()), [active])
        self.assertEqual(list(self.updater._jobs), ['manual'])
        self.updater.close()
        self.assert_unchanged()

    def test_setup_failure_wakes_waiter(self):
        for target in ('pathlib.Path.mkdir', 'tempfile.mkdtemp'):
            with self.subTest(target=target):
                started, waiting = threading.Event(), threading.Event()
                errors = []

                def fail(*args, **kwargs):
                    started.set()
                    self.assertTrue(waiting.wait(2))
                    raise OSError('no space')

                def download():
                    try:
                        self.updater.download(target, self.offer, lambda _: waiting.set())
                    except (OSError, RuntimeError) as error:
                        errors.append(str(error))

                with patch(target, side_effect=fail):
                    leader, follower = [threading.Thread(target=download, daemon=True) for _ in range(2)]
                    leader.start()
                    self.assertTrue(started.wait(2))
                    follower.start()
                    for thread in (leader, follower):
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                self.assertEqual(errors, ['no space', 'no space'])

    def test_rollback_unit_reload_and_current_failures(self):
        original = os.replace
        for fault in ('b.service', 'reload', 'current'):
            with self.subTest(fault=fault):
                def replace(src, dst):
                    if Path(dst).name == fault:
                        raise OSError('injected failure')
                    original(src, dst)

                reloads = [OSError('reload failed'), None] if fault == 'reload' else None
                self.begin(['one'])
                with patch('os.replace', side_effect=replace), patch.object(
                        self.updater, '_reload_units', side_effect=reloads) as reload:
                    self.assertIn(b'ERROR?phase=REBOOT', self.session(b'FLASHWRITE\nREBOOT\n'))
                    self.assertEqual(reload.call_count, 1 if fault == 'b.service' else 2)
                self.assertEqual(self.c.status(self.mac)['status'], 'failed')
                self.assert_unchanged()

    def test_manual_web_worker_activates_and_schedules_once(self):
        import webui

        self.updater.restart_callback = None
        bridge = Mock(bridge_update_lock=threading.Lock(), bridge_update_job={})
        bridge.bridge_release_updater.return_value = self.updater
        with patch.object(bridge_updater, 'DEFAULT_INSTALL_ROOT', self.root):
            webui.Bridge._install_bridge_release(bridge, self.offer)
        self.assertEqual(bridge.bridge_update_job, {'status': 'restarting', 'percent': 100})
        self.assertFalse(self.updater._jobs)
        self.assertEqual(self.updater.current_commit(), 'b' * 40)
        self.assertEqual(self.cli.read_bytes(), b'new cli')
        self.assertEqual(sum(call.args[0][0] == 'systemd-run' for call in self.runner.call_args_list), 1)

    def test_cancel_during_download_does_not_publish_or_leak_the_tree(self):
        def cancel(percent):
            if percent == 75:
                self.updater.discard('active')

        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            self.updater.download('active', self.offer, cancel)
        self.assert_unchanged()

    def test_scheduler_failure_rolls_back_host_and_release(self):
        self.updater.restart_callback = None
        with patch.object(bridge_updater, 'DEFAULT_INSTALL_ROOT', self.root), patch.object(
                self.updater, '_schedule_system_restart', side_effect=OSError('unavailable')):
            self.begin(['one'])
            self.assertIn(b'ERROR?phase=REBOOT', self.session(b'FLASHWRITE\nREBOOT\n'))
            self.assert_unchanged()

    def test_delayed_reboot_survives_reload_without_post_update_tasks(self):
        self.updater.restart_callback = None
        with patch.object(bridge_updater, 'DEFAULT_INSTALL_ROOT', self.root), patch.object(
                bridge_updater, 'HOST_INSTALL_LOCK', self.updater._install_lock_path), patch(
                'subprocess.run') as run:
            self.begin(['one'])
            self.session(b'FLASHWRITE\nREBOOT?Delay=30\n')
            self.assertEqual(self.c.status(self.mac)['status'], 'restarting')
            self.service.close()
            restored = update_transport.BridgeUpdateCoordinator(Mock(), self.c.state_path)
            self.addCleanup(restored.close)
            self.assertEqual(restored.status(self.mac)['status'], 'completed')
            self.assertEqual(restored.installed_version, '34.16-37102')
            restart, = [call.args[0] for call in self.runner.call_args_list
                        if call.args[0][0] == 'systemd-run']
            self.assertAlmostEqual(float(restart[-1]), 35, delta=1)
            with patch('bridge_updater.time.monotonic', side_effect=[0, 36]):
                bridge_updater._restart_release(Path(restart[-2]), float(restart[-1]))
            run.assert_called_once_with(['systemctl', '--no-block', 'restart',
                                         'cr100-webui.service', 'cr100-bridge.service'], check=True)

    def test_pending_build_is_protected_until_its_owner_exits(self):
        self.begin(['one', 'two'])
        self.session(b'FLASHWRITE\nREBOOT\n')
        job, = self.updater._jobs.values()
        release = job.release_dir
        self.make_updater()
        self.assertTrue(release.exists())
        job.install_lock.close()  # emulate the kernel releasing a crashed process's lock
        self.make_updater()
        self.assertFalse(release.exists())
        self.c.cancel(self.mac)
        self.assert_unchanged()

    def test_failed_swap_does_not_restart_prior_release(self):
        self.updater.restart_callback = None
        with patch.object(bridge_updater, 'DEFAULT_INSTALL_ROOT', self.root), patch.object(
                bridge_updater, 'HOST_INSTALL_LOCK', self.updater._install_lock_path), patch(
                'subprocess.run') as run, patch.object(
                bridge_updater, '_swap_current_symlink', side_effect=OSError('failed swap')):
            self.begin(['one'])
            self.assertIn(b'ERROR?phase=REBOOT', self.session(b'FLASHWRITE\nREBOOT\n'))
            restart, = [call.args[0] for call in self.runner.call_args_list
                        if call.args[0][0] == 'systemd-run']
            bridge_updater._restart_release(Path(restart[-2]), 0)
            run.assert_not_called()
            self.assert_unchanged()

    def test_system_restart_survives_player_close_and_expedite(self):
        lock = self.root / 'host.lock'
        self.updater.restart_callback = None
        with patch.object(bridge_updater, 'DEFAULT_INSTALL_ROOT', self.root), patch.object(
                bridge_updater, 'HOST_INSTALL_LOCK', lock), patch('subprocess.run') as run:
            self.begin(['one', 'two'])
            self.session(b'FLASHWRITE\nREBOOT\n')
            self.assertEqual(self.current.resolve(), self.old)
            self.session(b'FLASHWRITE\nREBOOT\n')
            with self.c.condition:
                self.assertTrue(self.c.condition.wait_for(
                    lambda: self.c.status(self.mac)['status'] == 'completed', timeout=2))
            self.assertEqual(self.updater.current_commit(), 'b' * 40)
            self.assertEqual(self.cli.read_bytes(), b'new cli')
            self.assertFalse(self.updater._jobs)
            self.updater.expedite_restart()
            self.service.close()
            commands = [call.args[0] for call in self.runner.call_args_list]
            self.assertEqual(sum('--copy' in cmd for cmd in commands), 1)
            restart, = [cmd for cmd in commands if cmd[0] == 'systemd-run']
            self.assertEqual(restart[-3], '--restart-release')
            self.assertEqual(float(restart[-1]), 5)
            bridge_updater._restart_release(Path(restart[-2]), float(restart[-1]))
            run.assert_called_once_with(['systemctl', '--no-block', 'restart',
                                         'cr100-webui.service', 'cr100-bridge.service'], check=True)


class BridgeUpdaterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / 'bridge-config.json'
        self.config.write_text('{}')
        self.install_root = self.root / 'opt/cr100-bridge'
        self.current_root = self.root / 'running'
        self.current_root.mkdir()
        self.bin_dir = self.root / 'usr/local/bin'
        self.bin_dir.mkdir(parents=True)
        self.systemd_dir = self.root / 'etc/systemd/system'
        self.systemd_dir.mkdir(parents=True)
        self.commit_a = 'a' * 40
        self.commit_b = 'b' * 40
        (self.current_root / build_info.STAMP).write_text(json.dumps({
            'version': 'master',
            'commit': self.commit_a,
            'short_commit': self.commit_a[:8],
            'description': self.commit_a[:8],
            'dirty': False,
            'tag': '',
        }))

    def _command_runner(self, cmd, **kwargs):
        if len(cmd) >= 3 and str(cmd[1]).endswith('tools/distribution.py'):
            return subprocess.run(cmd, **kwargs)
        if len(cmd) >= 3 and cmd[1:3] == ['-m', 'venv']:
            venv_python = Path(cmd[3]) / 'bin/python'
            venv_python.parent.mkdir(parents=True, exist_ok=True)
            venv_python.write_text('#!/bin/sh\nexit 0\n')
            venv_python.chmod(0o755)
            return subprocess.CompletedProcess(cmd, 0)
        if len(cmd) >= 4 and cmd[2:4] == ['--board', 'raspberrypi,4-model-b']:
            return subprocess.CompletedProcess(cmd, 0, stdout='firmware/nexmon-ownership/apply.py\n')
        return subprocess.CompletedProcess(cmd, 0)

    def test_check_for_update_compares_github_commit_caches_and_handles_errors(self):
        now = [100.0]
        calls = []
        responses = [
            _FakeResponse(json.dumps({
                'sha': self.commit_b,
                'commit': {'message': 'Add GitHub bridge self-update\n\nBody text'},
            }).encode()),
            OSError('offline'),
            _FakeResponse(json.dumps({
                'sha': self.commit_a,
                'commit': {'message': 'Already current'},
            }).encode()),
        ]

        def opener(req, timeout=None):
            calls.append(req.full_url)
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.install_root, current_root=self.current_root,
            opener=opener, clock=lambda: now[0], wall_clock=lambda: 1700000000.0)
        self.addCleanup(updater.close)

        first = updater.check_for_update()
        self.assertTrue(first['available'])
        self.assertEqual(first['current_commit'], self.commit_a)
        self.assertEqual(first['target_commit'], self.commit_b)
        self.assertEqual(first['target_short'], 'bbbbbbbb')
        self.assertEqual(first['summary'], 'Add GitHub bridge self-update')
        self.assertEqual(first['repo'], 'DanielDavis05/Cr100-Bridge')
        self.assertEqual(first['branch'], 'master')

        # Cached within TTL
        second = updater.check_for_update()
        self.assertEqual(second['target_commit'], self.commit_b)
        self.assertEqual(len(calls), 1)

        # Past TTL -> error does not crash or poison cache
        now[0] += 20.0
        failed = updater.check_for_update()
        self.assertFalse(failed['available'])
        self.assertIn('offline', failed['error'])
        self.assertEqual(len(calls), 2)

        # Immediate retry succeeds when network returns
        current = updater.check_for_update()
        self.assertFalse(current['available'])
        self.assertEqual(current['target_commit'], self.commit_a)
        self.assertEqual(len(calls), 3)

    def test_config_overrides_repo_and_branch_and_rejects_unsafe_values(self):
        self.config.write_text(json.dumps({'updates': {'repo': 'other/fork', 'branch': 'release/v1'}}))
        updater = bridge_updater.BridgeReleaseUpdater(self.config, current_root=self.current_root)
        self.addCleanup(updater.close)
        self.assertEqual(updater.settings(), ('other/fork', 'release/v1'))

        self.config.write_text(json.dumps({'updates': {'repo': '../bad/repo', 'branch': '../main'}}))
        self.assertEqual(updater.settings(), (bridge_updater.DEFAULT_REPO, bridge_updater.DEFAULT_BRANCH))

    def test_dev_updates_continue_until_the_installed_build_reaches_release(self):
        release, dev = self.commit_a, self.commit_b
        next_dev, next_release = 'c' * 40, 'd' * 40
        heads = {'master': release, 'dev': dev}
        comparisons = {(release, dev): 'ahead', (dev, release): 'behind',
                       (dev, next_dev): 'ahead', (next_dev, dev): 'behind'}

        def opener(request, timeout):
            path = request.full_url.split('/Cr100-Bridge/', 1)[1].split('?')[0]
            operation, target = path.split('/')
            if operation == 'commits':
                payload = {'sha': heads[target]}
            else:
                payload = {'status': comparisons[tuple(target.split('...'))]}
            return _FakeResponse(json.dumps(payload).encode())

        def updater():
            return bridge_updater.BridgeReleaseUpdater(self.config, current_root=self.current_root,
                                                       install_root=self.install_root, opener=opener)

        web, controller = updater(), updater()
        self.assertEqual(controller.check_for_update()['channel'], 'release')
        web.set_channel('dev')
        self.assertEqual(controller.check_for_update()['target_commit'], dev)
        web.set_channel('release', after_merge=True)
        self.assertTrue(controller.check_for_update()['return_to_release'])

        build = self.current_root / build_info.STAMP
        build.write_text(json.dumps({'commit': dev}))
        heads['dev'] = next_dev
        self.assertEqual(updater().check_for_update()['target_commit'], next_dev)

        build.write_text(json.dumps({'commit': next_dev}))
        heads['master'] = dev
        self.assertTrue(controller.check_for_update(force=True)['return_to_release'])
        heads['master'] = next_dev
        promoted = controller.check_for_update(force=True)
        self.assertEqual(promoted['channel'], 'release')
        self.assertFalse(promoted['available'])
        self.assertFalse(web.channel_status()['return_to_release'])

        heads['master'] = next_release
        self.assertEqual(web.check_for_update(force=True)['target_commit'], next_release)
        build.write_text(json.dumps({'commit': next_release}))
        comparisons[(next_release, next_dev)] = 'behind'
        self.config.write_text(json.dumps({'updates': {'branch': 'dev'}}))
        self.assertEqual(web.channel_status()['channel'], 'dev')
        self.assertFalse(web.check_for_update(force=True)['available'])
        web.set_channel('release')
        heads['master'] = release
        immediate = web.check_for_update(force=True)
        self.assertTrue(immediate['available'])
        self.assertEqual(immediate['target_commit'], release)
        self.assertNotIn('branch', json.loads(self.config.read_text())['updates'])

    def test_download_and_install_stages_release_flips_symlink_and_prunes_old_releases(self):
        releases = self.install_root / 'releases'
        releases.mkdir(parents=True)
        old_targets = []
        for idx in range(4):
            d = releases / f'release-old0000{idx}'
            d.mkdir()
            old_targets.append(d)
        (self.install_root / 'current').symlink_to(old_targets[0])

        tarball = _make_source_tarball()
        commands = []

        def runner(cmd, **kwargs):
            commands.append(cmd)
            return self._command_runner(cmd, **kwargs)

        compatible = self.root / 'compatible'
        compatible.write_bytes(b'raspberrypi,4-model-b\0')

        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.install_root, current_root=self.current_root,
            bin_dir=self.bin_dir, systemd_dir=self.systemd_dir, compatible_path=compatible,
            opener=lambda req, timeout=None: _FakeResponse(tarball),
            command_runner=runner)
        self.addCleanup(updater.close)

        offer = {
            'target_commit': self.commit_b,
            'current_commit': self.commit_a,
            'repo': 'DanielDavis05/Cr100-Bridge',
            'branch': 'master',
        }
        dl_progress = []
        updater.download('tok1', offer, dl_progress.append)
        self.assertEqual(dl_progress, [0, 25, 75, 100])

        inst_progress = []
        updater.install('tok1', offer, inst_progress.append)
        self.assertEqual(inst_progress, [0, 25, 75, 100])

        active = (self.install_root / 'current').resolve()
        self.assertTrue(active.is_dir())
        self.assertNotEqual(active, old_targets[0].resolve())
        self.assertEqual(build_info.read(active)['commit'], self.commit_b)
        self.assertEqual(build_info.read(active)['version'], 'master')
        self.assertEqual(updater.current_commit(), self.commit_b)
        self.assertTrue((self.bin_dir / 'cr100-bridge').is_file())
        self.assertTrue((self.systemd_dir / 'cr100-bridge.service').is_file())
        self.assertTrue(any('apply.py' in str(c) and '--apply' in c for c in commands))
        # Staging directory cleaned up; previous current + 2 recent releases retained
        self.assertEqual(list((updater.storage / 'bridge-staging').iterdir()), [])
        self.assertTrue(old_targets[0].exists())
        self.assertLessEqual(len(list(releases.iterdir())), 4)

    def test_install_rejects_a_busy_host_or_a_changed_active_release(self):
        self.install_root.mkdir(parents=True)
        (self.install_root / 'current').symlink_to(self.current_root)
        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.install_root, current_root=self.current_root,
            opener=lambda req, timeout=None: _FakeResponse(_make_source_tarball()))
        self.addCleanup(updater.close)
        offer = {'target_commit': self.commit_b, 'current_commit': self.commit_a}
        updater.download('busy', offer, lambda percent: None)
        with (self.install_root / '.install.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'Another bridge installer is running'):
                updater.install('busy', offer, lambda percent: None)

        updater.download('stale', offer, lambda percent: None)
        (self.current_root / build_info.STAMP).write_text(json.dumps({'commit': 'c' * 40}))
        with self.assertRaisesRegex(RuntimeError, 'The installed bridge changed'):
            updater.install('stale', offer, lambda percent: None)
        self.assertEqual((self.install_root / 'current').resolve(), self.current_root.resolve())
        self.assertFalse((self.install_root / 'releases').exists())

    def test_rejects_unsafe_tar_members(self):
        for name, kind in (('../escape.txt', tarfile.REGTYPE), ('/etc/passwd', tarfile.REGTYPE),
                           ('link', tarfile.SYMTYPE)):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode='w:gz') as bundle:
                info = tarfile.TarInfo(name)
                info.type = kind
                if kind == tarfile.SYMTYPE:
                    info.linkname = '/etc/passwd'
                    bundle.addfile(info)
                else:
                    data = b'bad'
                    info.size = len(data)
                    bundle.addfile(info, io.BytesIO(data))
            updater = bridge_updater.BridgeReleaseUpdater(
                self.config, install_root=self.install_root, current_root=self.current_root,
                opener=lambda req, timeout=None: _FakeResponse(buf.getvalue()))
            self.addCleanup(updater.close)
            with self.assertRaises(ValueError):
                updater.download('tok-bad', {'target_commit': self.commit_b}, lambda _: None)
            self.assertEqual(list((updater.storage / 'bridge-staging').iterdir()), [])

    def test_concurrent_players_download_and_install_only_once(self):
        tarball = _make_source_tarball()
        fetches = []
        pip_calls = []

        def opener(req, timeout=None):
            fetches.append(req.full_url)
            return _FakeResponse(tarball)

        def runner(cmd, **kwargs):
            if 'pip' in str(cmd):
                pip_calls.append(cmd)
            return self._command_runner(cmd, **kwargs)

        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.install_root, current_root=self.current_root,
            bin_dir=None, systemd_dir=None, compatible_path=None,
            opener=opener, command_runner=runner)
        self.addCleanup(updater.close)

        offer = {'target_commit': self.commit_b, 'repo': 'DanielDavis05/Cr100-Bridge', 'branch': 'master'}
        results = [[], []]
        barrier = threading.Barrier(2)

        def worker(index):
            barrier.wait()
            updater.download('shared-tok', offer, lambda p: results[index].append(('D', p)))
            barrier.wait()
            updater.install('shared-tok', offer, lambda p: results[index].append(('I', p)))

        threads = [threading.Thread(target=worker, args=(0,)), threading.Thread(target=worker, args=(1,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive())

        self.assertEqual(len(fetches), 1)
        self.assertEqual(len(pip_calls), 1)
        for series in results:
            self.assertEqual(series, [('D', 0), ('D', 25), ('D', 75), ('D', 100),
                                      ('I', 0), ('I', 25), ('I', 75), ('I', 100)])

    def test_restart_schedule_and_do_post_update_expedite(self):
        triggered = threading.Event()
        callback = Mock(side_effect=lambda: triggered.set())
        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, current_root=self.current_root, restart_callback=callback)
        self.addCleanup(updater.close)

        # Expediting without an armed restart is a no-op
        updater.expedite_restart(delay=0.01)
        self.assertFalse(triggered.wait(0.05))

        updater.schedule_restart(delay=5.0)
        self.assertFalse(triggered.is_set())
        updater.expedite_restart(delay=0.02)
        self.assertTrue(triggered.wait(1.0))
        callback.assert_called_once_with()

    def test_default_branch_is_master_and_falls_back_to_the_repository_default_on_422(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            if req.full_url.endswith('/commits/master'):
                raise urllib.error.HTTPError(req.full_url, 422, 'Unprocessable Entity', {}, None)
            if req.full_url.endswith('/commits/HEAD'):
                return _FakeResponse(json.dumps({
                    'sha': self.commit_b,
                    'commit': {'message': 'Commit on the default branch'},
                }).encode())
            raise AssertionError('Unexpected URL: ' + req.full_url)

        updater = bridge_updater.BridgeReleaseUpdater(
            self.config, install_root=self.install_root, current_root=self.current_root,
            opener=opener)
        self.addCleanup(updater.close)

        self.assertEqual(bridge_updater.DEFAULT_BRANCH, 'master')
        result = updater.check_for_update()
        self.assertTrue(result['available'])
        self.assertEqual(result['branch'], 'HEAD')
        self.assertEqual(result['target_commit'], self.commit_b)
        self.assertEqual([url.rpartition('/commits/')[2] for url in calls], ['master', 'HEAD'])

        # Explicit branch overrides do not fall back
        self.config.write_text(json.dumps({'updates': {'branch': 'custom-branch'}}))
        calls.clear()

        def fail_404(req, timeout=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, None)

        updater.opener = fail_404
        explicit = updater.check_for_update(force=True)
        self.assertFalse(explicit['available'])
        self.assertIn('404', explicit['error'])
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
