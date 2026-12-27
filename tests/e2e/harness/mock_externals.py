"""Local HTTP servers simulating all external services Cr100-Bridge talks to.

Includes:
- FakeExternalAudioAndRadio: serves real valid MP3 audio (generated once via ffmpeg),
  HLS .m3u8 + segments, .m3u/.pls/.asx playlists, RadioTime/TuneIn OPML JSON endpoints
  (with configurable fault/cursor-loop modes), Zippopotam ZIP lookup, MusicBrainz +
  CoverArtArchive artwork lookup, and PNG/JPEG station artwork.
- FakeSpotifyCloud: serves OAuth PKCE (/authorize, /api/token with token rotation),
  Spotify Web API (/v1/me, /playlists, /albums, /tracks, /search, /artists),
  spclient rootlist folders + autoplay protobuf + connect-state commands, apresolve,
  and a ZeroConf Spotify Connect receiver (/spotifyzc).
- FakeGitHubReleases: serves /repos/<repo>/commits?per_page=1&sha=<ref>, /compare/<a>...<b>, and
  /tar.gz/<sha> carrying a real tar.gz archive for BridgeReleaseUpdater E2E tests.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse

from PIL import Image


def make_test_jpeg(color: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG', quality=85)
    return buf.getvalue()


def make_test_mp3(duration_sec: float = 3.0) -> bytes:
    """Generate a real valid 44.1 kHz stereo MP3 sine tone using ffmpeg."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        # Minimal valid MPEG1 Layer III frame fallback if ffmpeg absent
        return (b'\xff\xfb\x90\x64' + b'\x00' * 413) * 40
    res = subprocess.run(
        [
            ffmpeg, '-v', 'error',
            '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=44100:duration={duration_sec}',
            '-ac', '2', '-ar', '44100', '-b:a', '128k', '-f', 'mp3', 'pipe:1',
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )
    return res.stdout


class FakeRadioAndAudioServer:
    """Serves RadioTime OPML JSON, real MP3/HLS/M3U/PLS streams, Zippopotam, MusicBrainz/CAA."""

    def __init__(self, bind_ip: str = '127.0.0.1'):
        self.bind_ip = bind_ip
        self.mp3_bytes = make_test_mp3(2.5)
        self.art_bytes = make_test_jpeg((30, 140, 210))
        self.cover_bytes = make_test_jpeg((210, 80, 40))
        self.requests: list[tuple[str, str]] = []
        self.fault_next = False
        self.stream_hits: dict[str, int] = {}
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _send(self, code: int, body: bytes, ctype: str = 'application/json', extra: dict | None = None):
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)

            def do_HEAD(self):
                self._dispatch()

            def do_GET(self):
                self._dispatch()

            def _dispatch(self):
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                srv.requests.append((self.command, self.path))
                base = f'http://{srv.bind_ip}:{srv.port}'

                # RadioTime OPML endpoints
                if parsed.path.endswith('/Browse.ashx'):
                    if srv.fault_next:
                        srv.fault_next = False
                        self._send(200, json.dumps({'head': {'status': '500', 'fault': 'Synthetic OPML fault'}, 'body': []}).encode())
                        return
                    cid = (qs.get('id') or [''])[0]
                    c = (qs.get('c') or [''])[0]
                    if c == 'local':
                        body = [
                            {'type': 'audio', 'text': 'Boston Jazz FM', 'subtext': 'Miles Davis - So What',
                             'URL': f'{base}/Tune.ashx?id=s1001&render=json', 'guide_id': 's1001',
                             'bitrate': '128', 'formats': 'mp3', 'image': f'{base}/art/s1001.jpg'},
                            {'type': 'audio', 'text': 'HLS Classical FM', 'subtext': 'Bach Cello Suite',
                             'URL': f'{base}/Tune.ashx?id=s1002&render=json', 'guide_id': 's1002',
                             'bitrate': '128', 'formats': 'mp3', 'image': f'{base}/art/s1002.jpg'},
                        ]
                    elif cid == 'c_loop':
                        # Intentionally includes a looping next cursor to test cursor loop protection
                        body = [
                            {'type': 'audio', 'text': 'Loop Station 1', 'URL': f'{base}/Tune.ashx?id=s1001&render=json',
                             'guide_id': 's1001', 'bitrate': '128', 'formats': 'mp3'},
                            {'type': 'link', 'text': 'More Stations', 'key': 'nextStations',
                             'URL': f'{base}/Browse.ashx?id=c_loop&render=json'},
                        ]
                    elif cid == 'p2001':
                        body = [
                            {'type': 'audio', 'text': 'Episode 1: Opening', 'URL': f'{base}/Tune.ashx?id=t3001&render=json',
                             'guide_id': 't3001', 'item': 'topic', 'formats': 'mp3', 'stream_type': 'download'},
                        ]
                    elif c == 'music':
                        body = [
                            {'type': 'link', 'text': 'Jazz', 'URL': f'{base}/Browse.ashx?id=g_jazz&render=json', 'guide_id': 'g_jazz'},
                            {'type': 'link', 'text': 'Ambient', 'URL': f'{base}/Browse.ashx?id=g_amb&render=json', 'guide_id': 'g_amb'},
                        ]
                    else:
                        body = [
                            {'type': 'audio', 'text': 'Boston Jazz FM', 'subtext': 'Live Jazz',
                             'URL': f'{base}/Tune.ashx?id=s1001&render=json', 'guide_id': 's1001',
                             'bitrate': '128', 'formats': 'mp3', 'image': f'{base}/art/s1001.jpg'},
                            {'type': 'link', 'text': 'Tech Talk Show', 'URL': f'{base}/Browse.ashx?id=p2001&render=json',
                             'guide_id': 'p2001', 'item': 'show'},
                        ]
                    self._send(200, json.dumps({'head': {'status': '200', 'ttl': '60'}, 'body': body}).encode())
                    return

                if parsed.path.endswith('/Search.ashx'):
                    q = (qs.get('query') or [''])[0]
                    body = [
                        {'type': 'audio', 'text': f'{q} Radio Live', 'URL': f'{base}/Tune.ashx?id=s1001&render=json',
                         'guide_id': 's1001', 'bitrate': '128', 'formats': 'mp3', 'image': f'{base}/art/s1001.jpg'},
                    ]
                    self._send(200, json.dumps({'head': {'status': '200'}, 'body': body}).encode())
                    return

                if parsed.path.endswith('/Describe.ashx'):
                    gid = (qs.get('id') or ['s1001'])[0]
                    body = [{
                        'guide_id': gid,
                        'name': 'Boston Jazz FM' if gid == 's1001' else 'HLS Classical FM',
                        'current_song': 'So What',
                        'current_artist': 'Miles Davis',
                        'logo': f'{base}/art/{gid}.jpg',
                    }]
                    self._send(200, json.dumps({'head': {'status': '200'}, 'body': body}).encode())
                    return

                if parsed.path.endswith('/Tune.ashx'):
                    gid = (qs.get('id') or ['s1001'])[0]
                    if gid == 's1002':
                        # MP3-labeled HLS playlist (tests MP3-in-HLS detection + transcoding!)
                        body = [{'element': 'audio', 'url': f'{base}/stream/hls.m3u8', 'media_type': 'mp3', 'bitrate': 128}]
                    elif gid == 's_failover':
                        body = [
                            {'element': 'audio', 'url': f'{base}/stream/dead.mp3', 'media_type': 'mp3', 'bitrate': 128},
                            {'element': 'audio', 'url': f'{base}/stream/live.mp3', 'media_type': 'mp3', 'bitrate': 128},
                        ]
                    elif gid == 't3001':
                        body = [{'element': 'audio', 'url': f'{base}/stream/episode.mp3', 'media_type': 'mp3', 'bitrate': 128}]
                    else:
                        body = [{'element': 'audio', 'url': f'{base}/stream/live.m3u', 'media_type': 'mp3', 'bitrate': 128}]
                    self._send(200, json.dumps({'head': {'status': '200'}, 'body': body}).encode())
                    return

                # Playlist & audio stream endpoints
                if parsed.path == '/stream/live.m3u':
                    self._send(200, f'#EXTM3U\n{base}/stream/live.mp3\n'.encode(), 'audio/x-mpegurl')
                    return
                if parsed.path == '/stream/live.pls':
                    self._send(200, f'[playlist]\nFile1={base}/stream/live.mp3\nNumberOfEntries=1\n'.encode(), 'audio/x-scpls')
                    return
                if parsed.path == '/stream/hls.m3u8':
                    m3u8 = (
                        '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n'
                        f'#EXTINF:2.5,\n{base}/stream/live.mp3\n#EXT-X-ENDLIST\n'
                    )
                    self._send(200, m3u8.encode(), 'application/vnd.apple.mpegurl')
                    return
                if parsed.path in ('/stream/live.mp3', '/stream/episode.mp3'):
                    srv.stream_hits[parsed.path] = srv.stream_hits.get(parsed.path, 0) + 1
                    self._send(200, srv.mp3_bytes, 'audio/mpeg', {'icy-name': 'Boston Jazz FM', 'icy-br': '128'})
                    return
                if parsed.path == '/stream/dead.mp3':
                    srv.stream_hits[parsed.path] = srv.stream_hits.get(parsed.path, 0) + 1
                    self._send(503, b'unavailable', 'text/plain')
                    return
                if parsed.path == '/stream/html-trap':
                    self._send(200, b'<html><body>Not audio</body></html>', 'text/html')
                    return
                if parsed.path.startswith('/art/'):
                    self._send(200, srv.art_bytes, 'image/jpeg')
                    return

                # Zippopotam
                if parsed.path.startswith('/us/'):
                    self._send(200, json.dumps({
                        'post code': parsed.path.rsplit('/', 1)[-1],
                        'places': [{'place name': 'Boston', 'state abbreviation': 'MA',
                                    'latitude': '42.3601', 'longitude': '-71.0589'}],
                    }).encode())
                    return

                # MusicBrainz + CoverArtArchive
                if parsed.path.startswith('/ws/2/recording/'):
                    self._send(200, json.dumps({
                        'recordings': [{
                            'score': 100,
                            'title': 'So What',
                            'artist-credit': [{'name': 'Miles Davis'}],
                            'releases': [{'id': 'rel-e2e-1', 'title': 'Kind of Blue', 'status': 'Official'}],
                        }],
                    }).encode())
                    return
                if parsed.path.startswith('/release/rel-e2e-1'):
                    self._send(200, json.dumps({
                        'images': [{'front': True, 'thumbnails': {'250': f'{base}/cover/front.jpg'}, 'image': f'{base}/cover/front.jpg'}],
                    }).encode())
                    return
                if parsed.path == '/cover/front.jpg':
                    self._send(200, srv.cover_bytes, 'image/jpeg')
                    return

                self._send(404, b'not found', 'text/plain')

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer((bind_ip, 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f'http://{bind_ip}:{self.port}'
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> 'FakeRadioAndAudioServer':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class FakeGitHubServer:
    """Serves GitHub commits/compare API and codeload tar.gz archives for BridgeReleaseUpdater E2E."""

    def __init__(self, *, repo: str = 'DanielDavis05/Cr100-Bridge', head_sha: str, source_root: Path):
        self.repo = repo
        self.head_sha = head_sha
        self.source_root = source_root
        self.tarball_bytes = self._build_tarball(source_root)
        self.requests: list[str] = []
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                srv.requests.append(self.path)
                if self.path.startswith(f'/repos/{srv.repo}/commits?per_page=1&sha='):
                    body = json.dumps([{
                        'sha': srv.head_sha,
                        'commit': {'message': 'E2E release commit\n\nDetails', 'committer': {'date': '2026-12-09T12:00:00Z'}},
                    }]).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith(f'/repos/{srv.repo}/compare/'):
                    body = json.dumps({'status': 'ahead', 'ahead_by': 2, 'behind_by': 0}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.endswith(f'/tar.gz/{srv.head_sha}'):
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/gzip')
                    self.send_header('Content-Length', str(len(srv.tarball_bytes)))
                    self.end_headers()
                    self.wfile.write(srv.tarball_bytes)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self._thread.start()

    @staticmethod
    def _build_tarball(source_root: Path) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tf:
            for rel in (
                'requirements.txt', 'README.md', 'install.sh',
                'tools/distribution.py', 'tools/build_info.py', 'tools/radio_platform.py',
                'scripts/cr100-bridge',
            ):
                p = source_root / rel
                if p.is_file():
                    tf.add(p, arcname=f'Cr100-Bridge-head/{rel}')
            # Include all systemd unit files
            for p in sorted((source_root / 'systemd').glob('*.service')):
                tf.add(p, arcname=f'Cr100-Bridge-head/systemd/{p.name}')
        return buf.getvalue()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> 'FakeGitHubServer':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
