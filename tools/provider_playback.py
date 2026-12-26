"""Prepare music-service items and keep Sonos writes on their original renderer.

Adapters translate a provider URI/type into ordered QueueItem candidates. A
registry materializes and validates the whole plan first. Home Assistant passes its
provider URI/type to the integration, which owns that translation itself.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Iterable, Protocol

from backends import BackendError
from sonos_upnp import DIDL_OPEN, container_rejected, same_stream_uri


_write_checks = ContextVar('provider_write_checks', default=())


@contextmanager
def guard_writes(verify):
    """Keep nested selection and policy checks local to this synchronous command."""
    token = _write_checks.set((*_write_checks.get(), verify))
    try:
        yield
    finally:
        _write_checks.reset(token)


def check_writes():
    """Revalidate after blocking work, immediately before a renderer mutation."""
    for verify in _write_checks.get():
        verify()


@dataclass(frozen=True)
class QueueItem:
    uri: str
    metadata: str


@dataclass(frozen=True)
class SonosEndpoint:
    """Snapshot immutable values. A speaker's address or group can change in place."""
    key: str                 # HA entity id or Sonos UUID
    uuid: str
    base: str
    members: frozenset[str] | None = None
    connection_generation: int | None = None


class PlaybackTargetChanged(BackendError):
    """The original receiver cannot be verified. Do not try cleanup on it."""


class SonosTransport:
    """Pin both the addressed room and its coordinator across a sequence of writes."""
    def __init__(self, endpoints, send):
        self._endpoints, self._send = endpoints, send
        self.addressed, self.coordinator = endpoints()

    @property
    def queue_uri(self):
        return 'x-rincon-queue:%s#0' % self.coordinator.uuid

    def check(self):
        try:
            current = self._endpoints()
        except BackendError as error:
            raise PlaybackTargetChanged(str(error)) from error
        if current != (self.addressed, self.coordinator):
            raise PlaybackTargetChanged('Sonos room or coordinator changed during playback')

    def __call__(self, action, args=(), ignore=()):
        if not action.startswith('Get'):
            try:
                check_writes()
            except PlaybackTargetChanged:
                raise
            except (BackendError, ValueError) as error:
                # This command has not been sent. In particular it is not
                # an ambiguous Add acknowledgement or an encoding rejection.
                raise PlaybackTargetChanged(str(error)) from error
        self.check()
        try:
            return self._send(self.coordinator, action, args, ignore)
        finally:
            self.check()

    def verify_selection(self, uri):
        """Confirm the selected source, allowing the radio URI aliases Sonos reports."""
        if not same_stream_uri(self('GetMediaInfo').get('CurrentURI'), uri):
            raise BackendError('Sonos source changed before playback')

    def play_stream(self, candidates):
        def select(item):
            return self('SetAVTransportURI', [('CurrentURI', item.uri), ('CurrentURIMetaData', item.metadata)])
        selected, _ = try_encodings(candidates, 'SetAVTransportURI', select)
        self.verify_selection(selected.uri)
        self('Play', [('Speed', 1)])


def checked_items(candidates):
    """Materialize every encoding or track before the first write."""
    try:
        items = tuple(candidates)
    except TypeError as error:
        raise BackendError('Invalid Sonos playback plan') from error
    if not items or any(not isinstance(item, QueueItem) or not isinstance(item.uri, str)
                        or not item.uri.strip() or not isinstance(item.metadata, str) for item in items):
        raise BackendError('Invalid Sonos playback plan')
    return items


def try_encodings(candidates, action, send, *, before_retry=None):
    """The alternate account/format is safe only if the speaker rejected this write."""
    failure = None
    for item in checked_items(candidates):
        if failure and before_retry:
            before_retry()
        try:
            return item, send(item)
        except BackendError as error:
            if not container_rejected(error, action):
                raise
            failure = error
    raise failure or BackendError('Empty Sonos playback plan')


def play_queue(call, number, queue_uri=None, *, verify=None):
    """Keep the same target and, when staging music, the same queue through Play."""
    if queue_uri:
        call('SetAVTransportURI', [('CurrentURI', queue_uri), ('CurrentURIMetaData', '')])
    if verify: verify()
    call('Seek', [('Unit', 'TRACK_NR'), ('Target', number)])
    if verify: verify()
    call('Play', [('Speed', 1)])


class SonosPlaybackAdapter(Protocol):
    def prepare(self, uri: str, kind: str | None) -> Iterable[QueueItem]:
        """Validate an item and return native encodings in retry order, without I/O."""
        ...


class SonosPlaybackRegistry:
    """URI scheme -> adapter with prepare(uri, kind) -> QueueItem candidates.

    Register another provider on a backend's playback_adapters without changing
    SonosRoom. prepare() must validate the item and return candidates in retry
    order; it must not mutate a player. kind is None for the legacy share() call.
    """
    def __init__(self, adapters=None):
        self.adapters: dict[str, SonosPlaybackAdapter] = {}
        for scheme, adapter in (adapters or {}).items():
            self.register(scheme, adapter)

    def register(self, scheme, adapter):
        if not isinstance(scheme, str) or not re.fullmatch(r'[a-z][a-z0-9+.-]*', scheme):
            raise ValueError('Expected a lowercase provider URI scheme')
        if not callable(getattr(adapter, 'prepare', None)):
            raise TypeError('A playback adapter must implement prepare(uri, kind)')
        self.adapters[scheme] = adapter

    def prepare(self, uri, kind=None):
        if not isinstance(uri, str) or ':' not in uri:
            raise BackendError('Expected a music-service URI')
        scheme = uri.partition(':')[0].lower()
        adapter = self.adapters.get(scheme)
        if adapter is None:
            raise BackendError('Music service %r is not supported for direct Sonos playback' % scheme)
        return checked_items(adapter.prepare(uri, kind))


class SpotifyPlaybackAdapter:
    """Spotify share links, trying the global/EU account then the US account."""
    services = (2311, 3079)
    kinds = {
        # Spotify URI kind -> (HA type, enqueue prefix, item key, UPnP class).
        'track': ('music', '', '00032020', 'object.item.audioItem.musicTrack'),
        'album': ('album', 'x-rincon-cpcontainer:1004206c', '00040000',
                  'object.container.album.musicAlbum'),
        'playlist': ('playlist', 'x-rincon-cpcontainer:1006206c', '1006206c',
                     'object.container.playlistContainer'),
    }

    def prepare(self, uri, kind=None):
        match = re.fullmatch(r'spotify:(track|album|playlist):(\w+)', uri)
        if not match:
            raise BackendError('Not a supported Spotify item: %s' % uri)
        media_type, prefix, key, upnp_class = self.kinds[match.group(1)]
        if kind is not None and kind != media_type:
            raise BackendError('Spotify item type %r does not match %r' % (kind, media_type))
        encoded = uri.replace(':', '%3a')
        items = []
        for service in self.services:
            metadata = (DIDL_OPEN + '<item id="%s%s" restricted="true"><upnp:class>%s</upnp:class>'
                        '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">'
                        'SA_RINCON%d_X_#Svc%d-0-Token</desc></item></DIDL-Lite>') % (
                            key, encoded, upnp_class, service, service)
            items.append(QueueItem(prefix + encoded, metadata))
        return items


def default_sonos_playback():
    """An independent registry so adding a provider affects only this backend."""
    return SonosPlaybackRegistry({'spotify': SpotifyPlaybackAdapter()})
