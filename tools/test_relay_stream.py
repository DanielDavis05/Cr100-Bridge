#!/usr/bin/env python3
"""Offline tests for the continuous relay stream (no FFmpeg: a fake process supplies MP3 bytes)."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import os
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from media_sources import AudioInput
from relay_stream import RelayStreamer, Segment


class FakeProcess:
    """Writes fixed bytes to a pipe, like FFmpeg's stdout, then closes it."""
    def __init__(self, payload, status=0):
        read, write = os.pipe()
        self.stdout = os.fdopen(read, 'rb', buffering=0)
        self.returncode, self.status = None, status
        def run():
            with os.fdopen(write, 'wb') as out: out.write(payload)
            self.returncode = status
        threading.Thread(target=run, daemon=True).start()

    def poll(self): return self.returncode
    def terminate(self): pass
    def kill(self): pass
    def wait(self, timeout=None): return self.status


class Feed:
    def __init__(self, segments):
        self.generation, self.segments = 0, list(segments)
        self.events, self.positions = [], []

    def segment(self):
        if not self.segments: return None
        self.segments.pop(0)
        self.generation += 1
        return Segment(self.generation, AudioInput(url='http://example.invalid/a'), 0)

    def progress(self, generation, seconds): self.positions.append(seconds)
    def finished(self, generation): self.events.append(('finished', generation))
    def failed(self, generation, message): self.events.append(('failed', generation))
    def disconnected(self): self.events.append(('disconnected',))


class RelayStreamTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        def factory(command, **kwargs):
            self.commands.append(command)
            return FakeProcess(b'ID3' + b'x' * 5000)
        self.streamer = RelayStreamer('127.0.0.1', host='127.0.0.1', port=0, ffmpeg='sh',
                                      process_factory=factory, sleep=lambda seconds: None)

    def tearDown(self):
        self.streamer.close()

    def get(self, path):
        connection = http.client.HTTPConnection('127.0.0.1', self.streamer.port, timeout=5)
        connection.request('GET', path)
        response = connection.getresponse()
        return response.status, response.getheader('Content-Type'), response.read()

    def test_segments_are_joined_into_one_stream(self):
        feed = Feed([1, 2])
        token = self.streamer.register(feed)
        url = self.streamer.url(token)
        self.assertTrue(url.startswith('http://127.0.0.1:%d/relay/' % self.streamer.port))
        status, kind, body = self.get('/relay/%s.mp3' % token)
        self.assertEqual((status, kind), (200, 'audio/mpeg'))
        self.assertEqual(len(body), 2 * 5003)
        self.assertEqual(feed.events, [('finished', 1), ('finished', 2), ('disconnected',)])
        self.assertTrue(all('-i' in command and 'libmp3lame' in command for command in self.commands))

    def test_only_nonempty_clean_exit_counts_as_finished(self):
        results = iter([(b'', 0), (b'partial', 1), (b'complete', 0)])
        self.streamer.process_factory = lambda *a, **kw: FakeProcess(*next(results))
        feed = Feed([1, 2, 3])
        self.streamer.serve(self.streamer.register(feed), feed, io.BytesIO())
        self.assertEqual(feed.events, [('failed', 1), ('failed', 2), ('finished', 3), ('disconnected',)])

    def test_replaced_decoder_during_wait_neither_finishes_nor_fails(self):
        for status in (0, 1):
            feed = Feed([1])
            process = FakeProcess(b'partial')
            def wait(timeout=None):
                feed.generation += 1
                return status
            process.wait = wait
            self.streamer.process_factory = lambda *a, **kw: process
            self.streamer.serve(self.streamer.register(feed), feed, io.BytesIO())
            self.assertEqual(feed.events, [('disconnected',)])

    def test_close_interrupts_direct_writer_and_waits_for_decoder_and_audio(self):
        entered, resume = threading.Event(), threading.Event()
        class Output:
            def write(self, block):
                entered.set()
                if not resume.wait(4): raise TimeoutError('output was not closed')
                return len(block)
            def close(self): resume.set()

        feed = Feed([1])
        segment = feed.segment()
        segment.audio.close = mock.Mock()
        feed.segment = mock.Mock(return_value=segment)
        child = FakeProcess(b'audio')
        self.streamer.process_factory = lambda *args, **kwargs: child
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.streamer.serve, self.streamer.register(feed), feed, Output())
            try:
                self.assertTrue(entered.wait(2))
                self.streamer.close()
                self.assertTrue(child.stdout.closed)
                segment.audio.close.assert_called_once()
                self.assertTrue(resume.is_set())
            finally:
                resume.set()
            worker.result(timeout=2)
        self.assertEqual((feed.events, feed.positions), ([], []))

    def test_uninterruptible_direct_output_cannot_hold_shutdown_indefinitely(self):
        entered, resume = threading.Event(), threading.Event()
        class Output:
            def write(self, block):
                entered.set()
                resume.wait(4)

        feed, logs = Feed([1]), []
        self.streamer.log = logs.append
        with ThreadPoolExecutor(2) as pool:
            worker = pool.submit(self.streamer.serve, self.streamer.register(feed), feed, Output())
            try:
                self.assertTrue(entered.wait(2))
                with mock.patch('relay_stream.CLIENT_TIMEOUT', .05):
                    pool.submit(self.streamer.close).result(timeout=2)
                self.assertEqual(logs, [{'event': 'relay-output-close-timeout'}])
            finally:
                resume.set()
            worker.result(timeout=2)
        self.assertFalse(self.streamer.outputs)
        self.assertEqual((feed.events, feed.positions), ([], []))

    def _stalled_http_clients(self, count):
        """Fill the server's real TCP send buffers while clients never read."""
        children, writing, finished = [], [], []
        def spawn(*args, **kwargs):
            child = FakeProcess(b'audio' * 1000)
            children.append(child)
            return child
        stream = self.streamer
        stream.capacity = threading.BoundedSemaphore(count)
        stream.process_factory = spawn
        serve = stream.serve
        def saturate(token, feed, out, **kwargs):
            class Unpaced:
                def write(self, data):
                    feed.writing.set()
                    # Deliberately fill the socket without waiting for the
                    # regular real-time pacer to send several minutes of audio.
                    while True: out.write(data * 100)
            try: serve(token, feed, Unpaced(), **kwargs)
            finally: feed.finished_writing.set()
        stream.serve = saturate
        stream.start()
        for _ in range(count):
            feed = Feed([1])
            feed.writing, feed.finished_writing = threading.Event(), threading.Event()
            writing.append(feed.writing)
            finished.append(feed.finished_writing)
            token = stream.register(feed)
            client = socket.socket()
            self.addCleanup(client.close)
            client.settimeout(3)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            client.connect(('127.0.0.1', stream.port))
            client.sendall(('GET /relay/%s.mp3 HTTP/1.0\r\n\r\n' % token).encode())
        for event in writing: self.assertTrue(event.wait(2))
        return children, finished

    def test_shutdown_interrupts_stalled_http_writes_at_capacity(self):
        children, finished = self._stalled_http_clients(2)
        token = self.streamer.register(Feed([2]))
        self.assertEqual(self.get('/relay/%s.mp3' % token)[0], 503)
        self.assertFalse(any(event.is_set() for event in finished))
        with ThreadPoolExecutor(1) as pool:
            pool.submit(self.streamer.close).result(timeout=3)
        self.assertTrue(all(event.is_set() for event in finished))
        self.assertEqual(len(children), 2)
        self.assertTrue(all(child.stdout.closed for child in children))
        for _ in range(2): self.assertTrue(self.streamer.capacity.acquire(blocking=False))

    def test_stalled_http_write_times_out_without_shutdown(self):
        with mock.patch('relay_stream.CLIENT_TIMEOUT', .2):
            children, finished = self._stalled_http_clients(1)
            self.assertTrue(finished[0].wait(3))
            self.assertTrue(children[0].stdout.closed)

    def test_pause_closes_live_decoder_before_waiting_for_resume(self):
        from test_bridge_player import FakeSpeaker, service, track
        playback = service(streamer=self.streamer)
        self.addCleanup(playback.close)
        player = playback.player('room', FakeSpeaker())
        player.replace_entries([track(1)])
        route = player.route
        opened, closed = threading.Event(), threading.Event()
        read, write = os.pipe()
        child = mock.Mock(stdout=os.fdopen(read, 'rb', buffering=0))
        child.poll.return_value = None
        child.terminate.side_effect = lambda: os.close(write)
        def spawn(*args, **kwargs):
            opened.set()
            return child
        self.streamer.process_factory = spawn
        audio = AudioInput(url='http://example.invalid/a')
        audio.close = closed.set
        with mock.patch.object(route.sources, 'open_audio', return_value=audio), ThreadPoolExecutor(2) as pool:
            worker = pool.submit(self.streamer.serve, route.token, route, io.BytesIO())
            try:
                self.assertTrue(opened.wait(2))
                player.pause()
                self.assertTrue(closed.wait(2))
                self.assertTrue(child.stdout.closed)
                child.terminate.assert_called_once()
                self.assertEqual(player.transport(), 'PAUSED_PLAYBACK')
                pool.submit(self.streamer.close).result(timeout=2)  # no Play needed to unblock the paused worker
            finally:
                player.stop()
            worker.result(timeout=2)

    def test_long_pause_does_not_build_an_unpaced_backlog(self):
        feed = Feed([1, 2])
        clock = [0.0]
        segment = feed.segment
        def interrupted():
            if feed.generation == 1: clock[0] += 120
            return segment()
        feed.segment = interrupted
        self.streamer.clock = lambda: clock[0]
        delays = []
        self.streamer.sleep = delays.append
        with mock.patch('relay_stream.BURST_SECONDS', .25):
            self.streamer.serve(self.streamer.register(feed), feed, io.BytesIO())
        # Each 5003-byte segment is about 0.208 s. The second segment must
        # already be paced even though the speaker spent two minutes paused.
        self.assertGreater(sum(delays), .15)

    def test_repeat_one_stops_after_bounded_decoder_failures(self):
        from bridge_player import MAX_FAILURES
        from test_bridge_player import FakeSpeaker, FakeStreamer, service
        player = service(streamer=FakeStreamer()).player('room', FakeSpeaker())
        player.replace('spotify:track:x', 'music')
        player.set_mode(False, 'one')
        def broken_decoder(*args, **kwargs):
            self.commands.append(args)
            self.assertLessEqual(len(self.commands), MAX_FAILURES)
            return FakeProcess(b'')
        self.streamer.process_factory = broken_decoder
        route = player.route
        self.streamer.serve(self.streamer.register(route), route, io.BytesIO())
        self.assertEqual(len(self.commands), MAX_FAILURES)
        self.assertEqual(route.state, 'STOPPED')

    def test_unknown_token_is_not_found(self):
        self.streamer.start()
        self.assertEqual(self.get('/relay/nope.mp3')[0], 404)
        token = self.streamer.register(Feed([]))
        self.streamer.unregister(token)
        self.assertEqual(self.get('/relay/%s.mp3' % token)[0], 404)

    def test_piped_input_uses_format_hint_and_seek(self):
        process = FakeProcess(b'')
        command = self.streamer.command(Segment(1, AudioInput(process=process, format='ogg'), 61.5))
        self.assertEqual(command[command.index('-f') + 1], 'ogg')
        self.assertEqual(command[command.index('-ss') + 1], '61.500')
        self.assertEqual(command[command.index('-i') + 1], 'pipe:0')
        self.assertGreater(command.index('-ss'), command.index('-i'))     # pipes cannot seek on input
        self.assertEqual(command[command.index('-id3v2_version') + 1], '0')
        url = self.streamer.command(Segment(1, AudioInput(url='http://example.invalid/a'), 5))
        self.assertLess(url.index('-ss'), url.index('-i'))
        self.assertNotIn('-nostdin', command)
        process.stdout.close()


if __name__ == '__main__':
    unittest.main()
