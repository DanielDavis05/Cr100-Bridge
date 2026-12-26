"""Regression checks for discovery/selection/runtime disagreement in the bridge UI."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import backends
import webui
import zoneplayers

BEDROOM = 'RINCON_000E5800000A01400'
TECHSERV = 'RINCON_000E5800000B01400'


class SpeakerHealth(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.write_config(TECHSERV, 'TechServ')
        (self.root / 'state.json').write_text('{}')
        self.bridge = webui.Bridge(self.config, self.root / 'state.json', self.root,
                                   self.root / 'players.pid', None, log=lambda _: None)
        self.addCleanup(self.bridge.close)
        self.household = {'error': None, 'zones': [
            {'uuid': TECHSERV, 'name': 'TechServ', 'state': 'idle', 'playing': None,
             'base': 'http://172.24.0.151:1400', 'group': []}]}
        self.bridge.sonos_household = lambda: self.household
        self.bridge.sonos_known = lambda: self.household
        self.runtime = {'running': True, 'ready': True, 'rooms': [
            {'key': 'sonos:' + TECHSERV, 'name': 'TechServ', 'slot': 11}]}
        patcher = patch.object(self.bridge, 'player_runtime', side_effect=lambda: self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, target, name):
        self.config.write_text(json.dumps({'backend': 'sonos', 'rooms': [
            {'backend': 'sonos', 'id': target, 'last_known_name': name, 'slot': 11}]}))

    def test_explicit_ha_room_and_library_match_runtime_and_controller_component(self):
        key = 'media_player.den'
        self.config.write_text(json.dumps({'backend': 'ha', 'rooms': [
            {'backend': 'ha', 'id': key, 'slot': 5, 'devices_area': '', 'name': 'Reading room'}],
            'music_menu': {'library': {'backend': 'ha', 'id': key}, 'other': True}}))
        self.bridge.media_players = lambda: {key: {'state': 'idle', 'attributes': {'friendly_name': 'Den'}}}
        self.bridge.platforms = lambda: {key: 'sonos'}
        self.runtime['rooms'] = [{'key': key, 'slot': 5, 'name': 'Reading room'}]
        view = self.bridge.speakers()
        [room] = view['speakers']
        self.assertEqual((room['key'], room['entity'], room['shown'], room['simulated']), (key, key, True, False))
        self.assertTrue(view['speaker_health']['healthy'])
        self.assertEqual(view['library'], key)
        self.bridge.save_speakers({'source': 'ha', 'revision': view['revision'], 'rooms': [{'key': key}]})
        saved = self.bridge.config()
        self.assertEqual(saved['rooms'], [{'entity': key, 'slot': 5, 'name': 'Reading room', 'devices_area': ''}])
        self.assertEqual(saved['music_menu'], {'library_entity': key, 'other': True})
        inventory = self.bridge.component_inventory(saved, '00:0e:58:12:34:56')
        self.assertEqual([c['key'] for c in inventory if c['kind'] == 'room'], ['ha:' + key])
        self.assertEqual(zoneplayers.library_ref(self.config), ('ha', key))

    def test_speaker_revision_fences_locked_save_and_explicit_removals(self):
        first, second = 'sonos:' + TECHSERV, 'sonos:' + BEDROOM
        self.bridge.reload_players = Mock(return_value={'applied': True})
        self.bridge.update_config(lambda cfg: cfg.update(sonos={'hidden': []}))
        view = self.bridge.speakers()
        form = {'source': 'sonos', 'rooms': [{'key': first}], 'airplay_settings': {'max_volume': 52}}
        both = {first: 'TechServ', second: 'Bedroom'}
        def discover(_):
            self.bridge.update_config(lambda cfg: self.bridge.reconcile_sonos_rooms(cfg, both))
            return both
        with patch.object(self.bridge, 'listing', side_effect=discover), self.assertRaises(webui.ApiError) as error:
            self.bridge.save_speakers({**form, 'revision': view['revision']})
        self.assertEqual(error.exception.status, 409)
        self.bridge.listing = lambda _: both
        before = self.config.read_bytes()
        for request in (form, {**form, 'revision': view['revision']}, {**form, 'revision': None}):
            with self.assertRaises(webui.ApiError) as error:
                self.bridge.save_speakers(request)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(self.config.read_bytes(), before)
        self.bridge.reload_players.assert_not_called()
        updated = self.bridge.speakers()
        self.bridge.save_airplay({'max_volume': 42})
        self.assertEqual(self.bridge.speakers()['revision'], updated['revision'])
        self.assertEqual(self.bridge.config()['sonos']['hidden'], [])
        result = self.bridge.save_speakers({**form, 'revision': updated['revision']})
        self.assertEqual(self.bridge.config()['sonos']['hidden'], [second])
        self.assertEqual(self.bridge.config()['airplay']['max_volume'], 52)
        self.assertEqual(result['revision'], self.bridge.speakers()['revision'])
        self.assertNotEqual(result['revision'], updated['revision'])
        self.bridge.save_speakers({'revision': result['revision'], 'rooms': [{'key': first, 'name': 'Den'}]})
        self.assertEqual(self.bridge.config()['rooms'][0]['name'], 'Den')

    def test_discovery_ahead_of_reconciliation_does_not_create_hidden_rooms(self):
        first, second = 'sonos:' + TECHSERV, 'sonos:' + BEDROOM
        both = {first: 'TechServ', second: 'Bedroom'}
        form = {'source': 'sonos', 'rooms': [{'key': first}]}
        self.bridge.listing = lambda _: both
        self.bridge.save_speakers(form)
        self.assertEqual(self.bridge.config()['sonos']['hidden'], [])
        self.bridge.update_config(lambda cfg: self.bridge.reconcile_sonos_rooms(cfg, both))
        self.assertEqual({webui.room_key(r) for r in self.bridge.config()['rooms']}, set(both))

    def test_discovering_techserv_does_not_make_a_missing_bedroom_selection_healthy(self):
        self.write_config(BEDROOM, 'Bedroom')
        self.runtime['rooms'] = [{'key': 'sonos:' + BEDROOM, 'name': 'Bedroom', 'slot': 11}]
        overview = self.bridge.overview()
        self.assertTrue(overview['source_connected'])
        health = overview['speaker_health']
        self.assertFalse(health['healthy'])
        self.assertEqual(health['selected'], ['Bedroom'])
        self.assertEqual(health['missing'], ['Bedroom'])
        self.assertIn('Selected speakers unavailable: Bedroom', health['message'])
        rows = {r['key']: r for r in self.bridge.speakers()['speakers']}
        self.assertTrue(rows['sonos:' + BEDROOM]['shown'])
        self.assertTrue(rows['sonos:' + BEDROOM]['missing'])
        self.assertEqual(rows['sonos:' + BEDROOM]['name'], 'Bedroom')
        self.assertFalse(rows['sonos:' + TECHSERV]['shown'])

    def test_connected_radio_and_discovery_do_not_hide_a_failed_player_process(self):
        self.runtime.update(running=False, ready=False, rooms=[])
        health = self.bridge.speaker_health()
        self.assertFalse(health['healthy'])
        self.assertFalse(health['players_running'])
        self.assertIn('speaker service is not running', health['message'])
        for result in (self.bridge.controllers(), self.bridge.source_status(), self.bridge.speakers()):
            self.assertFalse(result['speaker_health']['healthy'])

    def test_saved_selection_is_not_reported_applied_until_the_runtime_matches(self):
        self.runtime['rooms'][0]['key'] = 'sonos:' + BEDROOM
        health = self.bridge.speaker_health()
        self.assertFalse(health['healthy'])
        self.assertFalse(health['selection_applied'])
        self.assertIn('waiting to be applied', health['message'])

    def test_selected_available_and_serving_techserv_is_healthy(self):
        health = self.bridge.speaker_health()
        self.assertTrue(health['healthy'])
        self.assertTrue(health['selection_applied'])
        self.assertEqual(health['selected'], ['TechServ'])
        self.assertEqual(health['missing'], [])

    def test_no_selection_is_unhealthy_even_when_discovery_succeeds(self):
        self.config.write_text(json.dumps({'backend': 'sonos', 'rooms': []}))
        self.runtime['rooms'] = []
        health = self.bridge.speaker_health()
        self.assertFalse(health['healthy'])
        self.assertIn('No speakers selected', health['message'])

    def test_save_remembers_the_speaker_name_and_recovers_from_later_discovery_failure(self):
        self.bridge.save_speakers({'rooms': [{'key': 'sonos:' + TECHSERV}]})
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved['rooms'][0]['last_known_name'], 'TechServ')
        self.assertNotIn('name', saved['rooms'][0])  # follows future source renames
        self.household = {'error': 'offline', 'zones': []}
        rows = self.bridge.speakers()['speakers']
        self.assertEqual((rows[0]['name'], rows[0]['shown'], rows[0]['missing']), ('TechServ', True, True))
        self.bridge.update_config(lambda config: config['sonos'].update(follow_network=False))
        with patch.object(backends, 'load', return_value={'sonos': backends.Backend(lambda _: None)}):
            names, refs, slots, _ = zoneplayers.load_rooms(self.config, lambda _: None)
        self.assertEqual(names, ['TechServ'])
        self.assertEqual(refs, [('sonos', TECHSERV)])
        self.assertEqual(slots, [11])
        self.bridge.save_speakers({'rooms': [{'key': 'sonos:' + TECHSERV}]})
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved['rooms'][0]['last_known_name'], 'TechServ')
        self.assertNotIn('name', saved['rooms'][0])

    def test_readiness_from_a_dead_or_reused_pid_is_rejected(self):
        (self.root / 'players.pid').write_text('1234')
        path = self.root / 'players-status.json'
        path.write_text(json.dumps({'pid': 1234, 'rooms': self.runtime['rooms']}))
        command = os.fsencode(str(webui._HERE / 'zoneplayers.py')) + b'\0'
        with patch('webui.Path.read_bytes', return_value=command):
            self.assertTrue(webui.Bridge.player_runtime(self.bridge)['ready'])
            path.write_text(json.dumps({'pid': 9999, 'rooms': self.runtime['rooms']}))
            self.assertFalse(webui.Bridge.player_runtime(self.bridge)['ready'])
        with patch('webui.Path.read_bytes', return_value=b'/usr/bin/unrelated\0'):
            self.assertFalse(webui.Bridge.player_runtime(self.bridge)['running'])


if __name__ == '__main__':
    unittest.main()
