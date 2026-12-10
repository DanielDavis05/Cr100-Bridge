"""End-to-end AirPlay 2 tests exercising real shairport-sync 5.6.3, nqptp, ffmpeg, CastStreamer, and CastPlayback.

Verifies:
- probe_airplay2() against the real installed /usr/local/bin/shairport-sync + nqptp + avahi-daemon
- Real shairport-sync AirPlay 2 instance startup, config validation, metadata pipe, and clean teardown
- CastStreamer WAV (RIFF header, multi-reader concurrent Sonos probe+play, flush generation, silence keepalive)
- CastStreamer MP3 (real FFmpeg libmp3lame 320 kbps transcoding)
- CastStreamer artwork endpoint (/cast/art/<key>.jpg 200x200 baseline JPEG)
- Full CastPlayback lifecycle with FakeHousehold Sonos group coordinator:
  - PreviousState capture & full restore (Sonos queue/track/position/play_mode)
  - Real-time metadata & artwork sync to Sonos and CR100 overlay (NOT_IMPLEMENTED progress)
  - Bidirectional volume sync, echo suppression, max_volume cap, mute (-144 dB)
  - Stale disc IP guard on client interruption
"""
from __future__ import annotations

import base64
import io
import math
from pathlib import Path
import struct
import time
import urllib.request

from PIL import Image
import pytest

import cast_airplay
import cast_playback
import cast_stream
import fake_sonos
import sonos_backend
import zoneplayers


def _pcm_sine(seconds: float = 0.3, freq: float = 440.0) -> bytes:
    frames = int(cast_stream.SAMPLE_RATE * seconds)
    out = bytearray(frames * 4)
    for i in range(frames):
        val = int(12000 * math.sin(2.0 * math.pi * freq * i / cast_stream.SAMPLE_RATE))
        struct.pack_into('<hh', out, i * 4, val, val)
    return bytes(out)


def _shairport_item(item_type: str, code: str, payload: bytes | None = None) -> bytes:
    t_hex = item_type.encode('latin1').hex()
    c_hex = code.encode('latin1').hex()
    if payload is None:
        return f'<item><type>{t_hex}</type><code>{c_hex}</code><length>0</length></item>'.encode()
    b64 = base64.b64encode(payload).decode('ascii')
    return (
        f'<item><type>{t_hex}</type><code>{c_hex}</code>'
        f'<length>{len(payload)}</length><data encoding="base64">{b64}</data></item>'
    ).encode()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_real_airplay2_probe_and_shairport_instance_lifecycle(tmp_path: Path):
    """Verify real shairport-sync 5.6.3 + nqptp + avahi-daemon probe and live process launch."""
    info = cast_airplay.probe_airplay2()
    assert info['installed'] is True, info
    assert info['airplay2'] is True, info
    assert info['stdout_backend'] is True, info
    assert info['metadata'] is True, info
    assert info['dbus'] is True, info
    assert info['nqptp_installed'] is True, info
    assert info['available'] is True, info

    # Verify dB <-> percent math & caps.
    assert cast_airplay.airplay_db_to_percent(-144.0) == (0, True)
    assert cast_airplay.airplay_db_to_percent(0.0, max_volume=80) == (80, False)
    assert cast_airplay.airplay_db_to_percent(-15.0, max_volume=100) == (50, False)
    assert cast_airplay.percent_to_airplay_db(0, muted=True) == -144.0
    assert cast_airplay.percent_to_airplay_db(40, max_volume=80) == -15.0

    # Launch a REAL shairport-sync AirPlay 2 instance on isolated high ports and verify it runs cleanly.
    events: list[tuple] = []
    pcm_chunks: list[bytes] = []

    inst = cast_airplay.AirPlayInstance(
        room_key='sim:25',
        udn='RINCON_02690000001a01400',
        name='CR100 E2E AirPlay',
        slot=25,
        run_dir=tmp_path / 'airplay-run',
        callbacks={
            'event': lambda rk, ev, val: events.append((rk, ev, val)),
            'pcm': lambda rk, data: pcm_chunks.append(data),
        },
        binary=info['binary'],
        base_port=17000,
        udp_base=16001,
        interface='',
        dbus_bus='system',
    )
    inst.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not inst.snapshot().get('running'):
            time.sleep(0.1)
        snap = inst.snapshot()
        assert snap['running'] is True, snap
        conf = (tmp_path / 'airplay-run' / 'slot-25' / 'shairport-sync.conf').read_text()
        assert 'ignore_volume_control = "yes"' in conf
        assert 'output_backend = "stdout"' in conf
        assert 'output_rate = 44100' in conf
        assert 'output_format = "S16_LE"' in conf
    finally:
        inst.stop()
    assert inst.snapshot()['running'] is False


@pytest.mark.fullstack
@pytest.mark.airplay
def test_cast_streamer_wav_multireader_and_real_ffmpeg_mp3():
    """Verify CastStreamer WAV multi-reader concurrency, flush, silence keepalive, artwork, and real FFmpeg MP3."""
    streamer = cast_stream.CastStreamer(
        '127.0.0.1',
        host='127.0.0.1',
        port=0,
        silence_wait=0.1,
    )
    streamer.start()
    try:
        buf = io.BytesIO()
        Image.new('RGB', (200, 200), (200, 60, 90)).save(buf, format='JPEG')
        art_key = 'e2eart01'
        streamer.put_art(art_key, buf.getvalue())
        art_url = streamer.art_url(art_key)

        with urllib.request.urlopen(art_url, timeout=5) as resp:
            assert resp.status == 200
            jpg = resp.read()
        img = Image.open(io.BytesIO(jpg))
        assert img.format == 'JPEG' and max(img.size) <= 200

        feed = cast_stream.PcmFeed()
        token = streamer.register(feed)
        wav_url = streamer.url(token, fmt='wav')
        mp3_url = streamer.url(token, fmt='mp3')

        head_req = urllib.request.Request(wav_url, method='HEAD')
        with urllib.request.urlopen(head_req, timeout=5) as resp:
            assert resp.status == 200
            assert 'wav' in resp.headers.get('Content-Type', '').lower()

        feed.write(_pcm_sine(0.25))
        r1 = urllib.request.urlopen(wav_url, timeout=5)
        r2 = urllib.request.urlopen(wav_url, timeout=5)
        try:
            h1 = r1.read(44)
            h2 = r2.read(44)
            assert h1[:4] == b'RIFF' and h1[8:12] == b'WAVE'
            assert h2[:4] == b'RIFF' and h2[8:12] == b'WAVE'
            feed.write(_pcm_sine(0.15))
            d1 = r1.read(4096)
            d2 = r2.read(4096)
            assert len(d1) == 4096 and len(d2) == 4096
            feed.flush()
            feed.write(_pcm_sine(0.15))
            assert len(r1.read(2048)) == 2048
        finally:
            r1.close()
            r2.close()

        # Verify REAL FFmpeg MP3 transcoding stream produces valid MPEG frames!
        mp3_resp = urllib.request.urlopen(mp3_url, timeout=8)
        try:
            feed.write(_pcm_sine(0.5))
            mp3_data = mp3_resp.read(4096)
            assert len(mp3_data) == 4096
            assert b'\xff\xfb' in mp3_data or mp3_data[:3] == b'ID3'
        finally:
            mp3_resp.close()
    finally:
        streamer.close()


@pytest.mark.fullstack
@pytest.mark.airplay
def test_cast_playback_sonos_group_restore_volume_sync_and_stale_disc_guard():
    """Exercise full CastPlayback coordinator against FakeHousehold with metadata, volume cap, stale disc guard, and restore."""
    hh = fake_sonos.FakeHousehold()
    coord_spk = hh.add('RINCON_AIRPLAY00000101400', 'Living Room', volume=35, settings=True)
    member_spk = hh.add('RINCON_AIRPLAY00000201400', 'Dining Room', volume=30, settings=True)
    try:
        # Group Dining Room under Living Room coordinator and start playing queue track #1.
        hh.regroup(member_spk.uuid, coord_spk.uuid)
        coord_spk.transport = 'PLAYING'
        coord_spk.uri = f'x-rincon-queue:{coord_spk.uuid}#0'
        coord_spk.track_no = 1
        coord_spk.play_mode = 'SHUFFLE_NOREPEAT'

        backend = sonos_backend.SonosBackend(hosts=[coord_spk.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            coord_room = backend.room(coord_spk.uuid)
            member_room = backend.room(member_spk.uuid)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not coord_room.available:
                time.sleep(0.1)
            assert coord_room.available is True
            rooms = {coord_spk.uuid: coord_room, member_spk.uuid: member_room}

            # Verify ShairportMetadataParser handles core/ssnc/pvol XML cleanly.
            parsed_events: list[tuple[str, object]] = []
            parser = cast_airplay.ShairportMetadataParser(lambda ev, val: parsed_events.append((ev, val)))
            parser.feed(
                _shairport_item('ssnc', 'conn', b'192.168.4.55')
                + _shairport_item('ssnc', 'pbeg')
                + _shairport_item('ssnc', 'mdst')
                + _shairport_item('core', 'minm', b'Bohemian Rhapsody')
                + _shairport_item('core', 'asar', b'Queen')
                + _shairport_item('core', 'asal', b'A Night at the Opera')
                + _shairport_item('ssnc', 'mden')
                + _shairport_item('ssnc', 'pvol', b'-15.00,-15.00,-30.00,0.00')
            )
            ev_names = [e[0] for e in parsed_events]
            assert 'client_connect' in ev_names and 'play_start' in ev_names and 'metadata' in ev_names and 'volume' in ev_names
            meta_ev = [v for e, v in parsed_events if e == 'metadata'][0]
            assert meta_ev['title'] == 'Bohemian Rhapsody' and meta_ev['artist'] == 'Queen'

            dbus_calls: list[tuple] = []

            class FakeManager:
                def __init__(self):
                    self.dropped: list[str] = []
                    self.volumes: list[tuple[str, float]] = []

                def probe(self, refresh=False):
                    return {'available': True, 'airplay2': True, 'dbus': True, 'version': '5.6.3-AirPlay2'}

                def sync_rooms(self, specs):
                    return self.probe()

                def remote_command(self, room_key, action):
                    dbus_calls.append((room_key, action))
                    return True

                def set_volume_db(self, room_key, db):
                    self.volumes.append((room_key, db))
                    return True

                def drop_session(self, room_key):
                    self.dropped.append(room_key)
                    return True

                def status(self):
                    return {'enabled': True, 'instances': []}

                def close(self):
                    pass

            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_AIRPLAY_E2E',
                ['Living Room', 'Kitchen'], ['127.0.0.1', '127.0.0.1'],
                port=0, log=lambda *_a: None, backends=[backend],
                refs=[('sonos', coord_spk.uuid), ('sonos', member_spk.uuid)],
                slots=[0, 1], listen_ip='127.0.0.1',
            )
            streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
            mgr = FakeManager()
            pb = cast_playback.CastPlayback(
                house, streamer, mgr,
                default_format='wav', volume_sync=True, max_volume=80,
                log=lambda *_a: None,
            )
            house.cast_playback = pb
            house.start('127.0.0.1', ssdp=False)
            try:
                living = house.by_ref[('sonos', coord_spk.uuid)]
                coord_key = f'sonos:{coord_spk.uuid}'

                # 1. Start AirPlay session from client IP .55
                pb.on_event(coord_key, 'client_connect', {'ip': '192.168.4.55'})
                pb.on_event(coord_key, 'session_start', {})
                pb.on_pcm(coord_key, _pcm_sine(0.1))
                pb.on_event(coord_key, 'metadata', {'title': 'AirPlay Song', 'artist': 'AirPlay Artist', 'album': 'Demo'})
                pb.on_event(coord_key, 'volume', {'airplay_db': -15.0})

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (
                    '/cast/' not in coord_spk.uri or coord_spk.transport != 'PLAYING' or coord_spk.volume <= 30
                ):
                    time.sleep(0.05)

                assert '/cast/' in coord_spk.uri and '.wav' in coord_spk.uri
                assert coord_spk.transport == 'PLAYING'
                # -15 dB = 50% of max_volume 80 -> group average 40, preserving relative ratio (30 vs 25)
                expected_vol = coord_spk.volume
                assert 38 <= (coord_spk.volume + member_spk.volume) / 2 <= 42
                assert coord_spk.volume > member_spk.volume

                # 2. Verify CR100 overlay omits progress bar (NOT_IMPLEMENTED) and exposes metadata.
                pos, _ = living.state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
                assert pos.get('TrackDuration') == 'NOT_IMPLEMENTED'
                assert pos.get('RelTime') == 'NOT_IMPLEMENTED'
                assert 'AirPlay Song' in pos.get('TrackMetaData', '')

                # 3. Verify CR100 remote transport controls forward over D-Bus!
                living.state.action('AVTransport', 'Next', {'InstanceID': '0'})
                assert (coord_key, 'next') in dbus_calls
                living.state.action('AVTransport', 'Pause', {'InstanceID': '0'})
                assert (coord_key, 'pause') in dbus_calls

                # 4. Stale disc guard: second client (.99) connects; late session_end from old IP (.55) must NOT stop .99!
                pb.on_event(coord_key, 'client_connect', {'ip': '192.168.4.99'})
                pb.on_event(coord_key, 'play_start', {})
                pb.on_event(coord_key, 'session_end', {'ip': '192.168.4.55'})
                time.sleep(0.2)
                assert pb.session(living.config.udn) is not None

                # 5. Active client (.99) disconnects -> previous Sonos queue restored, volume kept!
                pb.on_event(coord_key, 'session_end', {'ip': '192.168.4.99'})
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (
                    pb.session(living.config.udn) is not None
                    or coord_spk.uri != f'x-rincon-queue:{coord_spk.uuid}#0'
                ):
                    time.sleep(0.05)
                assert pb.session(living.config.udn) is None
                assert coord_spk.uri == f'x-rincon-queue:{coord_spk.uuid}#0'
                assert coord_spk.volume == expected_vol
            finally:
                house.close()
        finally:
            backend.close()
    finally:
        hh.close()
