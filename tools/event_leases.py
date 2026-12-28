"""Resume the existing CR100's own GENA event streams across a player restart.

Only the subscription identifiers and next sequence numbers survive. Recompute
every payload from the current controller-visible state. The runtime directory
and monotonic deadlines belong to a single Linux boot.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid


def callback(source):
    # The controller always listens here. Never persist or replay a supplied URL.
    return 'http://%s:3400/notify' % ipaddress.IPv4Address(source)


def linux_boot():
    try: return str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
    except (ValueError, OSError): return None


class EventLeases:
    def __init__(self, house, path, *, boot=None):
        self.house = house
        self.path = Path(path)
        self.boot = boot or linux_boot()
        self.lock = threading.Lock()
        self.entries = {}
        self.pending = {}
        self.last = None
        self.wait_until = time.monotonic() + 60
        self.household = house.bridge_host.household
        if not self.boot: return
        try:
            if self.path.stat().st_size > 256 * 1024: return
            doc = json.loads(self.path.read_bytes())
            if (not isinstance(doc, dict) or doc.get('v') != 1 or doc.get('boot') != self.boot
                    or doc.get('household') != self.household): return
            items = doc.get('entries')
            if not isinstance(items, dict): return
            self.pending = {sid: item for sid, item in list(items.items())[:512] if self.valid(sid, item)}
        except (ValueError, OSError, RecursionError):
            pass

    @staticmethod
    def valid(sid, item):
        try:
            if not isinstance(item, dict) or sid != 'uuid:' + str(uuid.UUID(sid[5:])): return False
            source = item['source']
            if not isinstance(source, str) or str(ipaddress.IPv4Address(source)) != source: return False
            if not all(isinstance(item[k], str) and item[k] for k in ('owner', 'component', 'udn', 'service')):
                return False
            now = time.monotonic()
            return (type(item['seq']) is int and 0 <= item['seq'] <= 0xffffffff
                    and type(item['queue']) is int and 0 <= item['queue'] <= 0xffffffff
                    and math.isfinite(item['expires']) and now < item['expires'] <= now + 3600)
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    def _write(self):
        doc = dict(v=1, boot=self.boot, household=self.household, entries={**self.pending, **self.entries})
        data = json.dumps(doc, sort_keys=True, separators=(',', ':')).encode()
        if data == self.last: return
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.leases-', delete=False) as temp:
                temp.write(data)
            try: os.replace(temp.name, self.path)
            finally: Path(temp.name).unlink(missing_ok=True)
            self.last = data
        except OSError:
            self.house.log({'event': 'event-leases-write-failed'})

    def capture(self, player):
        if not self.boot: return
        udn = player.config.udn
        with self.lock:
            with player.state.lock:
                subs = list(player.state.subscriptions.items())
            items = {sid: item for sid, item in self.entries.items() if item['udn'] != udn}
            for sid, sub in subs:
                source = sub.get('source')
                if not source or sub['callback'] != callback(source): continue
                owner = self.house.controller_resolver(source)
                if not owner or owner != sub.setdefault('lease_owner', owner): continue
                item = dict(source=source, owner=owner, udn=udn, component=player.component_key,
                            service=sub['service'], seq=sub['sequence'], expires=sub['expires'],
                            queue=getattr(player.state.backend, 'queue_updates', 0))
                if len(items) < 512 and self.valid(sid, item): items[sid] = item
            self.entries = items
            self._write()

    def restore(self):
        # The player process can come up before DHCP. Keep unresolved
        # subscriptions briefly, without sending anything to an unknown IP.
        if not self.pending: return
        players = {p.config.udn: p for p in self.house.devices()}
        publish = set()
        # A wake or a controller reboot can establish a new subscription
        # while the old one is still unexpired. Prefer the newest endpoint.
        for sid, item in sorted(self.pending.items(), key=lambda pair: -pair[1]['expires']):
            source = item['source']
            player = players.get(item['udn'])
            owner = self.house.controller_resolver(source)
            if not owner and time.monotonic() < self.wait_until: continue
            with self.lock:
                self.pending.pop(sid, None)
                if (not player or not self.valid(sid, item) or owner != item['owner']
                        or player.component_key != item['component']
                        or item['service'] not in player.state.event_paths.values()
                        or not self.house.component_allowed(player, source)
                        or not player.valid_callback(callback(source), source)): continue
                with player.state.lock:
                    subs = player.state.subscriptions
                    if any(s.get('source') == source and s['service'] == item['service']
                           for s in subs.values()): continue
                    subs[sid] = dict(source=source, lease_owner=owner, service=item['service'],
                                     callback=callback(source), sequence=item['seq'], expires=item['expires'],
                                     notify_lock=threading.Lock())
                    self.entries[sid] = item
                    publish.add((player, item['service']))
                room = player.state.backend
                if room and item['service'] == 'ContentDirectory':
                    with room.lock:
                        # List positions granted by the old process have expired.
                        room.queue_updates = max(room.queue_updates, item['queue'] % 0xfffffffe + 1)
        for player, service in publish: player.publish_changed(service)
        if publish: self.house.log({'event': 'event-leases-resumed', 'count': len(publish)})
