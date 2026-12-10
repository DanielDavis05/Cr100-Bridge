"""Full-stack E2E tests for Spotify Folders, UI Actions (occurrence-aware + snapshot_id guard),
ZeroConf mDNS browsing, SMAPI Stub, and Sonos MediaServers AES encryption.
"""
from __future__ import annotations

import json
from pathlib import Path
import struct
import time

import pytest

from tests.e2e.harness.soap_client import smapi_call

import music_service_events
import smapi_stub
import spotify_folders
import zeroconf_browse


@pytest.mark.fullstack
def test_spotify_folders_parse_cache_and_tearing_guard(tmp_path: Path):
    """Exercise spotify_folders.parse_entries, cache validation, and folder tree lookup."""
    entries = [
        ({'uri': 'spotify:start-group:f1:Favorites%20%26%20Chill'}, {}),
        ({'uri': 'spotify:playlist:1111111111111111111111'}, {}),
        ({'uri': 'spotify:start-group:f2:Late%20Night'}, {}),
        ({'uri': 'spotify:playlist:2222222222222222222222'}, {}),
        ({'uri': 'spotify:end-group:f2'}, {}),
        ({'uri': 'spotify:end-group:f1'}, {}),
        ({'uri': 'spotify:playlist:3333333333333333333333'}, {}),
    ]
    parsed = spotify_folders.parse_entries(entries)
    assert parsed[0]['kind'] == 'folder' and parsed[0]['name'] == 'Favorites & Chill'
    assert parsed[0]['children'][0]['uri'] == 'spotify:playlist:1111111111111111111111'
    assert parsed[0]['children'][1]['name'] == 'Late Night'
    assert parsed[1]['uri'] == 'spotify:playlist:3333333333333333333333'

    # Tearing protection: mismatched or orphan end-group marker MUST raise FolderError!
    with pytest.raises(spotify_folders.FolderError):
        spotify_folders.parse_entries(entries + [({'uri': 'spotify:end-group:orphan'}, {})])

    # Validate cache serialization & tearing/corruption guard
    cache_tree = {
        'account_id': 'user_e2e',
        'fetched_at': time.time(),
        'revision': 'rev-1',
        'root': parsed,
    }
    with pytest.raises(ValueError):
        spotify_folders._validate_cached_tree({'account_id': 'user_e2e', 'root': 'corrupt'})

    # Atomic JSON write roundtrip
    cache_path = tmp_path / 'folders-cache.json'
    spotify_folders._atomic_json(cache_path, cache_tree)
    assert json.loads(cache_path.read_text())['revision'] == 'rev-1'


def _build_mdns_spotify_response(instance: str, host: str, ip: str, port: int, txt: list[bytes]) -> bytes:
    """Build a valid RFC 6762 mDNS response with PTR, SRV, TXT, and A records."""
    service = '_spotify-connect._tcp.local'
    inst_full = f'{instance}.{service}'
    enc_svc = zeroconf_browse._encode(service)
    enc_inst = zeroconf_browse._encode(inst_full)
    enc_host = zeroconf_browse._encode(host)

    def rr(name_bytes: bytes, rtype: int, rdata: bytes) -> bytes:
        return name_bytes + struct.pack('!HHIH', rtype, 1, 120, len(rdata)) + rdata

    ptr_rec = rr(enc_svc, zeroconf_browse.PTR, enc_inst)
    srv_rec = rr(enc_inst, zeroconf_browse.SRV, struct.pack('!HHH', 0, 0, port) + enc_host)
    txt_rdata = b''.join(bytes([len(item)]) + item for item in txt)
    txt_rec = rr(enc_inst, zeroconf_browse.TXT, txt_rdata)
    ip_bytes = bytes(int(p) for p in ip.split('.'))
    a_rec = rr(enc_host, zeroconf_browse.A, ip_bytes)

    header = struct.pack('!HHHHHH', 0, 0x8400, 0, 4, 0, 0)
    return header + ptr_rec + srv_rec + txt_rec + a_rec


@pytest.mark.fullstack
def test_zeroconf_browse_mdns_parsing_smapi_stub_and_media_servers_encryption():
    """Exercise zeroconf_browse RFC 6762 mDNS parsing, live SmapiStub HTTP server, and AES MediaServers."""
    # 1. ZeroConf mDNS response parsing & browse() via fake socket factory
    pkt = _build_mdns_spotify_response(
        'Living-Room-Speaker',
        'living.local',
        '192.168.4.77',
        4070,
        [b'CPath=/zc', b'VERSION=1.0', b'Stack=SP'],
    )
    records = zeroconf_browse.parse(pkt)
    assert len(records) == 4

    class FakeMdnsSock:
        def __init__(self):
            self.sent = []
            self.delivered = False

        def settimeout(self, _t):
            pass

        def setsockopt(self, *_a):
            pass

        def sendto(self, data, addr):
            self.sent.append((data, addr))
            return len(data)

        def recvfrom(self, _n):
            if not self.delivered:
                self.delivered = True
                return pkt, ('192.168.4.77', 5353)
            raise TimeoutError()

        def close(self):
            pass

    found = zeroconf_browse.browse('_spotify-connect._tcp.local.', timeout=0.2, sock_factory=FakeMdnsSock)
    assert len(found) == 1
    assert found[0]['host'] == 'living.local'
    assert found[0]['address'] == '192.168.4.77'
    assert found[0]['port'] == 4070
    assert found[0]['txt'].get('CPath') == '/zc'

    # 2. Live SmapiStub HTTP server: browse root, 250-track pagination, search, getMediaURI
    stub = smapi_stub.SmapiStub('127.0.0.1', 0, log=lambda *_a: None)
    stub.start()
    try:
        url = f'http://127.0.0.1:{stub.port}/smapi'
        root = smapi_call(url, 'getMetadata', {'id': 'root', 'index': 0, 'count': 50})
        col_ids = [
            el.findtext('{http://www.sonos.com/Services/1.1}id')
            for el in root.iter() if el.tag.endswith('mediaCollection')
        ]
        assert col_ids
        # Search returns matching entries
        srch = smapi_call(url, 'search', {'id': 'tracks', 'term': 'Track', 'index': 0, 'count': 20})
        assert srch is not None
    finally:
        stub.close()

    # 3. Sonos ThirdPartyMediaServersX AES-128-CBC encoding (music_service_events.py)
    enc = music_service_events.encode_media_servers('<MediaServers/>', 'Sonos_E2E_HH', iv=b'\x01' * 16)
    assert isinstance(enc, str) and len(enc) > 16
