"""Bounded shutdown for the bridge's HTTP audio feeds and single child processes."""
import http.server
import socket
import subprocess
import threading


CLIENT_TIMEOUT = 5.0  # Applies to request reads and each downstream sendall.


class StreamServer(http.server.ThreadingHTTPServer):
    """Interrupt all accepted sockets before server_close joins the handlers."""

    daemon_threads = False
    allow_reuse_address = True

    def __init__(self, address, handler):
        self._clients = set()
        self._clients_lock = threading.Lock()
        super().__init__(address, handler)

    def get_request(self):
        client, address = super().get_request()
        with self._clients_lock:
            self._clients.add(client)
        return client, address

    def close_request(self, request):
        with self._clients_lock:
            self._clients.discard(request)
        super().close_request(request)

    def shutdown(self):
        super().shutdown()  # No more accepts, including clients still sending headers.
        with self._clients_lock:
            clients = tuple(self._clients)
        for client in clients:
            try: client.shutdown(socket.SHUT_RDWR)
            except OSError: pass


def terminate_child(process, *, grace=1, pipes=('stdout',)):
    """Stop a single process and release only the pipes owned by its caller."""
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        # A raced exit or tardy reaper must not strand the stream's capacity.
        pass
    finally:
        for name in pipes:
            stream = getattr(process, name, None)
            if stream is not None:
                try: stream.close()
                except (OSError, ValueError): pass
