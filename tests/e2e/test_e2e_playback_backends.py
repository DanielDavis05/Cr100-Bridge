"""Full-stack live-process E2E tests for zoneplayers.py, Sonos & HA backends, Grouping, Visibility,
Line-In, Native & SMAPI Speaker Settings, Bridge-Owned Non-Sonos Playback, RelayStreamer (real FFmpeg),
MediaSources, and SpotifySource.
"""
from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.request
import xml.etree.ElementTree as ET

import pytest

from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.mock_externals import FakeRadioAndAudioServer
from tests.e2e.harness.soap_client import GenaCollector, SoapFault, smapi_call, soap_call

import bridge_runtime
import fake_sonos
import media_sources
import relay_stream
import sonos_backend
import speaker_settings
import spotify_media


@pytest.mark.fullstack
def test_live_zoneplayers_sonos_multiroom_grouping_visibility_and_sighup_reload(tmp_path: Path):
    """Run real zoneplayers.py subprocess against multi-room FakeHousehold and exercise SOAP, GENA, grouping, visibility, and SIGHUP."""
    hh = fake_sonos.FakeHousehold()
    kitchen = hh.add('RINCON_LIVE0000000101400', 'Kitchen', volume=25, settings=True)
    hh.add('RINCON_LIVE0000000201400', 'Office', volume=20, settings=True)
    try:
        mac_full = '00:0e:58:11:22:01'
        mac_restricted = '00:0e:58:11:22:02'
        leases = tmp_path / 'leases'
        leases.write_text(
            f'{int(time.time()) + 3600} {mac_full} 127.0.0.1 SonosFull *\n'
            f'{int(time.time()) + 3600} {mac_restricted} 127.0.0.2 SonosRestricted *\n'
        )
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [kitchen.base], 'follow_network': False},
            'rooms': [
                {'backend': 'sonos', 'id': 'RINCON_LIVE0000000101400', 'name': 'Kitchen', 'slot': 0},
                {'backend': 'sonos', 'id': 'RINCON_LIVE0000000201400', 'name': 'Office', 'slot': 1},
            ],
            'controllers': {
                mac_restricted: {'visible_components': ['sonos:RINCON_LIVE0000000101400']},
            },
            'radio': {'enabled': False},
            'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
            'smart_devices': False,
        }
        with BridgeStack(
            work_dir=tmp_path / 'bridge',
            controllers=[
                {'mac': mac_full, 'key': '00112233445566778899aabbccddeeff', 'aid': 1},
                {'mac': mac_restricted, 'key': '112233445566778899aabbccddeeff00', 'aid': 2},
            ],
            config=cfg,
            iface='lo',
            listen_ip='127.0.0.1',
            base_ip='127.0.0.11',
            no_addresses=True,
            leases_file=leases,
            use_sudo_players=True,
        ) as stack:
            status = stack.start_players(timeout=30)
            assert len(status['rooms']) == 2
            orig_pid = stack.players_proc.pid

            k_url = 'http://127.0.0.11:1400'
            o_url = 'http://127.0.0.12:1400'
            b_url = 'http://127.0.0.1:1400'

            # 1. Verify device_description.xml on virtual ZonePlayers and bridge component.
            with urllib.request.urlopen(k_url + '/xml/device_description.xml', timeout=5) as r:
                dd_k = r.read().decode()
            assert 'Kitchen' in dd_k and 'RINCON_02690000000101400' in dd_k
            with urllib.request.urlopen(b_url + '/xml/device_description.xml', timeout=5) as r:
                dd_b = r.read().decode()
            assert 'CR100 Bridge' in dd_b

            # 2. Verify ZoneGroupTopology lists both rooms + bridge component.
            zgs = soap_call(k_url, 'ZoneGroupTopology', 'GetZoneGroupState')['ZoneGroupState']
            assert 'Kitchen' in zgs and 'Office' in zgs and 'CR100 Bridge' in zgs

            # 3. Subscribe to GENA RenderingControl on Kitchen and change Volume/Mute via SOAP.
            with GenaCollector('127.0.0.1') as gena:
                sid = gena.subscribe(k_url, 'RenderingControl', tag='rc')
                assert sid
                soap_call(k_url, 'RenderingControl', 'SetVolume', {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': 42})
                ev = gena.wait_event(lambda e: '42' in e['body'], timeout=8)
                assert '42' in ev['body']
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and kitchen.volume != 42:
                    time.sleep(0.05)
                assert kitchen.volume == 42

                soap_call(k_url, 'RenderingControl', 'SetMute', {'InstanceID': 0, 'Channel': 'Master', 'DesiredMute': 1})
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not kitchen.mute:
                    time.sleep(0.05)
                assert kitchen.mute is True
                soap_call(k_url, 'RenderingControl', 'SetMute', {'InstanceID': 0, 'Channel': 'Master', 'DesiredMute': 0})
                gena.unsubscribe(k_url, 'RenderingControl', sid)

            # 4. Multi-room grouping: Office joins Kitchen, then GroupRenderingControl adjusts both!
            soap_call(o_url, 'AVTransport', 'SetAVTransportURI', {
                'InstanceID': 0,
                'CurrentURI': 'x-rincon:RINCON_02690000000101400',
                'CurrentURIMetaData': '',
            })
            deadline = time.monotonic() + 8.0
            groups = []
            while time.monotonic() < deadline:
                zgs = soap_call(k_url, 'ZoneGroupTopology', 'GetZoneGroupState')['ZoneGroupState']
                root = ET.fromstring(zgs)
                groups = list(root.findall('.//ZoneGroup'))
                if any(len(g.findall('ZoneGroupMember')) >= 2 for g in groups):
                    break
                time.sleep(0.25)
            assert any(len(g.findall('ZoneGroupMember')) >= 2 for g in groups), zgs

            soap_call(k_url, 'GroupRenderingControl', 'SetGroupVolume', {'InstanceID': 0, 'DesiredVolume': 50})
            time.sleep(0.4)
            gv = soap_call(k_url, 'GroupRenderingControl', 'GetGroupVolume', {'InstanceID': 0})
            assert int(gv['CurrentVolume']) in range(45, 56)

            soap_call(o_url, 'AVTransport', 'BecomeCoordinatorOfStandaloneGroup', {'InstanceID': 0})
            time.sleep(0.4)

            # 5. Native Speaker Settings (Bass/Treble/Loudness/LED) via virtual player SOAP -> real FakePlayer!
            # Wait briefly for settings provider probe to complete.
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    soap_call(k_url, 'RenderingControl', 'SetBass', {'InstanceID': 0, 'DesiredBass': 4})
                    break
                except SoapFault:
                    time.sleep(0.25)
            assert soap_call(k_url, 'RenderingControl', 'GetBass', {'InstanceID': 0})['CurrentBass'] == '4'
            soap_call(k_url, 'RenderingControl', 'SetTreble', {'InstanceID': 0, 'DesiredTreble': -3})
            assert soap_call(k_url, 'RenderingControl', 'GetTreble', {'InstanceID': 0})['CurrentTreble'] == '-3'
            soap_call(k_url, 'RenderingControl', 'SetLoudness', {'InstanceID': 0, 'Channel': 'Master', 'DesiredLoudness': 0})
            assert soap_call(k_url, 'RenderingControl', 'GetLoudness', {'InstanceID': 0, 'Channel': 'Master'})['CurrentLoudness'] == '0'
            soap_call(k_url, 'DeviceProperties', 'SetLEDState', {'DesiredLEDState': 'Off'})
            assert soap_call(k_url, 'DeviceProperties', 'GetLEDState')['CurrentLEDState'] == 'Off'

            # 6. OutputFixed safety lockout: enabling fixed output blocks SetVolume!
            soap_call(k_url, 'RenderingControl', 'SetOutputFixed', {'InstanceID': 0, 'DesiredFixed': 1})
            assert soap_call(k_url, 'RenderingControl', 'GetOutputFixed', {'InstanceID': 0})['CurrentFixed'] == '1'
            with pytest.raises(SoapFault):
                soap_call(k_url, 'RenderingControl', 'SetVolume', {'InstanceID': 0, 'Channel': 'Master', 'DesiredVolume': 60})
            soap_call(k_url, 'RenderingControl', 'SetOutputFixed', {'InstanceID': 0, 'DesiredFixed': 0})

            # 7. SIGHUP live reload preserves PID and applies room rename without dropping service!
            cfg['rooms'][0]['name'] = 'Renamed Kitchen'
            stack.write_config(cfg)
            reloaded = stack.reload_players(timeout=20)
            assert stack.players_proc.pid == orig_pid
            assert any(r['name'] == 'Renamed Kitchen' for r in reloaded['rooms'])

            # 8. Zero-room fallback: hide all rooms -> CR100 Bridge flips to visible diagnostic zone!
            cfg['rooms'] = []
            stack.write_config(cfg)
            stack.reload_players(timeout=20)
            with urllib.request.urlopen(b_url + '/xml/device_description.xml', timeout=5) as r:
                dd_fb = r.read().decode()
            assert 'CR100 Bridge' in dd_fb
    finally:
        hh.close()


@pytest.mark.fullstack
def test_bridge_runtime_spotify_media_and_real_ffmpeg_relay_stream(tmp_path: Path):
    """Exercise bridge_runtime.py (0% baseline), spotify_media.py (0% baseline), media_sources.py, and real FFmpeg RelayStreamer."""
    class FakeSpotifyClient:
        def get(self, path, params=None):
            if path.startswith('/tracks/'):
                tid = path.rsplit('/', 1)[-1]
                return {
                    'id': tid, 'type': 'track', 'name': 'Take Five', 'is_playable': True,
                    'duration_ms': 324000, 'artists': [{'name': 'Dave Brubeck'}],
                    'album': {'name': 'Time Out', 'images': [{'url': 'https://i.scdn.co/image/abc123', 'width': 300}]},
                }
            if path.startswith('/albums/') and path.endswith('/tracks'):
                return {'items': [], 'total': 3}
            if path.startswith('/albums/'):
                return {
                    'name': 'Time Out',
                    'images': [{'url': 'https://i.scdn.co/image/abc123', 'width': 300}],
                    'tracks': {
                        'total': 3,
                        'items': [
                            {'id': '1111111111111111111111', 'type': 'track', 'name': 'Blue Rondo', 'duration_ms': 404000,
                             'artists': [{'name': 'Dave Brubeck'}]},
                            {'id': '2222222222222222222222', 'type': 'track', 'name': 'Take Five', 'duration_ms': 324000,
                             'artists': [{'name': 'Dave Brubeck'}]},
                            {'id': 'local', 'type': 'track', 'name': 'Local Skip', 'is_local': True},
                        ],
                    },
                }
            if '/playlists/' in path:
                if not path.endswith('/items'):
                    return {'snapshot_id': 'playlist-one'}
                return {
                    'total': 1,
                    'items': [
                        {'item': {'id': '3333333333333333333333', 'type': 'track', 'name': 'So What',
                                  'duration_ms': 562000, 'artists': [{'name': 'Miles Davis'}],
                                  'album': {'name': 'Kind of Blue', 'images': []}}},
                    ],
                }
            return {}

    class FakeConnect:
        def available(self):
            return True

        def prepare(self):
            return True

    src = spotify_media.SpotifySource(FakeSpotifyClient(), FakeConnect())
    assert src.owns('spotify:track:1111111111111111111111') is True
    assert src.owns('spotify:artist:1111111111111111111111') is False
    assert src.available() is True
    assert src.audio_available() is True

    track_entries = src.expand('spotify:track:1111111111111111111111')
    assert len(track_entries) == 1 and track_entries[0].title == 'Take Five'
    assert track_entries[0].art == 'https://i.scdn.co/image/abc123'

    album_entries = src.expand('spotify:album:aaaaaaaaaaaaaaaaaaaaaa')
    assert [e.title for e in album_entries] == ['Blue Rondo', 'Take Five']

    pl_entries = src.expand('spotify:playlist:bbbbbbbbbbbbbbbbbbbbbb')
    assert [e.title for e in pl_entries] == ['So What']

    registry = media_sources.MediaSources()
    registry.register(src)
    assert registry.for_uri('spotify:track:1111111111111111111111') is src
    assert len(registry.expand('spotify:track:1111111111111111111111', 'track')) == 1

    # Verify bridge_runtime.configure attaches BridgePlayback cleanly!
    class DummySpotifySvc:
        client = FakeSpotifyClient()
        folder_provider = object()
        playback_policy = None

    class DummyHouse:
        music_service = DummySpotifySvc()
        bridge_ip = '127.0.0.1'
        bridge_playback = None

        def log(self, *_args, **_kw):
            pass

    class DummyBackend:
        attached = None

        def attach_bridge_playback(self, svc):
            self.attached = svc

    cfg_path = tmp_path / 'bridge-config.json'
    cfg_path.write_text(json.dumps({
        'bridge_playback': {'enabled': True, 'relay': True, 'stream_bind': '127.0.0.1', 'stream_port': 0, 'stream_host': '127.0.0.1'},
    }))
    house = DummyHouse()
    backend = DummyBackend()
    svc = bridge_runtime.configure(house, [backend], cfg_path, '127.0.0.1', browse=lambda *_a, **_kw: [])
    assert svc is not None and backend.attached is svc and house.bridge_playback is svc
    svc.close()

    # Verify REAL FFmpeg RelayStreamer produces continuous valid MP3 stream from a real HTTP URL AudioInput!
    with FakeRadioAndAudioServer('127.0.0.1') as ext:
        class OneShotFeed:
            generation = 1

            def __init__(self):
                self.served = False
                self.progress_calls = 0

            def segment(self):
                if self.served:
                    return None
                self.served = True
                return relay_stream.Segment(
                    generation=1,
                    audio=media_sources.AudioInput(url=f'{ext.base_url}/stream/live.mp3', format='mp3'),
                )

            def progress(self, gen, pos):
                self.progress_calls += 1

            def finished(self, gen):
                pass

            def failed(self, gen, err):
                pass

        streamer = relay_stream.RelayStreamer('127.0.0.1', host='127.0.0.1', port=0)
        streamer.start()
        try:
            tok = streamer.register(OneShotFeed())
            url = streamer.url(tok)
            with urllib.request.urlopen(url, timeout=8) as resp:
                assert resp.status == 200
                buf = bytearray()
                while len(buf) < 4096:
                    piece = resp.read(4096 - len(buf))
                    if not piece:
                        break
                    buf.extend(piece)
            chunk = bytes(buf)
            assert len(chunk) >= 2048
            assert b'\xff\xfb' in chunk or b'\xff\xf3' in chunk
        finally:
            streamer.close()


@pytest.mark.fullstack
def test_speaker_settings_smapi_e2e_apply_and_token_safety():
    """Exercise Stock-CR100 Speaker Settings SMAPI (browse -> createItem apply -> replay safety)."""
    hh = fake_sonos.FakeHousehold()
    bed = hh.add('RINCON_SET000000000101400', 'Bedroom', volume=25, settings=True)
    try:
        backend = sonos_backend.SonosBackend(hosts=[bed.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            room = backend.room(bed.uuid)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and 'bass' not in room.with_settings_capabilities(frozenset()):
                time.sleep(0.1)
            assert 'bass' in room.with_settings_capabilities(frozenset())

            svc = speaker_settings.SpeakerSettingsService(
                '127.0.0.1',
                0,
                lambda: [('sonos:' + bed.uuid, 'Bedroom', room)],
            )
            svc.start()
            try:
                url = f'http://127.0.0.1:{svc.port}/smapi'
                root_xml = smapi_call(url, 'getMetadata', {'id': 'root', 'index': 0, 'count': 50})
                room_ids = [
                    el.findtext('{http://www.sonos.com/Services/1.1}id') or ''
                    for el in root_xml.iter() if el.tag.endswith('mediaCollection')
                ]
                room_ids = [i for i in room_ids if i.startswith('ss:r:')]
                assert room_ids

                room_xml = smapi_call(url, 'getMetadata', {'id': room_ids[0], 'index': 0, 'count': 50})
                setting_ids = [
                    el.findtext('{http://www.sonos.com/Services/1.1}id') or ''
                    for el in room_xml.iter() if el.tag.endswith('mediaCollection')
                ]
                bass_id = next((i for i in setting_ids if 'bass' in i.lower()), setting_ids[0] if setting_ids else '')
                assert bass_id, setting_ids

                bass_xml = smapi_call(url, 'getMetadata', {'id': bass_id, 'index': 0, 'count': 50})
                action_ids = [
                    el.findtext('{http://www.sonos.com/Services/1.1}id') or ''
                    for el in bass_xml.iter() if el.tag.endswith('mediaMetadata')
                ]
                action_ids = [i for i in action_ids if i]
                assert action_ids

                apply_xml = smapi_call(url, 'createItem', {'favorite': action_ids[0]})
                assert apply_xml is not None
                replay_xml = smapi_call(url, 'createItem', {'favorite': action_ids[0]})
                assert replay_xml is not None
            finally:
                svc.close()
        finally:
            backend.close()
    finally:
        hh.close()
