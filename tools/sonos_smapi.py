"""Forward configured Sonos household SMAPI services to the CR100 controller.

Uses the forked SoCo ``MusicServiceBrowser`` (which reads configured accounts
from a real Sonos speaker's ``ThirdPartyMediaServersX`` event) to expose each
active Sonos music service as an anonymous CR100-compatible SMAPI 1.1 service.

Playback resolves back to native Sonos URIs and DIDL-Lite metadata carrying the
household's real ``cdudn`` account descriptor so Sonos speakers fetch audio
directly from each music service. In Home Assistant mode, Sonos rooms are
auto-discovered via HA's device registry and played natively; non-Sonos HA
rooms can still play Sonos-managed Spotify items when bridge playback is active
and receive a clear error for Sonos-only services.
"""
from __future__ import annotations

import collections
from dataclasses import dataclass
import hashlib
import html
import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
from typing import Callable
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET

from backends import BackendError
import sonos_upnp
from provider_playback import (PlaybackTargetChanged, QueueItem, SonosEndpoint, SonosTransport,
                               SpotifyPlaybackAdapter, checked_items, play_queue, try_encodings)
from smapi_service import ART_BYTES, IssuedItems, SmapiFault, SmapiService, artwork_jpeg, text

# A Sonos service type encodes the upstream service ID in its high byte.
SPOTIFY_UPSTREAM_IDS = frozenset(service_type // 256 for service_type in SpotifyPlaybackAdapter.services)
SPOTIFY_UPSTREAM_ID = 12  # Existing callers that explicitly select the US account.
DEFAULT_BASE_PORT = 8410
DEFAULT_BASE_SERVICE_ID = 160
RESERVED_SERVICE_IDS = frozenset((240, 244, 254))
POLL_INTERVAL = 300
PAGE_LIMIT = 50
TOKEN_LIMIT = 4000
ART_LIMIT = 128
# is_private also covers special-use ranges outside LAN unicast space.
ART_LOCAL_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7',
))
MAX_URI = 4096
MAX_METADATA = 65536
MAX_XML_NODES = 128
MAX_XML_DEPTH = 16
EXPAND_PAGE_SIZE = 100
EXPAND_MAX_TRACKS = 1000
EXPAND_SECONDS = 30
ACCOUNT_TIMEOUT = 8
MAX_SERVICE_NAME = 24

_TOKEN_PREFIX = 'sm_'
_TOKEN_RE = re.compile(r'sm_[0-9a-f]{16}\Z')
_HEADER_RE = re.compile(r'[0-9A-Fa-f]{8}(?=sm_)')
_ACCOUNT_RE = re.compile(r'SA_RINCON([0-9]+)_([^\s<>]+)\Z')
_BAD_PERCENT = re.compile(r'%(?![0-9A-Fa-f]{2})')
_SPOTIFY_CANONICAL = re.compile(r'spotify:(track|album|playlist):([A-Za-z0-9]{22})\Z')
_SPOTIFY_MEDIA_TYPE = {'track': 'music', 'album': 'album', 'playlist': 'playlist'}
_DIDL_NS = 'urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/'

_CONTAINER_TYPES = {
    'album': ('1004206c', 'object.container.album.musicAlbum'),
    'playlist': ('1006206c', 'object.container.playlistContainer'),
    'artisttracklist': ('1006206c', 'object.container.playlistContainer'),
}
_PLAYABLE_COLLECTION_TYPES = frozenset(('album', 'playlist', 'artisttracklist', 'favorites'))
_DIRECT_ITEM_TYPES = frozenset(('stream', 'program', 'broadcast', 'station'))
_CR100_COLLECTION_TYPES = frozenset(('album', 'playlist', 'artist', 'albumList', 'container'))


@dataclass(frozen=True)
class NativeSmapiPlan:
    """Validated native Sonos playback plan produced by a forwarded SMAPI service."""
    candidates: tuple[QueueItem, ...]
    direct: bool
    service_name: str
    fallback_uri: str | None = None
    fallback_kind: str | None = None
    expand_tracks: Callable[[], tuple[QueueItem, ...]] | None = None


@dataclass(frozen=True)
class _Queue:
    revision: int
    rows: tuple


def _number(value):
    # Counts, positions and revisions are ui4. Never coerce an invalid position.
    if not re.fullmatch(r'[0-9]{1,10}', str(value)) or int(value) > 0xffffffff:
        raise ValueError('Invalid Sonos queue number')
    return int(value)


def queue_page(base, index, count):
    """Read a fresh queue page as (total, revision, rows) with the URI first in each row."""
    try:
        state = sonos_upnp.soap(base, 'ContentDirectory', 'Browse', [
            ('ObjectID', 'Q:0'), ('BrowseFlag', 'BrowseDirectChildren'), ('Filter', '*'),
            ('StartingIndex', index), ('RequestedCount', count), ('SortCriteria', '')])
        total, revision = _number(state['TotalMatches']), _number(state['UpdateID'])
        rows = sonos_upnp.parse_didl(state['Result'], strict=True)
        if ('NumberReturned' in state and _number(state['NumberReturned']) != len(rows)
                or len(rows) > count or index + len(rows) > total or not rows and index < total):
            raise ValueError('Incomplete Sonos queue page')
        identities = []
        for number, row in enumerate(rows, index + 1):
            # Q:0/n and artwork URLs are positional. Neither identifies the
            # recording after an insertion or deletion shifts the remaining rows.
            if row['container'] or not row['res'] or (
                    row['id'].startswith('Q:0/') and row['id'] != 'Q:0/%d' % number):
                raise ValueError('Unidentifiable Sonos queue row')
            identities.append(tuple(row[k] for k in ('res', 'res_md', 'title', 'artist', 'album', 'duration')))
        return total, revision, tuple(identities)
    except (sonos_upnp.UPnPFault, OSError, KeyError, AttributeError, TypeError, ValueError) as error:
        raise BackendError('Could not verify the Sonos queue') from error


def _queue_snapshot(base):
    """Read every occurrence at one revision, including on speakers that cap page sizes."""
    rows = []
    expected = None
    while True:
        total, revision, page = queue_page(base, len(rows), EXPAND_PAGE_SIZE)
        if expected is not None and expected != (total, revision):
            raise BackendError('Sonos queue changed during Browse')
        expected = total, revision
        rows.extend(page)
        if len(rows) == total:
            return _Queue(revision, tuple(rows))


def _same_track(item, row):
    if item.uri == row[0]:
        return True
    # Music Vault FLAC adds use flags=0, but Q:0 reports flags=8232.
    # Accept only that rewrite, keeping the exact recording and account.
    if re.fullmatch(r'x-sonos-http:[^?&#\s]+\.flac\?sid=1887&flags=0&sn=[0-9]+', item.uri):
        return row[0] == item.uri.replace('&flags=0&', '&flags=8232&')
    # Stock speakers can expand a short Spotify share URI into a native
    # track URI with an account descriptor. Do not strip arbitrary URL queries.
    share = unquote(item.uri)
    if not re.fullmatch(r'spotify:track:[A-Za-z0-9]{22}', share):
        return False
    return bool(re.fullmatch(r'(?:(?:x-sonos-spotify|x-sonos-http):)?' + re.escape(share)
                             + r'(?:\.mp3)?(?:\?.*)?', unquote(row[0])))


def _next_revision(previous, response):
    # AVTransport.AddURIToQueue returns positions but no NewUpdateID on S1.
    # In that case each accepted queue action must account for exactly one edit.
    try:
        if 'NewUpdateID' in response:
            updated = _number(response['NewUpdateID'])
            if updated == previous:
                raise ValueError('Unchanged revision')
            return updated
        return (previous + 1) & 0xffffffff
    except (TypeError, ValueError) as error:
        raise BackendError('Invalid Sonos queue revision') from error


def select_queue_row(transport, number, total, uri, revision=None):
    """Seek only to the verified occurrence. The client owns the subsequent Play."""
    base = transport.coordinator.base
    sample = queue_page(base, number - 1, 1)
    if (sample[0] != total or not sample[2] or not uri or sample[2][0][0] != uri or
            revision is not None and str(sample[1]) != str(revision)):
        raise BackendError('Queue changed. Select the track again.')
    if transport('GetMediaInfo').get('CurrentURI') != transport.queue_uri:
        transport('SetAVTransportURI', [('CurrentURI', transport.queue_uri), ('CurrentURIMetaData', '')])

    def verify():
        if (transport('GetMediaInfo').get('CurrentURI') != transport.queue_uri
                or queue_page(base, number - 1, 1) != sample):
            raise BackendError('Queue or source changed during track selection.')

    verify()
    transport('Seek', [('Unit', 'TRACK_NR'), ('Target', number)])
    verify()


def reorder_queue(transport, first, count, before, *, total, revision=None, uris=None):
    """One revision-conditional write, followed by exact order verification."""
    from controller_queue import move_order
    base = transport.coordinator.base
    original = _queue_snapshot(base)
    if (len(original.rows) != total or not original.revision
            or revision is not None and str(original.revision) != str(revision)
            or uris is not None and tuple(row[0] for row in original.rows) != uris
            or revision is None and uris is None):
        raise BackendError('Cannot confirm the queue to move. Refresh and try again.')
    order = move_order(total, first, count, before)
    if first <= before <= first + count: return
    transport('ReorderTracksInQueue', [('StartingIndex', first), ('NumberOfTracks', count),
              ('InsertBefore', before), ('UpdateID', original.revision)])
    after = _queue_snapshot(base)
    transport.check()
    if after.revision == original.revision or after.rows != tuple(original.rows[i] for i in order):
        raise BackendError('Could not confirm the new queue order. Refresh before trying again.')


def clear_verified(transport, total, *, revision=None, uris=None):
    """Use conditional range removal, never an unconditional Clear after a popup."""
    base = transport.coordinator.base
    if uris is not None:
        actual = _queue_snapshot(base)
        if len(actual.rows) != total or tuple(row[0] for row in actual.rows) != uris:
            raise BackendError('Cannot confirm the queue to clear.')
        revision = actual.revision
    if not total or not revision: raise BackendError('Cannot confirm the queue to clear.')
    remove_queue_range(transport, 1, total, revision)
    empty, current, _ = queue_page(base, 0, 1)
    transport.check()
    if empty or str(current) == str(revision): raise BackendError('Could not confirm an empty queue.')


def remove_queue_range(call, first, count, update):
    # Zero disables the renderer's conditional write.
    try:
        update = _number(update)
    except ValueError as error:
        raise BackendError('Invalid Sonos queue revision') from error
    if not update:
        raise BackendError('Cannot condition a Sonos removal on a zero revision')
    return call('RemoveTrackRangeFromQueue', [('UpdateID', update), ('StartingIndex', first),
                                              ('NumberOfTracks', count)])


def _verify_insertion(before, after, first, count, revision, items):
    start = first - 1
    staged = after.rows[start:start + count]
    if (after.revision != revision or not 0 <= start <= len(before.rows)
            or len(staged) != count or after.rows[:start] != before.rows[:start]
            or after.rows[start + count:] != before.rows[start:]
            or items is not None and (len(items) != count or not all(
                _same_track(item, row) for item, row in zip(items, staged)))):
        raise BackendError('Sonos queue changed during insertion')
    return staged


@dataclass(frozen=True)
class NativeQueueSelection:
    """The first occurrence of a verified insertion on its original renderer."""
    addressed: SonosEndpoint
    coordinator: SonosEndpoint
    number: int
    total: int
    revision: int
    uri: str

    def select(self, transport):
        if (transport.addressed, transport.coordinator) != (self.addressed, self.coordinator):
            raise PlaybackTargetChanged('Sonos room or coordinator changed after insertion')
        select_queue_row(transport, self.number, self.total, self.uri, self.revision)


class QueueReceipt(dict):
    """Only the three AVTransport fields go on the wire. Policies can use the verified snapshot."""
    def __init__(self, first, count, base, queue, transport=None):
        super().__init__(FirstTrackNumberEnqueued=str(first), NumTracksAdded=str(count),
                         NewQueueLength=str(len(queue.rows)))
        self.queue_base = base
        self.queue_revision = str(queue.revision)
        self.queue_rows = tuple(row[0] for row in queue.rows)
        # Keep only the selected URI and endpoint snapshots for the subsequent
        # Seek. A wrapped writer without a verified target gets no such shortcut.
        self.selection = None
        if isinstance(transport, SonosTransport) and transport.coordinator.base == base:
            self.selection = NativeQueueSelection(transport.addressed, transport.coordinator,
                                                  first, len(queue.rows), queue.revision,
                                                  self.queue_rows[first - 1])


class _UnconfirmedAdd(BackendError):
    """The request might have committed, including after a malformed response."""
    def __init__(self, item):
        super().__init__('Sonos did not confirm the queue addition. Check the queue before retrying.')
        self.item = item


def _check_stage(base, before, first, revision, accepted):
    """Before continuing a batch, probe its last accepted occurrence at the expected revision."""
    index = first + len(accepted) - 2 if accepted else 0
    total, current, page = queue_page(base, index, 1)
    if (current != revision or total != len(before.rows) + len(accepted)
            or (not accepted and page != before.rows[:1])
            or (accepted and (not page or not _same_track(accepted[-1], page[0])))):
        raise BackendError('Sonos queue changed while staging tracks')


def _add(call, candidates, position, as_next, before_retry):
    def send(item):
        try:
            return call('AddURIToQueue', [
                ('EnqueuedURI', item.uri), ('EnqueuedURIMetaData', item.metadata),
                ('DesiredFirstTrackNumberEnqueued', position), ('EnqueueAsNext', int(as_next))])
        except PlaybackTargetChanged:
            raise
        except BackendError as error:
            if isinstance(error.__cause__, sonos_upnp.UPnPFault) and error.__cause__.code is not None:
                raise
            raise _UnconfirmedAdd(item) from error

    item, response = try_encodings(candidates, 'AddURIToQueue', send, before_retry=before_retry)
    try:
        first, added, length = (_number(response[key]) for key in
                                ('FirstTrackNumberEnqueued', 'NumTracksAdded', 'NewQueueLength'))
        if not first or not added or first + added - 1 > length:
            raise ValueError('Invalid Sonos queue position')
    except (KeyError, TypeError, ValueError) as error:
        raise _UnconfirmedAdd(item) from error
    return item, first, added, length, response


def _finish_queue(base, call, before, first, count, revision, items, replace, queue_uri):
    after = _queue_snapshot(base)
    staged = _verify_insertion(before, after, first, count, revision, items)
    if not replace:
        return QueueReceipt(first, count, base, after, call)
    if first != len(before.rows) + 1:
        raise BackendError('Sonos did not stage the replacement at the end of the queue')
    if before.rows:
        removed = remove_queue_range(call, 1, len(before.rows), after.revision)
        revision = _next_revision(after.revision, removed)
        after = _queue_snapshot(base)
        if after != _Queue(revision, staged):
            raise BackendError('Sonos queue changed during replacement')
    if queue_uri:
        def verify():
            if (queue_page(base, 0, 1) != (count, revision, staged[:1])
                    or call('GetMediaInfo', ()).get('CurrentURI') != queue_uri):
                raise BackendError('Sonos queue or source changed before playback')
        play_queue(call, 1, queue_uri, verify=verify)
    return QueueReceipt(1, count, base, after, call)


def _rollback_tracks(base, call, before, first, revision, confirmed, pending):
    """Remove only this exact insertion, never other controllers' later edits."""
    after = _queue_snapshot(base)
    if pending is not None and len(after.rows) == len(before.rows) + len(confirmed) + 1:
        revision = _next_revision(revision, {})
        confirmed = [*confirmed, pending]
    if confirmed:
        _verify_insertion(before, after, first, len(confirmed), revision, confirmed)
        remove_queue_range(call, first, len(confirmed), after.revision)


def enqueue_native_tracks(tracks, base, call, *, replace=False, queue_uri=None, as_next=False,
                          desired=0, confirmed=None, before=None):
    """Stage an ordered sequence of tracks, each with its own encoding alternatives."""
    tracks = tuple(checked_items(options) for options in tracks)
    if not tracks:
        raise BackendError('Incomplete Sonos track list')
    expanded = before is not None
    before = before or _queue_snapshot(base)
    first = desired if as_next and desired else len(before.rows) + 1
    revision, accepted = before.revision, []

    def check_stage():
        _check_stage(base, before, first, revision, accepted)

    try:
        for offset, candidates in enumerate(tracks):
            if offset or expanded:
                check_stage()
            position = first + offset if as_next and (offset or desired) else 0
            item, start, added, length, response = _add(call, candidates, position, as_next and not offset,
                                                        check_stage)
            if not offset and as_next and not desired:
                first = start
            if start != first + offset or added != 1 or length != len(before.rows) + offset + 1:
                raise _UnconfirmedAdd(item)
            revision = _next_revision(revision, response)
            accepted.append(item)
            if confirmed: confirmed(len(accepted))
    except PlaybackTargetChanged:
        raise
    except BackendError as error:
        pending = error.item if isinstance(error, _UnconfirmedAdd) else None
        if accepted or pending:
            try:
                _rollback_tracks(base, call, before, first, revision, accepted, pending)
            except BackendError as cleanup:
                raise BackendError('Could not confirm removal of partially queued tracks') from cleanup
        raise
    return _finish_queue(base, call, before, first, len(accepted), revision, accepted, replace, queue_uri)


def enqueue_native_plan(plan, base, call, *, as_next=False, desired=0, replace=False, queue_uri=None,
                        expected_queue=None):
    """Append first, then conditionally remove the verified prefix and play on the same target."""
    before = _queue_snapshot(base)
    if expected_queue is not None and expected_queue != (len(before.rows), before.revision, before.rows[:1]):
        raise BackendError('Queue changed. Select the music again.')
    # R40 clears the queue in a separate action before adding the replacement
    # as Play Next. Both HA and AVTransport may still report the old cursor.
    # A verified empty queue has no predecessor. For a nonempty queue never
    # guess a different occurrence if the cursor is already out of bounds.
    if as_next and not before.rows:
        desired = 0
    elif as_next and not 0 <= desired <= len(before.rows) + 1:
        raise BackendError('Sonos queue changed before insertion')

    def check_before():
        _check_stage(base, before, 1, before.revision, ())

    # A failed provider lookup after a successful Add would strand a whole
    # collection behind the old queue. Resolve it once, before any mutation.
    expected = None
    if replace and callable(plan.expand_tracks):
        expected = checked_items(plan.expand_tracks())
        check_before()
    try:
        item, first, count, length, response = _add(call, plan.candidates, desired, as_next, check_before)
        if (length != len(before.rows) + count or (not as_next and first != len(before.rows) + 1)
                or (desired and first != desired)):
            raise _UnconfirmedAdd(item)
    except _UnconfirmedAdd as error:
        # A complete, uniquely placed track can be acknowledged from Browse.
        # Never infer a container's contents or authorize a destructive commit
        # from a lost reply.
        after = _queue_snapshot(base)
        if replace or plan.expand_tracks or error.item.uri.startswith(('x-rincon-cpcontainer:', 'x-rincon-playlist:')):
            raise
        first = desired or len(before.rows) + 1
        _verify_insertion(before, after, first, 1, _next_revision(before.revision, {}), (error.item,))
        return QueueReceipt(first, 1, base, after, call)
    except BackendError as error:
        if not sonos_upnp.container_rejected(error, 'AddURIToQueue') or not callable(plan.expand_tracks):
            raise
        # Resolve and validate the complete collection before adding any children.
        tracks = tuple((item,) for item in (expected or checked_items(plan.expand_tracks())))
        return enqueue_native_tracks(tracks, base, call, replace=replace, queue_uri=queue_uri,
                                     as_next=as_next, desired=desired, before=before)

    revision = _next_revision(before.revision, response)
    if expected is not None:
        items = expected
    elif plan.expand_tracks or item.uri.startswith(('x-rincon-cpcontainer:', 'x-rincon-playlist:')):
        # For opaque native collections only the renderer knows the child URIs.
        # Bind the complete returned suffix to this single acknowledged revision.
        items = None
    else:
        items = (item,)
    return _finish_queue(base, call, before, first, count, revision, items, replace, queue_uri)


def _host_from_url(value):
    if not isinstance(value, str) or not value.strip():
        return ''
    text_value = value.strip()
    if '://' in text_value:
        try:
            return (urlsplit(text_value).hostname or '').strip()
        except ValueError:
            return ''
    return text_value.split(':', 1)[0].strip()


def _speaker_candidates(config, backends=None, *, allow_ssdp=True):
    """Yield speaker candidates in priority order. An explicit household is authoritative.

    Priority:
    1. Explicit ``sonos_smapi.host`` in config.
    2. Live speakers from a connected ``SonosBackend`` (preferring the library room).
    3. Sonos entities registered in a connected ``HABackend`` (preferring ``library_entity``).
    4. Configured ``sonos.hosts`` entries.
    5. Local SSDP discovery via ``soco.discovery.any_soco()`` when permitted.
    """
    config = config if isinstance(config, dict) else {}
    settings = config.get('sonos_smapi') or {}
    explicit = _host_from_url(settings.get('host', ''))
    if explicit:
        yield explicit, 'configured'
        return

    menu = config.get('music_menu') or {}
    backends = backends or {}

    sonos = backends.get('sonos')
    if sonos is not None:
        speakers = dict(getattr(sonos, 'speakers', None) or {})
        library = menu.get('library') if isinstance(menu.get('library'), dict) else {}
        preferred_uuid = library.get('id') if library.get('backend') == 'sonos' else None
        ordered = []
        if preferred_uuid and preferred_uuid in speakers:
            ordered.append(speakers[preferred_uuid])
        ordered.extend(s for uuid, s in speakers.items() if uuid != preferred_uuid)
        for speaker in ordered:
            host = _host_from_url(getattr(speaker, 'base', ''))
            if host and getattr(speaker, 'available', None) is not False:
                yield host, 'sonos-backend'
        for speaker in ordered:
            host = _host_from_url(getattr(speaker, 'base', ''))
            if host:
                yield host, 'sonos-backend'

    ha = backends.get('ha')
    if ha is not None:
        line_in = getattr(ha, 'line_in', None)
        bindings = getattr(line_in, 'bindings', None) or {}
        preferred_entity = menu.get('library_entity')
        ordered_entities = []
        if preferred_entity and preferred_entity in bindings:
            ordered_entities.append(preferred_entity)
        ordered_entities.extend(e for e in sorted(bindings) if e != preferred_entity)
        for entity_id in ordered_entities:
            binding = bindings.get(entity_id)
            if binding and getattr(binding, 'is_sonos', False):
                host = _host_from_url(getattr(binding, 'native_url', ''))
                if host:
                    yield host, 'home-assistant'

    for entry in (config.get('sonos') or {}).get('hosts') or ():
        host = _host_from_url(entry)
        if host:
            yield host, 'sonos-hosts'

    if allow_ssdp:
        try:
            import soco
            device = soco.discovery.any_soco()
            if device is not None and getattr(device, 'ip_address', None):
                yield str(device.ip_address), 'ssdp'
        except Exception:
            pass


def resolve_sonos_speaker(config, backends=None, *, allow_ssdp=True):
    return next(_speaker_candidates(config, backends, allow_ssdp=allow_ssdp), ('', ''))


_RECOVERED_HOST = 'CR100_SMAPI_RECOVERED_HOST'
_DISCOVERY_BATCH = 3


def discover_household(config, backends, log, discover=None, *, offset=0):
    # Keep SSDP lazy. Never use a hint as an address in its own right.
    candidates = {}
    for host, source in _speaker_candidates(config, backends, allow_ssdp=False):
        candidates.setdefault(host, source)
    hosts = list(candidates)
    recovered = os.environ.pop(_RECOVERED_HOST, '') if discover is None else ''
    if hosts:
        start = hosts.index(recovered) if recovered in candidates else offset % len(hosts)
        hosts = hosts[start:] + hosts[:start]

    def attempts():
        for host in hosts[:_DISCOVERY_BATCH]:
            yield host, candidates[host]
        if len(hosts) < _DISCOVERY_BATCH and discover is None:
            for host, source in _speaker_candidates(config, backends):
                if host not in candidates:
                    yield host, source
                    break

    tried = False
    for host, source in attempts():
        tried = True
        try:
            return host, source, list((discover or discover_sonos_services)(host))
        except Exception as error:
            log({'event': 'sonos-smapi-discovery-failed', 'speaker': host,
                 'source': source, 'error': type(error).__name__})
    if not tried:
        log({'event': 'sonos-smapi-no-speaker'})
    return None


def retry_discovery(config, backends, log, reload_event):
    """Use the normal player reload path only after discovery recovers."""
    for attempt, delay in enumerate((15, 30, 60, 120, 300), 1):
        if reload_event.wait(delay):
            return
        found = discover_household(config, backends, log, offset=attempt * _DISCOVERY_BATCH)
        if found is not None:
            # zoneplayers reloads with execv. Without the hint the new process
            # would start at the same three unreachable speakers every time.
            os.environ[_RECOVERED_HOST] = found[0]
            log({'event': 'sonos-smapi-discovery-recovered'})
            reload_event.set()
            return


def retry_empty_accounts(host, log, reload_event):
    """A speaker can answer during boot before its household accounts arrive."""
    # Stay on the selected household. An empty but successful response is
    # also valid for a household without services, so never reload on empty.
    for delay in (15, 30, 60, 120, 300):
        if reload_event.wait(delay):
            return
        try:
            accounts = discover_sonos_services(host)
        except Exception as error:
            log({'event': 'sonos-smapi-account-retry-failed', 'error': type(error).__name__})
            continue
        if accounts:
            os.environ[_RECOVERED_HOST] = host
            log({'event': 'sonos-smapi-accounts-recovered'})
            reload_event.set()
            return


def _import_soco():
    try:
        import soco
        from soco.music_services import MusicService
        from soco.music_services.browser import MusicServiceBrowser
        from soco.music_services.browser import playback as browser_playback
        return soco, MusicService, MusicServiceBrowser, browser_playback
    except ImportError as error:
        raise RuntimeError(
            'Sonos SMAPI forwarding requires the forked soco package from requirements.txt'
        ) from error


def discover_sonos_services(speaker_ip, *, timeout=ACCOUNT_TIMEOUT, soco_factory=None):
    """Discover configured music-service accounts on a Sonos household.

    Never includes credentials, tokens, keys, passwords, UDNs, or household IDs
    in the returned metadata dicts; keeps the opaque ``account`` object only
    under the ``_account`` key for internal browser construction.
    """
    if not speaker_ip:
        return []
    if soco_factory is not None:
        return list(soco_factory(speaker_ip, timeout=timeout))

    soco, MusicService, MusicServiceBrowser, _ = _import_soco()
    # SoCo accepts literal IPv4 addresses only, including for configured hostnames.
    speaker_ip = socket.gethostbyname(speaker_ip)
    device = soco.SoCo(speaker_ip)
    try:
        speaker_name = device.deviceProperties.GetZoneAttributes().get('CurrentZoneName', '')
    except Exception:
        speaker_name = ''

    # The fork caches the descriptor table on MusicService. Bind the descriptor
    # read to this household without replacing process-wide SSDP discovery.
    class HouseholdServices(MusicService):
        _music_services_data = None

        @staticmethod
        def _get_music_services_data_xml():
            return MusicService._get_music_services_data_xml(device)

    descriptors = HouseholdServices._get_music_services_data()
    MusicService._music_services_data = descriptors
    services_by_id = {int(row['Id']): row for row in descriptors.values()}
    accounts = MusicServiceBrowser.get_accounts(device, timeout=timeout)
    selected = {}
    for account in accounts:
        sid = int(account.service_id)
        info = services_by_id.get(sid)
        if info is None:
            continue
        needs_reauth = getattr(account, 'token', '') == 'needs_reauth'
        active = not needs_reauth and (
            info['Auth'] == 'Anonymous'
            or bool(getattr(account, 'token', ''))
            or bool(getattr(account, 'username', ''))
        )
        # Keep the first usable account, even if an expired account came first.
        if sid in selected and (selected[sid]['active'] or not active):
            continue
        selected[sid] = {
            'id': sid,
            'name': info['Name'],
            'auth_type': info['Auth'],
            'serial_number': int(getattr(account, 'serial_number', 0) or 0),
            'active': active,
            'needs_reauth': needs_reauth,
            'speaker_ip': speaker_ip,
            'speaker_name': speaker_name,
            '_account': account,
            '_device': device,
        }
    return sorted(selected.values(), key=lambda entry: (entry['name'].lower(), entry['id']))


def _normalize_base_type(item_type):
    if not item_type:
        return ''
    return str(item_type).rsplit('.', 1)[-1].lower()


def _escape_id(item_id):
    return (
        str(item_id)
        .replace(':', '%3a')
        .replace('/', '%2f')
        .replace('?', '%3f')
        .replace('=', '%3d')
        .replace('&', '%26')
        .replace('#', '%23')
    )


def _is_truthy(value):
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in ('1', 'true', 'yes')


def _provider_allows_playback(item):
    """An explicit denial anywhere on this item overrides its type and other flags."""
    raw = getattr(item, 'raw', None)
    if not isinstance(raw, dict):
        raw = {}
    # SoCo keeps legacy SMAPI metadata and modern content JSON in different
    # shapes. Inspect the item's own records only, never children or siblings.
    records = [raw, raw.get('trackMetadata'), raw.get('streamMetadata')]
    content = raw.get('content')
    if isinstance(content, dict):
        records.extend((content, content.get('track'), content.get('container')))
    flags = [fields['canPlay'] for fields in records if isinstance(fields, dict) and 'canPlay' in fields]
    if flags:
        return all(_is_truthy(value) for value in flags)
    return (getattr(item, 'kind', None) != 'mediaCollection'
            or _normalize_base_type(getattr(item, 'item_type', '')) in _PLAYABLE_COLLECTION_TYPES)


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _humanize_category(category):
    text_value = str(category or '').strip()
    if not text_value:
        return 'Search'
    if text_value.isupper() or text_value.islower():
        return text_value.replace('_', ' ').replace('-', ' ').title()
    return text_value


def _validate_image_url(url):
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_URI:
        return ''
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return ''
        if parsed.username is not None or parsed.password is not None or parsed.fragment or parsed.port == 0:
            return ''
        url.strip().encode('ascii')
    except ValueError:
        return ''
    return url.strip()


def _art_connection(parsed):
    """Connect to a checked address once, keeping the original Host and TLS identity."""
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    last_error = ValueError('No permitted artwork address')
    for family, kind, proto, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        ip = getattr(ip, 'ipv4_mapped', None) or ip
        if ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            continue
        if not ip.is_global and not any(ip in network for network in ART_LOCAL_NETWORKS):
            continue
        conn = http.client.HTTPConnection(parsed.hostname, port, timeout=5)
        try:
            conn.sock = socket.socket(family, kind, proto)
            conn.sock.settimeout(5)
            conn.sock.connect(address)
            if parsed.scheme == 'https':
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=parsed.hostname)
            return conn
        except OSError as error:
            conn.close()
            last_error = error
    raise last_error


def _read_art(source):
    for _ in range(5):
        checked = _validate_image_url(source)
        if not checked:
            raise ValueError('Invalid artwork address')
        parsed = urlsplit(checked)
        conn = _art_connection(parsed)
        try:
            path = parsed.path or '/'
            conn.request('GET', path + ('?' + parsed.query if parsed.query else ''),
                         headers={'User-Agent': 'CR100-Bridge/1.0'})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.getheader('Location'):
                    source = urljoin(checked, response.getheader('Location'))
                    continue
                if response.status != 200 or not response.getheader('Content-Type', '').lower().startswith('image/'):
                    raise ValueError('Not an image')
                if int(response.getheader('Content-Length') or 0) > ART_BYTES:
                    raise ValueError('Image too large')
                return response.read(ART_BYTES + 1)
        finally:
            conn.close()
    raise ValueError('Too many artwork redirects')


class SonosSmapiService(SmapiService):
    """Bridge one upstream Sonos SMAPI service (via SoCo) to the CR100."""

    startup_event = 'sonos-smapi-service'
    response_event = 'sonos-smapi'
    preflight_playback = True

    def __init__(
        self,
        host,
        port,
        service_id,
        name,
        upstream_service_id,
        upstream_name,
        browser_factory,
        *,
        log=print,
        playback_builder=None,
    ):
        self.upstream_service_id = int(upstream_service_id)
        self.upstream_name = str(upstream_name)
        self._browser_factory = browser_factory
        self._playback_builder = playback_builder
        self._browser = None
        self._browser_lock = threading.RLock()
        self.lock = threading.RLock()
        self.tokens = IssuedItems()  # sm_<16hex> -> MusicServiceBrowseItem
        self.images = collections.OrderedDict()
        self.image_sources = collections.OrderedDict()
        self.catalog_version = 1
        self._search_categories = None
        self._search_routes = {}
        display_name = (name or upstream_name or 'Music Service').strip()[:MAX_SERVICE_NAME]
        # Fetch provider manifests and search categories only on first use.
        super().__init__(host, port, service_id, display_name, log, capabilities='1')

    def _get_browser(self):
        with self._browser_lock:
            if self._browser is None:
                self._browser = self._browser_factory()
            return self._browser

    def _categories_from_browser(self, browser):
        raw = list(getattr(browser, 'available_search_categories', ()) or ())
        if not raw:
            self._search_categories = []
            return []
        # Hide generic "all" when more specific categories exist so CR100 search stays clean.
        specific = [c for c in raw if str(c).lower() != 'all']
        chosen = specific or raw
        # The fork paginates each variant independently. Give each its own
        # controller row so the index and total always describe one result set.
        variants = getattr(browser, 'available_search_variants', {}) or {}
        self._search_categories = []
        for cat in chosen:
            names = variants.get(cat, ())
            for variant in names if len(names) > 1 else [None]:
                label = _humanize_category(cat)
                key = str(cat)
                if variant is not None:
                    key = 'variant-' + hashlib.sha256(repr((cat, variant)).encode()).hexdigest()[:16]
                    label += ' (' + {'SearchTitle': 'Catalog', 'LibrarySearchTitle': 'Library'}.get(
                        variant, _humanize_category(variant)) + ')'
                self._search_routes[key] = (cat, variant)
                self._search_categories.append((key, label))
        return self._search_categories

    def _get_search_categories(self):
        with self._browser_lock:
            if self._search_categories is not None:
                return list(self._search_categories)
            return self._categories_from_browser(self._get_browser())

    def descriptor(self):
        values = super().descriptor()
        services = ET.fromstring(values['AvailableServiceDescriptorList'])
        services.find('./Service/Policy').set('PollInterval', str(POLL_INTERVAL))
        descriptor = ET.tostring(services, encoding='unicode')
        values['AvailableServiceDescriptorList'] = descriptor
        digest = hashlib.sha256(descriptor.encode()).digest()
        values['AvailableServiceListVersion'] = str(int.from_bytes(digest[:4], 'big') % 2147483647 + 1)
        return values

    def _token_for(self, item):
        with self.lock:
            key_seed = '%s\0%d\0%s\0%s\0%s' % (
                self.tokens.epoch,
                self.upstream_service_id,
                getattr(item, 'item_id', ''),
                getattr(item, 'kind', ''),
                getattr(item, 'source_transport', ''),
            )
            token = _TOKEN_PREFIX + hashlib.sha256(key_seed.encode('utf-8')).hexdigest()[:16]
            self.tokens.remember(token, item, TOKEN_LIMIT)
        return token

    def _lookup_token(self, token):
        with self.lock:
            item = self.tokens.get(token)
            if item is not None:
                self.tokens.move_to_end(token)
            return item

    def _paging(self, args, limit=PAGE_LIMIT):
        try:
            index = int(args.get('index') or 0)
            count = int(args.get('count') or limit)
        except ValueError as error:
            raise SmapiFault('Client.InvalidRequest', 'Invalid paging parameters.') from error
        if index < 0 or count < 0:
            raise SmapiFault('Client.InvalidRequest', 'Invalid paging parameters.')
        return index, min(count, limit)

    def _art_path(self, source):
        checked = _validate_image_url(source)
        if not checked:
            return ''
        key = hashlib.sha256(checked.encode('utf-8')).hexdigest()[:24]
        with self.lock:
            self.image_sources[key] = checked
            self.image_sources.move_to_end(key)
            while len(self.image_sources) > ART_LIMIT:
                self.image_sources.popitem(last=False)
        return 'http://%s:%d/art/%s.jpg' % (self.host, self.port, key)

    def _cr100_collection_type(self, item):
        raw_type = str(getattr(item, 'item_type', '') or '')
        if raw_type in _CR100_COLLECTION_TYPES:
            return raw_type
        base = _normalize_base_type(raw_type)
        if base == 'album':
            return 'album'
        if base in ('playlist', 'artisttracklist'):
            return 'playlist'
        if base == 'artist':
            return 'artist'
        if base == 'albumlist':
            return 'albumList'
        return 'container'

    def _entry_for_item(self, item, wrap=True):
        token = self._token_for(item)
        title = getattr(item, 'title', '') or getattr(item, 'item_id', '') or 'Untitled'
        raw = getattr(item, 'raw', None) or {}
        art_url = getattr(item, 'album_art_uri', '') or raw.get('albumArtURI') or ''
        art = self._art_path(art_url)
        image_field = '<albumArtURI>%s</albumArtURI>' % text(art) if art else ''
        kind = getattr(item, 'kind', 'mediaMetadata')
        base_type = _normalize_base_type(getattr(item, 'item_type', ''))
        playable = 'true' if _provider_allows_playback(item) else 'false'

        if kind == 'mediaCollection':
            item_type = self._cr100_collection_type(item)
            fields = (
                '<id>%s</id><itemType>%s</itemType><title>%s</title>'
                '<canPlay>%s</canPlay><canEnumerate>true</canEnumerate>'
                '<canScroll>false</canScroll><canAddToFavorites>false</canAddToFavorites>%s'
                % (text(token), item_type, text(title), playable, image_field)
            )
            return '<mediaCollection>%s</mediaCollection>' % fields if wrap else fields

        # mediaMetadata: live stream / radio program vs on-demand track/episode
        if base_type in _DIRECT_ITEM_TYPES:
            cr100_type = 'program' if base_type == 'program' else 'stream'
            stream_meta = '<streamMetadata>%s</streamMetadata>' % (
                '<logo>%s</logo>' % text(art) if art else ''
            )
            fields = (
                '<id>%s</id><itemType>%s</itemType><title>%s</title>'
                '<mimeType>audio/mpeg</mimeType>%s'
                '<canPlay>%s</canPlay><canAddToFavorites>false</canAddToFavorites>'
                % (text(token), cr100_type, text(title), stream_meta, playable)
            )
            return '<mediaMetadata>%s</mediaMetadata>' % fields if wrap else fields

        track_meta = raw.get('trackMetadata') if isinstance(raw.get('trackMetadata'), dict) else {}
        artist = getattr(item, 'artist', '') or track_meta.get('artist') or ''
        album = track_meta.get('album') or raw.get('album') or ''
        duration = max(0, _safe_int(track_meta.get('duration', raw.get('duration', 0)), 0))
        if not art:
            meta_art = track_meta.get('albumArtURI') or ''
            if meta_art:
                art = self._art_path(meta_art)
                image_field = '<albumArtURI>%s</albumArtURI>' % text(art) if art else ''
        fields = (
            '<id>%s</id><itemType>track</itemType><title>%s</title>'
            '<mimeType>audio/mpeg</mimeType><trackMetadata>'
            '<artist>%s</artist><album>%s</album><duration>%d</duration>%s'
            '<canPlay>%s</canPlay><canSkip>true</canSkip>'
            '<canAddToFavorites>false</canAddToFavorites></trackMetadata>'
            % (text(token), text(title), text(artist), text(album), duration, image_field, playable)
        )
        return '<mediaMetadata>%s</mediaMetadata>' % fields if wrap else fields

    def _page_xml(self, items_xml, index, total, wrapper):
        return (
            '<%s><index>%d</index><count>%d</count><total>%d</total>%s</%s>'
            % (wrapper, index, len(items_xml), total, ''.join(items_xml), wrapper)
        )

    def dispatch(self, method, args):
        if method == 'getLastUpdate':
            with self.lock:
                version = self.tokens.revision(self.catalog_version)
            return (
                '<getLastUpdateResult><catalog>%s</catalog><favorites>%s</favorites>'
                '<pollInterval>%d</pollInterval></getLastUpdateResult>'
                % (version, version, POLL_INTERVAL)
            )
        if method == 'getMediaURI':
            raise SmapiFault(
                'Client.InvalidRequest',
                'Play this item through a Sonos room.',
            )
        if method == 'getSessionId':
            raise SmapiFault('Client.InvalidRequest', 'Service uses Sonos household auth.')
        return super().dispatch(method, args)

    def node(self, item_id):
        if not item_id:
            raise LookupError('Missing item id')
        item = self._lookup_token(item_id)
        if item is not None:
            return item
        raise LookupError('Item is no longer in cache; browse again.')

    def entry(self, node, wrap=True):
        return self._entry_for_item(node, wrap=wrap)

    def get_metadata(self, args):
        item_id = (args.get('id') or '').strip() or 'root'
        index, count = self._paging(args)

        if item_id == 'search':
            categories = self._get_search_categories()
            chosen = categories[index:index + count]
            entries = [
                '<mediaCollection><id>%s</id><itemType>search</itemType><title>%s</title>'
                '<canPlay>false</canPlay><canEnumerate>true</canEnumerate>'
                '<canScroll>false</canScroll><canAddToFavorites>false</canAddToFavorites>'
                '</mediaCollection>' % (text(cat_id), text(label))
                for cat_id, label in chosen
            ]
            return self._page_xml(entries, index, len(categories), 'getMetadataResult')

        with self._browser_lock:
            browser = self._get_browser()
            if item_id == 'root':
                result = browser.get_metadata('root', index=index, count=count)
            else:
                target = self._lookup_token(item_id)
                if target is None:
                    raise LookupError('Item is no longer in cache; browse again.')
                result = browser.get_metadata(target, index=index, count=count)

        # Some modern content views return all items ignoring index/count; slice safely.
        items = list(result.items)
        total = int(result.total) if getattr(result, 'total', None) is not None else len(items)
        if getattr(result, 'transport', '') == 'content' and (index > 0 or len(items) > count):
            total = len(items)
            items = items[index:index + count]
        elif len(items) > count:
            items = items[:count]
        entries = [self._entry_for_item(item) for item in items]
        return self._page_xml(entries, index, max(total, index + len(entries)), 'getMetadataResult')

    def search(self, args):
        category = (args.get('id') or '').strip()
        term = (args.get('term') or '').strip()
        index, count = self._paging(args)
        if not category:
            raise LookupError('Missing search category')
        if not term:
            return self._page_xml([], index, 0, 'searchResult')
        if len(term) > 500:
            raise SmapiFault('Client.InvalidRequest', 'Search text is too long.')
        valid = {cat_id for cat_id, _ in self._get_search_categories()}
        if category not in valid:
            raise LookupError('Unknown search category')
        with self._browser_lock:
            browser = self._get_browser()
            category, variant = self._search_routes[category]
            options = {'variant': variant} if variant is not None else {}
            result = browser.search(category, term, index=index, count=count, **options)
        items = list(result.items)[:count]
        total = int(result.total) if getattr(result, 'total', None) is not None else len(items)
        entries = [self._entry_for_item(item) for item in items]
        return self._page_xml(entries, index, max(total, index + len(entries)), 'searchResult')

    # --- Artwork proxy ------------------------------------------------------------
    def _fetch_art(self, source):
        return artwork_jpeg(_read_art(source))

    def handle_get(self, request):
        match = re.fullmatch(r'/art/([a-f0-9]{24})\.jpg', urlsplit(request.path).path)
        if not match:
            self.reply(request, 404, b'Not found', 'text/plain')
            return
        key = match[1]
        with self.lock:
            image = self.images.get(key)
            source = self.image_sources.get(key)
        if image is None and source:
            try:
                image = self._fetch_art(source)
            except (OSError, ValueError, ImportError, http.client.HTTPException):
                image = None
            if image:
                with self.lock:
                    self.images[key] = image
                    self.images.move_to_end(key)
                    while len(self.images) > ART_LIMIT:
                        self.images.popitem(last=False)
        if image:
            self.reply(request, 200, image, 'image/jpeg')
        else:
            self.reply(request, 404, b'Not found', 'text/plain')

    # --- Ownership & native playback resolution -----------------------------------
    @staticmethod
    def _split_uri(uri):
        if not isinstance(uri, str) or len(uri) > MAX_URI:
            raise ValueError('Invalid playback URI')
        uri = uri.replace('&amp;', '&')
        if not uri or any(c.isspace() or ord(c) < 32 for c in uri) or '#' in uri:
            raise ValueError('Invalid playback URI')
        path, marker, query = uri.partition('?')
        if marker and not query:
            raise ValueError('Empty playback query')
        params = {}
        if query:
            if _BAD_PERCENT.search(query):
                raise ValueError('Malformed playback query')
            for key, value in parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=6):
                params[key] = value
        return path, params

    @staticmethod
    def _didl_accounts(metadata):
        if not metadata or not isinstance(metadata, str) or len(metadata) > MAX_METADATA:
            return []
        if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', metadata, flags=re.I):
            raise ValueError('DTD declarations are unsupported')
        root = ET.fromstring(metadata)
        if root.tag not in ('DIDL-Lite', '{%s}DIDL-Lite' % _DIDL_NS):
            raise ValueError('Expected DIDL-Lite metadata')
        stack, count = [(root, 0)], 0
        while stack:
            node, depth = stack.pop()
            count += 1
            if count > MAX_XML_NODES or depth > MAX_XML_DEPTH:
                raise ValueError('Playback metadata is too complex')
            stack.extend((child, depth + 1) for child in node)
        accounts = []
        for elem in root.iter():
            if elem.tag.rsplit('}', 1)[-1] == 'desc' and elem.attrib.get('id') == 'cdudn':
                match = _ACCOUNT_RE.fullmatch((elem.text or '').strip())
                if match:
                    accounts.append(match.group(1))
        return accounts

    def owns(self, uri, metadata=''):
        try:
            path, params = self._split_uri(uri)
            if path.startswith(('x-sonos-http:', 'x-sonosapi-stream:', 'x-sonosapi-radio:',
                                'x-rincon-cpcontainer:')) and params.get('sid') == str(self.service_id):
                return True
        except ValueError:
            pass
        try:
            return str(self.service_type) in self._didl_accounts(metadata)
        except (ET.ParseError, ValueError):
            return False

    @staticmethod
    def _decode_token(raw_value, *, strip_header=False):
        value = raw_value
        for _ in range(3):
            if '%' not in value:
                break
            if _BAD_PERCENT.search(value):
                raise ValueError('Malformed playback item encoding')
            value = unquote(value, encoding='utf-8', errors='strict')
        if strip_header:
            value = _HEADER_RE.sub('', value, count=1)
        if not _TOKEN_RE.fullmatch(value):
            raise ValueError('Unsupported music service item identifier')
        return value

    def _extract_token(self, uri, metadata=''):
        path, params = self._split_uri(uri)
        sid = params.get('sid')
        if sid is not None and sid != str(self.service_id):
            raise ValueError('Playback belongs to a different music service')
        accounts = self._didl_accounts(metadata) if metadata else []
        if accounts and any(acc != str(self.service_type) for acc in accounts):
            raise ValueError('Playback belongs to a different music service')
        if sid is None and not accounts:
            raise ValueError('Playback has no music service identity')

        if path.startswith('x-sonos-http:'):
            payload = path[len('x-sonos-http:'):]
            if payload.endswith('.mp3'):
                payload = payload[:-4]
            return self._decode_token(payload)
        if path.startswith('x-sonosapi-stream:'):
            return self._decode_token(path[len('x-sonosapi-stream:'):])
        if path.startswith('x-sonosapi-radio:'):
            return self._decode_token(path[len('x-sonosapi-radio:'):])
        if path.startswith('x-rincon-cpcontainer:'):
            return self._decode_token(path[len('x-rincon-cpcontainer:'):], strip_header=True)
        raise ValueError('Unsupported playback URI')

    def _build_native_item_queue_entry(self, browser, item):
        if self._playback_builder is not None:
            return self._playback_builder(browser, item)
        _, _, _, browser_playback = _import_soco()
        item_id, item_type, mime, title = browser_playback.resolve_item(browser, item)
        uri = browser_playback.build_uri(browser, item_id, item_type, mime)
        metadata = browser_playback.build_metadata(browser, item_id, title or item.title, item_type, mime, uri)
        return QueueItem(uri, metadata), item_type

    def _build_container_queue_entry(self, browser, item):
        base_type = _normalize_base_type(getattr(item, 'item_type', ''))
        prefix, upnp_class = _CONTAINER_TYPES.get(
            base_type, ('1006206c', 'object.container.playlistContainer')
        )
        encoded = _escape_id(item.item_id)
        service_id = int(browser.service_id)
        serial = int(getattr(browser.account, 'serial_number', 0) or 0)
        desc = getattr(browser.account, 'udn', '') or getattr(browser.music_service, 'desc', '')
        uri = 'x-rincon-cpcontainer:%s%s?sid=%d&flags=8300&sn=%d' % (prefix, encoded, service_id, serial)
        metadata = (
            '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            '<container id="%s%s" parentID="-1" restricted="true">'
            '<dc:title>%s</dc:title><upnp:class>%s</upnp:class>'
            '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">%s</desc>'
            '</container></DIDL-Lite>'
            % (prefix, encoded, html.escape(item.title or ''), upnp_class, html.escape(desc))
        )
        return QueueItem(uri, metadata)

    def _expand_container_tracks(self, item):
        # Resolve every page before adding anything. A failed page must never
        # turn into a successful but incomplete queue operation.
        try:
            with self._browser_lock:
                browser = self._get_browser()
                entries = []
                index = 0
                total = None
                deadline = time.monotonic() + EXPAND_SECONDS
                while True:
                    page = browser.get_metadata(item, index=index, count=EXPAND_PAGE_SIZE)
                    if total is None:
                        total = page.total
                    if (page.index != index or not page.items or page.total != total
                            or not index + len(page.items) <= total <= EXPAND_MAX_TRACKS):
                        raise ValueError('Incomplete or oversized collection')
                    for child in page.items:
                        if (child.kind != 'mediaMetadata' or not _provider_allows_playback(child)
                                or time.monotonic() >= deadline):
                            raise ValueError('Unsupported or slow collection')
                        queue_item, resolved = self._build_native_item_queue_entry(browser, child)
                        if _normalize_base_type(resolved) in _DIRECT_ITEM_TYPES or time.monotonic() >= deadline:
                            raise ValueError('Cannot enqueue collection')
                        entries.append(queue_item)
                    index += len(page.items)
                    if index >= page.total:
                        return tuple(entries)
        except Exception as error:
            raise ValueError('Could not load all tracks from %s.' % self.name) from error

    def _spotify_fallback(self, item):
        if self.upstream_service_id not in SPOTIFY_UPSTREAM_IDS:
            return None, None
        match = _SPOTIFY_CANONICAL.fullmatch(str(getattr(item, 'item_id', '') or ''))
        if not match:
            return None, None
        return match.group(0), _SPOTIFY_MEDIA_TYPE[match.group(1)]

    def resolve_playback(self, uri, metadata='', controller_ip=None):
        result, _ = self.prepare_playback(uri, metadata, controller_ip)
        return result

    def _playback_identity(self, browser, item):
        # The player uses the account serial in the URI and the UDN in DIDL.
        # Compare scalar values as well as objects, since both can change in place.
        account = getattr(browser, 'account', None)
        return (self.service_id, self.upstream_service_id, self.catalog_version,
                getattr(browser, 'service_id', None), getattr(account, 'service_id', None),
                getattr(account, 'username', None),
                getattr(account, 'serial_number', None), getattr(account, 'udn', None)
                or getattr(getattr(browser, 'music_service', None), 'desc', None),
                item.item_id, item.kind, getattr(item, 'item_type', ''), getattr(item, 'source_transport', ''))

    def prepare_playback(self, uri, metadata='', controller_ip=None):
        """Resolve once, then check the local token and account without any provider calls."""
        if self._closed:
            raise ValueError('Music service is closed.')
        token = self._extract_token(uri, metadata)
        item = self._lookup_token(token)
        if item is None:
            raise ValueError('Item is no longer in cache; browse again before playing.')

        if not _provider_allows_playback(item):
            if item.kind == 'mediaCollection':
                raise ValueError('This folder cannot be played directly; open it to choose a track.')
            raise ValueError('This item is unavailable for playback.')
        fallback_uri, fallback_kind = self._spotify_fallback(item)

        # AVTransport preflight and execution both translate ValueError to a
        # SOAP fault. Keep provider exceptions and account details off the wire.
        try:
            with self._browser_lock:
                browser = self._get_browser()
                account = getattr(browser, 'account', None)
                # SoCo may obtain or refresh a token during resolution. Detect
                # its loss without retaining the token or rejecting a refresh.
                had_token = bool(getattr(account, 'token', None))
                identity = self._playback_identity(browser, item)
                if item.kind == 'mediaCollection':
                    queue_item = self._build_container_queue_entry(browser, item)
                    direct = False
                else:
                    queue_item, resolved_type = self._build_native_item_queue_entry(browser, item)
                    direct = _normalize_base_type(resolved_type) in _DIRECT_ITEM_TYPES
        except Exception as error:
            raise ValueError('Could not resolve this %s item for playback.' % self.name) from error

        def revalidate():
            current_token = getattr(account, 'token', None)
            if (self._closed or self._browser is not browser or getattr(browser, 'account', None) is not account
                    or current_token == 'needs_reauth' or (had_token and not current_token)
                    or self._lookup_token(token) is not item or not _provider_allows_playback(item)
                    or self._playback_identity(browser, item) != identity):
                raise ValueError('Music service item or account changed. Browse again.')

        def expand():
            revalidate()
            tracks = self._expand_container_tracks(item)
            revalidate()
            return tracks

        revalidate()
        plan = NativeSmapiPlan(
            candidates=(queue_item,),
            direct=direct,
            service_name=self.name,
            fallback_uri=fallback_uri,
            fallback_kind=fallback_kind,
            expand_tracks=expand if item.kind == 'mediaCollection' else None,
        )
        return (queue_item.uri, plan), revalidate

    def error_fault(self, error):
        if isinstance(error, SmapiFault):
            return error.code, str(error)
        if isinstance(error, LookupError):
            return 'Client.ItemNotFound', str(error)
        name = type(error).__name__
        if name == 'MusicServiceAuthException':
            return 'Client.LoginInvalid', '%s needs to be reauthorized in the Sonos app.' % self.name
        if name == 'MusicServiceException':
            return 'Server.ServiceUnavailable', '%s is unavailable right now.' % self.name
        return super().error_fault(error)


def spotify_mode(config):
    """Return 'bridge' (default) or 'sonos' for Spotify management."""
    from music_service_registry import provider_settings
    settings = provider_settings(config, 'spotify')
    mode = str(settings.get('mode') or 'bridge').strip().lower()
    if mode not in ('bridge', 'sonos'):
        raise ValueError('Spotify mode must be "bridge" or "sonos"')
    return mode


def controller_service_ids(upstream_ids, base, reserved):
    """Fit (id * 256 + 7) in the CR100's 16-bit service type."""
    # Allocate before filtering disabled or expired accounts. Resolve collisions
    # in numeric order so discovery order and enable switches cannot move IDs.
    taken = set(reserved)
    result = {}
    for sid in sorted(set(upstream_ids)):
        for offset in range(255):
            candidate = 1 + (base + sid - 1 + offset) % 255
            if candidate not in taken:
                result[sid] = candidate
                taken.add(candidate)
                break
    return result


def build_forwarded_services(
    config,
    context,
    *,
    used_ids=(),
    used_ports=(),
    discover=None,
    browser_builder=None,
    playback_builder=None,
):
    """Construct SonosSmapiService instances for enabled forwarded household services."""
    from music_service_registry import provider_settings

    smapi_settings = config.get('sonos_smapi') or {}
    if smapi_settings and not isinstance(smapi_settings, dict):
        raise ValueError('sonos_smapi must be a configuration object')

    sp_settings = provider_settings(config, 'spotify')
    sp_mode = spotify_mode(config)
    sp_enabled = bool(sp_settings) and sp_settings.get('enabled', True)
    want_sonos_spotify = sp_mode == 'sonos' and sp_enabled
    want_forwarding = bool(smapi_settings.get('enabled', False))

    if not want_forwarding and not want_sonos_spotify:
        return []

    household = discover_household(config, context.backends, context.log, discover)
    if household is None:
        if context.reload_event is not None:
            threading.Thread(target=retry_discovery, name='smapi-recovery', daemon=True,
                             args=(config, context.backends, context.log, context.reload_event)).start()
        return []
    speaker_ip, source, discovered = household
    if not discovered and context.reload_event is not None:
        context.log({'event': 'sonos-smapi-empty-accounts', 'source': source})
        threading.Thread(target=retry_empty_accounts, name='smapi-accounts',
                         args=(speaker_ip, context.log, context.reload_event), daemon=True).start()
        return []

    disabled = {int(sid) for sid in (smapi_settings.get('disabled_services') or []) if str(sid).isdecimal()}
    selected = []
    for entry in discovered:
        sid = int(entry['id'])
        if not entry.get('active', False):
            continue
        if sid in SPOTIFY_UPSTREAM_IDS:
            if not want_sonos_spotify:
                continue
            display_name = (sp_settings.get('name') or 'Spotify').strip() or 'Spotify'
            selected.append((entry, display_name))
        elif want_forwarding and sid not in disabled:
            selected.append((entry, entry['name']))

    if not selected:
        return []

    allocated_ids = set(RESERVED_SERVICE_IDS) | {int(v) for v in used_ids}
    allocated_ports = {int(v) for v in used_ports if int(v) > 0}
    base_id = int(smapi_settings.get('base_service_id', DEFAULT_BASE_SERVICE_ID))
    base_port = int(smapi_settings.get('base_port', DEFAULT_BASE_PORT))

    ids = controller_service_ids((int(e['id']) for e in discovered), base_id, allocated_ids)

    def slot(base, sid, reserved):
        # Index into the complete space of available slots, independent of
        # which other household accounts are installed, enabled or expired.
        value = base + sid
        for occupied in sorted(reserved):
            if base <= occupied <= value:
                value += 1
        return value

    created = []
    try:
        for entry, display_name in selected:
            sid = int(entry['id'])
            virtual_id = ids.get(sid)
            if virtual_id is None:
                context.log({'event': 'sonos-smapi-invalid-id', 'upstream_id': sid})
                continue
            port = slot(base_port, sid, allocated_ports) if base_port else 0
            if not 0 <= port <= 65535:
                port = 0

            def make_factory(item_entry=entry):
                if browser_builder is not None:
                    return browser_builder(item_entry)
                _, _, MusicServiceBrowser, _ = _import_soco()
                return MusicServiceBrowser(
                    item_entry['name'],
                    account=item_entry['_account'],
                    device=item_entry['_device'],
                    allow_credential_refresh=True,
                )

            try:
                service = SonosSmapiService(
                    context.listen_ip,
                    port,
                    virtual_id,
                    display_name,
                    entry['id'],
                    entry['name'],
                    make_factory,
                    log=context.log,
                    playback_builder=playback_builder,
                )
            except OSError:
                # If the deterministic port is busy, fall back to an ephemeral port.
                service = SonosSmapiService(
                    context.listen_ip,
                    0,
                    virtual_id,
                    display_name,
                    entry['id'],
                    entry['name'],
                    make_factory,
                    log=context.log,
                    playback_builder=playback_builder,
                )
            created.append(service)
            context.log({
                'event': 'sonos-smapi-registered',
                'service': display_name,
                'upstream_id': entry['id'],
                'virtual_id': virtual_id,
                'port': service.port,
                'speaker': speaker_ip,
                'source': source,
            })
        return created
    except BaseException:
        for service in reversed(created):
            try:
                service.close()
            except Exception:
                pass
        raise
