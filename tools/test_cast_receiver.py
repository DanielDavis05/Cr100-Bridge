"""Offline receiver supervision, status publication and stalled stream regressions."""
import http.client
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cast_airplay
import cast_playback
import cast_stream
import zoneplayers


class ReceiverTests(unittest.TestCase):
    def test_connection_requires_complete_negative_but_any_positive_suffices(self):
        empty = 'header\n'
        established = empty + '0: 00000000:1B58 00000000:1234 01\n'
        other = empty + '0: 00000000:1B59 00000000:1234 01\n1: 00000000:1B58 00000000:0000 0A\n'
        denied = PermissionError()
        for ipv4, ipv6, expected in (
                (denied, denied, None), (empty, denied, None), (denied, empty, None),
                (FileNotFoundError(), other, None), (other, empty, False),
                (denied, established, True), (established, denied, True)):
            with self.subTest(ipv4=ipv4, ipv6=ipv6), patch.object(
                    Path, 'read_text', side_effect=[ipv4, ipv6]):
                self.assertIs(cast_airplay._port_has_established_client(7000), expected)

    def test_pipe_only_build_cannot_run_stdout_configuration(self):
        version = '4.3.7-AirPlay2-OpenSSL-Avahi-pipe-metadata-dbus'
        with patch.object(cast_airplay, '_find_binary', return_value='/stub'):
            info = cast_airplay.probe_airplay2(
                check_services=False, run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, version))
        self.assertTrue(info['pipe_backend'])
        self.assertFalse(info['available'])
        self.assertIn('stdout', info['reason'])

    def test_status_revision_preserves_playback_fakes(self):
        cast = SimpleNamespace(revision=7)
        house = SimpleNamespace(discovery_generation=1, smart_devices=None, cast_playback=cast)
        self.assertEqual(zoneplayers.player_status_revision(house), (1, None, 7))
        cast.manager = object()
        self.assertEqual(zoneplayers.player_status_revision(house), (1, None, 7))

    def test_receiver_transition_during_first_publication_is_retried(self):
        manager = SimpleNamespace(revision=0)
        cast = SimpleNamespace(revision=0, manager=manager)
        house = SimpleNamespace(discovery_generation=1, smart_devices=None, cast_playback=cast)
        def publish(*args):
            manager.revision = 1
        with patch.object(zoneplayers, 'publish_player_status', side_effect=publish) as write:
            revision = zoneplayers.refresh_player_status(None, house, [])
            revision = zoneplayers.refresh_player_status(None, house, [], revision)
            zoneplayers.refresh_player_status(None, house, [], revision)
            self.assertEqual(write.call_count, 2)

    def make_manager(self, factory, event):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        manager = cast_airplay.AirPlayManager(
            tmp.name, {'event': event}, process_factory=factory,
            probe=lambda: {'available': True, 'binary': '/stub'})
        self.addCleanup(manager.close)
        self.spec = dict(room_key='room', udn='uuid', name='Room', slot=0)
        return manager

    def test_exit_before_restart_and_idle_status_publication(self):
        calls = []
        entered = threading.Event()
        release = threading.Event()
        started = threading.Event()
        processes = []

        def factory(cmd, **kw):
            proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], **kw)
            processes.append(proc)
            return proc

        def on_event(*args):
            calls.append(args)
            entered.set()
            release.wait(5)

        manager = self.make_manager(factory, on_event)
        self.addCleanup(release.set)
        manager.log = lambda msg: started.set() if msg['event'] == 'airplay-started' else None
        house = SimpleNamespace(players=[], devices=lambda: [], discovery_generation=1, smart_devices=None)
        house.cast_playback = cast_playback.CastPlayback(house, None, manager)
        path = manager.run_dir / 'status.json'

        def publish_change(previous, running, error):
            current = zoneplayers.player_status_revision(house)
            self.assertNotEqual(current, previous)
            self.assertEqual(house.cast_playback.revision, 0)
            zoneplayers.publish_player_status(path, house, [])
            status = json.loads(path.read_text())['airplay']
            self.assertEqual(status['sessions'], {})
            self.assertIs(status['devices'][0]['running'], running)
            self.assertIn(error, status['devices'][0]['error'])
            if running:
                self.assertEqual(status['devices'][0]['error'], '')
            return current

        with patch.object(cast_airplay, 'RESTART_FIRST', 0.01):
            manager.sync_rooms([self.spec])
            self.assertTrue(started.wait(3))
            started.clear()
            revision = publish_change(None, True, '')
            processes[0].kill()  # No disconnect metadata.
            self.assertTrue(entered.wait(3))
            revision = publish_change(revision, False, 'exited with code')
            self.assertFalse(started.wait(0.1))
            release.set()
            self.assertTrue(started.wait(3))
            publish_change(revision, True, '')
            manager.close()
        self.assertEqual(calls, [('room', 'receiver_exit', {})])
        self.assertEqual(len(processes), 2)
        self.assertTrue(all(p.poll() is not None for p in processes))

    def test_late_exit_from_replaced_instance_is_ignored(self):
        events = []
        manager = self.make_manager(None, lambda *args: events.append(args))
        with patch.object(cast_airplay.AirPlayInstance, 'start'), patch.object(
                cast_airplay.AirPlayInstance, 'stop'):
            manager.sync_rooms([self.spec])
            old = manager.instance('room')
            manager.sync_rooms([dict(self.spec, name='New')])
            manager._receiver_exited(old)
            self.assertEqual(events, [])
            manager._receiver_exited(manager.instance('room'))
            self.assertEqual(events, [('room', 'receiver_exit', {})])

    def test_launch_failure_is_visible_without_spurious_exit(self):
        events = []

        def fail(cmd, **kw):
            raise OSError('launch denied')

        manager = self.make_manager(fail, lambda *args: events.append(args))
        manager.sync_rooms([self.spec])
        deadline = time.monotonic() + 2
        while not manager.status()['devices'][0]['error'] and time.monotonic() < deadline:
            time.sleep(0.01)
        status = manager.status()['devices'][0]
        self.assertFalse(status['running'])
        self.assertEqual(status['error'], 'launch denied')
        manager.close()
        self.assertEqual(events, [])


class StalledClientTests(unittest.TestCase):
    def setUp(self):
        self.processes = []
        self.launched = threading.Event()

        def encoder(cmd, **kw):
            # Saturate stdout independently of stdin, like a blocked encoder.
            script = 'import os\nwhile True: os.write(1, bytes(8192))'
            proc = subprocess.Popen([sys.executable, '-c', script], **kw)
            self.processes.append(proc)
            self.launched.set()
            return proc

        self.streamer = cast_stream.CastStreamer(
            '127.0.0.1', host='127.0.0.1', ffmpeg=sys.executable,
            max_streams=1, process_factory=encoder, silence_wait=0.02)
        self.feed = cast_stream.PcmFeed()
        self.token = self.streamer.register(self.feed)
        self.addCleanup(self.streamer.close)

    def stall(self, fmt, timeout):
        with patch.object(cast_stream, 'CLIENT_TIMEOUT', timeout):
            self.streamer.start()
        server = self.streamer.server
        original = server.get_request

        def small_buffer():
            client, addr = original()
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            return client, addr

        server.get_request = small_buffer
        client = socket.socket()
        self.addCleanup(client.close)
        client.settimeout(3)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        client.connect(server.server_address)
        client.sendall(f'GET /cast/{self.token}.{fmt} HTTP/1.0\r\n\r\n'.encode())
        response = http.client.HTTPResponse(client)
        self.addCleanup(response.close)
        response.begin()
        self.assertEqual(response.status, 200)
        if fmt == 'mp3':
            self.assertTrue(self.launched.wait(2))

        return response

    def assert_recovered(self):
        self.assertTrue(self.streamer.capacity.acquire(timeout=3))
        self.streamer.capacity.release()
        conn = http.client.HTTPConnection('127.0.0.1', self.streamer.port, timeout=2)
        self.addCleanup(conn.close)
        conn.request('GET', f'/cast/{self.token}.wav')
        with conn.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(4), b'RIFF')

    def assert_reaped(self):
        proc, = self.processes
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(proc.stdin.closed)
        self.assertTrue(proc.stdout.closed)

    def test_stalled_wav_releases_only_slot(self):
        # Real-time silence alone can take the entire recovery deadline to
        # fill loopback buffers. Send a burst once the WAV reader is attached.
        self.feed.max_buffer_bytes = 1024 * 1024
        response = self.stall('wav', 0.15)
        self.assertEqual(response.read(44), cast_stream.wav_header())
        self.feed.write(bytes(self.feed.max_buffer_bytes))
        self.assert_recovered()

    def test_stalled_mp3_reaps_encoder_and_releases_only_slot(self):
        self.stall('mp3', 0.15)
        self.assert_recovered()
        self.assert_reaped()

    def test_shutdown_interrupts_blocked_write_before_timeout_and_reaps_encoder(self):
        self.stall('mp3', 10)
        self.assertFalse(self.streamer.capacity.acquire(timeout=0.2))
        start = time.monotonic()
        self.streamer.close()
        self.assertLess(time.monotonic() - start, 3)
        self.assert_reaped()
        self.assertTrue(self.streamer.capacity.acquire(blocking=False))
        self.streamer.capacity.release()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg unavailable')
    def test_shutdown_reaps_real_ffmpeg_after_first_frame(self):
        def encoder(cmd, **kw):
            proc = subprocess.Popen(cmd, **kw)
            self.processes.append(proc)
            self.launched.set()
            return proc

        self.streamer.ffmpeg = shutil.which('ffmpeg')
        self.streamer.process_factory = encoder
        response = self.stall('mp3', 10)
        # Supply enough PCM for FFmpeg's input probe without waiting for realtime silence.
        for _ in range(100):
            self.feed.write(bytes(16384))
            time.sleep(0.005)
        self.assertEqual(response.read(1), b'\xff')  # First MP3 frame, with ID3 disabled.
        self.assertIsNone(self.processes[0].poll())
        start = time.monotonic()
        self.streamer.close()
        self.assertLess(time.monotonic() - start, 3)
        self.assert_reaped()
