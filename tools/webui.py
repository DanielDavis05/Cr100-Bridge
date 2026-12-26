#!/usr/bin/env python3
"""Web interface for the CR100 bridge: speakers, controllers, Spotify and the speaker source.

Served on port 8080 of every IPv4 interface behind a password; requests from the
CR100's own network (sonos0) are refused.
It edits bridge-config.json and applies speaker and music-service changes by sending
SIGHUP to zoneplayers.py, which restarts the virtual players in place. The radio link
(sonosnet_link.py) is never restarted from here: a restart resets the beacon clock and
costs the CR100 a drop. Controller status comes from the link's log (the 'stations' in
its stats lines), the DHCP leases, and each CR100's own /status pages.

Paired controllers are listed under "controllers" in the state file, each with its own
link key. Forgetting one removes it there, with its settings; the running link drops it
within a second (sonosnet_link.reload_controllers). Pairing it again adds it back as new.
The household exists from the bridge's first run, so it may have no controllers.

Speaker source: the controller's rooms come from Home Assistant or straight from Sonos
players (config "backend", see backends.py). Switching keeps the other source's rooms aside
("stashed_sources"), so switching back restores them.

Usage: sudo python3 webui.py --config bridge-config.json --state bridge-state.json --run-dir <bridge_run dir>
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
from functools import lru_cache
import hashlib
import hmac
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import room_icons
from firmware_catalog import FirmwareCatalog, withdrawal_warning
from bridge_config import (ConfigError as ApiError, LIBRARY_KEYS, MAX_ROOM_NAME, MAX_SLOTS,
                           apply_airplay_settings, apply_rooms, library_key, preferred_library_key, reconcile_sonos_rooms,
                           room_key, room_key_ref, room_settings, selection_key, sonos_hosts, speaker_revision,
                           update_config_file, write_json)
from controller_state import (controller_records, merge_controller, normalize_mac, normalize_state,
                              remove_controller, state_transaction)
from controller_remote import ACTIONS as REMOTE_ACTIONS, MENUS as REMOTE_MENUS, ControllerRemote, RemoteCommandError
from controller_visibility import (BRIDGE_COMPONENT, configured_components, validate_selection,
                                   room_component_key, visible_components)
from music_service_registry import provider_settings
from spotify_controllers import ControllerRegistry

_HERE = Path(__file__).resolve().parent
STATIC_DIR = _HERE / 'webui'
STATIC_TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
                '.js': 'text/javascript; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
                '.woff2': 'font/woff2', '.ico': 'image/x-icon', '.wasm': 'application/wasm'}
# Vendored Ruffle (tools/webui/vendor/ruffle): large, versioned with the release, so cached.
VENDOR_CACHE = 'public, max-age=86400'
# The vendored Ruffle player compiles WebAssembly and puts two fixed <style> blocks in its
# shadow root (one starts empty); allow exactly those, nothing inline of our own.
RUFFLE_STYLE_HASHES = ("'sha256-/41hDcsIIBAm1cVarG/JxHYyotFaqJ4QezRVgbAgUtg='",
                       "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='")
CSP = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; "
       "style-src 'self' %s; "
       "font-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
       % ' '.join(RUFFLE_STYLE_HASHES))
PREVIEW_TYPES = {'.swf': 'application/x-shockwave-flash', '.ttf': 'font/ttf'}
PREVIEW_SMAPI_LIMIT = 16 * 1024
PREVIEW_SMAPI_TIMEOUT = 20
PAIRING_EXPORT_VERSION = 2   # each controller carries its own link key
CR100_NETWORK = ipaddress.ip_network('192.168.69.0/24')   # sonos0: never serve the controllers' side
MIN_PASSWORD = 8
PBKDF2_ROUNDS = 300_000
SESSION_SECONDS = 30 * 24 * 3600
SESSION_COOKIE = 'bridge_session'
LOGIN_WINDOW = 60
LOGIN_FAILURES = 5
MAX_LOGIN_CLIENTS = 1024
MAX_CONTROLLER_API_TOKENS = 32
CONTROLLER_API_TOKEN = re.compile(r'cr100_[0-9a-f]{16}\.[A-Za-z0-9_-]{43}')
BODY_LIMIT = 64 * 1024
FIRMWARE_BODY_LIMIT = 16 * 1024 * 1024


@lru_cache(maxsize=32)
def _candidate_metadata(path, file_revision, expected_sha=None):
    """Read display metadata for a stable package without authorizing an update."""
    from online_updates import UpdateError, validate_firmware
    try:
        _, metadata = validate_firmware(path, allow_unverified=True)
    except (OSError, UpdateError):
        return {}
    if expected_sha is not None and metadata['sha256'] != expected_sha:
        return {}
    return {key: metadata[key] for key in ('version', 'firmware_kind', 'cfw_release', 'cfw_build_id')}


def _candidate_file(path, expected_sha=None):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= FIRMWARE_BODY_LIMIT:
            return None
        revision = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return info.st_size, _candidate_metadata(path, revision, expected_sha)
    except OSError:
        return None


def firmware_upload_name(headers):
    """Decode the uploader's display name. Each workflow writes its own fixed temporary path."""
    try:
        name = urllib.parse.unquote(headers.get('X-Firmware-Name', 'firmware.upd'), errors='strict')
    except UnicodeError:
        raise ApiError(400, 'Choose a valid firmware filename.') from None
    if len(name) > 255 or not name.isprintable():
        raise ApiError(400, 'Choose a firmware filename up to 255 characters.')
    name = name.replace('\\', '/').rsplit('/', 1)[-1]
    if not name.lower().endswith('.upd'):
        raise ApiError(400, 'Choose a .upd controller firmware file.')
    return name


LINK_FRESH = 30                # s: a stats line older than this means the radio link is not running
CONNECTED_WITHIN = 20          # s since the CR100 was last heard
AWAY_AFTER = 120               # s searching or silent: asleep (standby) or out of range
DETAILS_POLL = 30              # s between /status reads of each connected CR100
DETAILS_TTL = 2 * DETAILS_POLL
STATUS_TIMEOUT = 3
HA_TEST_WAIT = 8
SONOS_FRESH = 10               # s a read of the Sonos household is reused
SOURCES = {'ha': 'Home Assistant', 'sonos': 'Sonos'}
MAX_HOSTS = 16
SPOTIFY_SIGN_IN_TTL = 900
LINK_EVENTS = ('associated', 'resumed', 'cr100-searching', 'link-heard', 'link-silent', 'radio-lost',
               'radio-reopened', 'disassoc', 'deauth', 'controller-added', 'controller-rekeyed',
               'controller-key-confirmed', 'controller-previous-key')
FREQ_CHANNEL = {2412: 1, 2437: 6, 2462: 11}


def write_secret(path, text):
    """Atomically replace a file with mode 0600, whatever mode the old one had."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as target:
            os.fchmod(target.fileno(), 0o600)
            target.write(text)
        os.replace(temporary, path)
    except BaseException:
        try: os.unlink(temporary)
        except OSError: pass
        raise


def resolve(base_file, value, default):
    """A path from the config, relative to the config file's directory."""
    path = Path(value or default).expanduser()
    return path if path.is_absolute() else Path(base_file).resolve().parent / path


class Raw:
    """A non-JSON route response."""
    def __init__(self, body, content_type, status=200, cache='no-store'):
        self.body, self.content_type, self.status, self.cache = body, content_type, status, cache


def controller_api_error(error):
    codes = {400: 'invalid_request', 404: 'not_found', 409: 'conflict',
             413: 'body_too_large', 415: 'unsupported_media_type', 500: 'bridge_error'}
    return {'code': getattr(error, 'code', codes.get(error.status, 'request_failed')),
            'error': error.message}


# --- password and sessions ---------------------------------------------------------
class Auth:
    """One password for the page, stored as a PBKDF2 hash in the web interface's data file."""
    def __init__(self, data):
        self.data, self.sessions, self.lock = data, {}, threading.RLock()
        self.login_failures = {}

    @property
    def password_disabled(self):
        return bool(self.data.values.get('password_disabled'))

    @property
    def password_set(self):
        return bool(self.data.values.get('password')) and not self.password_disabled

    def set_password(self, password):
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise ApiError(400, 'Use a password of at least %d characters.' % MIN_PASSWORD)
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, PBKDF2_ROUNDS)
        self.data.remove('password_disabled',
                         password={'salt': salt.hex(), 'rounds': PBKDF2_ROUNDS, 'hash': digest.hex()})

    def disable_password(self):
        with self.lock:
            self.data.remove('password', password_disabled=True)
            self.sessions.clear()
            self.login_failures.clear()

    def check(self, password):
        if self.password_disabled: return False
        stored = self.data.values.get('password')
        if not stored or not isinstance(password, str): return False
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(stored['salt']), stored['rounds'])
        return hmac.compare_digest(digest.hex(), stored['hash'])

    def login(self, password, address):
        # Serialize the check and failure count so concurrent requests share the limit.
        with self.lock:
            now = time.monotonic()
            failures, blocked = self.login_failures.get(address, ([], 0))
            if blocked > now:
                raise ApiError(429, 'Too many sign-in attempts. Try again in a minute.')
            failures = [stamp for stamp in failures if now - stamp < LOGIN_WINDOW]
            if self.check(password):
                self.login_failures.pop(address, None)
                return True
            failures.append(now)
            self.login_failures.pop(address, None)
            while len(self.login_failures) >= MAX_LOGIN_CLIENTS:
                self.login_failures.pop(next(iter(self.login_failures)))
            self.login_failures[address] = (failures, now + LOGIN_WINDOW if len(failures) >= LOGIN_FAILURES else 0)
            return False

    def keep_session(self, token):
        with self.lock:
            self.sessions = {key: expiry for key, expiry in self.sessions.items() if key == token}

    def new_session(self):
        token = secrets.token_urlsafe(32)
        with self.lock: self.sessions[token] = time.time() + SESSION_SECONDS
        return token

    def valid(self, token):
        with self.lock:
            if self.password_disabled: return True
            expiry = self.sessions.get(token or '')
            if expiry and expiry < time.time(): self.sessions.pop(token, None); expiry = None
            return bool(expiry)

    def end(self, token):
        with self.lock: self.sessions.pop(token or '', None)

    def controller_tokens(self):
        with self.lock:
            tokens = self.data.values.get('controller_tokens', {})
            return [{'id': key, 'name': value['name'], 'created_at': value['created_at']}
                    for key, value in tokens.items()]

    def create_controller_token(self, name):
        name = name.strip() if isinstance(name, str) else ''
        if not 1 <= len(name) <= 64 or not name.isprintable():
            raise ApiError(400, 'Enter a token name of 1 to 64 characters.')
        with self.lock:
            tokens = self.data.values.get('controller_tokens', {})
            if len(tokens) >= MAX_CONTROLLER_API_TOKENS:
                raise ApiError(409, 'Revoke an existing token before creating another.')
            token_id = secrets.token_hex(8)
            while token_id in tokens:
                token_id = secrets.token_hex(8)
            token = 'cr100_' + token_id + '.' + secrets.token_urlsafe(32)
            record = {'name': name, 'created_at': int(time.time())}
            self.data.update(controller_tokens={**tokens, token_id: {
                **record, 'digest': hashlib.sha256(token.encode('ascii')).hexdigest()}})
            return {'id': token_id, **record, 'token': token}

    def revoke_controller_token(self, token_id):
        with self.lock:
            tokens = dict(self.data.values.get('controller_tokens', {}))
            if tokens.pop(token_id, None) is None:
                raise ApiError(404, 'That API token does not exist.')
            self.data.update(controller_tokens=tokens)
        return {'revoked': True}

    def valid_controller_token(self, token):
        if not CONTROLLER_API_TOKEN.fullmatch(token):
            return False
        token_id = token[6:22]
        with self.lock:
            record = self.data.values.get('controller_tokens', {}).get(token_id)
            return record is not None and hmac.compare_digest(
                record['digest'], hashlib.sha256(token.encode('ascii')).hexdigest())


class DataFile:
    """The web interface's own small state (password hash, cached Spotify account), mode 0600."""
    def __init__(self, path):
        self.path, self.lock = Path(path), threading.Lock()
        self.values = json.loads(self.path.read_text()) if self.path.exists() else {}

    def update(self, **values):
        with self.lock:
            updated = {**self.values, **values}
            write_json(self.path, updated, mode=0o600)
            self.values = updated

    def remove(self, *keys, **values):
        with self.lock:
            updated = {**self.values, **values}
            for key in keys:
                updated.pop(key, None)
            write_json(self.path, updated, mode=0o600)
            self.values = updated


# --- the bridge --------------------------------------------------------------------
class Bridge:
    def __init__(self, config_path, state_path, run_dir, players_pid, data, log=print, ha_factory=None,
                 token_exchange=None, profile_fetch=None, managed=False, spotify_factory=None,
                 folder_factory=None, smapi_discover=None):
        self.config_path, self.state_path = Path(config_path), Path(state_path)
        self.run_dir = Path(run_dir) if run_dir else None
        self.players_pid, self.data, self.log = Path(players_pid), data, log
        self.config_lock = threading.Lock()
        self.source_lock = threading.Lock()
        self.ha_factory = ha_factory or default_ha_factory
        self.token_exchange = token_exchange or default_token_exchange
        self.profile_fetch = profile_fetch or default_profile_fetch
        self.ha, self.ha_info, self.registry = None, {}, (None, {})
        self.sonos_generation, self.sonos_cache, self.sonos_pending = 0, (None, 0, None), {}
        self.smapi_discover = smapi_discover
        self.smapi_cache, self.smapi_lock = (0, '', None), threading.Lock()
        self.controller_registry = ControllerRegistry(self.state_path, self.run_dir / 'leases' if self.run_dir else None)
        self.details, self.details_lock = {}, threading.Lock()
        # Imports and Forget invalidate outstanding reads and profile edits,
        # even when the same MAC and IP are paired again before they finish.
        self.pairing_generation = 0
        self.spotify_pending = None
        self.spotify_generation = 0
        self.spotify_folder_pending = None
        self.spotify_factory = spotify_factory
        self.folder_factory = folder_factory
        self.spotify_resource_lock = threading.RLock()
        self.spotify_resources_cache = None
        self._radio_management = None
        self._alarm_management = None
        self._online_update_management = None
        self._preview_store, self._preview_lock = None, threading.Lock()
        self.preview_secret = secrets.token_bytes(32)
        self._bridge_release_updater = None
        self.bridge_update_lock = threading.Lock()
        self.bridge_update_job = {}
        self._bridge_update_token = None
        self._stock_bootstrap_management = None
        self.default_cfw_path = None
        self._firmware_catalog = FirmwareCatalog(self.config_path.parent / 'firmware-catalog')
        self.stop = threading.Event()
        self.remote = ControllerRemote(self.state, self.stop, log)
        self.managed = managed

    # config --------------------------------------------------------------------
    def config(self):
        return json.loads(self.config_path.read_text())

    def alarms(self):
        if self._alarm_management is None:
            from alarms import AlarmService, AlarmProviderRegistry
            from alarm_runtime import make_radio_alarm_provider
            from radio_management import state_paths
            from radio_store import RadioStore
            from radio_catalog import RadioCatalog
            path, alarm_path = state_paths(self.config_path)
            store = RadioStore(path)
            provider = make_radio_alarm_provider(RadioCatalog(store=store), store)
            registry = AlarmProviderRegistry(); registry.register('radio', provider)
            self._alarm_management = AlarmService(alarm_path, providers=registry, log=self.log,
                                                  timezone=(self.config().get('alarms') or {}).get('timezone', 'UTC'))
        return self._alarm_management

    def radio(self):
        if self._radio_management is None:
            from radio_management import RadioManagement
            self._radio_management = RadioManagement(self.config_path, alarms=self.alarms())
        return self._radio_management

    def radio_request(self, command=None, body=None):
        from radiotime import RadioTimeError
        try:
            return self.radio().command(command, body or {}) if command else self.radio().snapshot()
        except RadioTimeError as error:
            raise ApiError(error.status if isinstance(error.status, int) else 502, str(error)) from error
        except (ValueError, KeyError) as error:
            raise ApiError(400, str(error)) from error

    def alarm_request(self, command='list', body=None):
        from alarms import AlarmError
        body = body or {}
        try:
            service = self.alarms()
            if command == 'list':
                from zoneplayers import player_mac
                configured = {room_key(room): int(room.get('slot', index))
                              for index, room in enumerate(self.config().get('rooms', []))}
                rooms = []
                for room in self.speakers().get('speakers', []):
                    if not room['shown'] or room.get('simulated'): continue
                    slot = configured.get(room['key'])
                    rooms.append({**room, 'udn': 'RINCON_' + player_mac(slot).replace(':', '').upper() + '01400'
                                  if slot is not None else ''})
                return {**service.snapshot(), 'rooms': rooms}
            alarm_id, revision = body.get('id'), body.get('revision')
            if command in ('delete', 'snooze', 'stop', 'test') or (command == 'save' and alarm_id is not None):
                if type(alarm_id) is not int or alarm_id < 1 or type(revision) is not int or revision < 1:
                    raise ApiError(400, 'Choose an alarm and its displayed revision. Refresh and try again.')
            if command == 'save': return {'alarm': service.save(body, expected_revision=revision)}
            if command == 'delete':
                service.delete(alarm_id, expected_revision=revision)
                return {'deleted': True}
            if command in ('snooze', 'stop', 'test'):
                run_id = body.get('run_id')
                if command != 'test' and (not isinstance(run_id, str) or not run_id.strip()):
                    raise ApiError(400, 'Choose the displayed alarm occurrence. Refresh and try again.')
                return service.command(command, room=body.get('room'), alarm_id=alarm_id,
                                       expected_revision=revision, run_id=run_id, request_id=body.get('request_id'))
            raise ValueError('Unknown alarm operation')
        except AlarmError as error:
            raise ApiError(409 if error.code == 409 else 400, str(error)) from error
        except (ValueError, KeyError) as error:
            raise ApiError(400, str(error)) from error

    def update_config(self, change):
        with self.config_lock:
            return update_config_file(self.config_path, change)

    def reload_players(self):
        """SIGHUP zoneplayers.py: it restarts in place with the new config (not the radio)."""
        try:
            pid = int(self.players_pid.read_text().strip())
            os.kill(pid, signal.SIGHUP)
        except (OSError, ValueError):
            return {'applied': False, 'message': 'Saved. The bridge is not running here, so the change '
                                                 'applies when it next starts.'}
        self.log({'event': 'players-reload', 'pid': pid})
        return {'applied': True, 'message': 'Saved. The controller shows the change in a few seconds.'}

    def start(self):
        # The updater resumes interrupted activation even if nobody opens the web UI.
        if self.managed: self.bridge_release_updater()
        if self.source() == 'ha': self.connect_ha()
        threading.Thread(target=self.poll_controllers, name='controller-poll', daemon=True).start()
        self.remote.start()

    def close(self):
        self.stop.set()
        if self._bridge_release_updater is not None:
            self._bridge_release_updater.close()
        if self._stock_bootstrap_management is not None:
            close = getattr(self._stock_bootstrap_management, 'close', None)
            if callable(close): close()
        if self._alarm_management is not None:
            self._alarm_management.close()
            self._alarm_management = None
        if self.ha: self.ha.close()
        with self.spotify_resource_lock:
            if self.spotify_resources_cache:
                self.spotify_resources_cache[2].close()
                self.spotify_resources_cache = None

    # Home Assistant --------------------------------------------------------------
    def ha_settings(self):
        settings = self.config().get('home_assistant') or {}
        return settings.get('url', ''), resolve(self.config_path, settings.get('token_file'), 'ha-token')

    def connect_ha(self):
        if self.ha: self.ha.close(); self.ha = None
        self.ha_info, self.registry = {}, (None, {})
        url, token_file = self.ha_settings()
        try: token = token_file.read_text().strip()
        except OSError: token = ''
        if not url or not token:
            self.ha_info = {'error': 'Add the Home Assistant address and a token.'}
            return
        self.ha = self.ha_factory(url, token, self.on_ha_log)
        self.ha.start()

    def on_ha_log(self, record):
        event = record.get('event')
        if event == 'ha-connected': self.ha_info = {'version': record.get('version')}
        elif event == 'ha-auth-failed': self.ha_info = {'error': 'Home Assistant rejected the token.'}
        elif event == 'ha-disconnected': self.ha_info = {'error': 'Cannot reach Home Assistant.'}
        self.log(record)

    def ha_connected(self):
        return bool(self.ha and self.ha.connected.is_set())

    def media_players(self):
        if not self.ha: return {}
        return {e: s for e, s in list(self.ha.states.items()) if e.startswith('media_player.')}

    def platforms(self):
        """entity_id -> integration (sonos, cast, ...), from the entity registry, cached a minute."""
        fetched, platforms = self.registry
        if self.ha_connected() and (fetched is None or time.monotonic() - fetched > 60):
            try:
                entries = self.ha.call({'type': 'config/entity_registry/list'})
                platforms = {e['entity_id']: e.get('platform') for e in entries if e.get('entity_id')}
                self.registry = (time.monotonic(), platforms)
            except Exception as error:   # older Home Assistant or a non-admin token: no badges
                self.log({'event': 'ha-registry-failed', 'error': repr(error)})
                self.registry = (time.monotonic(), platforms)
        return platforms

    def home_assistant(self):
        url, token_file = self.ha_settings()
        info = dict(self.ha_info)
        return {'url': url, 'token_saved': token_file.exists(), 'connected': self.ha_connected(),
                'version': info.get('version'), 'error': None if self.ha_connected() else info.get('error'),
                'media_players': len(self.media_players())}

    def test_home_assistant(self, url, token):
        url = check_url(url)
        if not token:
            _, token_file = self.ha_settings()
            try: token = token_file.read_text().strip()
            except OSError: raise ApiError(400, 'Paste a long-lived access token to test.')
        seen = {}
        client = self.ha_factory(url, token, lambda record: seen.setdefault(record.get('event'), record))
        client.start()
        try:
            if client.connected.wait(HA_TEST_WAIT):
                players = sum(1 for e in client.states if e.startswith('media_player.'))
                version = (seen.get('ha-connected') or {}).get('version')
                return {'ok': True, 'message': 'Connected to Home Assistant %s. It has %d media players.'
                        % (version or '', players)}
            if 'ha-auth-failed' in seen: return {'ok': False, 'message': 'Home Assistant rejected the token.'}
            return {'ok': False, 'message': 'Could not reach Home Assistant at %s.' % url}
        finally:
            client.close()

    def save_home_assistant(self, url, token):
        url = check_url(url)
        _, token_file = self.ha_settings()
        if token:
            if len(token) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in token):
                raise ApiError(400, 'That does not look like an access token.')
            token_file.parent.mkdir(parents=True, exist_ok=True)
            write_secret(token_file, token + '\n')
        def change(config):
            settings = config.setdefault('home_assistant', {})
            settings['url'] = url
            settings.setdefault('token_file', str(token_file))
        self.update_config(change)
        self.connect_ha()
        return self.reload_players()

    # speaker source ----------------------------------------------------------------
    def source(self, config=None):
        """Where the controller's rooms come from (config "backend"): 'ha', the default, or 'sonos'."""
        name = (config if config is not None else self.config()).get('backend') or 'ha'
        return name if name in SOURCES else 'ha'

    def source_connected(self, source=None, wait=True):
        """Whether the source answers; without wait, from what is known now (the status badge)."""
        source = source or self.source()
        if source != 'sonos': return self.ha_connected()
        return not (self.sonos_household() if wait else self.sonos_known())['error']

    def source_status(self):
        source = self.source()
        return {'source': source, 'sources': [{'name': n, 'label': l} for n, l in SOURCES.items()],
                'home_assistant': self.home_assistant(), 'sonos': self.sonos(),
                'speaker_health': self.speaker_health()}

    def switch_source(self, source):
        """Take the controller's rooms from another source. The current source's rooms and Music
        menu choice are set aside in the config and come back when it is chosen again; a source
        chosen for the first time shows its Sonos speakers."""
        if source not in SOURCES: raise ApiError(400, 'Choose Home Assistant or Sonos.')
        unchanged = {'applied': False, 'message': 'The controller already uses %s.' % SOURCES[source]}
        if source == self.source(): return unchanged
        hosts = self.sonos_hosts() if source == 'sonos' else None
        listing = self.listing(source)
        platforms = self.platforms() if source == 'ha' else {}
        defaults = [key for key in listing if source == 'sonos' or platforms.get(key) == 'sonos'][:MAX_SLOTS]

        current = None
        def change(config):
            nonlocal current
            # Discovery can overlap another switch. Stash only the source
            # that owns the rooms in this locked snapshot.
            current = self.source(config)
            if current == source: return
            if source == 'sonos' and hosts != self.sonos_hosts(config):
                raise ApiError(409, 'The Sonos addresses changed. Refresh the speaker list and try again.')
            # Remember the outgoing rooms' slots, so the new source's speakers take unused ones
            # and every speaker keeps its player identity on the controller across switches.
            slots = config['player_slots'] = room_settings(config, 'player_slots')
            for index, room in enumerate(config.get('rooms', [])):
                if room_key_ref(room):
                    key = room_key(room)
                    slots[key] = int(room.get('slot', slots.get(key, index)))
            stash = config.setdefault('stashed_sources', {})
            menu = config.get('music_menu') or {}
            stash[current] = {'rooms': config.get('rooms', []), 'music_menu': {k: menu[k] for k in LIBRARY_KEYS if k in menu}}
            restored = stash.pop(source, None)
            for key in LIBRARY_KEYS: menu.pop(key, None)
            config['backend'] = source
            if restored:
                config['rooms'] = restored['rooms']
                menu.update(restored['music_menu'])
                if menu: config['music_menu'] = menu
                else: config.pop('music_menu', None)
            else:
                config['rooms'] = []
                if menu: config['music_menu'] = menu
                else: config.pop('music_menu', None)
                self.apply_rooms(config, [{'key': key} for key in defaults], preferred_library_key(config),
                                 source, listing, platforms)

        # Keep connection changes in commit order without holding the file
        # lock while waiting for the outgoing HA client to stop.
        with self.source_lock:
            self.update_config(change)
            if current == source: return unchanged
            if source == 'ha': self.connect_ha()
            elif self.ha: self.ha.close(); self.ha = None
            self.log({'event': 'source-switched', 'from': current, 'to': source})
            return self.reload_players()

    # Sonos -------------------------------------------------------------------------
    def sonos_hosts(self, config=None):
        return sonos_hosts((config if config is not None else self.config()).get('sonos'))

    @staticmethod
    def _read_sonos_household(hosts, *, discover_fallback):
        import sonos_upnp
        try:
            _, groups, zones = sonos_upnp.household(hosts, STATUS_TIMEOUT, discover_fallback=discover_fallback)
            listed = []
            for coordinator, members in groups:
                state, playing = sonos_playing(zones[coordinator]['base'])
                for uuid in members:
                    listed.append({'uuid': uuid, 'name': zones[uuid]['name'], 'base': zones[uuid]['base'],
                                   'state': state, 'playing': playing,
                                   'group': [zones[u]['name'] for u in members] if len(members) > 1 else []})
            return {'error': None, 'zones': listed}
        except (sonos_upnp.UPnPFault, OSError) as error:
            return {'error': 'No Sonos speakers answered (%s). Check that the bridge is on their network, '
                             'or add a speaker\'s address.' % error, 'zones': []}

    def _sonos_key(self):
        return self.sonos_generation, tuple(self.sonos_hosts())

    def sonos_household(self, fresh=False, hosts=None):
        """Share one configured discovery per generation. Explicit address tests are independent."""
        if hosts is not None:
            return self._read_sonos_household(hosts, discover_fallback=False)
        while True:
            with self.config_lock:
                key = self._sonos_key()
                cached_key, cached_at, cached = self.sonos_cache
                if not fresh and key == cached_key and time.monotonic() - cached_at < SONOS_FRESH:
                    return cached
                pending = self.sonos_pending.get(key)
                if pending is None:
                    self.sonos_pending[key] = threading.Event()
            fresh = False
            if pending is not None:
                pending.wait()
                continue
            try:
                result = self._read_sonos_household(list(key[1]), discover_fallback=True)
                with self.config_lock:
                    if key == self._sonos_key():
                        self.sonos_cache = (key, time.monotonic(), result)
                        return result
            finally:
                with self.config_lock:
                    self.sonos_pending.pop(key).set()

    def sonos_known(self):
        """The last read of the Sonos household without waiting for the network; a stale one
        starts a fresh read in the background."""
        with self.config_lock:
            key = self._sonos_key()
            cached_key, cached_at, cached = self.sonos_cache
            if key != cached_key: cached = None
            refresh = key not in self.sonos_pending and (cached is None or time.monotonic() - cached_at >= SONOS_FRESH)
        if refresh:
            threading.Thread(target=self.sonos_household, name='sonos-read', daemon=True).start()
        return cached or {'error': 'The Sonos speakers have not been read yet.', 'zones': []}

    def sonos(self):
        household = self.sonos_household()
        return {'hosts': self.sonos_hosts(), 'connected': not household['error'], 'error': household['error'],
                'speakers': sorted(z['name'] for z in household['zones'])}

    def test_sonos(self, hosts):
        household = self.sonos_household(hosts=check_hosts(hosts))
        if household['error']: return {'ok': False, 'message': household['error']}
        names = sorted(z['name'] for z in household['zones'])
        return {'ok': True, 'message': 'Found %d Sonos speaker%s: %s.' % (len(names), '' if len(names) == 1 else 's',
                                                                         ', '.join(names))}

    def save_sonos(self, hosts):
        hosts = check_hosts(hosts)
        def change(config):
            config.setdefault('sonos', {}).update(hosts=hosts)
            self.sonos_generation += 1
            self.sonos_cache = (None, 0, None)
        self.update_config(change)
        if self.source() == 'sonos': return self.reload_players()
        return {'applied': False, 'message': 'Saved. Sonos is used once you choose it as the speaker source.'}

    # speakers --------------------------------------------------------------------
    def player_runtime(self):
        """Only trust readiness belonging to the current player process."""
        running = False
        try:
            pid = int(self.players_pid.read_text())
            if pid <= 0: return {'running': False, 'ready': False, 'rooms': []}
            args = (Path('/proc') / str(pid) / 'cmdline').read_bytes().split(b'\0')
            running = os.fsencode(str(_HERE / 'zoneplayers.py')) in args
            status = json.loads((self.players_pid.parent / 'players-status.json').read_text())
            if running and status.get('pid') == pid:
                runtime = {'running': True, 'ready': True, 'rooms': status['rooms'],
                           'components': status.get('components', [])}
                if isinstance(status.get('smart_devices'), dict):
                    runtime['smart_devices'] = status['smart_devices']
                if isinstance(status.get('airplay'), dict):
                    runtime['airplay'] = status['airplay']
                if isinstance(status.get('spotify_smapi'), str):
                    runtime['spotify_smapi'] = status['spotify_smapi']
                return runtime
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {'running': running, 'ready': False, 'rooms': []}

    def speaker_health(self, config=None, wait=True):
        """Discovery, saved selection and active players must agree for a healthy status."""
        config = self.config() if config is None else config
        source = self.source(config)
        if source == 'sonos':
            household = self.sonos_household() if wait else self.sonos_known()
            available = {'sonos:' + z['uuid']: z['name'] for z in household['zones']
                         if z.get('state') != 'unavailable'}
        else:
            available = {key: friendly(state) for key, state in self.media_players().items()
                         if state.get('state') not in ('unavailable', 'unknown')}
        selected, missing, expected = [], [], []
        rooms = config.get('rooms', [])
        for index, room in enumerate(rooms):
            key = room_key(room)
            name = room.get('name') or available.get(key) or room.get('last_known_name') or key
            selected.append(name)
            expected.append({'key': key, 'slot': int(room.get('slot', index))})
            if room_key_ref(room) and key not in available: missing.append(name)
        runtime = self.player_runtime()
        active = [{'key': room['key'], 'slot': room['slot']} for room in runtime['rooms']]
        applied = runtime['ready'] and active == expected and all(
            not room.get('name') or room['name'] == actual['name']
            for room, actual in zip(rooms, runtime['rooms']))
        healthy = bool(rooms) and applied and not missing
        if not rooms:
            message = ('No speakers available on this network. They will appear automatically when found.'
                       if source == 'sonos' and not available and (config.get('sonos') or {}).get('follow_network', True)
                       else 'No speakers selected for the controller. Choose speakers on the Speakers page.')
        elif not runtime['running']:
            message = 'The controller’s speaker service is not running.'
        elif not applied:
            message = 'The saved speaker selection is waiting to be applied to the controller.'
        else:
            message = 'Ready for the controller: %s.' % ', '.join(selected)
        if missing:
            detail = 'Selected speakers unavailable: %s. Choose an available speaker on the Speakers page.' % ', '.join(missing)
            message = detail if applied else message + ' ' + detail
        return {'healthy': healthy, 'players_running': runtime['running'], 'selection_applied': applied,
                'selected': selected, 'missing': missing, 'message': message}

    def listing(self, source):
        """key -> the source's own name, for every speaker the source knows now."""
        if source == 'sonos':
            return {'sonos:' + zone['uuid']: zone['name'] for zone in self.sonos_household()['zones']}
        return {entity: friendly(state) for entity, state in self.media_players().items()}

    def airplay_status(self, config=None):
        config = self.config() if config is None else config
        settings = dict(config.get('airplay') or {})
        normalized = {
            'enabled': settings.get('enabled', True) is not False,
            'format': 'mp3' if str(settings.get('format') or '').lower() == 'mp3' else 'wav',
            'volume_sync': settings.get('volume_sync', True) is not False,
            'max_volume': max(1, min(100, int(settings.get('max_volume', 100)))),
        }
        runtime = self.player_runtime().get('airplay')
        if isinstance(runtime, dict):
            probe = runtime.get('probe') or {}
            devices = runtime.get('devices') or []
            sessions = runtime.get('sessions') or {}
        else:
            from cast_airplay import probe_airplay2
            probe = probe_airplay2(settings.get('binary') or None)
            devices, sessions = [], {}
        return {'settings': normalized, 'probe': probe, 'devices': devices, 'sessions': sessions}

    def save_airplay(self, payload):
        self.update_config(lambda config: apply_airplay_settings(config, payload))
        self.log({'event': 'airplay-settings-saved'})
        return self.reload_players()

    def speakers(self):
        config = self.config()
        source = self.source(config)
        rows, shown = [], set()
        hidden_icons = room_settings(config, 'room_icons')
        hidden_airplay = room_settings(config, 'room_airplay')
        airplay_info = self.airplay_status(config)
        airplay_devices = {d.get('room_key'): d for d in airplay_info.get('devices') or () if isinstance(d, dict)}
        airplay_sessions = airplay_info.get('sessions') or {}
        library = library_key(config)
        if source == 'sonos':
            zones = {'sonos:' + z['uuid']: z for z in self.sonos_household()['zones']}
            for room in config.get('rooms', []):
                key = room_key(room)
                shown.add(key)
                rows.append(sonos_row(key, zones.get(key), room, True, room.get('icon'),
                                      airplay=bool(room.get('airplay')),
                                      airplay_device=airplay_devices.get(key),
                                      airplay_session=airplay_sessions.get(key)))
            for key in sorted(zones, key=lambda k: zones[k]['name'].lower()):
                if key not in shown:
                    rows.append(sonos_row(key, zones[key], {}, False, hidden_icons.get(key),
                                          airplay=bool(hidden_airplay.get(key))))
        else:
            states, platforms = self.media_players(), self.platforms()
            for room in config.get('rooms', []):
                key = room_key(room)
                entity = key if key.startswith('media_player.') else None
                shown.add(key)
                rows.append(self.speaker_row(key, entity, states.get(entity), platforms, room.get('name'), True,
                                             room.get('icon'), airplay=bool(room.get('airplay')),
                                             airplay_device=airplay_devices.get(key),
                                             airplay_session=airplay_sessions.get(key)))
            for entity in sorted(states, key=lambda e: friendly(states[e]).lower()):
                if entity not in shown:
                    rows.append(self.speaker_row(entity, entity, states[entity], platforms, None, False,
                                                 hidden_icons.get(entity),
                                                 airplay=bool(hidden_airplay.get(entity))))
        return {'speakers': rows, 'library': library, 'library_entity': library, 'source': source,
                'preferred_library': preferred_library_key(config),
                'revision': speaker_revision(config),
                'speaker_health': self.speaker_health(config),
                'airplay': airplay_info,
                'source_label': SOURCES[source], 'source_connected': self.source_connected(source),
                'ha_connected': self.ha_connected(),
                'max_shown': MAX_SLOTS, 'icons': [{'name': n, 'label': l} for n, l, _ in room_icons.PICTURES],
                'icon_guesses': room_icons.GUESSES, 'default_icon': room_icons.DEFAULT}

    @staticmethod
    def speaker_row(key, entity, state, platforms, custom_name, shown, custom_icon=None,
                    airplay=False, airplay_device=None, airplay_session=None):
        attributes = (state or {}).get('attributes', {})
        ha_name = attributes.get('friendly_name') or (entity.split('.', 1)[-1].replace('_', ' ').title()
                                                      if entity else None)
        title, artist = attributes.get('media_title'), attributes.get('media_artist')
        return row(key, ha_name, custom_name, shown, custom_icon, entity=entity, simulated=entity is None,
                   missing=entity is not None and state is None, state=(state or {}).get('state'),
                   playing=' – '.join(x for x in (title, artist) if x) or None, sub=entity or '',
                   platform=platforms.get(entity) if entity else None,
                   sonos=platforms.get(entity) == 'sonos' if entity else False,
                   airplay=airplay, airplay_device=airplay_device, airplay_session=airplay_session)

    def save_speakers(self, payload):
        wanted = payload.get('rooms')
        if not isinstance(wanted, list): raise ApiError(400, 'Expected a list of rooms.')
        if len(wanted) > MAX_SLOTS: raise ApiError(400, 'The controller can show at most %d speakers.' % MAX_SLOTS)
        before = self.config()
        source = self.source(before)
        stale = 'The speaker source changed. Refresh the speaker list and try again.'
        if payload.get('source', source) != source: raise ApiError(409, stale)
        expected = speaker_revision(before)
        changed = 'The speaker list changed. Refresh the speaker list and try again.'
        if payload.get('revision', expected) != expected: raise ApiError(409, changed)
        listing, platforms = self.listing(source), self.platforms() if source == 'ha' else {}
        submitted_keys = {selection_key(item['key']) for item in wanted
                          if isinstance(item, dict) and isinstance(item.get('key'), str)}
        airplay_settings = payload.get('airplay_settings')
        def apply_all(config):
            if self.source(config) != source: raise ApiError(409, stale)
            # Compare inside the same file lock used by network reconciliation.
            # Legacy combined forms and automatic Sonos selections can omit a
            # room the editor never saw. Require a fresh view for removals.
            if expected != speaker_revision(config) or (
                    (source == 'sonos' or airplay_settings is not None) and 'revision' not in payload and
                    any(room_key(room) not in submitted_keys for room in config.get('rooms', []))):
                raise ApiError(409, changed)
            previous = preferred_library_key(config)
            if source == 'ha' and previous not in submitted_keys: previous = None
            library = payload.get('library', payload.get('library_entity', previous))
            if library is not None and not isinstance(library, str):
                raise ApiError(400, 'Choose a library speaker.')
            self.apply_rooms(config, wanted, library or None, source, listing, platforms)
            if airplay_settings is not None:
                apply_airplay_settings(config, airplay_settings)
        saved = self.update_config(apply_all)
        self.log({'event': 'speakers-saved', 'rooms': [r.get('key') for r in wanted]})
        return {**self.reload_players(), 'revision': speaker_revision(saved), 'library': library_key(saved),
                'preferred_library': preferred_library_key(saved)}

    @staticmethod
    def apply_rooms(config, wanted, library, source, listing, platforms, automatic=False):
        """Compatibility wrapper for the shared configuration rules."""
        return apply_rooms(config, wanted, library, source, listing, platforms, automatic=automatic)

    @staticmethod
    def reconcile_sonos_rooms(config, available, pending=None):
        """Compatibility wrapper for the shared configuration rules."""
        return reconcile_sonos_rooms(config, available, pending)

    # controllers -----------------------------------------------------------------
    def state(self):
        try: return json.loads(self.state_path.read_text())
        except FileNotFoundError: return {}

    def pairing_status(self):
        if not self.managed: return {'available': False, 'running': False}
        result = subprocess.run(['systemctl', 'show', 'cr100-pair.service',
                                 '--property=ActiveState', '--property=Result'],
                                capture_output=True, text=True, timeout=5, check=True)
        values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        return {'available': True, 'running': values.get('ActiveState') in ('activating', 'active', 'deactivating'),
                'failed': values.get('Result', 'success') != 'success'}

    def pair_controller(self):
        if not self.managed: raise ApiError(400, 'Pairing requires the installed bridge services.')
        subprocess.run(['systemctl', '--no-block', 'start', 'cr100-pair.service'],
                       capture_output=True, text=True, timeout=5, check=True)
        return {'message': 'Pairing started. Leave the CR100 on “Connect to a Sonos Component”.'}

    def set_channel(self, payload):
        """Move the household to channel 1, 6 or 11 and restart the radio link.

        Paired CR100s keep the household and key; one that loses the bridge scans
        channels 1, 6 and 11 and the link answers it on the new one. Channel 1 is the
        CR100 setup channel, so pairing there needs no channel visits.
        """
        if not self.managed: raise ApiError(400, 'Changing the channel requires the installed bridge services.')
        channel = (payload or {}).get('channel') if isinstance(payload, dict) else None
        freq = {value: key for key, value in FREQ_CHANNEL.items()}.get(channel) if type(channel) is int else None
        if freq is None: raise ApiError(400, 'Choose channel 1, 6 or 11.')
        if self.pairing_status().get('running'):
            raise ApiError(409, 'Wait for pairing to finish before changing the channel.')
        with (self.config_lock, self._pair_lock('Wait for pairing to finish before changing the channel.'),
              state_transaction(self.state_path)):
            state = self.state()
            if not state.get('household') or state.get('freq') not in FREQ_CHANNEL:
                raise ApiError(400, 'The bridge has not created its household yet. Start the bridge first.')
            if state['freq'] == freq:
                return {'channel': channel, 'changed': False, 'message': 'The bridge is already on channel %d.' % channel}
            previous = FREQ_CHANNEL[state['freq']]
            write_json(self.state_path, {**state, 'freq': freq}, mode=0o600)
        subprocess.run(['systemctl', '--no-block', 'restart', 'cr100-bridge.service'],
                       capture_output=True, text=True, timeout=5, check=True)
        self.log({'event': 'channel-changed', 'from': previous, 'to': channel})
        return {'channel': channel, 'changed': True,
                'message': 'Moving the bridge to channel %d. Awake controllers find it within about a minute; '
                           'a sleeping one finds it when you wake it.' % channel}

    def local_bssid(self, existing_state=None, imported_data=None):
        """Return this Pi's wlan0 MAC for hardware ACKs, falling back to saved/imported BSSID."""
        from bridge_service import radio_mac
        for candidate in (radio_mac,
                          lambda: (existing_state or {}).get('bssid'),
                          lambda: (imported_data or {}).get('bssid')):
            try:
                value = candidate()
                if value is not None:
                    return normalize_mac(value)
            except (OSError, ValueError):
                continue
        raise ApiError(400, 'Cannot determine the bridge Wi-Fi address (wlan0).')

    @staticmethod
    def _pairing_credentials(data, *, message, default_freq=None):
        household = data.get('household')
        freq = data.get('freq', default_freq)
        if (not isinstance(household, str) or not household.startswith('Sonos_')
                or len(household.encode('utf-8')) > 32 or type(freq) is not int or freq not in FREQ_CHANNEL):
            raise ApiError(400, message)
        return household, freq

    @contextlib.contextmanager
    def _pair_lock(self, busy='Wait for pairing to finish before importing.'):
        if not self.run_dir:
            yield
            return
        self.run_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(str(self.run_dir / 'pair.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, 'w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ApiError(409, busy) from None
            yield

    def export_pairing(self):
        """Return the household and its controllers, with their link keys, for another bridge."""
        state, config = self.state(), self.config()
        try:
            controllers = controller_records(state)
        except (ValueError, TypeError) as error:
            raise ApiError(400, str(error)) from error
        if not controllers:
            raise ApiError(400, 'Pair a controller before exporting.')
        household, freq = self._pairing_credentials(state, message='Pairing state is incomplete.')
        profiles = config.get('controllers')
        if not isinstance(profiles, dict):
            profiles = {}
        exported = []
        for record in controllers:
            entry = dict(record)
            profile = profiles.get(record['mac'])
            name = profile.get('name') if isinstance(profile, dict) else None
            if isinstance(name, str) and name:
                entry['name'] = name
            exported.append(entry)
        return {'version': PAIRING_EXPORT_VERSION, 'household': household, 'freq': freq, 'controllers': exported}

    def import_pairing(self, payload):
        """Import a portable pairing bundle or bridge-state.json, bound to this Pi's radio MAC."""
        data = payload['data'] if isinstance(payload, dict) and 'data' in payload else payload
        if not isinstance(data, dict):
            raise ApiError(400, 'Choose a valid pairing JSON file.')
        if 'version' in data and (type(data['version']) is not int or data['version'] != PAIRING_EXPORT_VERSION):
            raise ApiError(400, 'Unsupported pairing file version. Export it again from an up-to-date bridge.')
        if self.pairing_status().get('running'):
            raise ApiError(409, 'Wait for pairing to finish before importing.')
        household, freq = self._pairing_credentials(
            data, message='Pairing file must include a valid household and radio channel.', default_freq=2437)
        try:
            records = controller_records(data)
        except (ValueError, TypeError) as error:
            raise ApiError(400, str(error)) from error
        if not records:
            raise ApiError(400, 'The pairing file contains no controllers.')
        names = {}
        for item in data.get('controllers') or []:
            if isinstance(item, dict) and item.get('name') is not None:
                if not isinstance(item['name'], str) or not 0 < len(item['name'].strip()) <= MAX_ROOM_NAME:
                    raise ApiError(400, 'Give the controller a name up to %d characters.' % MAX_ROOM_NAME)
                names[normalize_mac(item['mac'])] = item['name'].strip()
        for record in records:
            record.pop('name', None)
        with self.config_lock, self._pair_lock():
            with state_transaction(self.state_path):
                existing = self.state()
                bssid = self.local_bssid(existing_state=existing, imported_data=data)
                uuid = 'RINCON_' + bssid.replace(':', '').upper() + '01400'
                try:
                    existing_controllers = bool(controller_records(existing))
                except (ValueError, TypeError):
                    existing_controllers = False
                same_household = existing.get('household') == household and existing_controllers
                if same_household:
                    merged = True
                    new_state = normalize_state({**existing, 'bssid': bssid, 'uuid': uuid, 'freq': freq,
                                                 'household': household})
                    for record in records:
                        new_state = merge_controller(new_state, record)
                else:
                    merged = False
                    new_state = normalize_state({'bssid': bssid, 'uuid': uuid, 'freq': freq,
                                                 'household': household, 'controllers': records})
                write_json(self.state_path, new_state, mode=0o600)
                with self.details_lock:
                    self.pairing_generation += 1
                    self.details.clear()
            if names:
                def update_names(config):
                    profiles = config.get('controllers')
                    if not isinstance(profiles, dict):
                        profiles = config['controllers'] = {}
                    for mac, name in names.items():
                        profile = profiles.get(mac)
                        if not isinstance(profile, dict):
                            profile = profiles[mac] = {}
                        if not merged or not profile.get('name'):
                            profile['name'] = name
                update_config_file(self.config_path, update_names)
        if self.managed:
            subprocess.run(['systemctl', '--no-block', 'restart', 'cr100-bridge.service'],
                           capture_output=True, text=True, timeout=5, check=True)
        else:
            self.reload_players()
        count = len(new_state['controllers'])
        self.log({'event': 'pairing-imported', 'household': household, 'bssid': bssid,
                  'controllers': count, 'merged': merged})
        return {'household': household, 'channel': FREQ_CHANNEL[freq], 'bssid': bssid,
                'controllers': count, 'merged': merged, 'restarted': self.managed,
                'message': 'Imported %d controller%s for %s.%s' % (
                    count, '' if count == 1 else 's', household,
                    ' Restarting the bridge.' if self.managed else '')}

    def controller_macs(self, state):
        return [controller['mac'] for controller in controller_records(state)]

    def _controller_for_edit(self, mac):
        with self.config_lock:
            generation = self.pairing_generation
        return self.spotify_controller(mac), generation

    def _update_controller_config(self, mac, generation, change):
        def update(config):
            if mac not in self.controller_macs(self.state()):
                raise ApiError(404, 'No such controller.')
            if generation != self.pairing_generation:
                raise ApiError(409, 'Controller pairing changed. Refresh the controller list and try again.')
            change(config)
        return self.update_config(update)

    @staticmethod
    def _controller_profile(config, mac):
        if config.get('controllers') is None: config['controllers'] = {}
        profiles = config['controllers']
        if profiles.get(mac) is None: profiles[mac] = {}
        return profiles[mac]

    def forget_controller(self, mac):
        """Remove one controller and everything kept for it. The running link drops it within a second.

        Its record and key go, with its name, components, reconnect setting, Spotify menu,
        staged firmware and cached details. Forgetting the last one leaves the household
        with no controllers, as on first run. Pairing it again adds it as a new controller.
        """
        try: mac = normalize_mac(mac)
        except ValueError: raise ApiError(400, 'Choose a valid controller.') from None
        busy = 'Wait for pairing to finish before forgetting a controller.'
        if self.pairing_status().get('running'): raise ApiError(409, busy)
        def drop_settings(config):
            if isinstance(config.get('controllers'), dict): config['controllers'].pop(mac, None)
            # A dormant legacy provider may become active again if the user
            # removes an explicit music_services list later.
            for settings in (provider_settings(config, 'spotify'), config.get('spotify_music_service')):
                if not isinstance(settings, dict): continue
                menus = settings.get('controller_menus')
                if isinstance(menus, dict): menus.pop(mac, None)

        failed = []
        with self.config_lock, self._pair_lock(busy), state_transaction(self.state_path):
            try:
                changed = remove_controller(self.state(), mac)
            except LookupError:
                raise ApiError(404, 'No such controller.') from None
            except (ValueError, TypeError) as error:
                raise ApiError(400, str(error)) from error
            # Keep pairing serialized through cleanup and the player reload.
            # If saving the profile fails the controller is still available to retry.
            try:
                update_config_file(self.config_path, drop_settings)
            except Exception as error:
                self.log({'event': 'forget-settings-failed', 'mac': mac, 'error': repr(error)})
                raise ApiError(500, 'Could not clear the settings. The controller is still paired.') from error
            write_json(self.state_path, changed, mode=0o600)
            with self.details_lock:
                self.pairing_generation += 1
                self.details.pop(mac, None)
            for step, label, cleanup in (
                    ('firmware-identity', 'firmware identity', lambda: self.updates().invalidate_firmware_identity(mac)),
                    ('update-cancel', 'firmware offer', lambda: self.updates().cancel_controller(
                        mac, reason='The controller was forgotten.'))):
                try:
                    cleanup()
                except Exception as error:
                    failed.append(label)
                    self.log({'event': 'forget-' + step + '-failed', 'mac': mac, 'error': repr(error)})
            reload = self.reload_players()
        remaining = len(changed['controllers'])
        self.log({'event': 'controller-forgotten', 'mac': mac, 'remaining': remaining})
        if failed:
            raise ApiError(500, 'Controller forgotten, but could not clear the %s.' % ' and '.join(failed))
        message = ('Forgotten. The bridge stops answering it within a few seconds. Pair it again to bring it back.'
                   if remaining else 'Forgotten. No controllers are paired now; pair one to use the bridge again.')
        if not reload['applied']: message += ' Player settings apply when the speaker service next starts.'
        return {'mac': mac, 'remaining': remaining, 'applied': reload['applied'], 'message': message}

    def link_status(self):
        """The radio link's latest stats line and recent events, from its log."""
        path = self.run_dir / 'link.jsonl' if self.run_dir else None
        if not path or not path.exists(): return {'running': False, 'stations': {}, 'events': []}
        with path.open('rb') as source:
            source.seek(max(0, path.stat().st_size - 256 * 1024))
            lines = source.read().decode('utf-8', 'replace').splitlines()
        stats, events = None, []
        for line in lines:
            try: record = json.loads(line)
            except ValueError: continue
            if record.get('event') == 'stats' and 'wall' in record: stats = record
            elif record.get('event') in LINK_EVENTS: events.append(record)
        if not stats: return {'running': False, 'stations': {}, 'events': []}
        offset = stats['wall'] - stats['t']   # wall clock of this link process's t = 0
        timeline = [{'event': e['event'], 'time': round(offset + e['t'], 1), 'reason': e.get('reason'),
                     **({'mac': e['mac'].lower()} if e.get('mac') else {})}
                    for e in events if e['t'] <= stats['t'] + 60]
        age = max(0.0, time.time() - stats['wall'])
        stations = {}
        for station in stats.get('stations', []):   # 'last heard' counted to now, not to the log line
            heard = station.get('last_heard_s')
            stations[station['mac'].lower()] = {**station, 'last_heard_s': None if heard is None else round(heard + age, 1)}
        return {'running': age < LINK_FRESH, 'stations': stations, 'events': timeline}

    def leases(self):
        """Only current controller routes. A previous address is never a polling target."""
        return {mac: ip for ip, mac in self.controller_registry.addresses(fresh=True).items()}

    def _current_details(self, mac, ip):
        with self.details_lock:
            details = self.details.get(mac)
            if not details: return {}
            observed = details.get('details_at')
            if (not ip or ip != details.get('_address') or observed is None
                    or not 0 <= time.time() - observed < DETAILS_TTL):
                self.details.pop(mac, None)
                return {}
            return {key: value for key, value in details.items() if key != '_address'}

    def controllers(self):
        state, config = self.state(), self.config()
        names = config.get('controllers') or {}
        link, ips = self.link_status(), self.leases()
        macs = self.controller_macs(state)
        result = []
        for index, mac in enumerate(macs):
            station = link['stations'].get(mac)
            status, label = controller_status(link['running'], station)
            details = self._current_details(mac, ips.get(mac))
            result.append({'mac': mac, 'name': (names.get(mac) or {}).get('name') or
                           ('Controller' if index == 0 else 'Controller %d' % (index + 1)),
                           'status': status, 'status_label': label, 'ip': ips.get(mac),
                           'auto_reconnect': (names.get(mac) or {}).get('auto_reconnect') is not False,
                           'remote_ready': self.remote.supported(mac),
                           'update_prompt_ready': self.remote.supports_update_prompt(mac),
                           'last_heard_s': station.get('last_heard_s') if station else None,
                           'visible_components': None if visible_components(config, mac) is None else
                               list((names.get(mac) or {}).get('visible_components', [])),
                           'bridge_firmware_available': self.bridge_firmware_path().is_file(),
                           'firmware_identity': self.firmware_identity(mac),
                           'events': [event for event in link['events'] if event.get('mac') == mac or
                                      (not event.get('mac') and (len(macs) == 1 or
                                       event['event'] in ('radio-lost', 'radio-reopened')))][-12:],
                           **details})
        payload = {'controllers': result, 'household': state.get('household'),
                'speaker_health': self.speaker_health(config, wait=False),
                'channel': FREQ_CHANNEL.get(state.get('freq')), 'radio_running': link['running'],
                'multi_controller': True, 'max_name_length': MAX_ROOM_NAME, 'pairing': self.pairing_status()}
        runtime = self.player_runtime()
        if runtime.get('ready') and isinstance(runtime.get('smart_devices'), dict):
            payload['smart_devices'] = runtime['smart_devices']
        return payload

    def rename_controller(self, mac, name):
        name = name.strip() if isinstance(name, str) else ''
        if not 0 < len(name) <= MAX_ROOM_NAME: raise ApiError(400, 'Give the controller a name up to %d characters.'
                                                               % MAX_ROOM_NAME)
        controller, generation = self._controller_for_edit(mac)
        mac = controller['mac']
        self._update_controller_config(mac, generation, lambda c: self._controller_profile(c, mac).update(name=name))
        return {'message': 'Renamed.'}

    def save_controller_reconnect(self, mac, payload):
        controller, generation = self._controller_for_edit(mac)
        if not isinstance(payload, dict) or type(payload.get('enabled')) is not bool:
            raise ApiError(400, 'Reconnect attempts must be enabled or paused.')
        enabled = payload['enabled']
        def update(config):
            self._controller_profile(config, controller['mac'])['auto_reconnect'] = enabled
        self._update_controller_config(controller['mac'], generation, update)
        return {'controller': controller, 'auto_reconnect': enabled,
                'message': 'Saved. Applies within a few seconds while the bridge is running.'}

    def updates(self):
        if self._online_update_management is None:
            from online_updates import UpdateManager
            self._online_update_management = UpdateManager(self.config_path)
        return self._online_update_management

    def firmware_identity(self, mac):
        """Last verified firmware identity, shared across controller features."""
        try:
            return self.updates().firmware_identity(mac)
        except (OSError, ValueError):
            return {'mac': mac, 'classification': 'stock', 'release': None,
                    'version': None, 'build_id': None, 'observed_at': None, 'expires_at': None, 'fresh': False}

    def _with_withdrawal_warning(self, status):
        warning = withdrawal_warning(self._firmware_catalog.cache_dir, status.get('sha256'))
        if not warning:
            return status
        direct_only = status.get('source') in ('latest', 'bridge-package', 'catalog')
        if direct_only:
            warning += ' Upload the .upd file directly to continue.'
        return {**status, 'withdrawal_warning': warning, 'requires_upload': direct_only}

    def default_cfw(self, *, refresh=False):
        """Describe the latest stable RE100 firmware from the signed release catalog."""
        if self.default_cfw_path is not None:
            candidate = _candidate_file(self.default_cfw_path)
            if candidate is None:
                return {'available': False}
            size, metadata = candidate
            release = metadata.get('cfw_release')
            filename = f'cr100-custom-4.3.2-{release.lower()}.upd' if release else self.default_cfw_path.name
            return {'available': True, 'source': 'local', 'filename': filename, 'bytes': size, **metadata}
        return self._firmware_catalog.latest(refresh=refresh)

    def resolve_default_cfw_package(self):
        """Return (local_path, metadata) for the latest stable custom firmware, downloading if needed."""
        if self.default_cfw_path is not None:
            package = self.default_cfw()
            if not package.get('available'):
                raise ApiError(404, 'No custom firmware package is available. Choose a .upd file instead.')
            return self.default_cfw_path, package
        return self._firmware_catalog.ensure_latest_package(refresh=True)

    def bridge_firmware_path(self):
        return self.config_path.parent / 'firmware' / 'controller.upd'

    def controller_firmware(self, mac, command=None, payload=None, upload=None, filename=None):
        controller = self.spotify_controller(mac)
        current = self._current_details(controller['mac'], self.leases().get(controller['mac'])).get('firmware')
        if command in ('install', 'cancel', 'prompt'):
            payload = payload or {}
            selection_id, expected = payload.get('selection_id'), payload.get('sha256')
            if command == 'install' and type(payload.get('force', False)) is not bool:
                raise ApiError(400, 'Force update must be true or false.')
            if not isinstance(selection_id, str) or not selection_id.strip() or expected is None:
                raise ApiError(409, 'Review the current firmware selection before continuing.')
            if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
                raise ApiError(400, 'Review the firmware SHA-256 before continuing.')
        try:
            manager = self.updates()
            if command == 'bridge-package':
                upload = self.bridge_firmware_path()
                if not upload.is_file():
                    raise ApiError(404, 'No firmware file is available on the bridge. Choose a .upd file.')
                filename = upload.name
            elif command == 'latest':
                upload, package = self.resolve_default_cfw_package()
                filename = package['filename']
            if command in ('upload', 'bridge-package', 'latest'):
                status = manager.stage_controller(controller['mac'], upload, filename=filename,
                                                  current_version=current, arm=False, source=command,
                                                  expected_sha256=package.get('sha256') if command == 'latest' else None)
            elif command == 'install':
                status = manager.arm_controller(controller['mac'], force_prompt=payload.get('force', False),
                                                current_version=current, expected_sha256=expected,
                                                expected_selection_id=selection_id,
                                                allow_unverified=payload.get('allow_unverified', False))
            elif command == 'cancel':
                status = manager.cancel_controller(controller['mac'], expected_selection_id=selection_id,
                                                   expected_sha256=expected)
            elif command == 'prompt':
                status = manager.status(controller['mac'])
                if (not status['armed'] or status.get('sha256') != expected
                        or status.get('selection_id') != selection_id):
                    raise ApiError(409, 'Offer the reviewed firmware before opening its update prompt.')
                self.remote.show_update_prompt(controller['mac'])
            else:
                status = manager.status(controller['mac'])
            return {'controller': controller, 'current_version': current,
                    'firmware': {'selection_id': None, **self._with_withdrawal_warning(status)},
                    'update_prompt_ready': self.remote.supports_update_prompt(controller['mac']),
                    'firmware_identity': self.firmware_identity(controller['mac']),
                    'default_cfw': self.default_cfw()}
        except ValueError as error:
            raise ApiError(getattr(error, 'status', 400), str(error)) from error

    def bootstrap_manager(self):
        if self._stock_bootstrap_management is None:
            from stock_bootstrap import BootstrapManager
            self._stock_bootstrap_management = BootstrapManager(
                config_path=self.config_path, state_path=self.state_path,
                run_dir=self.run_dir or self.config_path.parent,
                players_pid_path=self.players_pid,
                storage_dir=self.config_path.parent / 'stock-bootstrap')
        return self._stock_bootstrap_management

    def stock_bootstrap(self, mac, command=None, payload=None, upload=None, filename=None, key_path=None):
        """Run the separate stock-controller bootstrap, never Online Updates."""
        controller = self.spotify_controller(mac)
        target = controller['mac']
        try:
            manager = self.bootstrap_manager()
            if command == 'stage':
                snapshot = manager.stage(target, upload, filename, key_path=key_path)
            elif command == 'stage-default':
                pkg_path, package = self.resolve_default_cfw_package()
                snapshot = manager.stage(target, pkg_path, package['filename'], catalog_sha256=package.get('sha256'))
            elif command == 'start':
                if self.firmware_identity(target)['classification'] == 'custom':
                    raise ApiError(409, 'This controller was identified as running custom firmware. Use Online Updates for a later release.')
                snapshot = manager.start(target)
            elif command == 'confirm-screen':
                snapshot = manager.confirm_screen(target)
            elif command == 'confirm-flash':
                expected = (payload or {}).get('sha256')
                if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected):
                    raise ApiError(400, 'Confirm the displayed firmware SHA-256 before flashing.')
                snapshot = manager.confirm_flash(target, expected)
            elif command == 'cancel':
                snapshot = manager.cancel(target)
            else:
                snapshot = manager.status(target)
            if snapshot.get('sha256'):
                path = self.config_path.parent / 'stock-bootstrap' / target.replace(':', '') / 'candidate.upd'
                candidate = _candidate_file(path, snapshot['sha256'])
                if candidate:
                    snapshot = {**snapshot, **candidate[1]}
            return {'controller': controller, 'bootstrap': self._with_withdrawal_warning(snapshot),
                    'firmware_identity': self.firmware_identity(target),
                    'default_cfw': self.default_cfw()}
        except ValueError as error:
            raise ApiError(getattr(error, 'status', 400), str(error)) from error

    def update_status(self):
        try:
            manager = self.updates()
            return {'controllers': {mac: self._with_withdrawal_warning(status)
                                    for mac, status in manager.status().items()},
                    'bridge': manager.bridge_status()}
        except ValueError as error:
            raise ApiError(getattr(error, 'status', 400), str(error)) from error

    def bridge_release_updater(self):
        with self.bridge_update_lock:
            if self._bridge_release_updater is None:
                from bridge_updater import BridgeReleaseUpdater
                self._bridge_release_updater = BridgeReleaseUpdater(self.config_path)
            return self._bridge_release_updater

    def _reconcile_bridge_update(self, updater):
        """Read the restart worker's receipt under bridge_update_lock, keeping its token private."""
        job = self.bridge_update_job
        if job and job.get('status') != 'restarting': return
        token = self._bridge_update_token
        if job and not token: return
        receipt = updater.activation_status(token) if job else updater.activation_status()
        if (not isinstance(receipt, dict) or receipt.get('origin') != 'web'
                or receipt.get('status') not in ('restarting', 'completed', 'failed')
                or not isinstance(receipt.get('token'), str) or not receipt['token']
                or not isinstance(receipt.get('target_commit'), str) or type(receipt.get('percent')) is not int
                or (job and (receipt['token'] != token or receipt.get('target_commit') != job.get('target_commit')))):
            return
        self._bridge_update_token = receipt['token']
        public = {key: receipt[key] for key in ('status', 'percent', 'target_commit')}
        if receipt.get('error'):
            public['error'] = str(receipt['error']).replace(receipt['token'], '[redacted]')[:256]
        self.bridge_update_job = public

    def _require_bridge_idle(self, updater):
        self._reconcile_bridge_update(updater)
        if self.bridge_update_job.get('status') in ('downloading', 'installing', 'restarting'):
            raise ApiError(409, 'A bridge update is already in progress.')

    def bridge_info(self):
        from build_info import read
        updater = self.bridge_release_updater()
        with self.bridge_update_lock:
            self._reconcile_bridge_update(updater)
            job = dict(self.bridge_update_job)
        return {'build': read(updater.current_root), **updater.channel_status(),
                'updates_enabled': self.managed, 'update': job}

    def set_bridge_update_channel(self, channel, after_merge):
        if not self.managed:
            raise ApiError(409, 'Bridge updates require the installed bridge service.')
        updater = self.bridge_release_updater()
        try:
            with self.bridge_update_lock:
                self._require_bridge_idle(updater)
                updater.set_channel(channel, after_merge=after_merge)
        except ValueError as error:
            raise ApiError(400, str(error)) from error
        except RuntimeError as error:
            raise ApiError(409, str(error)) from error
        except OSError as error:
            raise ApiError(502, 'Could not change the update channel. ' + str(error)[:256]) from error
        return updater.check_for_update(force=True)

    def check_bridge_update(self, *, force=True):
        if not self.managed:
            raise ApiError(409, 'Bridge updates require the installed bridge service.')
        offer = self.bridge_release_updater().check_for_update(force=force)
        if offer.get('error'):
            raise ApiError(502, 'Could not check for bridge updates. ' + offer['error'])
        return offer

    def install_bridge_update(self, target, branch=None, repo=None):
        if not isinstance(target, str) or not re.fullmatch(r'[0-9a-f]{40}', target):
            raise ApiError(400, 'Check for updates and choose an available bridge release.')
        offer = self.check_bridge_update(force=False)
        if (not offer['available'] or target != offer['target_commit']
                or (branch is not None and branch != offer.get('branch'))
                or (repo is not None and repo != offer.get('repo'))):
            raise ApiError(409, 'The update has changed. Check for updates again.')
        updater = self.bridge_release_updater()
        with self.bridge_update_lock:
            self._require_bridge_idle(updater)
            self._bridge_update_token = None
            self.bridge_update_job = {'status': 'downloading', 'percent': 0, 'target_commit': target}
            worker = threading.Thread(target=self._install_bridge_release, args=(offer,),
                                      name='web-bridge-update', daemon=True)
            try:
                worker.start()
            except RuntimeError as error:
                self.bridge_update_job = {}
                raise ApiError(503, 'Could not start the bridge update. Try again.') from error
        return {'status': 'downloading', 'target_commit': target}

    def _install_bridge_release(self, offer):
        updater = self.bridge_release_updater()
        token = secrets.token_urlsafe(24)
        with self.bridge_update_lock:
            self._bridge_update_token = token

        def progress(status, percent):
            with self.bridge_update_lock:
                if self._bridge_update_token == token:
                    self.bridge_update_job.update(status=status, percent=percent)

        try:
            updater.download(token, offer, lambda percent: progress('downloading', percent))
            updater.install(token, offer, lambda percent: progress('installing', percent))
            progress('restarting', 100)
            updater.schedule_restart()
        except Exception as error:
            message = (str(error) or 'Bridge update failed.').replace(token, '[redacted]')[:256]
            self.log({'event': 'web-bridge-update-failed', 'error': message})
            with self.bridge_update_lock:
                if self._bridge_update_token == token:
                    self.bridge_update_job.update(status='failed', error=message)
        finally:
            # Manual updates have a single participant and no coordinator to retire the job.
            updater.discard(token)

    def component_inventory(self, config, mac, runtime=None):
        """Configured rooms plus current About components; keep unavailable saved choices."""
        enabled = {item['key']: {**item, 'enabled': True} for item in configured_components(config)}
        room_keys = set(enabled)
        if room_keys:
            enabled[BRIDGE_COMPONENT] = {'key': BRIDGE_COMPONENT, 'name': 'CR100 Bridge',
                                         'kind': 'bridge', 'enabled': True}
        runtime = self.player_runtime() if runtime is None else runtime
        for item in runtime.get('components', []):
            key, kind = item.get('key'), item.get('kind')
            if not isinstance(key, str) or kind not in ('room', 'about', 'bridge'): continue
            if key in enabled:
                enabled[key]['name'] = item.get('name') or enabled[key]['name']
            elif kind == 'about' and set(item.get('parent_keys', [])) & room_keys:
                enabled[key] = {**item, 'enabled': True}
        known = dict(enabled)
        # A source/network switch must not discard saved preferences. Show known
        # disabled rooms without allowing a controller to enable them globally.
        for source in (config.get('stashed_sources') or {}).values():
            for item in configured_components(source):
                known.setdefault(item['key'], {**item, 'enabled': False})
        for key, room in ((config.get('sonos') or {}).get('room_preferences') or {}).items():
            if key.startswith('sonos:'):
                known.setdefault(key, {'key': key, 'name': room.get('name') or room.get('last_known_name') or key,
                                       'kind': 'room', 'enabled': False})
        for key in config.get('player_slots') or {}:
            canonical = 'ha:' + key if key.startswith('media_player.') else key
            if canonical.startswith(('ha:', 'sonos:')):
                known.setdefault(canonical, {'key': canonical, 'name': key, 'kind': 'room', 'enabled': False})
        selection = visible_components(config, mac)
        for key in selection or ():
            known.setdefault(key, {'key': key, 'name': key, 'kind': 'about', 'enabled': False})
        if not room_keys and BRIDGE_COMPONENT in known: known[BRIDGE_COMPONENT]['enabled'] = False
        for item in known.values():
            item['selected'] = item['enabled'] if selection is None else item['key'] in selection
            parents = item.get('parent_keys', [])
            item['parent_names'] = [known[key]['name'] for key in parents if key in known]
            item['effective'] = item['enabled'] and item['selected'] and (not parents or any(
                key in known and known[key]['enabled'] and (selection is None or key in selection) for key in parents))
        return sorted(known.values(), key=lambda item: (not item['enabled'], item['kind'] != 'room', item['name'].lower()))

    def controller_components(self, mac):
        controller = self.spotify_controller(mac)
        config = self.config()
        selection = ((config.get('controllers') or {}).get(controller['mac']) or {}).get('visible_components')
        return {'controller': controller, 'visible_components': selection,
                'components': self.component_inventory(config, controller['mac'])}

    def controller_remote(self, mac, payload=None, *, execute=False):
        controller = self.spotify_controller(mac)
        mac = controller['mac']
        runtime = self.player_runtime()
        selection = visible_components(self.config(), mac)
        rooms = {}
        for room in runtime['rooms']:
            key = room['key']
            if key.startswith('media_player.'):
                key = room_component_key(('ha', key), room['slot'])
            elif key.startswith('sim:'):
                key = room_component_key(None, room['slot'])
            if selection is None or key in selection:
                rooms[key] = room
        if not execute:
            return {'controller': controller, 'ready': self.remote.supported(mac),
                    'firmware_identity': self.firmware_identity(mac),
                    'menus': REMOTE_MENUS,
                    'rooms': [{'id': key, 'name': room['name']} for key, room in rooms.items()]}
        action = payload.get('action') if isinstance(payload, dict) else None
        if not isinstance(action, str) or action not in REMOTE_ACTIONS:
            raise ApiError(400, 'Choose a supported controller action.')
        argument = ''
        if action == 'now_playing':
            from zoneplayers import player_mac
            room = payload.get('room')
            if not isinstance(room, str) or room not in rooms:
                raise RemoteCommandError(404, 'room_unavailable',
                                         'Choose a room available to this controller.')
            argument = 'RINCON_' + player_mac(rooms[room]['slot']).replace(':', '').upper() + '01400'
        return self.remote.execute(mac, action, argument)

    def controller_api_list(self):
        names = self.config().get('controllers') or {}
        return {'controllers': [{'mac': mac, 'name': (names.get(mac) or {}).get('name') or 'Controller',
                                 'ready': self.remote.supported(mac)}
                                for mac in self.controller_macs(self.state())]}

    def controller_api_options(self, mac):
        return {**self.controller_remote(mac), 'actions': list(REMOTE_ACTIONS)}

    def controller_api_action(self, target, payload):
        action = payload.get('action')
        if not isinstance(action, str) or action not in REMOTE_ACTIONS:
            raise ApiError(400, 'Choose a supported controller action.')
        required = {'action', 'room'} if action == 'now_playing' else {'action'}
        if payload.keys() != required or (action == 'now_playing' and
                                           not (isinstance(payload['room'], str) and payload['room'])):
            raise ApiError(400, 'Now Playing requires a room ID. Other actions take only an action name.')
        if target != 'all':
            result = self.controller_remote(target, payload, execute=True)
            return {'controller': target, 'action': action, 'ok': True, **result}

        targets = self.controller_macs(self.state())
        if not targets:
            raise RemoteCommandError(404, 'no_controllers', 'No controllers are paired with this bridge.')

        def run(mac):
            try:
                result = self.controller_remote(mac, payload, execute=True)
                return {'controller': mac, 'ok': True, 'status': 200, **result}
            except ApiError as error:
                return {'controller': mac, 'ok': False, 'status': error.status,
                        **controller_api_error(error)}
            except Exception as error:
                self.log({'event': 'controller-api-error', 'mac': mac, 'error': repr(error)})
                return {'controller': mac, 'ok': False, 'status': 500,
                        'code': 'bridge_error', 'error': 'The bridge could not send this command.'}

        with ThreadPoolExecutor(max_workers=min(16, len(targets))) as pool:
            results = list(pool.map(run, targets))
        return {'action': action, 'ok': all(row['ok'] for row in results), 'results': results}

    def save_controller_components(self, mac, payload):
        controller, generation = self._controller_for_edit(mac)
        if not isinstance(payload, dict) or 'visible_components' not in payload:
            raise ApiError(400, 'Choose components, or use the household selection.')
        runtime = self.player_runtime()
        def update(config):
            known = {item['key'] for item in self.component_inventory(config, controller['mac'], runtime)}
            try: selection = validate_selection(payload['visible_components'], known)
            except ValueError as error: raise ApiError(400, str(error)) from None
            profile = self._controller_profile(config, controller['mac'])
            if selection is None: profile.pop('visible_components', None)
            else: profile['visible_components'] = selection
        self._update_controller_config(controller['mac'], generation, update)
        return {**self.reload_players(), **self.controller_components(controller['mac'])}

    def poll_controllers(self):
        while not self.stop.wait(1 if not self.details else DETAILS_POLL):
            try: self.refresh_details()
            except Exception as error: self.log({'event': 'controller-poll-failed', 'error': repr(error)})

    def refresh_details(self):
        with self.details_lock:
            generation = self.pairing_generation
        link, ips = self.link_status(), self.leases()
        for mac in self.controller_macs(self.state()):
            station, ip = link['stations'].get(mac), ips.get(mac)
            self._current_details(mac, ip)
            heard = station.get('last_heard_s') if station else None
            if not link['running'] or not ip or heard is None or heard > 60: continue
            details = read_cr100_status(ip)
            # Multiple /status reads may span a lease change or a forget.
            ips = self.leases()
            with self.details_lock:
                if generation != self.pairing_generation: return
                if ips.get(mac) != ip:
                    self.details.pop(mac, None)
                elif details:
                    self.details[mac] = {**details, '_address': ip, 'details_at': time.time()}

    # Spotify ---------------------------------------------------------------------
    def spotify_settings(self):
        settings = provider_settings(self.config(), 'spotify')
        return settings, resolve(self.config_path, settings.get('token_file'), 'spotify-token.json')

    @staticmethod
    def _spotify_for_write(config):
        """Adding a menu or preference must not implicitly register a service."""
        current = provider_settings(config, 'spotify')
        if current: return current
        if 'music_services' not in config and config.get('spotify_music_service') is None:
            config.pop('spotify_music_service', None)
        settings = provider_settings(config, 'spotify', create=True)
        settings['enabled'] = False
        return settings

    def spotify(self):
        from spotify_auth import DEFAULT_REDIRECT_URI, status
        from spotify_client import grant_id
        from spotify_folders import FOLDER_CLIENT_ID
        settings, token_file = self.spotify_settings()
        client_id = settings.get('client_id', '')
        authorized = bool(client_id) and status(client_id, token_file).get('authorized', False)
        grant = grant_id(client_id, token_file) if authorized else None
        with self.data.lock:
            account = self.data.values.get('spotify_account') if grant and grant == self.data.values.get('spotify_grant') else None
        pending = self.spotify_pending
        playback_token = resolve(self.config_path, (settings.get('folders') or {}).get('token_file'),
                                 'spotify-folders-token.json')
        playback_status = status(FOLDER_CLIENT_ID, playback_token)
        return {'enabled': bool(settings) and settings.get('enabled', True), 'name': settings.get('name', 'Spotify'),
                'mode': str(settings.get('mode') or 'bridge').strip().lower(),
                'client_id': client_id, 'redirect_uri': settings.get('redirect_uri', DEFAULT_REDIRECT_URI),
                'authorized': authorized, 'account': account,
                'account_revision': hashlib.sha256(('web-spotify:' + grant).encode()).hexdigest() if grant else None,
                'autoplay': settings.get('autoplay') is True,
                'autoplay_connected': playback_status.get('authorized', False)
                                      and 'streaming' in playback_status.get('scopes', ()),
                'signing_in': bool(pending and pending['expires'] > time.time())}

    def spotify_resources(self):
        """Reuse the read-only library reader; config changes replace its background worker."""
        from spotify_client import SpotifyClient
        from spotify_folders import make_folder_provider
        settings, token_file = self.spotify_settings()
        signature = json.dumps({'client_id': settings.get('client_id'), 'token_file': str(token_file),
                                'folders': settings.get('folders') or {}}, sort_keys=True)
        with self.spotify_resource_lock:
            if self.spotify_resources_cache and self.spotify_resources_cache[0] == signature:
                return self.spotify_resources_cache[1:]
            if self.spotify_resources_cache:
                self.spotify_resources_cache[2].close()
            client = (self.spotify_factory or SpotifyClient)(settings.get('client_id', ''), token_file, log=self.log)
            provider = (self.folder_factory or make_folder_provider)(self.config_path, settings, client, log=self.log)
            provider.start()
            self.spotify_resources_cache = signature, client, provider
            return client, provider

    def spotify_controller(self, mac):
        mac = str(mac).lower()
        if not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac):
            raise ApiError(400, 'Choose a valid controller.')
        if mac not in self.controller_macs(self.state()):
            raise ApiError(404, 'That controller is not paired with this bridge.')
        names = self.config().get('controllers') or {}
        return {'mac': mac, 'name': (names.get(mac) or {}).get('name') or 'Controller'}

    def spotify_menu(self, mac):
        from spotify_menu import menu_for_controller
        controller = self.spotify_controller(mac)
        settings, _ = self.spotify_settings()
        return {'controller': controller, 'items': menu_for_controller(settings, controller['mac'])}

    def save_spotify_menu(self, mac, payload):
        from spotify_menu import validate_items
        controller, generation = self._controller_for_edit(mac)
        try:
            items = validate_items(payload.get('items'))
        except (ValueError, TypeError) as error:
            raise ApiError(400, str(error)) from None
        def change(config):
            settings = self._spotify_for_write(config)
            settings.setdefault('controller_menus', {})[controller['mac']] = {'items': items}
        self._update_controller_config(controller['mac'], generation, change)
        return {**self.reload_players(), 'controller': controller, 'items': items}

    # controller preview ------------------------------------------------------------
    def previews(self):
        with self._preview_lock:
            if self._preview_store is None:
                from controller_preview import PreviewStore
                self._preview_store = PreviewStore(self.config_path.resolve().parent / 'controller-preview',
                                                   self.updates().packages, log=self.log)
            return self._preview_store

    def preview_token(self, session, mac):
        """Binds a preview's SMAPI URL to the signed-in page (Ruffle cannot send X-Bridge)."""
        message = ('%s|%s' % (session or '', mac)).encode()
        return hmac.new(self.preview_secret, message, hashlib.sha256).hexdigest()[:32]

    def _preview_response(self, controller, session, status):
        settings, _ = self.spotify_settings()
        result = {'controller': controller, 'service_name': settings.get('name') or 'Spotify',
                  'smapi_url': '/api/spotify/preview/%s/smapi?t=%s' % (controller['mac'],
                                                                     self.preview_token(session, controller['mac'])),
                  **{key: status[key] for key in ('available', 'can_fetch', 'firmware', 'reason', 'source')
                     if key in status}}
        if status['available']:
            base = '/api/spotify/preview-files/%s/' % status['key']
            result['movie'] = base + 'MainUI.swf'
            result['fonts'] = [base + 'fonts/' + name for name in status['fonts']]
        return result

    def spotify_preview(self, mac, session):
        """How the Spotify page shows this controller's menu: the controller's own interface
        (from uploaded firmware, run by Ruffle) or, without one, the page's drawing and why."""
        controller = self.spotify_controller(mac)
        try:
            status = self.previews().status(controller['mac'])
        except Exception as error:
            self.log({'event': 'controller-preview-failed', 'error': repr(error)[:200]})
            status = {'available': False, 'reason': 'The controller preview could not be prepared. Check the bridge log.'}
        return self._preview_response(controller, session, status)

    def fetch_spotify_preview(self, mac, session):
        """Download Sonos 4.3.2 firmware on demand to build the controller preview."""
        from controller_preview import PreviewError
        controller = self.spotify_controller(mac)
        try:
            status = self.previews().fetch(controller['mac'])
        except PreviewError as error:
            status = {'available': False, 'can_fetch': True, 'reason': str(error)}
        except Exception as error:
            self.log({'event': 'controller-preview-fetch-failed', 'error': repr(error)[:200]})
            status = {'available': False, 'can_fetch': True,
                      'reason': 'Could not download controller firmware 4.3.2 from Sonos.'}
        return self._preview_response(controller, session, status)

    def preview_file(self, key, name):
        path = self.previews().path(key, name)
        if path is None: raise ApiError(404, 'Not found.')
        return Raw(path.read_bytes(), PREVIEW_TYPES[path.suffix], cache='private, max-age=31536000, immutable')

    def spotify_preview_smapi(self, mac, raw):
        """Forward one browse call to the running Spotify service as this controller.

        Faults travel with HTTP 200: AVM1's XML.sendAndLoad drops the body of any other
        status, and the controller UI shows the fault string in its own popup.
        """
        from smapi_service import PREVIEW_HEADER, PREVIEW_METHODS, SMAPI_NS, SOAP_NS
        controller = self.spotify_controller(mac)
        def fault(message, code='Server.ServiceUnavailable'):
            envelope = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="%s"><s:Body><s:Fault>'
                        '<faultcode>s:%s</faultcode><faultstring>%s</faultstring></s:Fault></s:Body></s:Envelope>'
                        % (SOAP_NS, code, html.escape(message, quote=False)))
            return Raw(envelope.encode(), 'text/xml; charset=utf-8')
        try:
            if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper(): raise ValueError
            import xml.etree.ElementTree as ET
            body = ET.fromstring(raw).find('{%s}Body' % SOAP_NS)
            method = body[0].tag if body is not None and len(body) == 1 else ''
        except (ValueError, IndexError, SyntaxError):
            method = ''
        if not method.startswith('{%s}' % SMAPI_NS) or method[len(SMAPI_NS) + 2:] not in PREVIEW_METHODS:
            return fault('The preview can only browse.', 'Client.InvalidRequest')
        uri = urllib.parse.urlsplit(self.player_runtime().get('spotify_smapi') or '')
        if uri.scheme != 'http' or uri.path != '/smapi' or not uri.hostname:
            return fault("The bridge's Spotify service is not running. If you just saved, try again in a few seconds.")
        import http.client
        connection = http.client.HTTPConnection(uri.hostname, uri.port or 80, timeout=PREVIEW_SMAPI_TIMEOUT)
        try:
            connection.request('POST', '/smapi', raw, {'Content-Type': 'text/xml; charset="utf-8"',
                                                     PREVIEW_HEADER: controller['mac']})
            reply = connection.getresponse()
            data = reply.read(4 * 1024 * 1024 + 1)
        except OSError:
            return fault("The bridge's Spotify service is restarting. Try again in a few seconds.")
        finally:
            connection.close()
        if reply.status not in (200, 500) or len(data) > 4 * 1024 * 1024:
            return fault("The bridge's Spotify service did not answer. Try again in a few seconds.")
        return Raw(data, 'text/xml; charset=utf-8')

    def spotify_library(self):
        from spotify_client import SpotifyError
        client, provider = self.spotify_resources()
        grant = getattr(client, 'grant_id', lambda: None)
        initial = grant()
        playlists, error, offset = [], None, 0
        try:
            for _ in range(20):
                page = client.get('/me/playlists', {'offset': offset, 'limit': 50})
                batch = page.get('items')
                if not isinstance(batch, list): raise ApiError(502, 'Spotify returned an unreadable playlist list.')
                for item in batch:
                    if not isinstance(item, dict): continue
                    ident, name = item.get('id'), item.get('name')
                    if isinstance(ident, str) and re.fullmatch(r'[A-Za-z0-9]{22}', ident) and isinstance(name, str):
                        playlists.append({'uri': 'spotify:playlist:' + ident, 'name': name})
                if not page.get('next') or not batch: break
                offset += len(batch)
        except SpotifyError as failure:
            error = 'Spotify playlists could not be loaded. Check sign-in or try again shortly.'
            self.log({'event': 'spotify-menu-library-failed', 'status': failure.status})
        if initial != grant():
            playlists, error = [], 'Spotify sign-in changed. Reload the library.'
        return {'folders': provider.get_tree(), 'playlists': playlists,
                'folder_status': provider.status(), 'playlist_error': error}

    def spotify_resolve(self, value):
        from spotify_client import SpotifyError
        from spotify_menu import normalize_spotify_uri
        try: uri = normalize_spotify_uri(value)
        except (ValueError, TypeError) as error: raise ApiError(400, str(error)) from None
        _, kind, ident = uri.split(':')
        client, _ = self.spotify_resources()
        try: item = client.get('/%ss/%s' % (kind, ident))
        except SpotifyError:
            raise ApiError(400, 'Spotify could not read that item. Check the link and account access.') from None
        if not isinstance(item.get('name'), str): raise ApiError(502, 'Spotify returned an item without a name.')
        return {'uri': uri, 'name': item['name'], 'kind': 'single' if kind == 'album' and item.get('album_type') == 'single' else kind}

    def spotify_folders_refresh(self):
        from spotify_client import SpotifyError
        _, provider = self.spotify_resources()
        try: provider.refresh(force=True)
        except SpotifyError:
            tree = provider.get_tree()
            return {'folder_status': provider.status(), 'folders': tree, 'refreshed': False,
                    'message': ('Folder refresh failed. The last complete library is still available.' if tree else
                                'Folder refresh failed. Check your Spotify sign-in and try again.')}
        return {'folder_status': provider.status(), 'folders': provider.get_tree(), 'refreshed': True, 'message': 'Spotify folders refreshed.'}

    def spotify_folder_snapshot(self):
        _, provider = self.spotify_resources()
        return {'folder_status': provider.status(), 'folders': provider.get_tree()}

    def _spotify_folder_destination(self):
        settings, _ = self.spotify_settings()
        return resolve(self.config_path, (settings.get('folders') or {}).get('token_file'), 'spotify-folders-token.json')

    def spotify_folders_begin(self):
        from spotify_auth import AUTHORIZE_ENDPOINT, pkce_pair
        from spotify_folders import FOLDER_CLIENT_ID, FOLDER_REDIRECT_URI, FOLDER_SCOPES
        verifier, challenge = pkce_pair()
        pending = {'verifier': verifier, 'state': secrets.token_urlsafe(24), 'redirect_uri': FOLDER_REDIRECT_URI,
                   'client_id': FOLDER_CLIENT_ID, 'expires': time.time() + SPOTIFY_SIGN_IN_TTL}
        with self.spotify_resource_lock:
            pending['token_file'] = self._spotify_folder_destination()
            self.spotify_folder_pending = pending
        return {'url': AUTHORIZE_ENDPOINT + '?' + urllib.parse.urlencode({
            'response_type': 'code', 'client_id': FOLDER_CLIENT_ID, 'redirect_uri': FOLDER_REDIRECT_URI,
            'state': pending['state'], 'scope': ' '.join(FOLDER_SCOPES),
            'code_challenge_method': 'S256', 'code_challenge': challenge}), 'redirect_uri': FOLDER_REDIRECT_URI}

    def spotify_folders_finish(self, pasted):
        from spotify_client import SpotifyError
        from spotify_folders import FOLDER_REDIRECT_URI, folder_token_lock
        with self.spotify_resource_lock:
            pending = self.spotify_folder_pending
            if not pending or pending['expires'] <= time.time():
                raise ApiError(400, 'Start again with Connect Spotify folders; that sign-in expired.')
            if not isinstance(pasted, str) or len(pasted) > 16384:
                raise ApiError(400, 'Paste the whole address from Spotify.')
            try: parsed, expected = urllib.parse.urlsplit(pasted.strip()), urllib.parse.urlsplit(FOLDER_REDIRECT_URI)
            except ValueError: raise ApiError(400, 'Paste the full local address Spotify sent you to.') from None
            if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path) or parsed.fragment:
                raise ApiError(400, 'Paste the full local address Spotify sent you to.')
            values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            states, codes = values.get('state', []), values.get('code', [])
            if len(states) != 1 or not hmac.compare_digest(states[0].encode('utf-8'), pending['state'].encode('ascii')):
                raise ApiError(400, 'That address is from a different folder sign-in. Start again.')
            if values.get('error'):
                self.spotify_folder_pending = None
                raise ApiError(400, 'Spotify reports that folder access was declined.')
            if len(codes) != 1 or not 0 < len(codes[0]) <= 8192:
                raise ApiError(400, 'Paste the whole address containing code and state.')
            self.spotify_folder_pending = None  # one use, including failed exchanges
            token_file = self._spotify_folder_destination()
            if pending['token_file'] != token_file:
                raise ApiError(400, 'Folder settings changed. Start again with Connect Spotify folders.')
            try:
                with folder_token_lock(token_file):
                    self.token_exchange(pending, codes[0], token_file)
            except (SpotifyError, ApiError):
                raise ApiError(400, 'Spotify folder access could not be saved. Try signing in again.') from None
            self.log({'event': 'spotify-folders-signed-in'})
        result = self.spotify_folders_refresh()
        # Authorization is complete even if a later network refresh fails. Its
        # safe status keeps the retry action available without repeating consent.
        result['message'] = ('Spotify folder access connected.' if result['refreshed'] else
                             'Folder access connected. Refresh the library when Spotify is available.')
        return result

    def save_spotify(self, payload):
        if not isinstance(payload, dict):
            raise ApiError(400, 'Expected a Spotify settings object.')
        patch = {}
        for key in ('enabled', 'autoplay'):
            if key in payload:
                if not isinstance(payload[key], bool):
                    raise ApiError(400, '%s must be on or off.' % key.title())
                patch[key] = payload[key]
        if 'mode' in payload:
            mode = str(payload.get('mode') or '').strip().lower()
            if mode not in ('bridge', 'sonos'):
                raise ApiError(400, 'Spotify mode must be bridge or sonos.')
            patch['mode'] = mode
        if 'client_id' in payload:
            client_id = str(payload.get('client_id') or '').strip()
            if client_id and not re.fullmatch(r'[0-9a-fA-F]{32}', client_id):
                raise ApiError(400, 'A Spotify Client ID is 32 letters and digits, from the Spotify developer dashboard.')
            patch['client_id'] = client_id
        if 'name' in payload:
            name = str(payload.get('name') or '').strip() or 'Spotify'
            if len(name) > 24: raise ApiError(400, 'Keep the service name to 24 characters.')
            patch['name'] = name
        if not patch: return {'applied': True, 'message': 'No Spotify settings changed.'}
        live_preference_only = client_changed = False
        def change(config):
            nonlocal live_preference_only, client_changed
            settings = self._spotify_for_write(config)
            # Read the latest controller edits in the same transaction as the
            # patch. Never write a pre-lock snapshot back over another writer.
            current = {'enabled': True, 'mode': 'bridge', 'name': 'Spotify', 'client_id': '', **settings}
            client_changed = 'client_id' in patch and patch['client_id'] != current['client_id']
            live_preference_only = 'autoplay' in patch and all(
                key == 'autoplay' or current[key] == value for key, value in patch.items())
            settings.update(patch)
        with self.spotify_resource_lock:
            self.update_config(change)
            if client_changed:
                self._invalidate_spotify_login()
        if live_preference_only:
            # The provider reads this flag in place. Restarting its player
            # process would discard the currently playing continuation session.
            return {'applied': True, 'message': 'Saved. The current track keeps playing; '
                    'Autoplay controls what follows your queued music.'}
        return self.reload_players()

    def _invalidate_spotify_login(self):
        self.spotify_pending = self.spotify_folder_pending = None
        self.spotify_generation += 1
        self.data.update(spotify_account=None, spotify_grant=None)

    def _spotify_destination(self):
        from spotify_auth import DEFAULT_REDIRECT_URI
        settings, token_file = self.spotify_settings()
        return settings.get('client_id', ''), settings.get('redirect_uri', DEFAULT_REDIRECT_URI), token_file

    def spotify_begin(self):
        from spotify_auth import authorization_url, pkce_pair
        with self.spotify_resource_lock:
            client_id, redirect_uri, token_file = self._spotify_destination()
            if not client_id: raise ApiError(400, 'Save your Spotify Client ID first.')
            verifier, challenge = pkce_pair()
            state = secrets.token_urlsafe(24)
            self.spotify_generation += 1
            self.spotify_pending = {'verifier': verifier, 'state': state, 'redirect_uri': redirect_uri,
                                    'client_id': client_id, 'expires': time.time() + SPOTIFY_SIGN_IN_TTL,
                                    'token_file': token_file, 'generation': self.spotify_generation}
        return {'url': authorization_url(client_id, redirect_uri, state, challenge)}

    def _check_spotify_login(self, pending):
        if (not pending or pending['expires'] <= time.time() or pending['generation'] != self.spotify_generation
                or self._spotify_destination() != (pending['client_id'], pending['redirect_uri'], pending['token_file'])):
            raise ApiError(400, 'Start again with Sign in to Spotify; that sign-in expired.')

    def spotify_finish(self, pasted):
        from spotify_client import read_token_file, token_file_lock, write_token_file
        with self.spotify_resource_lock:
            pending = self.spotify_pending
            self._check_spotify_login(pending)
            if not isinstance(pasted, str) or len(pasted) > 16384:
                raise ApiError(400, 'Paste the whole address from Spotify.')
            try: query = urllib.parse.urlsplit(pasted.strip()).query or pasted.strip().lstrip('?')
            except ValueError: raise ApiError(400, 'Paste the whole address from Spotify.') from None
            values = urllib.parse.parse_qs(query, keep_blank_values=True)
            codes, states = values.get('code', []), values.get('state', [])
            matches = len(states) == 1 and hmac.compare_digest(states[0].encode('utf-8'), pending['state'].encode('ascii'))
            if values.get('error'):
                if matches:
                    self.spotify_pending = None
                raise ApiError(400, 'Spotify reports that access was declined.')
            if len(codes) != 1 or not codes[0] or len(states) != 1:
                raise ApiError(400, 'Paste the whole address from the page Spotify sent you to. It contains "code=".')
            if not matches:
                raise ApiError(400, 'That address is from a different sign-in. Start again with Sign in to Spotify.')
            self.spotify_pending = None

        # Do slow network operations outside the lock. A concurrent sign-out,
        # config edit or new login must be able to supersede this exchange.
        with tempfile.TemporaryDirectory(prefix='spotify-login-') as directory:
            staged = Path(directory) / 'token.json'
            self.token_exchange(pending, codes[0], staged)
            try: account = self.profile_fetch(pending['client_id'], staged)
            except Exception as error:
                self.log({'event': 'spotify-profile-failed', 'error': repr(error)}); account = None
            token = read_token_file(staged, pending['client_id'])
            token['grant_id'] = secrets.token_hex(32)
            with self.spotify_resource_lock, token_file_lock(pending['token_file']), self.config_lock:
                self._check_spotify_login(pending)
                write_token_file(pending['token_file'], token)
                self.data.update(spotify_account=account, spotify_grant=token['grant_id'])
        self.log({'event': 'spotify-signed-in'})
        return {'message': 'Signed in to Spotify.'}

    def spotify_sign_out(self):
        from spotify_client import token_file_lock, write_token_file
        with self.spotify_resource_lock:
            settings, token_file = self.spotify_settings()
            self._invalidate_spotify_login()
            with token_file_lock(token_file):
                write_token_file(token_file, {'client_id': settings.get('client_id', ''), 'authorization_required': True})
        self.log({'event': 'spotify-signed-out'})
        return {'message': 'Signed out of Spotify.'}

    # Sonos SMAPI forwarding -------------------------------------------------------
    def _ha_sonos_speaker_ip(self, config):
        if not self.ha_connected():
            return ''
        try:
            entities = self.ha.call({'type': 'config/entity_registry/list'}, 4)
            devices = self.ha.call({'type': 'config/device_registry/list'}, 4)
        except Exception:
            return ''
        if not isinstance(entities, list) or not isinstance(devices, list):
            return ''
        from sonos_queue_art import _device_base
        from sonos_smapi import _host_from_url
        by_id = {d.get('id'): d for d in devices if isinstance(d, dict)}
        preferred = library_key(config)
        candidates = []
        for entry in entities:
            if not isinstance(entry, dict) or entry.get('platform') != 'sonos':
                continue
            entity_id = entry.get('entity_id') or ''
            if not entity_id.startswith('media_player.'):
                continue
            base = _device_base((by_id.get(entry.get('device_id')) or {}).get('configuration_url'))
            host = _host_from_url(base or '')
            if host:
                if entity_id == preferred:
                    return host
                candidates.append(host)
        return candidates[0] if candidates else ''

    def _smapi_speaker(self, config, *, fresh=False):
        from sonos_smapi import _host_from_url, resolve_sonos_speaker
        smapi = config.get('sonos_smapi') or {}
        explicit = _host_from_url(smapi.get('host', ''))
        if explicit:
            return explicit, 'configured'
        source = self.source(config)
        if source == 'ha':
            ha_ip = self._ha_sonos_speaker_ip(config)
            if ha_ip:
                return ha_ip, 'home-assistant'
        else:
            household = self.sonos_household(fresh=fresh)
            for zone in household.get('zones') or ():
                host = _host_from_url(zone.get('base', ''))
                if host:
                    return host, 'sonos-backend'
        return resolve_sonos_speaker(config, allow_ssdp=fresh and self.smapi_discover is None)

    def music_services(self, fresh=False):
        from sonos_smapi import SPOTIFY_UPSTREAM_IDS, discover_sonos_services
        config = self.config()
        smapi = config.get('sonos_smapi') or {}
        sp_settings = provider_settings(config, 'spotify')
        sp_mode = str(sp_settings.get('mode') or 'bridge').strip().lower()
        sp_enabled = bool(sp_settings) and sp_settings.get('enabled', True)
        disabled = {int(v) for v in (smapi.get('disabled_services') or []) if str(v).isdecimal()}
        speaker_ip, speaker_source = self._smapi_speaker(config, fresh=fresh)
        discovered = []
        error = None if speaker_ip else 'No Sonos speakers answered. Check the network or enter a speaker address.'
        speaker_name = ''
        if speaker_ip:
            with self.smapi_lock:
                cached_at, cached_ip, cached = self.smapi_cache
                if not fresh and cached is not None and cached_ip == speaker_ip and time.monotonic() - cached_at < SONOS_FRESH:
                    discovered, error = cached
                else:
                    try:
                        reader = self.smapi_discover or discover_sonos_services
                        discovered = list(reader(speaker_ip))
                        error = None
                    except Exception as exc:
                        discovered, error = [], str(exc)
                    self.smapi_cache = (time.monotonic(), speaker_ip, (discovered, error))
        services = []
        for entry in discovered:
            sid = int(entry['id'])
            if not speaker_name and entry.get('speaker_name'):
                speaker_name = entry['speaker_name']
            is_spotify = sid in SPOTIFY_UPSTREAM_IDS
            services.append({
                'id': sid,
                'name': entry['name'],
                'auth_type': entry.get('auth_type', ''),
                'active': bool(entry.get('active', False)),
                'needs_reauth': bool(entry.get('needs_reauth', False)),
                'enabled': (sp_mode == 'sonos' and sp_enabled) if is_spotify else (sid not in disabled),
                'is_spotify': is_spotify,
            })
        return {
            'enabled': bool(smapi.get('enabled', False)),
            'host': smapi.get('host', ''),
            'disabled_services': sorted(disabled),
            'backend': self.source(config),
            'spotify_mode': sp_mode,
            'spotify_enabled': sp_enabled,
            'speaker_ip': speaker_ip,
            'speaker_name': speaker_name,
            'speaker_source': speaker_source,
            'error': error,
            'services': services,
        }

    def save_music_services(self, payload):
        if not isinstance(payload, dict):
            raise ApiError(400, 'Expected a music services settings object.')
        if 'enabled' in payload and not isinstance(payload['enabled'], bool):
            raise ApiError(400, 'Music service forwarding must be on or off.')
        host = str(payload.get('host') or '').strip()
        if host:
            if any(ch.isspace() for ch in host) or '/' in host or len(host) > 253:
                raise ApiError(400, 'Enter a Sonos speaker IP address or hostname, without http:// or paths.')
        if 'disabled_services' in payload and 'service_changes' in payload:
            raise ApiError(400, 'Choose either individual service changes or a replacement list.')
        replacement = payload.get('disabled_services', [])
        changes = payload.get('service_changes', {})
        if not isinstance(replacement, list):
            raise ApiError(400, 'disabled_services must be a list of service IDs.')
        if not isinstance(changes, dict) or not all(type(enabled) is bool for enabled in changes.values()):
            raise ApiError(400, 'service_changes must map service IDs to true or false.')

        def service_id(value):
            if str(value).isdecimal():
                try:
                    sid = int(value)
                    if sid > 0: return sid
                except ValueError:
                    pass
            raise ApiError(400, 'Each service ID must be a positive integer.')

        replacement_ids = {service_id(value) for value in replacement}
        patch = {service_id(value): enabled for value, enabled in changes.items()}
        if len(patch) != len(changes):
            raise ApiError(400, 'Each service can have only one change.')
        if not patch and not payload.keys() & {'enabled', 'host', 'disabled_services'}:
            return {'applied': True, 'message': 'No music service settings changed.'}

        def change(config):
            smapi = dict(config.get('sonos_smapi') or {})
            if 'enabled' in payload:
                smapi['enabled'] = payload['enabled']
            if 'host' in payload:
                if host: smapi['host'] = host
                else: smapi.pop('host', None)
            if patch or 'disabled_services' in payload:
                # Merge individual switches with the latest list under the
                # shared file lock, including services absent from this view.
                disabled = {service_id(v) for v in smapi.get('disabled_services') or ()} if patch else replacement_ids
                for sid, enabled in patch.items():
                    if enabled: disabled.discard(sid)
                    else: disabled.add(sid)
                if disabled: smapi['disabled_services'] = sorted(disabled)
                else: smapi.pop('disabled_services', None)
            config['sonos_smapi'] = smapi

        self.update_config(change)
        with self.smapi_lock:
            self.smapi_cache = (0, '', None)
        return self.reload_players()

    # overview --------------------------------------------------------------------
    def overview(self):
        controllers = self.controllers()['controllers']
        best = min((c['status'] for c in controllers), key=STATUS_ORDER.index, default='none')
        source = self.source()
        return {'controller': best, 'controllers_connected': sum(c['status'] in ('connected', 'dozing')
                                                                  for c in controllers),
                'controllers': len(controllers), 'home_assistant': self.ha_connected(),
                'source': SOURCES[source], 'source_connected': self.source_connected(source, wait=False),
                'speaker_health': self.speaker_health(wait=False)}


STATUS_ORDER = ['connected', 'dozing', 'searching', 'away', 'radio-off', 'none']


def controller_status(running, station):
    if not running: return 'radio-off', 'Bridge radio is not running'
    if not station: return 'away', 'Not seen yet'
    heard = station.get('last_heard_s')
    if station.get('associated') and not station.get('searching'):
        return ('connected', 'Connected') if heard is not None and heard < CONNECTED_WITHIN \
            else ('dozing', 'Connected, idle')
    if heard is None or heard > AWAY_AFTER: return 'away', 'Asleep or out of range'
    return 'searching', 'Reconnecting'


def read_cr100_status(ip):
    """Signal, firmware, uptime and recent link drops from a CR100's own /status pages."""
    def page(name):
        url = 'http://%s:3400/status/%s' % (ip, name)
        with urllib.request.urlopen(url, timeout=STATUS_TIMEOUT) as response:
            return html.unescape(re.sub(r'<[^>]+>', '', response.read(512 * 1024).decode('utf-8', 'replace')))
    try:
        assoc, uptime = page('getassoc'), page('uptime')
    except (OSError, ValueError):
        return None
    details = {}
    match = re.search(r'rssi = (\d+)', assoc)
    if match: details['signal'] = signal_bars(int(match.group(1)))
    seconds = parse_uptime(uptime)
    if seconds is not None: details['uptime_s'] = seconds
    try:
        version = page('VERSION').strip().splitlines()
        if version: details['firmware'] = version[0].strip()[:40]
    except (OSError, ValueError):
        pass
    try:
        dmesg = page('dmesg')
        drops = [int(t) for t in re.findall(r'\((\d+)\)Lost connectivity', dmesg)]
        if seconds is not None: details['drops_last_hour'] = sum(1 for t in drops if t > seconds - 3600)
    except (OSError, ValueError):
        pass
    return details


def signal_bars(rssi):
    """Atheros RSSI is dB above the noise floor; four bars like the CR100's own icon."""
    return sum(rssi >= limit for limit in (10, 20, 30, 40))


def parse_uptime(text):
    match = re.search(r'up\s+(?:(\d+)\s+days?,\s*)?(?:(\d+):(\d+)|(\d+)\s+min)', text)
    if not match: return None
    days, hours, minutes, only_minutes = match.groups()
    return int(days or 0) * 86400 + (int(hours) * 3600 + int(minutes) * 60 if hours else int(only_minutes) * 60)


def row(key, source_name, custom_name, shown, custom_icon, entity=None, simulated=False, missing=False, state=None,
        playing=None, sub='', platform=None, sonos=False, airplay=False, airplay_device=None, airplay_session=None):
    """One line of the speakers page."""
    name = custom_name or source_name or key.split(':', 1)[-1]
    custom_icon = room_icons.picture(custom_icon) or ''   # older configs may name a same-picture room
    return {'key': key, 'entity': entity, 'name': name, 'custom_name': custom_name or '',
            'icon': custom_icon or room_icons.guess(name), 'custom_icon': custom_icon,
            'source_name': source_name, 'ha_name': source_name, 'shown': shown, 'simulated': simulated,
            'missing': missing, 'state': state, 'playing': playing, 'sub': sub, 'platform': platform, 'sonos': sonos,
            'airplay': bool(airplay),
            'airplay_running': bool(airplay_device and airplay_device.get('running')),
            'airplay_error': (airplay_device.get('error') or '') if isinstance(airplay_device, dict) else '',
            'airplay_session': airplay_session}


SONOS_STATES = {'PLAYING': 'playing', 'PAUSED_PLAYBACK': 'paused', 'TRANSITIONING': 'buffering', 'STOPPED': 'idle'}


def sonos_row(key, zone, room, shown, custom_icon=None, airplay=False, airplay_device=None, airplay_session=None):
    if not room_key_ref(room) and shown:   # a simulated room alongside Sonos speakers
        return row(key, None, room.get('name'), True, custom_icon, simulated=True,
                   airplay=airplay, airplay_device=airplay_device, airplay_session=airplay_session)
    sub = urllib.parse.urlsplit(zone['base']).hostname if zone else key[len('sonos:'):]
    if zone and zone['group']: sub += ' · grouped with ' + ', '.join(n for n in zone['group'] if n != zone['name'])
    return row(key, zone['name'] if zone else room.get('last_known_name'), room.get('name'), shown, custom_icon, missing=zone is None,
               state=zone['state'] if zone else None, playing=zone['playing'] if zone else None, sub=sub,
               platform='sonos', sonos=True, airplay=airplay, airplay_device=airplay_device,
               airplay_session=airplay_session)


def sonos_playing(base):
    """('playing' | 'paused' | ..., 'title – artist' or None) for a group coordinator."""
    from sonos_upnp import UPnPFault, parse_didl, soap
    from sonos_backend import READ_TIMEOUT
    try:
        state = soap(base, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)], READ_TIMEOUT)
        position = soap(base, 'AVTransport', 'GetPositionInfo', [('InstanceID', 0)], READ_TIMEOUT)
    except UPnPFault:
        return 'unavailable', None
    track = next(iter(parse_didl(position.get('TrackMetaData'))), {})
    stream = track.get('stream_content', '')
    title = stream if stream and not stream.startswith('ZPSTR_') else track.get('title')
    playing = ' – '.join(x for x in (title, None if stream else track.get('artist')) if x) or None
    return SONOS_STATES.get(state.get('CurrentTransportState'), 'idle'), playing


def check_hosts(value):
    """Sonos speaker addresses from the page: a list or one comma/space separated string."""
    hosts = value if isinstance(value, list) else re.split(r'[\s,]+', value or '')
    hosts = [h.strip() for h in hosts if isinstance(h, str) and h.strip()]
    if len(hosts) > MAX_HOSTS: raise ApiError(400, 'List at most %d speaker addresses.' % MAX_HOSTS)
    for host in hosts:
        if not re.fullmatch(r'[A-Za-z0-9.-]{1,253}(:\d{1,5})?', host):
            raise ApiError(400, '%s is not a speaker address. Use an address like 192.168.1.30.' % host)
    return hosts


def friendly(state):
    return ((state or {}).get('attributes') or {}).get('friendly_name') or ''


def check_url(url):
    url = (url or '').strip().rstrip('/')
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ApiError(400, 'Enter the Home Assistant address, like http://homeassistant.local:8123.')
    return url


def default_ha_factory(url, token, log):
    from ha_client import HomeAssistant
    return HomeAssistant(url, token, log)


def default_token_exchange(pending, code, token_file):
    from spotify_auth import TOKEN_ENDPOINT
    from spotify_client import SpotifyError, _json_request, save_token_response, token_file_lock
    try:
        with token_file_lock(token_file):
            response = _json_request('POST', TOKEN_ENDPOINT, fields={
                'grant_type': 'authorization_code', 'client_id': pending['client_id'], 'code': code,
                'redirect_uri': pending['redirect_uri'], 'code_verifier': pending['verifier']})
            save_token_response(token_file, pending['client_id'], response)
    except SpotifyError as error:
        raise ApiError(400, 'Spotify did not accept that sign-in (%s). Start again.' % error.message) from None


def default_profile_fetch(client_id, token_file):
    from spotify_client import SpotifyClient
    me = SpotifyClient(client_id, token_file, log=lambda record: None).get('/me')
    return {'name': me.get('display_name') or me.get('id'), 'plan': me.get('product')}


# --- HTTP -------------------------------------------------------------------------
def ui_version():
    """Use the installed build, or fingerprint the UI for unpacked/local edits."""
    from build_info import read
    build = read()
    if build['commit'] and not build['dirty']:
        return build['commit'][:16]
    digest = hashlib.sha256()
    for name in ('index.html', 'app.js', 'app.css', 'controller.svg', 'favicon.svg',
                 'vendor/dm-sans/dm-sans-latin-wght.woff2', 'vendor/ruffle/ruffle.js'):
        digest.update((STATIC_DIR / name).read_bytes())
    return digest.hexdigest()[:16]


def make_handler(bridge, auth, log):
    # Pin the version to this process, including during an atomic release switch.
    version = ui_version()
    routes = {}

    def route(method, pattern, public=False, binary=False, controller_token=False, csrf='header'):
        def register(function):
            routes.setdefault(method, []).append((re.compile(pattern + '$'), function, public, binary,
                                                  controller_token, csrf))
            return function
        return register

    def controller_target(segment):
        try:
            return normalize_mac(urllib.parse.unquote(segment))
        except ValueError:
            raise ApiError(400, 'Choose a valid controller MAC address.') from None

    @route('GET', '/api/session', public=True)
    def session(handler, body, match):
        return {'authenticated': auth.valid(handler.session_token()),
                'password_set': auth.password_set,
                'password_disabled': auth.password_disabled}

    @route('POST', '/api/setup', public=True)
    def setup(handler, body, match):
        disable = body.get('disable_password')
        if disable is not None and not isinstance(disable, bool):
            raise ApiError(400, 'disable_password must be a boolean.')
        with auth.lock:
            if auth.password_set: raise ApiError(409, 'A password is already set. Sign in with it.')
            if auth.password_disabled: raise ApiError(409, 'Initial setup is already complete.')
            if disable:
                auth.disable_password()
                log({'event': 'password-disabled', 'from': handler.client_address[0]})
                return {'authenticated': True, 'password_disabled': True}
            auth.set_password(body.get('password'))
        log({'event': 'password-set', 'from': handler.client_address[0]})
        handler.new_cookie = auth.new_session()
        return {'authenticated': True, 'password_disabled': False}

    @route('POST', '/api/login', public=True)
    def login(handler, body, match):
        # A password change must also revoke logins already being verified.
        with auth.lock:
            if auth.password_disabled:
                return {'authenticated': True, 'password_disabled': True}
            if not auth.login(body.get('password'), handler.client_address[0]):
                log({'event': 'login-failed', 'from': handler.client_address[0]})
                raise ApiError(401, 'That password is not right.')
            handler.new_cookie = auth.new_session()
        return {'authenticated': True, 'password_disabled': False}

    @route('POST', '/api/logout', public=True)
    def logout(handler, body, match):
        auth.end(handler.session_token())
        handler.new_cookie = ''
        return {'authenticated': auth.password_disabled, 'password_disabled': auth.password_disabled}

    @route('POST', '/api/password')
    def change_password(handler, body, match):
        disable = body.get('disable')
        if disable is not None and not isinstance(disable, bool):
            raise ApiError(400, 'disable must be a boolean.')
        with auth.lock:
            if disable:
                if auth.password_disabled:
                    return {'message': 'Bridge password is already disabled.', 'password_disabled': True}
                if not auth.check(body.get('current')):
                    raise ApiError(400, 'The current password is not right.')
                auth.disable_password()
                handler.new_cookie = ''
                log({'event': 'password-disabled', 'from': handler.client_address[0]})
                return {'message': 'Password disabled. Anyone on your network can open this page without signing in.',
                        'password_disabled': True}
            if auth.password_disabled:
                auth.set_password(body.get('password'))
                token = auth.new_session()
                auth.keep_session(token)
                handler.new_cookie = token
                log({'event': 'password-set', 'from': handler.client_address[0]})
                return {'message': 'Password enabled.', 'password_disabled': False}
            if not auth.check(body.get('current')): raise ApiError(400, 'The current password is not right.')
            auth.set_password(body.get('password'))
            auth.keep_session(handler.session_token())
        return {'message': 'Password changed.', 'password_disabled': False}

    route('GET', '/api/controller-api-tokens')(lambda h, b, m: {'tokens': auth.controller_tokens()})
    route('POST', '/api/controller-api-tokens')(lambda h, b, m: auth.create_controller_token(b.get('name')))
    route('POST', r'/api/controller-api-tokens/([0-9a-f]{16})/revoke')(
        lambda h, b, m: auth.revoke_controller_token(m.group(1)))

    @route('GET', r'/api/v1/openapi\.json', public=True)
    def controller_openapi(handler, body, match):
        return json.loads((STATIC_DIR / 'swagger' / 'openapi.json').read_text())

    route('GET', '/api/v1/controllers', controller_token=True)(lambda h, b, m: bridge.controller_api_list())
    route('GET', r'/api/v1/controllers/([^/]+)/remote', controller_token=True)(
        lambda h, b, m: bridge.controller_api_options(controller_target(m.group(1))))

    @route('POST', r'/api/v1/controllers/([^/]+)/remote', controller_token=True)
    def controller_action(handler, body, match):
        target = match.group(1)
        return bridge.controller_api_action('all' if target == 'all' else controller_target(target), body)

    route('GET', '/api/overview')(lambda h, b, m: bridge.overview())
    route('GET', '/api/speakers')(lambda h, b, m: bridge.speakers())
    route('PUT', '/api/speakers')(lambda h, b, m: bridge.save_speakers(b))
    route('GET', '/api/airplay')(lambda h, b, m: bridge.airplay_status())
    route('PUT', '/api/airplay')(lambda h, b, m: bridge.save_airplay(b))
    route('GET', '/api/controllers')(lambda h, b, m: bridge.controllers())
    route('POST', '/api/controllers/pair')(lambda h, b, m: bridge.pair_controller())
    route('PUT', '/api/controllers/channel')(lambda h, b, m: bridge.set_channel(b))
    route('POST', '/api/controllers/pairing/export')(lambda h, b, m: bridge.export_pairing())
    route('POST', '/api/controllers/pairing/import')(lambda h, b, m: bridge.import_pairing(b))
    route('PUT', r'/api/controllers/([0-9a-fA-F:]{17})')(lambda h, b, m: bridge.rename_controller(m.group(1), b.get('name')))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/forget')(lambda h, b, m: bridge.forget_controller(m.group(1)))
    route('PUT', r'/api/controllers/([0-9a-fA-F:]{17})/reconnect')(lambda h, b, m: bridge.save_controller_reconnect(m.group(1), b))
    route('GET', r'/api/controllers/([0-9a-fA-F:]{17})/components')(lambda h, b, m: bridge.controller_components(m.group(1)))
    route('PUT', r'/api/controllers/([0-9a-fA-F:]{17})/components')(lambda h, b, m: bridge.save_controller_components(m.group(1), b))
    route('GET', r'/api/controllers/([0-9a-fA-F:]{17})/remote')(lambda h, b, m: bridge.controller_remote(m.group(1)))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/remote')(
        lambda h, b, m: bridge.controller_remote(m.group(1), b, execute=True))
    route('GET', '/api/updates')(lambda h, b, m: bridge.update_status())
    route('GET', '/api/bridge')(lambda h, b, m: bridge.bridge_info())
    route('PUT', '/api/bridge/update-channel')(
        lambda h, b, m: bridge.set_bridge_update_channel(b.get('channel'), b.get('after_merge', False)))
    route('POST', '/api/bridge/check-update')(lambda h, b, m: bridge.check_bridge_update())
    route('POST', '/api/bridge/install-update')(
        lambda h, b, m: bridge.install_bridge_update(b.get('target_commit'), b.get('branch'), b.get('repo')))
    route('POST', '/api/firmware/check')(lambda h, b, m: {'default_cfw': bridge.default_cfw(refresh=True)})
    route('GET', r'/api/controllers/([0-9a-fA-F:]{17})/firmware')(lambda h, b, m: bridge.controller_firmware(m.group(1)))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware/latest')(lambda h, b, m: bridge.controller_firmware(m.group(1), 'latest'))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware/bridge-package')(lambda h, b, m: bridge.controller_firmware(m.group(1), 'bridge-package'))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware/install')(lambda h, b, m: bridge.controller_firmware(m.group(1), 'install', b))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware/cancel')(lambda h, b, m: bridge.controller_firmware(m.group(1), 'cancel', b))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware/prompt')(
        lambda h, b, m: bridge.controller_firmware(m.group(1), 'prompt', b))
    route('GET', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap')(lambda h, b, m: bridge.stock_bootstrap(m.group(1)))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap/stage-default')(
        lambda h, b, m: bridge.stock_bootstrap(m.group(1), 'stage-default'))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap/start')(lambda h, b, m: bridge.stock_bootstrap(m.group(1), 'start'))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap/confirm-screen')(
        lambda h, b, m: bridge.stock_bootstrap(m.group(1), 'confirm-screen'))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap/confirm-flash')(
        lambda h, b, m: bridge.stock_bootstrap(m.group(1), 'confirm-flash', b))
    route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap/cancel')(
        lambda h, b, m: bridge.stock_bootstrap(m.group(1), 'cancel'))

    @route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/firmware', binary=True)
    def upload_firmware(handler, body, match):
        mac = bridge.spotify_controller(match.group(1))['mac']
        filename = firmware_upload_name(handler.headers)
        with tempfile.TemporaryDirectory(prefix='cr100-firmware-') as directory:
            path = Path(directory) / 'upload.upd'
            handler.read_firmware(path)
            return bridge.controller_firmware(mac, 'upload', upload=path, filename=filename)

    @route('POST', r'/api/controllers/([0-9a-fA-F:]{17})/bootstrap', binary=True)
    def upload_bootstrap(handler, body, match):
        mac = bridge.spotify_controller(match.group(1))['mac']
        filename = firmware_upload_name(handler.headers)
        encoded_key = handler.headers.get('X-Public-Key')
        key_bytes = None
        if encoded_key is not None:
            if len(encoded_key) > 8192:
                raise ApiError(413, 'Public key upload is too large.')
            try:
                key_bytes = base64.b64decode(encoded_key, validate=True)
            except (ValueError, base64.binascii.Error):
                raise ApiError(400, 'The public key upload was not valid base64.') from None
            if not 0 < len(key_bytes) <= 4096:
                raise ApiError(400, 'Choose a nonempty public key file up to 4 KiB.')
        with tempfile.TemporaryDirectory(prefix='cr100-bootstrap-') as directory:
            package_path = Path(directory) / 'upload.upd'
            handler.read_firmware(package_path)
            key_path = None
            if key_bytes is not None:
                key_path = Path(directory) / 'upload.pub'
                key_path.write_bytes(key_bytes)
                key_path.chmod(0o600)
            return bridge.stock_bootstrap(mac, 'stage', upload=package_path,
                                          filename=filename, key_path=key_path)
    route('GET', '/api/spotify')(lambda h, b, m: bridge.spotify())
    route('GET', '/api/music-services')(lambda h, b, m: bridge.music_services(
        fresh=urllib.parse.parse_qs(urllib.parse.urlsplit(h.path).query).get('fresh') == ['1']))
    route('PUT', '/api/music-services')(lambda h, b, m: bridge.save_music_services(b))
    route('GET', '/api/radio')(lambda h, b, m: bridge.radio_request())
    route('PUT', '/api/radio')(lambda h, b, m: bridge.radio_request('settings', b))
    route('POST', r'/api/radio/([a-z-]+)')(lambda h, b, m: bridge.radio_request(m.group(1), b))
    route('GET', '/api/alarms')(lambda h, b, m: bridge.alarm_request())
    route('PUT', '/api/alarms')(lambda h, b, m: bridge.alarm_request('save', b))
    route('POST', r'/api/alarms/([a-z-]+)')(lambda h, b, m: bridge.alarm_request(m.group(1), b))
    route('PUT', '/api/spotify')(lambda h, b, m: bridge.save_spotify(b))
    route('POST', '/api/spotify/sign-in')(lambda h, b, m: bridge.spotify_begin())
    route('POST', '/api/spotify/finish')(lambda h, b, m: bridge.spotify_finish(b.get('address')))
    route('POST', '/api/spotify/sign-out')(lambda h, b, m: bridge.spotify_sign_out())
    route('GET', r'/api/spotify/menu/([^/]+)')(lambda h, b, m: bridge.spotify_menu(urllib.parse.unquote(m.group(1))))
    route('PUT', r'/api/spotify/menu/([^/]+)')(lambda h, b, m: bridge.save_spotify_menu(urllib.parse.unquote(m.group(1)), b))
    route('GET', r'/api/spotify/preview/([^/]+)')(
        lambda h, b, m: bridge.spotify_preview(urllib.parse.unquote(m.group(1)), h.session_token()))
    route('POST', r'/api/spotify/preview/([^/]+)/fetch')(
        lambda h, b, m: bridge.fetch_spotify_preview(urllib.parse.unquote(m.group(1)), h.session_token()))
    route('GET', r'/api/spotify/preview-files/([0-9a-f]{24})/(MainUI\.swf|fonts/[a-z0-9_-]{1,40}\.ttf)')(
        lambda h, b, m: bridge.preview_file(m.group(1), m.group(2)))

    # Ruffle's XML.sendAndLoad cannot add the X-Bridge header; the URL carries a token
    # bound to the signed-in session instead (see Bridge.preview_token).
    @route('POST', r'/api/spotify/preview/([^/]+)/smapi', binary=True, csrf='token')
    def preview_smapi(handler, body, match):
        mac = urllib.parse.unquote(match.group(1)).lower()
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
        token = (query.get('t') or [''])[0]
        if not hmac.compare_digest(token, bridge.preview_token(handler.session_token(), mac)):
            raise ApiError(403, 'Reload the page to preview this controller.')
        return bridge.spotify_preview_smapi(mac, handler.read_raw(PREVIEW_SMAPI_LIMIT))
    route('GET', '/api/spotify/library')(lambda h, b, m: bridge.spotify_library())
    route('POST', '/api/spotify/resolve')(lambda h, b, m: bridge.spotify_resolve(b.get('uri')))
    route('GET', '/api/spotify/folders')(lambda h, b, m: bridge.spotify_folder_snapshot())
    route('POST', '/api/spotify/folders/refresh')(lambda h, b, m: bridge.spotify_folders_refresh())
    route('POST', '/api/spotify/folders/sign-in')(lambda h, b, m: bridge.spotify_folders_begin())
    route('POST', '/api/spotify/folders/finish')(lambda h, b, m: bridge.spotify_folders_finish(b.get('address')))
    route('GET', '/api/home-assistant')(lambda h, b, m: bridge.home_assistant())
    route('POST', '/api/home-assistant/test')(lambda h, b, m: bridge.test_home_assistant(b.get('url'), b.get('token')))
    route('PUT', '/api/home-assistant')(lambda h, b, m: bridge.save_home_assistant(b.get('url'), b.get('token')))
    route('GET', '/api/source')(lambda h, b, m: bridge.source_status())
    route('PUT', '/api/source')(lambda h, b, m: bridge.switch_source(b.get('source')))
    route('GET', '/api/sonos')(lambda h, b, m: bridge.sonos())
    route('POST', '/api/sonos/test')(lambda h, b, m: bridge.test_sonos(b.get('hosts')))
    route('PUT', '/api/sonos')(lambda h, b, m: bridge.save_sonos(b.get('hosts')))

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'CR100Bridge'
        sys_version = ''
        new_cookie = None

        def log_message(self, *args): pass

        def session_token(self):
            match = re.search(SESSION_COOKIE + r'=([\w-]+)', self.headers.get('Cookie', ''))
            return match.group(1) if match else None

        def allowed_client(self):
            try: address = ipaddress.ip_address(self.client_address[0])
            except ValueError: return False
            if address.version == 6 and address.ipv4_mapped: address = address.ipv4_mapped
            return address not in CR100_NETWORK

        def allowed_host(self):
            hosts = self.headers.get_all('Host', [])
            if len(hosts) != 1: return False
            host = hosts[0]
            if any(character.isspace() for character in host): return False
            try:
                parsed = urllib.parse.urlsplit('//' + host)
                if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                        or parsed.path or parsed.query or parsed.fragment): return False
                parsed.port  # reject malformed or out-of-range ports
                try: ipaddress.ip_address(parsed.hostname)
                except ValueError:
                    hostname = socket.gethostname().lower()
                    return parsed.hostname in {'localhost', hostname, hostname + '.local'}
                return True
            except ValueError:
                return False

        def do_GET(self): self.dispatch('GET')
        def do_POST(self): self.dispatch('POST')
        def do_PUT(self): self.dispatch('PUT')

        def dispatch(self, method):
            if not self.allowed_host():
                return self.reply(421, {'error': 'This address is not a bridge settings host.'})
            if not self.allowed_client():
                return self.reply(403, {'error': 'The bridge settings are not available from the controller network.'})
            path = urllib.parse.urlsplit(self.path).path
            if method == 'GET' and path == '/alarm-chime.wav':
                from alarm_runtime import chime_wav
                data = chime_wav()
                self.send_response(200)
                self.send_header('Content-Type', 'audio/wav')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.security_headers()
                self.end_headers()
                self.wfile.write(data)
                return
            if method == 'GET' and not path.startswith('/api/'): return self.static(path)
            for pattern, function, public, binary, controller_token, csrf in routes.get(method, []):
                match = pattern.match(path)
                if not match: continue
                if controller_token:
                    headers = self.headers.get_all('Authorization', [])
                    credential = re.fullmatch(r'Bearer ([^ ]+)', headers[0], re.IGNORECASE) if len(headers) == 1 else None
                    if not credential or not auth.valid_controller_token(credential.group(1)):
                        return self.reply(401, {'code': 'invalid_token', 'error': 'Supply a valid API token.'},
                                          bearer_challenge=True)
                    if method == 'POST' and self.headers.get_content_type() != 'application/json':
                        return self.reply(415, {'code': 'unsupported_media_type', 'error': 'Send application/json.'})
                elif method != 'GET' and csrf == 'header' and self.headers.get('X-Bridge') != '1':
                    return self.reply(403, {'error': 'Missing request header.'})   # cross-site forms cannot set it
                if not public and not controller_token and not auth.valid(self.session_token()):
                    return self.reply(401, {'error': 'Sign in first.'})
                try:
                    body = self.read_body() if method != 'GET' and not binary else {}
                    result = function(self, body, match)
                    if isinstance(result, Raw): return self.raw(result)
                    return self.reply(200, result)
                except ApiError as error:
                    return self.reply(error.status, controller_api_error(error) if controller_token
                                      else {'error': error.message})
                except Exception as error:
                    log({'event': 'api-error', 'path': path, 'error': repr(error)})
                    failure = ApiError(500, 'Something went wrong on the bridge. Check its log.')
                    return self.reply(500, controller_api_error(failure) if controller_token
                                      else {'error': failure.message})
            self.reply(404, {'error': 'Not found.'})

        def read_body(self):
            if self.headers.get('Transfer-Encoding'):
                raise ApiError(400, 'Send JSON with a Content-Length header.')
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) > 1 or (lengths and (len(lengths[0]) > 12 or not re.fullmatch(r'[0-9]+', lengths[0]))):
                raise ApiError(400, 'Invalid request Content-Length.')
            length = int(lengths[0]) if lengths else 0
            limit = 4 * 1024 * 1024 if urllib.parse.urlsplit(self.path).path == '/api/radio/import' else BODY_LIMIT
            if length > limit: raise ApiError(413, 'Request too large.')
            if not length: return {}
            try: body = json.loads(self.rfile.read(length))
            except ValueError: raise ApiError(400, 'Expected JSON.') from None
            if not isinstance(body, dict): raise ApiError(400, 'Expected a JSON object.')
            return body

        def read_raw(self, limit):
            if self.headers.get('Transfer-Encoding'):
                raise ApiError(400, 'Send the request with a Content-Length header.')
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or len(lengths[0]) > 12 or not re.fullmatch(r'[0-9]+', lengths[0]):
                raise ApiError(400, 'Invalid request Content-Length.')
            length = int(lengths[0])
            if not 0 < length <= limit: raise ApiError(413, 'Request too large.')
            data = self.rfile.read(length)
            if len(data) != length: raise ApiError(400, 'The request ended early.')
            return data

        def read_firmware(self, path):
            if self.headers.get('Transfer-Encoding'):
                raise ApiError(400, 'Send the firmware with a Content-Length header.')
            lengths = self.headers.get_all('Content-Length', [])
            if not lengths:
                raise ApiError(411, 'A firmware Content-Length is required.')
            if len(lengths) != 1 or len(lengths[0]) > 12 or not re.fullmatch(r'[0-9]+', lengths[0]):
                raise ApiError(400, 'Invalid firmware Content-Length.')
            length = int(lengths[0])
            if not length:
                raise ApiError(400, 'The firmware file is empty.')
            if length > FIRMWARE_BODY_LIMIT:
                raise ApiError(413, 'Firmware files must be at most 16 MiB.')
            if self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/octet-stream':
                raise ApiError(415, 'Upload the .upd file as application/octet-stream.')
            previous_timeout = self.connection.gettimeout()
            self.connection.settimeout(30)
            try:
                with path.open('wb') as destination:
                    os.chmod(path, 0o600)
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            raise ApiError(400, 'The firmware upload ended early. Upload it again.')
                        destination.write(chunk)
                        remaining -= len(chunk)
            except TimeoutError as error:
                raise ApiError(408, 'The firmware upload timed out. Upload it again.') from error
            finally:
                self.connection.settimeout(previous_timeout)

        def security_headers(self):
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', CSP)

        def reply(self, status, value, *, bearer_challenge=False):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Bridge-UI', version)
            if bearer_challenge:
                self.send_header('WWW-Authenticate', 'Bearer realm="CR100 controller API"')
            if self.new_cookie is not None:
                age = SESSION_SECONDS if self.new_cookie else 0
                self.send_header('Set-Cookie', '%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict'
                                 % (SESSION_COOKIE, self.new_cookie, age))
            self.security_headers()
            self.end_headers()
            self.wfile.write(data)

        def raw(self, result):
            self.send_response(result.status)
            self.send_header('Content-Type', result.content_type)
            self.send_header('Content-Length', str(len(result.body)))
            self.send_header('Cache-Control', result.cache)
            self.security_headers()
            self.end_headers()
            self.wfile.write(result.body)

        def static(self, path):
            name = 'index.html' if path in ('/', '') else path.lstrip('/')
            if path in ('/swagger', '/swagger/'):
                name = 'swagger/index.html'
            if name.startswith('static/'): name = name[len('static/'):]
            target = (STATIC_DIR / name).resolve()
            if STATIC_DIR.resolve() not in target.parents or not target.is_file() or target.suffix not in STATIC_TYPES:
                return self.reply(404, {'error': 'Not found.'})
            data = target.read_bytes()
            if target in (STATIC_DIR / 'index.html', STATIC_DIR / 'app.css'):
                data = data.replace(b'__BRIDGE_UI__', version.encode('ascii'))
            self.send_response(200)
            self.send_header('Content-Type', STATIC_TYPES[target.suffix])
            self.send_header('Content-Length', str(len(data)))
            vendor = (STATIC_DIR / 'vendor').resolve() in target.parents
            # A few small files, always the deployed copy; the vendored player is large and versioned.
            self.send_header('Cache-Control', VENDOR_CACHE if vendor else 'no-store')
            self.security_headers()
            self.end_headers()
            self.wfile.write(data)

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def listen(port, handler):
    """Every IPv4 interface (IPv4 only)."""
    return Server(('0.0.0.0', port), handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', type=Path, default=Path('bridge-config.json'))
    parser.add_argument('--state', type=Path, default=Path('bridge-state.json'))
    parser.add_argument('--run-dir', type=Path, help="bridge_run.sh's output directory (link log, leases)")
    parser.add_argument('--players-pid', type=Path, default=Path('/run/cr100-players.pid'))
    parser.add_argument('--data', type=Path,
                        help='password hash and cached Spotify account (created, mode 0600)')
    parser.add_argument('--managed', action='store_true', help='enable pairing through systemd')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()

    log = lambda record: print(json.dumps({'time': round(time.time(), 3), **record}), flush=True)
    data = DataFile(args.data or args.config.resolve().parent / 'webui.json')
    bridge = Bridge(args.config, args.state, args.run_dir, args.players_pid, data, log, managed=args.managed)
    auth = Auth(data)
    # Restore any interrupted bootstrap room view before controllers use the bridge.
    bridge.bootstrap_manager()
    bridge.start()
    server = listen(args.port, make_handler(bridge, auth, log))
    log({'event': 'webui-start', 'port': args.port, 'address': server.server_address[0],
         'password_set': auth.password_set, 'password_disabled': auth.password_disabled})
    # SIGHUP restarts this process in place (same PID for bridge_run.sh), e.g. after an update.
    # Sessions live in memory, so open pages sign in again.
    reload = threading.Event()
    def on_hup(*_):
        reload.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGHUP, on_hup)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        bridge.close()
    if reload.is_set():
        log({'event': 'webui-reload'})
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == '__main__':
    main()
