"""Per-controller link keys, and forgetting controllers without touching the others."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import threading
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import ccmp
import frames
import sonosnet_link as sl
import webui
from controller_state import remove_controller, state_transaction
from test_multi_controller_link import (AP, FIRST, KEYS, SECOND, STATE, Radio, data, decode, ethernet,
                                        management, null)

FIRST_MAC, SECOND_MAC = (record['mac'] for record in STATE['controllers'])
ASSOCIATION = bytes.fromhex('1003f401dd06000e58020101')
NEW_KEY = bytes.fromhex('a5' * 16)


class Keys(unittest.TestCase):
    def setUp(self):
        tap, self.tap = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(tap.close)
        self.addCleanup(self.tap.close)
        self.tap.setblocking(False)
        self.radio, self.logs = Radio(), []
        self.link = sl.Link(STATE, self.radio, tap.fileno(), self.logs.append)
        pacer = patch.object(sl, 'PACE_WINDOW', 0)
        pacer.start()
        self.addCleanup(pacer.stop)
        for mac in (FIRST, SECOND):
            self.link.on_frame(management(mac, 0, ASSOCIATION))
            self.link.on_frame(null(mac, pm=False))
        self.radio.sent.clear()

    def test_each_controller_is_sent_its_own_key(self):
        self.link.from_tap(ethernet(FIRST, b'first'))
        self.link.from_tap(ethernet(SECOND, b'second'))
        to_first, to_second = self.radio.sent
        self.assertEqual(decode(to_first)[3], ethernet(FIRST, b'first'))
        self.assertEqual(decode(to_second)[3], ethernet(SECOND, b'second'))
        # Neither controller can read the other's frames.
        for frame, other in ((to_first, KEYS[SECOND]), (to_second, KEYS[FIRST])):
            with self.assertRaises(Exception): ccmp.decrypt(frame, other)

    def test_a_controller_cannot_forge_another_ones_frames(self):
        inner = ethernet(AP, b'forged', source=SECOND)
        # The first controller's key, with the second controller's address.
        self.link.on_frame(data(SECOND, inner, 1, key=KEYS[FIRST]))
        self.assertEqual(self.link.stations[SECOND].stats['rx_decrypt_fail'], 1)
        self.assertEqual(self.link.stations[SECOND].stats['rx_data'], 0)
        self.link.on_frame(data(SECOND, inner, 2))
        self.assertEqual(self.link.stations[SECOND].stats['rx_data'], 1)
        self.assertEqual(self.tap.recv(4096), inner)


class StateFile(unittest.TestCase):
    """The link applies forgetting and re-pairing from the saved pairing state."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_path = Path(temp.name) / 'bridge-state.json'
        self.write(STATE)
        tap, self.tap = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(tap.close)
        self.addCleanup(self.tap.close)
        self.tap.setblocking(False)
        self.radio, self.logs = Radio(), []
        self.link = sl.Link(STATE, self.radio, tap.fileno(), self.logs.append, state_path=self.state_path)
        pacer = patch.object(sl, 'PACE_WINDOW', 0)
        pacer.start()
        self.addCleanup(pacer.stop)
        self.now = self.link.start
        for mac in (FIRST, SECOND):
            self.link.on_frame(management(mac, 0, ASSOCIATION))
            self.link.on_frame(null(mac, pm=True))
        self.radio.sent.clear()

    def write(self, state):
        self.state_path.write_text(json.dumps(state))
        self.state_path.chmod(0o600)

    def saved(self):
        return json.loads(self.state_path.read_text())

    def reload(self, seconds=1.1):
        self.now += seconds
        self.link.reload_controllers(self.now)

    def events(self, name):
        return [record for record in self.logs if record.get('event') == name]

    def test_forget_deauthenticates_and_ignores_only_that_controller(self):
        self.link.from_tap(ethernet(FIRST, b'waiting'))
        self.reload()
        self.write(remove_controller(STATE, SECOND_MAC))
        self.link.reload_controllers(self.now + 0.5)   # checked at most once a second
        self.assertIn(SECOND, self.link.stations)
        self.reload()
        self.assertNotIn(SECOND, self.link.stations)
        deauth = self.radio.sent[-1]
        self.assertEqual((deauth[0], deauth[4:10], deauth[10:16]), (0xc0, SECOND, AP))
        self.assertEqual(deauth[24:26], bytes((sl.DEAUTH_REASON, 0)))
        self.assertEqual([record['mac'] for record in self.events('controller-forgotten')], [SECOND_MAC])
        # The other controller keeps its association and its queued frame.
        first = self.link.stations[FIRST]
        self.assertTrue(first.associated)
        self.assertEqual(len(first.queue), 1)
        # Anything from the forgotten controller is ignored, including association requests.
        sent = len(self.radio.sent)
        self.link.on_frame(management(SECOND, 0, ASSOCIATION))
        self.link.on_frame(data(SECOND, ethernet(AP, source=SECOND), 9))
        self.link.from_tap(ethernet(SECOND))
        self.assertEqual(len(self.radio.sent), sent)
        with self.assertRaises(BlockingIOError): self.tap.recv(4096)
        # Service passes still visit every remaining station.
        for _ in range(3): self.link.service_stations(self.now)

    def test_state_lock_survives_atomic_replace_in_a_separate_process(self):
        probe = """import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError: sys.exit(7)
"""
        def try_lock():
            return subprocess.run([sys.executable, '-c', probe, str(self.state_path.parent)], timeout=5).returncode
        with state_transaction(self.state_path):
            sl.netstart.write_state(self.state_path, STATE)
            self.assertEqual(try_lock(), 7)
        self.assertEqual(try_lock(), 0)

    def test_forget_during_calibration_is_applied_before_workers_start(self):
        snapshot = self.saved()
        self.write({**snapshot, 'controllers': []})
        link = sl.Link(snapshot, self.radio, -1, self.logs.append, state_path=self.state_path)
        self.assertEqual(link.stations, {})
        self.assertEqual(link.state_signature, link.state_file_signature())

    def test_forgetting_every_controller_silences_the_link(self):
        self.write(remove_controller(remove_controller(STATE, FIRST_MAC), SECOND_MAC))
        self.reload()
        self.assertEqual(self.link.stations, {})
        self.assertEqual([frame[4:10] for frame in self.radio.sent if frame[0] == 0xc0], [FIRST, SECOND])
        self.radio.sent.clear()
        self.link.run_main(0.3)
        self.assertEqual(self.radio.sent, [])          # no beacons, no probes, nothing
        self.assertIsNone(self.link.state_error)

    def test_state_for_another_household_is_ignored(self):
        for state in ({**STATE, 'household': 'Sonos_other'}, {**STATE, 'freq': 2412}, {'not': 'a state'}):
            with self.subTest(state=state):
                self.write(state)
                self.reload()
                self.assertEqual(set(self.link.stations), {FIRST, SECOND})
        # The same error twice in a row (household, then channel) is logged once.
        self.assertEqual(len(self.events('controller-state-invalid')), 2)
        self.write(STATE)
        self.reload()
        self.assertIsNone(self.link.state_error)

    def test_repair_accepts_the_old_key_until_the_new_one_is_heard(self):
        old = self.link.stations[FIRST]
        self.link.persist_controller({'mac': FIRST_MAC, 'txid': 3, 'time': 1.0, 'key': NEW_KEY.hex()})
        record = self.saved()['controllers'][0]
        self.assertEqual((record['key'], record['previous_key']), (NEW_KEY.hex(), KEYS[FIRST].hex()))
        station = self.link.stations[FIRST]
        self.assertIs(station, old)
        self.assertEqual((station.key, station.previous_key, station.tx_key), (NEW_KEY, KEYS[FIRST], NEW_KEY))
        # The pairing stopped halfway: the CR100 still uses its old key, and is answered with it.
        self.link.on_frame(data(FIRST, ethernet(AP, b'old', source=FIRST), 50))
        self.assertEqual(self.tap.recv(4096), ethernet(AP, b'old', source=FIRST))
        self.assertEqual(station.tx_key, KEYS[FIRST])
        self.link.on_frame(null(FIRST, pm=False))
        self.link.from_tap(ethernet(FIRST, b'reply'))
        self.assertEqual(decode(self.radio.sent[-1], KEYS[FIRST])[3], ethernet(FIRST, b'reply'))
        # Once it uses the new key, with PNs starting afresh, the old key is no longer accepted.
        self.link.on_frame(data(FIRST, ethernet(AP, b'new', source=FIRST), 1, key=NEW_KEY))
        self.assertEqual(self.tap.recv(4096), ethernet(AP, b'new', source=FIRST))
        self.assertEqual((station.previous_key, station.tx_key), (None, NEW_KEY))
        self.link.on_frame(data(FIRST, ethernet(AP, b'stale', source=FIRST), 60))
        self.assertEqual(station.stats['rx_decrypt_fail'], 1)
        self.link.confirm_keys()
        self.assertEqual(self.saved()['controllers'][0], {'mac': FIRST_MAC, 'aid': 1, 'key': NEW_KEY.hex(),
                                                          'txid': 3, 'time': 1.0})
        # The link's own write does not look like an outside change.
        self.reload()
        self.assertIs(self.link.stations[FIRST], station)

    def test_a_forgotten_controller_paired_again_is_new_with_only_the_new_key(self):
        self.write(remove_controller(STATE, SECOND_MAC))
        self.reload()
        self.link.persist_controller({'mac': SECOND_MAC, 'txid': 4, 'time': 2.0, 'key': NEW_KEY.hex()})
        station = self.link.stations[SECOND]
        self.assertEqual((station.aid, station.key, station.previous_key), (2, NEW_KEY, None))
        self.assertEqual(self.saved()['controllers'][1],
                         {'mac': SECOND_MAC, 'aid': 2, 'key': NEW_KEY.hex(), 'txid': 4, 'time': 2.0})
        self.link.on_frame(management(SECOND, 0, ASSOCIATION))
        self.link.on_frame(data(SECOND, ethernet(AP, source=SECOND), 1))   # its forgotten key
        self.assertEqual(station.stats['rx_decrypt_fail'], 1)

    def test_a_snapshot_cannot_undo_a_concurrent_pairing(self):
        stale = json.loads(self.state_path.read_text())
        third = {'mac': '02:00:00:00:00:04', 'txid': 1, 'time': 3.0, 'key': NEW_KEY.hex()}
        self.link.persist_controller(third)
        self.reload()
        self.assertIn(frames.mac_bytes(third['mac']), self.link.stations)
        self.assertNotEqual(stale, self.saved())


class WebUI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config_path, self.state_path, self.run_dir = root / 'config.json', root / 'state.json', root / 'run'
        self.config_path.write_text(json.dumps({'backend': 'sonos', 'rooms': [], 'controllers': {
            FIRST_MAC: {'name': 'Kitchen'}, SECOND_MAC: {'name': 'Den', 'auto_reconnect': False}}}))
        self.state_path.write_text(json.dumps(STATE))
        self.bridge = webui.Bridge(self.config_path, self.state_path, self.run_dir, root / 'players.pid',
                                   webui.DataFile(root / 'webui.json'), log=lambda _: None)
        self.addCleanup(self.bridge.close)
        self.bridge.speaker_health = Mock(return_value={'healthy': True})
        self.bridge.leases = Mock(return_value={})
        self.bridge.link_status = Mock(return_value={'running': True, 'events': [], 'stations': {}})
        self.bridge.player_runtime = Mock(return_value={})
        self.updates = Mock()
        self.bridge.updates = Mock(return_value=self.updates)

    def saved(self):
        return json.loads(self.state_path.read_text())

    def test_confirmation_serializes_with_web_writes_in_both_orders(self):
        self.bridge.managed = True
        self.bridge.pairing_status = Mock(return_value={'running': False})
        self.bridge.local_bssid = Mock(return_value=STATE['bssid'])
        extra = {'mac': '02:00:00:00:00:08', 'key': '08' * 16}
        changes = {'forget': lambda: self.bridge.forget_controller(SECOND_MAC),
                   'channel': lambda: self.bridge.set_channel({'channel': 11}),
                   'restore': lambda: self.bridge.import_pairing({**STATE, 'controllers': [extra]})}
        for action, change in changes.items():
            for confirm_first in (True, False):
                with self.subTest(action=action, confirm_first=confirm_first):
                    state = dict(STATE)
                    state['controllers'] = [{**STATE['controllers'][0], 'previous_key': 'aa' * 16},
                                            STATE['controllers'][1]]
                    self.state_path.write_text(json.dumps(state))
                    link = sl.Link(state, Radio(), -1, lambda _: None, state_path=self.state_path)
                    link.key_confirmations.add(FIRST)
                    first, second = (link.confirm_keys, change) if confirm_first else (change, link.confirm_keys)
                    replacing, attempting, release = threading.Event(), threading.Event(), threading.Event()
                    replace, flock = os.replace, fcntl.flock
                    def pause_replace(src, dst):
                        if Path(dst) == self.state_path and not replacing.is_set():
                            replacing.set()
                            self.assertTrue(release.wait(3))
                        return replace(src, dst)
                    def observe_lock(fd, flags):
                        if replacing.is_set() and flags == fcntl.LOCK_EX: attempting.set()
                        return flock(fd, flags)
                    with (patch.object(os, 'replace', pause_replace), patch.object(fcntl, 'flock', observe_lock),
                          patch.object(webui.subprocess, 'run'), ThreadPoolExecutor(2) as pool):
                        one = pool.submit(first)
                        self.assertTrue(replacing.wait(3))
                        two = pool.submit(second)
                        try:
                            self.assertTrue(attempting.wait(3))
                            self.assertFalse(two.done())
                        finally:
                            release.set()
                        one.result(timeout=3)
                        two.result(timeout=3)
                    saved = self.saved()
                    self.assertNotIn('previous_key', saved['controllers'][0])
                    self.assertEqual(saved['freq'], 2462 if action == 'channel' else STATE['freq'])
                    self.assertEqual(len(saved['controllers']), {'forget': 1, 'channel': 2, 'restore': 3}[action])
                    if action == 'forget':
                        link.reload_controllers(link.start + 2)
                        self.assertNotIn(SECOND, link.stations)

    def test_forget_removes_the_controller_and_everything_kept_for_it(self):
        self.bridge.update_config(lambda c: c.update(
            music_services=[{'provider': 'spotify', 'controller_menus': {
                FIRST_MAC: {'items': []}, SECOND_MAC: {'items': []}}}],
            spotify_music_service={'enabled': False, 'controller_menus': {SECOND_MAC: {'items': []}}}))
        self.bridge.details[SECOND_MAC] = {'firmware': '4.3.2'}
        with patch.object(self.bridge, 'reload_players', return_value={'applied': True}) as reload_players:
            result = self.bridge.forget_controller(SECOND_MAC.upper())
        reload_players.assert_called_once_with()
        self.assertTrue(result['applied'])
        self.assertEqual(result['remaining'], 1)
        self.assertEqual(self.saved()['controllers'], [STATE['controllers'][0]])
        self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)
        self.updates.cancel_controller.assert_called_once_with(SECOND_MAC, reason='The controller was forgotten.')
        self.updates.invalidate_firmware_identity.assert_called_once_with(SECOND_MAC)
        config = json.loads(self.config_path.read_text())
        self.assertEqual(config['controllers'], {FIRST_MAC: {'name': 'Kitchen'}})
        self.assertEqual(config['music_services'][0]['controller_menus'], {FIRST_MAC: {'items': []}})
        self.assertEqual(config['spotify_music_service'], {'enabled': False, 'controller_menus': {}})
        self.assertNotIn(SECOND_MAC, self.bridge.details)
        listing = self.bridge.controllers()
        self.assertEqual([c['mac'] for c in listing['controllers']], [FIRST_MAC])
        self.assertNotIn('forgotten', listing)
        for call in (lambda: self.bridge.rename_controller(SECOND_MAC, 'Other'),
                     lambda: self.bridge.spotify_controller(SECOND_MAC),
                     lambda: self.bridge.forget_controller(SECOND_MAC)):
            with self.assertRaises(webui.ApiError) as caught: call()
            self.assertEqual(caught.exception.status, 404)

    def test_repair_after_forget_has_no_live_component_or_spotify_preferences(self):
        from controller_visibility import visible_components
        from music_service_registry import provider_settings
        from spotify_menu import default_items, menu_for_controller
        custom = default_items()
        custom[0]['label'] = 'My custom name'
        self.bridge.update_config(lambda c: c['controllers'][SECOND_MAC].update(visible_components=[]))
        self.bridge.update_config(lambda c: c.update(spotify_music_service={
            'controller_menus': {SECOND_MAC: {'items': custom}}}))
        live = self.bridge.config()
        def reload_players():
            live.clear()
            live.update(self.bridge.config())
            return {'applied': True}
        self.bridge.reload_players = reload_players
        self.assertEqual(visible_components(live, SECOND_MAC), frozenset())
        self.assertNotEqual(menu_for_controller(provider_settings(live, 'spotify'), SECOND_MAC), default_items())
        self.bridge.forget_controller(SECOND_MAC)
        self.state_path.write_text(json.dumps(STATE))
        self.assertIsNone(visible_components(live, SECOND_MAC))
        self.assertEqual(menu_for_controller(provider_settings(live, 'spotify'), SECOND_MAC), default_items())
        self.assertEqual(self.bridge.spotify_controller(SECOND_MAC)['name'], 'Controller')

    def test_failed_profile_write_keeps_the_pairing_available_for_retry(self):
        state, config = self.state_path.read_bytes(), self.config_path.read_bytes()
        with patch('webui.update_config_file', side_effect=OSError('offline')), self.assertRaises(webui.ApiError) as error:
            self.bridge.forget_controller(SECOND_MAC)
        self.assertEqual(error.exception.status, 500)
        self.assertEqual(self.state_path.read_bytes(), state)
        self.assertEqual(self.config_path.read_bytes(), config)
        self.updates.cancel_controller.assert_not_called()

    def test_same_address_after_repair_does_not_adopt_an_in_flight_status_read(self):
        self.bridge.leases.return_value = {SECOND_MAC: '192.0.2.5'}
        self.bridge.link_status.return_value['stations'][SECOND_MAC] = {'last_heard_s': 0}
        def repair(_):
            self.bridge.forget_controller(SECOND_MAC)
            self.state_path.write_text(json.dumps(STATE))
            return {'firmware': 'old'}
        with patch('webui.read_cr100_status', side_effect=repair) as status:
            self.bridge.refresh_details()
            status.assert_called_once_with('192.0.2.5')
        self.assertNotIn(SECOND_MAC, self.bridge.details)
        with patch('webui.read_cr100_status', return_value={'firmware': 'new'}):
            self.bridge.refresh_details()
        self.assertEqual(self.bridge.details[SECOND_MAC]['firmware'], 'new')

    def test_menu_save_started_before_forget_cannot_recreate_a_removed_profile(self):
        from spotify_menu import default_items
        def forget_while_validating(items):
            self.bridge.forget_controller(SECOND_MAC)
            return items
        with (patch('spotify_menu.validate_items', side_effect=forget_while_validating),
              self.assertRaises(webui.ApiError) as rejected):
            self.bridge.save_spotify_menu(SECOND_MAC, {'items': default_items()})
        self.assertEqual(rejected.exception.status, 404)
        self.assertNotIn('spotify_music_service', self.bridge.config())

    def test_in_flight_profile_edits_cannot_restore_preferences_after_same_mac_repair(self):
        from spotify_menu import default_items
        menu = default_items()
        menu[0]['label'] = 'Old label'
        edits = {
            'menu': lambda: self.bridge.save_spotify_menu(SECOND_MAC, {'items': menu}),
            'name': lambda: self.bridge.rename_controller(SECOND_MAC, 'Old name'),
            'reconnect': lambda: self.bridge.save_controller_reconnect(SECOND_MAC, {'enabled': False}),
            'components': lambda: self.bridge.save_controller_components(SECOND_MAC, {'visible_components': []}),
        }
        lookup = self.bridge.spotify_controller
        for label, edit in edits.items():
            found, resume = threading.Event(), threading.Event()
            def paused_lookup(mac):
                result = lookup(mac)
                found.set()
                self.assertTrue(resume.wait(3))
                return result
            with (self.subTest(label=label), patch.object(self.bridge, 'spotify_controller', side_effect=paused_lookup),
                  ThreadPoolExecutor(1) as pool):
                pending = pool.submit(edit)
                try:
                    self.assertTrue(found.wait(2))
                    self.bridge.forget_controller(SECOND_MAC)
                    self.state_path.write_text(json.dumps(STATE))
                finally:
                    resume.set()
                with self.assertRaises(webui.ApiError) as rejected:
                    pending.result(timeout=2)
                self.assertEqual(rejected.exception.status, 409)
                self.assertNotIn('spotify_music_service', self.bridge.config())
                self.assertNotIn(SECOND_MAC, self.bridge.config()['controllers'])
        self.bridge.rename_controller(SECOND_MAC, 'New name')
        self.assertEqual(self.bridge.spotify_controller(SECOND_MAC)['name'], 'New name')

    def test_incomplete_firmware_cleanup_is_reported_and_still_reloads_profiles(self):
        self.updates.invalidate_firmware_identity.side_effect = OSError('offline')
        with (patch.object(self.bridge, 'reload_players', return_value={'applied': True}) as reload_players,
              self.assertRaises(webui.ApiError) as error):
            self.bridge.forget_controller(SECOND_MAC)
        self.assertEqual(error.exception.status, 500)
        self.assertIn('firmware identity', str(error.exception))
        self.updates.cancel_controller.assert_called_once()
        reload_players.assert_called_once()
        self.assertNotIn(SECOND_MAC, self.bridge.controller_macs(self.saved()))

    def test_forgetting_the_last_controller_returns_to_no_controllers(self):
        self.bridge.forget_controller(FIRST_MAC)
        result = self.bridge.forget_controller(SECOND_MAC)
        self.assertEqual(result['remaining'], 0)
        self.assertIn('No controllers are paired', result['message'])
        saved = self.saved()
        self.assertEqual((saved['household'], saved['bssid'], saved['freq'], saved['controllers']),
                         (STATE['household'], STATE['bssid'], STATE['freq'], []))
        listing = self.bridge.controllers()
        self.assertEqual((listing['controllers'], listing['household']), ([], STATE['household']))
        self.assertEqual(json.loads(self.config_path.read_text())['controllers'], {})

    def test_unknown_and_busy_controllers_are_refused_without_changes(self):
        before = self.state_path.read_bytes()
        for mac, status, pairing in (('02:00:00:00:00:99', 404, False), ('not-a-mac', 400, False),
                                     (SECOND_MAC, 409, True)):
            with self.subTest(mac=mac, status=status), \
                    patch.object(self.bridge, 'pairing_status', return_value={'running': pairing}), \
                    self.assertRaises(webui.ApiError) as caught:
                self.bridge.forget_controller(mac)
            self.assertEqual(caught.exception.status, status)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_a_pairing_command_holding_the_lock_blocks_forget(self):
        import fcntl
        self.run_dir.mkdir()
        with (self.run_dir / 'pair.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(webui.ApiError) as caught:
                self.bridge.forget_controller(SECOND_MAC)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.saved(), STATE)


if __name__ == '__main__': unittest.main()
