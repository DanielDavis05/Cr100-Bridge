"""Comprehensive End-to-End tests for Native Radio against the REAL live RadioTime API
(https://opml.radiotime.com) and REAL Zippopotam API (https://api.zippopotam.us),
covering RadioCatalog, NativeRadioService, RadioPlayback, RadioTranscoder (real FFmpeg),
Home Assistant & Sonos backends, and the Playwright Chromium Web UI Radio tab.
"""
from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.request

from playwright.sync_api import sync_playwright
import pytest

from tests.e2e.harness.bridge_proc import BridgeStack, free_port
from tests.e2e.harness.soap_client import soap_call

import fake_ha
import fake_sonos
import ha_backend
import ha_client
import native_radio
import radio_catalog
import radio_runtime
import radio_store
import radio_transcode
import radiotime
import zoneplayers


def _live_catalog(tmp_path: Path):
    store = radio_store.RadioStore(tmp_path / 'radio.json')
    client = radiotime.RadioTimeClient()
    catalog = radio_catalog.RadioCatalog(client, store)
    return store, client, catalog


# ---------------------------------------------------------------------------
# 1. Live opml.radiotime.com & api.zippopotam.us directory, location & search
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
def test_live_radiotime_browse_local_location_search_and_station_info(tmp_path: Path):
    """Exercise root, categories, ZIP 02108, City Picker, Search, Station Info, and Quality on real RadioTime API."""
    store, client, catalog = _live_catalog(tmp_path)

    # 1. Root categories
    root = catalog.browse('0')
    root_ids = [item.id for item in root.items]
    for expected in ('favorites', 'search', 'local', 'music', 'talk', 'sports', 'location', 'podcasts', 'settings'):
        assert expected in root_ids

    # 2. Live ZIP resolution (real api.zippopotam.us) + Local Radio FM/AM/Internet Only
    loc = catalog.set_zip('02108')
    assert loc['city'] == 'Boston' and 'latlon' in loc
    local = catalog.browse('local')
    assert local.total >= 1
    fm = next((i for i in local.items if i.title == 'FM'), local.items[0])
    fm_stations = catalog.browse(fm.id)
    assert fm_stations.total >= 5 and any(s.kind == 'station' for s in fm_stations.items)

    # Invalid ZIP validation
    with pytest.raises(ValueError):
        catalog.set_zip('SW1A 1AA')
    with pytest.raises(radiotime.RadioTimeError) as exc_info:
        catalog.set_zip('99999')
    assert exc_info.value.status == 404
    assert exc_info.value.code == 'not_found'
    assert '99999' in str(exc_info.value) and 'Radio server' not in str(exc_info.value)
    with pytest.raises(ValueError, match='ZIP'):
        catalog.apply_action('settings-action:enter_zip', '')

    # 3. Live City Picker drill-down (r0 -> North America -> United States -> Massachusetts -> Boston)
    cur = 'r0'
    for label in ('North America', 'United States', 'Massachusetts', 'Boston'):
        pg = catalog.location_page(cur)
        hit = next((r for r in pg['locations'] if r['label'].lower() == label.lower()), None)
        assert hit is not None, f'Missing {label} under {cur}'
        cur = hit['id']
    leaf = catalog.location_page(cur)
    assert leaf['selectable'] is True and leaf['id'] == 'r100009'
    catalog.set_location({'region_id': cur, 'label': 'Boston'})

    # 4. Live Search (Stations & Shows)
    res_st = catalog.search('jazz', 'stations')
    assert res_st.total >= 5 and all(i.kind == 'station' for i in res_st.items)
    res_sh = catalog.search('npr', 'shows')
    assert res_sh.total >= 5 and all(i.kind == 'show' for i in res_sh.items)

    # 5. Live Station Information (Now playing / Schedule / Related)
    catalog.favorite('station:s24040')  # WXPN
    si_root = catalog.browse('station-info')
    assert any(i.id == 'station-info:station:s24040' for i in si_root.items)
    opts = catalog.browse('station-info:station:s24040')
    opt_titles = [o.title.lower() for o in opts.items]
    assert any('now playing' in t for t in opt_titles)
    np_folder = next(o for o in opts.items if 'now playing' in o.title.lower())
    np_items = catalog.browse(np_folder.id)
    assert np_items.total >= 1

    # 6. Live Language Filter (Spanish l99) + By Language hub repair when filter is OFF
    langs = catalog.language_choices()
    assert len(langs) >= 50
    es = next(x for x in langs if x['label'].lower() == 'spanish')
    store.update_settings({'show_language': True, 'language_filter': False})
    lang_root = catalog.browse('language')
    assert lang_root.total >= 50
    es_folder = next(i for i in lang_root.items if i.title.lower() == 'spanish')
    es_hub = catalog.browse(es_folder.id)
    es_music = next(i for i in es_hub.items if i.title.lower() == 'music')
    assert catalog.browse(es_music.id).total >= 10

    # 7. Live Stream Quality ordering (best vs low) on multi-stream station WRDV (s22366)
    store.update_settings({'quality': 'best'})
    s_best = catalog.resolve('station:s22366', formats=('mp3', 'aac', 'wma'))
    assert len(s_best) >= 1 and s_best[0].url.startswith(('http://', 'https://'))


@pytest.mark.fullstack
def test_live_radiotime_ffmpeg_transcode_real_https_station(tmp_path: Path):
    """Real FFmpeg RadioTranscoder proxies a real live RadioTime HTTPS station into playable HTTP MP3."""
    _, _, catalog = _live_catalog(tmp_path)
    # NPO Radio 2 (s9483) or WXPN (s24040) -> resolve live stream URL from opml.radiotime.com
    streams = catalog.resolve('station:s9483', formats=('mp3', 'aac', 'hls', 'wma'))
    assert streams, 'Expected live streams for s9483'
    target_url = streams[0].url

    transcoder = radio_transcode.RadioTranscoder('127.0.0.1', port=0)
    assert transcoder.available, 'ffmpeg binary must be installed'
    transcoder.start()
    try:
        proxy_url = transcoder.prepare(target_url, identity='live-s9483')
        req = urllib.request.Request(proxy_url)
        with urllib.request.urlopen(req, timeout=15) as resp:
            assert resp.status == 200
            chunk = resp.read(16384)
        assert len(chunk) >= 4096
        # Verify MP3 sync/ID3 header
        assert chunk.startswith(b'ID3') or b'\xff\xfb' in chunk[:2048] or b'\xff\xf3' in chunk[:2048]
    finally:
        transcoder.close()


# ---------------------------------------------------------------------------
# 2. Live RadioTime + Home Assistant backend (stations, pause-only, episodes)
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
def test_live_radiotime_ha_backend_station_pause_only_and_episode_bookmark_resume(tmp_path: Path):
    """Real opml.radiotime.com stations & podcast episodes played through Household + HABackend."""
    s1 = fake_ha.sonos_state('media_player.living_room', 'Living Room', state='idle', volume_level=0.30)
    s2 = {
        'entity_id': 'media_player.bedroom_cast',
        'state': 'idle',
        'attributes': {
            'friendly_name': 'Bedroom Cast',
            'volume_level': 0.25,
            'is_volume_muted': False,
            # PLAY | PAUSE | SEEK | VOLUME_SET | VOLUME_MUTE | PLAY_MEDIA (no STOP bit 4096)
            'supported_features': 16384 | 1 | 2 | 4 | 8 | 512,
        },
    }
    ha = fake_ha.FakeHA([s1, s2])
    try:
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *a: None)
        client.start()
        assert client.connected.wait(8.0)
        backend = ha_backend.HABackend(client, log=lambda *a: None)
        try:
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_HA_LIVE_RADIO',
                ['Living Room', 'Bedroom Cast'], ['127.0.0.1', '127.0.0.1'],
                port=0, log=lambda *a: None, backends=[backend],
                refs=[('ha', 'media_player.living_room'), ('ha', 'media_player.bedroom_cast')],
                slots=[0, 1], listen_ip='127.0.0.1',
            )
            cfg_path = tmp_path / 'bridge-config.json'
            cfg_path.write_text(json.dumps({
                'radio': {'enabled': True, 'port': 0, 'transcode_port': 0, 'state_file': str(tmp_path / 'radio.json')},
                'alarms': {'enabled': False},
            }) + '\n')
            radio_runtime.configure_sources(house, cfg_path, '127.0.0.1')
            house.start('127.0.0.1')
            try:
                vp1 = f'http://127.0.0.1:{house.players[0].config.port}'
                vp2 = f'http://127.0.0.1:{house.players[1].config.port}'

                # 1. Play real live station WXPN (s24040) on pause-only non-Sonos HA player
                ha.calls.clear()
                soap_call(vp2, 'AVTransport', 'SetAVTransportURI', {
                    'InstanceID': 0,
                    'CurrentURI': 'x-sonosapi-stream:s24040?sid=254&flags=32',
                    'CurrentURIMetaData': '',
                })
                assert any(c[0] == 'play_media' and c[1] == 'media_player.bedroom_cast' for c in ha.calls)
                act2 = soap_call(vp2, 'AVTransport', 'GetCurrentTransportActions', {'InstanceID': 0})
                assert 'Stop' in act2.get('Actions', '')
                soap_call(vp2, 'AVTransport', 'Stop', {'InstanceID': 0})
                assert ha.calls[-1][:2] == ('media_pause', 'media_player.bedroom_cast')

                # 2. Live podcast episode (show:p17 -> Recent Episodes): play -> bookmark on Pause -> auto-seek on replay
                p17 = house.radio_service.catalog.browse('show:p17')
                rec = next(i for i in p17.items if 'episode' in i.title.lower())
                eps = house.radio_service.catalog.browse(rec.id)
                ep0 = next(i for i in eps.items if i.kind == 'episode')
                ep_uri = native_radio.radio_uri(ep0.id)

                ha.calls.clear()
                soap_call(vp1, 'AVTransport', 'SetAVTransportURI', {
                    'InstanceID': 0, 'CurrentURI': ep_uri, 'CurrentURIMetaData': '',
                })
                play_calls = [c for c in ha.calls if c[0] == 'play_media']
                assert play_calls and play_calls[-1][2]['media_content_id'].startswith(('http://', 'https://'))
                ep_url = play_calls[-1][2]['media_content_id']
                ha.set('media_player.living_room', 'playing', media_content_id=ep_url, media_duration=600, media_position=42)
                time.sleep(2.4)
                soap_call(vp1, 'AVTransport', 'Pause', {'InstanceID': 0})
                marks = house.radio_store.snapshot().get('bookmarks', {})
                assert ep0.id in marks and marks[ep0.id]['position'] >= 42

                # Replay same episode -> verify automatic resume seek!
                ha.calls.clear()
                soap_call(vp1, 'AVTransport', 'SetAVTransportURI', {
                    'InstanceID': 0, 'CurrentURI': ep_uri, 'CurrentURIMetaData': '',
                })
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not any(c[0] == 'media_seek' for c in ha.calls):
                    time.sleep(0.1)
                seek_calls = [c for c in ha.calls if c[0] == 'media_seek']
                assert seek_calls and seek_calls[-1][2]['seek_position'] >= 42
            finally:
                house.close()
        finally:
            client.close()
    finally:
        ha.close()


# ---------------------------------------------------------------------------
# 3. Live Playwright Chromium Web UI Radio tab (real opml.radiotime.com + Zippopotam)
# ---------------------------------------------------------------------------

@pytest.mark.browser
def test_live_radiotime_webui_radio_tab_end_to_end(tmp_path: Path):
    """Drive the real Web UI Radio tab in Chromium against live opml.radiotime.com & api.zippopotam.us."""
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E5800000101400', 'Living Room')
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [spk.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': spk.uuid, 'name': 'Living Room', 'slot': 0}],
            'radio': {'enabled': True, 'state_file': str(tmp_path / 'radio-state.json'), 'port': free_port(), 'transcode_port': free_port()},
            'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
        }
        with BridgeStack(work_dir=tmp_path / 'bridge', config=cfg, no_addresses=True) as stack:
            url = stack.start_webui(timeout=20)
            console_errors: list[str] = []
            page_errors: list[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(viewport={'width': 1280, 'height': 900})
                page.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, body='', content_type='text/css'))
                page.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))
                page.on('console', lambda m: console_errors.append(m.text) if m.type == 'error' else None)
                page.on('pageerror', lambda e: page_errors.append(str(e)))
                page.on('dialog', lambda d: d.accept())

                # Login + wait for initial Speakers load so it does not clobber Radio (bug tested separately below)
                page.goto(url, wait_until='domcontentloaded')
                page.locator('#gate:not([hidden])').wait_for(timeout=10000)
                page.fill('#gate-password', 'BridgePass123!')
                page.fill('#gate-confirm', 'BridgePass123!')
                page.press('#gate-confirm', 'Enter')
                page.locator('#app:not([hidden])').wait_for(timeout=10000)
                page.wait_for_function("() => !document.querySelector('#view').textContent.includes('Loading…')", timeout=15000)

                page.click('nav.menu a[data-view="radio"]')
                page.locator('#radio-city').wait_for(timeout=10000)

                def api(method: str, path: str, body=None):
                    return page.evaluate("""async ([method, path, body]) => {
                        const headers = {'X-Requested-With': 'fetch'};
                        const opts = {method, headers, credentials: 'same-origin'};
                        if (body !== null && body !== undefined) {
                            headers['Content-Type'] = 'application/json';
                            opts.body = JSON.stringify(body);
                        }
                        const resp = await fetch(path, opts);
                        let data = null;
                        try { data = await resp.json(); } catch { data = await resp.text(); }
                        return {status: resp.status, data};
                    }""", [method, path, body])

                # 1. Pick a City full live drill-down -> Boston
                page.click('#radio-city')
                for label in ('North America', 'United States', 'Massachusetts', 'Boston'):
                    btn = page.locator('.picker .place-list button', has_text=label).first
                    btn.wait_for(state='visible', timeout=15000)
                    btn.click()
                page.wait_for_function("() => !document.querySelector('.picker [data-use]').disabled", timeout=15000)
                page.locator('.picker [data-use]').click()
                page.locator('#radio-location input[name="zip"]').wait_for(timeout=10000)
                assert api('GET', '/api/radio')['data']['settings']['location']['region_id'] == 'r100009'

                # 2. ZIP lookup -> 02108 (Boston, MA)
                page.fill('#radio-location input[name="zip"]', '02108')
                page.locator('#radio-location button[type="submit"]').click()
                page.wait_for_timeout(1800)
                assert api('GET', '/api/radio')['data']['settings']['location']['city'] == 'Boston'

                # 3. Live languages dropdown + Preferences save
                page.wait_for_function("() => document.querySelectorAll('#radio-settings select[name=preferred_language] option').length > 50", timeout=15000)
                es_val = page.evaluate("""() => {
                    for (const o of document.querySelectorAll('#radio-settings select[name=preferred_language] option'))
                        if (o.textContent.toLowerCase().includes('spanish')) return o.value;
                    return '';
                }""")
                assert es_val
                page.select_option('#radio-settings select[name=preferred_language]', es_val)
                page.check('#radio-settings input[name=language_filter]')
                page.select_option('#radio-settings select[name=station_order]', 'name')
                page.select_option('#radio-settings select[name=quality]', 'best')
                page.locator('button', has_text='Save changes').click()
                page.wait_for_timeout(800)
                saved = api('GET', '/api/radio')['data']['settings']
                assert saved['preferred_language'] == es_val and saved['language_filter'] is True
                assert saved['station_order'] == 'name' and saved['quality'] == 'best'

                # 4. Custom stations modal: live Test button + Save + HTML reject
                for name, surl in (
                    ('Live NPO 2', 'https://icecast.omroep.nl/radio2-bb-mp3'),
                    ('Live WXPN', 'https://wxpn.xpn.org/xpnmp3hi'),
                ):
                    page.click('#radio-add')
                    page.locator('.picker[role="dialog"]').wait_for(timeout=5000)
                    page.fill('.picker input[name="name"]', name)
                    page.fill('.picker input[name="url"]', surl)
                    page.click('.picker [data-test]')
                    page.wait_for_function(
                        "() => { const r = document.querySelector('.picker [data-test-result]'); return r && !r.hidden && r.textContent.includes('Works'); }",
                        timeout=15000,
                    )
                    page.click('.picker button[type="submit"]')
                    page.wait_for_timeout(800)

                page.click('#radio-add')
                page.locator('.picker[role="dialog"]').wait_for(timeout=5000)
                page.fill('.picker input[name="url"]', 'https://example.com/')
                page.click('.picker [data-test]')
                page.wait_for_function("() => document.querySelector('.picker .error').textContent.includes('page rather than an audio stream')", timeout=15000)
                page.click('.picker [data-close]')

                # 5. Favorites reorder (Move up) & in-place Rename
                page.locator('#radio-favorites li').nth(1).locator('[data-action="up"]').click()
                page.wait_for_timeout(800)
                page.locator('#radio-favorites li').nth(0).locator('[data-action="rename"]').click()
                inp = page.locator('#radio-favorites li').nth(0).locator('input')
                inp.fill('WXPN Renamed')
                inp.press('Enter')
                page.wait_for_timeout(800)
                favs = api('GET', '/api/radio')['data']['favorites']
                assert favs[0]['title'] == 'WXPN Renamed'

                # 6. Export (real download) -> Reset Preferences -> Import (real file upload)!
                with page.expect_download() as dl_info:
                    page.click('#radio-export')
                export_path = tmp_path / 'exported-radio.json'
                dl_info.value.save_as(export_path)
                exported = json.loads(export_path.read_text())
                assert len(exported['favorites']) == 2

                page.click('[data-radio-action="reset"]')
                page.wait_for_timeout(800)
                assert api('GET', '/api/radio')['data']['settings']['station_order'] == 'popular'

                page.set_input_files('#radio-import', str(export_path))
                page.wait_for_timeout(1200)
                assert api('GET', '/api/radio')['data']['settings']['station_order'] == 'name'

                browser.close()
                unexpected = [e for e in console_errors if 'status of 400' not in e and 'status of 404' not in e]
                assert unexpected == [] and page_errors == []
    finally:
        hh.close()


# ---------------------------------------------------------------------------
# 4. Strict regressions for every confirmed live Radio fix
# ---------------------------------------------------------------------------

@pytest.mark.fullstack
def test_show_listen_now_opens_live_airings(tmp_path: Path, live_radio_show):
    _, _, catalog = _live_catalog(tmp_path)
    show = catalog.browse(live_radio_show['id'])
    listen_now = next(i for i in show.items if i.title.lower() == 'listen now')
    assert listen_now.id != live_radio_show['id'], 'Listen now collided with parent show!'
    airings = catalog.browse(listen_now.id)
    assert airings.total >= 1 and any(i.kind == 'station' for i in airings.items)
    assert all(i.title.lower() != 'listen now' for i in airings.items)


@pytest.mark.fullstack
def test_station_order_by_name_deduplicates_letter_folders(tmp_path: Path):
    store, _, catalog = _live_catalog(tmp_path)
    store.update_settings({'station_order': 'name'})
    music = catalog.browse('music')
    jazz = next(i for i in music.items if i.title.lower() == 'jazz')
    by_name = catalog.browse(jazz.id)
    titles = [i.title for i in by_name.items]
    assert len(titles) == len(set(titles)), f'Duplicate letter folders returned: {titles[:12]}'
    assert '#' in titles and 'A' in titles


@pytest.mark.fullstack
def test_search_hosts_ranks_host_matches_differently_from_shows(tmp_path: Path):
    _, _, catalog = _live_catalog(tmp_path)
    shows = [i.id for i in catalog.search('npr', 'shows').items]
    hosts = [i.id for i in catalog.search('npr', 'hosts').items]
    assert shows != hosts, 'Hosts search returned byte-for-byte identical show list as Shows search'
    tg_shows = [i.id for i in catalog.search('terry gross', 'shows').items]
    tg_hosts = [i.id for i in catalog.search('terry gross', 'hosts').items]
    assert tg_shows != tg_hosts


@pytest.mark.fullstack
def test_by_language_lists_all_languages_even_when_filter_enabled(tmp_path: Path):
    store, _, catalog = _live_catalog(tmp_path)
    store.update_settings({'preferred_language': 'l99', 'language_filter': True, 'show_language': True})
    page = catalog.browse('language')
    assert page.total >= 50, f'Expected ~89 languages, got {page.total}: {[i.title for i in page.items]}'


@pytest.mark.fullstack
def test_picker_page_uses_city_title_without_prior_traversal(tmp_path: Path):
    _, _, catalog = _live_catalog(tmp_path)
    svc = native_radio.NativeRadioService('127.0.0.1', 0, catalog)
    pg = svc.picker_page('r100009')
    assert pg.items and pg.items[0].title == 'Boston', f'Got raw ID {pg.items[0].title!r}'


@pytest.mark.fullstack
def test_disabled_tunein_placeholder_clip_is_filtered():
    assert any(p in 'disabled.enUS.mp3'.lower() for p in radiotime.PLACEHOLDER_NAMES)


@pytest.mark.fullstack
def test_is_radio_uri_recognizes_sonosapi_show():
    assert native_radio.is_radio_uri('x-sonosapi-show:p17?sid=254&flags=32')


@pytest.mark.fullstack
def test_radio_settings_displays_language_name_and_friendly_labels(tmp_path: Path):
    store, _, catalog = _live_catalog(tmp_path)
    store.update_settings({'preferred_language': 'l99'})
    items = {i.id: i for i in catalog.settings_items()}
    assert 'Spanish' in items['settings:preferred_language'].title, items['settings:preferred_language'].title
    assert 'Most Popular' in items['settings:station_order'].title
    assert 'Auto' in items['settings:quality'].title
    assert items['settings:location'].title == 'Local Radio Location'


@pytest.mark.fullstack
def test_ha_sonos_uri_rewrite_keeps_radio_session_alive(tmp_path: Path):
    s1 = fake_ha.sonos_state('media_player.living_room', 'Living Room', state='idle', volume_level=0.30)
    ha = fake_ha.FakeHA([s1])
    try:
        client = ha_client.HomeAssistant(ha.url, fake_ha.TOKEN, log=lambda *a: None)
        client.start()
        assert client.connected.wait(8.0)
        backend = ha_backend.HABackend(client, log=lambda *a: None)
        try:
            zp = zoneplayers.load_peer_module(zoneplayers.DEFAULT_PEER_DIR)
            zoneplayers.configure_profile(zp)
            house = zoneplayers.Household(
                zp, 'Sonos_HA_KILL_BUG', ['Living Room'], ['127.0.0.1'],
                port=0, log=lambda *a: None, backends=[backend],
                refs=[('ha', 'media_player.living_room')], slots=[0], listen_ip='127.0.0.1',
            )
            cfg_path = tmp_path / 'bridge-config.json'
            cfg_path.write_text(json.dumps({'radio': {'enabled': True, 'port': 0, 'transcode_port': 0}}) + '\n')
            radio_runtime.configure_sources(house, cfg_path, '127.0.0.1')
            house.start('127.0.0.1')
            try:
                vp = f'http://127.0.0.1:{house.players[0].config.port}'
                soap_call(vp, 'AVTransport', 'SetAVTransportURI', {
                    'InstanceID': 0,
                    'CurrentURI': 'x-sonosapi-stream:s24040?sid=254&flags=32',
                    'CurrentURIMetaData': '',
                })
                stream_url = [c for c in ha.calls if c[0] == 'play_media'][-1][2]['media_content_id']
                ha.set('media_player.living_room', 'playing', media_content_id='x-rincon-mp3radio://' + stream_url)
                # Fast-forward session start clock by 9s and run refresh()
                sess = house.radio_playback.session(house.players[0].config.udn)
                assert sess is not None
                sess.started -= 10.0
                house.radio_playback.refresh(sess)
                assert house.radio_playback.session(house.players[0].config.udn) is not None, 'Radio session was killed!'
            finally:
                house.close()
        finally:
            client.close()
    finally:
        ha.close()


@pytest.mark.browser
def test_webui_slow_speakers_tab_does_not_clobber_radio_tab(tmp_path: Path):
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E5800000101400', 'Living Room')
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [spk.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': spk.uuid, 'name': 'Living Room', 'slot': 0}],
            'radio': {'enabled': True, 'state_file': str(tmp_path / 'radio-state.json'), 'port': free_port(), 'transcode_port': free_port()},
            'alarms': {'enabled': False},
        }
        with BridgeStack(work_dir=tmp_path / 'bridge', config=cfg, no_addresses=True) as stack:
            url = stack.start_webui(timeout=20)
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(viewport={'width': 1280, 'height': 900})
                page.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, body='', content_type='text/css'))
                page.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))
                # Delay /api/speakers inside the browser's fetch() so clicking Radio immediately races with Speakers open()
                page.add_init_script("""(() => {
                    const orig = window.fetch;
                    window.fetch = async (input, init) => {
                        const res = await orig(input, init);
                        if (String(input).includes('/api/speakers')) {
                            await new Promise(r => setTimeout(r, 1500));
                        }
                        return res;
                    };
                })();""")

                page.goto(url, wait_until='domcontentloaded')
                page.locator('#gate:not([hidden])').wait_for(timeout=10000)
                page.fill('#gate-password', 'BridgePass123!')
                page.fill('#gate-confirm', 'BridgePass123!')
                page.press('#gate-confirm', 'Enter')
                page.locator('#app:not([hidden])').wait_for(timeout=10000)
                # Immediately click Radio while Speakers /api/speakers is still in flight!
                page.click('nav.menu a[data-view="radio"]')
                page.locator('#radio-city').wait_for(timeout=10000)
                page.wait_for_timeout(2000)
                # Radio tab and its soft keys MUST stay intact (not overwritten by delayed Speakers response!)
                assert page.locator('#radio-location').count() == 1
                assert page.locator('#softkeys button[data-slot="0"]').inner_text() == 'Refresh Radio'
                browser.close()
    finally:
        hh.close()


@pytest.mark.fullstack
def test_radio_store_persists_0644_and_preserves_existing_mode(tmp_path: Path):
    new_path = tmp_path / 'radio.json'
    store = radio_store.RadioStore(new_path)
    store.update_settings({'quality': 'best'})
    assert (new_path.stat().st_mode & 0o777) == 0o644

    custom_path = tmp_path / 'custom-mode.json'
    store2 = radio_store.RadioStore(custom_path)
    store2.update_settings({'quality': 'low'})
    custom_path.chmod(0o640)
    store2.update_settings({'quality': 'auto'})
    assert (custom_path.stat().st_mode & 0o777) == 0o640


@pytest.mark.fullstack
def test_sonos_room_play_episode_preserves_queue_and_plays_directly():
    import content
    import sonos_backend
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E5800000101400', 'Living Room')
    spk.queue = [('http://127.0.0.1:9/saved1.mp3', ''), ('http://127.0.0.1:9/saved2.mp3', '')]
    before_queue = list(spk.queue)
    backend = sonos_backend.SonosBackend([spk.base], log=lambda *a: None)
    backend.start()
    try:
        assert backend.ready.wait(8.0)
        room = backend.room(spk.uuid)
        node = content.Node(
            'episode:t42', '-1', 'Test Episode', 'http://127.0.0.1:9/ep.mp3', 'track',
            False, 'object.item.audioItem.musicTrack', uri='http://127.0.0.1:9/ep.mp3',
        )
        node.res = 'http://127.0.0.1:9/ep.mp3'
        played = room.play_episode(node)
        assert played == 'http://127.0.0.1:9/ep.mp3'
        assert spk.queue == before_queue
        assert 'RemoveAllTracksFromQueue' not in [c[0] for c in spk.calls]
        assert spk.uri == 'http://127.0.0.1:9/ep.mp3'
        assert spk.transport == 'PLAYING'
    finally:
        backend.close()
        hh.close()


@pytest.mark.browser
def test_webui_custom_station_delete_prompts_and_disables_referencing_alarms(tmp_path: Path):
    hh = fake_sonos.FakeHousehold()
    spk = hh.add('RINCON_000E5800000101400', 'Living Room')
    rpath = tmp_path / 'radio-state.json'
    rs = radio_store.RadioStore(rpath)
    custom = rs.add_custom('Alarm Guard Station', 'http://127.0.0.1:9/guard.mp3')
    try:
        cfg = {
            'backend': 'sonos',
            'sonos': {'hosts': [spk.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': spk.uuid, 'name': 'Living Room', 'slot': 0}],
            'radio': {'enabled': True, 'state_file': str(rpath), 'port': free_port(), 'transcode_port': free_port()},
            'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
        }
        with BridgeStack(work_dir=tmp_path / 'bridge', config=cfg, no_addresses=True) as stack:
            url = stack.start_webui(timeout=20)
            dialogs: list[str] = []
            accept_second = {'value': False}

            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page(viewport={'width': 1280, 'height': 900})
                page.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, body='', content_type='text/css'))
                page.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))

                def on_dialog(d):
                    msg = d.message
                    dialogs.append(msg)
                    if 'alarm' in msg.lower() and not accept_second['value']:
                        d.dismiss()
                    else:
                        d.accept()

                page.on('dialog', on_dialog)

                page.goto(url, wait_until='domcontentloaded')
                page.locator('#gate:not([hidden])').wait_for(timeout=10000)
                page.fill('#gate-password', 'BridgePass123!')
                page.fill('#gate-confirm', 'BridgePass123!')
                page.press('#gate-confirm', 'Enter')
                page.locator('#app:not([hidden])').wait_for(timeout=10000)
                page.wait_for_function("() => !document.querySelector('#view').textContent.includes('Loading…')", timeout=15000)

                created = page.evaluate("""async ([cid, title]) => {
                    const info = await (await fetch('/api/alarms', {headers: {'X-Bridge': '1'}, credentials: 'same-origin'})).json();
                    const room = info.rooms[0].key;
                    const src = info.sources.find((s) => s.media_ref && s.media_ref.content_id === cid);
                    const res = await fetch('/api/alarms', {
                        method: 'PUT',
                        headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                        credentials: 'same-origin',
                        body: JSON.stringify({
                            room, time: '07:15', timezone: 'UTC', recurrence: 'DAILY',
                            enabled: true, duration: 1800, volume: 20, include_linked: false,
                            media_ref: src ? src.media_ref : {provider: 'radio', content_id: cid, account_ref: null, title},
                        }),
                    });
                    return {status: res.status, body: await res.json().catch(() => ({}))};
                }""", [custom['id'], custom['title']])
                assert created['status'] == 200, created

                page.click('nav.menu a[data-view="radio"]')
                page.locator('#radio-custom .delete').first.wait_for(timeout=10000)

                # First attempt: confirm delete, dismiss alarm-disable prompt -> station & alarm stay intact
                page.locator('#radio-custom .delete').first.click()
                page.wait_for_timeout(800)
                assert any('alarm' in m.lower() for m in dialogs), dialogs
                assert page.locator('#radio-custom li.item').count() == 1

                # Second attempt: accept both -> station deleted and alarm disabled
                dialogs.clear()
                accept_second['value'] = True
                page.locator('#radio-custom .delete').first.click()
                page.wait_for_function("() => document.querySelectorAll('#radio-custom li.item').length === 0", timeout=10000)
                alarms_after = page.evaluate("""async () => {
                    const r = await fetch('/api/alarms', {headers: {'X-Bridge': '1'}, credentials: 'same-origin'});
                    return r.json();
                }""")
                assert alarms_after['alarms'][0]['enabled'] is False
                browser.close()
    finally:
        hh.close()
