"""Wire-level Sonos UPnP/SOAP, GENA, SSDP, SMAPI, UDP Remote, and TCP 4444 client helpers."""
from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape as xml_escape
import xml.etree.ElementTree as ET

SERVICES = {
    'AVTransport': ('/MediaRenderer/AVTransport/Control', 'urn:schemas-upnp-org:service:AVTransport:1'),
    'RenderingControl': ('/MediaRenderer/RenderingControl/Control', 'urn:schemas-upnp-org:service:RenderingControl:1'),
    'GroupRenderingControl': ('/MediaRenderer/GroupRenderingControl/Control', 'urn:schemas-upnp-org:service:GroupRenderingControl:1'),
    'ZoneGroupTopology': ('/ZoneGroupTopology/Control', 'urn:schemas-upnp-org:service:ZoneGroupTopology:1'),
    'DeviceProperties': ('/DeviceProperties/Control', 'urn:schemas-upnp-org:service:DeviceProperties:1'),
    'ContentDirectory': ('/MediaServer/ContentDirectory/Control', 'urn:schemas-upnp-org:service:ContentDirectory:1'),
    'Queue': ('/MediaRenderer/Queue/Control', 'urn:schemas-upnp-org:service:Queue:1'),
    'AudioIn': ('/AudioIn/Control', 'urn:schemas-upnp-org:service:AudioIn:1'),
    'AlarmClock': ('/AlarmClock/Control', 'urn:schemas-upnp-org:service:AlarmClock:1'),
    'SystemProperties': ('/SystemProperties/Control', 'urn:schemas-upnp-org:service:SystemProperties:1'),
    'MusicServices': ('/MusicServices/Control', 'urn:schemas-upnp-org:service:MusicServices:1'),
    'GroupManagement': ('/GroupManagement/Control', 'urn:schemas-upnp-org:service:GroupManagement:1'),
}

EVENT_PATHS = {
    'AVTransport': '/MediaRenderer/AVTransport/Event',
    'RenderingControl': '/MediaRenderer/RenderingControl/Event',
    'GroupRenderingControl': '/MediaRenderer/GroupRenderingControl/Event',
    'ZoneGroupTopology': '/ZoneGroupTopology/Event',
    'DeviceProperties': '/DeviceProperties/Event',
    'ContentDirectory': '/MediaServer/ContentDirectory/Event',
    'Queue': '/MediaRenderer/Queue/Event',
    'AudioIn': '/AudioIn/Event',
    'AlarmClock': '/AlarmClock/Event',
    'SystemProperties': '/SystemProperties/Event',
    'MusicServices': '/MusicServices/Event',
    'GroupManagement': '/GroupManagement/Event',
}


class SoapFault(RuntimeError):
    def __init__(self, status: int, code: str, body: str):
        super().__init__(f'SOAP fault HTTP {status} (UPnP {code}): {body[:300]}')
        self.status = status
        self.code = code
        self.body = body


def soap_call(
    base_url: str,
    service: str,
    action: str,
    args: dict | None = None,
    *,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Execute a Sonos UPnP SOAP action and return child text elements as a dict."""
    control_path, service_type = SERVICES[service]
    inner = ''.join(f'<{k}>{xml_escape(str(v))}</{k}>' for k, v in (args or {}).items())
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service_type}">{inner}</u:{action}></s:Body>'
        '</s:Envelope>'
    ).encode('utf-8')
    req_headers = {
        'Content-Type': 'text/xml; charset="utf-8"',
        'SOAPACTION': f'"{service_type}#{action}"',
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(base_url.rstrip('/') + control_path, data=envelope, headers=req_headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace')
        code = ''
        try:
            root = ET.fromstring(raw)
            for el in root.iter():
                if el.tag.endswith('errorCode') and el.text:
                    code = el.text.strip()
                    break
        except ET.ParseError:
            pass
        raise SoapFault(err.code, code, raw) from err

    root = ET.fromstring(raw)
    result: dict[str, str] = {}
    for el in root.iter():
        if el.tag.endswith(f'{action}Response'):
            for child in el:
                tag = child.tag.split('}')[-1]
                result[tag] = child.text or ''
            break
    return result


def smapi_call(
    url: str,
    action: str,
    args: dict | None = None,
    *,
    timeout: float = 10.0,
) -> ET.Element:
    """Execute a SMAPI 1.1 SOAP call and return the parsed XML root."""
    ns = 'http://www.sonos.com/Services/1.1'
    inner = ''.join(f'<{k}>{xml_escape(str(v))}</{k}>' for k, v in (args or {}).items())
    envelope = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<s:Body><{action} xmlns="{ns}">{inner}</{action}></s:Body>'
        '</s:Envelope>'
    ).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=envelope,
        headers={
            'Content-Type': 'text/xml; charset="utf-8"',
            'SOAPACTION': f'"{ns}#{action}"',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as err:
        raw = err.read()
        raise SoapFault(err.code, str(err.code), raw.decode('utf-8', errors='replace')) from err
    return ET.fromstring(raw)


class GenaCollector:
    """Local HTTP server that subscribes to UPnP GENA event streams and records NOTIFY payloads."""

    def __init__(self, bind_ip: str = '127.0.0.1'):
        self.bind_ip = bind_ip
        self.events: list[dict] = []
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_NOTIFY(self):
                length = int(self.headers.get('Content-Length', '0') or '0')
                body = self.rfile.read(length).decode('utf-8', errors='replace')
                item = {
                    'time': time.monotonic(),
                    'path': self.path,
                    'sid': self.headers.get('SID', ''),
                    'seq': self.headers.get('SEQ', ''),
                    'body': body,
                }
                with collector._cond:
                    collector.events.append(item)
                    collector._cond.notify_all()
                self.send_response(200)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer((bind_ip, 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self._thread.start()

    def subscribe(self, base_url: str, service: str, *, tag: str = 'ev', timeout_sec: int = 300) -> str:
        callback = f'<http://{self.bind_ip}:{self.port}/{tag}>'
        req = urllib.request.Request(
            base_url.rstrip('/') + EVENT_PATHS[service],
            headers={
                'CALLBACK': callback,
                'NT': 'upnp:event',
                'TIMEOUT': f'Second-{timeout_sec}',
            },
            method='SUBSCRIBE',
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.headers.get('SID', '')

    def unsubscribe(self, base_url: str, service: str, sid: str) -> None:
        req = urllib.request.Request(
            base_url.rstrip('/') + EVENT_PATHS[service],
            headers={'SID': sid},
            method='UNSUBSCRIBE',
        )
        with urllib.request.urlopen(req, timeout=5.0):
            pass

    def wait_event(self, predicate, *, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for ev in self.events:
                    if predicate(ev):
                        return ev
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f'No matching GENA event within {timeout}s (received {len(self.events)})')
                self._cond.wait(rem)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> 'GenaCollector':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def ssdp_msearch(
    bind_ip: str = '127.0.0.1',
    *,
    st: str = 'urn:schemas-upnp-org:device:ZonePlayer:1',
    timeout: float = 2.0,
) -> list[dict[str, str]]:
    """Send an SSDP M-SEARCH and return parsed response header dicts."""
    msg = (
        'M-SEARCH * HTTP/1.1\r\n'
        'HOST: 239.255.255.250:1900\r\n'
        'MAN: "ssdp:discover"\r\n'
        'MX: 1\r\n'
        f'ST: {st}\r\n\r\n'
    ).encode('ascii')
    results: list[dict[str, str]] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind_ip))
        sock.bind((bind_ip, 0))
        sock.sendto(msg, ('239.255.255.250', 1900))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                raw, addr = sock.recvfrom(8192)
            except socket.timeout:
                break
            hdrs: dict[str, str] = {'_addr': f'{addr[0]}:{addr[1]}'}
            for line in raw.decode('utf-8', errors='replace').splitlines()[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    hdrs[k.strip().upper()] = v.strip()
            results.append(hdrs)
    return results


def build_remote_packet(
    *,
    key_hex: str,
    kind: bytes = b'P',
    session: bytes = b'0123456789ab',
    seq: int = 1,
    cmd_id: bytes = b'\x00' * 8,
    status: int = 0,
    arg: bytes = b'\x00' * 24,
) -> bytes:
    """Build a signed RCV1 packet for tools/controller_remote.py (UDP 3481)."""
    body = struct.pack('!4sc12sI8sB24s', b'RCV1', kind, session[:12].ljust(12, b'\x00'), seq,
                       cmd_id[:8].ljust(8, b'\x00'), status, arg[:24].ljust(24, b'\x00'))
    mac = hmac.new(bytes.fromhex(key_hex), body, hashlib.sha256).digest()
    return body + mac


def parse_remote_packet(data: bytes, key_hex: str) -> dict:
    if len(data) != 86:
        raise ValueError(f'Invalid RCV1 packet length {len(data)}')
    body, sig = data[:54], data[54:]
    expected = hmac.new(bytes.fromhex(key_hex), body, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError('Invalid RCV1 HMAC')
    magic, kind, session, seq, cmd_id, code, arg = struct.unpack('!4sc12sI8sB24s', body)
    return {
        'magic': magic,
        'kind': kind,
        'session': session,
        'seq': seq,
        'cmd_id': cmd_id,
        'code': code,
        'arg': arg.rstrip(b'\x00').decode('utf-8', errors='replace'),
    }
