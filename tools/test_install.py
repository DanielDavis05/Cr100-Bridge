"""Exercise installer activation and retention in isolated temporary directories."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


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
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        match = re.search(r'# Retain recent releases.*?\npython3 - .*?<<\'PY\'\n(.*?)\nPY', installer, re.S)
        self.assertIsNotNone(match, 'Installer must prune old releases after switching current')
        subprocess.run([sys.executable, '-', str(self.new), str(old)], input=match[1], text=True, check=True)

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
        root = self.root = Path(temporary.name)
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
                          self.wants, self.cli.parent, self.config.parent, root / 'temp', root / 'active'):
            directory.mkdir(parents=True)
        for command in 'chmod cp install ln mkdir mktemp mv readlink rm cat'.split():
            (commands / command).symlink_to(shutil.which(command))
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
        self.mock('python3', """
if [[ $# == 1 ]]; then
  if [[ $FAIL == readiness ]]; then exit 18; fi
  if [[ $FAIL == term ]]; then kill -TERM "$PPID"; fi
fi
""")
        installer = (Path(__file__).resolve().parents[1] / 'install.sh').read_text()
        block = installer[installer.index('chmod 755 "$RELEASE/scripts/install-airplay2.sh"'):
                          installer.index('ip -o -4 addr')]
        for prefix in ('/opt/', '/usr/', '/etc/', '/var/'):
            block = block.replace(prefix, str(root) + prefix)
        self.script = 'set -Eeuo pipefail\ndie() { echo "$*" >&2; exit 1; }\n' + block
        self.env = dict(PATH=str(commands), RELEASE=str(self.new), TEMP=str(root / 'temp'),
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

    def activate(self, status=0, **options):
        result = subprocess.run(['/bin/bash', '-c', self.script], cwd=self.root,
                                env={**self.env, **options}, text=True, capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertFalse(list(self.app.glob('.activation-*')), result.stderr)
        return (self.root / 'calls').read_text().splitlines()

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

    def test_readiness_failure_restores_files_network_and_running_services(self):
        self.upgrade()
        calls = self.activate(18, FAIL='readiness')
        self.assert_restored()
        self.assertEqual(calls.count('nmcli general reload conf'), 2)
        self.assertIn('nmcli device set wlan0 managed yes', calls)
        self.assertLess(calls.index('python3 -'), calls.index('systemctl start cr100-bridge.service'))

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
        self.assertNotIn('python3 -', calls)
        self.assertEqual(self.current.resolve(), self.new)
        self.assertEqual(len(list(self.wants.iterdir())), 2)
        self.assertFalse(list((self.root / 'active').iterdir()))

    def test_first_install_starts_supervisor_after_readiness(self):
        calls = self.activate()
        self.assertEqual(self.current.resolve(), self.new)
        self.assertEqual(self.config.read_text(), 'example')
        self.assertLess(calls.index('python3 -'), calls.index('systemctl start cr100-bridge.service'))
        self.assertNotIn('systemctl start cr100-radio.service', calls)
        self.assertEqual(len(list((self.root / 'active').iterdir())), 2)

if __name__ == '__main__': unittest.main()
