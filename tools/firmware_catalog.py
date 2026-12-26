#!/usr/bin/env python3
"""Signed RE100 firmware release catalog client for CR100 Bridge.

Fetches manifest.json and manifest.json.sig from the RE100 update server,
verifies the Ed25519 signature against the embedded public key, enforces
rollback and expiry checks, and downloads only the latest stable release.
Past/archived releases are never installed automatically; users who want an
older build can download it manually and upload the .upd file in the web UI.
"""

from __future__ import annotations

import base64
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

DEFAULT_CATALOG_URL = 'https://update.re100.terabytecomputing.com'
CATALOG_PUBLIC_KEY_PEM = (
    '-----BEGIN PUBLIC KEY-----\n'
    'MCowBQYDK2VwAyEAQZEklHWZkI7YY6KOpFuzKQPETp259jtbP8lJZyi6Ta4=\n'
    '-----END PUBLIC KEY-----\n'
)
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_SIGNATURE_BYTES = 1024
MAX_FIRMWARE_BYTES = 16 * 1024 * 1024
CACHE_TTL_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 15
DOWNLOAD_TIMEOUT_SECONDS = 60
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
SAFE_REL_PATH_RE = re.compile(r'^[A-Za-z0-9._/-]+$')


class CatalogError(ValueError):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class CatalogUnavailable(CatalogError):
    """Only a transient fetch failure permits use of a previously signed catalog."""


def _read_state(cache_dir: Path) -> dict:
    try:
        state = json.loads((cache_dir / 'state.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CatalogError('Cannot read firmware catalog state.') from exc
    if (not isinstance(state, dict) or type(state.get('max_revision')) is not int
            or not isinstance(state.get('withdrawn', {}), dict)
            or ('manifest_slot' in state and (type(state['manifest_slot']) is not int
                or state['manifest_slot'] not in (0, 1)))):
        raise CatalogError('Invalid firmware catalog state.')
    return state


def withdrawal_warning(cache_dir: Path, digest: str) -> str:
    """A local, advisory lookup for uploads. Never depend on a network request."""
    if not digest:
        return ''
    try:
        release = _read_state(cache_dir).get('withdrawn', {}).get(digest)
    except CatalogError:
        return ''
    return f'{release} was withdrawn by the publisher. Installing it may cause problems.' if release else ''


def _parse_iso_utc(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise CatalogError('Manifest timestamp is missing.', 502)
    text = value[:-1] + '+00:00' if value.endswith('Z') else value
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise CatalogError('Manifest timestamp is invalid.') from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _default_fetch(url: str, timeout: int, max_bytes: int) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ('https', 'http'):
        raise CatalogError(f'Unsupported firmware catalog URL scheme: {parsed.scheme!r}', 400)
    request = urllib.request.Request(
        url,
        headers={'User-Agent': 'CR100-Bridge/1.0 (+https://update.re100.terabytecomputing.com)'},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            chunks = []
            total = 0
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise CatalogError('Remote firmware catalog response exceeded size limit.', 502)
                chunks.append(chunk)
            return b''.join(chunks)
    except urllib.error.HTTPError as exc:
        error = CatalogUnavailable if exc.code >= 500 else CatalogError
        raise error(f'Update server returned HTTP {exc.code}.', 502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CatalogUnavailable(f'Could not reach update server: {exc}', 502) from exc


class FirmwareCatalog:
    """Verified, cached client for the signed RE100 firmware release manifest."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        base_url: str | None = None,
        public_key_pem: str = CATALOG_PUBLIC_KEY_PEM,
        fetcher=None,
        now=None,
        ttl: int = CACHE_TTL_SECONDS,
        auto_refresh: bool = True,
    ):
        self.cache_dir = Path(cache_dir)
        self.packages_dir = self.cache_dir / 'packages'
        raw_url = base_url if base_url is not None else os.environ.get('CR100_FIRMWARE_CATALOG_URL', DEFAULT_CATALOG_URL)
        self.base_url = raw_url.rstrip('/')
        self._public_key = self._load_public_key(public_key_pem)
        self._fetcher = fetcher or _default_fetch
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self._ttl = ttl
        self._auto_refresh = auto_refresh and os.environ.get('CR100_FIRMWARE_CATALOG_OFFLINE', '') not in ('1', 'true', 'yes')
        self._lock = threading.Lock()
        self._refreshing = False
        self._package_lock = threading.Lock()
        self._package_check = None
        self._last_checked_monotonic: float | None = None
        self._last_error: str | None = None
        self._cached_manifest: dict | None = None
        self._cached_digest: str | None = None

    @staticmethod
    def _load_public_key(pem_text: str) -> Ed25519PublicKey:
        key = serialization.load_pem_public_key(pem_text.encode('utf-8'))
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError('Catalog public key must be Ed25519.')
        return key

    def verify_manifest_bytes(self, manifest_bytes: bytes, signature_bytes: bytes) -> dict:
        """Authenticate the catalog independently of whether it currently offers a release."""
        try:
            sig_raw = base64.b64decode(signature_bytes.decode('ascii').strip(), validate=True)
        except Exception as exc:
            raise CatalogError('Manifest signature is malformed.', 502) from exc
        if len(sig_raw) != 64:
            raise CatalogError('Manifest signature length is invalid.', 502)
        try:
            self._public_key.verify(sig_raw, manifest_bytes)
        except InvalidSignature as exc:
            raise CatalogError('Manifest signature verification failed.', 502) from exc

        try:
            manifest = json.loads(manifest_bytes.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CatalogError('Signed manifest is not valid JSON.', 502) from exc

        if not isinstance(manifest, dict) or manifest.get('schema') != 1:
            raise CatalogError('Unsupported firmware manifest schema.', 502)
        revision = manifest.get('revision')
        if type(revision) is not int or revision < 1:
            raise CatalogError('Manifest revision is invalid.', 502)

        if not isinstance(manifest.get('releases'), list):
            raise CatalogError('Manifest release list is invalid.')
        self._check_current(manifest, _read_state(self.cache_dir))
        return manifest

    def _check_current(self, manifest: dict, state: dict) -> None:
        revision = manifest['revision']
        max_rev = state.get('max_revision', 0)
        if revision < max_rev:
            raise CatalogError(f'Rejected stale firmware manifest revision {revision} (expected >= {max_rev}).')
        expires_at = manifest.get('expires_at')
        if expires_at is not None and _parse_iso_utc(expires_at) <= self._now():
            raise CatalogError('Firmware release manifest has expired.')

    @staticmethod
    def _select_stable_entry(manifest: dict) -> dict:
        channels = manifest.get('channels')
        stable_id = channels.get('stable') if isinstance(channels, dict) else None
        if not isinstance(stable_id, str) or not stable_id:
            raise CatalogError('No stable firmware release is published in the manifest.', 404)
        releases = manifest.get('releases')
        if not isinstance(releases, list):
            raise CatalogError('Manifest release list is invalid.', 502)
        entry = next((r for r in releases if isinstance(r, dict) and r.get('release') == stable_id), None)
        if entry is None:
            raise CatalogError(f'Stable release {stable_id!r} is missing from the manifest.', 502)
        if entry.get('withdrawn'):
            raise CatalogError(f'Stable release {stable_id!r} has been withdrawn.', 404)
        rel_file = entry.get('file')
        if (
            not isinstance(rel_file, str)
            or not rel_file
            or rel_file.startswith('/')
            or '..' in rel_file.split('/')
            or not SAFE_REL_PATH_RE.match(rel_file)
            or not rel_file.lower().endswith('.upd')
        ):
            raise CatalogError('Manifest firmware file path is invalid.', 502)
        size = entry.get('bytes')
        if not isinstance(size, int) or not 0 < size <= MAX_FIRMWARE_BYTES:
            raise CatalogError('Manifest firmware file size is invalid.', 502)
        digest = entry.get('sha256')
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise CatalogError('Manifest firmware SHA-256 is invalid.', 502)
        return entry

    def _read_cached_pair(self, state: dict) -> tuple[bytes, bytes]:
        """Locate the committed bytes while holding the shared refresh lock."""
        digest = state.get('manifest_sha256')
        directories = [self.cache_dir]
        if 'manifest_slot' in state:
            slot = self.cache_dir / ('revision-%d' % state['manifest_slot'])
            # Pre-slot writers preserve unknown state fields when replacing
            # the root pair. Only the committed digest can select that pair
            # in preference to a missing or obsolete slot.
            directories = [slot, self.cache_dir] if digest else [slot]
        for directory in directories:
            try:
                raw = (directory / 'manifest.json').read_bytes()
                if digest and hashlib.sha256(raw).hexdigest() != digest:
                    continue
                return raw, (directory / 'manifest.json.sig').read_bytes()
            except FileNotFoundError:
                if directory == directories[-1]:
                    raise
        raise CatalogError('Cached firmware catalog does not match the accepted revision.')

    def _current_manifest(self) -> dict:
        # Another client may have published a newer revision in the same directory.
        with self._lock:
            state = _read_state(self.cache_dir)
            if not state:
                raise CatalogError(self._last_error or 'No cached firmware catalog is available.')
            manifest = self._cached_manifest
            if (manifest is None or manifest['revision'] != state['max_revision']
                    or self._cached_digest != state.get('manifest_sha256')):
                try:
                    # Pin the selected slot until both files have been read.
                    # Two successive refreshes may otherwise reuse that slot.
                    with (self.cache_dir / 'refresh.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_SH)
                        state = _read_state(self.cache_dir)
                        raw, sig = self._read_cached_pair(state)
                        manifest = self.verify_manifest_bytes(raw, sig)
                except OSError as exc:
                    raise CatalogError(self._last_error or 'No cached firmware catalog is available.') from exc
                if manifest['revision'] != state.get('max_revision'):
                    raise CatalogError('Cached firmware catalog does not match the accepted revision.')
                self._cached_manifest = manifest
                self._cached_digest = state.get('manifest_sha256')
            self._check_current(manifest, state)
            return manifest

    def refresh(self) -> dict:
        """Publish a verified revision even when it withdraws the only stable release."""
        raw = self._fetcher(f'{self.base_url}/manifest.json', REQUEST_TIMEOUT_SECONDS, MAX_MANIFEST_BYTES)
        sig = self._fetcher(f'{self.base_url}/manifest.json.sig', REQUEST_TIMEOUT_SECONDS, MAX_SIGNATURE_BYTES)
        manifest = self.verify_manifest_bytes(raw, sig)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, (self.cache_dir / 'refresh.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _read_state(self.cache_dir)
            self._check_current(manifest, state)
            digest = hashlib.sha256(raw).hexdigest()
            if (manifest['revision'] == state.get('max_revision')
                    and state.get('manifest_sha256', digest) != digest):
                raise CatalogError('Firmware catalog changed without a new revision.')

            # Retain warnings for removed releases until explicitly republished.
            withdrawn = state.setdefault('withdrawn', {})
            for release in manifest['releases']:
                if not isinstance(release, dict):
                    continue
                sha = release.get('sha256')
                if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
                    continue
                if release.get('withdrawn'):
                    withdrawn[sha] = release.get('release') or 'This firmware'
                else:
                    withdrawn.pop(sha, None)
            # Write the inactive slot completely, then publish its location,
            # rollback floor and withdrawal index in one atomic replacement.
            # A failed write leaves the accepted pair untouched. Alternating
            # slots also bounds disk use across refreshes and interruptions.
            slot = 1 if state.get('manifest_slot') == 0 else 0
            directory = self.cache_dir / ('revision-%d' % slot)
            state.update(max_revision=manifest['revision'], manifest_sha256=digest, manifest_slot=slot,
                         last_checked_at=self._now().strftime('%Y-%m-%dT%H:%M:%SZ'))
            _atomic_write_bytes(directory / 'manifest.json', raw)
            _atomic_write_bytes(directory / 'manifest.json.sig', sig)
            _atomic_write_bytes(self.cache_dir / 'state.json', (json.dumps(state) + '\n').encode())
            self._cached_manifest = manifest
            self._cached_digest = digest
            self._last_checked_monotonic = time.monotonic()
            self._last_error = None
        self._select_stable_entry(manifest)
        return manifest

    def _maybe_start_background_refresh(self) -> None:
        if not self._auto_refresh:
            return
        with self._lock:
            if self._refreshing:
                return
            if self._last_checked_monotonic is not None and (time.monotonic() - self._last_checked_monotonic) < self._ttl:
                return
            self._refreshing = True

        def worker():
            try:
                self.refresh()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    self._last_checked_monotonic = time.monotonic()
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=worker, name='firmware-catalog-refresh', daemon=True).start()

    def _cached_package_path(self, entry: dict) -> Path:
        return self.packages_dir / f"{entry['sha256']}.upd"

    def _is_package_cached(self, entry: dict, *, verify=False) -> bool:
        path = self._cached_package_path(entry)
        try:
            with self._package_lock:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != entry['bytes']:
                    return False
                key = (entry['sha256'], info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if not verify and self._package_check and self._package_check[0] == key:
                    return self._package_check[1]
                h = hashlib.sha256()
                with path.open('rb') as fh:
                    for chunk in iter(lambda: fh.read(65536), b''):
                        h.update(chunk)
                valid = h.hexdigest() == entry['sha256']
                self._package_check = key, valid
                return valid
        except OSError:
            return False

    def _format_candidate(self, manifest: dict) -> dict:
        entry = self._select_stable_entry(manifest)
        filename = Path(entry['file']).name
        return {
            'available': True,
            'source': 'catalog',
            'catalog_url': self.base_url,
            'manifest_revision': manifest['revision'],
            'filename': filename,
            'bytes': entry['bytes'],
            'sha256': entry['sha256'],
            'version': entry.get('version') or '25.2-50130',
            'firmware_kind': entry.get('firmware_kind') or 'custom',
            'cfw_release': entry['release'],
            'cfw_build_id': entry.get('cfw_build_id'),
            'published': entry.get('published'),
            'built_at': entry.get('built_at'),
            'summary': entry.get('summary'),
            'cached': self._is_package_cached(entry),
        }

    def _resolve(self, refresh: bool) -> tuple[dict, str | None]:
        stale_error = None
        if refresh:
            try:
                self.refresh()
            except CatalogUnavailable as exc:
                stale_error = str(exc)
                with self._lock:
                    self._last_error = stale_error
        return self._current_manifest(), stale_error

    def latest(self, *, refresh: bool = False) -> dict:
        """Describe the latest stable release from the signed manifest."""
        try:
            manifest, stale_error = self._resolve(refresh)
            result = self._format_candidate(manifest)
            if stale_error:
                result['stale_error'] = stale_error
            return result
        except (CatalogError, OSError) as exc:
            return {'available': False, 'source': 'catalog', 'catalog_url': self.base_url, 'error': str(exc)}
        finally:
            if not refresh:
                self._maybe_start_background_refresh()

    def ensure_latest_package(self, *, refresh: bool = True) -> tuple[Path, dict]:
        """Recheck the package bytes even if status polling already verified this file."""
        manifest, _ = self._resolve(refresh)
        entry = self._select_stable_entry(manifest)
        pkg_path = self._cached_package_path(entry)
        if not self._is_package_cached(entry, verify=True):
            download_url = f"{self.base_url}/{entry['file'].lstrip('/')}"
            raw = self._fetcher(download_url, DOWNLOAD_TIMEOUT_SECONDS, MAX_FIRMWARE_BYTES)
            if len(raw) != entry['bytes']:
                raise CatalogError(
                    f"Downloaded firmware size mismatch ({len(raw)} bytes, expected {entry['bytes']}).", 502
                )
            digest = hashlib.sha256(raw).hexdigest()
            if digest != entry['sha256']:
                raise CatalogError('Downloaded firmware SHA-256 did not match the signed manifest.', 502)
            _atomic_write_bytes(pkg_path, raw)

        # A download can outlive the manifest or overlap a withdrawal.
        current = self._current_manifest()
        if self._select_stable_entry(current)['sha256'] != entry['sha256']:
            raise CatalogError('The stable release changed. Review the latest firmware again.', 409)
        candidate = self._format_candidate(current)
        if not candidate['cached']:
            raise CatalogError('Cached firmware failed verification.')
        return pkg_path, candidate
