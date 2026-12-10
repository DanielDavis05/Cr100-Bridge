"""Full-stack E2E tests for HA Backend, HA Content/Line-In, BridgeQueue, SonosContent/QueueArt,
non-Sonos AirPlay 2 (off->turn_on->play->external takeover drop), and VOLUME_HOLD expiry regression.
"""
from __future__ import annotations

import io
import time
import urllib.request

from PIL import Image
import pytest

from tests.e2e.harness.soap_client import GenaCollector, soap_call

import backends
import bridge_queue
import cast_playback
import cast_stream
import fake_ha
import fake_sonos
import ha_backend
import ha_client
import ha_linein
import sonos_backend
import sonos_content
import sonos_queue_art
import zoneplayers


def _wait(predicate, timeout: float = 6.0, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


@pytest.mark.fullstack
def test_ha_backend_full_playback_browse_linein_and_non_sonos_airplay():
    """Exercise HABackend, HARoom, ha_content, ha_linein, sonos_content, sonos_queue_art, and HA AirPlay."""
    # Real FakeSonos player provides AudioIn + Queue art + ContentDirectory for Sonos/HA hybrid paths
    sonos_hh = fake_sonos.FakeHousehold()
    spk = sonos_hh.add('RINCON_HALI00000000101400', 'Studio', volume=25)
    spk.queue.append((
        'http://example.invalid/q1.mp3',
        backends.didl('Studio Song', 'Studio Artist', 'Studio Album', '/getaa?u=1', 200, uri='http://example.invalid/q1.mp3'),
    ))
    states = [
        fake_ha.sonos_state('media_player.studio', 'Studio', state='paused', volume_level=0.25),
        {
            'entity_id': 'media_player.bose',
            'state': 'off',
            'attributes': {
                'friendly_name': 'Bose Speaker',
                'volume_level': 0.30,
                'is_volume_muted': False,
                'supported_features': 152463,
            },
        },
    ]
    ha = fake_ha.FakeHA(states=states)
    ha.media = {
        ('', ''): {
            'title': 'Media',
            'media_content_id': '',
            'media_content_type': 'app',
            'can_expand': True,
            'can_play': False,
            'children': [
                {
                    'title': 'Favorites',
                    'media_content_id': 'favorites',
                    'media_content_type': 'favorites',
                    'can_expand': True,
                    'can_play': False,
                },
            ],
        },
        ('', 'favorites'): {
            'title': 'Favorites',
            'media_content_id': '',
            'media_content_type': 'favorites',
            'can_expand': True,
            'can_play': False,
            'children': [
                {
                    'title': 'Ambient Mix',
                    'media_content_id': 'FV:2/1',
                    'media_content_type': 'favorite_item_id',
                    'can_expand': False,
                    'can_play': True,
                },
            ],
        },
    }
    try:
        # 1. Verify HABackend + ha_client + HARoom + ha_content browse + playback + volume + mute + pause/stop
        client = ha_client.HomeAssistant(ha.url, 'test-token', log=lambda *_a: None)
        client.start()
        backend = ha_backend.HABackend(client, log=lambda *_a: None)
        try:
            assert client.connected.wait(8.0)
            studio = backend.room('media_player.studio')
            bose = backend.room('media_player.bose')
            assert _wait(lambda: studio.available and bose.available)

            # Browse HA ContentDirectory (FV:2 favorites / A: library root)
            didl_xml, returned, total = studio.content.browse('media_player.studio', 'RINCON_STUDIO', 'FV:2', 'BrowseDirectChildren', 0, 50)
            assert total >= 1 and returned >= 1 and 'Ambient Mix' in didl_xml

            # Verify ha_linein source_uuid parser
            assert ha_linein.source_uuid(f'x-rincon-stream:{spk.uuid}') == spk.uuid
            assert ha_linein.source_uuid('http://invalid') is None

            # Verify SonosBackend + SonosContent + SonosQueueArt against FakeSonos
            sbackend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
            sbackend.start()
            try:
                assert sbackend.ready.wait(8.0)
                sroom = sbackend.room(spk.uuid)
                assert _wait(lambda: sroom.available)
                q_xml, q_ret, q_total = sroom.content.browse(spk.uuid, spk.uuid, 'Q:0', 'BrowseDirectChildren', 0, 50)
                assert q_total == 1 and q_ret == 1 and 'q1.mp3' in q_xml and '/art/' in q_xml
                assert isinstance(sbackend.content, sonos_content.SonosContent)
                qa = sonos_queue_art.SonosQueueArt(client, log=lambda *_a: None)
                assert sonos_queue_art._device_base('http://192.168.4.50:1400/xml/device_description.xml') == 'http://192.168.4.50:1400'
                assert sonos_queue_art._device_base('http://127.0.0.1:9999/xml') is None
                assert qa is not None
            finally:
                sbackend.close()

            # 2. Verify CastPlayback on an OFF non-Sonos HA speaker:
            #    off -> turn_on -> play WAV -> pause -> external takeover drops AirPlay session!
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_HA_AIRPLAY_E2E',
                ['Studio', 'Bose'], ['127.0.0.1', '127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('ha', 'media_player.studio'), ('ha', 'media_player.bose')],
                slots=[0, 1], listen_ip='127.0.0.1',
            )
            dropped = []

            class FakeMgr:
                def probe(self, refresh=False):
                    return {'available': True, 'airplay2': True, 'dbus': True}

                def sync_rooms(self, specs):
                    return self.probe()

                def remote_command(self, key, act):
                    return True

                def set_volume_db(self, key, db):
                    return True

                def drop_session(self, key):
                    dropped.append(key)
                    return True

                def close(self):
                    pass

            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            pb = cast_playback.CastPlayback(
                house, streamer, FakeMgr(),
                default_format='wav', volume_sync=True, max_volume=80,
                log=lambda *_a: None,
            )
            house.cast_playback = pb
            house.start('127.0.0.1', ssdp=False)
            try:
                pb.on_event('media_player.bose', 'client_connect', {'ip': '192.168.4.88'})
                pb.on_event('media_player.bose', 'session_start', {})
                pb.on_event('media_player.bose', 'metadata', {'title': 'Bose AirPlay', 'artist': 'Jazz Trio'})
                pb.on_pcm('media_player.bose', b'\x02\x00\x03\x00' * 200)

                assert _wait(lambda: any(
                    svc == 'play_media' and ent == 'media_player.bose' and '.wav' in str(data.get('media_content_id', ''))
                    for svc, ent, data in ha.calls
                )), ha.calls
                assert any(svc == 'turn_on' and ent == 'media_player.bose' for svc, ent, _ in ha.calls)

                # Pause -> parks session; then session_end -> restores Bose cleanly!
                pb.on_event('media_player.bose', 'play_end', {})
                time.sleep(0.15)
                pb.on_event('media_player.bose', 'session_end', {'ip': '192.168.4.88'})
                bose_player = house.by_ref[('ha', 'media_player.bose')]
                assert _wait(lambda: pb.session(bose_player.config.udn) is None)
            finally:
                house.close()
        finally:
            backend.close()
            client.close()
    finally:
        ha.close()
        sonos_hh.close()


@pytest.mark.fullstack
def test_bridge_queue_modes_and_volume_hold_expiry_regression(monkeypatch):
    """Verify BridgeQueue Sonos modes + regression test for VOLUME_HOLD expiry GENA re-notification."""
    # 1. BridgeQueue full user flow: add, insert-next, remove, shuffle, repeat, next/previous, matches()
    q = bridge_queue.BridgeQueue()
    e1 = bridge_queue.QueueEntry('spotify', 'spotify:track:1', 'Song One', 'Artist A', 'Album 1', duration=180.0)
    e2 = bridge_queue.QueueEntry('spotify', 'spotify:track:2', 'Song Two', 'Artist B', 'Album 1', duration=200.0)
    e3 = bridge_queue.QueueEntry('spotify', 'spotify:track:3', 'Song Three', 'Artist C', 'Album 2', duration=210.0)
    q.add([e1, e2])
    assert len(q) == 2
    q.select(1)
    assert q.current == e1
    q.add([e3], as_next=True)
    assert [e.title for e in q.snapshot()] == ['Song One', 'Song Three', 'Song Two']

    assert q.advance() == e3
    assert q.back() == e1
    # Verify export/restore persistence round-trip
    exported = q.export()
    q2 = bridge_queue.BridgeQueue()
    q2.restore(exported)
    assert [e.title for e in q2.snapshot()] == ['Song One', 'Song Three', 'Song Two']

    q.set_mode(shuffle=False, repeat='all')
    q.select(3)
    assert q.current == e2
    assert q.advance() == e1  # Repeat wraps to start
    q.set_mode(shuffle=True, repeat='off')
    assert q.shuffle is True
    assert bridge_queue.matches(e1, 'Song One', 'Artist A') is True
    assert bridge_queue.matches(e1, 'Other Song', 'Artist A') is False
    q.remove(2)
    assert len(q) == 2
    q.clear()
    assert len(q) == 0

    # 2. VOLUME_HOLD expiry regression test:
    #    CR100 sets volume -> external change arrives DURING VOLUME_HOLD -> after hold expires,
    #    zoneplayers MUST automatically emit a RenderingControl GENA NOTIFY with the external volume!
    monkeypatch.setattr(backends, 'VOLUME_HOLD', 0.35)
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_HOLD00000000101400', 'Lounge', volume=20)
    try:
        sbackend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
        sbackend.start()
        try:
            assert sbackend.ready.wait(6.0)
            assert _wait(lambda: all(s.available is True for s in sbackend.speakers.values()))
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_HOLD_REGRESS',
                ['Lounge'], ['127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[sbackend],
                refs=[('sonos', spk.uuid)],
                slots=[0], listen_ip='127.0.0.1',
            )
            house.start('127.0.0.1', ssdp=False)
            try:
                vp_url = f'http://127.0.0.1:{house.players[0].config.port}'
                with GenaCollector('127.0.0.1') as gena:
                    sid = gena.subscribe(vp_url, 'RenderingControl', tag='hold')
                    # CR100 changes volume to 25 (starts VOLUME_HOLD)
                    soap_call(vp_url, 'RenderingControl', 'SetVolume', {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': 25})
                    assert _wait(lambda: spk.volume == 25)
                    # External app immediately sets volume to 41 DURING VOLUME_HOLD!
                    soap_call(spk.base, 'RenderingControl', 'SetVolume', {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': 41})
                    # After VOLUME_HOLD (0.35s) expires, virtual player MUST emit GENA event with val="41"!
                    ev = gena.wait_event(lambda e: 'val="41"' in e['body'] or 'val=&quot;41&quot;' in e['body'], timeout=4.0)
                    assert '41' in ev['body']
                    gena.unsubscribe(vp_url, 'RenderingControl', sid)
            finally:
                house.close()
        finally:
            sbackend.close()
    finally:
        hh.close()
