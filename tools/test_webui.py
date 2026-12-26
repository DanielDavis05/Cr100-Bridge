#!/usr/bin/env python3
"""Offline tests for the web interface (webui.py) and the player side it drives
(zoneplayers room slots and the Music menu's library speaker). Home Assistant is
fake_ha.py; Spotify's token exchange and profile are stand-ins."""
import contextlib
import http.client
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_ha
import webui
import zoneplayers
from test_zoneplayers import HOUSEHOLD, zp

CR = '00:0e:58:12:34:56'


def write(path, value):
    Path(path).write_text(json.dumps(value) if not isinstance(value, str) else value)


class Fixture(unittest.TestCase):
    """A config with three legacy rooms (no slots), a link log and leases in a temp dir."""
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fake = fake_ha.FakeHA([fake_ha.sonos_state('media_player.kitchen', 'Kitchen'),
                                    fake_ha.sonos_state('media_player.patio', 'Patio'),
                                    fake_ha.sonos_state('media_player.den', 'Den'),
                                    fake_ha.sonos_state('media_player.tv', 'TV')])
        self.fake.platforms['media_player.tv'] = 'webostv'
        write(self.dir / 'ha-token', fake_ha.TOKEN)
        self.config = self.dir / 'config.json'
        write(self.config, {'home_assistant': {'url': self.fake.url, 'token_file': 'ha-token'},
                            'rooms': [{'entity': 'media_player.kitchen'}, {'entity': 'media_player.patio'},
                                      {'name': 'Spare'}],
                            'spotify_music_service': {'enabled': True, 'client_id': 'a' * 32,
                                                      'token_file': 'spotify-token.json'},
                            'other': {'kept': True}})
        write(self.dir / 'state.json', {'household': HOUSEHOLD, 'freq': 2437, 'bssid': 'dc:a6:32:e7:3b:0e',
                                        'controllers': [{'mac': CR, 'aid': 1, 'key': '0a' * 16}]})
        self.run_dir = self.dir / 'run'
        self.run_dir.mkdir()
        self.logs = []
        self.data = webui.DataFile(self.dir / 'webui.json')
        self.exchanges = []
        self.bridge = webui.Bridge(self.config, self.dir / 'state.json', self.run_dir, self.dir / 'players.pid',
                                   self.data, self.logs.append, token_exchange=self.exchange,
                                   profile_fetch=lambda client_id, token_file: {'name': 'Dee', 'plan': 'premium'})
        self.bridge.connect_ha()
        self.assertTrue(self.bridge.ha.connected.wait(5))

    def tearDown(self):
        self.bridge.close()
        self.fake.close()

    def exchange(self, pending, code, token_file):
        self.exchanges.append(code)
        write(token_file, {'client_id': pending['client_id'], 'access_token': 'x', 'refresh_token': 'y',
                           'expires_at': time.time() + 3600, 'scope': ''})

    def saved(self):
        return json.loads(self.config.read_text())


class Speakers(Fixture):
    def test_old_combined_airplay_form_cannot_remove_a_room_without_a_revision(self):
        form = {'source': 'ha', 'rooms': [{'key': 'media_player.kitchen'}],
                'airplay_settings': {'max_volume': 45}}
        before = self.config.read_bytes()
        with self.assertRaises(webui.ApiError) as conflict:
            self.bridge.save_speakers(form)
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(self.config.read_bytes(), before)
        self.bridge.save_speakers({**form, 'revision': self.bridge.speakers()['revision']})
        self.assertEqual(self.saved()['airplay']['max_volume'], 45)
        self.assertEqual(self.saved()['rooms'], [{'entity': 'media_player.kitchen', 'slot': 0}])

    def test_list_marks_shown_hidden_and_non_sonos(self):
        rows = {r['key']: r for r in self.bridge.speakers()['speakers']}
        self.assertEqual([k for k, r in rows.items() if r['shown']], ['media_player.kitchen', 'media_player.patio', 'sim:Spare'])
        self.assertFalse(rows['media_player.den']['shown'])
        self.assertTrue(rows['media_player.kitchen']['sonos'])
        self.assertEqual((rows['media_player.tv']['platform'], rows['media_player.tv']['sonos']), ('webostv', False))
        self.assertTrue(rows['sim:Spare']['simulated'])

    def test_save_keeps_player_identities_and_reloads_players(self):
        write(self.dir / 'players.pid', str(os.getpid()))
        with patch('webui.os.kill') as kill:
            result = self.bridge.save_speakers({'rooms': [
                {'key': 'media_player.patio', 'name': 'Garden'}, {'key': 'media_player.den', 'name': 'Den'},
                {'key': 'sim:Spare'}], 'library_entity': 'media_player.patio'})
        kill.assert_called_once_with(os.getpid(), signal.SIGHUP)
        self.assertTrue(result['applied'])
        config = self.saved()
        # Patio keeps its old position's slot (1), Spare its (2); Kitchen, now hidden, keeps 0
        # reserved, so the newly shown Den takes the first never-used slot.
        self.assertEqual(config['rooms'], [{'entity': 'media_player.patio', 'name': 'Garden', 'slot': 1},
                                           {'entity': 'media_player.den', 'slot': 3},
                                           {'name': 'Spare', 'slot': 2}])
        self.assertEqual(config['player_slots'], {'media_player.kitchen': 0, 'media_player.patio': 1,
                                                  'media_player.den': 3})
        self.assertEqual(config['music_menu'], {'library_entity': 'media_player.patio'})
        self.assertEqual(config['other'], {'kept': True})
        # Shown again later, Kitchen gets its old player back.
        with patch('webui.os.kill'):
            self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen'}], 'library_entity': None})
        self.assertEqual(self.saved()['rooms'], [{'entity': 'media_player.kitchen', 'slot': 0}])
        self.assertNotIn('library_entity', self.saved()['music_menu'])

    def test_save_rejects_bad_input_and_leaves_config_alone(self):
        before = self.config.read_text()
        for payload, message in [
                ({'rooms': [{'key': 'media_player.kitchen', 'name': 'Patio'}, {'key': 'media_player.patio'}]}, 'both named'),
                ({'rooms': [{'key': 'media_player.nope'}]}, 'not a Home Assistant'),
                ({'rooms': [{'key': 'media_player.kitchen'}, {'key': 'media_player.kitchen'}]}, 'once'),
                ({'rooms': [{'key': 'media_player.tv'}], 'library_entity': 'media_player.tv'}, 'Sonos speaker'),
                ({'rooms': [{'key': 'media_player.kitchen', 'name': 'x' * 31}]}, 'characters')]:
            with self.assertRaises(webui.ApiError) as caught:
                self.bridge.save_speakers(payload)
            self.assertIn(message, caught.exception.message)
        self.assertEqual(self.config.read_text(), before)

    def test_room_icons(self):
        rows = {r['key']: r for r in self.bridge.speakers()['speakers']}
        self.assertEqual((rows['media_player.kitchen']['icon'], rows['media_player.kitchen']['custom_icon']), ('kitchen', ''))
        self.assertEqual(rows['media_player.tv']['icon'], 'tvroom')       # guessed from the name
        icons = self.bridge.speakers()['icons']
        self.assertEqual(len(icons), 15)   # one per picture: same-picture rooms are merged
        self.assertIn({'name': 'bedroom', 'label': 'Bedroom'}, icons)
        with self.assertRaises(webui.ApiError):
            self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen', 'icon': 'spaceship'}]})
        self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen', 'icon': 'kitchen'},
                                             {'key': 'media_player.patio', 'icon': 'pool'}]})
        self.assertEqual(self.saved()['rooms'], [{'entity': 'media_player.kitchen', 'slot': 0},   # = guess: not stored
                                                 {'entity': 'media_player.patio', 'icon': 'pool', 'slot': 1}])
        # A same-picture name from an older config reads as its picture.
        self.bridge.update_config(lambda c: c['rooms'][0].update(icon='masterbedroom'))
        kitchen = next(r for r in self.bridge.speakers()['speakers'] if r['key'] == 'media_player.kitchen')
        self.assertEqual((kitchen['icon'], kitchen['custom_icon']), ('bedroom', 'bedroom'))
        self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen', 'icon': 'guestroom'},
                                             {'key': 'media_player.patio', 'icon': 'pool'}]})
        self.assertEqual(self.saved()['rooms'][0], {'entity': 'media_player.kitchen', 'icon': 'bedroom', 'slot': 0})
        # Hidden, Patio keeps its icon; shown again, it comes back.
        self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen', 'icon': ''}]})
        self.assertEqual(self.saved()['room_icons'], {'media_player.patio': 'pool'})
        patio = next(r for r in self.bridge.speakers()['speakers'] if r['key'] == 'media_player.patio')
        self.assertEqual((patio['shown'], patio['icon'], patio['custom_icon']), (False, 'pool', 'pool'))
        self.bridge.save_speakers({'rooms': [{'key': 'media_player.patio', 'icon': patio['custom_icon']}]})
        self.assertEqual(self.saved()['rooms'], [{'entity': 'media_player.patio', 'icon': 'pool', 'slot': 1}])
        self.assertNotIn('room_icons', self.saved())

    def test_no_running_bridge_saves_for_next_start(self):
        result = self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen'}]})
        self.assertFalse(result['applied'])
        self.assertIn('next starts', result['message'])


class Controllers(Fixture):
    def link_log(self, wall, **station):
        lines = [{'t': 0.1, 'event': 'start'}, {'t': 50.0, 'event': 'associated'},
                 {'t': 80.0, 'event': 'cr100-searching', 'reason': 'check-unanswered'},
                 {'t': 81.0, 'event': 'link-heard'},
                 {'t': 100.0, 'event': 'stats', 'wall': wall,
                  'stations': [{'mac': CR, 'associated': True, 'searching': False, 'dozing': False, **station}]}]
        write(self.run_dir / 'link.jsonl', '\n'.join(json.dumps(l) for l in lines) + '\n')
        write(self.run_dir / 'leases', '%d %s 192.168.69.52 * 01:%s\n' % (time.time() + 300, CR, CR))

    def test_status_from_link_log_and_leases(self):
        self.link_log(time.time(), last_heard_s=2.0)
        result = self.bridge.controllers()
        [c] = result['controllers']
        self.assertEqual((c['status'], c['ip'], c['name']), ('connected', '192.168.69.52', 'Controller'))
        self.assertEqual((result['channel'], result['household']), (6, HOUSEHOLD))
        self.assertTrue(result['multi_controller'])
        self.assertEqual([e['event'] for e in c['events']], ['associated', 'cr100-searching', 'link-heard'])
        self.assertAlmostEqual(c['events'][0]['time'], time.time() - 50, delta=2)

    def test_idle_away_and_radio_off(self):
        self.link_log(time.time() - 5, last_heard_s=40.0)
        [c] = self.bridge.controllers()['controllers']
        self.assertEqual(c['status'], 'dozing')
        self.assertGreaterEqual(c['last_heard_s'], 45)   # counted to now, not to the log line
        self.link_log(time.time(), last_heard_s=300.0, associated=False)
        self.assertEqual(self.bridge.controllers()['controllers'][0]['status'], 'away')
        self.link_log(time.time() - 120, last_heard_s=1.0)
        self.assertEqual(self.bridge.controllers()['controllers'][0]['status'], 'radio-off')

    def test_zero_age_poll_and_reassignment_during_status_read(self):
        other, ip = '00:0e:58:11:22:33', '192.168.69.50'
        state = self.bridge.state()
        state['controllers'].append({'mac': other, 'key': '0b' * 16})
        write(self.dir / 'state.json', state)
        self.bridge.controller_registry.neighbours = lambda: ''
        link = {'running': True, 'events': [], 'stations': {
            CR: {'last_heard_s': 0}, other: {'last_heard_s': None}}}
        self.bridge.link_status = lambda: link
        write(self.run_dir / 'leases', f'0 {CR} {ip} * *\n')
        with patch.object(webui, 'read_cr100_status', return_value={'firmware': 'original'}) as read:
            self.bridge.refresh_details()
            read.assert_called_once_with(ip)
        first, second = self.bridge.controllers()['controllers']
        self.assertEqual(first['firmware'], 'original')
        self.assertNotIn('_address', first)
        def reassign(_):
            write(self.run_dir / 'leases', f'0 {other} {ip} * *\n')
            return {'firmware': 'replacement'}
        with patch.object(webui, 'read_cr100_status', side_effect=reassign) as read:
            self.bridge.refresh_details()
            read.assert_called_once_with(ip)
        self.assertNotIn(CR, self.bridge.details)
        first, second = self.bridge.controllers()['controllers']
        self.assertEqual((first['ip'], second['ip']), (None, ip))
        self.assertNotIn('firmware', first)
        self.assertNotIn('firmware', second)
        link['stations'][other]['last_heard_s'] = 0
        with patch.object(webui, 'read_cr100_status', return_value={'firmware': 'replacement'}) as read:
            self.bridge.refresh_details()
            read.assert_called_once_with(ip)
        self.assertEqual(self.bridge.details[other]['firmware'], 'replacement')
        write(self.run_dir / 'leases', f'1 {other} {ip} * *\n')
        with patch.object(webui, 'read_cr100_status') as read:
            self.bridge.refresh_details()
            read.assert_not_called()
        self.assertNotIn(other, self.bridge.details)
        self.assertEqual(self.bridge.leases(), {})

    def test_details_expire_for_display_and_firmware_even_without_another_poll(self):
        self.bridge.controller_registry.neighbours = lambda: ''
        self.bridge.default_cfw = lambda: {}
        self.link_log(time.time(), last_heard_s=0)
        with patch.object(webui, 'read_cr100_status', return_value={'firmware': '24.1-75101'}):
            self.bridge.refresh_details()
        self.assertEqual(self.bridge.controller_firmware(CR)['current_version'], '24.1-75101')
        self.bridge.details[CR]['details_at'] -= webui.DETAILS_TTL
        self.assertIsNone(self.bridge.controller_firmware(CR)['current_version'])
        self.assertNotIn('firmware', self.bridge.controllers()['controllers'][0])
        self.assertNotIn(CR, self.bridge.details)

    def test_schema_and_form_rename_limit_agree_with_validation(self):
        limit = self.bridge.controllers()['max_name_length']
        api = json.loads((webui.STATIC_DIR / 'swagger' / 'openapi.json').read_text())
        name = api['components']['schemas']['ControllerIdentity']['properties']['name']
        self.assertEqual((name['minLength'], name['maxLength']), (1, limit))
        self.bridge.update_config(lambda cfg: cfg.update(controllers={CR: None}))
        self.bridge.rename_controller(CR, 'a' * limit)
        for invalid in ('a' * (limit + 1), [], '  '):
            with self.assertRaises(webui.ApiError) as rejected:
                self.bridge.rename_controller(CR, invalid)
            self.assertEqual(rejected.exception.status, 400)
        self.assertEqual(self.saved()['controllers'][CR]['name'], 'a' * limit)

    def test_pairing_timeline_delivers_each_event_only_to_its_controller(self):
        other = '00:0e:58:11:22:33'
        state = self.bridge.state()
        state['controllers'].append({'mac': other, 'key': '0b' * 16})
        write(self.dir / 'state.json', state)
        names = ('controller-added', 'controller-rekeyed', 'controller-key-confirmed', 'controller-previous-key')
        records = [{'t': i, 'event': name, 'mac': (CR if i % 2 == 0 else other).upper()}
                   for i, name in enumerate(names)]
        records.append({'t': 4, 'event': 'stats', 'wall': time.time(), 'stations': []})
        write(self.run_dir / 'link.jsonl', '\n'.join(map(json.dumps, records)))
        rows = self.bridge.controllers()['controllers']
        for i, row in enumerate(rows):
            self.assertEqual(tuple(item['event'] for item in row['events']), names[i::2])
            self.assertTrue(all(item['mac'] == row['mac'] for item in row['events']))

    def test_several_controllers_and_rename(self):
        write(self.dir / 'state.json', {'household': HOUSEHOLD, 'freq': 2437,
                                        'controllers': [{'mac': CR, 'key': '0a' * 16},
                                                        {'mac': '00:0E:58:11:22:33', 'key': '0b' * 16}]})
        self.bridge.rename_controller(CR.upper(), 'Kitchen remote')
        names = [c['name'] for c in self.bridge.controllers()['controllers']]
        self.assertEqual(names, ['Kitchen remote', 'Controller 2'])
        with self.assertRaises(webui.ApiError):
            self.bridge.rename_controller('00:0e:58:99:99:99', 'Nobody')

    def test_controller_status_and_events_are_independent(self):
        other = '00:0e:58:11:22:33'
        wall = time.time()
        write(self.dir / 'state.json', {'household': HOUSEHOLD, 'freq': 2437,
                                        'controllers': [{'mac': CR, 'key': '0a' * 16}, {'mac': other, 'key': '0b' * 16}]})
        # An old unaddressed station event cannot be attributed with several
        # controllers; a radio-wide outage belongs to both controllers.
        lines = [{'t': 1, 'event': 'associated'},
                 {'t': 2, 'event': 'resumed', 'mac': other.upper()},
                 {'t': 3, 'event': 'radio-reopened'}]
        lines += [{'t': 10 + n, 'event': 'associated', 'mac': CR} for n in range(15)]
        lines.append({'t': 100, 'event': 'stats', 'wall': wall, 'stations': [
            {'mac': CR, 'associated': True, 'searching': False, 'dozing': False, 'last_heard_s': 1},
            {'mac': other, 'associated': False, 'searching': False, 'dozing': False, 'last_heard_s': 300}]})
        write(self.run_dir / 'link.jsonl', '\n'.join(json.dumps(line) for line in lines) + '\n')
        write(self.run_dir / 'leases', '0 %s 192.168.69.50 * *\n0 %s 192.168.69.51 * *\n' % (CR, other))
        result = self.bridge.controllers()
        first, second = result['controllers']
        self.assertTrue(result['multi_controller'])
        self.assertEqual((first['status'], first['ip']), ('connected', '192.168.69.50'))
        self.assertEqual((second['status'], second['ip']), ('away', '192.168.69.51'))
        self.assertEqual(len(first['events']), 12)
        self.assertTrue(all(event.get('mac') == CR for event in first['events']))
        self.assertEqual([event['event'] for event in second['events']], ['resumed', 'radio-reopened'])
        self.assertEqual(second['events'][0]['mac'], other)

    def test_single_controller_list_keeps_legacy_unaddressed_events(self):
        write(self.dir / 'state.json', {'household': HOUSEHOLD, 'freq': 2437,
                                        'controllers': [{'mac': CR, 'key': '0a' * 16}]})
        self.link_log(time.time(), last_heard_s=1)
        [controller] = self.bridge.controllers()['controllers']
        self.assertEqual([event['event'] for event in controller['events']],
                         ['associated', 'cr100-searching', 'link-heard'])

    def test_cr100_status_parsing(self):
        self.assertEqual(webui.parse_uptime('  3:44pm  up  2:12, load average: 0.07'), 2 * 3600 + 12 * 60)
        self.assertEqual(webui.parse_uptime(' 4:40pm  up 32 min, load average'), 32 * 60)
        self.assertEqual(webui.parse_uptime(' up 3 days, 1:05, load'), 3 * 86400 + 3900)
        self.assertEqual([webui.signal_bars(r) for r in (5, 15, 63)], [0, 1, 4])

    def test_export_pairing_includes_credentials_and_names_without_local_bssid(self):
        write(self.dir / 'state.json', {'household': HOUSEHOLD, 'freq': 2437, 'bssid': 'dc:a6:32:e7:3b:0e'})
        with self.assertRaises(webui.ApiError) as caught:
            self.bridge.export_pairing()
        self.assertEqual(caught.exception.status, 400)
        (self.dir / 'state.json').unlink()
        with self.assertRaises(webui.ApiError) as caught:
            self.bridge.export_pairing()
        self.assertEqual(caught.exception.status, 400)

        key = '0123456789abcdef0123456789abcdef'
        write(self.dir / 'state.json', {
            'bssid': 'dc:a6:32:e7:3b:0e', 'uuid': 'RINCON_DCA632E73B0E01400',
            'household': HOUSEHOLD, 'freq': 2437,
            'controllers': [{'mac': CR, 'aid': 1, 'txid': 7, 'time': 100, 'key': key}],
        })
        self.bridge.update_config(lambda c: c.update(controllers={
            CR: {'name': 'Living Room', 'visible_components': ['cr100-bridge']},
        }))
        exported = self.bridge.export_pairing()
        self.assertEqual(exported, {
            'version': 2,
            'household': HOUSEHOLD,
            'freq': 2437,
            'controllers': [{'mac': CR, 'aid': 1, 'txid': 7, 'time': 100, 'key': key, 'name': 'Living Room'}],
        })
        self.assertNotIn('bssid', exported)
        self.assertNotIn('uuid', exported)
        self.assertNotIn('network_key', exported)
        self.assertNotIn('visible_components', exported['controllers'][0])

    def test_import_pairing_binds_local_bssid_preserves_rooms_and_restarts_managed_bridge(self):
        import bridge_service
        key = '0123456789abcdef0123456789abcdef'
        write(self.dir / 'state.json', {
            'bssid': 'dc:a6:32:e7:3b:0e', 'household': HOUSEHOLD,
            'freq': 2462, 'controllers': [{'mac': CR, 'aid': 1, 'txid': 5, 'key': key}],
        })
        self.bridge.rename_controller(CR, 'Den Remote')
        bundle = self.bridge.export_pairing()

        target_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(target_dir, ignore_errors=True))
        target_config = target_dir / 'config.json'
        target_state = target_dir / 'state.json'
        target_run = target_dir / 'run'
        write(target_config, {'rooms': [{'name': 'Garage', 'slot': 0}], 'other': {'local': True}})
        target = webui.Bridge(target_config, target_state, target_run, target_dir / 'players.pid',
                              webui.DataFile(target_dir / 'webui.json'), self.logs.append, managed=True)
        self.addCleanup(target.close)

        commands = []
        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            if cmd[:2] == ['systemctl', 'show']:
                return Mock(stdout='ActiveState=inactive\nResult=success\n')
            return Mock(stdout='')

        with patch.object(bridge_service, 'radio_mac', return_value='DC:A6:32:AA:BB:CC'), \
                patch.object(webui.subprocess, 'run', side_effect=fake_run):
            result = target.import_pairing({'data': bundle})

        self.assertEqual((result['household'], result['channel'], result['bssid'],
                          result['controllers'], result['merged'], result['restarted']),
                         (HOUSEHOLD, 11, 'dc:a6:32:aa:bb:cc', 1, False, True))
        self.assertEqual(target_state.stat().st_mode & 0o777, 0o600)
        saved_state = bridge_service.validate_state(target_state)
        self.assertEqual(saved_state['bssid'], 'dc:a6:32:aa:bb:cc')
        self.assertEqual(saved_state['uuid'], 'RINCON_DCA632AABBCC01400')
        self.assertEqual(saved_state['household'], HOUSEHOLD)
        self.assertNotIn('network_key', saved_state)
        self.assertEqual(saved_state['freq'], 2462)
        self.assertEqual(saved_state['controllers'], [{'mac': CR, 'aid': 1, 'txid': 5, 'key': key}])
        saved_config = json.loads(target_config.read_text())
        self.assertEqual(saved_config['rooms'], [{'name': 'Garage', 'slot': 0}])
        self.assertEqual(saved_config['other'], {'local': True})
        self.assertEqual(saved_config['controllers'], {CR: {'name': 'Den Remote'}})
        self.assertIn(['systemctl', '--no-block', 'restart', 'cr100-bridge.service'], commands)

    def test_import_pairing_merges_controllers_for_same_household(self):
        import bridge_service
        key = '0123456789abcdef0123456789abcdef'
        other = '00:0e:58:aa:bb:cc'
        write(self.dir / 'state.json', {
            'bssid': 'dc:a6:32:e7:3b:0e', 'household': HOUSEHOLD,
            'freq': 2437, 'controllers': [{'mac': CR, 'aid': 4, 'key': key}],
        })
        self.bridge.update_config(lambda c: c.update(controllers={CR: {'name': 'Local Name'}}))
        bundle = {
            'version': 2, 'household': HOUSEHOLD, 'freq': 2437,
            'controllers': [{'mac': CR, 'aid': 1, 'txid': 9, 'key': key, 'name': 'Remote Name'},
                            {'mac': other, 'aid': 2, 'key': '02' * 16, 'name': 'Patio Remote'}],
        }
        with patch.object(bridge_service, 'radio_mac', return_value='dc:a6:32:e7:3b:0e'):
            result = self.bridge.import_pairing({'data': bundle})
            self.assertTrue(result['merged'])
            self.assertEqual(result['controllers'], 2)
            # An independent bridge may export a new controller with an AID already in use locally.
            third = '00:0e:58:dd:ee:ff'
            result2 = self.bridge.import_pairing({
                'version': 2, 'household': HOUSEHOLD, 'freq': 2437,
                'controllers': [{'mac': third, 'aid': 4, 'key': '03' * 16, 'name': 'Bedroom'}],
            })
        self.assertTrue(result2['merged'])
        self.assertEqual(result2['controllers'], 3)
        saved_state = json.loads((self.dir / 'state.json').read_text())
        self.assertEqual(saved_state['controllers'], [
            {'mac': CR, 'aid': 4, 'txid': 9, 'key': key},
            {'mac': other, 'aid': 1, 'key': '02' * 16},
            {'mac': third, 'aid': 2, 'key': '03' * 16},
        ])
        self.assertEqual(self.saved()['controllers'], {
            CR: {'name': 'Local Name'},
            other: {'name': 'Patio Remote'},
            third: {'name': 'Bedroom'},
        })

    def test_import_pairing_rejects_invalid_or_active_pairing_without_changing_files(self):
        import bridge_service
        key = '0123456789abcdef0123456789abcdef'
        write(self.dir / 'state.json', {
            'bssid': 'dc:a6:32:e7:3b:0e', 'household': HOUSEHOLD,
            'freq': 2437, 'controllers': [{'mac': CR, 'aid': 1, 'key': key}],
        })
        state_before = (self.dir / 'state.json').read_bytes()
        config_before = self.config.read_bytes()
        valid = {'version': 2, 'household': HOUSEHOLD, 'freq': 2437,
                 'controllers': [{'mac': CR, 'aid': 1, 'key': key}]}
        for payload in ('not-a-dict', {'data': 'bad'}, {**valid, 'version': 1}, {**valid, 'version': True},
                        {**valid, 'household': 'Other_123'}, {**valid, 'controllers': [{'mac': CR, 'aid': 1}]},
                        {**valid, 'controllers': [{'mac': CR, 'key': '01'}]},
                        {**valid, 'freq': 2417}, {**valid, 'controllers': []},
                        {**valid, 'controllers': [{'mac': CR, 'key': key, 'name': 'x' * 31}]}):
            with self.subTest(payload=payload), self.assertRaises(webui.ApiError) as caught:
                self.bridge.import_pairing({'data': payload} if isinstance(payload, dict) and 'data' not in payload else payload)
            self.assertEqual(caught.exception.status, 400)
        with patch.object(self.bridge, 'pairing_status', return_value={'available': True, 'running': True, 'failed': False}), \
                patch.object(bridge_service, 'radio_mac', return_value='dc:a6:32:e7:3b:0e'):
            with self.assertRaises(webui.ApiError) as caught:
                self.bridge.import_pairing({'data': valid})
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual((self.dir / 'state.json').read_bytes(), state_before)
        self.assertEqual(self.config.read_bytes(), config_before)


class Spotify(Fixture):
    def test_oauth_exchange_and_sign_out_hold_credential_lock(self):
        import spotify_client
        _, token_file = self.bridge.spotify_settings()
        events = []
        @contextlib.contextmanager
        def locked(path):
            self.assertEqual(Path(path), token_file)
            events.append('lock')
            yield
            events.append('unlock')
        pending = {'client_id': 'client', 'redirect_uri': 'http://127.0.0.1/callback', 'verifier': 'verifier'}
        with patch.object(spotify_client, 'token_file_lock', side_effect=locked), \
                patch.object(spotify_client, '_json_request', side_effect=lambda *a, **k: events.append('exchange') or {}), \
                patch.object(spotify_client, 'save_token_response', side_effect=lambda *a, **k: events.append('save')):
            webui.default_token_exchange(pending, 'code', token_file)
        self.assertEqual(events, ['lock', 'exchange', 'save', 'unlock'])
        events.clear()
        with patch.object(spotify_client, 'token_file_lock', side_effect=locked), \
                patch.object(spotify_client, 'write_token_file', side_effect=lambda *a, **k: events.append('sign-out')):
            self.bridge.spotify_sign_out()
        self.assertEqual(events, ['lock', 'sign-out', 'unlock'])

    def test_sign_in_round_trip(self):
        self.assertFalse(self.bridge.spotify()['authorized'])
        url = self.bridge.spotify_begin()['url']
        self.assertIn('code_challenge_method=S256', url)
        state = self.bridge.spotify_pending['state']
        with self.assertRaises(webui.ApiError) as caught:
            self.bridge.spotify_finish('http://127.0.0.1:8888/callback?code=abc&state=wrong')
        self.assertIn('different sign-in', caught.exception.message)
        self.bridge.spotify_finish('http://127.0.0.1:8888/callback?code=abc&state=' + state)
        self.assertEqual(self.exchanges, ['abc'])
        status = self.bridge.spotify()
        self.assertTrue(status['authorized'])
        self.assertEqual(status['account'], {'name': 'Dee', 'plan': 'premium'})
        revision = status['account_revision']
        self.assertTrue(revision)
        self.assertEqual(revision, self.bridge.spotify()['account_revision'])
        self.assertNotIn(self.data.values['spotify_grant'], json.dumps(status))
        self.bridge.spotify_begin()
        self.bridge.spotify_finish('?code=new&state=' + self.bridge.spotify_pending['state'])
        self.assertNotEqual(revision, self.bridge.spotify()['account_revision'])
        self.bridge.spotify_sign_out()
        self.assertFalse(self.bridge.spotify()['authorized'])
        self.assertIsNone(self.bridge.spotify()['account_revision'])

    def test_declined_and_settings(self):
        self.bridge.spotify_begin()
        with self.assertRaises(webui.ApiError) as caught:
            self.bridge.spotify_finish('http://127.0.0.1:8888/callback?error=access_denied&state=x')
        self.assertIn('declined', caught.exception.message)
        with self.assertRaises(webui.ApiError):
            self.bridge.save_spotify({'client_id': 'not-an-id', 'name': 'Spotify', 'enabled': True})
        self.bridge.save_spotify({'client_id': 'b' * 32, 'name': 'Tunes', 'enabled': False})
        settings = self.saved()['spotify_music_service']
        self.assertEqual((settings['client_id'], settings['name'], settings['enabled']), ('b' * 32, 'Tunes', False))
        self.assertEqual(settings['token_file'], 'spotify-token.json')


class HomeAssistantSettings(Fixture):
    def test_status_test_and_save(self):
        status = self.bridge.home_assistant()
        self.assertTrue(status['connected'])
        self.assertEqual(status['media_players'], 4)
        self.assertTrue(self.bridge.test_home_assistant(self.fake.url, fake_ha.TOKEN)['ok'])
        bad = self.bridge.test_home_assistant(self.fake.url, 'wrong-token')
        self.assertFalse(bad['ok'])
        self.assertIn('rejected', bad['message'])
        with self.assertRaises(webui.ApiError):
            self.bridge.save_home_assistant('not a url', '')
        rejected = threading.Event()
        def log(record):
            self.logs.append(record)
            if record.get('event') == 'ha-auth-failed': rejected.set()
        self.bridge.log = log
        self.bridge.save_home_assistant(self.fake.url + '/', 'new-token')
        self.assertTrue(rejected.wait(3))
        self.assertIn('rejected', self.bridge.home_assistant()['error'])
        self.assertEqual((self.dir / 'ha-token').read_text().strip(), 'new-token')
        self.assertEqual(self.saved()['home_assistant']['url'], self.fake.url)
        self.assertEqual(oct((self.dir / 'ha-token').stat().st_mode & 0o777), '0o600')


class SpeakerSource(Fixture):
    """Switching the controller's rooms between Home Assistant and Sonos (fake_sonos.py)."""
    KITCHEN, BEDROOM = 'RINCON_000E58AAAAAA01400', 'RINCON_000E58CCCCCC01400'

    def setUp(self):
        super().setUp()
        import fake_sonos
        self.sonos = fake_sonos.FakeHousehold()
        self.sonos.add(self.KITCHEN, 'Kitchen')
        self.sonos.add(self.BEDROOM, 'Bedroom').transport = 'PLAYING'
        self.host = self.sonos.players[self.KITCHEN].base[len('http://'):]
        self.addCleanup(self.sonos.close)

    def test_sonos_settings_are_checked_tested_and_saved(self):
        for bad in ('http://x', 'a b; rm', ['ok'] * 17):
            with self.assertRaises(webui.ApiError):
                self.bridge.save_sonos(bad)
        self.assertIn('Found 2 Sonos speakers: Bedroom, Kitchen.', self.bridge.test_sonos(self.host)['message'])
        self.assertFalse(self.bridge.test_sonos('127.0.0.1:9')['ok'])
        result = self.bridge.save_sonos(self.host + ', ')
        self.assertFalse(result['applied'])   # Home Assistant is still the source
        self.assertEqual(self.saved()['sonos'], {'hosts': [self.host]})
        self.assertEqual(self.bridge.sonos()['speakers'], ['Bedroom', 'Kitchen'])

    def test_superseded_discovery_cannot_publish_or_block_a_new_host_or_live_test(self):
        from concurrent.futures import ThreadPoolExecutor
        old, new, test = '192.0.2.1', '192.0.2.2', '192.0.2.3'
        self.bridge.save_sonos([old])
        waiting, release = threading.Event(), threading.Event()
        def discover(hosts, timeout, discover_fallback):
            host = hosts[0]
            self.assertEqual(discover_fallback, host != test)
            if host == old:
                waiting.set()
                self.assertTrue(release.wait(4))
            return host, [(host, [host])], {host: {'name': host, 'base': 'http://' + host}}
        with (patch('sonos_upnp.household', side_effect=discover) as lookup,
              patch('webui.sonos_playing', return_value=('idle', None)), ThreadPoolExecutor(3) as pool):
            pending = pool.submit(self.bridge.sonos_household)
            self.assertTrue(waiting.wait(2))
            try:
                self.bridge.save_sonos([new])
                current = pool.submit(self.bridge.sonos_household).result(timeout=2)
                self.assertEqual(current['zones'][0]['name'], new)
                self.assertIn(test, pool.submit(self.bridge.test_sonos, [test]).result(timeout=2)['message'])
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2), current)
            self.assertEqual(self.bridge.sonos_household(), current)
            self.assertEqual(self.bridge.sonos_known(), current)
            self.assertEqual(lookup.call_count, 3)

    def test_reselecting_the_original_host_also_invalidates_a_pending_response(self):
        self.bridge.save_sonos(['192.0.2.1'])
        responses = [{'zones': ['old']}, {'zones': ['new']}]
        def discover(*args, **kwargs):
            if len(responses) == 2:
                self.bridge.save_sonos(['192.0.2.2'])
                self.bridge.save_sonos(['192.0.2.1'])
            return responses.pop(0)
        with patch.object(self.bridge, '_read_sonos_household', side_effect=discover):
            self.assertEqual(self.bridge.sonos_household()['zones'], ['new'])
            self.assertEqual(self.bridge.sonos_known()['zones'], ['new'])

    def test_multicast_failure_reports_unavailable_for_status_and_music_services(self):
        self.bridge.update_config(lambda cfg: cfg.update(backend='sonos', rooms=[]))
        self.bridge.smapi_discover = Mock()
        with patch('sonos_upnp.household', side_effect=OSError('Network unreachable')) as lookup:
            unavailable = self.bridge.sonos()
            self.assertFalse(unavailable['connected'])
            self.assertIn('Network unreachable', unavailable['error'])
            result = self.bridge.music_services()
            self.assertEqual(result['services'], [])
            self.assertTrue(result['error'])
            self.bridge.smapi_discover.assert_not_called()
            lookup.assert_called_once()

    def test_overlapping_switches_stash_the_original_source_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.bridge.save_sonos([self.host])
        self.bridge.save_speakers({'rooms': [{'key': 'media_player.patio'}], 'library': 'media_player.patio'})
        original = self.saved()
        ready = threading.Barrier(2, timeout=5)
        listing = self.bridge.listing
        def discover(source):
            speakers = listing(source)
            ready.wait()
            return speakers
        with patch.object(self.bridge, 'listing', discover), patch.object(self.bridge, 'reload_players') as reload:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(self.bridge.switch_source, ['sonos', 'sonos']))
            reload.assert_called_once()
        self.bridge.switch_source('ha')
        self.assertTrue(self.bridge.ha.connected.wait(5))
        for field in ('rooms', 'music_menu'):
            self.assertEqual(self.saved()[field], original[field])

    def test_speaker_save_rejects_a_switch_during_discovery_and_a_stale_form(self):
        self.bridge.save_sonos([self.host])
        listing = self.bridge.listing
        def discover(source):
            speakers = listing(source)
            if source == 'ha': self.bridge.switch_source('sonos')
            return speakers
        payload = {'rooms': [], 'airplay_settings': {'enabled': False}}
        with patch.object(self.bridge, 'listing', discover), self.assertRaises(webui.ApiError) as error:
            self.bridge.save_speakers(payload)
        self.assertEqual(error.exception.status, 409)
        switched = self.saved()
        self.assertEqual(switched['backend'], 'sonos')
        self.assertEqual(len(switched['rooms']), 2)
        self.assertNotIn('airplay', switched)
        with self.assertRaises(webui.ApiError) as error:
            self.bridge.save_speakers({**payload, 'source': 'ha'})
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.saved(), switched)

    def test_switching_sets_rooms_aside_and_brings_them_back(self):
        ha_rooms = self.saved()['rooms']
        ha_settings = self.saved()['home_assistant']
        self.bridge.save_sonos([self.host])
        with self.assertRaises(webui.ApiError):
            self.bridge.switch_source('spotify')
        with patch('webui.os.kill'):
            self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen'}, {'key': 'media_player.patio'}],
                                       'library_entity': 'media_player.patio'})
            ha_rooms = self.saved()['rooms']
            self.bridge.switch_source('sonos')
        config = self.saved()
        self.assertEqual(config['backend'], 'sonos')
        self.assertEqual(config['home_assistant'], ha_settings)  # player hub can still read HA credentials
        self.assertEqual([(r['backend'], r['id']) for r in config['rooms']],
                         [('sonos', self.KITCHEN), ('sonos', self.BEDROOM)])   # every Sonos speaker, first time
        self.assertEqual(config['stashed_sources']['ha'], {'rooms': ha_rooms,
                                                           'music_menu': {'library_entity': 'media_player.patio'}})
        self.assertNotIn('music_menu', config)
        ha_slots = {r['entity']: r['slot'] for r in ha_rooms}
        self.assertEqual({k: v for k, v in config['player_slots'].items() if k in ha_slots}, ha_slots)
        self.assertFalse({r['slot'] for r in config['rooms']} & set(ha_slots.values()))   # Sonos takes unused slots
        listed = self.bridge.speakers()
        rows = {r['key']: r for r in listed['speakers']}
        self.assertEqual((listed['source'], listed['source_connected']), ('sonos', True))
        bedroom = rows['sonos:' + self.BEDROOM]
        self.assertEqual((bedroom['name'], bedroom['shown'], bedroom['state'], bedroom['sub']),
                         ('Bedroom', True, 'playing', '127.0.0.1'))
        # Rename one, hide the other, read the Music menu from it.
        with patch('webui.os.kill'):
            self.bridge.save_speakers({'rooms': [{'key': 'sonos:' + self.BEDROOM, 'name': 'Den'}],
                                       'revision': listed['revision'],
                                       'library': 'sonos:' + self.BEDROOM})
        config = self.saved()
        self.assertEqual(config['rooms'], [{'backend': 'sonos', 'id': self.BEDROOM, 'name': 'Den',
                                            'last_known_name': 'Bedroom',
                                            'slot': config['player_slots']['sonos:' + self.BEDROOM]}])
        self.assertEqual(config['music_menu'], {'library': {'backend': 'sonos', 'id': self.BEDROOM}})
        with self.assertRaises(webui.ApiError):   # a Home Assistant speaker is not on offer now
            self.bridge.save_speakers({'rooms': [{'key': 'media_player.kitchen'}]})
        self.assertEqual(self.bridge.overview()['source'], 'Sonos')
        # Back to Home Assistant: its rooms and library return; Sonos's are kept aside.
        with patch('webui.os.kill'):
            self.bridge.switch_source('ha')
        config = self.saved()
        self.assertEqual((config['backend'], config['rooms']), ('ha', ha_rooms))
        self.assertEqual(config['music_menu'], {'library_entity': 'media_player.patio'})
        self.assertEqual(config['stashed_sources']['sonos']['music_menu'],
                         {'library': {'backend': 'sonos', 'id': self.BEDROOM}})
        # The players read the same config.
        names, refs, _, connected = zoneplayers.load_rooms(self.config, lambda record: None)
        try:
            self.assertEqual(refs, [('ha', 'media_player.kitchen'), ('ha', 'media_player.patio')])
        finally:
            for backend in connected.values(): backend.close()


class Http(Fixture):
    def setUp(self):
        super().setUp()
        self.auth = webui.Auth(self.data)
        self.server = webui.Server(('127.0.0.1', 0), webui.make_handler(self.bridge, self.auth, self.logs.append))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        super().tearDown()

    def call(self, method, path, body=None, header=True, host=None):
        c = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=10)
        headers = {'Content-Type': 'application/json'}
        if header: headers['X-Bridge'] = '1'
        if host is not None: headers['Host'] = host
        if self.cookie: headers['Cookie'] = self.cookie
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        data = r.read()
        cookie = r.getheader('Set-Cookie')
        if cookie: self.cookie = cookie.split(';')[0]
        c.close()
        return r.status, (json.loads(data) if r.getheader('Content-Type') == 'application/json' else data)

    def test_offline_preferred_library_is_visible_retained_on_omission_and_clearable(self):
        self.cookie = webui.SESSION_COOKIE + '=' + self.auth.new_session()
        path = '/api/speakers'
        a, b = 'sonos:RINCON_A', 'sonos:RINCON_B'
        both = {a: 'Kitchen', b: 'Den'}
        write(self.config, {'backend': 'sonos', 'sonos': {'hidden': [], 'library_id': 'RINCON_B'},
                            'rooms': [], 'music_menu': {'other': True}})
        self.bridge.sonos_household = lambda: {'error': None, 'zones': [{
            'uuid': 'RINCON_A', 'name': 'Kitchen', 'base': 'http://127.0.0.1:1400',
            'state': 'idle', 'playing': None, 'group': []}]}
        def network(rooms):
            self.bridge.update_config(lambda cfg: self.bridge.reconcile_sonos_rooms(cfg, rooms))
        network(both)
        network({a: 'Kitchen'})
        view = self.call('GET', path)[1]
        self.assertEqual((view['library'], view['preferred_library']), (None, b))
        form = {'source': 'sonos', 'revision': view['revision'], 'rooms': [{'key': a, 'name': 'Breakfast'}]}
        for invalid in (False, 0, [], 'sonos:RINCON_UNKNOWN'):
            self.assertEqual(self.call('PUT', path, {**form, 'library': invalid})[0], 400)
        status, saved = self.call('PUT', path, form)
        self.assertEqual(status, 200, saved)
        self.assertEqual((saved['library'], saved['preferred_library']), (None, b))
        self.assertEqual(self.saved()['sonos']['library_id'], 'RINCON_B')
        network(both)
        self.assertEqual(self.saved()['music_menu']['library'], {'backend': 'sonos', 'id': 'RINCON_B'})
        network({a: 'Kitchen'})
        view = self.call('GET', path)[1]
        status, cleared = self.call('PUT', path, {**form, 'revision': view['revision'], 'library': None})
        self.assertEqual(status, 200, cleared)
        self.assertIsNone(cleared['preferred_library'])
        self.assertNotEqual(cleared['revision'], view['revision'])
        self.assertNotIn('library_id', self.saved()['sonos'])
        network(both)
        self.assertEqual(self.saved()['music_menu'], {'other': True})
        self.assertIsNone(self.call('GET', path)[1]['preferred_library'])

    def test_setup_login_and_guards(self):
        self.assertEqual(self.call('GET', '/api/session')[1],
                         {'authenticated': False, 'password_set': False, 'password_disabled': False})
        self.assertEqual(self.call('GET', '/api/speakers')[0], 401)
        self.assertEqual(self.call('POST', '/api/setup', {'password': 'short'})[0], 400)
        self.assertEqual(self.call('POST', '/api/setup', {'password': 'long enough'}, header=False)[0], 403)
        self.assertEqual(self.call('POST', '/api/setup', {'password': 'long enough'})[0], 200)
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)
        self.assertEqual(self.call('POST', '/api/setup', {'password': 'another one'})[0], 409)
        self.call('POST', '/api/logout')
        self.assertEqual(self.call('GET', '/api/speakers')[0], 401)
        self.assertEqual(self.call('POST', '/api/login', {'password': 'wrong one'})[0], 401)
        self.assertEqual(self.call('POST', '/api/login', {'password': 'long enough'})[0], 200)
        self.assertEqual(self.call('GET', '/api/overview')[1]['home_assistant'], True)
        self.assertNotIn('long enough', (self.dir / 'webui.json').read_text())
        self.assertEqual(oct((self.dir / 'webui.json').stat().st_mode & 0o777), '0o600')

    def test_radio_patch_keeps_controller_quality_change_from_another_writer(self):
        from radio_management import RadioManagement, state_paths
        from radio_store import RadioStore
        self.auth.disable_password()
        self.bridge._radio_management = RadioManagement(self.config)
        first = self.call('GET', '/api/radio')[1]['settings']
        self.assertEqual(first['quality'], 'auto')
        controller = RadioStore(state_paths(self.config)[0])
        controller.update_settings({'quality': 'low'})
        status, result = self.call('PUT', '/api/radio', {'settings': {'show_podcasts': False}})
        self.assertEqual(status, 200)
        self.assertEqual(result['settings'], {**first, 'quality': 'low', 'show_podcasts': False})
        self.assertEqual(controller.settings(), result['settings'])

    def alarm_services(self):
        from alarms import AlarmProviderRegistry, AlarmService
        from test_alarms import Clock, Player, Provider
        self.auth.disable_password()
        clock, player, provider = Clock(), Player(), Provider()
        registry = AlarmProviderRegistry()
        registry.register('radio', provider)
        path = self.dir / 'alarms.sqlite'
        self.bridge._alarm_management = AlarmService(path, providers=registry, clock=clock, log=self.logs.append)
        scheduler = AlarmService(path, providers=registry, executor=player.executor(), clock=clock, log=self.logs.append)
        self.addCleanup(scheduler.close)
        return scheduler, clock, player, provider

    def test_alarm_snapshot_and_occurrence_controls_are_bound_to_the_reviewed_run(self):
        scheduler, clock, player, provider = self.alarm_services()
        alarm = scheduler.save({'time': '12:00:00', 'room': 'media_player.kitchen',
                                'media_ref': {'provider': 'radio', 'content_id': 'station:s1'}})
        other = scheduler.save({'time': '13:00:00', 'room': alarm['room'], 'media_ref': alarm['media_ref']})
        clock.advance(10)
        scheduler.tick()
        with patch.object(provider, 'sources', wraps=provider.sources) as sources:
            code, view = self.call('GET', '/api/alarms')
            self.assertEqual(code, 200, view)
            sources.assert_called_once_with()
        self.assertTrue(view['sources'])
        self.assertTrue(all(room['udn'] for room in view['rooms']))
        current = next(a for a in view['alarms'] if a['id'] == alarm['id'])
        run = current['active_run']
        self.assertEqual((current['run_id'], run['id'], run['room']), (run['id'], player.current[alarm['room']], alarm['room']))
        review = {'id': current['id'], 'revision': current['revision'], 'run_id': run['id'], 'room': run['room']}
        for action in ('snooze', 'stop'):
            for change, expected in (({'run_id': None}, 400), ({'id': None}, 400), ({'revision': None}, 400),
                                     ({'id': other['id']}, 409), ({'run_id': 'later'}, 409),
                                     ({'room': 'media_player.patio'}, 409), ({'revision': 8}, 409)):
                with self.subTest(action=action, change=change):
                    status, result = self.call('POST', '/api/alarms/' + action, {**review, **change})
                    self.assertEqual(status, expected, result)
        self.assertEqual(scheduler.store.commands(), [])
        for action, expected in (('snooze', 'snoozed'), ('stop', 'stopped')):
            status, command = self.call('POST', '/api/alarms/' + action, review)
            self.assertEqual(status, 200, command)
            self.assertEqual((command['alarm_id'], command['expected_revision'], command['run_id']),
                             (alarm['id'], alarm['revision'], run['id']))
            scheduler.tick()
            self.assertEqual(scheduler.store.run(run['id'])['status'], expected)

    def test_alarm_edits_delete_and_queued_test_require_the_displayed_revision(self):
        scheduler, clock, player, provider = self.alarm_services()
        url = '/api/alarms'
        status, saved = self.call('PUT', url, {'room': 'media_player.kitchen', 'time': '07:30:59',
            'duration': None, 'volume': 5, 'media_ref': {'provider': 'radio', 'content_id': 'station:s1'}})
        self.assertEqual(status, 200, saved)
        review = {key: saved['alarm'][key] for key in ('id', 'revision', 'room')}
        for action in ('test', 'delete'):
            self.assertEqual(self.call('POST', url + '/' + action, {'id': review['id']})[0], 400)
        self.assertEqual(self.call('PUT', url, {'id': review['id'], 'volume': 90})[0], 400)
        status, command = self.call('POST', url + '/test', review)
        self.assertEqual(status, 200, command)
        self.assertEqual(command['expected_revision'], review['revision'])
        status, changed = self.call('PUT', url, {**review, 'room': 'media_player.patio', 'volume': 90})
        self.assertEqual(status, 200, changed)
        self.assertEqual((changed['alarm']['time'], changed['alarm']['duration']), ('07:30:59', None))
        scheduler.tick()
        self.assertEqual(player.events, [])
        for action in ('test', 'delete'):
            self.assertEqual(self.call('POST', url + '/' + action, review)[0], 409)
        self.assertEqual(self.call('PUT', url, review)[0], 409)
        self.assertEqual(scheduler.list()[0]['volume'], 90)
        self.assertEqual(self.call('POST', url + '/delete', changed['alarm']), (200, {'deleted': True}))
        self.assertEqual(scheduler.list(), [])

    def test_static_files_and_traversal(self):
        status, body = self.call('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'soft', body)   # the soft-key bar
        self.assertEqual(self.call('GET', '/static/app.js')[0], 200)
        self.assertEqual(self.call('GET', '/static/../webui.py')[0], 404)
        self.assertEqual(self.call('GET', '/static/%2e%2e/webui.py')[0], 404)

    def test_host_header_is_checked_for_api_and_static_routes(self):
        for path in ('/api/session', '/'):
            with self.subTest(path=path):
                status, body = self.call('GET', path, host='evil.example')
                self.assertEqual(status, 421)
                self.assertIn('error', body)
                for host in ('10.0.0.170:8080', 'localhost:8080', '[::1]:8080',
                             webui.socket.gethostname(), webui.socket.gethostname() + '.local'):
                    self.assertEqual(self.call('GET', path, host=host)[0], 200, host)
        for host in ('localhost@evil.example', 'localhost:bad', 'localhost/evil.example'):
            self.assertEqual(self.call('GET', '/api/session', host=host)[0], 421, host)

    def test_setup_is_atomic(self):
        second_entered = threading.Event()
        results, calls = [], []
        original = self.auth.set_password
        def set_password(password):
            calls.append(password)
            if len(calls) == 2: second_entered.set()
            second_entered.wait(.15)
            original(password)
        def setup(password):
            results.append(self.call('POST', '/api/setup', {'password': password})[0])
        with patch.object(self.auth, 'set_password', side_effect=set_password):
            threads = [threading.Thread(target=setup, args=(password,))
                       for password in ('first password', 'second password')]
            for thread in threads: thread.start()
            for thread in threads: thread.join(5)
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(len(calls), 1)

    def test_login_limiter_returns_429_before_checking_password(self):
        with patch.object(self.auth, 'check', return_value=False) as check:
            for _ in range(5):
                self.assertEqual(self.call('POST', '/api/login', {'password': 'wrong'})[0], 401)
            self.assertEqual(self.call('POST', '/api/login', {'password': 'wrong'})[0], 429)
        self.assertEqual(check.call_count, 5)

    def test_password_change_keeps_only_callers_session(self):
        self.call('POST', '/api/setup', {'password': 'long enough'})
        caller = self.cookie.split('=', 1)[1]
        other = self.auth.new_session()
        self.assertEqual(self.call('POST', '/api/password', {'current': 'long enough',
                                                            'password': 'new password'})[0], 200)
        self.assertTrue(self.auth.valid(caller))
        self.assertFalse(self.auth.valid(other))

    def test_setup_without_password(self):
        self.assertEqual(self.call('POST', '/api/setup', {'disable_password': 'yes'})[0], 400)
        self.assertEqual(self.call('POST', '/api/setup', {'disable_password': True}, header=False)[0], 403)
        status, body = self.call('POST', '/api/setup', {'disable_password': True})
        self.assertEqual(status, 200)
        self.assertEqual(body, {'authenticated': True, 'password_disabled': True})
        self.assertEqual(self.call('GET', '/api/session')[1],
                         {'authenticated': True, 'password_set': False, 'password_disabled': True})
        self.cookie = None
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)
        self.assertEqual(self.call('POST', '/api/setup', {'password': 'long enough'})[0], 409)
        self.assertEqual(self.call('POST', '/api/logout')[1],
                         {'authenticated': True, 'password_disabled': True})
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)
        # Controller API routes still require a bearer token even when web UI password is disabled.
        self.assertEqual(self.call('GET', '/api/v1/controllers')[0], 401)
        stored = json.loads((self.dir / 'webui.json').read_text())
        self.assertEqual(stored.get('password_disabled'), True)
        self.assertNotIn('password', stored)
        self.assertEqual(oct((self.dir / 'webui.json').stat().st_mode & 0o777), '0o600')
        reloaded = webui.Auth(webui.DataFile(self.dir / 'webui.json'))
        self.assertTrue(reloaded.password_disabled)
        self.assertFalse(reloaded.password_set)
        self.assertTrue(reloaded.valid(None))

    def test_disable_and_reenable_password_on_existing_system(self):
        self.call('POST', '/api/setup', {'password': 'long enough'})
        other = self.auth.new_session()
        self.assertEqual(self.call('POST', '/api/password', {'disable': 'yes'})[0], 400)
        self.assertEqual(self.call('POST', '/api/password', {'current': 'wrong one', 'disable': True})[0], 400)
        status, body = self.call('POST', '/api/password', {'current': 'long enough', 'disable': True})
        self.assertEqual(status, 200)
        self.assertTrue(body['password_disabled'])
        stored = json.loads((self.dir / 'webui.json').read_text())
        self.assertTrue(stored.get('password_disabled'))
        self.assertNotIn('password', stored)

        self.cookie = None
        self.assertEqual(self.call('GET', '/api/session')[1],
                         {'authenticated': True, 'password_set': False, 'password_disabled': True})
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)
        self.assertEqual(self.call('POST', '/api/password', {'disable': True})[0], 200)

        # Re-enabling a password requires no current password and signs in the caller.
        self.assertEqual(self.call('POST', '/api/password', {'password': 'short'})[0], 400)
        status, body = self.call('POST', '/api/password', {'password': 'new password'})
        self.assertEqual(status, 200)
        self.assertFalse(body['password_disabled'])
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)
        self.assertFalse(self.auth.valid(other))

        saved_cookie = self.cookie
        self.cookie = None
        self.assertEqual(self.call('GET', '/api/session')[1],
                         {'authenticated': False, 'password_set': True, 'password_disabled': False})
        self.assertEqual(self.call('GET', '/api/speakers')[0], 401)
        self.assertEqual(self.call('POST', '/api/login', {'password': 'new password'})[0], 200)
        self.cookie = saved_cookie
        self.assertEqual(self.call('GET', '/api/speakers')[0], 200)

    def test_password_change_revokes_a_concurrent_verified_login(self):
        self.call('POST', '/api/setup', {'password': 'long enough'})
        caller = self.cookie.split('=', 1)[1]
        verified, release, changed = threading.Event(), threading.Event(), threading.Event()
        original, results = self.auth.login, []
        def login(password, address):
            accepted = original(password, address)
            verified.set(); release.wait(3)
            return accepted
        def sign_in(): results.append(self.call('POST', '/api/login', {'password': 'long enough'})[0])
        def change():
            results.append(self.call('POST', '/api/password', {'current': 'long enough',
                                                              'password': 'new password'})[0])
            changed.set()
        threads = [threading.Thread(target=sign_in), threading.Thread(target=change)]
        with patch.object(self.auth, 'check', return_value=True), \
                patch.object(self.auth, 'set_password'), patch.object(self.auth, 'login', side_effect=login):
            try:
                threads[0].start(); self.assertTrue(verified.wait(2))
                threads[1].start(); changed.wait(.25)
            finally:
                release.set()
                for thread in threads:
                    if thread.ident is not None: thread.join(5)
        self.assertEqual(results, [200, 200])
        self.assertEqual(set(self.auth.sessions), {caller})

    def test_non_ascii_spotify_state_is_a_bad_request(self):
        self.call('POST', '/api/setup', {'password': 'long enough'})
        self.bridge.spotify_begin()
        status, _ = self.call('POST', '/api/spotify/finish', {'address':
                            'http://127.0.0.1:8888/callback?code=abc&state=%C3%A9'})
        self.assertEqual(status, 400)
        self.assertEqual(self.exchanges, [])

    def test_unexpected_error_is_logged_without_exposing_details(self):
        self.call('POST', '/api/setup', {'password': 'long enough'})
        with patch.object(self.bridge, 'overview', side_effect=RuntimeError('PRIVATE_DETAIL')):
            status, body = self.call('GET', '/api/overview')
        self.assertEqual(status, 500)
        self.assertEqual(body, {'error': 'Something went wrong on the bridge. Check its log.'})
        self.assertIn('PRIVATE_DETAIL', repr(self.logs))

    def test_controller_network_is_refused(self):
        handler = webui.make_handler(self.bridge, self.auth, self.logs.append)
        probe = handler.__new__(handler)
        for address, allowed in [('192.168.69.52', False), ('192.168.1.20', True), ('::ffff:192.168.69.60', False)]:
            probe.client_address = (address, 1234)
            self.assertEqual(probe.allowed_client(), allowed, address)

    def test_pairing_export_and_import_routes_require_auth_and_round_trip(self):
        import bridge_service
        self.assertEqual(self.call('POST', '/api/controllers/pairing/export', {})[0], 401)
        self.assertEqual(self.call('POST', '/api/controllers/pairing/import', {'data': {}})[0], 401)
        self.call('POST', '/api/setup', {'password': 'long enough'})
        self.assertEqual(self.call('POST', '/api/controllers/pairing/export', {}, header=False)[0], 403)
        self.assertEqual(self.call('POST', '/api/controllers/pairing/import', {'data': {}}, header=False)[0], 403)

        key = 'fedcba9876543210fedcba9876543210'
        write(self.dir / 'state.json', {
            'bssid': 'dc:a6:32:e7:3b:0e', 'household': HOUSEHOLD,
            'freq': 2412, 'controllers': [{'mac': CR, 'aid': 2, 'key': key}],
        })
        self.bridge.rename_controller(CR, 'Kitchen')
        status, exported = self.call('POST', '/api/controllers/pairing/export', {})
        self.assertEqual(status, 200)
        self.assertEqual(exported['household'], HOUSEHOLD)

        (self.dir / 'state.json').unlink()
        with patch.object(bridge_service, 'radio_mac', return_value='dc:a6:32:11:22:33'):
            status, imported = self.call('POST', '/api/controllers/pairing/import', {'data': exported})
        self.assertEqual(status, 200)
        self.assertEqual((imported['household'], imported['channel'], imported['bssid'], imported['controllers']),
                         (HOUSEHOLD, 1, 'dc:a6:32:11:22:33', 1))
        saved = json.loads((self.dir / 'state.json').read_text())
        self.assertEqual((saved['bssid'], saved['household'], saved['controllers'][0]['key']),
                         ('dc:a6:32:11:22:33', HOUSEHOLD, key))


class LoginLimiter(unittest.TestCase):
    def test_expiry_success_and_address_independence(self):
        with tempfile.TemporaryDirectory() as directory:
            auth = webui.Auth(webui.DataFile(Path(directory) / 'auth.json'))
            with patch.object(auth, 'check', return_value=False), patch('webui.time.monotonic', return_value=100):
                for _ in range(5): self.assertFalse(auth.login('wrong', 'one'))
                with self.assertRaises(webui.ApiError) as failure: auth.login('wrong', 'one')
                self.assertEqual(failure.exception.status, 429)
                self.assertFalse(auth.login('wrong', 'two'))
            with patch.object(auth, 'check', return_value=True), patch('webui.time.monotonic', return_value=160):
                self.assertTrue(auth.login('correct', 'one'))
            with patch.object(auth, 'check', return_value=False), patch('webui.time.monotonic', return_value=161):
                for _ in range(5): self.assertFalse(auth.login('wrong', 'one'))
                with self.assertRaises(webui.ApiError): auth.login('wrong', 'one')

    def test_old_failures_expire_and_table_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            auth = webui.Auth(webui.DataFile(Path(directory) / 'auth.json'))
            with patch.object(auth, 'check', return_value=False), patch('webui.time.monotonic', return_value=100):
                for _ in range(4): self.assertFalse(auth.login('wrong', 'one'))
            with patch.object(auth, 'check', return_value=False), patch('webui.time.monotonic', return_value=161):
                for _ in range(4): self.assertFalse(auth.login('wrong', 'one'))
                for address in range(webui.MAX_LOGIN_CLIENTS + 1): auth.login('wrong', str(address))
            self.assertLessEqual(len(auth.login_failures), webui.MAX_LOGIN_CLIENTS)


class Listening(unittest.TestCase):
    def test_every_ipv4_interface_only(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        server = webui.listen(0, webui.make_handler(None, webui.Auth(webui.DataFile(directory / 'd.json')),
                                                    lambda r: None))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            self.assertEqual(server.server_address[0], '0.0.0.0')
            c = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
            c.request('GET', '/api/session')
            self.assertEqual(c.getresponse().status, 200)
            c.close()
        finally:
            server.shutdown(); server.server_close()


class PlayerSide(unittest.TestCase):
    """zoneplayers: slots fix each room's player identity; the library speaker browses."""
    def test_slots_fix_identity_and_library(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = directory / 'config.json'
        write(config, {'rooms': [{'name': 'Den', 'slot': 4}, {'name': 'Spare'}],
                       'music_menu': {'library_entity': 'media_player.kitchen'}})
        names, refs, slots, connected = zoneplayers.load_rooms(config, lambda r: None)
        self.assertEqual((names, refs, slots, connected), (['Den', 'Spare'], [None, None], [4, 1], {}))
        self.assertEqual(zoneplayers.library_ref(config), ('ha', 'media_player.kitchen'))
        house = zoneplayers.Household(zp, HOUSEHOLD, names, ['127.0.0.1'] * 2, lambda r: None, port=0, slots=slots)
        self.addCleanup(house.close)
        self.assertEqual([p.config.udn for p in house.players],
                         ['RINCON_02690000000501400', 'RINCON_02690000000201400'])
        topology = house.topology()
        self.assertIn('ZoneName="Den" Icon="x-rincon-roomicon:tvroom"', topology)       # den draws the TV room picture
        self.assertIn('ZoneName="Spare" Icon="x-rincon-roomicon:living"', topology)     # no match: as before
        house = zoneplayers.Household(zp, HOUSEHOLD, ['Den'], ['127.0.0.1'], lambda r: None, port=0,
                                      icons=['pool'])
        self.addCleanup(house.close)
        self.assertIn('Icon="x-rincon-roomicon:pool"', house.topology())
        write(config, {'rooms': [{'name': 'Den', 'icon': 'office'}, {'name': 'Spare'}]})
        self.assertEqual(zoneplayers.configured_icons(config), ['office', None])
        write(config, {'rooms': [{'name': 'A', 'slot': 1}, {'name': 'B', 'slot': 1}]})
        with self.assertRaises(ValueError):
            zoneplayers.load_rooms(config, lambda r: None)


if __name__ == '__main__':
    unittest.main(verbosity=2)
