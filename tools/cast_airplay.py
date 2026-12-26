"""Per-room AirPlay 2 receiver management using shairport-sync + nqptp.

Each speaker with AirPlay enabled gets an isolated shairport-sync AirPlay 2
instance with its own port, UDP port range, airplay_device_id_offset, D-Bus
nametag, metadata FIFO, and unattenuated 44.1 kHz / 16-bit PCM stdout stream.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

from cast_stream import SAMPLE_RATE
from stream_workers import terminate_child

DEFAULT_BASE_PORT = 7000
DEFAULT_UDP_BASE = 6001
UDP_PORT_STRIDE = 10
AIRPLAY_MIN_DB = -30.0
AIRPLAY_MAX_DB = 0.0
AIRPLAY_MUTED_DB = -144.0
MAX_ITEM_BYTES = 4 * 1024 * 1024
DBUS_SERVICE_PREFIX = 'org.gnome.ShairportSync'
DBUS_OBJECT_PATH = '/org/gnome/ShairportSync'
DBUS_REMOTE_INTERFACE = 'org.gnome.ShairportSync.RemoteControl'
DBUS_MAIN_INTERFACE = 'org.gnome.ShairportSync'
DBUS_TIMEOUT = 2.0
RESTART_FIRST = 1.0
RESTART_MAX = 30.0
STABLE_AFTER = 60.0

REMOTE_METHODS = {
    'play': 'Play',
    'pause': 'Pause',
    'stop': 'Stop',
    'playpause': 'PlayPause',
    'next': 'Next',
    'previous': 'Previous',
    'fastforward': 'FastForward',
    'rewind': 'Rewind',
    'volume_up': 'VolumeUp',
    'volume_down': 'VolumeDown',
    'shuffle': 'ShuffleSongs',
}


def airplay_db_to_percent(db, max_volume=100):
    """Map AirPlay dB (-30.0..0.0, <= -144 muted) to speaker volume 0..max_volume."""
    try:
        value = float(db)
    except (TypeError, ValueError):
        return 0, True
    if value <= -140.0:
        return 0, True
    clamped = max(AIRPLAY_MIN_DB, min(AIRPLAY_MAX_DB, value))
    ratio = (clamped - AIRPLAY_MIN_DB) / (AIRPLAY_MAX_DB - AIRPLAY_MIN_DB)
    cap = max(1, min(100, int(max_volume)))
    return int(round(ratio * cap)), False


def percent_to_airplay_db(percent, muted=False, max_volume=100):
    """Inverse of airplay_db_to_percent for speaker -> sender volume sync."""
    if muted:
        return AIRPLAY_MUTED_DB
    cap = max(1, min(100, int(max_volume)))
    ratio = max(0.0, min(1.0, float(percent) / cap))
    return round(AIRPLAY_MIN_DB + ratio * (AIRPLAY_MAX_DB - AIRPLAY_MIN_DB), 2)


def _fourcc(raw):
    """Decode an 8-hex-digit 4CC (e.g. '636f7265' -> 'core') or 4-char ASCII."""
    text = (raw or '').strip()
    if len(text) == 8:
        try:
            return bytes.fromhex(text).decode('latin1')
        except ValueError:
            return text
    return text


def sanitize_airplay_name(name, fallback='Sonos'):
    cleaned = ''.join(ch for ch in str(name or '').strip() if ord(ch) >= 32)
    cleaned = cleaned.replace('"', "'").replace('\\', '')
    encoded = cleaned.encode('utf-8')[:63].decode('utf-8', errors='ignore').strip()
    return encoded or fallback


def interface_for_address(address):
    """Find the Linux network interface owning address, excluding sonos0/wlan0."""
    if not address:
        return ''
    try:
        target = ipaddress.ip_address(address)
    except ValueError:
        return ''
    try:
        output = subprocess.check_output(['ip', '-j', '-4', 'addr', 'show'], text=True, timeout=3)
        entries = json.loads(output)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ''
    for entry in entries:
        iface = entry.get('ifname') or ''
        if iface in ('', 'lo', 'sonos0', 'wlan0', 'mon0'):
            continue
        for info in entry.get('addr_info') or ():
            local = info.get('local')
            try:
                if local and ipaddress.ip_address(local) == target:
                    return iface
            except ValueError:
                continue
    return ''


def _find_binary(name, explicit=None):
    candidates = [explicit] if explicit else []
    candidates += [shutil.which(name), f'/usr/local/bin/{name}', f'/usr/bin/{name}']
    for path in candidates:
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _service_active(name):
    try:
        result = subprocess.run(['systemctl', 'is-active', '--quiet', name],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _process_running(name):
    """Fallback Linux /proc check when systemd is unavailable."""
    proc_root = Path('/proc')
    if not proc_root.is_dir():
        return False
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / 'comm').read_text(encoding='utf-8', errors='replace').strip() == name:
                return True
        except OSError:
            continue
    return False


def _port_has_established_client(port):
    """Only rule out a connection when both TCP tables could be inspected."""
    target_hex = f'{int(port):04X}'
    complete = True
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            lines = Path(table).read_text(encoding='ascii', errors='replace').splitlines()[1:]
        except OSError:
            complete = False
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4:
                continue
            local_addr, state = parts[1], parts[3]
            if state != '01':
                continue
            _, _, port_hex = local_addr.rpartition(':')
            if port_hex.upper() == target_hex:
                return True
    return False if complete else None


def probe_airplay2(binary=None, *, run=subprocess.run, check_services=True):
    """Inspect whether AirPlay 2 binaries and companion daemons are installed."""
    path = _find_binary('shairport-sync', binary)
    nqptp_path = _find_binary('nqptp')
    info = {
        'installed': bool(path),
        'binary': path or '',
        'version': '',
        'airplay2': False,
        'stdout_backend': False,
        'pipe_backend': False,
        'metadata': False,
        'dbus': False,
        'nqptp_installed': bool(nqptp_path),
        'nqptp_active': False,
        'avahi_active': False,
        'available': False,
        'reason': '',
    }
    if not path:
        info['reason'] = 'shairport-sync (AirPlay 2) is not installed yet. Run the AirPlay 2 setup helper on the bridge.'
        return info
    try:
        result = run([path, '-V'], capture_output=True, text=True, timeout=3)
        version = (result.stdout or result.stderr or '').strip().splitlines()[0] if (result.stdout or result.stderr) else ''
    except (OSError, subprocess.SubprocessError) as error:
        info['reason'] = 'Could not inspect shairport-sync: %s' % error
        return info
    info['version'] = version
    tokens = {tok.lower() for tok in re.split(r'[-:\s/]+', version) if tok}
    info['airplay2'] = 'airplay2' in tokens or 'airplay 2' in version.lower()
    info['stdout_backend'] = 'stdout' in tokens
    info['pipe_backend'] = 'pipe' in tokens
    info['metadata'] = 'metadata' in tokens
    info['dbus'] = 'dbus' in tokens
    if check_services:
        shm = Path('/dev/shm')
        nqptp_shm = shm.is_dir() and any(shm.glob('nqptp*'))
        info['nqptp_active'] = _service_active('nqptp') or _process_running('nqptp') or nqptp_shm
        info['avahi_active'] = _service_active('avahi-daemon') or Path('/run/avahi-daemon/socket').exists()
    else:
        info['nqptp_active'] = True
        info['avahi_active'] = True
    missing = []
    if not info['airplay2']:
        missing.append('shairport-sync is built without AirPlay 2 support (--with-airplay-2)')
    if not info['stdout_backend']:
        missing.append('shairport-sync lacks stdout audio output')
    if not info['metadata']:
        missing.append('shairport-sync lacks metadata support (--with-metadata)')
    if not info['nqptp_installed'] and not info['nqptp_active']:
        missing.append('nqptp timing daemon is not installed')
    elif not info['nqptp_active']:
        missing.append('nqptp service is not running')
    if not info['avahi_active']:
        missing.append('avahi-daemon is not running')
    info['available'] = not missing
    info['reason'] = '; '.join(missing)
    return info


class ShairportMetadataParser:
    """Incremental parser for shairport-sync's XML metadata pipe."""

    def __init__(self, on_event):
        self.on_event = on_event
        self._buf = bytearray()
        self._in_bundle = False
        self._bundle = {}
        self._client_ip = ''

    def feed(self, data):
        if not data:
            return
        self._buf.extend(data)
        # Guard against malformed unbounded input without closing </item>.
        if len(self._buf) > MAX_ITEM_BYTES * 2:
            del self._buf[:-MAX_ITEM_BYTES]
        while True:
            end = self._buf.find(b'</item>')
            if end < 0:
                return
            start = self._buf.find(b'<item>')
            chunk_end = end + len(b'</item>')
            if start < 0 or start > end:
                del self._buf[:chunk_end]
                continue
            raw = bytes(self._buf[start:chunk_end])
            del self._buf[:chunk_end]
            self._handle_item(raw)

    def _handle_item(self, raw):
        if len(raw) > MAX_ITEM_BYTES:
            return
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return
        kind = _fourcc(root.findtext('type'))
        code = _fourcc(root.findtext('code'))
        data_el = root.find('data')
        payload = b''
        if data_el is not None and data_el.text:
            if (data_el.get('encoding') or '').lower() == 'base64':
                try:
                    payload = base64.b64decode(data_el.text.strip(), validate=False)
                except (ValueError, TypeError):
                    payload = b''
            else:
                payload = data_el.text.encode('utf-8', errors='replace')
        text = payload.decode('utf-8', errors='replace').strip() if payload else ''

        if kind == 'ssnc':
            if code in ('conn', 'clip') and text:
                if self._client_ip and text != self._client_ip:
                    # An interrupted sender may never send mden or disc.
                    self._in_bundle = False
                    self._bundle.clear()
                self._client_ip = text
            if code == 'conn':
                self.on_event('client_connect', {'ip': text} if text else {})
            elif code == 'disc':
                if not text or text == self._client_ip or not self._client_ip:
                    self._client_ip = ''
                    self._in_bundle = False
                    self._bundle.clear()
                self.on_event('session_end', {'ip': text} if text else {})
            elif code == 'abeg':
                self.on_event('active_start', {})
            elif code == 'aend':
                self.on_event('active_end', {})
            elif code == 'pbeg':
                # AirPlay 1 can send clip before pbeg without a conn event.
                self.on_event('play_start', {'ip': self._client_ip} if self._client_ip else {})
            elif code == 'pend':
                self._in_bundle = False
                self._bundle.clear()
                self.on_event('play_end', {})
            elif code == 'paus':
                self.on_event('pause', {})
            elif code == 'prsm':
                self.on_event('resume', {})
            elif code == 'pfls':
                self.on_event('flush', {})
            elif code == 'mdst':
                self._in_bundle = True
                self._bundle = {}
            elif code == 'mden':
                self._in_bundle = False
                if self._bundle:
                    bundle = dict(self._bundle)
                    self._bundle.clear()
                    self.on_event('metadata', bundle)
            elif code == 'PICT':
                self.on_event('artwork', {'data': payload})
            elif code == 'prgr' and text:
                progress = self._parse_progress(text)
                if progress is not None:
                    self.on_event('progress', progress)
            elif code == 'pvol' and text:
                vol = self._parse_volume(text)
                if vol is not None:
                    self.on_event('volume', vol)
            elif code == 'snam' and text:
                self.on_event('client', {'name': text})
            elif code == 'clip' and text:
                self.on_event('client', {'ip': text})
            elif code == 'daid' and text:
                self.on_event('remote_info', {'dacp_id': text})
            elif code == 'acre' and text:
                self.on_event('remote_info', {'active_remote': text})
        elif kind == 'core':
            field = {'minm': 'title', 'asar': 'artist', 'asal': 'album'}.get(code)
            if field:
                if self._in_bundle:
                    self._bundle[field] = text
                else:
                    self.on_event('metadata', {field: text})

    @staticmethod
    def _parse_progress(text):
        parts = text.split('/')
        if len(parts) != 3:
            return None
        try:
            start, current, end = (int(p) for p in parts)
        except ValueError:
            return None
        duration_frames = (end - start) & 0xFFFFFFFF
        elapsed_frames = (current - start) & 0xFFFFFFFF
        if duration_frames > SAMPLE_RATE * 24 * 3600:
            duration_frames = 0
        if elapsed_frames > SAMPLE_RATE * 24 * 3600:
            elapsed_frames = 0
        duration = duration_frames / SAMPLE_RATE if duration_frames else None
        position = elapsed_frames / SAMPLE_RATE
        if duration is not None:
            position = min(position, duration)
        return {'position': position, 'duration': duration}

    @staticmethod
    def _parse_volume(text):
        parts = [p.strip() for p in text.split(',')]
        if not parts:
            return None
        try:
            airplay_db = float(parts[0])
        except ValueError:
            return None
        percent, muted = airplay_db_to_percent(airplay_db)
        return {'airplay_db': airplay_db, 'percent': percent, 'muted': muted}


class AirPlayInstance:
    """One supervised shairport-sync AirPlay 2 receiver dedicated to one room."""

    def __init__(self, room_key, udn, name, slot, run_dir, callbacks, *,
                 binary=None, interface='', base_port=DEFAULT_BASE_PORT,
                 udp_base=DEFAULT_UDP_BASE, dbus_bus='system',
                 process_factory=None, dbus_runner=None, log=None, manager=None):
        self.room_key = room_key
        self.udn = udn
        self.name = sanitize_airplay_name(name)
        self.slot = int(slot)
        self.run_dir = Path(run_dir) / f'slot-{self.slot}'
        self.callbacks = callbacks
        self.binary = binary
        self.interface = interface or ''
        self.port = int(base_port) + self.slot
        self.udp_port_base = int(udp_base) + self.slot * UDP_PORT_STRIDE
        self.device_id_offset = self.slot + 1
        self.dbus_bus = 'session' if dbus_bus == 'session' else 'system'
        self.dbus_nametag = f'cr100_s{self.slot}'
        self.dbus_dest = f'{DBUS_SERVICE_PREFIX}.{self.dbus_nametag}'
        self.process_factory = process_factory or subprocess.Popen
        self.dbus_runner = dbus_runner or subprocess.run
        self.log = log or (lambda event: None)
        self.config_path = self.run_dir / 'shairport-sync.conf'
        self.meta_pipe = self.run_dir / 'metadata.pipe'
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.running = False
        self.last_error = ''
        self._supervisor = None
        self.manager = manager

    def render_config(self):
        """Generate an isolated AirPlay 2 shairport-sync.conf for this room."""
        lines = [
            'general = {',
            f'  name = "{self.name}";',
            f'  port = {self.port};',
            f'  udp_port_base = {self.udp_port_base};',
            f'  udp_port_range = {UDP_PORT_STRIDE};',
            f'  airplay_device_id_offset = {self.device_id_offset};',
            '  output_backend = "stdout";',
            '  ignore_volume_control = "yes";',
            '  interpolation = "auto";',
            '  drift_tolerance_in_seconds = 0.002;',
            '  audio_backend_buffer_desired_length_in_seconds = 0.15;',
            '  audio_backend_buffer_interpolation_threshold_in_seconds = 0.05;',
            '  audio_backend_silent_lead_in_time = 0.0;',
            f'  dbus_service_bus = "{self.dbus_bus}";',
            f'  dbus_nametag = "{self.dbus_nametag}";',
        ]
        if self.interface:
            lines.append(f'  interface = "{self.interface}";')
        lines += [
            '};',
            'stdout = {',
            '  output_rate = 44100;',
            '  output_format = "S16_LE";',
            '  output_channels = 2;',
            '};',
            'sessioncontrol = {',
            '  allow_session_interruption = "yes";',
            '  session_timeout = 120;',
            '};',
            'metadata = {',
            '  enabled = "yes";',
            '  include_cover_art = "yes";',
            f'  pipe_name = "{self.meta_pipe}";',
            '  pipe_timeout = 5000;',
            '};',
        ]
        return '\n'.join(lines) + '\n'

    def _prepare_files(self):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if self.meta_pipe.exists():
            if not stat.S_ISFIFO(self.meta_pipe.stat().st_mode):
                self.meta_pipe.unlink()
        if not self.meta_pipe.exists():
            os.mkfifo(self.meta_pipe, 0o600)
        self.config_path.write_text(self.render_config(), encoding='utf-8')

    def _set_status(self, proc, error=''):
        with self.lock:
            running = proc is not None
            changed = (self.running, self.last_error) != (running, error)
            self.process = proc
            self.running = running
            self.last_error = error
        if changed and self.manager is not None:
            self.manager._status_changed(self)

    def start(self):
        if not self.binary:
            self._set_status(None, 'shairport-sync binary not found')
            return False
        self._prepare_files()
        self.stop_event.clear()
        self._supervisor = threading.Thread(
            target=self._supervise_loop, name=f'airplay-proc-{self.slot}', daemon=True)
        self._supervisor.start()
        return True

    def stop(self):
        self.stop_event.set()
        with self.lock:
            proc = self.process
        self._set_status(None)
        if proc is not None:
            self._terminate(proc)
        if self._supervisor and self._supervisor is not threading.current_thread():
            self._supervisor.join(timeout=2)

    @staticmethod
    def _terminate(proc):
        terminate_child(proc, grace=2, pipes=('stdout', 'stderr'))

    def _supervise_loop(self):
        delay = RESTART_FIRST
        while not self.stop_event.is_set():
            started = time.monotonic()
            proc = None
            stderr_chunks = []
            stderr_thread = None
            error_text = ''
            # A fresh FIFO reader and parser keep buffered metadata from crossing restarts.
            meta_stop = threading.Event()
            meta_thread = threading.Thread(
                target=self._read_metadata_loop, args=(meta_stop,),
                name=f'airplay-meta-{self.slot}', daemon=True)
            meta_thread.start()
            try:
                proc = self.process_factory(
                    [self.binary, '-c', str(self.config_path)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, bufsize=0, close_fds=True)
                self._set_status(proc)
                if self.stop_event.is_set():
                    return
                if proc.stderr is not None:
                    stderr_thread = threading.Thread(
                        target=self._drain_stderr, args=(proc.stderr, stderr_chunks),
                        name=f'airplay-err-{self.slot}', daemon=True)
                    stderr_thread.start()
                self.log({'event': 'airplay-started', 'room': self.room_key,
                          'name': self.name, 'port': self.port})
                self._pump_pcm(proc)
                code = proc.wait()
                if stderr_thread is not None:
                    stderr_thread.join(timeout=1)
                if not self.stop_event.is_set():
                    detail = b''.join(stderr_chunks).decode('utf-8', errors='replace').strip()
                    error_text = detail or f'exited with code {code}'
                    self.log({'event': 'airplay-exited', 'room': self.room_key,
                              'code': code, 'error': error_text})
            except OSError as error:
                error_text = str(error)
                self.log({'event': 'airplay-launch-failed', 'room': self.room_key, 'error': str(error)})
            finally:
                meta_stop.set()
                self._set_status(None, error_text if not self.stop_event.is_set() else '')
                if proc is not None:
                    self._terminate(proc)
                meta_thread.join()
            if self.stop_event.is_set():
                return
            if proc is not None:
                if self.manager is None:
                    self._on_meta_event('receiver_exit', {})
                else:
                    self.manager._receiver_exited(self)
            if time.monotonic() - started >= STABLE_AFTER:
                delay = RESTART_FIRST
            self.stop_event.wait(delay)
            delay = min(RESTART_MAX, delay * 2)

    @staticmethod
    def _drain_stderr(stream, chunks, max_bytes=4096):
        """Continuously drain stderr into a bounded tail so shairport-sync never blocks on a full pipe."""
        total = 0
        try:
            fd = stream.fileno()
        except (OSError, ValueError, AttributeError):
            fd = None
        while True:
            try:
                data = os.read(fd, 4096) if fd is not None else stream.read(4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
            total += len(data)
            while total > max_bytes and len(chunks) > 1:
                total -= len(chunks.pop(0))
            if total > max_bytes and chunks:
                chunks[0] = chunks[0][-max_bytes:]
                total = len(chunks[0])

    def _pump_pcm(self, proc):
        on_pcm = self.callbacks.get('pcm')
        if proc.stdout is None:
            return
        fd = proc.stdout.fileno()
        while not self.stop_event.is_set():
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            if callable(on_pcm):
                on_pcm(self.room_key, data)

    def _read_metadata_loop(self, meta_stop):
        parser = ShairportMetadataParser(self._on_meta_event)
        while not meta_stop.is_set():
            fd = None
            try:
                # Open RDWR + NONBLOCK so opening the FIFO never blocks on shutdown.
                fd = os.open(str(self.meta_pipe), os.O_RDWR | os.O_NONBLOCK)
                import selectors
                with selectors.DefaultSelector() as sel:
                    sel.register(fd, selectors.EVENT_READ)
                    while not meta_stop.is_set():
                        if not sel.select(0.25):
                            continue
                        try:
                            chunk = os.read(fd, 16384)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            break
                        parser.feed(chunk)
            except OSError:
                meta_stop.wait(0.5)
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def _on_meta_event(self, event_kind, payload):
        handler = self.callbacks.get('event')
        if callable(handler):
            try:
                handler(self.room_key, event_kind, payload)
            except Exception as error:
                self.log({'event': 'airplay-meta-handler-error', 'room': self.room_key,
                          'kind': event_kind, 'error': repr(error)})

    # --- D-Bus remote control ---------------------------------------------------
    def _dbus_call(self, interface, method, *typed_args):
        bus_flag = '--session' if self.dbus_bus == 'session' else '--system'
        cmd = [
            'dbus-send', bus_flag, '--print-reply',
            f'--dest={self.dbus_dest}', DBUS_OBJECT_PATH,
            f'{interface}.{method}', *typed_args,
        ]
        try:
            result = self.dbus_runner(cmd, capture_output=True, text=True, timeout=DBUS_TIMEOUT)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def remote_command(self, action):
        method = REMOTE_METHODS.get(str(action).lower())
        if not method:
            return False
        return self._dbus_call(DBUS_REMOTE_INTERFACE, method)

    def set_airplay_volume(self, db):
        return self._dbus_call(DBUS_REMOTE_INTERFACE, 'SetAirplayVolume', f'double:{float(db):.2f}')

    def drop_session(self):
        return self._dbus_call(DBUS_MAIN_INTERFACE, 'DropSession')

    def has_connected_client(self):
        with self.lock:
            if not self.running:
                return False
        return _port_has_established_client(self.port)

    def snapshot(self):
        with self.lock:
            return {
                'room_key': self.room_key,
                'udn': self.udn,
                'name': self.name,
                'slot': self.slot,
                'port': self.port,
                'running': self.running,
                'error': self.last_error,
            }


class AirPlayManager:
    """Supervises one AirPlayInstance per speaker with AirPlay enabled."""

    def __init__(self, run_dir, callbacks, *, binary=None, interface='',
                 base_port=DEFAULT_BASE_PORT, udp_base=DEFAULT_UDP_BASE,
                 dbus_bus='system', process_factory=None, dbus_runner=None,
                 probe=None, log=None):
        self.run_dir = Path(run_dir)
        self.callbacks = callbacks
        self.explicit_binary = binary
        self.interface = interface or ''
        self.base_port = int(base_port)
        self.udp_base = int(udp_base)
        self.dbus_bus = dbus_bus
        self.process_factory = process_factory
        self.dbus_runner = dbus_runner
        self._probe_fn = probe or (lambda: probe_airplay2(self.explicit_binary))
        self.log = log or (lambda event: None)
        self.lock = threading.RLock()
        self.instances = {}          # room_key -> AirPlayInstance
        self._probe_cache = None
        self.revision = 0
        self._exit_lock = threading.RLock()

    def _status_changed(self, instance):
        with self.lock:
            if self.instances.get(instance.room_key) is instance:
                self.revision += 1

    def _receiver_exited(self, instance):
        # Serialize the identity check and synchronous callback with replacement.
        # Playback may call back into the manager, so release the state lock first.
        with self._exit_lock:
            if self.instance(instance.room_key) is instance and not instance.stop_event.is_set():
                instance._on_meta_event('receiver_exit', {})

    def probe(self, refresh=False):
        with self.lock:
            if refresh or self._probe_cache is None:
                status = self._probe_fn()
                if self._probe_cache != status:
                    self.revision += 1
                self._probe_cache = status
            return dict(self._probe_cache)

    def sync_rooms(self, specs):
        """Reconcile running AirPlay instances against desired room specs.

        Each spec is a dict: {'room_key', 'udn', 'name', 'slot'}.
        """
        status = self.probe(refresh=True)
        binary = status.get('binary') if status.get('available') else ''
        wanted = {spec['room_key']: spec for spec in specs}
        to_stop = []
        to_start = []
        with self._exit_lock, self.lock:
            for key in list(self.instances):
                inst = self.instances[key]
                spec = wanted.get(key)
                if spec is None or not binary or (
                        inst.name != sanitize_airplay_name(spec['name'])
                        or inst.slot != int(spec['slot'])
                        or inst.udn != spec['udn']):
                    to_stop.append(self.instances.pop(key))
            if binary:
                for key, spec in wanted.items():
                    if key not in self.instances:
                        inst = AirPlayInstance(
                            key, spec['udn'], spec['name'], spec['slot'],
                            self.run_dir, self.callbacks,
                            binary=binary, interface=self.interface,
                            base_port=self.base_port, udp_base=self.udp_base,
                            dbus_bus=self.dbus_bus,
                            process_factory=self.process_factory,
                            dbus_runner=self.dbus_runner, log=self.log, manager=self,
                        )
                        self.instances[key] = inst
                        to_start.append(inst)
            if to_start or to_stop:
                self.revision += 1
        for inst in to_stop:
            inst.stop()
        for inst in to_start:
            inst.start()
        return status

    def instance(self, room_key):
        with self.lock:
            return self.instances.get(room_key)

    def remote_command(self, room_key, action):
        inst = self.instance(room_key)
        return inst.remote_command(action) if inst else False

    def set_volume_db(self, room_key, db):
        inst = self.instance(room_key)
        return inst.set_airplay_volume(db) if inst else False

    def drop_session(self, room_key):
        inst = self.instance(room_key)
        return inst.drop_session() if inst else False

    def has_connected_client(self, room_key):
        inst = self.instance(room_key)
        return inst.has_connected_client() if inst else None

    def status(self):
        probe = self.probe()
        with self.lock:
            devices = [inst.snapshot() for inst in self.instances.values()]
        return {'probe': probe, 'devices': devices}

    def close(self):
        with self._exit_lock, self.lock:
            instances = list(self.instances.values())
            if instances:
                self.revision += 1
            self.instances.clear()
        for inst in instances:
            inst.stop()
