"""CR100 deep standby, ordinary Wi-Fi doze and the first channel scan on wake."""
import errno
import socket
import struct
import unittest
from unittest.mock import patch

import frames
import sonosnet_link as sl
from test_multi_controller_link import (AP, FIRST, SECOND, STATE, Radio, data, ethernet,
                                        management, null, poll, tim_aids)

ROOM = b'UNSUBSCRIBE /MediaRenderer/AVTransport/Event HTTP/1.1\r\n'
TOPOLOGY = b'UNSUBSCRIBE /ZoneGroupTopology/Event HTTP/1.1\r\n'
RESUME = b'SUBSCRIBE /ZoneGroupTopology/Event HTTP/1.1\r\n'
ASSOC = management(FIRST, 0, bytes.fromhex('1003f401dd06000e58020101'))
PROBE = management(FIRST, 4, b'\x00\x0aSonos_test', frames.BROADCAST, frames.BROADCAST)


def packet(line):
    # The CR100 uses TCP timestamps. The request starts after 32 bytes of TCP.
    ip = bytearray(52 + len(line))
    ip[0], ip[9], ip[32] = 0x45, 6, 8 << 4
    struct.pack_into('!H', ip, 2, len(ip))
    struct.pack_into('!H', ip, 22, 1400)
    ip[52:] = line
    return bytes(ip)


class ControllerStandby(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        clock = patch.object(sl.time, 'monotonic', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        tap, self.other = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(tap.close)
        self.addCleanup(self.other.close)
        self.radio, self.logs = Radio(), []
        self.link = sl.Link(STATE, self.radio, tap.fileno(), self.logs.append)
        self.link.on_frame(ASSOC)
        self.station = self.link.stations[FIRST]
        self.pn = 0

    def request(self, line, mac=FIRST, src=None):
        self.pn += 1
        inner = AP + (src or mac) + b'\x08\x00' + packet(line)
        self.link.on_frame(data(mac, inner, self.pn))
        self.assertEqual(self.other.recv(2048, socket.MSG_DONTWAIT), inner)

    def suspend(self, dozing=False):
        self.request(ROOM)
        self.now += .108
        self.request(TOPOLOGY)
        self.now += .118  # final traffic after the last UNSUBSCRIBE in the incident
        self.link.on_frame(null(FIRST, pm=dozing))

    def advance(self, seconds):
        """Service both stations at the main loop's 2 ms cadence with real pacing."""
        start = self.now
        beacon = self.link.next_tbtt(start)
        probes = []
        for i in range(1, round(seconds * 500) + 1):
            self.now = start + i * .002
            before = len(self.radio.sent)
            if self.now >= beacon:
                self.link.send_beacon()
                beacon = self.link.next_tbtt(self.now)
            self.link.service_stations(self.now)
            for f in self.radio.sent[before:]:
                if f[0] == 0x50 and f[4:10] == FIRST:
                    probes.append(self.now - start)
        return probes

    def test_first_scan_covered_even_if_one_response_is_lost(self):
        self.suspend()
        probes = self.advance(8)
        self.assertGreater(probes[0], .5)
        self.assertLess(probes[0], .65)
        # Includes the 2.648 s incident and the transition to ordinary searching.
        # A second, absent controller is seeking on the same radio throughout.
        for ms in range(650, 7901):
            start = ms / 1000
            self.assertGreaterEqual(sum(start <= t < start + .100 for t in probes), 2, ms)
        self.assertTrue(self.station.searching)
        self.assertFalse(self.station.wake_probing)
        self.assertLessEqual(self.link.stations[SECOND].stats['tx_search_probe'], 80)
        self.link.on_frame(ASSOC)
        self.assertFalse(self.station.searching)
        self.assertEqual(self.advance(.5), [])

    def test_rapid_rejoin_cancels_early_probes_before_normal_search(self):
        self.suspend()
        self.assertTrue(self.advance(1))
        self.assertTrue(self.station.wake_probing)
        self.assertFalse(self.station.searching)
        self.link.on_frame(ASSOC)
        self.assertEqual(self.advance(2), [])
        self.assertIsNone(self.station.standby_at)
        self.assertIn('standby-rejoined', [entry['event'] for entry in self.logs])

    def test_slow_dozer_and_late_poll_keep_queue_and_tim(self):
        self.suspend(dozing=True)
        self.link.from_tap(ethernet(FIRST))
        self.link.from_tap(ethernet(FIRST))
        self.assertEqual(self.advance(1.4), [])
        self.assertTrue(self.advance(.6))
        beacon = next(f for f in reversed(self.radio.sent) if f[0] == 0x80)
        self.assertEqual(tim_aids(beacon[24:]), {self.station.aid})
        self.assertEqual(len(self.station.queue), 2)
        self.link.on_frame(poll(FIRST, self.station.aid))
        self.assertEqual(self.advance(.5), [])
        self.assertEqual(len(self.station.queue), 1)
        self.assertTrue(self.station.dozing)
        self.assertFalse(self.station.wake_probing)

    def test_unrelated_cancellations_and_a_refresh_do_not_accelerate_search(self):
        self.request(TOPOLOGY)
        self.request(TOPOLOGY)
        self.request(ROOM, SECOND)
        self.request(ROOM, src=SECOND)
        self.assertEqual(self.advance(1.1), [])
        self.request(ROOM)
        self.assertEqual(self.advance(2), [])
        self.request(TOPOLOGY)
        self.request(ROOM)
        self.assertIsNotNone(self.station.standby_at)
        self.request(RESUME)
        self.assertEqual(self.advance(6.9), [])
        self.assertTrue(self.advance(.3))

    def test_ongoing_traffic_expires_hint(self):
        self.suspend()
        for _ in range(8):
            self.advance(.25)
            self.link.on_frame(null(FIRST, pm=False))
        self.assertIsNone(self.station.standby_at)
        self.assertEqual(self.advance(4), [])

    def test_replayed_or_unauthenticated_requests_cannot_arm(self):
        self.request(ROOM)
        inner = AP + FIRST + b'\x08\x00' + packet(TOPOLOGY)
        self.link.on_frame(data(FIRST, inner, self.pn))
        self.link.on_frame(data(FIRST, inner, self.pn + 1, key=b'X' * 16))
        self.assertIsNone(self.station.standby_at)
        self.assertEqual(self.advance(2), [])

    def test_failed_beacons_and_stale_clock_do_not_trigger_early_search(self):
        self.suspend()
        with patch.object(self.radio, 'send', side_effect=BlockingIOError(errno.EAGAIN, 'busy')):
            self.advance(1)
        self.assertEqual(self.station.tim_sent, 0)
        self.assertFalse(self.station.wake_probing)
        self.link.clock_stale_since = self.now
        self.link.service_stations(self.now)
        self.link.clock_fresh(self.now)
        self.assertEqual(self.advance(2), [])

    def test_disabled_reconnect_never_sends_automatic_probes(self):
        self.station.auto_reconnect = False
        self.suspend()
        self.assertEqual(self.advance(8), [])
        self.assertIsNone(self.station.standby_at)

    def test_discovery_alone_does_not_end_acquisition_or_unbuffer_data(self):
        self.suspend(dozing=True)
        self.advance(4)
        self.link.from_tap(ethernet(FIRST))
        last_rx = self.station.last_rx
        self.link.on_frame(PROBE)
        self.assertTrue(self.station.searching)
        self.assertTrue(self.station.dozing)
        self.assertEqual(self.station.last_rx, last_rx)
        self.assertGreaterEqual(len(self.advance(.12)), 2)
        self.assertEqual(len(self.station.queue), 1)
        self.link.on_frame(ASSOC)
        self.assertEqual(self.advance(.2), [])

    def test_association_supersedes_pending_discovery_reply(self):
        self.link.on_frame(PROBE)  # pacer still busy from association
        self.assertIn('probe', self.station.management_replies)
        self.link.on_frame(ASSOC)
        self.assertEqual(self.advance(.1), [])
        self.assertFalse(self.station.management_replies)

    def test_only_complete_unfragmented_requests_on_player_port_count(self):
        ip = packet(TOPOLOGY)
        self.assertEqual(sl.subscription_change(ip), 'topology')
        for end in range(len(ip)):
            self.assertIsNone(sl.subscription_change(ip[:end]))
        for index, byte in ((0, 0x44), (0, 0x65), (3, 52), (6, 32), (7, 1),
                            (9, 17), (22, 0), (32, 0x40), (32, 0xf0)):
            self.assertIsNone(sl.subscription_change(ip[:index] + bytes([byte]) + ip[index + 1:]))
        self.assertIsNone(sl.subscription_change(packet(TOPOLOGY[:-1])))
        self.assertIsNone(sl.subscription_change(packet(b'GET / HTTP/1.1\r\n' + ROOM)))
