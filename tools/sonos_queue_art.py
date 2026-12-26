"""Read missing queue artwork from Sonos without changing its queue or transport.

HA's sonos.get_queue response omits albumArtURI. The backend's cached HA binding
identifies the speaker. A bounded ContentDirectory Browse supplies the visible art.
Both queue position and resource URI must match before artwork is used.
"""
from __future__ import annotations

import collections
import ipaddress
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

ART_TTL = 30
ERROR_TTL = 5
NETWORK_TIMEOUT = 2
MAX_PAGE = 100
MAX_RESPONSE = 1024 * 1024
MAX_CACHE = 32
SERVICE = 'urn:schemas-upnp-org:service:ContentDirectory:1'
SOAP_NS = 'http://schemas.xmlsoap.org/soap/envelope/'
DIDL_NS = 'urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/'
UPNP_NS = 'urn:schemas-upnp-org:metadata-1-0/upnp/'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _device_base(url):
    """Accept the Sonos HTTP endpoint advertised by HA, without credentials."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
        address = ipaddress.IPv4Address(parts.hostname or '')
        if parts.scheme != 'http' or parts.port != 1400 or parts.username or parts.password \
                or parts.query or parts.fragment or address.is_unspecified or address.is_multicast \
                or address.is_loopback or address.is_link_local:
            return None
    except ValueError:
        return None
    return 'http://%s:1400' % address


def _coordinator(ha, entity, member=None):
    state = ha.state(entity)
    if not state or (isinstance(state, dict) and state.get('state') in ('unavailable', 'unknown')): return None
    attributes = state.get('attributes') if isinstance(state, dict) else None
    members = attributes.get('group_members') if isinstance(attributes, dict) else None
    if members is None: return entity if member is None else None
    if isinstance(members, list) and entity in members and (member is None or member in members) \
            and all(isinstance(m, str) and m for m in members):
        return members[0]
    return None


def queue_target(ha, binding, entity):
    """Use the same cached HA group and registry identities for the queue and its art."""
    coordinator = _coordinator(ha, entity)
    room = binding(entity)
    if not coordinator or not room or not room.is_sonos: return None
    if coordinator == entity: return coordinator, room, room
    leader = binding(coordinator)
    if not leader or not leader.is_sonos or leader.group_key != room.group_key: return None
    if _coordinator(ha, coordinator, member=entity) != coordinator: return None
    return coordinator, room, leader


def _art_url(base, value):
    """Return only /getaa on the approved Sonos origin, never an arbitrary URL."""
    if not isinstance(value, str) or not value or len(value) > 8192 \
            or any(ord(ch) < 32 or ch.isspace() for ch in value):
        return ''
    try:
        joined = urljoin(base + '/', value)
        parts = urlsplit(joined)
        approved = urlsplit(base)
        if (parts.scheme, parts.hostname, parts.port) != (approved.scheme, approved.hostname, approved.port) \
                or parts.username or parts.password or parts.fragment or parts.path != '/getaa':
            return ''
    except ValueError:
        return ''
    return joined


def _xml(data):
    if len(data) > MAX_RESPONSE or re.search(br'<!\s*(?:DOCTYPE|ENTITY)\b', data, re.I):
        raise ValueError('Invalid Sonos XML response')
    root = ET.fromstring(data)
    stack, count = [(root, 0)], 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > 4096 or depth > 24:
            raise ValueError('Sonos XML response is too complex')
        stack.extend((child, depth + 1) for child in node)
    return root


class SonosQueueArt:
    def __init__(self, ha, log=print, opener=None, *, binding=None):
        self.ha, self.log, self.binding = ha, log, binding
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        self.lock = threading.RLock()
        self.cache = collections.OrderedDict()
        self.fetching = {}

    def _source(self, entity):
        if self.binding is None: return None   # standalone callers without a trusted cached endpoint
        try:
            target = queue_target(self.ha, self.binding, entity)
        except Exception:
            self.log({'event': 'queue-art-binding-unavailable', 'entity': entity})
            return None
        if not target: return None
        coordinator, _, leader = target
        base = _device_base(leader.native_url)
        return (coordinator, leader, base) if base else None

    def lookup(self, entity, uris, start=0):
        """Return page-relative index -> art URL; failures never prevent browsing.

        uris must be the HA resource URIs at the requested zero-based start.
        The cache key includes them so queue edits cannot attach old art to a
        new row. One native Browse covers the whole visible page, not each row.
        """
        if not uris or not 0 <= start <= 1_000_000 or len(uris) > MAX_PAGE:
            return {}
        source = self._source(entity)
        if not source:
            return {}
        key = (source, start, tuple(uris))
        with self.lock:
            now = time.monotonic()
            # Reuse a previously browsed page for a later single-item hover.
            for cached_key, (until, images) in reversed(self.cache.items()):
                origin, first, resources = cached_key
                offset = start - first
                if until > now and origin == source and offset >= 0 \
                        and resources[offset:offset + len(uris)] == tuple(uris):
                    return {index - offset: image for index, image in images.items()
                            if offset <= index < offset + len(uris)}
            waiter = self.fetching.get(key)
            if waiter is None:
                self.fetching[key] = threading.Event()
        if waiter is not None:
            if not waiter.wait(NETWORK_TIMEOUT + 1): return {}
            if source != self._source(entity): return {}
            with self.lock:
                return dict(self.cache.get(key, (0, {}))[1])
        art, ttl = {}, ART_TTL
        try:
            art = self._browse(source[2], uris, start)
        except Exception:
            ttl = ERROR_TTL
            self.log({'event': 'queue-art-unavailable', 'entity': entity})
        current = source == self._source(entity)
        with self.lock:
            if current:
                self.cache[key] = (time.monotonic() + ttl, art)
                self.cache.move_to_end(key)
                while len(self.cache) > MAX_CACHE:
                    self.cache.popitem(last=False)
            self.fetching.pop(key).set()
            return dict(art) if current else {}

    def _browse(self, base, uris, start):
        body = ('<s:Envelope xmlns:s="%s"><s:Body><u:Browse xmlns:u="%s">'
                '<ObjectID>Q:0</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>'
                '<Filter>*</Filter><StartingIndex>%d</StartingIndex><RequestedCount>%d</RequestedCount>'
                '<SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>'
                % (SOAP_NS, SERVICE, start, len(uris)))
        request = urllib.request.Request(base + '/MediaServer/ContentDirectory/Control', data=body.encode(),
                                         headers={'Content-Type': 'text/xml; charset="utf-8"',
                                                  'SOAPACTION': '"%s#Browse"' % SERVICE})
        with self.opener.open(request, timeout=NETWORK_TIMEOUT) as response:
            data = response.read(MAX_RESPONSE + 1)
        outer = _xml(data)
        result = outer.find('./{%s}Body/{%s}BrowseResponse/Result' % (SOAP_NS, SERVICE))
        if result is None or result.text is None:
            raise ValueError('Missing native queue result')
        didl = _xml(result.text.encode('utf-8'))
        if didl.tag != '{%s}DIDL-Lite' % DIDL_NS:
            raise ValueError('Invalid native queue result')
        found = {}
        for offset, node in enumerate(didl):
            if offset >= len(uris):
                break
            if node.tag != '{%s}item' % DIDL_NS or node.get('id') != 'Q:0/%d' % (start + offset + 1):
                continue
            resource = node.find('{%s}res' % DIDL_NS)
            picture = node.find('{%s}albumArtURI' % UPNP_NS)
            if resource is None or resource.text != uris[offset] or picture is None:
                continue
            url = _art_url(base, picture.text)
            if url:
                found[offset] = url
        return found
