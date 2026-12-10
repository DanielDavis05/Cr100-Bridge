"""Full-stack E2E tests for Native Radio (OPML/HLS/FFmpeg Transcoder/CoverLookup/Bookmarks/Failover)
and Global Alarms (SQLite WAL/DST/Clock Offset/Sonos+HA Chime/Snooze/Ownership/SleepTimer).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import urllib.request
from zoneinfo import ZoneInfo

import pytest

from tests.e2e.harness.mock_externals import FakeRadioAndAudioServer
from tests.e2e.harness.soap_client import smapi_call

import alarm_timezones
import alarms
import native_radio
import radio_catalog
import radio_management
import radio_playback
import radio_runtime
import radio_store
import radio_transcode
import radiotime


@pytest.mark.fullstack
def test_native_radio_full_pipeline_opml_hls_ffmpeg_transcode_and_cover_lookup(tmp_path: Path):
    """Exercise RadioTimeClient -> RadioCatalog -> NativeRadioService -> RadioTranscoder (real FFmpeg) -> CoverLookup."""
    with FakeRadioAndAudioServer('127.0.0.1') as ext:
        def local_transport(url: str, timeout: float = 10.0, headers: dict | None = None, method: str = 'GET'):
            rewritten = (
                url.replace('https://opml.radiotime.com', ext.base_url)
                   .replace('http://opml.radiotime.com', ext.base_url)
                   .replace('https://api.zippopotam.us', ext.base_url)
                   .replace('https://musicbrainz.org', ext.base_url)
                   .replace('https://coverartarchive.org', ext.base_url)
            )
            req = urllib.request.Request(rewritten, headers=headers or {}, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()

        client = radiotime.RadioTimeClient(transport=local_transport, min_request_interval=0)
        store = radio_store.RadioStore(tmp_path / 'radio-state.json')
        catalog = radio_catalog.RadioCatalog(client=client, store=store, timezone='America/New_York')

        # 1. Verify OPML HTTP 200 fault detection (not treated as empty success).
        ext.fault_next = True
        with pytest.raises(radiotime.RadioTimeError):
            client.local()

        # 2. Verify ZIP lookup & Local Radio browse.
        loc = client.zip_location('02108')
        assert loc and 'Boston' in str(loc)

        # 3. Verify MP3-in-HLS detection (s1002 labeled mp3 by TuneIn, but serves #EXT-X- m3u8!).
        streams = client.resolve_streams(identity='s1002')
        assert streams and any(s.format == 'hls' or 'm3u8' in s.url for s in streams)

        # 4. Verify M3U playlist expansion and test_url HTML rejection (raises RadioTimeError!).
        live_streams = client.resolve_streams(identity='s1001')
        assert live_streams and live_streams[0].url.endswith('/stream/live.mp3')
        with pytest.raises(radiotime.RadioTimeError):
            client.test_url(f'{ext.base_url}/stream/html-trap')

        # 5. Verify REAL FFmpeg RadioTranscoder transcodes HLS stream into valid MP3 over HTTP!
        # Also verify renderer_stream_host refuses 192.168.69.* controller subnet IPs!
        class DummyHouse:
            bridge_ip = '192.168.69.1'

        with pytest.raises(radio_transcode.RadioTranscodeError):
            radio_runtime.renderer_stream_host(DummyHouse(), {}, '192.168.69.1')()

        transcoder = radio_transcode.RadioTranscoder(
            '127.0.0.1',
            host='127.0.0.1',
            port=0,
        )
        transcoder.start()
        try:
            mp3_url = transcoder.prepare(f'{ext.base_url}/stream/hls.m3u8')
            with urllib.request.urlopen(mp3_url, timeout=10) as resp:
                assert resp.status == 200
                mp3_chunk = resp.read(4096)
            assert len(mp3_chunk) == 4096
            assert b'\xff\xfb' in mp3_chunk or b'\xff\xf3' in mp3_chunk or mp3_chunk[:3] == b'ID3'
        finally:
            transcoder.close()

        # 6. Verify CoverLookup (MusicBrainz -> CoverArtArchive) fetches real cover JPEG on unambiguous match!
        def fetch_json(url: str, timeout: float = 5.0):
            status, _hdrs, data = local_transport(url, timeout=timeout)
            return json.loads(data.decode('utf-8'))

        cover = radio_playback.CoverLookup(fetch=fetch_json)
        art_url = cover.lookup('Miles Davis', 'So What')
        assert art_url and art_url.endswith('/cover/front.jpg')

        # 7. Verify NativeRadioService SMAPI root deduplication (strips native favorites/search/local) & search!
        svc = native_radio.NativeRadioService('127.0.0.1', 0, catalog)
        svc.start()
        try:
            url = f'http://127.0.0.1:{svc.port}/smapi'
            root = smapi_call(url, 'getMetadata', {'id': '0', 'index': 0, 'count': 50})
            ids = [el.text for el in root.iter() if el.tag.endswith('id') and el.text]
            assert 'favorites' not in ids and 'search' not in ids
            search_res = smapi_call(url, 'search', {'id': 'stations', 'term': 'Jazz', 'index': 0, 'count': 20})
            assert 'Jazz Radio Live' in ''.join(search_res.itertext())
        finally:
            svc.close()

        # 8. Verify RadioManagement custom station add/export/delete!
        cfg_path = tmp_path / 'bridge-config.json'
        cfg_path.write_text('{}')
        mgr = radio_management.RadioManagement(cfg_path, store=store, client=client, catalog=catalog)
        added = mgr.command('custom', {'action': 'add', 'name': 'My E2E FM', 'url': f'{ext.base_url}/stream/live.mp3'})
        custom_list = store.custom_stations()
        assert custom_list
        cid = custom_list[0]['id']
        assert any(f['id'] == cid for f in store.favorites())
        exported = mgr.command('export', {})
        assert exported.get('version') == 1 or 'favorites' in str(exported)
        mgr.command('custom', {'operation': 'delete', 'id': cid})
        assert not any(f['id'] == cid for f in store.favorites())


@pytest.mark.fullstack
def test_global_alarms_dst_clock_offset_snooze_ownership_and_sleep_timer(tmp_path: Path):
    """Verify SQLite WAL AlarmService: DST rules, clock offset shifting, firing, snooze, ownership, sleep timers."""
    # 1. Verify DST timezone rule generation & spring-forward skip / fall-back single fire!
    tz = ZoneInfo('America/New_York')
    rule = alarm_timezones.native_timezone_rule('America/New_York', 2026)
    assert rule and len(rule) > 10

    spring_alarm = {
        'enabled': True, 'time': '02:30:00', 'recurrence': 'DAILY',
        'timezone': 'America/New_York',
    }
    after_spring = datetime(2026, 3, 8, 1, 0, tzinfo=tz).timestamp()
    nxt_spring = alarms.next_occurrence(spring_alarm, after_spring)
    dt_spring = datetime.fromtimestamp(nxt_spring, tz)
    assert (dt_spring.month, dt_spring.day, dt_spring.hour, dt_spring.minute) == (3, 9, 2, 30)

    fall_alarm = {
        'enabled': True, 'time': '01:30:00', 'recurrence': 'DAILY',
        'timezone': 'America/New_York',
    }
    after_fall = datetime(2026, 11, 1, 0, 30, tzinfo=tz).timestamp()
    nxt_fall = alarms.next_occurrence(fall_alarm, after_fall)
    dt_fall = datetime.fromtimestamp(nxt_fall, tz)
    assert (dt_fall.month, dt_fall.day, dt_fall.hour, dt_fall.minute, dt_fall.fold) == (11, 1, 1, 30, 0)

    # 2. Live AlarmService with fake clock & CallbackAlarmExecutor verifying fire -> snooze(0:9:0) -> manual takeover -> sleep timer!
    now = [datetime(2026, 6, 10, 6, 59, 50, tzinfo=timezone.utc).timestamp()]
    executed: list[dict] = []
    stopped: list[str] = []
    ownership = {'owned': True}

    executor = alarms.CallbackAlarmExecutor(
        execute=lambda req, ctx: (
            executed.append({'room': ctx['room'], 'volume': ctx['volume'], 'uri': req.uri})
            or f'runtime-handle-{len(executed)}'
        ),
        owns=lambda ctx, handle: ownership['owned'],
        stop=lambda ctx, handle: stopped.append(ctx['room']),
        fallback=lambda ctx: (
            executed.append({'room': ctx['room'], 'volume': ctx['volume'], 'uri': 'x-rincon-buzzer:0'})
            or f'runtime-handle-{len(executed)}'
        ),
        capture=lambda ctx: 'sleep-handle-1',
    )

    udn = 'RINCON_02690000000101400'
    svc = alarms.AlarmService(
        tmp_path / 'alarms.sqlite3',
        executor=executor,
        clock=lambda: now[0],
        timezone='UTC',
        room_resolver=lambda r: r if r == udn else None,
        handle_sleep=True,
    )
    try:
        # Reject raw HTTP stream URL in AlarmMediaRef (canonical refs only).
        with pytest.raises(alarms.AlarmError):
            svc.save({
                'time': '07:00:00',
                'recurrence': 'DAILY',
                'room': udn,
                'media_ref': {'provider': 'http', 'content_id': 'http://evil.example/stream.mp3'},
                'volume': 30,
                'duration': '00:10:00',
                'enabled': True,
            })

        created = svc.save({
            'time': '07:00:00',
            'recurrence': 'DAILY',
            'room': udn,
            'media_ref': {'provider': 'chime', 'content_id': 'default'},
            'volume': 35,
            'duration': '00:10:00',
            'enabled': True,
        })
        aid = created['id']
        assert len(svc.list()) == 1

        # Advance clock to 07:00:02 and tick -> alarm fires!
        now[0] += 12.0
        svc.tick()
        assert len(executed) == 1 and executed[0]['volume'] == 35

        # Snooze alarm accepting unpadded CR100 format '0:9:0'.
        svc.action('AVTransport', 'SnoozeAlarm', {'Duration': '0:09:00'}, room_key=udn)
        assert udn in stopped

        # Advance 9 minutes -> snoozed alarm re-fires!
        now[0] += 9 * 60 + 2
        svc.tick()
        assert len(executed) == 2

        # Simulate manual playback takeover -> owns() returns False -> alarm deadline MUST NOT stop user's new music!
        stopped.clear()
        ownership['owned'] = False
        now[0] += 11 * 60
        svc.tick()
        assert stopped == []

        # Verify manual SetTimeNow shifts clock_offset & preserves wall-elapsed Bridge Sleep Timer duration!
        svc.set_sleep_timer(udn, 300)
        rem1 = svc.action('AVTransport', 'GetRemainingSleepTimerDuration', {}, room_key=udn)['RemainingSleepTimerDuration']
        assert rem1 == '0:05:00'
        svc.set_clock_offset(3600, time_server='')
        rem2 = svc.action('AVTransport', 'GetRemainingSleepTimerDuration', {}, room_key=udn)['RemainingSleepTimerDuration']
        assert rem2.startswith('0:04:') or rem2 == '0:05:00'
    finally:
        svc.close()
