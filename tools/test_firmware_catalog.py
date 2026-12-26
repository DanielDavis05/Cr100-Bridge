#!/usr/bin/env python3
"""Tests for the signed RE100 firmware release catalog client."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent))
import firmware_catalog  # noqa: E402
from firmware_catalog import CatalogError, CatalogUnavailable, FirmwareCatalog, withdrawal_warning  # noqa: E402


def make_keypair():
    priv = Ed25519PrivateKey.generate()
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode('utf-8')
    return priv, pub_pem


def sign_manifest(priv: Ed25519PrivateKey, manifest: dict) -> tuple[bytes, bytes]:
    raw = (json.dumps(manifest, indent=2) + '\n').encode('utf-8')
    sig = base64.b64encode(priv.sign(raw)) + b'\n'
    return raw, sig


def make_manifest(
    upd_bytes: bytes,
    *,
    revision: int = 10,
    stable: str = 'R30',
    expires_at: str = '2027-06-01T00:00:00Z',
    withdrawn: bool = False,
) -> dict:
    digest = hashlib.sha256(upd_bytes).hexdigest()
    return {
        'schema': 1,
        'revision': revision,
        'generated_at': '2026-12-21T00:00:00Z',
        'expires_at': expires_at,
        'channels': {'stable': stable},
        'releases': [
            {
                'release': 'R30',
                'version': '25.2-50130',
                'model': 'CR100',
                'base_firmware': '4.3.2',
                'firmware_kind': 'custom',
                'cfw_build_id': 'cfw3:199577914d58f4f0c25a69522d76af216f6eedb18647cc9f7bac03599c1ca44d',
                'published': '2026-12-20',
                'built_at': '2026-12-20T06:37:00Z',
                'file': 'releases/R30/cr100-custom-4.3.2-r30.upd',
                'bytes': len(upd_bytes),
                'sha256': digest,
                'summary': 'Latest stable build.',
                'withdrawn': withdrawn,
            },
            {
                'release': 'R29',
                'version': '25.2-50130',
                'model': 'CR100',
                'base_firmware': '4.3.2',
                'firmware_kind': 'custom',
                'published': '2026-11-30',
                'file': 'releases/R29/cr100-custom-4.3.2-r29.upd',
                'bytes': 128,
                'sha256': hashlib.sha256(b'old' * 42 + b'xx').hexdigest(),
                'summary': 'Older archived build.',
                'withdrawn': False,
            },
        ],
    }


class FirmwareCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.tmp.name) / 'catalog'
        self.priv, self.pub_pem = make_keypair()
        self.upd_bytes = b'CR100-SIGNED-FIRMWARE-PAYLOAD' * 64
        self.now = dt.datetime(2026, 12, 21, 6, 0, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def _catalog(self, responses: dict[str, bytes]):
        def fetcher(url, timeout, max_bytes):
            if url not in responses:
                raise CatalogError(f'Unexpected URL: {url}', 502)
            data = responses[url]
            if isinstance(data, Exception):
                raise data
            return data

        return FirmwareCatalog(
            self.cache_dir,
            base_url='https://update.example.test',
            public_key_pem=self.pub_pem,
            fetcher=fetcher,
            now=lambda: self.now,
            auto_refresh=False,
        )

    def _responses(self, **fields):
        raw, sig = sign_manifest(self.priv, make_manifest(self.upd_bytes, **fields))
        return {
            'https://update.example.test/manifest.json': raw,
            'https://update.example.test/manifest.json.sig': sig,
            'https://update.example.test/releases/R30/cr100-custom-4.3.2-r30.upd': self.upd_bytes,
        }

    def test_withdrawal_supersedes_cached_package_and_survives_restart(self):
        responses = self._responses()
        cat = self._catalog(responses)
        path, info = cat.ensure_latest_package()
        responses.update(self._responses(revision=11, withdrawn=True))
        with self.assertRaisesRegex(CatalogError, 'withdrawn'):
            cat.ensure_latest_package()
        self.assertTrue(path.exists())
        self.assertIn('R30', withdrawal_warning(self.cache_dir, info['sha256']))
        for client in (cat, self._catalog(responses)):
            self.assertFalse(client.latest()['available'])
            with self.assertRaisesRegex(CatalogError, 'withdrawn'):
                client.ensure_latest_package(refresh=False)
        responses.update(self._responses())
        with self.assertRaisesRegex(CatalogError, 'stale'):
            cat.ensure_latest_package()
        responses.update(self._responses(revision=12))
        self.assertTrue(cat.latest(refresh=True)['available'])
        self.assertFalse(withdrawal_warning(self.cache_dir, info['sha256']))

    def test_no_stable_channel_and_bad_signature_do_not_fall_back(self):
        responses = self._responses()
        cat = self._catalog(responses)
        cat.ensure_latest_package()
        responses.update(self._responses(revision=11))
        responses['https://update.example.test/manifest.json.sig'] = b'bad'
        with self.assertRaisesRegex(CatalogError, 'signature'):
            cat.ensure_latest_package()
        responses.update(self._responses(revision=11, stable=''))
        self.assertFalse(cat.latest(refresh=True)['available'])
        self.assertFalse(self._catalog({}).latest()['available'])

    def test_expiry_checked_on_every_read_and_offline_fallback(self):
        responses = self._responses()
        cat = self._catalog(responses)
        cat.ensure_latest_package()
        self.now = dt.datetime(2027, 6, 1, tzinfo=dt.timezone.utc)
        responses['https://update.example.test/manifest.json'] = CatalogUnavailable('offline')
        for client in (cat, self._catalog(responses)):
            for refresh in (False, True):
                self.assertFalse(client.latest(refresh=refresh)['available'])
                with self.assertRaisesRegex(CatalogError, 'expired'):
                    client.ensure_latest_package(refresh=refresh)

    def test_overlapping_refreshes_cannot_replace_a_newer_revision(self):
        responses = self._responses()
        cat = self._catalog(responses)
        verified, resume = threading.Event(), threading.Event()
        verify = cat.verify_manifest_bytes

        def pause_old(*args):
            result = verify(*args)
            if result['revision'] == 10:
                verified.set()
                self.assertTrue(resume.wait(5))
            return result

        with patch.object(cat, 'verify_manifest_bytes', pause_old), ThreadPoolExecutor(1) as pool:
            older = pool.submit(cat.refresh)
            try:
                self.assertTrue(verified.wait(5))
                responses.update(self._responses(revision=11))
                cat.refresh()
            finally:
                resume.set()
            with self.assertRaisesRegex(CatalogError, 'stale'):
                older.result(timeout=5)
        self.assertEqual(cat.latest()['manifest_revision'], 11)
        self.assertEqual(self._catalog({}).latest()['manifest_revision'], 11)
        old = self._responses()
        state = json.loads((self.cache_dir / 'state.json').read_text())
        selected = self.cache_dir / ('revision-%d' % state['manifest_slot'])
        for name in ('manifest.json', 'manifest.json.sig'):
            (selected / name).write_bytes(old['https://update.example.test/' + name])
        self.assertFalse(self._catalog({}).latest()['available'])

    def test_interruptions_before_and_after_each_write_leave_one_accepted_revision(self):
        root = self.cache_dir
        digest = hashlib.sha256(self.upd_bytes).hexdigest()
        atomic_write = firmware_catalog._atomic_write_bytes
        for filename in ('manifest.json', 'manifest.json.sig', 'state.json'):
            for after in (False, True):
                with self.subTest(file=filename, after=after):
                    self.cache_dir = root / (filename + str(after))
                    responses = self._responses()
                    writer = self._catalog(responses)
                    writer.refresh()
                    warm = self._catalog({})
                    self.assertEqual(warm._current_manifest()['revision'], 10)
                    responses.update(self._responses(revision=11, withdrawn=True))

                    def interrupt(path, data):
                        if path.name == filename and not after:
                            raise OSError('Before write')
                        atomic_write(path, data)
                        if path.name == filename:
                            raise OSError('After write')

                    with patch.object(firmware_catalog, '_atomic_write_bytes', side_effect=interrupt):
                        with self.assertRaises(OSError):
                            writer.refresh()
                    committed = filename == 'state.json' and after
                    revision = 11 if committed else 10
                    for client in (writer, warm, self._catalog({})):
                        self.assertEqual(client._current_manifest()['revision'], revision)
                        self.assertEqual(client.latest()['available'], not committed)
                    self.assertEqual(bool(withdrawal_warning(self.cache_dir, digest)), committed)
                    with self.assertRaisesRegex(CatalogError, 'withdrawn'):
                        writer.refresh()
                    self.assertEqual(warm._current_manifest()['revision'], 11)
                    self.assertIn('R30', withdrawal_warning(self.cache_dir, digest))

    def test_legacy_cache_remains_readable_until_first_successful_publication(self):
        self.cache_dir.mkdir()
        original = self._responses()
        for name in ('manifest.json', 'manifest.json.sig'):
            (self.cache_dir / name).write_bytes(original['https://update.example.test/' + name])
        digest = hashlib.sha256((self.cache_dir / 'manifest.json').read_bytes()).hexdigest()
        state = self.cache_dir / 'state.json'
        state.write_text(json.dumps(dict(max_revision=10, manifest_sha256=digest, withdrawn={})))
        cached = self._catalog({})
        self.assertEqual(cached.latest()['manifest_revision'], 10)
        writer = self._catalog(self._responses(revision=11))
        original_write = firmware_catalog._atomic_write_bytes

        def before_commit(path, data):
            if path == state:
                raise OSError('Before commit')
            original_write(path, data)

        with patch.object(firmware_catalog, '_atomic_write_bytes', side_effect=before_commit):
            with self.assertRaises(OSError):
                writer.refresh()
        self.assertEqual(self._catalog({}).latest()['manifest_revision'], 10)
        writer.refresh()
        self.assertEqual(cached.latest()['manifest_revision'], 11)
        for revision in range(12, 16):
            self._catalog(self._responses(revision=revision)).refresh()
            self.assertEqual(cached.latest()['manifest_revision'], revision)
        self.assertEqual(len(list(self.cache_dir.glob('revision-*'))), 2)

    def test_legacy_writer_preserves_obsolete_slot_when_publishing_a_newer_root_pair(self):
        warm = self._catalog(self._responses())
        warm.refresh()
        state_file = self.cache_dir / 'state.json'
        state = json.loads(state_file.read_text())
        self.assertEqual(state['manifest_slot'], 0)
        digest = hashlib.sha256(self.upd_bytes).hexdigest()
        # Pre-slot refresh() replaces the root pair, then updates the known
        # fields of state.json, preserving any fields added by newer writers.
        for revision, withdrawn in ((11, False), (12, True)):
            responses = self._responses(revision=revision, withdrawn=withdrawn)
            for name in ('manifest.json', 'manifest.json.sig'):
                (self.cache_dir / name).write_bytes(responses['https://update.example.test/' + name])
            if revision == 11:
                # A root pair without a matching committed revision is invisible.
                for client in (warm, self._catalog({})):
                    self.assertEqual(client.latest()['manifest_revision'], 10)
            raw = (self.cache_dir / 'manifest.json').read_bytes()
            state.update(max_revision=revision, manifest_sha256=hashlib.sha256(raw).hexdigest(),
                         withdrawn={digest: 'R30'} if withdrawn else {})
            state_file.write_text(json.dumps(state))
            for client in (warm, self._catalog({})):
                self.assertEqual(client._current_manifest()['revision'], revision)
                self.assertEqual(client.latest()['available'], not withdrawn)
                if withdrawn:
                    with self.assertRaisesRegex(CatalogError, 'withdrawn'):
                        client.ensure_latest_package(refresh=False)
            self.assertEqual(bool(withdrawal_warning(self.cache_dir, digest)), withdrawn)
        self._catalog(self._responses(revision=13)).refresh()
        for client in (warm, self._catalog({})):
            self.assertEqual(client.latest()['manifest_revision'], 13)
        self.assertFalse(withdrawal_warning(self.cache_dir, digest))

    def test_legacy_root_must_match_both_committed_revision_and_contents(self):
        warm = self._catalog(self._responses())
        warm.refresh()
        state_file = self.cache_dir / 'state.json'
        state = json.loads(state_file.read_text())
        current = self._responses(revision=11)['https://update.example.test/manifest.json']
        state.update(max_revision=11, manifest_sha256=hashlib.sha256(current).hexdigest())
        state_file.write_text(json.dumps(state))
        for revision in (11, 12):
            responses = self._responses(revision=revision, stable='R29')
            for name in ('manifest.json', 'manifest.json.sig'):
                (self.cache_dir / name).write_bytes(responses['https://update.example.test/' + name])
            for client in (warm, self._catalog({})):
                self.assertFalse(client.latest()['available'])
                with self.assertRaises(CatalogError):
                    client.ensure_latest_package(refresh=False)

    def test_first_publication_requires_a_committed_pointer(self):
        responses = self._responses()
        client = self._catalog(responses)
        original = firmware_catalog._atomic_write_bytes

        def interrupt(path, data):
            if path.name == 'state.json':
                raise OSError('Cannot select revision')
            original(path, data)

        with patch.object(firmware_catalog, '_atomic_write_bytes', side_effect=interrupt):
            with self.assertRaises(OSError):
                client.refresh()
        self.assertFalse(client.latest()['available'])
        self.assertFalse(self._catalog({}).latest()['available'])
        client.refresh()
        self.assertEqual(self._catalog({}).latest()['manifest_revision'], 10)

    def test_withdrawal_during_download_is_rechecked_before_staging(self):
        cat = self._catalog(self._responses())
        other = self._catalog(self._responses(revision=11, withdrawn=True))
        fetch = cat._fetcher

        def fetch_and_withdraw(url, timeout, max_bytes):
            if url.endswith('.upd'):
                self.assertFalse(other.latest(refresh=True)['available'])
            return fetch(url, timeout, max_bytes)

        cat._fetcher = fetch_and_withdraw
        with self.assertRaisesRegex(CatalogError, 'withdrawn'):
            cat.ensure_latest_package()

    def test_polling_reuses_digest_but_staging_and_changed_files_are_rechecked(self):
        cat = self._catalog(self._responses())
        path, _ = cat.ensure_latest_package()
        with patch('firmware_catalog.hashlib.sha256', wraps=hashlib.sha256) as digest:
            for _ in range(5):
                self.assertTrue(cat.latest()['cached'])
            digest.assert_not_called()
            cat.ensure_latest_package(refresh=False)
            digest.assert_called_once()
            path.write_bytes(b'x' * len(self.upd_bytes))
            self.assertFalse(cat.latest()['cached'])
            self.assertEqual(digest.call_count, 2)
        self.assertEqual(cat.ensure_latest_package(refresh=False)[0].read_bytes(), self.upd_bytes)

    def test_fetches_verifies_caches_and_downloads_only_latest_stable(self):
        manifest = make_manifest(self.upd_bytes, revision=10)
        m_bytes, s_bytes = sign_manifest(self.priv, manifest)
        cat = self._catalog({
            'https://update.example.test/manifest.json': m_bytes,
            'https://update.example.test/manifest.json.sig': s_bytes,
            'https://update.example.test/releases/R30/cr100-custom-4.3.2-r30.upd': self.upd_bytes,
        })

        info = cat.latest(refresh=True)
        self.assertTrue(info['available'])
        self.assertEqual(info['cfw_release'], 'R30')
        self.assertEqual(info['filename'], 'cr100-custom-4.3.2-r30.upd')
        self.assertFalse(info['cached'])

        pkg_path, pkg_info = cat.ensure_latest_package(refresh=False)
        self.assertEqual(pkg_path.read_bytes(), self.upd_bytes)
        self.assertTrue(pkg_info['cached'])
        self.assertEqual(pkg_info['cfw_release'], 'R30')

        # Subsequent offline catalog instance reuses verified disk cache
        offline = self._catalog({
            'https://update.example.test/manifest.json': CatalogUnavailable('offline'),
        })
        cached = offline.latest(refresh=True)
        self.assertTrue(cached['available'])
        self.assertTrue(cached['cached'])
        self.assertEqual(cached['cfw_release'], 'R30')
        self.assertIn('stale_error', cached)

    def test_rejects_tampered_manifest_rollback_expiry_and_bad_package_hash(self):
        manifest = make_manifest(self.upd_bytes, revision=10)
        m_bytes, s_bytes = sign_manifest(self.priv, manifest)

        # 1. Tampered manifest fails signature check
        tampered = m_bytes.replace(b'R30', b'R99')
        cat = self._catalog({
            'https://update.example.test/manifest.json': tampered,
            'https://update.example.test/manifest.json.sig': s_bytes,
        })
        with self.assertRaises(CatalogError):
            cat.refresh()

        # 2. Valid revision 10 accepted, then rollback to revision 9 rejected
        cat_ok = self._catalog({
            'https://update.example.test/manifest.json': m_bytes,
            'https://update.example.test/manifest.json.sig': s_bytes,
        })
        cat_ok.refresh()

        old_m, old_s = sign_manifest(self.priv, make_manifest(self.upd_bytes, revision=9))
        cat_rollback = self._catalog({
            'https://update.example.test/manifest.json': old_m,
            'https://update.example.test/manifest.json.sig': old_s,
        })
        with self.assertRaises(CatalogError):
            cat_rollback.refresh()

        # 3. Expired manifest rejected
        exp_m, exp_s = sign_manifest(
            self.priv, make_manifest(self.upd_bytes, revision=11, expires_at='2026-12-20T00:00:00Z')
        )
        cat_exp = self._catalog({
            'https://update.example.test/manifest.json': exp_m,
            'https://update.example.test/manifest.json.sig': exp_s,
        })
        with self.assertRaises(CatalogError):
            cat_exp.refresh()

        # 4. Bad .upd SHA-256 rejected
        cat_bad_upd = self._catalog({
            'https://update.example.test/manifest.json': m_bytes,
            'https://update.example.test/manifest.json.sig': s_bytes,
            'https://update.example.test/releases/R30/cr100-custom-4.3.2-r30.upd': b'X' * len(self.upd_bytes),
        })
        with self.assertRaises(CatalogError):
            cat_bad_upd.ensure_latest_package(refresh=False)


if __name__ == '__main__':
    unittest.main()
