"""Bridge configuration persistence and speaker-selection rules.

This module is shared by the web interface and virtual player process. It owns
configuration file locking, room identities, stable player slots and Sonos
network reconciliation without importing either runtime.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

import room_icons

MAX_SLOTS = 38                 # player addresses .11-.48
MAX_ROOM_NAME = 30
LIBRARY_KEYS = ('library', 'library_entity')


class ConfigError(Exception):
    """A configuration validation failure with a caller-readable status/message."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def write_json(path, value, mode=None):
    """Atomically replace a JSON file, keeping its mode (or the given one)."""
    path = Path(path)
    mode = mode if mode is not None else (path.stat().st_mode & 0o777 if path.exists() else 0o644)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as target:
            os.fchmod(target.fileno(), mode)
            json.dump(value, target, indent=1)
            target.write('\n')
        os.replace(temporary, path)
    except BaseException:
        try: os.unlink(temporary)
        except OSError: pass
        raise


def update_config_file(path, change):
    """Serialize settings writes with the player process's network reconciliation."""
    path = Path(path)
    descriptor = os.open(str(path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(path.read_text())
        before = json.dumps(config, sort_keys=True)
        change(config)
        if json.dumps(config, sort_keys=True) != before: write_json(path, config)
        return config


def sonos_hosts(settings):
    """Canonical discovery inputs for both the web and player processes."""
    hosts = (settings or {}).get('hosts') or []
    return [hosts] if isinstance(hosts, str) else list(hosts)


def selection_key(key):
    """HA selection keys omit the backend prefix used by component visibility."""
    return key[3:] if isinstance(key, str) and key.startswith('ha:media_player.') else key


def room_key(room):
    """The stable selection key for a config room: its entity, sonos:<UUID>, or sim:<name>."""
    if room.get('backend'): return selection_key('%s:%s' % (room['backend'], room.get('id', '')))
    if room.get('entity'): return selection_key(room['entity'])
    return 'sim:' + room.get('name', '')


def room_key_ref(room):
    """Whether a config room plays through a source (not simulated)."""
    return bool(room.get('entity') or room.get('backend'))


def room_for(key):
    """The config room for a source speaker's key."""
    if key.startswith('sonos:'): return {'backend': 'sonos', 'id': key[len('sonos:'):]}
    return {'entity': key}


def library_key(config):
    """Match the player's library reference precedence for both HA config forms."""
    menu = config.get('music_menu') or {}
    library = menu.get('library')
    return room_key(library) if library else selection_key(menu.get('library_entity'))


def preferred_library_key(config):
    """The user's choice, even while Sonos has no active room for that library."""
    active = library_key(config)
    if active or config.get('backend') != 'sonos': return active
    preferred = (config.get('sonos') or {}).get('library_id')
    return 'sonos:' + preferred if preferred else None


def room_settings(config, name):
    """Migrate old ha:media_player.* preference keys, keeping canonical values on conflict."""
    stored = config.get(name) or {}
    values = {selection_key(key): value for key, value in stored.items()}
    values.update({key: value for key, value in stored.items() if selection_key(key) == key})
    return values


def speaker_revision(config):
    """Fingerprint only the persisted inputs to speaker selection, under the writer's lock on save."""
    snapshot = {key: config.get(key) for key in (
        'backend', 'rooms', 'player_slots', 'room_icons', 'room_airplay', 'room_airplay_options',
        'room_devices_area', 'sonos')}
    snapshot['library'] = library_key(config)
    snapshot['ha_url'] = (config.get('home_assistant') or {}).get('url')
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def apply_rooms(config, wanted, library, source, listing, platforms, automatic=False):
    """Make the config's rooms the wanted ones ({'key', 'name', 'icon'}), in order, and the
    Music menu read from library (a shown speaker's key, or None)."""
    if len(wanted) > MAX_SLOTS:
        raise ConfigError(400, 'The controller can show at most %d speakers.' % MAX_SLOTS)
    prefix = 'sonos:' if source == 'sonos' else 'media_player.'
    rooms = config.get('rooms', [])
    existing = {room_key(r): r for r in rooms}
    slots = room_settings(config, 'player_slots')
    kept = room_settings(config, 'room_icons')
    kept_airplay = room_settings(config, 'room_airplay')
    kept_airplay_opts = room_settings(config, 'room_airplay_options')
    kept_areas = room_settings(config, 'room_devices_area')
    for index, room in enumerate(rooms):   # rooms from before slots keep their position
        key = room_key(room)
        slots[key] = int(room.get('slot', slots.get(key, index)))
    new_rooms, names, keys = [], set(), set()
    for item in wanted:
        key = selection_key(item.get('key')) if isinstance(item, dict) else None
        if not isinstance(key, str) or key in keys: raise ConfigError(400, 'Each speaker can appear once.')
        keys.add(key)
        if key.startswith(prefix):
            if key not in listing and key not in existing:
                raise ConfigError(400, '%s is not a %s.' % (key, 'Sonos speaker on this network' if source == 'sonos'
                                                          else 'Home Assistant media player'))
            ref = key
        elif key in existing and not room_key_ref(existing[key]):
            ref = None   # a simulated room from the config file
        else:
            raise ConfigError(400, 'Unknown speaker %s.' % key)
        previous = existing.get(key, {})
        if source == 'sonos' and not previous:
            previous = ((config.get('sonos') or {}).get('room_preferences') or {}).get(key, {})
        custom = (item.get('name', previous.get('name')) or '').strip()
        if len(custom) > MAX_ROOM_NAME:
            raise ConfigError(400, 'Keep room names to %d characters.' % MAX_ROOM_NAME)
        # An offline speaker's alias is not a source name. Keep the two separate
        # even on installations that have never recorded a last_known_name.
        default = listing.get(ref) if ref else previous.get('name')
        if custom == default: custom = ''
        if not default: default = previous.get('last_known_name')
        name = custom or default or (ref.split('.', 1)[-1].replace('_', ' ').title() if source == 'ha' else ref)
        if name.lower() in names:
            if not automatic: raise ConfigError(400, 'Two rooms are both named %s.' % name)
            stem, suffix = name, 2
            while name.lower() in names:
                name = '%s (%d)' % (stem[:MAX_ROOM_NAME - len(str(suffix)) - 3], suffix)
                suffix += 1
            custom = name
        names.add(name.lower())
        room = room_for(ref) if ref else {}
        # An explicit empty area means no area; truthiness would lose that choice.
        if 'devices_area' in previous: room['devices_area'] = previous['devices_area']
        elif key in kept_areas: room['devices_area'] = kept_areas[key]
        # Per-speaker AirPlay 2 toggle and optional overrides.
        hidden_airplay_opts = kept_airplay_opts.get(key) or {}
        if 'airplay' in item:
            airplay_on = bool(item.get('airplay'))
        elif 'airplay' in previous:
            airplay_on = bool(previous.get('airplay'))
        else:
            airplay_on = bool(kept_airplay.get(key))
        if airplay_on:
            room['airplay'] = True
        airplay_name = (item['airplay_name'] if 'airplay_name' in item
                        else previous.get('airplay_name') or hidden_airplay_opts.get('airplay_name') or '').strip()
        if len(airplay_name) > 63:
            raise ConfigError(400, 'Keep AirPlay names to 63 characters.')
        if airplay_name:
            room['airplay_name'] = airplay_name
        airplay_format = (item['airplay_format'] if 'airplay_format' in item
                          else previous.get('airplay_format') or hidden_airplay_opts.get('airplay_format') or '').strip().lower()
        if airplay_format and airplay_format not in ('wav', 'mp3'):
            raise ConfigError(400, 'AirPlay format must be wav or mp3.')
        if airplay_format:
            room['airplay_format'] = airplay_format
        if custom or not ref or (source != 'sonos' and not listing.get(ref)): room['name'] = name
        if source == 'sonos' and ref and default:
            room['last_known_name'] = default
        icon = item.get('icon', previous.get('icon', kept.get(key))) or ''
        if icon and icon not in room_icons.ICONS: raise ConfigError(400, 'Unknown room icon %s.' % icon)
        icon = room_icons.picture(icon)
        if icon and icon != room_icons.guess(name): room['icon'] = icon   # else follow the name
        new_rooms.append((key, room))
    # A speaker keeps the slot it had (its player identity on the controller); a new one
    # takes a slot no speaker has used, or failing that one no shown speaker uses.
    assigned = {}
    for key, _ in new_rooms:
        if key in slots and slots[key] not in assigned.values(): assigned[key] = slots[key]
    for key, _ in new_rooms:
        if key in assigned: continue
        free = [s for s in range(MAX_SLOTS) if s not in assigned.values() and s not in slots.values()] \
            or [s for s in range(MAX_SLOTS) if s not in assigned.values()]
        assigned[key] = slots[key] = free[0]
    for key, room in new_rooms: room['slot'] = assigned[key]
    config['rooms'] = [room for _, room in new_rooms]
    # Keep per-speaker preferences across hiding and showing a room.
    for room in rooms:
        if room_key_ref(room):
            rkey = room_key(room)
            if room.get('icon'): kept[rkey] = room['icon']
            if room.get('airplay'): kept_airplay[rkey] = True
            if 'devices_area' in room: kept_areas[rkey] = room['devices_area']
            opts = {k: room[k] for k in ('airplay_name', 'airplay_format') if room.get(k)}
            if opts: kept_airplay_opts[rkey] = opts
    for key, room in new_rooms:
        if room_key_ref(room):
            kept.pop(key, None)
            kept_airplay.pop(key, None)
            kept_airplay_opts.pop(key, None)
            kept_areas.pop(key, None)
    for field, values in (('room_icons', kept), ('room_airplay', kept_airplay),
                          ('room_airplay_options', kept_airplay_opts), ('room_devices_area', kept_areas)):
        if values: config[field] = values
        else: config.pop(field, None)
    config['player_slots'] = {k: v for k, v in slots.items() if k.startswith(('media_player.', 'sonos:'))}
    preferred = library = selection_key(library)
    # Keep the existing preference without binding the active Music menu to
    # an absent room. A new library must be one of the shown speakers.
    if (source == 'sonos' and library and library.startswith('sonos:') and library not in keys
            and library == preferred_library_key(config)):
        library = None
    if library is not None and (library not in keys or not library.startswith(prefix)
                                or (source == 'ha' and platforms.get(library, 'sonos') != 'sonos')):
        raise ConfigError(400, 'Choose a Sonos speaker that is shown on the controller for the library.')
    menu = config.get('music_menu') or {}
    for name in LIBRARY_KEYS: menu.pop(name, None)
    if library and source == 'sonos': menu['library'] = room_for(library)
    elif library: menu['library_entity'] = library
    if menu or 'music_menu' in config: config['music_menu'] = menu
    if source == 'sonos':
        settings = config.setdefault('sonos', {})
        preferences = settings.setdefault('room_preferences', {})
        for room in rooms + config['rooms']:
            if room.get('backend') == 'sonos': preferences[room_key(room)] = dict(room)
        if not automatic:
            # Discovery can outrun the editor. Only a previously shown room can
            # become newly hidden, never a room that merely appeared in listing.
            removed = {key for key in existing if key.startswith('sonos:')} - keys
            hidden = (set(settings.get('hidden', [])) | removed) - keys
            settings['hidden'] = sorted(hidden)
            if preferred: settings['library_id'] = preferred[len('sonos:'):]
            else: settings.pop('library_id', None)


def reconcile_sonos_rooms(config, available, pending=None):
    """Advertise current-network speakers; keep settings for absent/hidden ones."""
    settings = config.get('sonos') or {}
    if config.get('backend') != 'sonos' or not settings.get('follow_network', True): return
    settings = config.setdefault('sonos', {})
    rooms = config.get('rooms', [])
    selected = {room_key(room) for room in rooms if room.get('backend') == 'sonos'}
    # Migrate an existing selection on the same network without enabling rooms
    # that the user had hidden. A disjoint household is a new network's selection.
    if 'hidden' not in settings:
        found = set(available) | set(pending or {})
        settings['hidden'] = sorted(found - selected) if found & selected else []
    hidden = set(settings['hidden'])
    preferences = settings.setdefault('room_preferences', {})
    for room in rooms:
        if room.get('backend') == 'sonos': preferences[room_key(room)] = dict(room)
    listing = dict(available)
    # A rediscovered, already selected speaker may still be finishing its first
    # read. Never re-add a previously failed speaker solely from cached topology.
    listing.update({key: name for key, name in (pending or {}).items() if key in selected})
    wanted = []
    for key in sorted(set(listing) - hidden, key=lambda key: (listing[key].lower(), key)):
        preference = preferences.get(key, {})
        custom = preference.get('name') or ''
        if custom == preference.get('last_known_name'): custom = ''
        wanted.append({'key': key, 'name': custom,
                       'icon': preference.get('icon') or ''})
    simulated = [{'key': room_key(room), 'name': room.get('name'), 'icon': room.get('icon')}
                 for room in rooms if not room_key_ref(room)]
    wanted = wanted[:max(0, MAX_SLOTS - len(simulated))] + simulated
    menu_library = (config.get('music_menu') or {}).get('library') or {}
    if menu_library.get('backend') == 'sonos': settings['library_id'] = menu_library['id']
    library = 'sonos:' + settings['library_id'] if settings.get('library_id') else None
    if library not in {item['key'] for item in wanted}: library = None
    apply_rooms(config, wanted, library, 'sonos', listing, {}, automatic=True)


def apply_airplay_settings(config, payload):
    """Validate and store global AirPlay 2 settings."""
    if not isinstance(payload, dict):
        raise ConfigError(400, 'Expected an AirPlay settings object.')
    settings = dict(config.get('airplay') or {})
    if 'enabled' in payload:
        settings['enabled'] = bool(payload['enabled'])
    if 'format' in payload:
        fmt = str(payload['format'] or '').strip().lower()
        if fmt not in ('wav', 'mp3'):
            raise ConfigError(400, 'AirPlay audio format must be wav or mp3.')
        settings['format'] = fmt
    if 'volume_sync' in payload:
        settings['volume_sync'] = bool(payload['volume_sync'])
    if 'max_volume' in payload:
        try:
            cap = int(payload['max_volume'])
        except (TypeError, ValueError):
            raise ConfigError(400, 'Maximum AirPlay volume must be a whole number between 1 and 100.') from None
        if not 1 <= cap <= 100:
            raise ConfigError(400, 'Maximum AirPlay volume must be between 1 and 100.')
        settings['max_volume'] = cap
    config['airplay'] = settings
    return settings

