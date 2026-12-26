"""Exercise installer activation and retention in isolated temporary directories."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import release_install


class ReleaseReadiness(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.release = root / 'release-new'
        self.tools = self.release / 'tools'
        self.tools.mkdir(parents=True)
        self.proc = root / 'proc'
        self.run = root / 'run'
        self.run.mkdir()
        self.pids = {'cr100-webui.service': 11, 'cr100-bridge.service': 12}
        for pid in (*self.pids.values(), 13):
            directory = self.proc / str(pid)
            directory.mkdir(parents=True)
            (directory / 'cwd').symlink_to(self.tools)
        (self.run / 'players.pid').write_text('13\n')
        (self.run / 'players-status.json').write_text(json.dumps(dict(pid=13, rooms=[])))

        def show(command, **kwargs):
            self.assertEqual(command[:2], ['systemctl', 'show'])
            return Mock(stdout=f'ActiveState=active\nMainPID={self.pids[command[-1]]}\n')

        self.show = self.enterContext(patch('release_install.subprocess.run', side_effect=show))
        connection = self.enterContext(patch('release_install.http.client.HTTPConnection'))
        self.web = connection.return_value
        self.response = self.web.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"authenticated": false}'

    def check(self, **options):
        release_install.wait_ready(self.release, timeout=0, run_dir=self.run, proc=self.proc, **options)

    def test_web_and_started_players_on_the_candidate_are_ready(self):
        self.check()
        self.assertEqual(self.show.call_count, 2)
        self.web.request.assert_called_once_with('GET', '/api/session')
        self.web.close.assert_called_once()

    def test_old_service_or_player_process_cannot_confirm_a_new_release(self):
        for pid in (11, 12, 13):
            with self.subTest(pid=pid):
                cwd = self.proc / str(pid) / 'cwd'
                cwd.unlink()
                cwd.symlink_to(self.release.parent)
                with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                    self.check()
                cwd.unlink()
                cwd.symlink_to(self.tools)

    def test_stale_player_status_is_not_ready(self):
        (self.run / 'players-status.json').write_text(json.dumps(dict(pid=15, rooms=[])))
        self.check(web_only=True)
        with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
            self.check()

    def test_http_error_or_unrelated_response_is_not_ready(self):
        for status, payload in ((503, b'{"authenticated":false}'), (200, b'{}'), (200, b'incomplete')):
            with self.subTest(status=status, payload=payload):
                self.response.status = status
                self.response.read.return_value = payload
                with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                    self.check(web_only=True)

    def test_import_check_covers_cast_and_still_supports_pre_cast_builds(self):
        runner = Mock()
        release_install.check_imports(self.release, runner)
        self.assertNotIn('cast_playback', runner.call_args.args[0][-1])
        (self.tools / 'cast_playback.py').touch()
        release_install.check_imports(self.release, runner)
        command = runner.call_args.args[0]
        self.assertEqual(command[:2], [str(self.release / '.venv/bin/python'), '-c'])
        self.assertIn('cast_playback', command[-1])
        self.assertIn('zoneplayers.load_peer_module', command[-1])


class ReleaseRetention(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.releases = self.root / 'releases'; self.releases.mkdir()
        self.new = self.release('release-new', 1)
        (self.root / 'current').symlink_to(self.new)

    def release(self, name, modified):
        path = self.releases / name; path.mkdir()
        (path / 'payload').write_text(name)
        os.utime(path, (modified, modified))
        return path

    def prune(self, old=''):
        helper = Path(__file__).resolve().with_name('release_install.py')
        subprocess.run([sys.executable, '-B', str(helper), 'prune', str(self.new), str(old)], check=True)

    def test_keeps_current_and_two_newest_others(self):
        stale = self.release('release-stale', 2)
        older = self.release('release-older', 3)
        newest = self.release('release-newest', 4)
        self.prune()
        self.assertTrue(self.new.is_dir()); self.assertTrue(older.is_dir()); self.assertTrue(newest.is_dir())
        self.assertFalse(stale.exists())

    def test_keeps_rollback_target_even_if_older_than_recent_releases(self):
        old = self.release('release-rollback', 0)
        self.release('release-recent-one', 3); self.release('release-recent-two', 4)
        self.prune(old)
        self.assertEqual((old / 'payload').read_text(), old.name)

    def test_leaves_other_names_files_and_symlinks_untouched(self):
        other = self.release('unrelated', 0)
        outside = self.root / 'outside'; outside.mkdir(); (outside / 'payload').write_text('keep')
        link = self.releases / 'release-link'; link.symlink_to(outside, target_is_directory=True)
        file = self.releases / 'release-file'; file.write_text('keep')
        for i in range(4): self.release('release-%s' % i, i + 3)
        self.prune()
        self.assertTrue(other.is_dir()); self.assertTrue(link.is_symlink())
        self.assertEqual((outside / 'payload').read_text(), 'keep'); self.assertEqual(file.read_text(), 'keep')

    def test_never_deletes_a_different_current_target(self):
        current = self.release('release-current', 0)
        (self.root / 'current').unlink(); (self.root / 'current').symlink_to(current)
        for i in range(4): self.release('release-%s' % i, i + 3)
        self.prune()
        self.assertTrue(current.is_dir()); self.assertTrue(self.new.is_dir())

    def test_unfinished_release_does_not_displace_a_known_rollback_build(self):
        self.release('release-recent', 4)
        other = self.release('release-other', 3)
        candidate = self.release('release-pending', 5)
        (candidate / '.preparing').touch()
        self.prune()
        self.assertTrue(other.is_dir())
        self.assertTrue(candidate.is_dir())


class LegacyInstaller(unittest.TestCase):
    def test_streamed_install_of_old_tag_uses_its_bundled_installer_only_without_a_helper(self):
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        block = installer[installer.index('# A piped installer'):installer.index("# The source's registry")]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'scripts').mkdir()
            (root / 'scripts/install-airplay2.sh').touch()
            (root / 'install.sh').write_text('printf "%s\\n" "$@"\n')
            env = dict(os.environ, SOURCE=folder, CURRENT=str(root / 'current'), START='0', AIRPLAY='0')

            def run():
                return subprocess.run(['bash', '-seu'], input=block, text=True, env=env, check=True,
                                      cwd=root, capture_output=True).stdout.splitlines()

            self.assertEqual(run(), ['--source', folder, '--no-start', '--skip-airplay'])
            (root / 'current/tools').mkdir(parents=True)
            (root / 'current/tools/release_install.py').touch()
            self.assertEqual(run(), [])


class NetworkManagerSetup(unittest.TestCase):
    """The installer's NetworkManager block, run against fake systemctl and nmcli."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.conf_dir = root / 'conf.d'
        self.calls = root / 'nmcli.log'
        bin_dir = root / 'bin'; bin_dir.mkdir()
        for name, body in (('systemctl', 'exit 0'), ('nmcli', 'echo "$*" >> "$NMCLI_LOG"')):
            tool = bin_dir / name
            tool.write_text('#!/bin/sh\n' + body + '\n'); tool.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', NMCLI_LOG=str(self.calls))
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        match = re.search(r'^# Keep NetworkManager off.*?^# End NetworkManager setup\.$', installer, re.S | re.M)
        self.assertIsNotNone(match, 'Installer must set up NetworkManager in a marked block')
        self.block = match[0].replace('NM_CONF_DIR=/etc/NetworkManager/conf.d', f'NM_CONF_DIR={self.conf_dir}')
        self.assertIn(str(self.conf_dir), self.block)

    def run_block(self):
        self.calls.unlink(missing_ok=True)
        subprocess.run(['bash', '-Eeuo', 'pipefail', '-c', self.block], env=self.env, check=True)
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_first_install_writes_drop_in_and_reloads_only_configuration(self):
        self.assertEqual(self.run_block(), ['general reload conf', 'device set wlan0 managed no'])
        self.assertEqual((self.conf_dir / '99-cr100-bridge.conf').read_text(),
                         '[device-cr100-bridge]\n'
                         'match-device=interface-name:wlan0;interface-name:mon0;interface-name:sonos0\n'
                         'managed=0\n')

    def test_reinstall_with_same_drop_in_does_not_reload(self):
        self.run_block()
        self.assertEqual(self.run_block(), ['device set wlan0 managed no'])

    def test_changed_drop_in_is_rewritten_and_reloaded(self):
        self.run_block()
        (self.conf_dir / '99-cr100-bridge.conf').write_text('[device-cr100-bridge]\nmanaged=1\n')
        self.assertEqual(self.run_block(), ['general reload conf', 'device set wlan0 managed no'])
        self.assertIn('managed=0', (self.conf_dir / '99-cr100-bridge.conf').read_text())

    def test_installer_never_runs_a_full_reload(self):
        # A bare `nmcli general reload` rewrites /etc/resolv.conf and breaks DNS owned by Tailscale or dhcpcd.
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        self.assertIsNone(re.search(r'nmcli general reload\s*$', installer, re.M))



class Activation(unittest.TestCase):
    """Run only the activation portion, with a private filesystem and command allowlist."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name).resolve()
        self.app = root / 'opt/cr100-bridge'
        self.current = self.app / 'current'
        self.new = self.app / 'releases/release-new'
        self.units = root / 'etc/systemd/system'
        self.wants = self.units / 'multi-user.target.wants'
        self.cli = root / 'usr/local/bin/cr100-bridge'
        self.conf = root / 'etc/NetworkManager/conf.d/99-cr100-bridge.conf'
        self.config = root / 'var/lib/cr100-bridge/bridge-config.json'
        commands = root / 'bin'
        for directory in (commands, self.new / 'systemd', self.new / 'scripts', self.new / 'config',
                          self.new / 'tools', self.new / '.venv/bin',
                          self.wants, self.cli.parent, self.config.parent, root / 'temp', root / 'active'):
            directory.mkdir(parents=True)
        for command in 'chmod cp install ln mkdir mktemp mv readlink rm cat'.split():
            (commands / command).symlink_to(shutil.which('g' + command) or shutil.which(command))
        (self.new / 'tools/release_install.py').touch()
        python = self.new / '.venv/bin/python'
        python.write_text('#!/bin/bash\nif [[ $FAIL == pip ]]; then exit 24; fi\n')
        python.chmod(0o755)
        for name in ('bridge', 'webui', 'pair', 'radio'):
            (self.new / f'systemd/cr100-{name}.service').write_text('new unit')
        (self.new / 'scripts/cr100-bridge').write_text('new CLI')
        (self.new / 'config/bridge-config.example.json').write_text('example')
        (self.new / 'scripts/install-airplay2.sh').write_text(
            '#!/bin/bash\necho build >> calls\nif [[ $FAIL == build ]]; then exit 17; fi\n')
        self.mock('systemctl', """
case "$1" in
  show) echo inactive ;;
  is-active)
    [[ "$2" == --quiet ]] && exit 0
    if [[ -f active/$2 ]]; then echo active; else echo inactive; exit 3; fi ;;
  stop)
    shift
    for unit; do
      rm -f "active/$unit"
      if [[ $FAIL == stop ]]; then exit 21; fi
    done ;;
  start|restart)
    if [[ $FAIL == rollback && $2 == cr100-bridge.service ]]; then exit 26; fi
    if [[ $FAIL == bridge && $2 == cr100-bridge.service && $(readlink opt/cr100-bridge/current) == "$RELEASE" ]]; then exit 19; fi
    : > "active/$2" ;;
  enable)
    shift
    for unit; do ln -sf "../$unit" "etc/systemd/system/multi-user.target.wants/$unit"; done ;;
  daemon-reload)
    if [[ $FAIL == reload && ! -f failed ]]; then : > failed; exit 20; fi ;;
  *) exit 99 ;;
esac
""")
        self.mock('nmcli', 'if [[ $1 == -g ]]; then echo yes; fi')
        python = commands / 'python3'
        python.write_text("""#!/bin/bash
if [[ $2 == --copy || $2 == venv || $2 == check ]]; then
  [[ -f "$RELEASE/.preparing" ]] || exit 99
  if [[ $FAIL == "$2" ]]; then exit 23; fi
  exit 0
fi
[[ -f $1 ]] || exit 98
if [[ $3 != "$RELEASE" ]]; then
  echo "old $2" >> calls
  if [[ $FAIL == old-readiness ]]; then exit 27; fi
  exit 0
fi
echo "python3 $2" >> calls
if [[ $2 == web ]]; then
  if [[ $FAIL == readiness || $FAIL == rollback || $FAIL == old-readiness ]]; then exit 18; fi
  if [[ $FAIL == term ]]; then kill -TERM "$PPID"; fi
fi
if [[ $2 == ready && $FAIL == players ]]; then exit 25; fi
""")
        python.chmod(0o755)
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        block = installer[installer.index('# Install the cleanup trap'):
                          installer.index('ip -o -4 addr')]
        block = block.replace('RELEASE=$(mktemp -d "$ROOT/releases/release-XXXXXXXX")', 'RELEASE=$CANDIDATE')
        block = re.sub(r'/(?:opt|usr|etc|var)/', lambda match: str(root) + match[0], block)
        self.script = 'set -Eeuo pipefail\ndie() { echo "$*" >&2; exit 1; }\n' + block
        self.env = dict(PATH=str(commands), RELEASE=str(self.new), TEMP=str(root / 'temp'),
                        ROOT=str(self.app), CURRENT=str(self.current), CANDIDATE=str(self.new), SOURCE=str(root),
                        RADIO_PATCH='', AIRPLAY='1', START='1', FAIL='')

    def mock(self, name, body):
        tool = self.root / 'bin' / name
        tool.write_text(f'#!/bin/bash\necho "{name} $*" >> calls\n' + body + '\n')
        tool.chmod(0o755)

    def upgrade(self):
        (self.app / 'releases/release-old').mkdir()
        self.current.symlink_to('releases/release-old')
        self.cli.write_text('old CLI')
        self.cli.chmod(0o751)
        self.config.write_text('private')
        self.conf.parent.mkdir(parents=True)
        self.conf.write_text('old NM')
        for name in ('bridge', 'webui', 'radio'):
            unit = f'cr100-{name}.service'
            (self.units / unit).write_text('old unit')
            if name != 'radio':
                (self.root / 'active' / unit).touch()
        (self.wants / 'cr100-webui.service').symlink_to('../cr100-webui.service')

    def activate(self, status=0, *, recovery_required=False, **options):
        result = subprocess.run(['/bin/bash', '-c', self.script], cwd=self.root,
                                env={**self.env, **options}, text=True, capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(bool(list(self.app.glob('.activation-*'))), recovery_required, result.stderr)
        self.assertEqual(self.new.exists(), status == 0 or recovery_required)
        self.assertEqual((self.new / '.preparing').exists(), recovery_required)
        calls = self.root / 'calls'
        return calls.read_text().splitlines() if calls.exists() else []

    def assert_restored(self):
        self.assertEqual(os.readlink(self.current), 'releases/release-old')
        self.assertEqual(self.cli.read_text(), 'old CLI')
        self.assertEqual(self.cli.stat().st_mode & 0o777, 0o751)
        self.assertEqual(self.config.read_text(), 'private')
        self.assertEqual(self.conf.read_text(), 'old NM')
        self.assertEqual([p.name for p in self.wants.iterdir()], ['cr100-webui.service'])
        self.assertFalse((self.units / 'cr100-pair.service').exists())
        for name in ('bridge', 'webui', 'radio'):
            unit = f'cr100-{name}.service'
            self.assertEqual((self.units / unit).read_text(), 'old unit')
            self.assertEqual((self.root / 'active' / unit).exists(), name != 'radio')

    def test_airplay_failure_never_interrupts_services(self):
        self.upgrade()
        self.assertEqual(self.activate(17, FAIL='build'), ['build'])
        self.assert_restored()

    def test_preparation_failure_removes_the_candidate_before_activation(self):
        self.upgrade()
        self.assertEqual(self.activate(23, FAIL='--copy'), [])
        self.assert_restored()

    def test_venv_failure_removes_the_candidate(self):
        self.upgrade()
        self.assertEqual(self.activate(23, FAIL='venv'), [])
        self.assert_restored()

    def test_dependency_failure_removes_the_candidate(self):
        self.upgrade()
        self.assertEqual(self.activate(24, FAIL='pip'), [])
        self.assert_restored()

    def test_import_failure_removes_the_candidate(self):
        self.upgrade()
        self.assertEqual(self.activate(23, FAIL='check'), [])
        self.assert_restored()

    def test_player_readiness_failure_restores_old_build_without_pruning(self):
        self.upgrade()
        calls = self.activate(25, FAIL='players')
        self.assertLess(calls.index('systemctl start cr100-bridge.service'), calls.index('python3 ready'))
        self.assertLess(calls.index('python3 ready'), calls.index('old ready'))
        self.assertNotIn('python3 prune', calls)
        self.assert_restored()

    def test_only_ready_upgrade_is_pruned(self):
        self.upgrade()
        calls = self.activate()
        self.assertLess(calls.index('python3 ready'), calls.index('python3 prune'))
        self.assertEqual(self.current.resolve(), self.new)

    def test_older_build_can_use_previous_helper_after_switch(self):
        self.upgrade()
        (self.current / 'tools').mkdir()
        (self.current / 'tools/release_install.py').touch()
        (self.new / 'tools/release_install.py').unlink()
        (self.new / 'scripts/install-airplay2.sh').unlink()
        calls = self.activate()
        self.assertNotIn('build', calls)
        self.assertIn('python3 ready', calls)
        self.assertIn('python3 prune', calls)

    def test_readiness_failure_restores_files_network_and_running_services(self):
        self.upgrade()
        calls = self.activate(18, FAIL='readiness')
        self.assert_restored()
        self.assertEqual(calls.count('nmcli general reload conf'), 2)
        self.assertIn('nmcli device set wlan0 managed yes', calls)
        self.assertLess(calls.index('python3 web'), calls.index('systemctl start cr100-bridge.service'))

    def test_incomplete_rollback_retains_recovery_material(self):
        self.upgrade()
        self.activate(18, FAIL='rollback', recovery_required=True)
        backup, = self.app.glob('.activation-*')
        self.assertEqual((backup / self.cli.relative_to('/')).read_text(), 'old CLI')
        self.assertEqual(os.readlink(self.current), 'releases/release-old')

    def test_unready_previous_release_does_not_discard_recovery_material(self):
        self.upgrade()
        calls = self.activate(18, FAIL='old-readiness', recovery_required=True)
        self.assertIn('old ready', calls)
        self.assert_restored()

    def test_reload_failure_restores_old_units_before_restart(self):
        self.upgrade()
        calls = self.activate(20, FAIL='reload')
        self.assert_restored()
        self.assertEqual(calls.count('systemctl daemon-reload'), 2)

    def test_partial_stop_failure_recovers_without_replacing_files(self):
        self.upgrade()
        calls = self.activate(21, FAIL='stop')
        self.assertNotIn('systemctl daemon-reload', calls)
        self.assert_restored()

    def test_restore_running_radio_and_leave_previously_stopped_webui_off(self):
        self.upgrade()
        active = self.root / 'active'
        (active / 'cr100-radio.service').touch()
        (active / 'cr100-webui.service').unlink()
        self.activate(18, FAIL='readiness')
        self.assertEqual({p.name for p in active.iterdir()}, {'cr100-radio.service', 'cr100-bridge.service'})

    def test_partial_unit_install_restores_cli_and_old_units(self):
        self.upgrade()
        install = self.root / 'bin/install'
        real_install = install.resolve()
        install.unlink()
        self.mock('install', f"""
if [[ $2 == 644 ]]; then
  "{real_install}" -m 644 "$3" "${{!#}}"
  exit 22
fi
exec "{real_install}" "$@"
""")
        self.activate(22)
        self.assert_restored()

    def test_bridge_failure_restores_old_webui(self):
        self.upgrade()
        self.activate(19, FAIL='bridge')
        self.assert_restored()

    def test_interrupted_readiness(self):
        self.upgrade()
        self.activate(143, FAIL='term')
        self.assert_restored()

    def test_failed_first_install_leaves_no_selected_release_or_enabled_units(self):
        self.activate(18, FAIL='readiness')
        for path in (self.current, self.cli, self.conf):
            self.assertFalse(os.path.lexists(path))
        self.assertEqual(list(self.units.iterdir()), [self.wants])
        self.assertFalse(list(self.wants.iterdir()))
        self.assertFalse(list((self.root / 'active').iterdir()))

    def test_no_start_still_enables_both_services(self):
        self.upgrade()
        calls = self.activate(START='0', AIRPLAY='0')
        self.assertNotIn('build', calls)
        self.assertNotIn('python3 web', calls)
        self.assertNotIn('python3 ready', calls)
        self.assertEqual(self.current.resolve(), self.new)
        self.assertEqual(len(list(self.wants.iterdir())), 2)
        self.assertFalse(list((self.root / 'active').iterdir()))

    def test_first_install_starts_supervisor_after_readiness(self):
        calls = self.activate()
        self.assertEqual(self.current.resolve(), self.new)
        self.assertEqual(self.config.read_text(), 'example')
        self.assertLess(calls.index('python3 web'), calls.index('systemctl start cr100-bridge.service'))
        self.assertNotIn('python3 ready', calls)
        self.assertNotIn('systemctl start cr100-radio.service', calls)
        self.assertEqual(len(list((self.root / 'active').iterdir())), 2)

if __name__ == '__main__': unittest.main()
