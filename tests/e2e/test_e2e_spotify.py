"""Full-stack E2E tests for Spotify: PKCE OAuth & Token Persistence, SMAPI Service,
Per-Controller Menu Locks & ControllerNotices, Playback URI Validation, and SpotifyAutoplay.
"""
from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from tests.e2e.harness.soap_client import SoapFault, smapi_call

import spotify_auth
import spotify_autoplay
import spotify_client
import spotify_playback
import spotify_service


class _LocalSpotifyAPI:
    def __init__(self):
        self.snapshot_id = 'snap-v1'
        self.tracks = [
            {'id': f'track{i:017d}', 'type': 'track', 'name': f'Track {i}', 'duration_ms': 180000,
             'is_playable': True, 'artists': [{'id': 'art1', 'name': 'Miles Davis'}],
             'album': {'id': 'alb1', 'name': 'Kind of Blue',
                       'images': [{'url': 'https://i.scdn.co/image/e2e1', 'width': 300}]}}
            for i in range(1, 7)
        ]

    def get(self, path, params=None):
        params = params or {}
        if path == '/me':
            return {'id': 'e2e_user', 'display_name': 'E2E Listener', 'product': 'premium'}
        if path == '/me/playlists':
            return {'total': 1, 'items': [
                {'id': 'pl00000000000000000001', 'name': 'Jazz Favorites', 'snapshot_id': self.snapshot_id,
                 'tracks': {'total': len(self.tracks)}, 'images': [{'url': 'https://i.scdn.co/image/e2e1', 'width': 300}]}
            ]}
        if path == '/playlists/pl00000000000000000001':
            return {'id': 'pl00000000000000000001', 'name': 'Jazz Favorites', 'snapshot_id': self.snapshot_id,
                    'tracks': {'total': len(self.tracks), 'items': [{'track': t} for t in self.tracks]}}
        if path in ('/playlists/pl00000000000000000001/items', '/playlists/pl00000000000000000001/tracks'):
            off = int(params.get('offset', 0))
            lim = int(params.get('limit', 50))
            return {'total': len(self.tracks), 'snapshot_id': self.snapshot_id,
                    'items': [{'track': t, 'item': t} for t in self.tracks[off:off + lim]]}
        if path == '/me/tracks':
            return {'total': len(self.tracks), 'items': [{'track': t} for t in self.tracks]}
        if path == '/me/albums':
            return {'total': 1, 'items': [{'album': {
                'id': 'alb0000000000000000001', 'name': 'Kind of Blue',
                'artists': [{'id': 'art1', 'name': 'Miles Davis'}],
                'images': [{'url': 'https://i.scdn.co/image/e2e1', 'width': 300}],
                'tracks': {'total': len(self.tracks), 'items': self.tracks},
            }}]}
        if path == '/search':
            return {
                'tracks': {'total': 2, 'items': self.tracks[:2]},
                'albums': {'total': 0, 'items': []},
                'artists': {'total': 0, 'items': []},
                'playlists': {'total': 0, 'items': []},
            }
        if path.startswith('/tracks/'):
            tid = path.rsplit('/', 1)[-1]
            for t in self.tracks:
                if t['id'] == tid:
                    return t
        return {'items': [], 'total': 0}


@pytest.mark.fullstack
def test_spotify_smapi_per_controller_menu_locks_and_playback_validation():
    """Exercise SpotifyService SMAPI: per-controller menus, locked section enforcement, and URI identity check."""
    api = _LocalSpotifyAPI()
    locked_events: list[tuple] = []
    mac_locked = '00:0e:58:55:66:01'

    menu_settings = {
        'controller_menus': {
            mac_locked: {
                'items': [
                    {'id': 'playlists', 'kind': 'builtin', 'target': 'playlists', 'label': 'My Playlists', 'locked': False},
                    {'id': 'albums', 'kind': 'builtin', 'target': 'albums', 'label': 'Saved Albums', 'locked': False},
                    {'id': 'tracks', 'kind': 'builtin', 'target': 'tracks', 'label': 'Liked Songs', 'locked': False},
                    {'id': 'search', 'kind': 'builtin', 'target': 'search', 'label': 'Search', 'locked': True},
                ]
            }
        }
    }

    svc = spotify_service.SpotifyService(
        '127.0.0.1',
        0,
        api,
        service_id=240,
        menu_settings=menu_settings,
        controller_resolver=lambda ip: mac_locked,
        on_locked=lambda ip, msg: locked_events.append((ip, msg)),
    )
    svc.start()
    try:
        url = f'http://127.0.0.1:{svc.port}/smapi'

        root = smapi_call(url, 'getMetadata', {'id': 'root', 'index': 0, 'count': 50})
        ids = [el.text for el in root.iter() if el.tag.endswith('id') and el.text]
        assert any('playlists' in i for i in ids), ids

        # Search is LOCKED for mac_locked -> must fault AND fire on_locked callback!
        with pytest.raises(SoapFault):
            smapi_call(url, 'search', {'id': 'tracks', 'term': 'Miles', 'index': 0, 'count': 10})
        assert locked_events

        # Unlocked playlists browse succeeds!
        pl_root_id = next(i for i in ids if 'playlists' in i)
        pls = smapi_call(url, 'getMetadata', {'id': pl_root_id, 'index': 0, 'count': 50})
        pl_ids = [el.text for el in pls.iter() if el.tag.endswith('id') and el.text]
        assert pl_ids
        tracks_xml = smapi_call(url, 'getMetadata', {'id': pl_ids[0], 'index': 0, 'count': 50})
        assert 'Track 1' in ''.join(tracks_xml.itertext())

        # Playback identity validation: reject mismatched sid / DTD injection!
        assert spotify_playback.owns('x-sonos-http:track%3A123.mp3?sid=240', '', service_id=240) is True
        assert spotify_playback.owns('x-sonos-http:track%3A123.mp3?sid=999', '', service_id=240) is False
        with pytest.raises(ValueError):
            spotify_playback.resolve_playback(
                'x-rincon-cpcontainer:1006206cspotify%3aplaylist%3apl00000000000000000001',
                '<!DOCTYPE x><DIDL-Lite/>',
                service_id=240,
            )
    finally:
        svc.close()


@pytest.mark.fullstack
def test_spotify_pkce_oauth_token_store_and_status(tmp_path: Path):
    """Verify PKCE pair generation, auth URL construction, 0600 token file persistence, and status check."""
    verifier, challenge = spotify_auth.pkce_pair()
    assert len(verifier) >= 43 and len(challenge) >= 43 and '=' not in challenge
    auth_url = spotify_auth.authorization_url('e2e-client-id', 'http://127.0.0.1:8888/callback', 'st123', challenge)
    assert 'code_challenge_method=S256' in auth_url and 'e2e-client-id' in auth_url

    tok_file = tmp_path / 'spotify-token.json'
    spotify_client.save_token_response(
        tok_file,
        'e2e-client-id',
        {'access_token': 'tok-1', 'refresh_token': 'ref-1', 'expires_in': 3600, 'scope': 'user-library-read'},
    )
    assert (tok_file.stat().st_mode & 0o777) == 0o600
    loaded = spotify_client.read_token_file(tok_file, 'e2e-client-id')
    assert loaded['access_token'] == 'tok-1' and loaded['refresh_token'] == 'ref-1'
    st = spotify_auth.status('e2e-client-id', tok_file)
    assert st['authorized'] is True


@pytest.mark.fullstack
def test_spotify_autoplay_live_toggle_and_status():
    """Verify SpotifyAutoplay respects live callable enabled toggle without interrupting playback."""
    api = _LocalSpotifyAPI()
    enabled_flag = [True]

    class FakeBinding:
        native_sonos = True
        native_id = 'RINCON_AP01'
        native_url = 'http://127.0.0.1:1400'

    class FakeBackend:
        def room(self, rid):
            return room

    class FakeRoom:
        id = 'sonos:RINCON_AP01'
        name = 'Living Room'
        available = True
        binding = FakeBinding()
        backend = FakeBackend()

        def status(self):
            return {'state': 'PLAYING', 'track_uri': 'spotify:track:track00000000000000001'}

        def group_members(self):
            return [self.id]

    class FakeConnect:
        def available(self):
            return True

    room = FakeRoom()
    ap = spotify_autoplay.SpotifyAutoplay(
        api,
        folder_provider=None,
        enabled=lambda: enabled_flag[0],
        rooms=lambda: [room],
        connect_factory=lambda: FakeConnect(),
        poll_interval=0.05,
    )
    try:
        assert ap.is_enabled() is True
        enabled_flag[0] = False
        assert ap.is_enabled() is False
        assert ap.status(room) is None
        enabled_flag[0] = True
        assert ap.is_enabled() is True
    finally:
        ap.close()
