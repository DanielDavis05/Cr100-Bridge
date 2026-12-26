"""End-to-end Web UI (Playwright Chromium), Auth/Security Perimeter, Swagger, and Controller API v1 tests.

Drives the real tools/webui.py server + tools/webui/{index.html,app.js,app.css,swagger/*} in
headless Chromium AND over raw HTTP sockets to verify every browser flow, security boundary,
password-disabled mode, source switching, controller management, and /api/v1/* contract.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from tests.e2e.harness.bridge_proc import BridgeStack
from tests.e2e.harness.soap_client import build_remote_packet, parse_remote_packet

import controller_remote
import fake_ha
import fake_sonos
import webui


def _http_raw(host: str, port: int, method: str, path: str, *, headers: dict | None = None, body: bytes = b''):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


@pytest.mark.fullstack
@pytest.mark.browser
def test_hiding_the_only_library_speaker_clears_the_saved_library(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    household = fake_sonos.FakeHousehold()
    try:
        kitchen = household.add('RINCON_E2E00000000101400', 'Kitchen')
        with BridgeStack(work_dir=tmp_path / 'bridge', config={
            'backend': 'sonos',
            'sonos': {'hosts': [kitchen.base], 'follow_network': False},
            'rooms': [{'backend': 'sonos', 'id': kitchen.uuid, 'slot': 0}],
        }) as stack, sync_playwright() as playwright:
            url = stack.start_webui()
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                page.goto(url + '/#speakers', wait_until='domcontentloaded')
                page.fill('#gate-password', 'BridgePass123!')
                page.fill('#gate-confirm', 'BridgePass123!')
                page.press('#gate-confirm', 'Enter')

                def save():
                    with page.expect_response(lambda r: r.url == url + '/api/speakers'
                                              and r.request.method == 'PUT') as response:
                        page.get_by_role('button', name='Save changes').click()
                    assert response.value.ok, response.value.text()
                    return response.value.request.post_data_json

                page.select_option('#library', 'sonos:' + kitchen.uuid)
                assert save()['source'] == 'sonos'
                assert stack.read_config()['music_menu']['library']['id'] == kitchen.uuid
                page.locator('.avail-toggle').uncheck()
                assert page.input_value('#library') == ''
                assert save()['library'] is None
                config = stack.read_config()
                assert config['rooms'] == []
                assert 'library' not in config.get('music_menu', {})
            finally:
                browser.close()
    finally:
        household.close()


@pytest.mark.fullstack
@pytest.mark.browser
@pytest.mark.parametrize('password_enabled', [False, True])
def test_open_installer_reloads_new_ui_after_restart(tmp_path, monkeypatch, password_enabled):
    from playwright.sync_api import sync_playwright

    with BridgeStack(work_dir=tmp_path, config={'backend': 'sonos', 'rooms': []}) as stack:
        data = webui.DataFile(stack.webui_data_path)
        bridge = webui.Bridge(stack.config_path, stack.state_path, stack.run_dir, stack.players_pid_file, data)
        auth = webui.Auth(data)
        if password_enabled:
            auth.set_password('BridgePass123!')
        else:
            auth.disable_password()
        bridge.bridge_update_job = {'status': 'restarting', 'percent': 100}
        monkeypatch.setattr(webui, 'ui_version', lambda: 'oldbuild')
        server = webui.Server(('127.0.0.1', 0), webui.make_handler(bridge, auth, print))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context()
                page = context.new_page()
                url = f'http://127.0.0.1:{server.server_port}/'
                if not password_enabled:
                    other = context.new_page()
                    other.goto(url + '#controllers')
                    other.wait_for_selector('#pair-controller')
                    page.bring_to_front()
                page.goto(url + '#bridge')
                if password_enabled:
                    page.fill('#gate-password', 'BridgePass123!')
                    page.click('#gate-submit')
                page.wait_for_selector('.bridge-software[data-updating]')
                assert page.locator('script[src$="app.js?v=oldbuild"]').count() == 1

                # Replace the running handler, including its in-memory sessions.
                bridge.bridge_update_job = {}
                monkeypatch.setattr(webui, 'ui_version', lambda: 'newbuild')
                server.RequestHandlerClass = webui.make_handler(bridge, webui.Auth(data), print)
                page.wait_for_selector('html[data-ui-version="newbuild"]', timeout=10000)
                page.wait_for_selector('#gate' if password_enabled else '.bridge-software')
                assert page.url.endswith('/#bridge')
                for name in ('app.js', 'app.css', 'controller.svg', 'favicon.svg'):
                    assert page.locator(f'[src$="{name}?v=newbuild"], [href$="{name}?v=newbuild"]').count()
                assert page.locator('#ui-update').is_hidden()
                if not password_enabled:
                    # Another tab can finish its work before taking the update.
                    other.bring_to_front()
                    other.wait_for_selector('#ui-update', timeout=10000)
                    assert other.locator('html').get_attribute('data-ui-version') == 'oldbuild'
                    other.click('#ui-update button')
                    other.wait_for_selector('html[data-ui-version="newbuild"]')
                    assert other.url.endswith('/#controllers')
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            bridge.close()


@pytest.mark.fullstack
@pytest.mark.browser
def test_preview_hands_off_to_ruffle_during_wasm_download(tmp_path):
    from playwright.sync_api import sync_playwright
    from test_controller_preview import build_movie

    with BridgeStack(work_dir=tmp_path, config={'backend': 'sonos', 'rooms': []}) as stack, sync_playwright() as pw:
        url = stack.start_webui()
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route('**/api/spotify/preview/*', lambda route: route.fulfill(json={
            'available': True, 'movie': '/test.swf', 'fonts': [], 'service_name': 'Spotify', 'smapi_url': '/api/test',
        }))
        page.route('**/test.swf', lambda route: route.fulfill(
            body=build_movie(), content_type='application/x-shockwave-flash'))
        # Hold the runtime download open so even a fast machine displays the splash.
        pending = []
        page.route('**/*.wasm', lambda route: pending.append(route))
        page.goto(url + '/#controllers')
        page.fill('#gate-password', 'BridgePass123!')
        page.fill('#gate-confirm', 'BridgePass123!')
        page.click('#gate-submit')
        with page.expect_request('**/*.wasm'):
            page.click('.hardware')
        splash = page.locator('.virtual .cr100-player #splash-screen')
        splash.wait_for()
        assert page.locator('.virtual .preview-status').is_hidden()
        pending[0].continue_()
        page.get_by_role('button', name='Restart', exact=True).wait_for()
        assert page.locator('.virtual .cr100-player').is_visible()
        assert splash.is_hidden()
        browser.close()


@pytest.mark.fullstack
@pytest.mark.browser
def test_webui_browser_full_user_journey(tmp_path: Path):
    """Drive the entire Web UI SPA in real Chromium across setup, all tabs, passwordless mode, tokens, and Swagger."""
    from playwright.sync_api import sync_playwright

    sonos = fake_sonos.FakeHousehold()
    kitchen = sonos.add('RINCON_E2E00000000101400', 'Kitchen', settings=True)
    sonos.add('RINCON_E2E00000000201400', 'Office', settings=True)

    ha_server = fake_ha.FakeHA([
        fake_ha.sonos_state('media_player.living_room', 'Living Room'),
    ])
    ha_url = f'http://127.0.0.1:{ha_server.port}'
    ha_token_file = tmp_path / 'ha-token'
    ha_token_file.write_text(fake_ha.TOKEN + '\n')

    stack = BridgeStack(
        work_dir=tmp_path / 'bridge',
        config={
            'backend': 'sonos',
            'sonos': {'hosts': [kitchen.base], 'follow_network': False},
            'home_assistant': {'url': ha_url, 'token_file': str(ha_token_file)},
            'rooms': [{'backend': 'sonos', 'id': 'RINCON_E2E00000000101400', 'name': 'Kitchen', 'slot': 0}],
            'radio': {'enabled': True, 'state_file': str(tmp_path / 'radio-state.json')},
            'alarms': {'enabled': True, 'state_file': str(tmp_path / 'alarms.sqlite3')},
            'smart_devices': True,
        },
        controllers=[
            {'mac': '00:0e:58:aa:bb:01', 'key': '00112233445566778899aabbccddeeff', 'aid': 1},
            {'mac': '00:0e:58:aa:bb:02', 'key': '112233445566778899aabbccddeeff00', 'aid': 2},
        ],
    )
    (stack.run_dir / 'leases').write_text(
        f'{int(time.time()) + 3600} 00:0e:58:aa:bb:01 192.168.69.51 SonosCR *\n'
        f'{int(time.time()) + 3600} 00:0e:58:aa:bb:02 192.168.69.52 SonosCR *\n'
    )
    (stack.run_dir / 'link.jsonl').write_text(
        json.dumps({'ts': time.time(), 'event': 'link_up', 'mac': '00:0e:58:aa:bb:01', 'rssi': -45}) + '\n'
    )

    try:
        base_url = stack.start_webui()
        host, port = '127.0.0.1', stack.webui_port

        # Verify app.js syntax cleanly via Node.
        res = subprocess.run(['node', '--check', 'tools/webui/app.js'], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

        # Security perimeter checks BEFORE auth:
        # 1. Invalid Host header rejected with 421.
        st, _, _ = _http_raw(host, port, 'GET', '/api/session', headers={'Host': 'evil.attacker.example:8080'})
        assert st == 421

        # 2. Public endpoints accessible without auth, security headers set.
        st, hdrs, body = _http_raw(host, port, 'GET', '/api/session', headers={'Host': f'{host}:{port}'})
        assert st == 200
        assert hdrs.get('X-Frame-Options') == 'DENY'
        assert hdrs.get('X-Content-Type-Options') == 'nosniff'
        sess = json.loads(body)
        assert sess.get('authenticated') is False and sess.get('password_set') is False

        # 3. Missing X-Bridge header on POST rejected with 403.
        st, _, _ = _http_raw(
            host, port, 'POST', '/api/setup',
            headers={'Host': f'{host}:{port}', 'Content-Type': 'application/json'},
            body=json.dumps({'password': 'BridgePassword123!'}).encode(),
        )
        assert st == 403

        # 4. /alarm-chime.wav is public and valid RIFF/WAVE.
        st, _, wav = _http_raw(host, port, 'GET', '/alarm-chime.wav', headers={'Host': f'{host}:{port}'})
        assert st == 200 and wav[:4] == b'RIFF' and wav[8:12] == b'WAVE'

        # 5. /api/v1/openapi.json is public and valid OpenAPI 3 JSON.
        st, _, spec_raw = _http_raw(host, port, 'GET', '/api/v1/openapi.json', headers={'Host': f'{host}:{port}'})
        assert st == 200
        spec = json.loads(spec_raw)
        assert '/controllers' in spec.get('paths', {})

        console_errors: list[str] = []
        page_errors: list[str] = []

        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={'width': 1280, 'height': 900})
            page = context.new_page()
            page.on('console', lambda m: console_errors.append(m.text) if m.type == 'error' else None)
            page.on('pageerror', lambda err: page_errors.append(str(err)))
            # Radio fetches its language directory on opening the tab. Keep
            # this browser journey independent of the live RadioTime service.
            page.route('**/api/radio/language-options', lambda route: route.fulfill(
                json={'languages': [{'id': 'l1', 'label': 'English'}]}))

            # 1. First-boot setup gate in real Chromium (submit via Enter / CR100 softkey).
            page.goto(base_url, wait_until='domcontentloaded')
            page.locator('#gate:not([hidden])').wait_for(timeout=10000)
            assert page.locator('#gate-confirm-row').is_visible()
            page.fill('#gate-password', 'BridgePass123!')
            page.fill('#gate-confirm', 'BridgePass123!')
            page.press('#gate-confirm', 'Enter')
            page.locator('#app:not([hidden])').wait_for(timeout=10000)

            # Filtering narrows the list without changing the saved selection. Moving a
            # room between filters must keep both the draft and the search term.
            page.set_viewport_size({'width': 360, 'height': 780})
            search = page.get_by_role('searchbox', name='Search rooms')
            search.fill('offICE')
            visible_rooms = page.locator('.room-list .line:visible .name')
            assert visible_rooms.all_text_contents() == ['Office']
            assert page.get_by_role('button', name='Save changes').is_disabled()
            page.click('[data-filter="hidden"]')
            office = page.get_by_role('checkbox', name='Office available to controllers')
            office.click()  # The row leaves the Hidden filter immediately.
            assert page.locator('.rooms .empty').is_visible()
            assert search.input_value() == 'offICE'
            page.click('[data-filter="shown"]')
            assert visible_rooms.all_text_contents() == ['Office']
            assert office.is_checked()
            search.clear()
            assert visible_rooms.all_text_contents() == ['Kitchen', 'Office']
            page.get_by_role('button', name='Undo changes').click()
            page.wait_for_selector('[data-filter="all"][aria-pressed="true"]')
            assert not office.is_checked()

            # Use the mobile menu and check that pairing is reachable before controller details.
            page.click('#menu-toggle')
            page.click('nav.menu a[data-view="controllers"]')
            page.wait_for_selector('.controller')
            assert not page.locator('nav.menu').is_visible()
            assert page.locator('#pair-controller').bounding_box()['y'] < page.locator('.controller').first.bounding_box()['y']
            # The page wallpaper used to repeat inside each controller, stretching
            # the card to a full viewport and leaving a large gap below its settings.
            for width, height in [(360, 780), (1280, 900)]:
                page.set_viewport_size({'width': width, 'height': height})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                card = page.locator('.controller').first
                assert card.evaluate("el => getComputedStyle(el).backgroundColor") == 'rgba(255, 255, 255, 0.56)'
                assert card.evaluate("el => getComputedStyle(el).backdropFilter") == 'blur(9px)'
                body = card.locator('.controller-body')
                assert body.evaluate("el => getComputedStyle(el).backgroundImage") == 'none'
                assert body.evaluate("el => getComputedStyle(el).backgroundColor") == 'rgba(0, 0, 0, 0)'
                bounds = card.bounding_box()
                settings = card.locator('.settings-list').bounding_box()
                assert 0 <= bounds['y'] + bounds['height'] - settings['y'] - settings['height'] < 24
                assert page.locator('#softkeys').bounding_box()['y'] >= bounds['y'] + bounds['height']

            # 2. Visit every SPA tab and verify clean rendering without JS errors.
            for tab in ('speakers', 'controllers', 'spotify', 'music-services', 'radio', 'alarms', 'source', 'bridge'):
                page.click(f'nav.menu a[data-view="{tab}"]')
                page.wait_for_timeout(350)
                view_text = page.locator('#view').inner_text()
                assert view_text.strip(), f'Tab {tab} rendered empty view'
                if tab == 'radio':
                    page.locator('#view option[value="l1"]').wait_for(state='attached', timeout=5000)

            # 3. Verify legacy #home-assistant hash renders the Speaker Source view.
            page.goto(base_url + '/#home-assistant', wait_until='domcontentloaded')
            page.wait_for_timeout(350)
            assert 'home assistant' in page.locator('#view').inner_text().lower() or 'speaker source' in page.locator('#view').inner_text().lower()

            # 4. Create a Controller API token and verify /api/v1/controllers + 415 check.
            created = page.evaluate("""async () => {
                const r = await fetch('/api/controller-api-tokens', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({name: 'E2E Test Token'})
                });
                return {status: r.status, body: await r.json()};
            }""")
            assert created['status'] == 200, created
            api_token = created['body']['token']
            token_id = created['body'].get('id') or (created['body'].get('item') or {}).get('id')
            assert api_token.startswith('cr100_') and token_id

            st, _, raw = _http_raw(
                host, port, 'GET', '/api/v1/controllers',
                headers={'Host': f'{host}:{port}', 'Authorization': f'Bearer {api_token}'},
            )
            assert st == 200
            ctrls = json.loads(raw)['controllers']
            assert {c['mac'] for c in ctrls} == {'00:0e:58:aa:bb:01', '00:0e:58:aa:bb:02'}

            st, _, _ = _http_raw(
                host, port, 'POST', '/api/v1/controllers/00:0e:58:aa:bb:01/remote',
                headers={'Host': f'{host}:{port}', 'Authorization': f'Bearer {api_token}'},
                body=b'{"action":"wake"}',
            )
            assert st == 415

            # 5. Load Swagger UI in Chromium and verify OpenAPI docs render.
            swagger_page = context.new_page()
            swagger_page.goto(base_url + '/swagger/', wait_until='networkidle')
            swagger_page.locator('.swagger-ui').wait_for(timeout=10000)
            assert 'controllers' in swagger_page.locator('.swagger-ui').inner_text().lower()
            swagger_page.close()

            # 6. Switch speaker source Sonos -> HA -> Sonos via browser session & test HA connection.
            sw_ha = page.evaluate("""async () => {
                const r = await fetch('/api/source', {
                    method: 'PUT',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({source: 'ha'})
                });
                return {status: r.status, body: await r.json()};
            }""")
            assert sw_ha['status'] == 200, sw_ha
            assert stack.read_config()['backend'] == 'ha'

            ha_test = page.evaluate("""async (url) => {
                const r = await fetch('/api/home-assistant/test', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({url})
                });
                return {status: r.status, body: await r.json()};
            }""", ha_url)
            assert ha_test['status'] == 200 and ha_test['body']['ok'] is True, ha_test

            sw_sonos = page.evaluate("""async () => {
                const r = await fetch('/api/source', {
                    method: 'PUT',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({source: 'sonos'})
                });
                return {status: r.status, body: await r.json()};
            }""")
            assert sw_sonos['status'] == 200, sw_sonos
            assert stack.read_config()['backend'] == 'sonos'

            # 7. Test password-disabled mode (commit abce5c2) and re-enabling password.
            dis = page.evaluate("""async () => {
                const r = await fetch('/api/password', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({current: 'BridgePass123!', disable: true})
                });
                return {status: r.status, body: await r.json()};
            }""")
            assert dis['status'] == 200, dis

            anon_ctx = browser.new_context()
            anon_page = anon_ctx.new_page()
            anon_page.goto(base_url, wait_until='domcontentloaded')
            anon_page.locator('#app:not([hidden])').wait_for(timeout=10000)
            assert anon_page.locator('#gate').is_hidden()

            reen = anon_page.evaluate("""async () => {
                const r = await fetch('/api/password', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({password: 'NewBridgePass999!'})
                });
                return {status: r.status, body: await r.json()};
            }""")
            assert reen['status'] == 200, reen
            anon_ctx.close()

            # 8. Revoke Controller API token and confirm 401.
            page.evaluate("""async () => {
                await fetch('/api/login', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body: JSON.stringify({password: 'NewBridgePass999!'})
                });
            }""")
            rev = page.evaluate("""async (tid) => {
                const r = await fetch(`/api/controller-api-tokens/${tid}/revoke`, {
                    method: 'POST',
                    headers: {'X-Bridge': '1'}
                });
                return r.status;
            }""", token_id)
            assert rev == 200

            st, _, _ = _http_raw(
                host, port, 'GET', '/api/v1/controllers',
                headers={'Host': f'{host}:{port}', 'Authorization': f'Bearer {api_token}'},
            )
            assert st == 401

            # 9. Verify login rate limiting (5 failures -> 429 on 6th).
            for attempt in range(5):
                st, _, _ = _http_raw(
                    host, port, 'POST', '/api/login',
                    headers={'Host': f'{host}:{port}', 'Content-Type': 'application/json', 'X-Bridge': '1'},
                    body=json.dumps({'password': f'wrong-pass-{attempt}'}).encode(),
                )
                assert st == 401
            st, _, _ = _http_raw(
                host, port, 'POST', '/api/login',
                headers={'Host': f'{host}:{port}', 'Content-Type': 'application/json', 'X-Bridge': '1'},
                body=json.dumps({'password': 'NewBridgePass999!'}).encode(),
            )
            assert st == 429

            browser.close()

        assert not page_errors, f'Uncaught page errors in Web UI: {page_errors}'
        assert not console_errors, f'Console errors in Web UI: {console_errors}'
    finally:
        stack.stop()
        ha_server.close()
        sonos.close()


@pytest.mark.fullstack
def test_webui_controller_network_block_and_controller_remote_udp_protocol(tmp_path: Path):
    """Verify CR100_NETWORK (192.168.69.0/24) IP block AND real RCV1 HMAC-SHA256 ControllerRemote UDP protocol."""
    assert ipaddress.ip_address('192.168.69.50') in webui.CR100_NETWORK
    assert ipaddress.ip_address('192.168.4.38') not in webui.CR100_NETWORK

    # Test ControllerRemote.response() & execute() end-to-end with signed RCV1 binary packets!
    key1 = '00112233445566778899aabbccddeeff'
    mac1 = '00:0e:58:cc:00:01'
    state = {
        'household': 'Sonos_REMOTE_E2E',
        'bssid': '02:00:00:00:00:80',
        'freq': 2412,
        'controllers': [{'mac': mac1, 'key': key1, 'aid': 1}],
    }
    stop_evt = threading.Event()
    remote = controller_remote.ControllerRemote(lambda: state, stop_evt, lambda *_a: None, timeout=3.0)

    # 1. Controller polls with signed 'P' packet -> idle RCV1C (code=0) ack and remote marks controller supported!
    poll_pkt = build_remote_packet(key_hex=key1, kind=b'P', seq=1)
    idle_reply = remote.response(poll_pkt)
    assert idle_reply is not None and parse_remote_packet(idle_reply, key1)['code'] == 0
    assert remote.supported(mac1) is True

    # 2. Controller announces update-prompt capability with 'U' packet.
    upd_pkt = build_remote_packet(key_hex=key1, kind=b'U', seq=2)
    remote.response(upd_pkt)
    assert remote.supports_update_prompt(mac1) is True

    # 3. Execute 'rooms' command from background thread while controller polls & acks!
    outcome = {}

    def run_exec():
        try:
            outcome['res'] = remote.execute(mac1, 'rooms')
        except Exception as exc:
            outcome['err'] = exc

    t = threading.Thread(target=run_exec, daemon=True)
    t.start()
    time.sleep(0.1)

    # Controller polls -> receives signed 'C' command packet!
    cmd_wire = remote.response(build_remote_packet(key_hex=key1, kind=b'P', seq=3))
    assert cmd_wire is not None
    parsed = parse_remote_packet(cmd_wire, key1)
    assert parsed['kind'] == b'C' and parsed['code'] == controller_remote.ACTIONS['rooms']

    # Controller acknowledges with status=1 (OK)!
    remote.response(
        build_remote_packet(key_hex=key1, kind=b'P', seq=4, cmd_id=parsed['cmd_id'], status=1),
    )
    t.join(timeout=3.0)
    assert 'err' not in outcome and outcome.get('res') is not None

    # 4. Tampered HMAC packet MUST be silently dropped!
    bad_pkt = bytearray(build_remote_packet(key_hex=key1, kind=b'P', seq=5))
    bad_pkt[-1] ^= 0xFF
    assert remote.response(bytes(bad_pkt)) is None
