"""Offline unit and integration tests for AirPlay 2 casting (Sonos S1 & Home Assistant)."""
from __future__ import annotations

import base64
import http.client
import io
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from PIL import Image

import backends
import bridge_config
import cast_airplay
import cast_playback
import cast_stream
import fake_ha
import fake_sonos
import ha_backend
import ha_client
import sonos_backend
import webui
import zoneplayers


def _make_png(color=(180, 40, 60), size=(320, 240)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


def _shairport_item(kind, code, payload=b''):
    kind_hex = kind.encode('latin1').hex()
    code_hex = code.encode('latin1').hex()
    if payload:
        b64 = base64.b64encode(payload).decode('ascii')
        data = f'<data encoding="base64">{b64}</data>'
    else:
        data = ''
    return f'<item><type>{kind_hex}</type><code>{code_hex}</code><length>{len(payload)}</length>{data}</item>'.encode('ascii')


class CastStreamTests(unittest.TestCase):
    def test_wav_header_is_44_byte_unbounded_stereo_44100(self):
        hdr = cast_stream.wav_header()
        self.assertEqual(len(hdr), 44)
        riff, riff_sz, wave, fmt, fmt_sz, audio_fmt, ch, rate, byte_rate, align, bits, data, data_sz = struct.unpack(
            '<4sI4s4sIHHIIHH4sI', hdr)
        self.assertEqual((riff, wave, fmt, data), (b'RIFF', b'WAVE', b'fmt ', b'data'))
        self.assertEqual((fmt_sz, audio_fmt, ch, rate, byte_rate, align, bits),
                         (16, 1, 2, 44100, 176400, 4, 16))
        self.assertEqual((riff_sz, data_sz), (0x7FFFFFF0 + 36, 0x7FFFFFF0))

    def test_pcm_feed_alignment_overflow_and_flush(self):
        feed = cast_stream.PcmFeed(max_buffer_bytes=1024)
        # Write mis-aligned byte chunks (1 + 2 + 5 = 8 bytes = 2 stereo frames)
        feed.write(b'\x01')
        self.assertIsNone(feed.read(timeout=0.01))
        feed.write(b'\x02\x03')
        self.assertIsNone(feed.read(timeout=0.01))
        feed.write(b'\x04\x05\x06\x07\x08')
        self.assertEqual(feed.read(timeout=0.1), b'\x01\x02\x03\x04\x05\x06\x07\x08')

        # Overflow drops oldest frames so latency stays bounded
        feed.write(b'A' * 1024)
        feed.write(b'B' * 1024)
        self.assertGreater(feed.dropped_bytes, 0)
        got = feed.read(max_bytes=2048, timeout=0.1)
        self.assertEqual(got, b'B' * 1024)

        # Flush drops queued audio immediately and bumps generation
        gen_before = feed.generation
        feed.write(b'C' * 512)
        feed.flush()
        self.assertGreater(feed.generation, gen_before)
        self.assertIsNone(feed.read(timeout=0.01))

        # Close returns EOF (b'')
        feed.close()
        self.assertEqual(feed.read(timeout=0.1), b'')

    def test_http_wav_stream_and_art_serving(self):
        streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
        self.addCleanup(streamer.close)
        feed = cast_stream.PcmFeed()
        token = streamer.register(feed)
        url = streamer.url(token, fmt='wav')
        self.assertTrue(url.endswith('.wav'))

        # HEAD returns audio/x-wav
        conn = http.client.HTTPConnection('127.0.0.1', streamer.port, timeout=3)
        conn.request('HEAD', f'/cast/{token}.wav')
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader('Content-Type'), 'audio/x-wav')
        conn.close()

        # GET streams 44-byte WAV header + live PCM bytes pushed after connect + clean EOF
        sample_pcm = b'\x10\x00\x20\x00' * 100
        conn = http.client.HTTPConnection('127.0.0.1', streamer.port, timeout=3)
        self.addCleanup(conn.close)
        conn.request('GET', f'/cast/{token}.wav')
        with conn.getresponse() as resp:
            self.assertEqual(resp.status, 200)
            # The server subscribes at the live edge before sending the header.
            # Keep the feed open until the entire sample has actually arrived.
            self.assertEqual(resp.read(44), cast_stream.wav_header())
            feed.write(sample_pcm)
            audio = bytearray()
            deadline = time.monotonic() + 3
            while sample_pcm not in audio and time.monotonic() < deadline:
                chunk = resp.read1(16384)
                if not chunk:
                    break
                audio.extend(chunk)
            streamer.unregister(token)
            audio.extend(resp.read())
        conn.close()
        before, sample, after = audio.partition(sample_pcm)
        self.assertEqual(sample, sample_pcm)
        for silence in (before, after):
            self.assertEqual(len(silence) % cast_stream.FRAME_BYTES, 0)
            self.assertFalse(any(silence))

        # Cover art JPEG serving
        art_url = streamer.put_art('abc123', b'\xff\xd8\xff\xd9')
        self.assertTrue(art_url.endswith('/cast/art/abc123.jpg'))
        conn = http.client.HTTPConnection('127.0.0.1', streamer.port, timeout=3)
        conn.request('GET', '/cast/art/abc123.jpg')
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader('Content-Type'), 'image/jpeg')
        self.assertEqual(resp.read(), b'\xff\xd8\xff\xd9')
        conn.close()

    def test_concurrent_sonos_probe_and_playback_readers_do_not_interfere(self):
        feed = cast_stream.PcmFeed(max_buffer_bytes=32768)
        r1 = feed.subscribe(replay_bytes=0)
        r2 = feed.subscribe(replay_bytes=0)
        chunk = b'\x11\x22\x33\x44' * 64
        feed.write(chunk)
        # Both overlapping readers receive identical frames without stealing from each other
        self.assertEqual(r1.read(timeout=0.1), chunk)
        self.assertEqual(r2.read(timeout=0.1), chunk)
        # Closing/stopping one reader does not affect the other
        chunk2 = b'\x55\x66\x77\x88' * 64
        feed.write(chunk2)
        self.assertEqual(r1.read(timeout=0.1), chunk2)
        feed.close()
        self.assertEqual(r1.read(timeout=0.1), b'')


class AirPlayParserAndManagerTests(unittest.TestCase):
    def test_volume_mapping_and_cap(self):
        self.assertEqual(cast_airplay.airplay_db_to_percent(-144.0), (0, True))
        self.assertEqual(cast_airplay.airplay_db_to_percent(-30.0), (0, False))
        self.assertEqual(cast_airplay.airplay_db_to_percent(-15.0), (50, False))
        self.assertEqual(cast_airplay.airplay_db_to_percent(0.0), (100, False))
        self.assertEqual(cast_airplay.airplay_db_to_percent(0.0, max_volume=60), (60, False))
        self.assertEqual(cast_airplay.percent_to_airplay_db(0, muted=True), -144.0)
        self.assertEqual(cast_airplay.percent_to_airplay_db(50), -15.0)
        self.assertEqual(cast_airplay.percent_to_airplay_db(60, max_volume=60), 0.0)

    def test_metadata_parser_handles_bundles_art_progress_wrap_and_split_chunks(self):
        events = []
        parser = cast_airplay.ShairportMetadataParser(lambda k, p: events.append((k, p)))
        png = _make_png()
        stream = b''.join([
            _shairport_item('ssnc', 'conn', b'192.168.1.55'),
            _shairport_item('ssnc', 'abeg'),
            _shairport_item('ssnc', 'pbeg'),
            _shairport_item('ssnc', 'snam', b"Daniel's iPhone"),
            _shairport_item('ssnc', 'mdst'),
            _shairport_item('core', 'minm', b'Blue in Green'),
            _shairport_item('core', 'asar', b'Miles Davis'),
            _shairport_item('core', 'asal', b'Kind of Blue'),
            _shairport_item('ssnc', 'mden'),
            _shairport_item('ssnc', 'PICT', png),
            # 32-bit RTP wraparound: start near 2^32, 10s elapsed, 200s total
            _shairport_item('ssnc', 'prgr', f'{(1 << 32) - 44100}/{44100 * 9}/{44100 * 199}'.encode()),
            _shairport_item('ssnc', 'pvol', b'-15.00,-15.00,-30.00,0.00'),
            _shairport_item('ssnc', 'pfls'),
            _shairport_item('ssnc', 'paus'),
            _shairport_item('ssnc', 'prsm'),
            _shairport_item('ssnc', 'pend'),
            _shairport_item('ssnc', 'aend'),
            _shairport_item('ssnc', 'disc', b'192.168.1.55'),
        ])
        # Feed in tiny 19-byte chunks to exercise incremental framing
        for i in range(0, len(stream), 19):
            parser.feed(stream[i:i + 19])

        kinds = [k for k, _ in events]
        self.assertEqual(kinds, ['client_connect', 'active_start', 'play_start', 'client', 'metadata', 'artwork',
                                 'progress', 'volume', 'flush', 'pause', 'resume', 'play_end', 'active_end',
                                 'session_end'])
        by_kind = {k: p for k, p in events}
        self.assertEqual(by_kind['client_connect']['ip'], '192.168.1.55')
        self.assertEqual(by_kind['client']['name'], "Daniel's iPhone")
        self.assertEqual(by_kind['metadata'], {
            'title': 'Blue in Green', 'artist': 'Miles Davis', 'album': 'Kind of Blue',
        })
        self.assertEqual(by_kind['artwork']['data'], png)
        self.assertAlmostEqual(by_kind['progress']['position'], 10.0, places=2)
        self.assertAlmostEqual(by_kind['progress']['duration'], 200.0, places=2)
        self.assertEqual(by_kind['volume']['percent'], 50)
        self.assertFalse(by_kind['volume']['muted'])
        self.assertEqual(by_kind['session_end']['ip'], '192.168.1.55')

    def test_probe_detects_airplay2_vs_airplay1(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / 'shairport-sync'
            fake_bin.write_text('#!/bin/sh\nexit 0\n')
            fake_bin.chmod(0o755)
            ap2 = cast_airplay.probe_airplay2(
                str(fake_bin),
                run=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, '4.3.7-AirPlay2-OpenSSL-Avahi-ALSA-stdout-pipe-soxr-metadata-dbus', ''),
                check_services=False,
            )
            self.assertTrue(ap2['available'])
            self.assertTrue(ap2['airplay2'])
            self.assertTrue(ap2['dbus'])

            ap1 = cast_airplay.probe_airplay2(
                str(fake_bin),
                run=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, '4.3.7-OpenSSL-Avahi-ALSA-stdout-metadata-dbus', ''),
                check_services=False,
            )
            self.assertFalse(ap1['available'])
            self.assertFalse(ap1['airplay2'])
            self.assertIn('AirPlay 2', ap1['reason'])

    def test_instance_config_isolation_and_dbus_remote(self):
        dbus_calls = []

        def fake_dbus(cmd, **kw):
            dbus_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with tempfile.TemporaryDirectory() as tmp:
            inst = cast_airplay.AirPlayInstance(
                'sonos:RINCON_AAA', 'RINCON_02690000000101400', 'Living Room', slot=3,
                run_dir=tmp, callbacks={}, binary='/usr/local/bin/shairport-sync',
                interface='eth0', dbus_bus='system', dbus_runner=fake_dbus)
            cfg = inst.render_config()
            self.assertIn('name = "Living Room";', cfg)
            self.assertIn('port = 7003;', cfg)
            self.assertIn('udp_port_base = 6031;', cfg)
            self.assertIn('airplay_device_id_offset = 4;', cfg)
            self.assertIn('output_backend = "stdout";', cfg)
            self.assertIn('ignore_volume_control = "yes";', cfg)
            self.assertIn('audio_backend_buffer_desired_length_in_seconds = 0.15;', cfg)
            self.assertIn('session_timeout = 120;', cfg)
            self.assertIn('stdout = {', cfg)
            self.assertIn('output_rate = 44100;', cfg)
            self.assertIn('output_format = "S16_LE";', cfg)
            self.assertIn('output_channels = 2;', cfg)
            self.assertIn('dbus_nametag = "cr100_s3";', cfg)
            self.assertIn('interface = "eth0";', cfg)

            self.assertTrue(inst.remote_command('next'))
            self.assertTrue(inst.set_airplay_volume(-12.5))
            self.assertTrue(inst.drop_session())
            self.assertEqual(len(dbus_calls), 3)
            self.assertIn('--dest=org.gnome.ShairportSync.cr100_s3', dbus_calls[0])
            self.assertIn('org.gnome.ShairportSync.RemoteControl.Next', dbus_calls[0])
            self.assertIn('double:-12.50', dbus_calls[1])
            self.assertIn('org.gnome.ShairportSync.DropSession', dbus_calls[2])


class _FakeAirPlayManager:
    def __init__(self):
        self.commands = []
        self.volumes = []
        self.dropped = []
        self.synced = []

    def probe(self, refresh=False):
        return {'available': True, 'airplay2': True, 'dbus': True, 'version': '4.3.7-AirPlay2-stdout-metadata-dbus'}

    def sync_rooms(self, specs):
        self.synced = list(specs)
        return self.probe()

    def remote_command(self, room_key, action):
        self.commands.append((room_key, action))
        return True

    def set_volume_db(self, room_key, db):
        self.volumes.append((room_key, db))
        return True

    def drop_session(self, room_key):
        self.dropped.append(room_key)
        return True

    def status(self):
        return {
            'probe': self.probe(),
            'devices': [{'room_key': s['room_key'], 'name': s['name'], 'port': 7000 + s['slot'], 'running': True}
                        for s in self.synced],
        }

    def close(self):
        pass


def _wait_until(predicate, timeout=4.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class CastPlaybackSonosIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
        zoneplayers.configure_profile(self.zp)
        self.fake = fake_sonos.FakeHousehold()
        self.living_fake = self.fake.add('RINCON_000E5800000101400', 'Living Room')
        self.kitchen_fake = self.fake.add('RINCON_000E5800000201400', 'Kitchen')
        self.addCleanup(self.fake.close)
        # Group Kitchen under Living Room (coordinator)
        self.fake.coordinator['RINCON_000E5800000201400'] = 'RINCON_000E5800000101400'
        # Put an existing track in Living Room's Sonos queue so we verify AirPlay preserves Q:0
        self.living_fake.queue.append((
            'http://example.invalid/existing.mp3',
            backends.didl('Queued Song', 'Artist Q', 'Album Q', '', 180, uri='http://example.invalid/existing.mp3'),
        ))
        self.backend = sonos_backend.SonosBackend(
            [self.living_fake.base], log=lambda *a: None)
        self.backend.start()
        self.addCleanup(self.backend.close)
        self.assertTrue(self.backend.ready.wait(5))
        self.assertTrue(_wait_until(
            lambda: all(s.available is True for s in self.backend.speakers.values())))

        self.house = zoneplayers.Household(
            self.zp, 'Sonos_AIRPLAYTEST',
            ['Living Room', 'Kitchen'], ['127.0.0.1', '127.0.0.1'],
            port=0, log=lambda *a: None, backends=[self.backend],
            refs=[('sonos', 'RINCON_000E5800000101400'), ('sonos', 'RINCON_000E5800000201400')],
            slots=[0, 1], listen_ip='127.0.0.1',
        )
        self.streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
        self.mgr = _FakeAirPlayManager()
        self.cast = cast_playback.CastPlayback(
            self.house, self.streamer, self.mgr,
            default_format='wav', volume_sync=True, max_volume=80, log=lambda *a: None)
        self.house.cast_playback = self.cast
        self.house.start('127.0.0.1', ssdp=False)
        self.addCleanup(self.house.close)
        self.living = self.house.by_ref[('sonos', 'RINCON_000E5800000101400')]
        self.kitchen = self.house.by_ref[('sonos', 'RINCON_000E5800000201400')]

    def test_grouped_airplay_streams_wav_to_coordinator_and_overlays_cr100(self):
        # AirPlay connects to Kitchen (a group member) -> must play on Living Room coordinator!
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'session_start', {})
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'client', {'name': "Daniel's iPhone"})
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'metadata', {
            'title': 'So What', 'artist': 'Miles Davis', 'album': 'Kind of Blue',
        })
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'artwork', {'data': _make_png()})
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'progress', {'position': 12.0, 'duration': 562.0})
        self.cast.on_pcm('sonos:RINCON_000E5800000201400', b'\x01\x00\x02\x00' * 100)

        coord_speaker = self.living_fake
        self.assertTrue(_wait_until(
            lambda: '.wav' in coord_speaker.uri and coord_speaker.transport == 'PLAYING'
            and 'So What' in coord_speaker.uri_metadata
            and 'Miles Davis' in coord_speaker.uri_metadata
            and 'Kind of Blue' in coord_speaker.uri_metadata
            and '/cast/art/' in coord_speaker.uri_metadata
        ))
        # Sonos queue Q:0 must remain untouched!
        self.assertEqual(len(coord_speaker.queue), 1)
        self.assertIn('Queued Song', coord_speaker.queue[0][1])

        # CR100 reads queue-style AVTransportURI (so physical Previous & Next work),
        # track-level AirPlay URI, metadata, artwork, and transport actions (progress/seek omitted)
        mi, _ = self.living.state.action('AVTransport', 'GetMediaInfo', {'InstanceID': '0'})
        self.assertEqual(mi['CurrentURI'], f'x-rincon-queue:{self.living.config.udn}#0')
        pos, _ = self.living.state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
        self.assertTrue(pos['TrackURI'].startswith(cast_playback.CAST_URI_PREFIX))
        self.assertIn('So What', pos['TrackMetaData'])
        self.assertIn('Miles Davis', pos['TrackMetaData'])
        self.assertEqual(pos['TrackDuration'], 'NOT_IMPLEMENTED')
        self.assertEqual(pos['RelTime'], 'NOT_IMPLEMENTED')
        self.assertIn('/art/', pos['TrackMetaData'])
        act, _ = self.living.state.action('AVTransport', 'GetCurrentTransportActions', {'InstanceID': '0'})
        self.assertEqual(act['Actions'], 'Play,Stop,Pause,Next,Previous')
        self.assertNotIn('Seek', act['Actions'])

        # Artwork is actually served as a baseline JPEG on the virtual ZonePlayer's HTTP port!
        art_match = re.search(r'(/art/[0-9a-f]+\.jpg)', pos['TrackMetaData'])
        self.assertIsNotNone(art_match)
        conn = http.client.HTTPConnection('127.0.0.1', self.living.config.port, timeout=3)
        conn.request('GET', art_match.group(1))
        resp = conn.getresponse()
        jpeg = resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertTrue(jpeg.startswith(b'\xff\xd8'))

        # CR100 transport buttons forward to AirPlay D-Bus remote control
        self.living.state.action('AVTransport', 'Pause', {'InstanceID': '0'})
        self.assertTrue(_wait_until(lambda: ('sonos:RINCON_000E5800000201400', 'pause') in self.mgr.commands))
        ti, _ = self.living.state.action('AVTransport', 'GetTransportInfo', {'InstanceID': '0'})
        self.assertEqual(ti['CurrentTransportState'], 'PAUSED_PLAYBACK')

        self.living.state.action('AVTransport', 'Play', {'InstanceID': '0', 'Speed': '1'})
        self.assertTrue(_wait_until(lambda: ('sonos:RINCON_000E5800000201400', 'play') in self.mgr.commands))

        self.living.state.action('AVTransport', 'Next', {'InstanceID': '0'})
        self.assertTrue(_wait_until(lambda: ('sonos:RINCON_000E5800000201400', 'next') in self.mgr.commands))

        # Seek(REL_TIME) fails cleanly with UPnP 501; Seek(TRACK_NR) hands back to Sonos Q:0
        with self.assertRaises(self.zp.UPnPError):
            self.living.state.action('AVTransport', 'Seek', {'InstanceID': '0', 'Unit': 'REL_TIME', 'Target': '0:01:00'})

        # AirPlay volume sync respects max_volume=80 cap
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'volume', {'airplay_db': 0.0})
        self.assertTrue(_wait_until(lambda: coord_speaker.volume == 80))

        # CR100/speaker volume change syncs back to AirPlay sender (after echo window)
        sess = self.cast.session(self.living.config.udn)
        sess.last_airplay_vol = (80, False, time.monotonic() - cast_playback.VOLUME_ECHO_WINDOW - 1.0)
        self.house.group_action(self.living.config.udn, 'SetGroupVolume', {'DesiredVolume': '40'})
        self.assertTrue(_wait_until(lambda: self.living_fake.volume == 40 and self.kitchen_fake.volume == 40))
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))
        self.assertTrue(_wait_until(lambda: any(
            room == 'sonos:RINCON_000E5800000201400' and abs(db - (-15.0)) < 0.5
            for room, db in self.mgr.volumes
        )))

        # Selecting a Sonos Q:0 track cleanly ends AirPlay and drops the iPhone session
        self.living.state.action('AVTransport', 'Seek', {'InstanceID': '0', 'Unit': 'TRACK_NR', 'Target': '1'})
        self.assertIsNone(self.cast.session(self.living.config.udn))
        self.assertTrue(_wait_until(lambda: 'sonos:RINCON_000E5800000201400' in self.mgr.dropped))
        # Trailing in-flight PCM bytes after teardown must never resurrect the session
        self.cast.on_pcm('sonos:RINCON_000E5800000201400', b'\x01\x02\x03\x04' * 50)
        self.assertIsNone(self.cast.session(self.living.config.udn))

    def test_external_takeover_drops_airplay_session(self):
        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_start', {})
        coord_speaker = self.living_fake
        self.assertTrue(_wait_until(lambda: coord_speaker.uri.endswith('.wav')))
        sess = self.cast.session(self.living.config.udn)
        self.assertIsNotNone(sess)
        # Simulate external takeover (e.g., Sonos S1 app plays Spotify/Queue) past grace period
        sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
        coord_speaker.uri = 'x-rincon-queue:RINCON_000E5800000101400#0'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))
        self.cast._check_session(sess)
        self.assertIsNone(self.cast.session(self.living.config.udn))
        self.assertTrue(_wait_until(lambda: 'sonos:RINCON_000E5800000101400' in self.mgr.dropped))

    def test_stop_casting_restores_playing_sonos_queue_without_reverting_volume(self):
        # Put two tracks in Living Room's queue and play track 2 at 0:01:15 in SHUFFLE mode
        self.living_fake.queue.append((
            'http://example.invalid/track2.mp3',
            backends.didl('Second Song', 'Artist 2', 'Album 2', '', 240, uri='http://example.invalid/track2.mp3'),
        ))
        self.living_fake.uri = 'x-rincon-queue:RINCON_000E5800000101400#0'
        self.living_fake.track_number = 2
        self.living_fake.position = '0:01:15'
        self.living_fake.play_mode = 'SHUFFLE'
        self.living_fake.transport = 'PLAYING'
        self.living_fake.volume = 25
        self.kitchen_fake.volume = 25
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))
        self.backend.read(self.backend.speaker('RINCON_000E5800000201400'))

        # AirPlay takes over and raises volume to 64 (80% of max_volume=80 -> -6dB)
        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_start', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.uri.endswith('.wav') and self.living_fake.transport == 'PLAYING'))
        self.cast.on_event('sonos:RINCON_000E5800000101400', 'volume', {'airplay_db': -6.0})
        self.assertTrue(_wait_until(lambda: self.living_fake.volume == 64))

        # Stopping AirPlay restores queue URI, track 2, position 0:01:15, SHUFFLE, PLAYING — keeps volume 64
        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_end', {})
        self.assertTrue(_wait_until(
            lambda: self.living_fake.uri == 'x-rincon-queue:RINCON_000E5800000101400#0'
            and self.living_fake.transport == 'PLAYING'
            and self.living_fake.track_number == 2
            and self.living_fake.position == '0:01:15'
        ))
        self.assertEqual(self.living_fake.play_mode, 'SHUFFLE')
        self.assertEqual(self.living_fake.volume, 64)

    def test_stop_casting_restores_paused_sonos_queue_without_resuming(self):
        self.living_fake.queue.append((
            'http://example.invalid/track2.mp3',
            backends.didl('Paused Song', 'Artist P', 'Album P', '', 200, uri='http://example.invalid/track2.mp3'),
        ))
        self.living_fake.uri = 'x-rincon-queue:RINCON_000E5800000101400#0'
        self.living_fake.track_number = 2
        self.living_fake.position = '0:00:42'
        self.living_fake.transport = 'PAUSED_PLAYBACK'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))

        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_start', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.uri.endswith('.wav') and self.living_fake.transport == 'PLAYING'))

        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_end', {})
        self.assertTrue(_wait_until(
            lambda: self.living_fake.uri == 'x-rincon-queue:RINCON_000E5800000101400#0'
            and self.living_fake.track_number == 2
            and self.living_fake.position == '0:00:42'
        ))
        self.assertNotEqual(self.living_fake.transport, 'PLAYING')

    def test_second_airplay_inherits_original_sonos_state_for_restore(self):
        # Line-In was playing before AirPlay #1 started on Living Room
        self.living_fake.uri = 'x-rincon-stream:RINCON_000E5800000101400'
        self.living_fake.transport = 'PLAYING'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))

        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_start', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.uri.endswith('.wav')))
        first_url = self.living_fake.uri

        # AirPlay #2 interrupts on Kitchen (same group coordinator)
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'session_start', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.uri.endswith('.wav') and self.living_fake.uri != first_url))

        # When AirPlay #2 stops, Sonos restores original Line-In PLAYING (not AirPlay #1's dead URL)
        self.cast.on_event('sonos:RINCON_000E5800000201400', 'session_end', {})
        self.assertTrue(_wait_until(
            lambda: self.living_fake.uri == 'x-rincon-stream:RINCON_000E5800000101400'
            and self.living_fake.transport == 'PLAYING'
        ))

    def test_stop_casting_clears_uri_when_sonos_was_empty(self):
        self.living_fake.uri = ''
        self.living_fake.transport = 'STOPPED'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))

        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_start', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.uri.endswith('.wav') and self.living_fake.transport == 'PLAYING'))

        self.cast.on_event('sonos:RINCON_000E5800000101400', 'session_end', {})
        self.assertTrue(_wait_until(lambda: self.living_fake.transport == 'STOPPED' and self.living_fake.uri == ''))

    def test_sonos_app_metadata_updates_on_track_change_without_false_takeover(self):
        self.cast.metadata_sync_debounce = 0.05
        room_key = 'sonos:RINCON_000E5800000101400'
        self.cast.on_event(room_key, 'client_connect', {'ip': '192.168.1.40'})
        self.cast.on_event(room_key, 'play_start', {})
        self.cast.on_event(room_key, 'metadata', {
            'title': 'Track One', 'artist': 'Artist One', 'album': 'Album One', 'duration': 185.0,
        })
        self.cast.on_event(room_key, 'artwork', {'data': _make_png((20, 40, 200))})
        self.assertTrue(_wait_until(
            lambda: 'Track One' in self.living_fake.uri_metadata
            and 'Artist One' in self.living_fake.uri_metadata
            and '/cast/art/' in self.living_fake.uri_metadata
        ))
        first_art = re.search(r'(/cast/art/[0-9a-f]+\.jpg)', self.living_fake.uri_metadata).group(1)

        # Mid-session track change updates Sonos DIDL-Lite (title, artist, album, new art) via ?m=1
        self.cast.on_event(room_key, 'metadata', {
            'title': 'Track Two', 'artist': 'Artist Two', 'album': 'Album Two', 'duration': 242.0,
        })
        self.cast.on_event(room_key, 'artwork', {'data': _make_png((200, 180, 20))})
        self.assertTrue(_wait_until(
            lambda: 'Track Two' in self.living_fake.uri_metadata
            and 'Artist Two' in self.living_fake.uri_metadata
            and 'Album Two' in self.living_fake.uri_metadata
            and first_art not in self.living_fake.uri_metadata
        ))
        self.assertIn('?m=', self.living_fake.uri)

        # Syncing metadata with ?m=N must NOT trigger external takeover detection
        sess = self.cast.session(self.living.config.udn)
        self.assertIsNotNone(sess)
        sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))
        self.cast._check_session(sess)
        self.assertIsNotNone(self.cast.session(self.living.config.udn))
        self.assertNotIn(room_key, self.mgr.dropped)

        # Progress events do not populate a drifting CR100 progress bar
        self.cast.on_event(room_key, 'progress', {'position': 30.0, 'duration': 242.0})
        pos, _ = self.living.state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
        self.assertEqual(pos['TrackDuration'], 'NOT_IMPLEMENTED')
        self.assertEqual(pos['RelTime'], 'NOT_IMPLEMENTED')

    def test_airplay2_pause_keeps_session_on_cr100_and_resumes_until_disconnect(self):
        # Prior Sonos queue state that should ONLY be restored on actual disconnect (disc)
        self.living_fake.uri = 'x-rincon-queue:RINCON_000E5800000101400#0'
        self.living_fake.track_number = 1
        self.living_fake.position = '0:00:35'
        self.living_fake.transport = 'PLAYING'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))

        room_key = 'sonos:RINCON_000E5800000101400'
        self.cast.on_event(room_key, 'client_connect', {'ip': '192.168.1.50'})
        self.cast.on_event(room_key, 'play_start', {})
        self.cast.on_event(room_key, 'metadata', {'title': 'Freddie Freeloader', 'artist': 'Miles Davis', 'duration': 586.0})
        self.assertTrue(_wait_until(lambda: 'Freddie Freeloader' in self.living_fake.uri_metadata))

        # AirPlay 2 client pauses -> shairport-sync emits pfls + pend + later aend (NO disc!)
        self.cast.on_event(room_key, 'flush', {})
        self.cast.on_event(room_key, 'play_end', {})
        self.cast.on_event(room_key, 'active_end', {})
        time.sleep(0.1)

        # Session MUST stay alive on CR100 in PAUSED_PLAYBACK, and Sonos must NOT have restored yet
        sess = self.cast.session(self.living.config.udn)
        self.assertIsNotNone(sess)
        self.assertEqual(sess.state, 'PAUSED_PLAYBACK')
        ti, _ = self.living.state.action('AVTransport', 'GetTransportInfo', {'InstanceID': '0'})
        self.assertEqual(ti['CurrentTransportState'], 'PAUSED_PLAYBACK')
        pos, _ = self.living.state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
        self.assertIn('Freddie Freeloader', pos['TrackMetaData'])
        self.assertIn('/cast/', self.living_fake.uri)

        # Parking after prolonged pause stops the silent HTTP stream without destroying the session
        sess.paused_at -= cast_playback.PAUSE_PARK_SECONDS + 1.0
        self.cast._check_session(sess)
        self.assertIsNotNone(self.cast.session(self.living.config.udn))
        self.assertFalse(sess.speaker_playing)
        self.assertEqual(self.living_fake.transport, 'STOPPED')

        # Resuming from CR100 Play sends D-Bus Play and restarts Sonos stream
        self.living.state.action('AVTransport', 'Play', {'InstanceID': '0', 'Speed': '1'})
        self.assertTrue(_wait_until(lambda: (room_key, 'play') in self.mgr.commands))
        self.assertTrue(_wait_until(lambda: sess.speaker_playing and self.living_fake.transport == 'PLAYING'))

        # Pausing again and resuming from AirPlay client (new pbeg) also resumes cleanly
        self.cast.on_event(room_key, 'play_end', {})
        self.assertEqual(sess.state, 'PAUSED_PLAYBACK')
        self.cast.on_event(room_key, 'play_start', {})
        self.assertEqual(sess.state, 'PLAYING')

        # Stale disc from a different client IP must NOT terminate the active client
        self.cast.on_event(room_key, 'session_end', {'ip': '192.168.1.99'})
        self.assertIsNotNone(self.cast.session(self.living.config.udn))

        # Real AirPlay 2 disconnect (disc matching active IP) tears down and restores prior Sonos queue
        self.cast.on_event(room_key, 'session_end', {'ip': '192.168.1.50'})
        self.assertIsNone(self.cast.session(self.living.config.udn))
        self.assertTrue(_wait_until(
            lambda: self.living_fake.uri == 'x-rincon-queue:RINCON_000E5800000101400#0'
            and self.living_fake.transport == 'PLAYING'
            and self.living_fake.position == '0:00:35'
        ))

    def test_airplay1_without_conn_ends_and_restores_on_pend_plus_aend(self):
        self.living_fake.uri = 'x-rincon-queue:RINCON_000E5800000101400#0'
        self.living_fake.track_number = 1
        self.living_fake.position = '0:00:10'
        self.living_fake.transport = 'PAUSED_PLAYBACK'
        self.backend.read(self.backend.speaker('RINCON_000E5800000101400'))

        room_key = 'sonos:RINCON_000E5800000101400'
        self.cast.on_event(room_key, 'play_start', {})
        self.assertTrue(_wait_until(lambda: '/cast/' in self.living_fake.uri and self.living_fake.transport == 'PLAYING'))
        # pend alone pauses; subsequent aend (no conn ever received) restores prior state
        self.cast.on_event(room_key, 'play_end', {})
        self.assertIsNotNone(self.cast.session(self.living.config.udn))
        self.cast.on_event(room_key, 'active_end', {})
        self.assertIsNone(self.cast.session(self.living.config.udn))
        self.assertTrue(_wait_until(
            lambda: self.living_fake.uri == 'x-rincon-queue:RINCON_000E5800000101400#0'
            and self.living_fake.position == '0:00:10'
        ))


class CastPlaybackHomeAssistantTests(unittest.TestCase):
    def test_non_sonos_ha_speaker_wakes_and_plays_airplay_wav(self):
        zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
        zoneplayers.configure_profile(zp)
        ha = fake_ha.FakeHA([{
            'entity_id': 'media_player.bose',
            'state': 'off',
            'attributes': {
                'friendly_name': 'Bose Den',
                # PAUSE|SEEK|VOLUME_SET|VOLUME_MUTE|TURN_ON|TURN_OFF|PLAY_MEDIA|STOP|PLAY
                'supported_features': 1 | 2 | 4 | 8 | 128 | 256 | 512 | 4096 | 16384,
                'volume_level': 0.25,
                'is_volume_muted': False,
            },
        }])
        ha.platforms['media_player.bose'] = 'soundtouch'
        self.addCleanup(ha.close)
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *a: None)
        client.start()
        self.addCleanup(client.close)
        self.assertTrue(_wait_until(lambda: client.connected and 'media_player.bose' in client.states))
        backend = ha_backend.HABackend(client, log=lambda *a: None)
        self.addCleanup(backend.close)

        house = zoneplayers.Household(
            zp, 'Sonos_HAAIRPLAY', ['Bose Den'], ['127.0.0.1'],
            port=0, log=lambda *a: None, backends=[backend],
            refs=[('ha', 'media_player.bose')], slots=[0], listen_ip='127.0.0.1',
        )
        streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
        mgr = _FakeAirPlayManager()
        cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *a: None)
        house.cast_playback = cast
        house.start('127.0.0.1', ssdp=False)
        self.addCleanup(house.close)

        cast.on_event('media_player.bose', 'session_start', {})
        cast.on_event('media_player.bose', 'metadata', {'title': 'AirPlay on Bose', 'artist': 'Test Artist'})
        self.assertTrue(_wait_until(lambda: any(
            service == 'play_media' and entity == 'media_player.bose'
            and str(data.get('media_content_id', '')).endswith('.wav')
            for service, entity, data in ha.calls
        )))
        # Off HA speaker should have been woken via turn_on first
        self.assertTrue(any(service == 'turn_on' for service, _, _ in ha.calls))
        player = house.by_ref[('ha', 'media_player.bose')]
        pos, _ = player.state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
        self.assertIn('AirPlay on Bose', pos['TrackMetaData'])

        # Stopping AirPlay restores previous 'off' state via turn_off
        cast.on_event('media_player.bose', 'session_end', {})
        self.assertTrue(_wait_until(lambda: any(service == 'turn_off' for service, _, _ in ha.calls)))

    def _ha_stream(self, initial_state='playing', **attrs):
        zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
        zoneplayers.configure_profile(zp)
        ha = fake_ha.FakeHA([{
            'entity_id': 'media_player.bose',
            'state': initial_state,
            'attributes': {
                'friendly_name': 'Bose Den',
                'supported_features': 1 | 2 | 4 | 8 | 128 | 256 | 512 | 4096 | 16384,
                'media_content_id': 'http://example.invalid/jazz-radio.mp3',
                'media_content_type': 'music',
                'volume_level': 0.3,
                'is_volume_muted': False,
                **attrs,
            },
        }])
        ha.platforms['media_player.bose'] = 'soundtouch'
        self.addCleanup(ha.close)
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *a: None)
        client.start()
        self.addCleanup(client.close)
        self.assertTrue(_wait_until(lambda: client.connected and 'media_player.bose' in client.states))
        backend = ha_backend.HABackend(client, log=lambda *a: None)
        self.addCleanup(backend.close)

        house = zoneplayers.Household(
            zp, 'Sonos_HAAIRPLAY2', ['Bose Den'], ['127.0.0.1'],
            port=0, log=lambda *a: None, backends=[backend],
            refs=[('ha', 'media_player.bose')], slots=[0], listen_ip='127.0.0.1',
        )
        streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
        cast = cast_playback.CastPlayback(house, streamer, _FakeAirPlayManager(), default_format='wav', log=lambda *a: None)
        house.cast_playback = cast
        house.start('127.0.0.1', ssdp=False)
        self.addCleanup(house.close)
        return ha, cast, house.by_ref[('ha', 'media_player.bose')]

    def test_ha_speaker_restores_previous_playing_stream_on_session_end(self):
        ha, cast, _ = self._ha_stream()
        cast.on_event('media_player.bose', 'session_start', {})
        self.assertTrue(_wait_until(lambda: any(
            service == 'play_media' and str(data.get('media_content_id', '')).endswith('.wav')
            for service, _, data in ha.calls
        )))
        cast.on_event('media_player.bose', 'session_end', {})
        self.assertTrue(_wait_until(lambda: any(
            service == 'play_media' and data.get('media_content_id') == 'http://example.invalid/jazz-radio.mp3'
            for service, _, data in ha.calls
        )))

    def test_paused_ha_queue_row_resume_through_cr100(self):
        uri = 'media-source://podcasts/episode-4'
        ha, cast, player = self._ha_stream('paused', media_content_id=uri, media_content_type='podcast',
                                           media_position=74, media_duration=300, media_title='Episode Four')
        # FakeHA acknowledges a new queue row but still reports the earlier ID.
        cast.on_event('media_player.bose', 'play_start', {})
        session = cast.session(player.config.udn)
        self.assertTrue(_wait_until(lambda: session.speaker_playing))
        cast.on_event('media_player.bose', 'session_end', {})
        self.assertTrue(_wait_until(lambda: not cast._restoring))
        self.assertEqual([s for s, _, _ in ha.calls if s.startswith(('media_', 'play_'))],
                         ['play_media', 'media_stop'])
        state = player.state
        info, _ = state.action('AVTransport', 'GetTransportInfo', {'InstanceID': '0'})
        self.assertEqual(info['CurrentTransportState'], 'PAUSED_PLAYBACK')
        pos, _ = state.action('AVTransport', 'GetPositionInfo', {'InstanceID': '0'})
        self.assertEqual(pos['RelTime'], '0:01:14')
        self.assertIn('Episode Four', pos['TrackMetaData'])
        self.assertNotIn('/cast/', state.last_change())
        state.action('AVTransport', 'Play', {'InstanceID': '0', 'Speed': '1'})
        self.assertEqual([(s, d) for s, _, d in ha.calls[-2:]], [
            ('play_media', {'media_content_id': uri, 'media_content_type': 'podcast'}),
            ('media_seek', {'seek_position': 74}),
        ])

    def test_ha_sonos_room_sends_native_didl_metadata_and_restores_queue(self):
        from room_capabilities import RoomBinding
        zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
        zoneplayers.configure_profile(zp)
        fake = fake_sonos.FakeHousehold()
        speaker = fake.add('RINCON_000E5800000901400', 'Office')
        self.addCleanup(fake.close)
        speaker.queue.append((
            'http://example.invalid/office.mp3',
            backends.didl('Office Track', 'Office Artist', 'Office Album', '', 200, uri='http://example.invalid/office.mp3'),
        ))
        speaker.uri = 'x-rincon-queue:RINCON_000E5800000901400#0'
        speaker.track_number = 1
        speaker.position = '0:00:25'
        speaker.transport = 'PLAYING'

        ha = fake_ha.FakeHA([{
            'entity_id': 'media_player.office',
            'state': 'playing',
            'attributes': {
                'friendly_name': 'Office',
                'supported_features': 1 | 2 | 4 | 8 | 512 | 4096 | 16384,
                'volume_level': 0.35,
                'is_volume_muted': False,
            },
        }])
        ha.platforms['media_player.office'] = 'sonos'
        self.addCleanup(ha.close)
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *a: None)
        client.start()
        self.addCleanup(client.close)
        self.assertTrue(_wait_until(lambda: client.connected and 'media_player.office' in client.states))
        backend = ha_backend.HABackend(client, log=lambda *a: None)
        self.addCleanup(backend.close)
        backend.binding = lambda eid: RoomBinding(
            platform='sonos', native_id='RINCON_000E5800000901400', native_url=speaker.base)

        house = zoneplayers.Household(
            zp, 'Sonos_HASONOSAIRPLAY', ['Office'], ['127.0.0.1'],
            port=0, log=lambda *a: None, backends=[backend],
            refs=[('ha', 'media_player.office')], slots=[0], listen_ip='127.0.0.1',
        )
        streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
        cast = cast_playback.CastPlayback(house, streamer, _FakeAirPlayManager(), default_format='wav', log=lambda *a: None)
        cast.metadata_sync_debounce = 0.05
        house.cast_playback = cast
        house.start('127.0.0.1', ssdp=False)
        self.addCleanup(house.close)

        cast.on_event('media_player.office', 'client_connect', {'ip': '192.168.1.77'})
        cast.on_event('media_player.office', 'play_start', {})
        cast.on_event('media_player.office', 'metadata', {
            'title': 'All Blues', 'artist': 'Miles Davis', 'album': 'Kind of Blue', 'duration': 693.0,
        })
        cast.on_event('media_player.office', 'artwork', {'data': _make_png((10, 120, 220))})

        # Direct UPnP SetAVTransportURI sent to the Sonos speaker with full DIDL-Lite metadata + art
        self.assertTrue(_wait_until(
            lambda: '/cast/' in speaker.uri and speaker.transport == 'PLAYING'
            and 'All Blues' in speaker.uri_metadata
            and 'Miles Davis' in speaker.uri_metadata
            and '/cast/art/' in speaker.uri_metadata
        ))

        # Disconnect restores prior Sonos queue URI, track, position, and PLAYING state
        cast.on_event('media_player.office', 'session_end', {'ip': '192.168.1.77'})
        self.assertTrue(_wait_until(
            lambda: speaker.uri == 'x-rincon-queue:RINCON_000E5800000901400#0'
            and speaker.transport == 'PLAYING'
            and speaker.position == '0:00:25'
        ))


class ConfigWebUIAndInstallerTests(unittest.TestCase):
    def test_airplay_toggle_persists_across_reconcile_and_hide(self):
        cfg = {'backend': 'sonos', 'sonos': {'follow_network': True}, 'rooms': []}
        listing = {'sonos:RINCON_1': 'Living Room', 'sonos:RINCON_2': 'Kitchen'}
        bridge_config.apply_rooms(cfg, [
            {'key': 'sonos:RINCON_1', 'airplay': True},
            {'key': 'sonos:RINCON_2', 'airplay': False},
        ], None, 'sonos', listing, {})
        self.assertTrue(cfg['rooms'][0].get('airplay'))
        self.assertNotIn('airplay', cfg['rooms'][1])

        # Automatic network reconciliation preserves AirPlay toggle
        bridge_config.reconcile_sonos_rooms(cfg, listing)
        by_id = {r['id']: r for r in cfg['rooms']}
        self.assertTrue(by_id['RINCON_1'].get('airplay'))
        self.assertNotIn('airplay', by_id['RINCON_2'])

        # Hiding Living Room remembers its AirPlay preference; re-showing restores it
        bridge_config.apply_rooms(cfg, [{'key': 'sonos:RINCON_2'}], None, 'sonos', listing, {})
        self.assertEqual(cfg.get('room_airplay'), {'sonos:RINCON_1': True})
        bridge_config.apply_rooms(cfg, [
            {'key': 'sonos:RINCON_1'},
            {'key': 'sonos:RINCON_2'},
        ], None, 'sonos', listing, {})
        by_id = {r['id']: r for r in cfg['rooms']}
        self.assertTrue(by_id['RINCON_1'].get('airplay'))

        # Global AirPlay settings validation
        bridge_config.apply_airplay_settings(cfg, {'format': 'mp3', 'volume_sync': False, 'max_volume': 75})
        self.assertEqual(cfg['airplay'], {'format': 'mp3', 'volume_sync': False, 'max_volume': 75})
        with self.assertRaises(bridge_config.ConfigError):
            bridge_config.apply_airplay_settings(cfg, {'format': 'ogg'})
        with self.assertRaises(bridge_config.ConfigError):
            bridge_config.apply_airplay_settings(cfg, {'max_volume': 120})

    def test_webui_speakers_and_airplay_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / 'bridge-config.json'
            cfg_path.write_text(json.dumps({
                'backend': 'sonos',
                'sonos': {'hosts': []},
                'rooms': [{'backend': 'sonos', 'id': 'RINCON_1', 'slot': 0, 'last_known_name': 'Living Room', 'airplay': True}],
                'airplay': {'enabled': True, 'format': 'wav', 'volume_sync': True, 'max_volume': 90},
            }))
            state_path = Path(tmp) / 'bridge-state.json'
            data_store = webui.DataFile(Path(tmp) / 'webui.json')
            bridge = webui.Bridge(cfg_path, state_path, Path(tmp), Path(tmp) / 'players.pid',
                                  data_store, managed=False, log=lambda *a: None)
            bridge.sonos_household = lambda: {'connected': True, 'error': None, 'zones': [
                {'uuid': 'RINCON_1', 'name': 'Living Room', 'base': 'http://127.0.0.1:1400',
                 'state': 'idle', 'playing': None, 'group': []},
            ]}
            data = bridge.speakers()
            self.assertEqual(len(data['speakers']), 1)
            self.assertTrue(data['speakers'][0]['airplay'])
            self.assertEqual(data['airplay']['settings']['max_volume'], 90)

            # Save via PUT /api/speakers toggling airplay off and updating settings
            bridge.save_speakers({
                'rooms': [{'key': 'sonos:RINCON_1', 'name': '', 'icon': '', 'airplay': False}],
                'airplay_settings': {'format': 'mp3', 'volume_sync': False, 'max_volume': 70},
            })
            saved = json.loads(cfg_path.read_text())
            self.assertNotIn('airplay', saved['rooms'][0])
            self.assertEqual(saved['airplay']['format'], 'mp3')
            self.assertEqual(saved['airplay']['max_volume'], 70)
            self.assertFalse(saved['airplay']['volume_sync'])

    def test_install_airplay2_avahi_deny_interfaces_helper(self):
        script = (Path(__file__).resolve().parents[1] / 'scripts/install-airplay2.sh').read_text()
        match = re.search(r'AVAHI_CHANGED=\$\(python3 - "\$AVAHI_CONF" "\$DENIED_IFACES" <<\'PY\'\n(.*?)\nPY\n\)', script, re.S)
        self.assertIsNotNone(match, 'install-airplay2.sh must contain the Avahi deny-interfaces updater')
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / 'avahi-daemon.conf'
            conf.write_text('[server]\n#deny-interfaces=eth1\nuse-ipv4=yes\n[publish]\n')
            out = subprocess.check_output(
                [sys.executable, '-', str(conf), 'sonos0,wlan0,mon0'], input=match[1], text=True)
            self.assertEqual(out.strip(), '1')
            self.assertIn('deny-interfaces=sonos0,wlan0,mon0', conf.read_text())
            # Second run is idempotent
            out2 = subprocess.check_output(
                [sys.executable, '-', str(conf), 'sonos0,wlan0,mon0'], input=match[1], text=True)
            self.assertEqual(out2.strip(), '0')


if __name__ == '__main__':
    unittest.main()
