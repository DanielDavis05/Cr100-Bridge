#!/usr/bin/env python3
"""Offline WebSocket lifecycle, state ordering and authenticated picture fetching."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.server
import json
import queue
import sys
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ha_client
import ha_hub


class Socket:
    """Replies queued synchronously, like frames already buffered by websockets."""
    def __init__(self, stop=None, silent=False, events=()):
        self.stop, self.silent, self.events = stop, silent, events
        self.frames = asyncio.Queue()
        self.push('prompt', {'type': 'auth_required'})

    def push(self, step, frame):
        if step != self.stop: self.frames.put_nowait(json.dumps(frame))
        elif not self.silent: self.frames.put_nowait(None)

    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass

    async def send(self, raw):
        message = json.loads(raw)
        command = message['type']
        if command == 'auth':
            self.push(command, {'type': 'auth_ok'})
        elif command == 'subscribe_events':
            self.subscription = message['id']
            self.push(command, {'type': 'result', 'id': message['id'], 'success': True})
        elif command == 'get_states':
            snapshot = [{'entity_id': 'player', 'state': 'paused'}]
            self.push(command, {'type': 'result', 'id': message['id'], 'success': True, 'result': snapshot})
            for state in self.events:
                self.push('event', {'type': 'event', 'id': self.subscription,
                                    'event': {'data': {'entity_id': 'player', 'new_state': state}}})
        else:
            self.frames.put_nowait(None)

    async def recv(self):
        frame = await self.frames.get()
        if frame is None: raise ConnectionError('closed')
        return frame

    def __aiter__(self): return self

    async def __anext__(self):
        frame = await self.frames.get()
        if frame is None: raise StopAsyncIteration
        return frame


class HeldReplies(Socket):
    """Complete startup, then let the test decide when to deliver each reply."""
    def __init__(self):
        super().__init__()
        self.requests = queue.Queue()

    async def send(self, raw):
        message = json.loads(raw)
        if message['type'] in ('auth', 'subscribe_events', 'get_states'):
            return await super().send(raw)
        self.requests.put(message)

    def reply(self, client, request, result):
        client.loop.call_soon_threadsafe(self.push, 'reply', {
            'type': 'result', 'id': request['id'], 'success': True, 'result': result})


class Session(unittest.TestCase):
    def start(self, *sockets):
        client = ha_client.HomeAssistant('http://example.invalid', 'token', lambda _: None)
        connect = patch('ha_client.connect', side_effect=sockets)
        self.addCleanup(connect.stop)
        attempts = connect.start()
        self.addCleanup(client.close)
        client.start()
        self.assertTrue(client.connected.wait(2))
        # Let the reader drain all already-buffered frames.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), client.loop).result(2)
        self.assertEqual(attempts.call_count, len(sockets))
        return client

    @patch('ha_client.RECONNECT_DELAY', 0)
    def test_disconnect_before_each_reply_retries_immediately(self):
        stages = ('prompt', 'auth', 'subscribe_events', 'get_states')
        client = self.start(*(Socket(stage) for stage in stages), Socket())
        self.assertEqual(client.connection_generation, 1)
        self.assertEqual(client.pending, {})

    @patch('ha_client.RECONNECT_DELAY', 0)
    @patch('ha_client.HANDSHAKE_TIMEOUT', 0.05)
    def test_silent_peer_at_each_stage_times_out_and_reconnects(self):
        stages = ('prompt', 'auth', 'subscribe_events', 'get_states')
        client = self.start(*(Socket(stage, silent=True) for stage in stages), Socket())
        self.assertEqual(client.connection_generation, 1)
        self.assertEqual(client.pending, {})

    def test_buffered_event_after_snapshot_wins_including_deletion(self):
        for state in ({'entity_id': 'player', 'state': 'playing'}, None):
            with self.subTest(state=state):
                client = self.start(Socket(events=[state]))
                self.assertEqual(client.states, {'player': state} if state else {})
                client.close()

    def test_send_failure_releases_pending_request(self):
        socket = Socket()
        client = self.start(socket)
        with patch.object(socket, 'send', side_effect=ConnectionError('closed')):
            with self.assertRaises(ha_client.HARequestUncertain) as caught:
                client.call({'type': 'call_service'}, timeout=1)
        self.assertIsInstance(caught.exception.__cause__, ConnectionError)
        self.assertEqual((client.pending, client.acknowledgements), ({}, {}))

    def test_reader_exit_fails_outstanding_service_without_acknowledging(self):
        client = self.start(Socket())
        with self.assertRaises(ha_client.HARequestUncertain) as caught:
            client.call({'type': 'call_service'}, timeout=1)
        self.assertNotIsInstance(caught.exception, ha_client.HARequestTimeout)
        self.assertFalse(caught.exception.acknowledged.is_set())
        self.assertFalse(client.connected.is_set())
        self.assertEqual((client.pending, client.acknowledgements), ({}, {}))

    @patch('ha_hub.REGISTRY_TIMEOUT', .05)
    def test_unanswered_registry_rounds_expire_while_events_keep_arriving(self):
        socket = HeldReplies()
        client = self.start(socket)
        hub = ha_hub.HAHub(client, lambda _: None)
        self.addCleanup(hub.close)
        for index in range(3):
            self.assertFalse(hub.refresh())
            client.loop.call_soon_threadsafe(socket.push, 'event', {
                'type': 'event', 'id': socket.subscription,
                'event': {'data': {'entity_id': 'player', 'new_state': {'state': str(index)}}}})
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0), client.loop).result(2)
            self.assertEqual(client.state('player'), {'state': str(index)})
            self.assertTrue(client.connected.is_set())
            self.assertEqual((client.pending, client.acknowledgements, client.registry_reads), ({}, {}, {}))
        self.assertEqual(socket.requests.qsize(), 3 * len(ha_hub.REGISTRIES))

    def test_registry_callers_share_a_request_until_the_last_waiter_leaves(self):
        socket = HeldReplies()
        client = self.start(socket)
        payload = {'type': 'config/entity_registry/list'}
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.call, payload, 2)
            sent = socket.requests.get(timeout=1)
            with self.assertRaises(ha_client.HARequestTimeout):
                client.call(payload, timeout=.05)
            self.assertTrue(socket.requests.empty())
            socket.reply(client, sent, [{'id': 'shared'}])
            self.assertEqual(first.result(2), [{'id': 'shared'}])
        self.assertEqual((client.pending, client.acknowledgements, client.registry_reads), ({}, {}, {}))

    def test_close_settles_outstanding_registry_read_before_stopping_loop(self):
        socket = HeldReplies()
        client = self.start(socket)
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(client.call, {'type': 'config/area_registry/list'}, 2)
            socket.requests.get(timeout=1)
            client.close()
            with self.assertRaisesRegex(ha_client.HAError, 'Connection lost'):
                waiting.result(timeout=1)
        self.assertEqual((client.pending, client.acknowledgements, client.registry_reads), ({}, {}, {}))

    def test_late_read_results_do_not_complete_a_retry_or_retire_a_write(self):
        socket = HeldReplies()
        client = self.start(socket)
        with self.assertRaises(ha_client.HARequestTimeout) as error:
            client.call_service('light', 'turn_on', 'light.study', timeout=.05)
        write = socket.requests.get(timeout=1)
        ack = error.exception.acknowledged
        for payload in ({'type': 'config/device_registry/list'},
                        {'type': 'media_player/browse_media', 'entity_id': 'player'},
                        {'type': 'call_service', 'domain': 'sonos', 'service': 'get_queue'}):
            with self.subTest(payload=payload), ThreadPoolExecutor(max_workers=1) as pool:
                with self.assertRaises(ha_client.HARequestTimeout):
                    client.call(payload, timeout=.05)
                old = socket.requests.get(timeout=1)
                retry = pool.submit(client.call, payload, 2)
                new = socket.requests.get(timeout=1)
                self.assertNotEqual(new['id'], old['id'])
                socket.reply(client, old, ['old'])
                socket.reply(client, new, ['new'])
                self.assertEqual(retry.result(2), ['new'])
                self.assertEqual(list(client.pending), [write['id']])
                self.assertEqual(client.acknowledgements, {write['id']: ack})
                self.assertFalse(ack.is_set())
        socket.reply(client, write, {})
        self.assertTrue(ack.wait(2))
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), client.loop).result(2)
        self.assertEqual((client.pending, client.acknowledgements), ({}, {}))


class Fetch(unittest.TestCase):
    def setUp(self):
        self.ha = ha_client.HomeAssistant('http://ha:8123', 'private-token')
        self.addCleanup(self.ha.close)

    def request(self, path, expected_url, authorized):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'picture'
        with patch('ha_client.urllib.request.urlopen', return_value=response) as ordinary, \
                patch('ha_client.urllib.request.build_opener') as build:
            build.return_value.open.return_value = response
            self.assertEqual(self.ha.fetch(path), b'picture')
            chosen, unused = (build.return_value.open, ordinary) if authorized else (ordinary, build.return_value.open)
            chosen.assert_called_once()
            unused.assert_not_called()
            request = chosen.call_args.args[0]
            self.assertEqual(request.full_url, expected_url)
            self.assertEqual(request.get_header('Authorization'), 'Bearer private-token' if authorized else None)
            if authorized:
                self.assertIsNone(build.call_args.args[0].redirect_request(request, response, 302, 'Found', {}, 'http://evil.example/x'))

    def test_relative_paths_and_the_exact_origin_receive_the_token(self):
        for path in ('/api/image_proxy/picture', 'api/image_proxy/picture', 'http://ha:8123/api/image_proxy/picture'):
            with self.subTest(path=path):
                self.request(path, 'http://ha:8123/api/image_proxy/picture', True)

    def test_lookalike_origins_and_userinfo_do_not_receive_the_token(self):
        for path in ('http://ha:8123.evil.example/x', 'http://ha:81234/x', 'http://ha:8123@evil.example/x',
                     'http://user@ha:8123/x', 'http://user:pass@ha:8123/x', 'https://ha:8123/x', 'http://ha:0/x',
                     '//evil.example/x'):
            with self.subTest(path=path):
                self.request(path, 'http:' + path if path.startswith('//') else path, False)

    def test_default_ports_and_case_compare_as_the_same_origin(self):
        for base, path in (('http://HA', 'http://ha:80/x'), ('https://ha:443', 'https://HA/x')):
            with self.subTest(base=base):
                self.ha.url = base
                self.request(path, path, True)

    def test_non_http_schemes_and_urls_without_hosts_are_rejected_before_open(self):
        for path in ('file:///etc/hostname', 'ftp://ha/picture', 'data:image/png,test', 'http:///picture'):
            with self.subTest(path=path), patch('ha_client.urllib.request.urlopen') as ordinary, \
                    patch('ha_client.urllib.request.build_opener') as build:
                with self.assertRaises(ValueError): self.ha.fetch(path)
                ordinary.assert_not_called()
                build.assert_not_called()

    def test_authorized_fetch_does_not_follow_a_redirect(self):
        requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get('Authorization')))
                self.send_response(302)
                self.send_header('Location', '/redirect-target')
                self.send_header('Content-Length', '0')
                self.end_headers()
            def log_message(self, *args): pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.ha.url = 'http://127.0.0.1:%d' % server.server_address[1]
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.ha.fetch('/picture')
        error.exception.close()
        self.assertEqual(error.exception.code, 302)
        self.assertEqual(requests, [('/picture', 'Bearer private-token')])


if __name__ == '__main__':
    unittest.main()
