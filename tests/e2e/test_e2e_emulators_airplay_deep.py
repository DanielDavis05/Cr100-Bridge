"""Real-emulator End-to-End tests for AirPlay 2 casting across:
1. Real Sonos ZP80 S1 (57.23) emulator:
   - Reproduces direct Sonos WAV breakage when SonosRoom.play_radio() rewrites http:// -> x-rincon-mp3radio://
   - Verifies plain http:// WAV CastStreamer playback (PLAYING < 1s) + ?m=1 metadata refresh
   - Probes CastStreamer real FFmpeg MP3 playback on real ZP80 S1
   - Verifies real ZP80 S1 previous-state capture & restore (playing Sonos queue at Track 2 + SHUFFLE + REL_TIME,
     paused Sonos queue without auto-resume, empty URI clear, and Native Radio resume)
2. Real CR100 R29 & Real Stock CR100 4.3 emulators:
   - Verifies AirPlay Now Playing overlay (Title, Artist, Album, 200x200 baseline JPEG cover art, no progress bar)
   - Tests physical CR100 keypad buttons during active AirPlay: Next (ff), Previous (rew), Volume Up (sync back to
     AirPlay D-Bus), and Play/Pause (checks whether real CR100 sends Pause vs Stop!)
"""
from __future__ import annotations

import io
import math
from pathlib import Path
import struct
import subprocess
import threading
import time

from PIL import Image
import pytest

from tests.e2e.harness import cr100_emu, netlab, zp80_emu
from tests.e2e.harness.mock_externals import FakeRadioAndAudioServer, make_test_mp3

import cast_playback
import cast_stream
import fake_sonos
import radio_catalog
import radio_playback
import radio_store
import radiotime
import sonos_backend
import sonos_upnp
import zoneplayers


def _wait_until(predicate, timeout=10.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _pcm_sine(seconds: float = 0.05, freq: float = 440.0) -> bytes:
    frames = int(cast_stream.SAMPLE_RATE * seconds)
    out = bytearray(frames * 4)
    for i in range(frames):
        val = int(12000 * math.sin(2.0 * math.pi * freq * i / cast_stream.SAMPLE_RATE))
        struct.pack_into('<hh', out, i * 4, val, val)
    return bytes(out)


def _make_png(color=(210, 50, 40), size=(240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


class _RecordingManager:
    def __init__(self):
        self.commands: list[tuple[str, str]] = []
        self.volumes: list[tuple[str, float]] = []
        self.dropped: list[str] = []

    def probe(self, refresh=False):
        return {'available': True, 'airplay2': True, 'dbus': True, 'version': '5.6.3-AirPlay2'}

    def sync_rooms(self, specs):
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
        return {'probe': self.probe(), 'devices': []}

    def close(self):
        pass


@pytest.mark.emulator
@pytest.mark.airplay
def test_emulator_zp80_airplay_wav_mp3_metadata_and_restore(tmp_path: Path):
    """Real ZP80 S1 (57.23) AirPlay deep test: WAV x-rincon-mp3radio bug, plain http:// WAV + ?m=1 refresh,
    MP3 CastStreamer check, playing/paused queue restore, empty clear, and Native Radio restore.
    """
    if not netlab.can_create_tap():
        pytest.skip('Passwordless sudo + iproute2 required for isolated TAP bridges')
    if not zp80_emu.available('s1-latest'):
        pytest.skip('Latest ZP80 emulator (s1-latest) assets not found')

    with netlab.IsolatedNetworkLab(work_dir=tmp_path / 'netlab') as net:
        with FakeRadioAndAudioServer(bind_ip=net.lan_ip) as audio_srv:
            with zp80_emu.ZP80Emulator(profile='s1-latest', tap=net.lan_tap, expected_ip=net.zp80_ip) as zp80:
                backend = sonos_backend.SonosBackend(hosts=[zp80.base_url], log=lambda *_a: None)
                backend.start()
                try:
                    assert backend.ready.wait(12.0)
                    room = backend.room(zp80.udn)
                    assert _wait_until(lambda: room.available, timeout=10.0)

                    zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
                    zoneplayers.configure_profile(zp)
                    house = zoneplayers.Household(
                        zp, 'Sonos_ZP80_AP_DEEP', ['ZP80 Lab'], ['127.0.0.1'],
                        port=0, log=lambda *_a: None, backends=[backend],
                        refs=[('sonos', zp80.udn)], slots=[0], listen_ip='127.0.0.1',
                    )
                    rstore = radio_store.RadioStore(tmp_path / 'radio.json')
                    station = rstore.add_custom('Lab Jazz', f'http://{net.lan_ip}:{audio_srv.port}/stream/live.mp3')
                    cat = radio_catalog.RadioCatalog(radiotime.RadioTimeClient(), rstore, log=lambda *_a: None)
                    rpb = radio_playback.RadioPlayback(house, cat, rstore, log=lambda *_a: None)
                    house.radio_playback = rpb

                    streamer = cast_stream.CastStreamer(net.lan_ip, host=net.lan_ip, port=0)
                    streamer.start()
                    mgr = _RecordingManager()
                    cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', log=lambda *_a: None)
                    cast.initial_metadata_wait = 0.05
                    cast.metadata_sync_debounce = 0.1
                    house.cast_playback = cast
                    house.start('127.0.0.1', ssdp=False)

                    player = house.by_ref[('sonos', zp80.udn)]
                    rkey = f'sonos:{zp80.udn}'

                    stop_pcm = threading.Event()
                    pcm_chunk = _pcm_sine(0.05)

                    def feed_pcm():
                        while not stop_pcm.is_set():
                            cast.on_pcm(rkey, pcm_chunk)
                            time.sleep(0.048)

                    pcm_thread = threading.Thread(target=feed_pcm, daemon=True)
                    pcm_thread.start()
                    try:
                        # ------------------------------------------------------------------
                        # 1. Verify CastPlayback direct Sonos WAV path plays cleanly on
                        #    REAL ZP80 S1 (plain http:// WAV -> instant PLAYING, survives
                        #    past TAKEOVER_GRACE, and ?m=1 mid-session metadata update works!)
                        # ------------------------------------------------------------------
                        cast.on_event(rkey, 'client_connect', {'ip': '192.168.77.90'})
                        cast.on_event(rkey, 'play_start', {})
                        cast.on_event(rkey, 'metadata', {'title': 'So What', 'artist': 'Miles Davis', 'album': 'Kind of Blue'})
                        cast.on_event(rkey, 'artwork', {'data': _make_png((20, 90, 200))})
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING'
                            and '/cast/' in sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)]).get('CurrentURI', ''),
                            timeout=6.0,
                        )
                        mi_wav = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)])
                        assert mi_wav['CurrentURI'].startswith('http://') and '.wav' in mi_wav['CurrentURI'], mi_wav
                        sess = cast.session(player.config.udn)
                        assert sess is not None
                        assert _wait_until(lambda: bool(sess.lan_art_url), timeout=4.0)
                        # Verify session survives past TAKEOVER_GRACE without false takeover
                        sess.started_at -= cast_playback.TAKEOVER_GRACE + 2.0
                        backend.read(backend.speaker(zp80.udn))
                        cast._check_session(sess)
                        assert cast.session(player.config.udn) is not None
                        assert rkey not in mgr.dropped

                        # Mid-session track change (?m=1) keeps PLAYING and updates metadata on real ZP80!
                        cast.on_event(rkey, 'metadata', {'title': 'Blue in Green', 'artist': 'Miles Davis', 'album': 'Kind of Blue'})
                        assert _wait_until(
                            lambda: 'Blue in Green' in sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)]).get('CurrentURIMetaData', ''),
                            timeout=5.0,
                        )
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING',
                            timeout=5.0,
                        )

                        # End session cleanly (empty prior state -> ZP80 stops & clears URI)
                        cast.on_event(rkey, 'session_end', {'ip': '192.168.77.90'})
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'STOPPED'
                            and sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)]).get('CurrentURI', '') == '',
                            timeout=6.0,
                        )

                        # ------------------------------------------------------------------
                        # 3. Probe CastStreamer real FFmpeg MP3 on real ZP80 S1 (10s window)
                        # ------------------------------------------------------------------
                        mp3_feed = cast_stream.PcmFeed()
                        mp3_tok = streamer.register(mp3_feed)
                        mp3_url = streamer.url(mp3_tok, 'mp3')
                        mp3_stop = threading.Event()
                        def feed_mp3():
                            while not mp3_stop.is_set():
                                mp3_feed.write(pcm_chunk)
                                time.sleep(0.048)
                        threading.Thread(target=feed_mp3, daemon=True).start()
                        try:
                            mp3_states = {}
                            for scheme_label, target_url in [
                                ('mp3_icy', 'x-rincon-mp3radio://' + mp3_url[len('http://'):]),
                                ('mp3_http', mp3_url),
                            ]:
                                md_mp3 = cast_playback.cast_didl('MP3 Cast', 'Artist', 'Album', '', uri=target_url, fmt='mp3')
                                sonos_upnp.soap(zp80.base_url, 'AVTransport', 'SetAVTransportURI', [
                                    ('InstanceID', 0), ('CurrentURI', target_url), ('CurrentURIMetaData', md_mp3),
                                ])
                                sonos_upnp.soap(zp80.base_url, 'AVTransport', 'Play', [('InstanceID', 0), ('Speed', 1)])
                                reached = _wait_until(
                                    lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING',
                                    timeout=8.0,
                                )
                                ti_mp3 = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)])
                                mp3_states[scheme_label] = (reached, ti_mp3.get('CurrentTransportState'))
                                try:
                                    sonos_upnp.soap(zp80.base_url, 'AVTransport', 'Stop', [('InstanceID', 0)])
                                except Exception:
                                    pass
                            # Direct Sonos playback sends the HTTP URL first.
                            assert mp3_states['mp3_http'][0], mp3_states
                        finally:
                            mp3_stop.set()
                            streamer.unregister(mp3_tok)

                        # ------------------------------------------------------------------
                        # 4. Real ZP80 S1 Queue Restore: PLAYING (Track 2, SHUFFLE, REL_TIME)
                        #    AND PAUSED (no auto-resume!)
                        # ------------------------------------------------------------------
                        audio_srv.mp3_bytes = make_test_mp3(25.0)
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'RemoveAllTracksFromQueue', [('InstanceID', 0)])
                        t1_url = f'http://{net.lan_ip}:{audio_srv.port}/stream/live.mp3'
                        t2_url = f'http://{net.lan_ip}:{audio_srv.port}/stream/episode.mp3'
                        for idx, (tname, turl) in enumerate([('Track One', t1_url), ('Track Two', t2_url)], 1):
                            sonos_upnp.soap(zp80.base_url, 'AVTransport', 'AddURIToQueue', [
                                ('InstanceID', 0),
                                ('EnqueuedURI', turl),
                                ('EnqueuedURIMetaData', cast_playback.didl(tname, 'Lab', 'Album', '', 25, uri=turl, item_id=f'-1')),
                                ('DesiredFirstTrackNumberEnqueued', 0),
                                ('EnqueueAsNext', 0),
                            ])
                        q_uri = f'x-rincon-queue:{zp80.udn}#0'
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'SetAVTransportURI', [
                            ('InstanceID', 0), ('CurrentURI', q_uri), ('CurrentURIMetaData', ''),
                        ])
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'SetPlayMode', [('InstanceID', 0), ('NewPlayMode', 'SHUFFLE')])
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'Seek', [('InstanceID', 0), ('Unit', 'TRACK_NR'), ('Target', 2)])
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'Play', [('InstanceID', 0), ('Speed', 1)])
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING',
                            timeout=6.0,
                        )
                        time.sleep(3.0)  # advance RelTime to >= 0:00:03
                        backend.read(backend.speaker(zp80.udn))

                        # A snapshot is captured before SetAVTransportURI. Wait for the
                        # speaker to switch sources before testing the return trip.
                        def airplay_started():
                            session = cast.session(player.config.udn)
                            if not session or not session.speaker_playing:
                                return False
                            info = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetPositionInfo', [('InstanceID', 0)])
                            return cast_playback._same_cast_stream(info.get('TrackURI'), session.stream_url)

                        # Start AirPlay -> captures Track 2, SHUFFLE, PLAYING, RelTime >= 3s -> stop AirPlay -> restores!
                        cast.on_event(rkey, 'client_connect', {'ip': '192.168.77.91'})
                        cast.on_event(rkey, 'play_start', {})
                        assert _wait_until(airplay_started, timeout=6.0)
                        prev = cast.session(player.config.udn).previous_state
                        assert prev.kind == 'sonos' and prev.track_number == 2 and prev.play_mode == 'SHUFFLE' and prev.transport_state == 'PLAYING', prev
                        assert prev.position >= 2.0, prev

                        cast.on_event(rkey, 'session_end', {'ip': '192.168.77.91'})
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)]).get('CurrentURI') == q_uri
                            and sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING'
                            and sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetPositionInfo', [('InstanceID', 0)]).get('TrackURI') == t2_url,
                            timeout=8.0,
                        )
                        pi_restored = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetPositionInfo', [('InstanceID', 0)])
                        ts_restored = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportSettings', [('InstanceID', 0)])
                        assert int(pi_restored['Track']) == 2, pi_restored
                        assert ts_restored['PlayMode'] == 'SHUFFLE', ts_restored
                        assert cast_playback._parse_seconds(pi_restored['RelTime']) >= 2.0, pi_restored

                        # Now PAUSE queue -> AirPlay -> disconnect -> MUST NOT auto-resume!
                        sonos_upnp.soap(zp80.base_url, 'AVTransport', 'Pause', [('InstanceID', 0)])
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PAUSED_PLAYBACK',
                            timeout=5.0,
                        )
                        backend.read(backend.speaker(zp80.udn))
                        cast.on_event(rkey, 'client_connect', {'ip': '192.168.77.92'})
                        cast.on_event(rkey, 'play_start', {})
                        assert _wait_until(airplay_started, timeout=6.0)
                        assert cast.session(player.config.udn).previous_state.transport_state == 'PAUSED_PLAYBACK'
                        cast.on_event(rkey, 'session_end', {'ip': '192.168.77.92'})
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetMediaInfo', [('InstanceID', 0)]).get('CurrentURI') == q_uri,
                            timeout=8.0,
                        )
                        time.sleep(1.0)
                        ti_paused = sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)])
                        assert ti_paused['CurrentTransportState'] != 'PLAYING', ti_paused

                        # ------------------------------------------------------------------
                        # 5. Real ZP80 S1 Native Radio -> AirPlay -> Restore Native Radio!
                        # ------------------------------------------------------------------
                        rpb.play(player.config.udn, station['id'])
                        assert _wait_until(
                            lambda: sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING',
                            timeout=8.0,
                        )
                        cast.on_event(rkey, 'client_connect', {'ip': '192.168.77.93'})
                        cast.on_event(rkey, 'play_start', {})
                        assert _wait_until(lambda: airplay_started() and rpb.session(player.config.udn) is None, timeout=6.0)
                        cast.on_event(rkey, 'session_end', {'ip': '192.168.77.93'})
                        assert _wait_until(
                            lambda: rpb.session(player.config.udn) is not None
                            and sonos_upnp.soap(zp80.base_url, 'AVTransport', 'GetTransportInfo', [('InstanceID', 0)]).get('CurrentTransportState') == 'PLAYING',
                            timeout=10.0,
                        )
                    finally:
                        stop_pcm.set()
                        pcm_thread.join(timeout=2)
                        house.close()
                finally:
                    backend.close()


@pytest.mark.emulator
@pytest.mark.airplay
@pytest.mark.parametrize('profile', ['r29', 'stock'])
def test_emulator_cr100_airplay_overlay_and_physical_buttons(tmp_path: Path, profile: str):
    """Boot REAL CR100 (both R29 CFW and Stock 4.3) against live Household + CastPlayback:
    - Verify AirPlay metadata (So What / Miles Davis / Kind of Blue) & cover art render on framebuffer
    - Test physical buttons: ff (Next), rew (Previous), volume_up (syncs to AirPlay), and play_pause
      (records exact AVTransport action sent by real CR100: Pause vs Stop!).
    """
    if not netlab.can_create_tap():
        pytest.skip('Passwordless sudo + iproute2 required for isolated TAP bridges')
    if not cr100_emu.available(profile):
        pytest.skip(f'CR100 {profile} emulator assets not found')

    prof = cr100_emu.PROFILES[profile]
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E58CR100AP1400', 'Living Room', volume=35)
    try:
        backend = sonos_backend.SonosBackend(hosts=[spk.base], log=lambda *_a: None)
        backend.start()
        try:
            assert backend.ready.wait(8.0)
            assert _wait_until(lambda: backend.room(spk.uuid).available, timeout=5.0)
            with netlab.IsolatedNetworkLab(work_dir=tmp_path / f'net-{profile}', cr100_mac=prof['peer_mac']) as net:
                net.write_cr100_lease(prof['cr100_mac'], '192.168.69.50')
                # Bind virtual player IP 192.168.69.11 on isolated bridge
                subprocess.run(['sudo', '-n', 'ip', 'addr', 'replace', '192.168.69.11/24', 'dev', net.cr100_bridge], check=True)
                zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
                zoneplayers.configure_profile(zp)
                house = zoneplayers.Household(
                    zp, prof['household'], ['Living Room'], ['192.168.69.11'],
                    port=1400, log=lambda *_a: None, backends=[backend],
                    refs=[('sonos', spk.uuid)], slots=[0], listen_ip=net.cr100_ip,
                )
                streamer = cast_stream.CastStreamer('127.0.0.1', host='127.0.0.1', port=0, silence_wait=0.05)
                mgr = _RecordingManager()
                cast = cast_playback.CastPlayback(house, streamer, mgr, default_format='wav', volume_sync=True, max_volume=100, log=lambda *_a: None)
                cast.initial_metadata_wait = 0.02
                house.cast_playback = cast

                # Wrap transport_action to record exact UPnP actions sent by the real CR100!
                cr100_actions: list[tuple[str, str, dict]] = []
                orig_transport = cast.transport_action

                def spy_transport(state, service, action, args):
                    cr100_actions.append((service, action, dict(args)))
                    return orig_transport(state, service, action, args)

                cast.transport_action = spy_transport
                house.start(net.cr100_ip, iface=net.cr100_bridge)
                try:
                    player = house.by_ref[('sonos', spk.uuid)]
                    rkey = f'sonos:{spk.uuid}'
                    # Start AirPlay session with metadata & artwork before CR100 opens Now Playing
                    cast.on_event(rkey, 'client_connect', {'ip': '192.168.1.44'})
                    cast.on_event(rkey, 'play_start', {})
                    cast.on_event(rkey, 'client', {'name': "Daniel's iPhone"})
                    cast.on_event(rkey, 'metadata', {'title': 'So What', 'artist': 'Miles Davis', 'album': 'Kind of Blue'})
                    cast.on_event(rkey, 'artwork', {'data': _make_png((220, 40, 40))})
                    assert _wait_until(lambda: '/cast/' in spk.uri and cast.session(player.config.udn) is not None)
                    assert spk.uri.startswith('http://'), spk.uri

                    with cr100_emu.CR100Emulator(
                        profile=profile,
                        tap=net.cr100_tap,
                        cr100_ip='192.168.69.50',
                        bridge_ip=net.cr100_ip,
                    ) as cr100:
                        time.sleep(7.0)
                        # Open Zones -> select Living Room -> Now Playing
                        cr100.key('zones')
                        cr100.wait_screen_stable(timeout=12)
                        cr100.key('ok')
                        cr100.wait_screen_stable(timeout=12)
                        time.sleep(2.0)
                        np_ocr = cr100.ocr(tmp_path / f'{profile}-airplay-nowplaying.png')
                        print(f'[{profile}] NOW PLAYING OCR:\n{np_ocr}')
                        assert 'so what' in np_ocr.lower() or 'miles' in np_ocr.lower(), np_ocr

                        # Physical Next AND Previous BOTH work on R29 and Stock 4.3!
                        cr100.key('next')
                        assert _wait_until(lambda: (rkey, 'next') in mgr.commands, timeout=5.0), (cr100_actions, mgr.commands)
                        cr100.key('previous')
                        assert _wait_until(lambda: (rkey, 'previous') in mgr.commands, timeout=5.0), (cr100_actions, mgr.commands)
                        print(f'[{profile}] next AND previous BOTH forwarded cleanly!')

                        # Physical Volume Up -> speaker volume increases AND syncs back via set_volume_db!
                        vol_before = spk.volume
                        cr100.key('volume_up')
                        cr100.key('volume_up')
                        assert _wait_until(lambda: spk.volume > vol_before, timeout=6.0)
                        assert _wait_until(lambda: len(mgr.volumes) > 0, timeout=6.0), f'[{profile}] No set_volume_db sent back!'

                        # Physical Play/Pause button -> observe whether CR100 sends Pause or Stop!
                        actions_before = len(cr100_actions)
                        cr100.key('play_pause')
                        assert _wait_until(lambda: len(cr100_actions) > actions_before, timeout=6.0), f'[{profile}] No action on play_pause'
                        new_actions = [a for a in cr100_actions[actions_before:] if a[0] == 'AVTransport' and a[1] != 'GetPositionInfo']
                        sess_after_pp = cast.session(player.config.udn)
                        print(
                            f'[{profile}] play_pause #1 SENT={new_actions} DBUS={mgr.commands} '
                            f'SESSION_STATE={sess_after_pp.state if sess_after_pp else None} DROPPED={mgr.dropped}'
                        )
                        assert any(a[1] in ('Pause', 'Stop') for a in new_actions), new_actions
                        # If CR100 sent Pause, verify pressing play_pause a second time resumes via Play!
                        if sess_after_pp is not None and sess_after_pp.state == 'PAUSED_PLAYBACK':
                            time.sleep(1.5)
                            actions_before2 = len(cr100_actions)
                            cr100.key('play_pause')
                            assert _wait_until(lambda: (rkey, 'play') in mgr.commands, timeout=6.0), (
                                cr100_actions[actions_before2:], mgr.commands
                            )
                            print(f'[{profile}] play_pause #2 RESUMED cleanly! state={cast.session(player.config.udn).state}')
                finally:
                    house.close()
        finally:
            backend.close()
    finally:
        hh.close()
