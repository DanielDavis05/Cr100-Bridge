"""Controller identity and addressed CR100 notices.

Policies are keyed by stable MAC addresses. Requests are identified by the actual
socket peer, DHCP leases and current neighbours, never caller-supplied headers.
"""
from __future__ import annotations

import ipaddress
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

MAC = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}\Z')


def controller_addresses(known, leases, neighbours, now):
    """Return unambiguous IPv4 owners and the first time a lease can change that result.

    Reconcile all owners before filtering for paired controllers. A different
    neighbour, including an unpaired one, can invalidate a remembered lease.
    """
    leased, observed = {}, {}
    expires = float('inf')
    for line in leases.splitlines():
        fields = line.split()
        if len(fields) < 3: continue
        try:
            expiry, mac, address = int(fields[0]), fields[1].lower(), str(ipaddress.IPv4Address(fields[2]))
        except ValueError:
            continue
        if not MAC.fullmatch(mac) or (expiry and expiry <= now): continue
        if expiry: expires = min(expires, expiry)
        leased.setdefault(address, set()).add(mac)
    for line in neighbours.splitlines():
        fields = line.split()
        if len(fields) < 4 or 'lladdr' not in fields or fields[-1] in ('FAILED', 'INCOMPLETE', 'STALE'):
            continue
        try:
            address = str(ipaddress.IPv4Address(fields[0]))
            mac = fields[fields.index('lladdr') + 1].lower()
        except (ValueError, IndexError):
            continue
        if MAC.fullmatch(mac): observed.setdefault(address, set()).add(mac)
    # A live neighbour supersedes both the old owner of its address and any
    # lease for that MAC at another address. Fail closed on ambiguous claims.
    observed_macs = {mac for owners in observed.values() for mac in owners}
    mapping = {}
    for address, owners in {**leased, **observed}.items():
        if len(owners) != 1: continue
        mac, = owners
        if mac in known and (address in observed or mac not in observed_macs):
            mapping[address] = mac
    counts = Counter(mapping.values())
    return {ip: mac for ip, mac in mapping.items() if counts[mac] == 1}, expires


class ControllerRegistry:
    def __init__(self, state_path, leases_file=None, iface='sonos0', neighbours=None):
        self.state_path = Path(state_path)
        self.leases_file = Path(leases_file) if leases_file else None
        self.iface = iface
        self.neighbours = neighbours or self._neighbours
        self.lock = threading.Lock()
        self.cached = (float('-inf'), {})
        self.expires = 0
        self._revision = None

    def _neighbours(self):
        try:
            return subprocess.run(['ip', 'neigh', 'show', 'dev', self.iface],
                                  capture_output=True, text=True, timeout=1).stdout
        except (OSError, subprocess.SubprocessError):
            return ''

    @staticmethod
    def _file_revision(path):
        if path is None: return None
        try: stat = path.stat()
        except OSError: return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def _mapping(self):
        self.expires = float('inf')
        leases = ''
        try:
            state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(state, dict) or not isinstance(state.get('controllers'), list): return {}
        known = {str(x.get('mac', '')).lower() for x in state['controllers'] if isinstance(x, dict)}
        if not known: return {}
        # Read leases after the potentially slow neighbour lookup, so a DHCP
        # reassignment during that lookup is visible to this request.
        neighbours = self.neighbours()
        if self.leases_file:
            try:
                leases = self.leases_file.read_text()
            except (OSError, UnicodeError):
                pass
        mapping, self.expires = controller_addresses(known, leases, neighbours, time.time())
        return mapping

    def addresses(self, *, fresh=False):
        """Current known controller addresses, shared with discovery recipients."""
        with self.lock:
            when, mapping = self.cached
            revision = self._file_revision(self.state_path), self._file_revision(self.leases_file)
            if fresh or revision != self._revision or time.monotonic() - when >= 1 or time.time() >= self.expires:
                mapping = self._mapping()
                self.cached = (time.monotonic(), mapping)
                self._revision = revision
            return dict(mapping)

    def __call__(self, address):
        try:
            address = str(ipaddress.IPv4Address(address))
        except (ValueError, TypeError):
            return None
        return self.addresses().get(address)


def notice_body(status, message):
    event = ET.Element('Event', xmlns='urn:schemas-upnp-org:metadata-1-0/AVT/')
    instance = ET.SubElement(event, 'InstanceID', val='0')
    ET.SubElement(instance, 'TransportStatus', val=status)
    ET.SubElement(instance, 'TransportErrorDescription', val=message)
    root = ET.Element('e:propertyset', {'xmlns:e': 'urn:schemas-upnp-org:event-1-0'})
    ET.SubElement(ET.SubElement(root, 'e:property'), 'LastChange').text = ET.tostring(event, encoding='unicode')
    return ET.tostring(root, encoding='utf-8')


@dataclass
class PendingNotice:
    lock: threading.Lock
    status: str
    ready_at: float


class ControllerNotices:
    """Send an error/clear pulse only to the requester's AVTransport subscribers.

    This uses normal per-subscription SID/sequence locks, while preserving actual
    player state. An OK update clears the synthetic status; the stock popup keeps
    its normal key dismissal and timeout. No audio transport command is sent.
    """
    def __init__(self, players, log=print, delay=.2, clear_delay=2.0):
        self.players, self.log, self.delay, self.clear_delay = players, log, delay, clear_delay
        self.lock = threading.Lock()
        self.last = {}
        self.pending = {}
        self.closed = threading.Event()

    def close(self):
        self.closed.set()

    def __call__(self, address, message, *, status='ERROR_BRIDGE_POLICY', cooldown=.75, settle=None):
        try:
            address = str(ipaddress.IPv4Address(address))
        except (TypeError, ValueError):
            return
        with self.lock:
            if self.closed.is_set(): return
            now = time.monotonic()
            key = address, status
            previous = self.pending.get(address)
            # Further volume presses keep the stock overlay open. Extend the
            # pending delivery without starting another worker.
            if settle is not None and previous and previous.status == status and previous.ready_at > now:
                previous.ready_at = now + settle
                return
            if now - self.last.get(key, float('-inf')) < cooldown: return
            self.last = {key: stamp for key, stamp in self.last.items() if now - stamp < 30}
            self.last[key] = now
            delay = self.delay if settle is None else settle
            pulse = PendingNotice(previous.lock if previous else threading.Lock(), status, now + delay)
            self.pending[address] = pulse
        worker = threading.Thread(target=self._deliver, args=(address, str(message), pulse),
                                  name='controller-notice', daemon=True)
        worker.start()

    def _current(self, address, pulse):
        with self.lock:
            return not self.closed.is_set() and self.pending.get(address) is pulse

    def _wait_until_ready(self, address, pulse):
        while not self.closed.is_set():
            with self.lock:
                if self.pending.get(address) is not pulse: return False
                now = time.monotonic()
                remaining = pulse.ready_at - now
                if remaining <= 0:
                    self.last[(address, pulse.status)] = now
                    return True
            self.closed.wait(remaining)
        return False

    def _deliver(self, address, message, pulse):
        try:
            if not self._wait_until_ready(address, pulse): return
            error = notice_body(pulse.status, message)
            recipients = []
            # Serialize only this controller's sends, not incoming policy checks.
            # A newer pulse may replace this generation while a send is in flight;
            # its ERROR then follows that send, and this generation cannot clear it.
            with pulse.lock:
                if not self._current(address, pulse): return
                for player in self.players:
                    with player.state.lock:
                        ids = [sid for sid, sub in player.state.subscriptions.items()
                               if sub.get('service') == 'AVTransport'
                               and sub.get('expires', 0) > time.monotonic()
                               and (sub.get('source') or urlsplit(sub.get('callback', '')).hostname) == address]
                    for sid in ids:
                        if not self._current(address, pulse): return
                        player.notify(sid, body_override=error)
                        recipients.append((player, sid))
            event = 'spotify-policy-notice' if pulse.status == 'ERROR_BRIDGE_POLICY' else 'controller-notice'
            self.log({'event': event, 'status': pulse.status, 'controller_ip': address,
                      'subscriptions': len(recipients)})
            # Back-to-back ERROR/OK updates can be coalesced before the stock
            # Flash UI sees the error. Hold it long enough to render the popup.
            if not recipients or self.closed.wait(self.clear_delay): return
            clear = notice_body('OK', '')
            with pulse.lock:
                for player, sid in recipients:
                    if not self._current(address, pulse): return
                    player.notify(sid, body_override=clear)
        finally:
            with self.lock:
                if self.pending.get(address) is pulse:
                    self.pending.pop(address)
