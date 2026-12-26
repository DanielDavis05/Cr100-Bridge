"""Shared stream shutdown with real loopback sockets and a local child."""
import http.server
import signal
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock

from stream_workers import StreamServer, terminate_child


class Shutdown(unittest.TestCase):
    def test_stalled_request_does_not_block_server_close(self):
        accepted, finished = threading.Event(), threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle(self):
                accepted.set()
                self.rfile.readline()
                finished.set()

        with StreamServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                with socket.create_connection(server.server_address, timeout=2) as client:
                    client.sendall(b'GET /incomplete')
                    self.assertTrue(accepted.wait(2))
                    self.assertFalse(finished.is_set())
                    server.shutdown()
                    self.assertTrue(finished.wait(2))
            finally:
                server.shutdown()
                thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_child_ignoring_terminate_is_killed_and_pipes_closed(self):
        program = ('import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                   'print("ready", flush=True); time.sleep(30)')
        with subprocess.Popen([sys.executable, '-c', program], stdout=subprocess.PIPE,
                              stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                self.assertEqual(child.stdout.readline(), b'ready\n')
                terminate_child(child, grace=.03, pipes=('stdin', 'stdout'))
                self.assertEqual(child.poll(), -signal.SIGKILL)
                self.assertTrue(child.stdin.closed and child.stdout.closed)
            finally:
                if child.poll() is None: child.kill()

    def test_slow_reaper_still_releases_only_owned_pipes(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired('decoder', 1)
        terminate_child(child)
        child.kill.assert_called_once_with()
        self.assertEqual(child.wait.call_count, 2)
        child.stdout.close.assert_called_once_with()
        child.stdin.close.assert_not_called()
        child.stderr.close.assert_not_called()


if __name__ == '__main__':
    unittest.main()
