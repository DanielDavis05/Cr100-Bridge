"""Low-latency live PCM-to-HTTP audio and artwork server for AirPlay 2 casting.

Serves lossless 44.1 kHz / 16-bit stereo PCM wrapped in a streaming RIFF/WAV
header directly in Python (zero transcode CPU, near-instant latency on Sonos S1
and WAV-capable speakers), plus an optional FFmpeg MP3 route for Home Assistant
speakers that reject unbounded WAV streams. Also hosts cover art JPEGs on the
LAN so Sonos S1 and HA renderers can display AirPlay artwork.

PcmFeed supports multiple concurrent HTTP readers (each with its own cursor)
because Sonos S1 firmware opens overlapping probe/framer and playback GET
connections for HTTP WAV streams.
"""
from __future__ import annotations

import collections
import http.server
import os
import secrets
import selectors
import shutil
import socket
import struct
import subprocess
import threading
import time
from urllib.parse import urlsplit

SAMPLE_RATE = 44100
CHANNELS = 2
BITS_PER_SAMPLE = 16
FRAME_BYTES = CHANNELS * (BITS_PER_SAMPLE // 8)       # 4 bytes per stereo frame
BYTES_PER_SECOND = SAMPLE_RATE * FRAME_BYTES          # 176,400 B/s
DEFAULT_MAX_BUFFER_BYTES = BYTES_PER_SECOND // 8      # ~125 ms ceiling prevents latency drift
WAV_STREAM_DATA_SIZE = 0x7FFFFFF0                     # matches Sonos S1 low-latency WAV streaming
SILENCE_IDLE_WAIT = 0.25                              # wait 250 ms before emitting real-time silence
SILENCE_STEP = 0.25                                   # 250 ms real-time silence keepalive on gaps
MP3_BITRATE = 320000
CLIENT_TIMEOUT = 5.0
ART_CACHE_LIMIT = 64
MAX_ART_BYTES = 4 * 1024 * 1024


class CastStreamError(Exception):
    pass


def wav_header(sample_rate=SAMPLE_RATE, channels=CHANNELS, bits=BITS_PER_SAMPLE,
               data_size=WAV_STREAM_DATA_SIZE):
    """44-byte RIFF/WAVE header for a low-latency live PCM stream.

    Uses 0x7FFFFFF0 (~3.38 h at 44.1 kHz 16-bit stereo) matching proven Sonos S1
    ~0.13 s WAV streaming behavior.
    """
    byte_rate = sample_rate * channels * (bits // 8)
    block_align = channels * (bits // 8)
    riff_size = 0xFFFFFFFF if data_size == 0xFFFFFFFF else min(0xFFFFFFFF, data_size + 36)
    return struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', riff_size, b'WAVE',
        b'fmt ', 16, 1, channels, sample_rate, byte_rate, block_align, bits,
        b'data', data_size,
    )


class PcmReader:
    """Independent consumer cursor into a PcmFeed (safe for concurrent Sonos probes)."""

    def __init__(self, feed, start_seq, generation):
        self._feed = feed
        self._seq = start_seq
        self._generation = generation
        self._pending = b''

    def read(self, max_bytes=16384, timeout=SILENCE_IDLE_WAIT):
        return self._feed._read_for(self, max_bytes=max_bytes, timeout=timeout)


class PcmFeed:
    """Bounded, frame-aligned live PCM ring supporting multiple HTTP readers."""

    def __init__(self, max_buffer_bytes=DEFAULT_MAX_BUFFER_BYTES, on_disconnect=None):
        self.max_buffer_bytes = max(FRAME_BYTES * 256, int(max_buffer_bytes))
        self.on_disconnect = on_disconnect
        self._cond = threading.Condition()
        self._chunks = collections.deque()   # deque of (seq, bytes)
        self._next_seq = 0
        self._buffered = 0
        self._tail = b''                     # 0..3 leftover bytes for 4-byte frame alignment
        self._closed = False
        self._generation = 0
        self.dropped_bytes = 0
        self._default_reader = None

    @property
    def closed(self):
        with self._cond:
            return self._closed

    @property
    def generation(self):
        with self._cond:
            return self._generation

    def subscribe(self, replay_bytes=0):
        """Return a new reader starting at the live edge (0 ms replay latency)."""
        with self._cond:
            start_seq = self._next_seq
            if replay_bytes and replay_bytes > 0 and self._chunks:
                kept = 0
                for seq, data in reversed(self._chunks):
                    start_seq = seq
                    kept += len(data)
                    if kept >= replay_bytes:
                        break
            return PcmReader(self, start_seq, self._generation)

    def write(self, data):
        """Append raw S16_LE stereo PCM bytes, dropping oldest frames on overflow."""
        if not data:
            return
        with self._cond:
            if self._closed:
                return
            combined = self._tail + data
            usable = len(combined) - (len(combined) % FRAME_BYTES)
            self._tail = combined[usable:]
            if usable <= 0:
                return
            chunk = combined[:usable]
            if len(chunk) > self.max_buffer_bytes:
                trim = len(chunk) - self.max_buffer_bytes
                trim -= trim % FRAME_BYTES
                if trim > 0:
                    chunk = chunk[trim:]
                    self.dropped_bytes += trim
            self._chunks.append((self._next_seq, chunk))
            self._next_seq += 1
            self._buffered += len(chunk)
            while self._buffered > self.max_buffer_bytes and len(self._chunks) > 1:
                _, oldest = self._chunks.popleft()
                self._buffered -= len(oldest)
                self.dropped_bytes += len(oldest)
            self._cond.notify_all()

    def flush(self):
        """Discard queued audio immediately (on AirPlay flush / skip / seek)."""
        with self._cond:
            self._chunks.clear()
            self._buffered = 0
            self._tail = b''
            self._generation += 1
            self._cond.notify_all()

    def close(self):
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._chunks.clear()
            self._buffered = 0
            self._tail = b''
            self._generation += 1
            self._cond.notify_all()

    def read(self, max_bytes=16384, timeout=SILENCE_IDLE_WAIT):
        """Convenience single-reader read (primarily for direct callers/tests)."""
        with self._cond:
            if self._default_reader is None:
                self._default_reader = PcmReader(
                    self, self._chunks[0][0] if self._chunks else self._next_seq, self._generation)
            reader = self._default_reader
        return self._read_for(reader, max_bytes=max_bytes, timeout=timeout)

    def _read_for(self, reader, max_bytes=16384, timeout=SILENCE_IDLE_WAIT):
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            if reader._generation != self._generation:
                reader._generation = self._generation
                reader._pending = b''
                reader._seq = self._chunks[0][0] if self._chunks else self._next_seq
            if reader._pending:
                chunk = reader._pending
                if len(chunk) > max_bytes:
                    cut = max_bytes - (max_bytes % FRAME_BYTES)
                    if cut > 0:
                        reader._pending = chunk[cut:]
                        return chunk[:cut]
                reader._pending = b''
                return chunk
            while not self._closed:
                if reader._generation != self._generation:
                    reader._generation = self._generation
                    reader._pending = b''
                    reader._seq = self._chunks[0][0] if self._chunks else self._next_seq
                if self._chunks and self._chunks[-1][0] >= reader._seq:
                    # Skip forward if reader fell behind the bounded ring
                    if self._chunks[0][0] > reader._seq:
                        reader._seq = self._chunks[0][0]
                    for seq, data in self._chunks:
                        if seq >= reader._seq:
                            reader._seq = seq + 1
                            if len(data) > max_bytes:
                                cut = max_bytes - (max_bytes % FRAME_BYTES)
                                if cut > 0:
                                    reader._pending = data[cut:]
                                    return data[:cut]
                            return data
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            return b''


class _CastHTTPServer(http.server.ThreadingHTTPServer):
    # server_close joins handlers after shutdown interrupts their sockets, so
    # FFmpeg cleanup and capacity release finish before close returns.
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
        super().shutdown()  # No further accepts after this point.
        with self._clients_lock:
            for client in self._clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class CastStreamer:
    """HTTP server delivering live WAV/MP3 cast streams and cover art to speakers."""

    def __init__(self, advertised_host, host='0.0.0.0', port=0, ffmpeg=None,
                 max_streams=12, silence_wait=SILENCE_IDLE_WAIT, process_factory=None, log=None):
        self.advertised_host = advertised_host
        self.host = host
        self.port = int(port)
        self.ffmpeg = shutil.which('ffmpeg') if ffmpeg is None else shutil.which(str(ffmpeg))
        self.capacity = threading.BoundedSemaphore(max(1, int(max_streams)))
        self.silence_wait = max(0.02, float(silence_wait))
        self._silence_step = min(SILENCE_STEP, self.silence_wait)
        # Emit silence at exact 1:1 real-time only after silence_wait of genuine idle.
        self._silence_chunk = bytes(max(1, int(round(SAMPLE_RATE * self._silence_step))) * FRAME_BYTES)
        self.process_factory = process_factory or subprocess.Popen
        self.log = log or (lambda event: None)
        self.lock = threading.RLock()
        self.feeds = {}                      # token -> PcmFeed
        self.art = collections.OrderedDict() # key -> JPEG bytes
        self.server = None
        self.thread = None
        self.closed = False

    @property
    def mp3_available(self):
        return bool(self.ffmpeg)

    def register(self, feed):
        token = secrets.token_urlsafe(18)
        with self.lock:
            self.feeds[token] = feed
        return token

    def unregister(self, token):
        with self.lock:
            feed = self.feeds.pop(token, None)
        if feed is not None:
            feed.close()

    def put_art(self, key, jpeg_bytes):
        if not key or not jpeg_bytes or len(jpeg_bytes) > MAX_ART_BYTES:
            return ''
        with self.lock:
            self.art[key] = bytes(jpeg_bytes)
            self.art.move_to_end(key)
            while len(self.art) > ART_CACHE_LIMIT:
                self.art.popitem(last=False)
        return self.art_url(key)

    def _public_host(self):
        host = str(self.advertised_host() if callable(self.advertised_host) else self.advertised_host)
        if not host:
            raise CastStreamError('No speaker-reachable LAN address is configured for AirPlay streaming')
        if ':' in host and not host.startswith('['):
            host = '[' + host + ']'
        return host

    def url(self, token, fmt='wav'):
        fmt = 'mp3' if str(fmt).lower() == 'mp3' else 'wav'
        if fmt == 'mp3' and not self.mp3_available:
            raise CastStreamError('FFmpeg is not installed; MP3 cast streaming is unavailable')
        self.start()
        return 'http://%s:%d/cast/%s.%s' % (self._public_host(), self.port, token, fmt)

    def art_url(self, key):
        if not key:
            return ''
        self.start()
        return 'http://%s:%d/cast/art/%s.jpg' % (self._public_host(), self.port, key)

    def start(self):
        with self.lock:
            if self.closed:
                raise CastStreamError('Cast streamer is closed')
            if self.server is not None:
                return self
            owner = self

            class Handler(http.server.BaseHTTPRequestHandler):
                protocol_version = 'HTTP/1.0'
                server_version = 'CR100Cast'
                sys_version = ''
                timeout = CLIENT_TIMEOUT  # Bound socket reads and each sendall, including headers and art.

                def log_message(self, *args):
                    pass

                def _parse_stream(self):
                    path = urlsplit(self.path).path
                    if not path.startswith('/cast/'):
                        return None, None, None
                    rest = path[len('/cast/'):]
                    if rest.endswith('.wav'):
                        token, fmt = rest[:-4], 'wav'
                    elif rest.endswith('.mp3'):
                        token, fmt = rest[:-4], 'mp3'
                    else:
                        return None, None, None
                    with owner.lock:
                        feed = owner.feeds.get(token)
                    return token, fmt, feed

                def _parse_art(self):
                    path = urlsplit(self.path).path
                    if not (path.startswith('/cast/art/') and path.endswith('.jpg')):
                        return None
                    key = path[len('/cast/art/'):-4]
                    with owner.lock:
                        return owner.art.get(key)

                def _stream_headers(self, fmt):
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/mpeg' if fmt == 'mp3' else 'audio/x-wav')
                    self.send_header('Cache-Control', 'no-cache')
                    self.end_headers()

                def do_HEAD(self):
                    art = self._parse_art()
                    if art is not None:
                        self.send_response(200)
                        self.send_header('Content-Type', 'image/jpeg')
                        self.send_header('Content-Length', str(len(art)))
                        self.send_header('Cache-Control', 'public, max-age=3600')
                        self.end_headers()
                        return
                    _, fmt, feed = self._parse_stream()
                    if feed is None or feed.closed:
                        self.send_error(404)
                        return
                    if fmt == 'mp3' and not owner.mp3_available:
                        self.send_error(503)
                        return
                    self._stream_headers(fmt)

                def do_GET(self):
                    art = self._parse_art()
                    if art is not None:
                        self.send_response(200)
                        self.send_header('Content-Type', 'image/jpeg')
                        self.send_header('Content-Length', str(len(art)))
                        self.send_header('Cache-Control', 'public, max-age=3600')
                        self.end_headers()
                        self.wfile.write(art)
                        return
                    token, fmt, feed = self._parse_stream()
                    if feed is None or feed.closed:
                        self.send_error(404)
                        return
                    if fmt == 'mp3' and not owner.mp3_available:
                        self.send_error(503, 'FFmpeg is not installed')
                        return
                    if not owner.capacity.acquire(blocking=False):
                        self.send_error(503, 'Cast streaming capacity is in use')
                        return
                    try:
                        try:
                            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except OSError:
                            pass
                        self._stream_headers(fmt)
                        if fmt == 'mp3':
                            owner._serve_mp3(token, feed, self.wfile)
                        else:
                            owner._serve_wav(token, feed, self.wfile)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
                        pass
                    finally:
                        owner.capacity.release()

            try:
                server = _CastHTTPServer((self.host, self.port), Handler)
            except OSError as error:
                raise CastStreamError('Cast HTTP server could not bind: %s' % error) from error
            self.server = server
            self.port = server.server_address[1]
            self.thread = threading.Thread(target=server.serve_forever, name='cast-stream-http', daemon=True)
            self.thread.start()
            return self

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            feeds = list(self.feeds.values())
            self.feeds.clear()
            server = self.server
        for feed in feeds:
            feed.close()
        if server is not None:
            server.shutdown()
            server.server_close()

    def _is_active(self, token, feed):
        with self.lock:
            return not self.closed and self.feeds.get(token) is feed and not feed.closed

    def _serve_wav(self, token, feed, out):
        reader = feed.subscribe()
        out.write(wav_header())
        out.flush()
        in_silence = False
        while self._is_active(token, feed):
            wait = self._silence_step if in_silence else self.silence_wait
            chunk = reader.read(16384, timeout=wait)
            if chunk == b'':
                return
            if chunk is None:
                if not self._is_active(token, feed):
                    return
                in_silence = True
                out.write(self._silence_chunk)
                out.flush()
                continue
            in_silence = False
            out.write(chunk)
            out.flush()

    def _mp3_command(self):
        return [
            self.ffmpeg, '-hide_banner', '-loglevel', 'error',
            '-f', 's16le', '-ar', str(SAMPLE_RATE), '-ac', str(CHANNELS), '-i', 'pipe:0',
            '-vn', '-sn', '-dn', '-map_metadata', '-1',
            '-acodec', 'libmp3lame', '-b:a', '%dk' % (MP3_BITRATE // 1000),
            '-ar', str(SAMPLE_RATE), '-ac', str(CHANNELS),
            '-id3v2_version', '0', '-write_xing', '0', '-flush_packets', '1',
            '-f', 'mp3', 'pipe:1',
        ]

    @staticmethod
    def _terminate(process):
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)
        except (OSError, ProcessLookupError):
            pass
        finally:
            for pipe in (process.stdin, process.stdout):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def _serve_mp3(self, token, feed, out):
        reader = feed.subscribe()
        process = self.process_factory(
            self._mp3_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, close_fds=True)
        stop_feeder = threading.Event()

        def pump_stdin():
            try:
                in_silence = False
                while self._is_active(token, feed) and not stop_feeder.is_set():
                    wait = self._silence_step if in_silence else self.silence_wait
                    chunk = reader.read(16384, timeout=wait)
                    if chunk == b'':
                        break
                    if chunk is None:
                        if not self._is_active(token, feed) or stop_feeder.is_set():
                            break
                        in_silence = True
                        chunk = self._silence_chunk
                    else:
                        in_silence = False
                    process.stdin.write(chunk)
                    process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        feeder = threading.Thread(target=pump_stdin, name='cast-mp3-feeder', daemon=True)
        feeder.start()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while self._is_active(token, feed):
                    if not selector.select(0.25):
                        if process.poll() is not None:
                            break
                        continue
                    data = os.read(process.stdout.fileno(), 8192)
                    if not data:
                        break
                    out.write(data)
                    out.flush()
        finally:
            stop_feeder.set()
            self._terminate(process)
            feeder.join(timeout=1)
