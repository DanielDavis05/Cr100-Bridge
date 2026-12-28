"""CR100 warm restart tests. The HTTP integration is covered by test_zoneplayers."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from test_zoneplayers import HOUSEHOLD, zp
import zoneplayers
from event_leases import EventLeases


class EventLeaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'event-leases.json'
        self.owner = '02:00:00:00:00:01'
        self.house = zoneplayers.Household(zp, HOUSEHOLD, ['Test'], ['127.0.0.1'], port=0,
                                          controller_resolver=lambda addr: self.owner, log=lambda event: None)
        self.addCleanup(self.house.close)
        self.player = self.house.players[0]
        self.subs = self.player.state.subscriptions
        self.journal = self.load()
        self.sid = self.add()
        self.journal.capture(self.player)
        self.subs.clear()

    def add(self, expires=600, url='http://127.0.0.1:3400/notify'):
        sid = 'uuid:' + str(uuid.uuid4())
        self.subs[sid] = dict(service='AVTransport', source='127.0.0.1', callback=url,
                              sequence=8, notify_lock=threading.Lock(), expires=time.monotonic() + expires)
        return sid

    def load(self, boot='abc'):
        return EventLeases(self.house, self.path, boot=boot)

    def test_restart_republishes_current_state_and_respects_unsubscribe(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('http:', self.path.read_text())
        fresh = self.load()
        with patch.object(self.player, 'publish_changed') as publish:
            fresh.restore()
            fresh.restore()
            publish.assert_called_once_with('AVTransport')
        self.assertEqual(list(self.subs), [self.sid])
        self.assertEqual(self.subs[self.sid]['sequence'], 8)
        self.assertNotIn('delivered', self.subs[self.sid])
        self.subs.clear()
        fresh.capture(self.player)
        self.assertFalse(self.load().pending)

    def test_unpaired_reassigned_hidden_or_different_player_cannot_resume(self):
        for owner in (None, 'different'):
            with patch.object(self.house, 'controller_resolver', return_value=owner):
                self.load().restore()
                self.assertFalse(self.subs)
        with patch.object(self.player, 'component_key', 'changed'):
            self.load().restore()
            self.assertFalse(self.subs)
        with patch.object(self.house, 'component_allowed', return_value=False):
            self.load().restore()
            self.assertFalse(self.subs)
        self.assertFalse(self.load(boot='new').pending)
        self.house.bridge_host.household = 'other'
        self.assertFalse(self.load().pending)

    def test_unavailable_initial_lease_and_existing_subscription(self):
        fresh = self.load()
        with patch.object(self.house, 'controller_resolver', return_value=None):
            fresh.restore()
        new = self.add()
        with patch.object(self.player, 'publish_changed') as publish:
            fresh.restore()
            publish.assert_not_called()
        self.assertEqual(list(self.subs), [new])

    def test_invalid_expired_and_non_controller_callbacks_are_never_restored(self):
        self.add(-1)
        self.add(url='http://127.0.0.1:3401/notify')
        self.add(url='http://127.0.0.2:3400/notify')
        self.add(url='http://127.0.0.1:3400/other')
        self.journal.capture(self.player)
        self.assertFalse(self.load().pending)
        older, newer = self.add(), self.add(1200)
        self.journal.capture(self.player)
        self.subs.clear()
        with patch.object(self.player, 'publish_changed'):
            self.load().restore()
        self.assertEqual(list(self.subs), [newer])
        doc = json.loads(self.path.read_text())
        doc['entries'][older]['expires'] = -1
        doc['entries'][newer]['seq'] = 1 << 32
        self.path.write_text(json.dumps(doc))
        self.assertFalse(self.load().pending)
        self.path.write_text('broken')
        self.assertFalse(self.load().pending)
