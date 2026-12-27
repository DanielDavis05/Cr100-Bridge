"""Authenticated firmware upload, review, arm and cancellation over real HTTP."""
import http.client
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import online_updates
import webui
from test_online_updates import build_test_cramfs, build_test_descriptor, build_test_movie, build_test_package


CR1 = '00:0e:58:01:02:03'
CR2 = '00:0e:58:04:05:06'


class FirmwareHttp(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'backend': 'sonos', 'rooms': [],
            'controllers': {CR1: {'name': 'Living controller'}, CR2: {'name': 'Kitchen controller'}}}))
        state = self.root / 'state.json'
        state.write_text(json.dumps({'controllers': [{'mac': CR1, 'key': '01' * 16}, {'mac': CR2, 'key': '02' * 16}]}))
        self.bridge = webui.Bridge(self.config, state, None, self.root / 'pid',
            webui.DataFile(self.root / 'webui.json'), log=lambda _: None)
        self.addCleanup(self.bridge.close)
        self.bridge._firmware_catalog._auto_refresh = False
        self.bridge.sonos_known = lambda: {'error': None, 'zones': []}
        self.ips = {CR1: '192.168.69.50', CR2: '192.168.69.51'}
        self.bridge.leases = lambda: self.ips
        self.bridge.link_status = lambda: {'running': True, 'events': [], 'stations': {
            mac: {'last_heard_s': 0} for mac in self.ips}}
        with patch('webui.read_cr100_status', side_effect=[{'firmware': '24.1-75101'}, {'firmware': '25.2-50130'}]):
            self.bridge.refresh_details()
        self.auth = webui.Auth(self.bridge.data)
        self.cookie = webui.SESSION_COOKIE + '=' + self.auth.new_session()
        self.server = webui.Server(('127.0.0.1', 0), webui.make_handler(self.bridge, self.auth, lambda _: None))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        _, modulus = build_test_package()
        signer = patch.object(online_updates, 'VENDOR_MODULUS', modulus)
        signer.start()
        self.addCleanup(signer.stop)
        self.path = '/api/controllers/' + CR1 + '/firmware'

    def firmware(self, version=(25, 2, 50130), model=2):
        return build_test_package(version=version, model=model)[0]

    def call(self, method, path, body=None, *, authenticated=True, csrf=True, headers=None):
        request_headers = {}
        if authenticated:
            request_headers['Cookie'] = self.cookie
        if csrf:
            request_headers['X-Bridge'] = '1'
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            request_headers['Content-Type'] = 'application/json'
        request_headers.update(headers or {})
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body, request_headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def upload(self, data=None, path=None, **options):
        return self.call('POST', path or self.path, self.firmware() if data is None else data,
            headers={'Content-Type': 'application/octet-stream', 'X-Firmware-Name': 'misleading-99.9.upd'}, **options)

    @staticmethod
    def review(response):
        """Use exactly the selection returned to this viewer, never a fresh server-side lookup."""
        return {key: response['firmware'][key] for key in ('selection_id', 'sha256')}

    def test_bridge_update_checks_and_installs_only_the_reviewed_target(self):
        target = 'b' * 40
        current = 'a' * 40
        self.root.joinpath('build-info.json').write_text(json.dumps({'version': 'v1', 'commit': current}))
        updater = Mock(current_root=self.root)
        updater.channel_status.return_value = {'repo': 'Sample/Bridge', 'branch': 'main',
                                               'channel': 'release', 'return_to_release': False}
        updater.check_for_update.return_value = {'available': True, 'target_commit': target}
        updater.activation_status.return_value = None
        self.bridge._bridge_release_updater = updater
        started, proceed, restart = (threading.Event() for _ in range(3))
        self.addCleanup(proceed.set)

        def download(token, offer, progress):
            progress(25)
            started.set()
            if not proceed.wait(3):
                raise TimeoutError('Test did not release the download')

        updater.download.side_effect = download
        updater.schedule_restart.side_effect = restart.set
        check_url, install_url = '/api/bridge/check-update', '/api/bridge/install-update'
        self.assertEqual(self.call('GET', '/api/bridge', authenticated=False)[0], 401)
        self.assertEqual(self.call('POST', check_url, {}, csrf=False)[0], 403)
        self.assertEqual(self.call('POST', install_url, {'target_commit': target}, csrf=False)[0], 403)
        self.assertEqual(self.call('POST', check_url, {})[0], 409)
        self.bridge.managed = True
        self.assertEqual(self.call('GET', '/api/bridge')[1]['build']['commit'], current)
        self.assertEqual(self.call('POST', check_url, {})[1]['target_commit'], target)
        self.assertEqual(self.call('POST', install_url, {'target_commit': current})[0], 409)
        self.assertEqual(self.call('POST', install_url, {'target_commit': target})[0], 200)
        self.assertTrue(started.wait(2))
        self.assertEqual(self.call('GET', '/api/bridge')[1]['update']['percent'], 25)
        self.assertEqual(self.call('POST', install_url, {'target_commit': target})[0], 409)
        proceed.set()
        self.assertTrue(restart.wait(2))
        self.assertEqual(self.call('GET', '/api/bridge')[1]['update']['status'], 'restarting')
        updater.install.assert_called_once()
        token = updater.install.call_args.args[0]
        updater.activation_status.assert_called_with(token)
        receipt = {'token': token, 'origin': 'web', 'target_commit': target, 'percent': 100, 'status': 'failed'}
        # Ignore a different activation even when it has the same commit.
        for mismatch in ({'token': 'other'}, {'origin': 'controller'}, {'target_commit': current}):
            updater.activation_status.return_value = {**receipt, **mismatch}
            self.assertEqual(self.call('GET', '/api/bridge')[1]['update']['status'], 'restarting')
        updater.activation_status.return_value = {**receipt, 'error': 'Restart failed'}
        # Retry without an intervening read. The busy check must see the failure.
        restart.clear()
        self.assertEqual(self.call('POST', install_url, {'target_commit': target})[0], 200)
        self.assertTrue(restart.wait(2))
        second = updater.install.call_args.args[0]
        self.assertNotEqual(second, token)
        updater.activation_status.return_value = {**receipt, 'token': second, 'status': 'completed'}
        status, result = self.call('GET', '/api/bridge')
        self.assertEqual(status, 200, result)
        self.assertEqual(result['update'], {'status': 'completed', 'percent': 100, 'target_commit': target})
        updater.activation_status.assert_called_with(second)
        self.assertNotIn(second, json.dumps(result))

    def test_managed_startup_initializes_recovery_before_the_first_http_request(self):
        self.bridge.managed = True
        with (patch('bridge_updater.BridgeReleaseUpdater') as make_updater,
              patch('webui.threading.Thread'), patch.object(self.bridge.remote, 'start')):
            self.bridge.start()
            make_updater.assert_called_once_with(self.config)
            self.assertIs(self.bridge.bridge_release_updater(), make_updater.return_value)
            make_updater.assert_called_once()

    def test_restarted_web_process_follows_only_its_web_activation_and_reports_failure(self):
        updater = Mock(current_root=self.root)
        updater.channel_status.return_value = {}
        updater.check_for_update.return_value = {'available': False}
        self.bridge._bridge_release_updater = updater
        self.bridge.managed = True
        token, target = 'private-job-token', 'c' * 40
        receipt = {'token': token, 'origin': 'web', 'target_commit': target,
                   'status': 'restarting', 'percent': 100, 'private': 'not-for-http'}
        updater.activation_status.return_value = {**receipt, 'origin': 'controller'}
        self.assertEqual(self.call('GET', '/api/bridge')[1]['update'], {})
        updater.activation_status.return_value = receipt
        url = '/api/bridge/update-channel'
        self.assertEqual(self.call('PUT', url, {'channel': 'dev'})[0], 409)
        updater.activation_status.assert_called_with()
        updater.set_channel.assert_not_called()
        status, result = self.call('GET', '/api/bridge')
        self.assertEqual(status, 200, result)
        self.assertEqual(result['update'], {'status': 'restarting', 'percent': 100, 'target_commit': target})
        updater.activation_status.assert_called_with(token)
        updater.activation_status.return_value = {**receipt, 'status': 'failed', 'error': 'Rollback for ' + token}
        self.assertEqual(self.call('PUT', url, {'channel': 'dev'})[0], 200)
        updater.set_channel.assert_called_once_with('dev', after_merge=False)
        status, result = self.call('GET', '/api/bridge')
        self.assertEqual(status, 200, result)
        self.assertEqual(result['update']['status'], 'failed')
        self.assertIn('Rollback', result['update']['error'])
        self.assertNotIn(token, json.dumps(result))
        self.assertNotIn('not-for-http', json.dumps(result))

    def test_update_channel_requires_admin_and_checks_the_new_source(self):
        from bridge_updater import BridgeReleaseUpdater

        commit = 'b' * 40
        self.root.joinpath('build-info.json').write_text(json.dumps({'version': 'master', 'commit': commit}))
        updater = BridgeReleaseUpdater(self.config, current_root=self.root, install_root=self.root / 'install')
        updater._github_json = Mock(return_value=[{'sha': commit}])
        self.bridge._bridge_release_updater = updater
        url = '/api/bridge/update-channel'
        self.assertEqual(self.call('PUT', url, {'channel': 'dev'}, authenticated=False)[0], 401)
        self.assertEqual(self.call('PUT', url, {'channel': 'dev'}, csrf=False)[0], 403)
        self.assertEqual(self.call('PUT', url, {'channel': 'dev'})[0], 409)
        self.bridge.managed = True
        self.assertEqual(self.call('PUT', url, {'channel': 'other'})[0], 400)
        status, offer = self.call('PUT', url, {'channel': 'dev'})
        self.assertEqual((status, offer['channel'], offer['branch'], offer['available']), (200, 'dev', 'dev', False))
        updater._github_json.assert_called_once_with('DanielDavis05/Cr100-Bridge', 'commits?per_page=1&sha=dev')
        self.assertEqual(self.call('GET', '/api/bridge')[1]['channel'], 'dev')

    def test_cached_firmware_identity_is_shared_with_remote_status(self):
        now = [1000]
        manager = self.bridge.updates()
        manager.clock = lambda: now[0]
        marker, release = next(iter(online_updates.KNOWN_CFW_BUILDS.items()))
        manager.report_build(CR1, marker, '25.2-50130')
        now[0] += online_updates.LIVE_CFW_TTL
        controllers = self.call('GET', '/api/controllers')[1]['controllers']
        identity = next(row['firmware_identity'] for row in controllers if row['mac'] == CR1)
        remote = self.call('GET', '/api/controllers/' + CR1 + '/remote')[1]
        self.assertEqual(remote['firmware_identity'], identity)
        self.assertEqual((identity['classification'], identity['release'], identity['fresh']), ('custom', release, False))
        self.assertFalse(remote['ready'])
        self.assertEqual(self.call('GET', self.path)[1]['firmware_identity'], identity)

    def test_web_panel_distinguishes_uploaded_release_from_installed_release(self):
        marker = 'cfw3:' + 'b2' * 32
        descriptor, modulus = build_test_descriptor(marker, 'R117')
        movie = build_test_movie(marker + '\x00' + descriptor)
        package, _ = build_test_package(rootfs=build_test_cramfs(movie))
        # The custom fixture does not have a vendor signature.
        package = package[:-1] + bytes([package[-1] ^ 1])
        with patch.object(online_updates, '_CFW_MODULUS', modulus):
            code, upload = self.upload(package)
            self.assertEqual(code, 200, upload)
            self.assertEqual(upload['firmware']['cfw_release'], 'R117')
            self.assertEqual(upload['firmware_identity']['classification'], 'stock')
            self.bridge.updates().report_release(CR2, descriptor)
            code, response = self.call('GET', '/api/controllers')
            self.assertEqual(code, 200, response)
            identities = {row['mac']: row['firmware_identity'] for row in response['controllers']}
            self.assertIsNone(identities[CR1]['release'])
            self.assertEqual(identities[CR2]['release'], 'R117')

    def test_withdrawn_firmware_requires_direct_upload_and_warns_before_offer(self):
        import datetime as dt
        from firmware_catalog import FirmwareCatalog
        from test_firmware_catalog import make_keypair, make_manifest, sign_manifest

        data = self.firmware()
        key, public = make_keypair()
        responses = {}
        def publish(revision, withdrawn):
            raw, sig = sign_manifest(key, make_manifest(data, revision=revision, withdrawn=withdrawn))
            responses.update({'manifest.json': raw, 'manifest.json.sig': sig,
                              'cr100-custom-4.3.2-r30.upd': data})
        self.bridge._firmware_catalog = FirmwareCatalog(
            self.root / 'firmware-catalog', public_key_pem=public,
            fetcher=lambda url, *_: responses[url.rsplit('/', 1)[1]],
            now=lambda: dt.datetime(2026, 12, 21, tzinfo=dt.timezone.utc), auto_refresh=False)
        publish(10, False)
        code, latest = self.call('POST', self.path + '/latest', {})
        self.assertEqual(code, 200)
        code, armed = self.call('POST', self.path + '/install', self.review(latest))
        self.assertTrue(armed['firmware']['armed'])
        publish(11, True)
        self.assertEqual(self.call('POST', self.path + '/latest', {})[0], 404)
        self.assertIsNone(self.bridge.updates().selection(CR1))
        self.assertEqual(self.call('POST', self.path + '/install', self.review(armed))[0], 409)
        file = self.bridge.bridge_firmware_path()
        file.parent.mkdir()
        file.write_bytes(data)
        self.assertEqual(self.call('POST', self.path + '/bridge-package', {})[0], 409)
        code, result = self.upload(data)
        self.assertEqual(code, 200, result)
        self.assertIn('R30 was withdrawn', result['firmware']['withdrawal_warning'])
        self.assertIn('withdrawal_warning', self.call('GET', '/api/updates')[1]['controllers'][CR1])
        self.assertTrue(self.call('POST', self.path + '/install', self.review(result))[1]['firmware']['armed'])
        self.assertIsNotNone(self.bridge.updates().selection(CR1))
        self.assertNotIn('withdrawal_warning', self.upload(self.firmware((24, 1, 75101)))[1]['firmware'])

    def test_bridge_package_uses_normal_review_and_requires_authenticated_paired_controller(self):
        path = self.path + '/bridge-package'
        self.assertEqual(self.call('POST', path, {})[0], 404)
        firmware = self.root / 'firmware' / 'controller.upd'
        firmware.parent.mkdir()
        firmware.write_bytes(self.firmware())
        self.assertEqual(self.call('POST', path, {}, authenticated=False)[0], 401)
        self.assertEqual(self.call('POST', path, {}, csrf=False)[0], 403)
        self.assertEqual(self.call('POST', path.replace(CR1, '00:11:22:33:44:55'), {})[0], 404)
        self.assertTrue(self.call('GET', '/api/controllers')[1]['controllers'][0]['bridge_firmware_available'])
        code, reviewed = self.call('POST', path, {})
        self.assertEqual(code, 200, reviewed)
        self.assertEqual(reviewed['firmware']['status'], 'staged')
        self.assertFalse(reviewed['firmware']['armed'])
        self.assertIsNone(self.bridge.updates().selection(CR1, '24.1-75101'))
        firmware.write_bytes(b'invalid')
        self.assertEqual(self.call('POST', path, {})[0], 400)
        self.assertEqual(self.bridge.updates().status(CR1)['sha256'], reviewed['firmware']['sha256'])

    def test_upload_reviews_embedded_version_and_install_defaults_to_manual_prompt(self):
        before = self.config.read_bytes()
        code, result = self.upload()
        self.assertEqual(code, 200, result)
        self.assertEqual(result['current_version'], '24.1-75101')
        self.assertEqual(result['firmware']['version'], '25.2-50130')
        self.assertEqual(result['firmware']['status'], 'staged')
        self.assertFalse(result['firmware']['armed'])
        self.assertFalse(result['firmware']['force_prompt'])
        manager = self.bridge.updates()
        self.assertIsNone(manager.selection(CR1, '24.1-75101'))
        code, result = self.call('POST', self.path + '/install', self.review(result))
        self.assertEqual(code, 200, result)
        self.assertTrue(result['firmware']['armed'])
        self.assertFalse(result['firmware']['force_prompt'])
        self.assertIsNotNone(manager.selection(CR1, '24.1-75101'))
        self.assertEqual(manager.status(CR2)['status'], 'none')
        self.assertEqual(self.config.read_bytes(), before)

    def test_forced_prompt_and_cancel_clear_stage_selection_and_temporary_floor(self):
        code, staged = self.upload()
        self.assertEqual(code, 200)
        code, result = self.call('POST', self.path + '/install', {**self.review(staged), 'force': True})
        self.assertEqual(code, 200, result)
        self.assertTrue(result['firmware']['force_prompt'])
        manager = self.bridge.updates()
        self.assertNotEqual(manager.compatibility_floor(CR1), '1.0-00000')
        code, result = self.call('POST', self.path + '/cancel', self.review(result))
        self.assertEqual(code, 200, result)
        self.assertEqual(result['firmware']['status'], 'cancelled')
        self.assertFalse(result['firmware']['armed'])
        self.assertFalse(result['firmware']['force_prompt'])
        self.assertIsNone(manager.selection(CR1, '24.1-75101'))
        self.assertEqual(manager.compatibility_floor(CR1), '1.0-00000')

    def test_offer_last_day_and_can_be_cancelled_during_download_tracking(self):
        manager = self.bridge.updates()
        now = 1_800_000_000
        manager.clock = lambda: now
        code, staged = self.upload()
        self.assertEqual(code, 200)
        code, result = self.call('POST', self.path + '/install', self.review(staged))
        self.assertEqual(code, 200, result)
        self.assertEqual(result['firmware']['expires_at'], now + 24 * 60 * 60)

        now += 24 * 60 * 60 - 1
        token = manager.selection(CR1)['token']
        tracking = manager.controller_started(token, CR1)
        self.assertEqual(tracking['expires_at'], now + 30 * 60)
        code, result = self.call('POST', self.path + '/cancel', self.review(result))
        self.assertEqual(code, 200, result)
        self.assertEqual(result['firmware']['status'], 'cancelled')
        self.assertIsNone(manager.selection(CR1))
        with self.assertRaises(online_updates.UpdateError):
            manager.authorize_download(token, CR1)

    def test_authentication_csrf_and_controller_identity_checked_before_staging(self):
        self.assertEqual(self.upload(authenticated=False)[0], 401)
        self.assertEqual(self.upload(csrf=False)[0], 403)
        self.assertEqual(self.upload(path='/api/controllers/00:11:22:33:44:55/firmware')[0], 404)
        self.assertIsNone(self.bridge._online_update_management)
        for method, path, payload in [('GET', self.path, None), ('GET', '/api/updates', None),
                ('POST', self.path + '/install', {}), ('POST', self.path + '/cancel', {})]:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, payload, authenticated=False)[0], 401)
        self.assertFalse((self.root / 'controller-updates').exists())

    def test_wrong_model_and_malformed_upload_preserve_existing_staged_package(self):
        self.assertEqual(self.upload()[0], 200)
        before = self.bridge.updates().status(CR1)
        for payload in (self.firmware(model=1), b'not firmware'):
            with self.subTest(size=len(payload)):
                code, result = self.upload(payload)
                self.assertEqual(code, 400, result)
                self.assertTrue(result['error'])
                self.assertEqual(self.bridge.updates().status(CR1), before)

    def test_unverified_firmware_requires_consent_and_is_deliverable_after_consent(self):
        data = self.firmware()
        modified = bytearray(data)
        modified[-1] ^= 1
        for payload in (bytes(modified), data[:-144]):
            with self.subTest(unsigned=len(payload) < len(data)):
                code, uploaded = self.upload(payload)
                self.assertEqual(code, 200, uploaded)
                firmware = uploaded['firmware']
                self.assertFalse(firmware['signature_valid'])
                self.assertTrue(firmware['signature_warning'])
                self.assertFalse(firmware['armed'])
                for consent, identity, expected in [(False, firmware['sha256'], 409),
                        ('yes', firmware['sha256'], 400), (True, None, 409),
                        (True, '0' * 64, 409), (True, firmware['sha256'], 200)]:
                    code, result = self.call('POST', self.path + '/install',
                        {**self.review(uploaded), 'allow_unverified': consent, 'sha256': identity})
                    self.assertEqual(code, expected, result)
                manager = self.bridge.updates()
                selection = manager.selection(CR1)
                self.assertEqual(manager.authorize_download(selection['token'], CR1).read_bytes(), payload)
                # The persisted consent survives a manager restart.
                restarted = online_updates.UpdateManager(self.config)
                self.assertEqual(restarted.authorize_download(selection['token'], CR1).read_bytes(), payload)
                stored = restarted.authorize_download(selection['token'], CR1)
                changed = bytearray(payload)
                changed[100] ^= 1
                stored.write_bytes(changed)
                with self.assertRaises(online_updates.UpdateError):
                    restarted.authorize_download(selection['token'], CR1)
                manager.cancel_controller(CR1)

    def test_stream_metadata_limits_and_content_type_rejected_before_read(self):
        for headers, expected in [({'Content-Length': str(webui.FIRMWARE_BODY_LIMIT + 1)}, 413),
                ({'Content-Length': '-1'}, 400), ({'Content-Length': 'x'}, 400),
                ({'Content-Length': '1' * 5000}, 400), ({'Content-Length': '0'}, 400),
                ({'Content-Length': '1', 'Content-Type': 'application/json'}, 415),
                ({'Content-Length': '1', 'Transfer-Encoding': 'chunked'}, 400)]:
            with self.subTest(headers=headers):
                value = {'Content-Type': 'application/octet-stream', 'X-Firmware-Name': 'firmware.upd', **headers}
                code, result = self.call('POST', self.path, b'', headers=value)
                self.assertEqual(code, expected, result)
        self.assertIsNone(self.bridge._online_update_management)

    def test_missing_length_and_truncated_upload_return_explicit_errors(self):
        for length, payload, expected in [(None, b'', 411), (100, b'short', 400)]:
            connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
            try:
                connection.putrequest('POST', self.path)
                for key, value in [('Cookie', self.cookie), ('X-Bridge', '1'),
                                   ('Content-Type', 'application/octet-stream')]:
                    connection.putheader(key, value)
                if length is not None:
                    connection.putheader('Content-Length', str(length))
                connection.endheaders(payload)
                if length is not None:
                    connection.sock.shutdown(socket.SHUT_WR)
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, expected, result)
            finally:
                connection.close()
        self.assertIsNone(self.bridge._online_update_management)

    def test_install_json_framing_and_body_limit_rejected_before_arming(self):
        self.assertEqual(self.upload()[0], 200)
        for headers, expected in [({'Content-Length': '-1'}, 400),
                ({'Content-Length': 'invalid'}, 400), ({'Content-Length': '1' * 5000}, 400),
                ({'Content-Length': str(webui.BODY_LIMIT + 1)}, 413),
                ({'Content-Length': '0', 'Transfer-Encoding': 'chunked'}, 400)]:
            with self.subTest(headers=headers):
                code, result = self.call('POST', self.path + '/install', b'', headers=headers)
                self.assertEqual(code, expected, result)
                self.assertFalse(self.bridge.updates().status(CR1)['armed'])
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.putrequest('POST', self.path + '/install')
            connection.putheader('Cookie', self.cookie)
            connection.putheader('X-Bridge', '1')
            connection.putheader('Content-Length', '0')
            connection.putheader('Content-Length', '0')
            connection.endheaders()
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, 400, result)
            self.assertFalse(self.bridge.updates().status(CR1)['armed'])
        finally:
            connection.close()

    def test_install_rejects_nonboolean_force_but_allows_same_version(self):
        code, staged = self.upload()
        self.assertEqual(code, 200)
        code, result = self.call('POST', self.path + '/install', {**self.review(staged), 'force': 'yes'})
        self.assertEqual(code, 400)
        self.assertIn('true or false', result['error'])
        self.bridge.details[CR1]['firmware'] = '25.2-50130'
        code, result = self.call('POST', self.path + '/install', self.review(staged))
        self.assertEqual(code, 200, result)
        self.assertTrue(result['firmware']['armed'])
        self.assertIsNotNone(self.bridge.updates().selection(CR1, '25.2-50130'))

    def test_show_prompt_dispatches_only_for_the_armed_reviewed_package(self):
        code, uploaded = self.upload()
        self.assertEqual(code, 200, uploaded)
        review = self.review(uploaded)
        with patch.object(self.bridge.remote, 'show_update_prompt') as show:
            self.assertEqual(self.call('POST', self.path + '/prompt', review)[0], 409)
            code, armed = self.call('POST', self.path + '/install', review)
            self.assertEqual(code, 200)
            self.assertNotEqual(self.review(armed)['selection_id'], review['selection_id'])
            self.assertEqual(self.call('POST', self.path + '/prompt', review)[0], 409)
            self.assertEqual(self.call('POST', self.path + '/prompt', {**self.review(armed), 'sha256': '0' * 64})[0], 409)
            self.assertEqual(self.call('POST', self.path + '/prompt', self.review(armed))[0], 200)
            show.assert_called_once_with(CR1)
        self.assertEqual(self.bridge.updates().floor(CR1), '1.0-00000')
        self.assertTrue(self.bridge.updates().status(CR1)['armed'])

    def test_global_status_is_read_only_and_does_not_expose_package_paths_or_tokens(self):
        empty = self.call('GET', self.path)[1]['firmware']
        self.assertEqual((empty['status'], empty['selection_id']), ('none', None))
        code, staged = self.upload()
        self.assertEqual(code, 200)
        code, result = self.call('GET', '/api/updates')
        self.assertEqual(code, 200)
        self.assertEqual(result['bridge']['mode'], 'stub')
        self.assertFalse(result['bridge']['automatic_installation'])
        self.assertEqual(result['controllers'][CR1]['version'], '25.2-50130')
        self.assertNotIn('token', result['controllers'][CR1])
        self.assertNotIn('stored_name', result['controllers'][CR1])
        self.assertFalse(result['controllers'][CR1]['armed'])
        self.assertEqual(result['controllers'][CR1]['selection_id'], staged['firmware']['selection_id'])
        self.assertEqual(self.review(self.call('GET', self.path)[1]), self.review(staged))

    def test_old_or_missing_selection_cannot_change_an_identical_armed_replacement(self):
        package = self.firmware()
        _, first = self.upload(package)
        _, replacement = self.upload(package)
        self.assertEqual(first['firmware']['sha256'], replacement['firmware']['sha256'])
        self.assertNotEqual(self.review(first), self.review(replacement))
        code, armed = self.call('POST', self.path + '/install', {**self.review(replacement), 'force': True})
        self.assertEqual(code, 200, armed)
        manager = self.bridge.updates()
        token = manager.selection(CR1)['token']
        self.assertTrue(armed['firmware']['force_active'])
        self.assertNotIn(token, json.dumps(armed))
        self.assertEqual(self.review(armed), self.review(self.call('GET', self.path)[1]))
        active = self.call('GET', '/api/updates')[1]['controllers'][CR1]
        self.assertEqual(active, armed['firmware'])
        self.assertNotIn(token, json.dumps(active))
        with patch.object(self.bridge.remote, 'show_update_prompt') as prompt:
            for action in ('install', 'cancel', 'prompt'):
                for stale in (self.review(first), self.review(replacement), {},
                              {'sha256': armed['firmware']['sha256']},
                              {**self.review(armed), 'sha256': '0' * 64}):
                    with self.subTest(action=action, stale=stale):
                        code, error = self.call('POST', self.path + '/' + action, stale)
                        self.assertEqual(code, 409, error)
                        self.assertEqual(manager.selection(CR1)['token'], token)
                        self.assertEqual(manager.status(CR1), armed['firmware'])
            prompt.assert_not_called()
        code, cancelled = self.call('POST', self.path + '/cancel', self.review(armed))
        self.assertEqual((code, cancelled['firmware']['status']), (200, 'cancelled'))
        self.assertNotEqual(self.review(armed), self.review(cancelled))

    def test_reassigned_or_expired_status_cannot_enable_forced_prompt(self):
        for reason in ('expired', 'reassigned'):
            with self.subTest(reason=reason):
                self.ips[CR1] = '192.168.69.50'
                with patch('webui.read_cr100_status', return_value={'firmware': '24.1-75101'}):
                    self.bridge.refresh_details()
                _, uploaded = self.upload()
                self.assertEqual(uploaded['current_version'], '24.1-75101')
                if reason == 'expired': self.bridge.details[CR1]['details_at'] -= webui.DETAILS_TTL
                else: self.ips.pop(CR1)
                code, error = self.call('POST', self.path + '/install', {**self.review(uploaded), 'force': True})
                self.assertEqual(code, 400, error)
                self.assertFalse(self.bridge.updates().status(CR1)['armed'])
                self.assertIsNone(self.call('GET', self.path)[1]['current_version'])

    def test_upload_workflows_decode_and_validate_the_same_display_name(self):
        self.bridge._stock_bootstrap_management = Mock()
        bootstrap = self.bridge._stock_bootstrap_management
        bootstrap.stage.side_effect = lambda mac, path, name, **kwargs: {'filename': name}
        package = self.firmware()
        for workflow in ('firmware', 'bootstrap'):
            path = '/api/controllers/' + CR1 + '/' + workflow
            for name, expected in (('C%3A%5Cfakepath%5C%C3%89t%C3%A9.UPD', 'Été.UPD'),
                                   ('path%2Ffile.upd', 'file.upd'), ('bad.txt', None),
                                   ('%0Aname.upd', None), ('%7Fname.upd', None), ('%FFname.upd', None),
                                   ('a' * 252 + '.upd', None)):
                with self.subTest(workflow=workflow, name=name):
                    code, result = self.call('POST', path, package, headers={
                        'Content-Type': 'application/octet-stream', 'X-Firmware-Name': name})
                    self.assertEqual(code, 200 if expected else 400, result)
                    if expected: self.assertEqual(result[workflow]['filename'], expected)
        self.assertEqual(bootstrap.stage.call_count, 2)

    def test_stale_review_cannot_arm_a_different_administrators_replacement(self):
        _, first = self.upload()
        _, replacement = self.upload(self.firmware(version=(25, 2, 50131)))
        code, result = self.call('POST', self.path + '/install',
            {**self.review(first), 'force': True})
        self.assertEqual(code, 409, result)
        current = self.bridge.updates().status(CR1)
        self.assertEqual(current['sha256'], replacement['firmware']['sha256'])
        self.assertFalse(current['armed'])
        self.assertFalse(current['force_active'])
        code, result = self.call('POST', self.path + '/install',
            {**self.review(replacement), 'force': False})
        self.assertEqual(code, 200, result)
        self.assertTrue(result['firmware']['armed'])

    def test_status_records_acknowledged_prompt_without_losing_manual_retry(self):
        code, staged = self.upload()
        self.assertEqual(code, 200)
        self.assertEqual(self.call('POST', self.path + '/install', {**self.review(staged), 'force': True})[0], 200)
        manager = self.bridge.updates()
        manager.acknowledge_prompt(CR1)
        code, result = self.call('GET', self.path)
        self.assertEqual(code, 200)
        self.assertTrue(result['firmware']['armed'])
        self.assertFalse(result['firmware']['force_active'])
        self.assertIsNotNone(manager.selection(CR1, '24.1-75101'))
        self.assertEqual(manager.compatibility_floor(CR1), '1.0-00000')

    def test_force_prompt_rejects_432_later_and_unknown_while_manual_install_works(self):
        for current in ('25.2-50130', '4.3.2', '25.3-60000', None):
            with self.subTest(current=current):
                self.bridge.details[CR1]['firmware'] = current
                target = (24, 1, 75101) if current else (25, 2, 50130)
                code, uploaded = self.upload(self.firmware(version=target))
                self.assertEqual(code, 200, uploaded)
                code, result = self.call('POST', self.path + '/install', {**self.review(uploaded), 'force': True})
                self.assertEqual(code, 400, result)
                self.assertIn('Online Updates', result['error'])
                manager = self.bridge.updates()
                status = manager.status(CR1)
                self.assertFalse(status['armed'])
                self.assertFalse(status['force_active'])
                self.assertEqual(manager.compatibility_floor(CR1), '1.0-00000')
                code, result = self.call('POST', self.path + '/install',
                    {**self.review(uploaded), 'force': False})
                self.assertEqual(code, 200, result)
                self.assertTrue(result['firmware']['armed'])
                self.assertFalse(result['firmware']['force_active'])


if __name__ == '__main__':
    unittest.main()
