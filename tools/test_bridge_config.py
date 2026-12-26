"""Shared configuration persistence must retain permissions and survive failed edits."""
import json
from pathlib import Path
import tempfile
import unittest

from bridge_config import (ConfigError, MAX_SLOTS, apply_rooms, library_key, preferred_library_key,
                           reconcile_sonos_rooms, room_key, update_config_file, write_json)


class Persistence(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'bridge-config.json'
        self.path.write_text('{"rooms": [], "other": "kept"}\n')
        self.path.chmod(0o600)

    def test_replace_preserves_private_mode_and_requested_mode_is_respected(self):
        write_json(self.path, {'rooms': [], 'other': 'updated'})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.path.read_text())['other'], 'updated')
        write_json(self.path, {'rooms': []}, mode=0o640)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)

    def test_serialization_failure_keeps_original_and_removes_partial_temporary_file(self):
        before = self.path.read_bytes()
        with self.assertRaises(TypeError):
            write_json(self.path, {'rooms': [], 'invalid': object()})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_failed_edit_is_not_persisted_and_next_edit_can_acquire_lock(self):
        before = self.path.read_bytes()

        def invalid_edit(value):
            value['other'] = 'partial edit'
            raise ValueError('Rejected selection')

        with self.assertRaisesRegex(ValueError, 'Rejected selection'):
            update_config_file(self.path, invalid_edit)
        self.assertEqual(self.path.read_bytes(), before)
        result = update_config_file(self.path, lambda value: value.update(rooms=[{'name': 'Den'}]))
        self.assertEqual(result, {'rooms': [{'name': 'Den'}], 'other': 'kept'})
        self.assertEqual(json.loads(self.path.read_text()), result)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


class RoomSelection(unittest.TestCase):
    def test_ha_forms_share_selection_and_keep_hidden_preferences_separate_from_visibility(self):
        key = 'media_player.den'
        component = 'ha:' + key
        for area in ('landing', '', None):
            with self.subTest(area=area):
                room = {'backend': 'ha', 'id': key, 'slot': 8, 'icon': 'pool', 'airplay': True,
                        'airplay_name': 'Den receiver', 'airplay_format': 'mp3'}
                if area is not None:
                    room['devices_area'] = area
                cfg = {'rooms': [room], 'player_slots': {component: 8},
                       'music_menu': {'library': {'backend': 'ha', 'id': key}},
                       'controllers': {'mac': {'visible_components': [component]}}}
                self.assertEqual(room_key(room), key)
                self.assertEqual(library_key(cfg), key)
                apply_rooms(cfg, [], None, 'ha', {key: 'Den'}, {})
                self.assertEqual(cfg['player_slots'], {key: 8})
                self.assertEqual(cfg['room_icons'], {key: 'pool'})
                self.assertEqual(cfg.get('room_devices_area', {}), {} if area is None else {key: area})
                apply_rooms(cfg, [{'key': key}], key, 'ha', {key: 'Den'}, {})
                self.assertEqual(cfg['rooms'], [{'entity': key, **{k: v for k, v in room.items()
                                                                 if k not in ('backend', 'id')}}])
                self.assertEqual(cfg['music_menu'], {'library_entity': key})
                self.assertNotIn('room_devices_area', cfg)
                self.assertEqual(cfg['controllers']['mac']['visible_components'], [component])

    def test_migrate_legacy_hidden_keys_and_prevent_duplicate_ha_room(self):
        key = 'media_player.den'
        old_key = 'ha:' + key
        cfg = {'rooms': [], 'player_slots': {old_key: 12}, 'room_icons': {old_key: 'kitchen'},
               'room_airplay': {old_key: True}, 'room_airplay_options': {old_key: {'airplay_format': 'mp3'}}}
        apply_rooms(cfg, [{'key': old_key}], old_key, 'ha', {key: 'Den'}, {})
        self.assertEqual(cfg['rooms'], [{'entity': key, 'slot': 12, 'icon': 'kitchen',
                                         'airplay': True, 'airplay_format': 'mp3'}])
        self.assertEqual(cfg['player_slots'], {key: 12})
        with self.assertRaisesRegex(ConfigError, 'once'):
            apply_rooms(cfg, [{'key': key}, {'key': old_key}], None, 'ha', {key: 'Den'}, {})

    def test_offline_alias_is_never_recorded_as_the_network_name(self):
        for last_known in ('Kitchen', None):
            with self.subTest(last_known=last_known):
                room = {'backend': 'sonos', 'id': 'A', 'slot': 3, 'name': 'Breakfast nook'}
                if last_known: room['last_known_name'] = last_known
                cfg = {'rooms': [room], 'sonos': {'follow_network': False}}
                apply_rooms(cfg, [{'key': 'sonos:A', 'name': room['name']}], None, 'sonos', {}, {})
                self.assertEqual(cfg['rooms'], [room])
                apply_rooms(cfg, [{'key': 'sonos:A'}], None, 'sonos', {'sonos:A': 'Kitchen 2'}, {})
                self.assertEqual(cfg['rooms'][0]['name'], 'Breakfast nook')
                self.assertEqual(cfg['rooms'][0]['last_known_name'], 'Kitchen 2')
                apply_rooms(cfg, [{'key': 'sonos:A', 'name': ''}], None, 'sonos', {}, {})
                self.assertNotIn('name', cfg['rooms'][0])
                self.assertEqual(cfg['rooms'][0]['last_known_name'], 'Kitchen 2')

    def test_offline_library_can_be_retained_replaced_or_explicitly_cleared(self):
        listing = {'sonos:A': 'Kitchen', 'sonos:B': 'Office'}
        for selected in (None, 'sonos:A', 'sonos:B'):
            with self.subTest(selected=selected):
                cfg = {'backend': 'sonos', 'rooms': [], 'sonos': {'hidden': []}}
                apply_rooms(cfg, [{'key': k} for k in listing], 'sonos:B', 'sonos', listing, {})
                reconcile_sonos_rooms(cfg, {'sonos:A': 'Kitchen'})
                self.assertIsNone(library_key(cfg))
                self.assertEqual(preferred_library_key(cfg), 'sonos:B')
                apply_rooms(cfg, [{'key': 'sonos:A'}], selected, 'sonos', {'sonos:A': 'Kitchen'}, {})
                self.assertEqual(preferred_library_key(cfg), selected)
                reconcile_sonos_rooms(cfg, listing)
                self.assertEqual(library_key(cfg), selected)
                apply_rooms(cfg, [{'key': k} for k in listing], None, 'sonos', listing, {})
                self.assertNotIn('library_id', cfg['sonos'])

    def test_last_virtual_slot_and_overflow(self):
        listing = {'media_player.room%d' % i: 'Room %d' % i for i in range(MAX_SLOTS + 1)}
        wanted = [{'key': key} for key in listing]
        cfg = {}
        apply_rooms(cfg, wanted[:-1], None, 'ha', listing, {})
        self.assertEqual([room['slot'] for room in cfg['rooms']], list(range(MAX_SLOTS)))
        before = json.dumps(cfg)
        with self.assertRaisesRegex(ConfigError, 'at most'):
            apply_rooms(cfg, wanted, None, 'ha', listing, {})
        self.assertEqual(json.dumps(cfg), before)


if __name__ == '__main__':
    unittest.main()
