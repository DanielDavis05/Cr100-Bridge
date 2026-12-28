"""Bridge-owned playback for rooms whose speaker is not a Sonos.

A Sonos keeps its own queue and fetches music-service audio itself. Other
speakers (a Bose, a Chromecast, a DLNA renderer behind Home Assistant) do not,
so for those rooms the bridge keeps the CR100's queue (bridge_queue.py) and
plays it through the best *route* the speaker offers:

* ConnectRoute: the speaker is a Spotify Connect receiver. The bridge sends the
  queue's tracks to it; Spotify streams and advances on the speaker itself.
* RelayRoute: the speaker can play a URL. The bridge fetches each entry's audio
  from its media source and serves one continuous MP3 stream (relay_stream.py).

Routes are chosen per play request, Connect first. Media sources
(media_sources.py) are provider-neutral, so another provider only needs a
source (and, optionally, its own native route).

The speaker is reached through a small adapter (see Speaker) so this module
does not depend on Home Assistant.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import secrets
from pathlib import Path
import tempfile
import threading
import time
from typing import Protocol

from backends import BackendError
from bridge_queue import BridgeQueue, QueueEntry, matches
from provider_playback import check_writes
from queue_policy import can_continue
from relay_stream import Segment

CONNECT_CACHE = 600          # s a discovered Connect endpoint is reused
DISCOVERY_RETRY = 30         # s between discovery attempts that found nothing
CONNECT_CONFIRM = 60         # s to wait for the speaker to report a queued track after a Connect start
LOST_GRACE = 30              # s a confirmed Connect session survives the speaker reporting something else
COMMAND_HOLD = 20            # s a commanded play/pause state wins over the speaker's older report
CONNECT_LATENCY = 2.0        # s from Spotify accepting a command to the speaker playing (SoundTouch, measured)
REPORT_LAG = 15              # s a speaker's new-track report may trail the change (HA polling)
# A Sonos reports TRANSITIONING after Play, Seek or a skip, then PLAYING once audio resumes.
# The CR100 restarts its progress bar from that second event (it does not poll
# position otherwise), so the bridge reports the same pair.
TRANSITION = CONNECT_LATENCY
RELAY_START = 12             # s for a speaker to begin fetching the relay URL
MAX_FAILURES = 3


class Speaker(Protocol):
    """What bridge playback needs from the room's real speaker."""
    name: str

    def snapshot(self) -> dict:
        """Cached state: available, state (playing/paused/idle/off), source, content_id,
        title, artist, album, picture, duration, position."""
        ...

    def can_play_url(self) -> bool: ...
    def can_pause(self) -> bool: ...
    def play_url(self, url: str) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop(self) -> None: ...
    def wake(self) -> None:
        """Turn the speaker on if it is off (no-op when unsupported)."""
        ...


# --- routes -----------------------------------------------------------------------
@dataclass
class _UncertainEdit:
    queue: BridgeQueue
    autoplay: bool
    deadline: float
    # An Up Next edit can be verified by occurrence UID even for identical tracks.
    uids: dict | None = None
    previous: dict | None = None
    position: float = 0.0


def _unknown_outcome(error):
    # A plain BackendError is a rejected command. SpotifyConnectError can also
    # mean a lost reply, or a failed seek *after* the list was accepted.
    return (not isinstance(error, BackendError) or hasattr(error, 'http_status')
            or isinstance(error.__cause__, OSError) or getattr(error, 'uncertain', False))


def _spotify_ref(snapshot):
    uri = snapshot.get('content_id') or ''
    # A playlist or other Spotify selection cannot be a track in our finite
    # list either, even if the integration has no display metadata yet.
    return uri if isinstance(uri, str) and uri.startswith('spotify:') else None


def _reported_entry(entry, snapshot):
    if entry is None: return False
    ref = _spotify_ref(snapshot)
    return entry.ref == ref if ref else matches(entry, snapshot.get('title'), snapshot.get('artist'))


class ConnectRoute:
    """Spotify Connect: the speaker streams the bridge queue's tracks itself."""
    name = 'connect'

    def __init__(self, player, connect, url):
        self.player, self.connect, self.url = player, connect, url
        self.receiver = None
        self.pending_uids = {}  # visible row number -> unique Connect occurrence
        self.pending_position = None  # edited list or selection awaiting Play
        self.paused_title = self.paused_ref = None  # the receiver may still show a removed occurrence
        self.sent_version = None
        self.autoplay_context = False
        self.uncertain = None  # staged list may have reached this receiver before an error
        self.before_command = None  # last speaker observation before a skip, start or seek
        self.commanded_at = 0.0
        self.report_timer = None
        self.report_due = 0.0
        self.skipped = set()        # intermediate tracks during a burst of skips
        self.started_at = 0.0
        # Home Assistant integrations poll some speakers every 10-30 s (SoundTouch), and a
        # speaker waking from standby reports "unknown" or its old source meanwhile. The
        # session is confirmed only once the speaker reports a queued track; until then,
        # and for a grace period after it reports something else, it stays ours.
        self.source = None               # the speaker's source label once confirmed
        self.lost_since = None
        # Some speakers (SoundTouch via HA) report no position: keep a track clock.
        self.clock_entry, self.clock_base, self.clock_since = None, 0.0, None
        self.rollover_at = None  # the previous track ran out before HA reported its successor
        self.expected, self.expected_at = None, 0.0     # 'playing' / 'paused' just commanded

    @staticmethod
    def eligible(entries):
        return bool(entries) and all(entry.source == 'spotify' for entry in entries)

    def _expect(self, state):
        self.expected, self.expected_at = state, time.monotonic()

    def _held_report(self):
        # The HA event that arrived while a command held the old reading
        # may be the last one. Refresh once on expiry, even if no key is
        # pressed. There is no playback command or write to the receiver.
        if not self.player.on_change or not self.receiver: return
        deadline = max(self.commanded_at, self.expected_at) + COMMAND_HOLD
        if self.report_timer is not None:
            if self.report_due == deadline: return
            self.report_timer.cancel()

        def refresh():
            with self.player.lock:
                if self.report_timer is not timer: return
                self.report_timer = None
                if self.player.route is not self: return
            self.player.changed()

        self.report_due = deadline
        timer = self.report_timer = threading.Timer(max(0, deadline - time.monotonic()) + .05, refresh)
        timer.daemon = True
        timer.start()

    def _reported_state(self, snapshot):
        """The speaker's state, unless it has not yet caught up with a recent command."""
        state = snapshot.get('state')
        if self.expected is not None:
            if state == self.expected or time.monotonic() - self.expected_at >= COMMAND_HOLD:
                self.expected = None
            else:
                self._held_report()
                return self.expected
        return state

    @property
    def confirmed(self):
        return self.source is not None

    def _clock(self, position, playing=True, latency=CONNECT_LATENCY):
        entry = self.player.queue.current
        self.clock_entry = entry.ref if entry else None   # sync() refines this to what the speaker reports
        self.clock_base, self.clock_since = float(position), time.monotonic() + latency if playing else None
        self.rollover_at = None

    def _elapsed(self):
        running = max(0.0, time.monotonic() - self.clock_since) if self.clock_since is not None else 0.0
        return self.clock_base + running

    def _await_report(self, snapshot, skipped=None):
        """A cached HA sample can outlive both a command and a subsequent edit."""
        self.before_command, self.commanded_at = snapshot, time.monotonic()
        if skipped is not None: self.skipped.add(skipped)

    def _observe(self, snapshot):
        before = self.before_command
        if before is None: return
        entry = self.player.queue.current
        title, artist = snapshot.get('title'), snapshot.get('artist')
        ref = _spotify_ref(snapshot)
        elapsed = max(0, time.monotonic() - self.commanded_at)
        holding = elapsed < COMMAND_HOLD
        if not (title or ref):
            if holding: return self._held_report()
        elif not _reported_entry(entry, snapshot):
            # A third, distinct track can supersede our command. Earlier tracks
            # in a burst of skips can still be arriving one poll at a time. A
            # real return to an earlier song must win after the polling grace.
            unchanged = (ref == _spotify_ref(before) if ref else
                         (title, artist) == (before.get('title'), before.get('artist')))
            if holding and (unchanged or any(_reported_entry(row, snapshot) for row in self.skipped)):
                return self._held_report()
        elif holding:
            # HA extrapolates media_position while playing. Small increments
            # along the pre-command timeline are still the old observation.
            position, prior = snapshot.get('position') or 0, before.get('position') or 0
            if (abs(position - self._elapsed()) > CONNECT_LATENCY
                    and (not position or prior - 1 <= position <= prior + elapsed + 1)):
                return self._held_report()
        self.before_command = None
        self.skipped.clear()

    def start(self, index, position=0.0, queue=None, *, restarting=False):
        if queue is None: queue = self.player.queue
        previous = self.player.speaker.snapshot()
        if restarting:
            if not self.controls(previous): raise BackendError('Spotify playback changed. Reopen the queue.')
        else:
            check_writes()
            self.player.speaker.wake()
        refs, offset, shuffle = queue.receiver_list(index)
        autoplay = self.player.service.autoplay_enabled()
        check_writes()
        try:
            result = self.connect.play_list(self.url, refs, offset, int(position * 1000),
                                            shuffle=shuffle, repeat=queue.repeat,
                                            autoplay=autoplay)
            receiver = result['device_id']
        except Exception as error:
            if queue is not self.player.queue and self.receiver and _unknown_outcome(error):
                self.uncertain = _UncertainEdit(queue, autoplay, time.monotonic() + CONNECT_CONFIRM,
                                                previous=previous, position=position)
            raise
        self.uncertain = None
        self.pending_uids.clear()
        self.autoplay_context = autoplay
        if receiver != self.receiver or previous.get('source') != self.source:
            self.source = None
        self.receiver, self.started_at = receiver, time.monotonic()
        self.lost_since = None
        self.sent_version, self.pending_position = queue.version, None
        self.paused_title = self.paused_ref = None
        self._clock(position)
        self.clock_entry = queue.current.ref
        self._await_report(previous)
        self._expect('playing')

    def _upcoming(self):
        if not self.autoplay_context:
            raise BackendError('The receiver is no longer playing this queue.')
        cluster = self.connect.queue_state()
        state = cluster.player_state
        snapshot = self.player.speaker.snapshot()
        title = state.track.metadata.get('title')
        origin = getattr(getattr(state, 'play_origin', None), 'feature_identifier', '')
        reported = (snapshot.get('title') or '').casefold()
        ref = _spotify_ref(snapshot)
        if (cluster.active_device_id != self.receiver or not state.track.uri or not state.queue_revision
                or snapshot.get('source') != self.source or not self.beyond_queue(snapshot)
                or snapshot.get('state') not in ('playing', 'paused')
                or (origin and origin != 'cr100-bridge')
                or (ref and ref != state.track.uri)
                or (not ref and title and reported != title.casefold() and not reported.endswith(' - ' + title.casefold()))):
            raise BackendError('Spotify playback changed. Reopen the queue.')
        return state

    def _send_pending(self, state, rows, candidate, uids):
        from spotify_up_next import set_up_next
        check_writes()
        try:
            set_up_next(self.connect, self.receiver, state, rows)
        except Exception as error:
            if _unknown_outcome(error):
                self.uncertain = _UncertainEdit(candidate, self.autoplay_context,
                                                time.monotonic() + CONNECT_CONFIRM, uids)
            raise
        self.pending_uids = uids
        self.sent_version = candidate.version

    def insert_pending(self, entries, as_next, candidate):
        """Insert explicit occurrences ahead of recommendations without restarting audio."""
        from spotify_up_next import MAX_QUEUE
        state = self._upcoming()
        upcoming = list(state.next_tracks)
        end = max((i + 1 for i, row in enumerate(upcoming) if row.provider == 'queue'), default=0)
        if end + len(entries) > MAX_QUEUE:
            raise BackendError('Spotify Up Next is full.')
        added = [{'uri': entry.ref, 'uid': 'q' + secrets.token_hex(8), 'provider': 'queue',
                  'metadata': {'is_queued': 'true'}} for entry in entries]
        at = 0 if as_next else end
        upcoming[at:at] = added
        first = self.player.queue.numbers()[0 if as_next else 1] + 1
        uids = {(i if i < first else i + len(entries)): uid for i, uid in self.pending_uids.items()}
        uids.update((first + offset, row['uid']) for offset, row in enumerate(added))
        self._send_pending(state, upcoming[:MAX_QUEUE], candidate, uids)

    def remove_pending(self, number, candidate):
        uid = self.pending_uids.get(number)
        uids = {(i if i < number else i - 1): u for i, u in self.pending_uids.items() if i != number}
        if uid:
            state = self._upcoming()
            rows = [row for row in state.next_tracks if not (row.uid == uid and row.provider == 'queue')]
            if len(rows) != len(state.next_tracks) - 1:
                raise BackendError('Spotify playback changed. Reopen the queue.')
            self._send_pending(state, rows, candidate, uids)
        else:
            self.pending_uids = uids
            self.sent_version = candidate.version

    def _command(self, endpoint, value=None):
        if self.receiver is None: raise BackendError('Spotify playback on this speaker has ended')
        snapshot = self.player.speaker.snapshot()
        # During wake-up HA may still be reporting an unrelated input. A
        # Spotify identity, however, already describes the target receiver.
        spotify = _spotify_ref(snapshot) or 'spotify' in (snapshot.get('source') or '').casefold()
        if (self.confirmed or spotify) and not self.controls(snapshot):
            raise BackendError('Spotify playback changed. Reopen the queue.')
        check_writes()
        self.connect.command(self.receiver, endpoint, value)

    def pause(self):
        position = self.position(self.player.speaker.snapshot())
        self._command('pause')
        self._clock(position, playing=False)
        self._expect('paused')

    def resume(self):
        self._command('resume')
        if self.clock_since is None: self.clock_since = time.monotonic() + CONNECT_LATENCY
        self._expect('playing')

    def stop(self): self.pause()
    def release(self):
        if self.report_timer is not None:
            self.report_timer.cancel()
            self.report_timer = None
        self.receiver = None

    def next(self):
        if self.pending_position is not None:
            if self.player.queue.advance() is None: raise BackendError('There is no next track in the queue')
            self.pending_position = 0
            return
        previous, entry = self.player.speaker.snapshot(), self.player.queue.current
        self._command('skip_next')
        self.player.queue.advance()
        self._clock(0)
        self._await_report(previous, entry)

    def previous(self):
        if self.pending_position is not None:
            self.player.queue.back()
            self.pending_position = 0
            return
        previous, entry = self.player.speaker.snapshot(), self.player.queue.current
        self._command('skip_prev')
        self.player.queue.back()
        self._clock(0)
        self._await_report(previous, entry)

    def seek(self, seconds):
        if self.pending_position is not None:
            self.pending_position = max(0, seconds)
            return
        previous = self.player.speaker.snapshot()
        self._command('seek_to', int(max(0, seconds) * 1000))
        self._clock(max(0, seconds), self.clock_since is not None)
        self._await_report(previous)

    def set_mode(self, shuffle, repeat):
        self._command('set_shuffling_context', bool(shuffle and not self.player.queue.explicit_order))
        self._command('set_repeating_context', repeat == 'all')
        self._command('set_repeating_track', repeat == 'one')

    def _freeze(self):
        if self.clock_since is not None:
            self.clock_base, self.clock_since = self._elapsed(), None

    # --- following the speaker --------------------------------------------------------
    def _reports_queue(self, snapshot):
        title = snapshot.get('title') or ''
        ref = _spotify_ref(snapshot)
        if ref: return any(row.ref == ref for row in self.player.queue.snapshot())
        return bool(title) and any(matches(entry, title, snapshot.get('artist', ''))
                                   for entry in self.player.queue.snapshot())

    def _adopt(self, snapshot):
        edit = self.uncertain
        self.player.queue = edit.queue
        self.uncertain = self.pending_position = self.expected = self.before_command = None
        self.skipped.clear()
        self.sent_version = edit.queue.version
        self.autoplay_context = edit.autoplay
        self.pending_uids = edit.uids or {}
        if edit.uids is None:
            self.paused_title = self.paused_ref = None
            if _reported_entry(edit.queue.current, snapshot):
                self._clock(snapshot.get('position') or edit.position, snapshot.get('state') == 'playing', latency=0)
            else:
                # Connect may already have acknowledged the new list while HA
                # still shows the removed row and its offset.
                self._clock(edit.position, latency=0)
                self._await_report(edit.previous)
        self.player.changed()

    def _reconcile(self, snapshot):
        # Only a distinctive new title can settle a replacement from HA alone.
        # For an append, an unchanged current title says nothing about the tail.
        edit = self.uncertain
        if (edit.uids is None and self.confirmed and time.monotonic() < edit.deadline
                and snapshot.get('available') and snapshot.get('state') == 'playing'
                and snapshot.get('source') == self.source and not self._reports_queue(snapshot)
                and not _reported_entry(edit.queue.current, edit.previous)
                and _reported_entry(edit.queue.current, snapshot)):
            self._adopt(snapshot)

    @staticmethod
    def _matches_list(state, queue):
        refs, index, shuffle = queue.receiver_list(queue.cursor)
        if getattr(state.track, 'uri', None) != refs[index]: return False
        before = [row.uri for row in state.prev_tracks if row.uri != 'spotify:delimiter']
        after = [row.uri for row in state.next_tracks if row.uri != 'spotify:delimiter']
        if shuffle:
            return sorted(before + [state.track.uri] + after) == sorted(refs)
        return before == refs[:index] and after == refs[index + 1:]

    def resolve_edit(self):
        """Require receiver evidence before retrying a write with a lost reply."""
        edit = self.uncertain
        if edit is None: return
        unknown = 'Could not verify the previous Spotify edit. Reopen the queue before trying again.'
        if not callable(getattr(self.connect, 'queue_state', None)): raise BackendError(unknown)
        try:
            cluster = self.connect.queue_state()
            state = cluster.player_state
            origin = getattr(getattr(state, 'play_origin', None), 'feature_identifier', '')
            snapshot = self.player.speaker.snapshot()
            if (cluster.active_device_id != self.receiver or not state.queue_revision
                    or (origin and origin != 'cr100-bridge')
                    or not snapshot.get('available') or snapshot.get('state') not in ('playing', 'paused', 'buffering')
                    or (self.confirmed and snapshot.get('source') != self.source)):
                raise BackendError(unknown)
            if edit.uids is None:
                applied = self._matches_list(state, edit.queue)
                unchanged = self._matches_list(state, self.player.queue)
            else:
                seen = {row.uid for row in state.next_tracks if row.provider == 'queue'}
                if getattr(state.track, 'uid', ''): seen.add(state.track.uid)
                old, new = set(self.pending_uids.values()), set(edit.uids.values())
                applied = new <= seen and not (old - new) & seen
                unchanged = old <= seen and not (new - old) & seen
        except (OSError, AttributeError, TypeError, ValueError) as error:
            raise BackendError(unknown) from error
        if applied and not unchanged:
            self._adopt(snapshot)
            raise BackendError('Spotify applied the previous edit. Refresh the queue.')
        if not unchanged or applied: raise BackendError(unknown)
        self.uncertain = None

    def active(self, snapshot):
        if self.receiver is None: return False
        if self.uncertain is not None: self._reconcile(snapshot)
        now = time.monotonic()
        state, source = snapshot.get('state'), snapshot.get('source') or ''
        live = snapshot.get('available') and state in ('playing', 'paused', 'buffering')
        if live and (not self.confirmed or source == self.source): self._observe(snapshot)
        if not self.confirmed:
            stale = self.before_command is not None and not _reported_entry(self.player.queue.current, snapshot)
            if live and state == 'playing' and source and not stale and self._reports_queue(snapshot):
                self.source = source
                self.player.log({'event': 'bridge-route-confirmed', 'room': self.player.key, 'source': source,
                                 'seconds': round(now - self.started_at, 1)})
                return True
            return now - self.started_at < CONNECT_CONFIRM
        if live and source == self.source and not self.foreign(snapshot):
            self.lost_since = None
            return True
        if self.lost_since is None: self.lost_since = now
        return now - self.lost_since < LOST_GRACE

    def foreign(self, snapshot):
        """A finite list cannot explain a different song on the same source."""
        if not snapshot.get('available'): return False
        if self.confirmed and snapshot.get('source') and snapshot.get('source') != self.source:
            return True
        if snapshot.get('state') not in ('playing', 'paused', 'buffering'): return False
        if not self.confirmed and time.monotonic() - self.started_at >= CONNECT_CONFIRM: return True
        ref, title = _spotify_ref(snapshot), snapshot.get('title')
        if self.pending_position is not None and (ref == self.paused_ref if ref else title == self.paused_title):
            return False
        return bool(self.before_command is None and not (self.confirmed and self.autoplay_context) and (ref or title)
                    and not self._reports_queue(snapshot))

    def controls(self, snapshot):
        """The display grace period must never authorize a write to another source."""
        if not self.confirmed or snapshot.get('source') == self.source: self._observe(snapshot)
        if self.foreign(snapshot): return False
        if not self.confirmed: return True
        if (not snapshot.get('available') or snapshot.get('source') != self.source
                or snapshot.get('state') not in ('playing', 'paused', 'buffering')):
            return False
        if self.beyond_queue(snapshot):
            # During recommendations the HA title alone cannot distinguish a
            # bridge session from a different selection in the Spotify app.
            if not callable(getattr(self.connect, 'queue_state', None)): return False
            try: self._upcoming()
            except (BackendError, OSError): return False
        return True

    def _track_key(self, snapshot):
        """What the speaker is playing: a queue entry, or (past the queue, Autoplay) its title."""
        entry, identity = self.player.queue.current, _spotify_ref(snapshot) or snapshot.get('title')
        if self.confirmed and identity and not _reported_entry(entry, snapshot):
            return 'speaker:' + identity
        return entry.ref if entry else None

    def sync(self, snapshot):
        with self.player.lock:
            if self.player.route is not self or self.player.observation is not snapshot: return
            self._sync(snapshot)

    def _sync(self, snapshot):
        if self.pending_position is not None or self.before_command is not None or self.lost_since is not None: return
        title, ref = snapshot.get('title') or '', _spotify_ref(snapshot)
        # Only a confirmed receiver list can identify an occurrence.
        if self.confirmed and (ref or title) and self.sent_version == self.player.queue.version:
            if self.player.queue.locate(title, snapshot.get('artist', ''), ref=ref):
                self.pending_uids.pop(self.player.queue.numbers()[0], None)
        key = self._track_key(snapshot)
        if key is not None and key != self.clock_entry:             # the speaker moved to another track
            # Next and Seek already set clock_entry. Only a natural rollover
            # can have a running clock for a different, as yet unknown track.
            if self.rollover_at is None or time.monotonic() - self.rollover_at >= REPORT_LAG:
                self._clock(snapshot.get('position') or 0, snapshot.get('state') == 'playing', latency=0)
            self.rollover_at = None
            self.clock_entry = key
            self.player.service.save()
        if self.confirmed:
            state = self._reported_state(snapshot)
            if state == 'playing':
                if self.clock_since is None: self.clock_since = time.monotonic()
            elif state == 'paused':
                self._freeze()

    def transport(self, snapshot):
        # Spotify acknowledged the command; until the speaker's report catches up, show
        # what was commanded so the controller's progress bar keeps moving.
        if self.pending_position is not None: return 'PAUSED_PLAYBACK'
        if not self.confirmed or self.lost_since is not None: return 'PLAYING' if self.clock_since else 'PAUSED_PLAYBACK'
        state = self._reported_state(snapshot)
        if state == 'playing': return 'PLAYING'
        if state == 'paused': return 'PAUSED_PLAYBACK'
        return 'TRANSITIONING'

    def position(self, snapshot):
        if self.pending_position is not None: return self.pending_position
        reported = self.confirmed and self.before_command is None and self.lost_since is None
        if reported and self.expected != 'paused' and snapshot.get('position'): return snapshot['position']
        elapsed = self._elapsed()
        entry = self.player.queue.current
        duration = (snapshot.get('duration') if reported else None) or (entry.duration if entry else None)
        if duration and self.clock_since is not None and elapsed > duration + 1:
            # The track ran out before the speaker's report: the next one is playing.
            self.clock_base, self.clock_since = elapsed - duration, time.monotonic()
            self.rollover_at = time.monotonic()
            return self.clock_base
        return min(elapsed, duration) if duration else elapsed

    def track(self, snapshot):
        """Queue metadata when it matches what the speaker reports, else the speaker's own."""
        entry, title = self.player.queue.current, snapshot.get('title') or ''
        reported = (self.confirmed and (title or _spotify_ref(snapshot))
                    and self.pending_position is None and self.before_command is None)
        if entry is not None and (not reported or _reported_entry(entry, snapshot)):
            duration = (snapshot.get('duration') if reported else None) or entry.duration
            return entry.title, entry.artist, entry.album, entry.art or (snapshot.get('picture', '') if reported else ''), duration
        if title:
            artist = snapshot.get('artist', '')
            if artist and title.casefold().startswith(artist.casefold() + ' - '):
                title = title[len(artist) + 3:]                    # SoundTouch's "Artist - Title"
            return (title, artist, snapshot.get('album', ''), snapshot.get('picture', ''), snapshot.get('duration'))
        return None

    # --- surviving a bridge restart --------------------------------------------------
    def export(self):
        if self.receiver is None: return None
        wall = time.time() - (time.monotonic() - self.clock_since) if self.clock_since is not None else None
        return {'name': self.name, 'url': self.url, 'receiver': self.receiver, 'source': self.source,
                'pending_position': self.pending_position, 'paused_title': self.paused_title, 'paused_ref': self.paused_ref,
                'autoplay_context': self.autoplay_context,
                'pending_uids': {str(i): uid for i, uid in self.pending_uids.items()},
                'clock_entry': self.clock_entry, 'clock_base': self.clock_base, 'clock_wall': wall}

    def restore(self, data):
        """Resume following a session the previous bridge process started."""
        now = time.monotonic()
        if data.get('pending_position') is not None:
            self.pending_position = float(data['pending_position'])
            if not math.isfinite(self.pending_position) or self.pending_position < 0: raise ValueError
            self.paused_title, self.paused_ref = data.get('paused_title'), data.get('paused_ref')
        else:
            self.sent_version = self.player.queue.version
        self.autoplay_context = data.get('autoplay_context') is True
        pending = data.get('pending_uids', {})
        if isinstance(pending, dict):
            self.pending_uids = {i: pending[str(i)] for i in range(1, len(self.player.queue) + 1)
                                 if isinstance(pending.get(str(i)), str)}
        self.receiver, self.source = data['receiver'], data.get('source')
        self.started_at = now - CONNECT_CONFIRM if self.source else now
        self.clock_entry, self.clock_base = data.get('clock_entry'), float(data.get('clock_base') or 0)
        if not math.isfinite(self.clock_base) or self.clock_base < 0: raise ValueError
        wall = data.get('clock_wall')
        self.clock_since = now - (time.time() - wall) if isinstance(wall, (int, float)) else None
        self.rollover_at = None

    def beyond_queue(self, snapshot):
        """The speaker plays something past the queue (Spotify Autoplay)."""
        return (self.pending_position is None and self.before_command is None
                and (self._track_key(snapshot) or '').startswith('speaker:'))


@dataclass
class _RelayStation:
    stream: object
    current: QueueEntry | None
    history: list[str]
    candidates: list[str]
    pending: list[int] | None  # after exhaustion only newly added occurrences are eligible


class RelayRoute:
    """The bridge streams the queue as one MP3 URL the speaker plays."""
    name = 'relay'

    def __init__(self, player, streamer, sources):
        self.player, self.streamer, self.sources = player, streamer, sources
        self.lock = threading.Condition()
        self.generation = 0
        self.offset = 0.0               # position of the current entry, seconds
        self.state = 'STOPPED'
        self.failures = 0
        self.requested_at = 0.0
        self.token = streamer.register(self)
        self.streaming = False          # a speaker connection is consuming the feed
        self.source = self.prior_media = None
        self.station = self._reset_station()

    @staticmethod
    def _reset_station():
        """Prepare a fresh recommendation context to swap with the decoder generation."""
        return _RelayStation(None, None, [], [], None)

    @property
    def recommendation(self):
        return self.station.current

    def added(self, result, as_next):
        if self.station.pending is None: return
        first, count = int(result['FirstTrackNumberEnqueued']), int(result['NumTracksAdded'])
        existing = [row if row < first else row + count for row in self.station.pending]
        added = list(range(first, first + count))
        self.station.pending = added + existing if as_next else existing + added

    def removed(self, number):
        if self.station.pending is not None:
            self.station.pending = [row if row < number else row - 1 for row in self.station.pending if row != number]

    def can_continue(self):
        service, queue = self.player.service, self.player.queue
        return (callable(getattr(service.connect, 'recommendation_stream', None))
                and can_continue(service.autoplay_enabled(), queue.repeat,
                                 ConnectRoute.eligible(queue.snapshot())))

    def has_next(self):
        queue = self.player.queue
        queued = queue.has_next() if self.station.pending is None else bool(self.station.pending) or queue.repeat != 'off'
        return queued or self.can_continue()

    def beyond_queue(self, snapshot):
        return self.recommendation is not None

    def eligible(self, entries):
        if not entries or not self.streamer.available or not self.player.speaker.can_play_url(): return False
        for name in {entry.source for entry in entries}:
            source = self.sources.get(name)
            check = getattr(source, 'audio_available', None) if source else None
            if source is None or not hasattr(source, 'open_audio') or (callable(check) and not check()):
                return False
        return True

    @property
    def url(self):
        return self.streamer.url(self.token)

    def _bump(self, position=0.0, state='PLAYING'):
        with self.lock:
            self.generation += 1
            self.offset, self.state = float(position), state
            if state == 'STOPPED': self.streaming = False
            self.lock.notify_all()

    def start(self, index, position=0.0):
        snapshot = self.player.speaker.snapshot()
        check_writes()
        self.player.queue.select(index + 1)
        self.station = self._reset_station()
        self._bump(position)
        self.failures = 0
        if not (self.streaming and snapshot.get('state') == 'playing' and not self.foreign(snapshot)):
            self.source = None
            self.prior_media = snapshot.get('source'), snapshot.get('content_id') or ''
            self.player.speaker.wake()
            self._play_url()

    def _play_url(self):
        url = self.url
        check_writes()
        self.requested_at = time.monotonic()
        self.player.speaker.play_url(url)

    def can_pause(self):
        check = getattr(self.player.speaker, 'can_pause', None)
        return bool(check()) if callable(check) else check is not False

    def pause(self):
        if not self.can_pause(): raise BackendError('Pause is not supported by this speaker.')
        check_writes()
        self.player.speaker.pause()
        with self.lock:
            # Invalidate progress, completion and failure callbacks from the old
            # decoder together, at the offset reached when Pause was accepted.
            self._bump(self.offset, 'PAUSED_PLAYBACK')

    def resume(self):
        snapshot = self.player.speaker.snapshot()
        if self.foreign(snapshot): raise BackendError('The speaker is playing a different source.')
        if snapshot.get('state') == 'paused' and self.streaming:
            check_writes()
            self.player.speaker.resume()
            self._bump(self.offset)
        else:   # the speaker dropped the connection: reconnect from the saved position
            paused_at = self.offset
            self._bump(paused_at)
            try:
                self._play_url()
            except Exception:
                self._bump(paused_at, 'PAUSED_PLAYBACK')
                raise

    def stop(self):
        foreign = self.foreign(self.player.speaker.snapshot())
        check_writes()
        self._bump(self.offset, 'STOPPED')
        if foreign: return
        try: self.player.speaker.stop()
        except BackendError: pass

    def release(self):
        """Another source took over the speaker; end the stream without touching it."""
        self._bump(self.offset, 'STOPPED')

    def next(self):
        if not self._advance(self.generation, finished=False):
            raise BackendError('There is no next track in the queue')

    def previous(self):
        if self.offset > 3:
            self._bump(0.0, self.state); return
        if self.recommendation is None: self.player.queue.back()
        self.station = self._reset_station()
        self._bump(0.0, self.state if self.state != 'STOPPED' else 'PLAYING')

    def seek(self, seconds): self._bump(max(0.0, seconds), self.state)
    def set_mode(self, shuffle, repeat): pass       # the bridge queue already applies it

    def foreign(self, snapshot):
        if not snapshot.get('available') or snapshot.get('state') not in ('playing', 'paused', 'buffering'):
            return False
        source, content = snapshot.get('source'), snapshot.get('content_id') or ''
        if self.source and source and self.source != source: return True
        if self.token in content: return False
        if self.source is None and (source or content) and (source, content) == self.prior_media:
            # The HTTP fetch often precedes the first HA update. Only tolerate
            # the exact pre-Play selection, and only within startup grace.
            return time.monotonic() - self.requested_at >= RELAY_START
        return bool(content or (source and self.source is not None and source != self.source))

    def active(self, snapshot):
        if self.state == 'STOPPED' or self.foreign(snapshot): return False
        content = snapshot.get('content_id') or ''
        if self.token in content: self.source = snapshot.get('source') or ''
        if self.state == 'PAUSED_PLAYBACK': return True
        if not snapshot.get('available'): return False
        if time.monotonic() - self.requested_at < RELAY_START: return True
        return self.streaming or (self.token in content and snapshot.get('state') in ('playing', 'paused', 'buffering'))

    def sync(self, snapshot): pass

    def transport(self, snapshot):
        if self.state == 'PLAYING' and not self.streaming: return 'TRANSITIONING'
        return self.state

    def position(self, snapshot):
        return self.offset

    def track(self, snapshot):
        entry = self.recommendation or self.player.queue.current
        return (entry.title, entry.artist, entry.album, entry.art, entry.duration) if entry else None

    # --- feed for relay_stream ----------------------------------------------------
    def segment(self):
        with self.lock:
            while self.state == 'PAUSED_PLAYBACK':
                if getattr(self.streamer, 'closed', False): return None
                self.lock.wait(.25)
            if self.state == 'STOPPED': return None
            generation, offset = self.generation, self.offset
            entry = self.recommendation or self.player.queue.current
            if entry is None: return None
            self.streaming = True
        self.player.changed()
        try:
            audio = self.sources.open_audio(entry)
        except BackendError as error:
            self.failed(generation, str(error))
            return self.segment() if self.state == 'PLAYING' else None
        return Segment(generation, audio, offset)

    def progress(self, generation, seconds):
        with self.lock:
            if generation == self.generation and self.state == 'PLAYING': self.offset = seconds

    def _advance_queue(self, finished):
        if finished and self.recommendation and self.player.queue.repeat == 'one':
            self._bump(0, self.state)
            return True
        queue = self.player.queue
        # Changing shuffle can move old rows ahead of the cursor. Once the
        # queue has finished, only a new request or explicit repeat can play them.
        if self.station.pending is not None and not (finished and queue.repeat == 'one'):
            if self.station.pending:
                queue.select(self.station.pending.pop(0))
            elif queue.repeat == 'off':
                return False
            else:
                self.station.pending = None
                if queue.advance(finished=finished) is None: return False
        elif queue.advance(finished=finished) is None:
            return False
        self.station.stream = self.station.current = None
        self.station.candidates = []
        self._bump(0, self.state)
        return True

    def _advance(self, generation, finished):
        with self.player.lock:
            if generation != self.generation: return False
            if finished:
                if self.state != 'PLAYING': return False
                self.failures = 0
            if self._advance_queue(finished): return True
            if not self.can_continue(): return False
            queue = self.player.queue
            seed = queue.current.ref
            station, candidates = self.station.stream, list(self.station.candidates)
            history = [row.ref for row in queue.snapshot()] + self.station.history
        # A natural completion runs on the stream thread. Stop, a new selection
        # or a queue edit must still be able to win during a catalogue lookup.
        candidate = None
        try:
            if station is None:
                station = self.player.service.connect.recommendation_stream(seed, recent=history[-100:])
            seen = set(history)
            for _ in range(8):
                if not candidates:
                    candidates = list(station.next_batch(recent=history[-100:]))
                    if not candidates: break
                while candidates:
                    uri = candidates.pop(0)
                    if uri in seen: continue
                    entry = self.sources.expand(uri, 'music')[0]
                    if entry.source == 'spotify' and entry.ref == uri:
                        candidate = entry
                        break
                if candidate: break
        except BackendError:
            self.player.log({'event': 'bridge-relay-autoplay-unavailable', 'room': self.player.key})
        with self.player.lock:
            if generation != self.generation or self.player.queue is not queue: return False
            if self._advance_queue(finished): return True
            if not candidate or not self.can_continue(): return False
            self.station = _RelayStation(station, candidate, self.station.history + [candidate.ref], candidates, [])
            self._bump(0, self.state)
            return True

    def finished(self, generation):
        if not self._advance(generation, finished=True):
            with self.player.lock:
                if generation != self.generation or self.state != 'PLAYING': return
                self._bump(0.0, 'STOPPED')
                self.streaming = False
        self.player.changed()

    def failed(self, generation, message):
        self.player.log({'event': 'bridge-relay-entry-failed', 'room': self.player.key, 'error': message})
        station = self._reset_station()
        with self.player.lock:
            if generation != self.generation or self.state != 'PLAYING': return
            self.station = station
            self.failures += 1
            if self.failures >= MAX_FAILURES or self.player.queue.advance(finished=False) is None:
                self._bump(0.0, 'STOPPED')
                self.streaming = False
            else:
                self._bump(0.0, 'PLAYING')
        self.player.changed()

    def disconnected(self):
        self.streaming = False

    def close(self):
        self.release()
        self.streamer.unregister(self.token)


class PausedRoute:
    """A local selection after a handoff. Only Play may acquire a renderer again."""
    name = 'paused'

    def __init__(self, player, position):
        self.player = player
        self.seek(position)
        snapshot = player.speaker.snapshot()
        self.prior_media = snapshot.get('source'), snapshot.get('content_id'), snapshot.get('title')

    def foreign(self, snapshot):
        media = snapshot.get('source'), snapshot.get('content_id'), snapshot.get('title')
        return (snapshot.get('available') and snapshot.get('state') in ('playing', 'buffering', 'paused')
                and any(media) and media != self.prior_media)

    def active(self, snapshot): return not self.foreign(snapshot)
    def transport(self, snapshot): return 'PAUSED_PLAYBACK'
    def position(self, snapshot): return self.offset
    def beyond_queue(self, snapshot): return False
    def has_next(self): return self.player.queue.has_next()
    def sync(self, snapshot): pass
    def set_mode(self, shuffle, repeat): pass
    def pause(self): pass
    def release(self): pass
    def stop(self): self.player.route = None

    def track(self, snapshot):
        entry = self.player.queue.current
        return (entry.title, entry.artist, entry.album, entry.art, entry.duration) if entry else None

    def seek(self, position):
        position = float(position)
        if not math.isfinite(position): raise ValueError('Invalid playback position')
        self.offset = max(0.0, position)

    def next(self):
        if self.player.queue.advance() is None: raise BackendError('There is no next track in the queue')
        self.offset = 0

    def previous(self):
        self.player.queue.back()
        self.offset = 0

    def export(self):
        return {'name': self.name, 'position': self.offset}


# --- the player -----------------------------------------------------------------------
class BridgePlayer:
    """One room's bridge queue and the route currently playing it."""

    def __init__(self, service, key, speaker, on_change=None):
        self.service, self.key, self.speaker = service, key, speaker
        self.queue = BridgeQueue()
        self.lock = threading.RLock()
        self.route = None
        self.relay = None
        self.observation = None
        self.idle_route = None         # keep watching for takeover after a dropped stream
        self.queue_selected = False     # the CR100 chose the queue as what Play plays
        self.selection = secrets.token_hex(16)
        self.transition_until = 0.0
        self.transition_timer = None
        self.on_change = on_change
        self.log = service.log

    def changed(self):
        self.service.save()
        if self.on_change:
            try: self.on_change()
            except Exception: pass

    def export(self):
        with self.lock:
            route = self.route.export() if isinstance(self.route, (ConnectRoute, PausedRoute)) else None
            return dict(self.queue.export(), queue_selected=self.queue_selected, route=route,
                        selection=self.selection if route else None)

    def restore(self, data):
        if not isinstance(data, dict) or not self.queue.restore(data): return
        self.queue_selected = bool(data.get('queue_selected') and len(self.queue))
        route = data.get('route')
        if not self.queue_selected or not isinstance(route, dict): return
        # The queue survives independently of permission to control a receiver.
        self.queue_selected = False
        if self.queue.current is None: return
        try:
            if route.get('name') == 'paused':
                if self.speaker.snapshot().get('state') in ('playing', 'buffering'): return
                restored = PausedRoute(self, route['position'])
            elif route.get('name') == 'connect':
                restored = self._restore_connect(route)
                if restored is None: return
            else:
                return
        except (BackendError, KeyError, OSError, TypeError, ValueError, OverflowError):
            return
        self.route, self.queue_selected = restored, True
        selection = data.get('selection')
        if (isinstance(selection, str) and len(selection) == 32
                and all(c in '0123456789abcdef' for c in selection)):
            self.selection = selection
        self.log({'event': 'bridge-session-restored', 'room': self.key, 'tracks': len(self.queue)})

    def _restore_connect(self, data):
        service = self.service
        configured = service.connect_urls.get(self.key)
        if (configured is False or not service.connect_available() or not ConnectRoute.eligible(self.queue.snapshot())
                or not callable(getattr(service.connect, 'receiver_info', None))
                or not all(isinstance(data.get(k), str) and data[k] for k in ('url', 'receiver', 'source'))):
            return None
        name = getattr(self.speaker, 'name', '')
        url = service.connect_url(self.key, name)
        if configured and url != data['url']: return None
        if not url and service.discover is not None: return None
        # If no discovery adapter is installed, require a matching receiver
        # name as well as the saved device identity at the old address.
        info = service.connect.receiver_info(url or data['url'])
        if not isinstance(info, dict): return None
        if not url and (not name or info.get('remoteName') != name): return None
        if info.get('deviceID') != data['receiver']: return None
        restored = ConnectRoute(self, service.connect, url or data['url'])
        restored.restore(data)
        snapshot = self.speaker.snapshot()
        if (not snapshot.get('available') or snapshot.get('state') not in ('playing', 'paused', 'buffering')
                or not snapshot.get('source') or snapshot.get('source') != restored.source or restored.foreign(snapshot)):
            return None
        if restored.pending_position is None and not restored._reports_queue(snapshot):
            if not restored.autoplay_context or not callable(getattr(service.connect, 'queue_state', None)): return None
            restored._upcoming()
        return restored if service.connect_urls.get(self.key) == configured else None

    def restore_paused(self, number, position):
        """Restore an interrupted queue locally, without waking or playing the speaker."""
        with self.lock:
            if self.route is not None and self.active:
                raise BackendError('The speaker has a newer playback selection.')
            paused = PausedRoute(self, position)
            self.queue.select(number)
            self.route, self.queue_selected, self.idle_route = paused, True, None
            self.selection = secrets.token_hex(16)
        self.changed()

    # --- state ------------------------------------------------------------------------
    @property
    def active(self):
        return self._read(lambda route, snapshot: True, False)

    def sleep_source(self):
        """Keep automatic track advances in one selection, never a takeover."""
        def selected(route, snapshot):
            if route.foreign(snapshot): return ''
            if isinstance(route, ConnectRoute) and not route.controls(snapshot): return ''
            return 'bridge-queue:' + self.selection
        return self._read(selected, '')

    def _read(self, read, default=None):
        """Read one observation of the same route on both sides of synchronization."""
        # Initial Connect sign-in can take seconds. Do not block a poll for a
        # route that hasn't even been published yet.
        if self.route is None and self.idle_route is None: return default
        with self.lock:
            route = self.route
            if route is None:
                if self.idle_route is not None and self.idle_route.foreign(self.speaker.snapshot()):
                    self.release()
                return default
            snapshot = self.observation = self.speaker.snapshot()
            active = route.active(snapshot)
            if not active:
                self.log({'event': 'bridge-route-ended', 'room': self.key, 'route': route.name,
                          'state': snapshot.get('state'), 'source': snapshot.get('source'),
                          'available': snapshot.get('available')})
                if route.foreign(snapshot): self.queue_selected = False
                elif self.queue_selected: self.idle_route = route
                route.release()
                self.route = None
        if not active:
            self.changed()
            return default
        route.sync(snapshot)
        with self.lock:
            if self.route is not route: return default
            if self.observation is not snapshot: route.sync(self.observation)
            return read(route, self.observation)

    def transport(self):
        state = self._read(lambda route, snapshot: route.transport(snapshot), 'STOPPED')
        if state == 'PLAYING' and time.monotonic() < self.transition_until: return 'TRANSITIONING'
        return state

    def _transition(self):
        """Report TRANSITIONING now and PLAYING (with a change event) once audio resumes."""
        self.transition_until = time.monotonic() + TRANSITION
        if self.transition_timer is not None: self.transition_timer.cancel()
        if TRANSITION <= 0: return
        timer = self.transition_timer = threading.Timer(TRANSITION + 0.2, self.changed)
        timer.daemon = True
        timer.start()

    def position(self):
        return self._read(lambda route, snapshot: route.position(snapshot), 0)

    def track(self):
        return self._read(lambda route, snapshot: route.track(snapshot))

    def autoplay_status(self):
        """Report continuation only when the route can use it."""
        return self._read(self._autoplay_status)

    def _autoplay_status(self, route, snapshot):
        if isinstance(route, RelayRoute):
            if not route.can_continue(): return None
        elif not can_continue(self.service.autoplay_enabled(), self.queue.repeat,
                              isinstance(route, ConnectRoute) and route.autoplay_context):
            return None
        return 'active' if route.beyond_queue(snapshot) else 'armed'

    def capabilities(self):
        return self._read(self._capabilities, frozenset(('play',)) if len(self.queue) else frozenset())

    def _capabilities(self, route, snapshot):
        operations = {'play', 'stop', 'seek', 'shuffle', 'repeat'}
        if not isinstance(route, RelayRoute) or route.can_pause(): operations.add('pause')
        if isinstance(route, ConnectRoute) or route.has_next(): operations.add('next')
        if self.queue.has_previous(): operations.add('previous')
        return frozenset(operations)

    def can_play(self):
        """A route could exist for this room's music (before anything is queued)."""
        return ((self.service.connect_urls.get(self.key) is not False and self.service.connect_available())
                or self.service.relay_available(self.speaker))

    # --- queue edits -----------------------------------------------------------------
    def queue_page(self):
        """Return one immutable view of the displayed rows and their revision."""
        with self.lock, self.queue.lock:
            return self.queue.snapshot(), self.queue.version

    def _check_revision(self, revision):
        if revision is not None and revision != self.queue.version:
            raise BackendError('Queue changed. Refresh the queue and select again.')

    def replace(self, uri, kind):
        entries = self.service.sources.expand(uri, kind)
        check_writes()
        self.replace_entries(entries)

    def stage_queue(self, entries, revision):
        """Commit a prepared list. The controller's following Seek and Play start it."""
        with self.lock:
            self._check_revision(revision)
            candidate = BridgeQueue()
            candidate.set_mode(self.queue.shuffle, self.queue.repeat)
            candidate.version = self.queue.version
            try: result = candidate.replace(entries)
            except ValueError as error: raise BackendError(str(error)) from error
            self.choose_route(candidate.snapshot())
            self._check_revision(revision)
            check_writes()
            self._stop_owned()
            self.release()
            self.queue, self.queue_selected = candidate, True
        self.changed()
        return result

    def replace_entries(self, entries):
        with self.lock:
            old = self.queue
            candidate = BridgeQueue()
            candidate.set_mode(old.shuffle, old.repeat)
            candidate.version = old.version
            candidate.replace(entries)
            route = self.choose_route(candidate.snapshot())
            check_writes()  # discovery may have blocked since expansion
            self.log({'event': 'bridge-play', 'room': self.key, 'route': route.name, 'tracks': len(candidate)})
            if isinstance(route, ConnectRoute):
                route.start(0, queue=candidate)
                self.queue = candidate
            else:
                # A URL fetch may arrive synchronously during play_url.
                previous = (route.station, route.offset, route.state, route.failures, route.requested_at,
                            route.source, route.prior_media)
                self.queue = candidate
                try:
                    route.start(0)
                except Exception:
                    self.queue = old
                    (route.station, offset, state, route.failures, route.requested_at,
                     route.source, route.prior_media) = previous
                    route._bump(offset, state)
                    raise
            if self.route is not None and self.route is not route: self.route.release()
            self.route, self.queue_selected, self.idle_route = route, True, None
            self.selection = secrets.token_hex(16)
            self._transition()
        self.changed()

    def _edit_state(self):
        """Read the old occurrence and position before changing the list."""
        if isinstance(self.route, ConnectRoute): self.route.resolve_edit()
        if not self.active: return None, 0
        route, snapshot = self.route, self.observation
        if isinstance(route, ConnectRoute) and route.foreign(snapshot):
            self.release()
            return None, 0
        if route.beyond_queue(snapshot): return None, 0
        return route.transport(snapshot), route.position(snapshot)

    def enqueue(self, uri, kind, as_next=False):
        entries = self.service.sources.expand(uri, kind)
        check_writes()
        return self.enqueue_entries(entries, as_next)

    def enqueue_entries(self, entries, as_next=False):
        entries = list(entries)
        with self.lock:
            state, position = self._edit_state()
            check_writes()
            route = self.route
            if isinstance(route, ConnectRoute):
                candidate = self.queue.copy()
                result = candidate.add(entries, as_next)
                if not route.eligible(entries):
                    raise BackendError('Only Spotify tracks can be added during Connect playback.')
                if state: self._restart_in_place(state, position, candidate)
                else: route.insert_pending(entries, as_next, candidate)
                self.queue = candidate
            else:
                result = self.queue.add(entries, as_next)
                if isinstance(route, RelayRoute): route.added(result, as_next)
        self.changed()
        return result

    def remove(self, number, revision=None):
        with self.lock:
            self._check_revision(revision)
            state, position = self._edit_state()
            self._check_revision(revision)   # synchronization can resolve a pending edit
            current = self.queue.numbers()[0]
            route = self.route
            if isinstance(route, ConnectRoute):
                candidate = self.queue.copy()
                candidate.remove(number)
                if not state: route.remove_pending(number, candidate)
                elif len(candidate): self._restart_in_place(state, 0 if number == current else position, candidate)
                else: route.stop()
                self.queue = candidate
            else:
                self.queue.remove(number)
                if isinstance(route, RelayRoute): route.removed(number)
                if not len(self.queue) and route is not None: route.stop()
                elif state and number == current: self._restart_in_place(state, 0)
            if not len(self.queue): self.release()
        self.changed()

    def clear(self, revision=None):
        with self.lock:
            self._check_revision(revision)
            self._stop_owned()
            self._check_revision(revision)
            self.queue.clear()
            self.release()
        self.changed()

    def move(self, first, count, before, revision):
        with self.lock:
            self._check_revision(revision)
            state, position = self._edit_state()
            self._check_revision(revision)
            candidate = self.queue.copy()
            positions = candidate.move(first, count, before)
            if candidate.version == self.queue.version: return
            route = self.route
            if isinstance(route, ConnectRoute):
                if not state:
                    raise BackendError('Cannot move tracks while Spotify is playing recommendations.')
                self._restart_in_place(state, position, candidate)
            elif isinstance(route, RelayRoute) and route.station.pending is not None:
                route.station.pending = sorted(positions[i - 1] + 1 for i in route.station.pending)
            self.queue = candidate
        self.changed()

    def select(self, number, revision=None):
        """Seek TRACK_NR: make it current, playing at once if the queue is playing."""
        with self.lock:
            self._check_revision(revision)
            if isinstance(self.route, ConnectRoute): self.route.resolve_edit()
            state = self.transport()
            self._check_revision(revision)
            if self.route is not None and self.route.foreign(self.observation): self.release()
            if isinstance(self.route, ConnectRoute):
                candidate = self.queue.copy()
                candidate.select(number)
                self._restart_in_place(state, 0, candidate)
                self.queue = candidate
            else:
                self.queue.select(number)
                if self.route is not None: self._restart_in_place(state, 0)
            self.queue_selected, self.idle_route = True, None
        self.changed()

    def use_queue(self):
        with self.lock: self.queue_selected, self.idle_route = True, None
        self.service.save()

    def _restart_in_place(self, state, position, candidate=None):
        if isinstance(self.route, ConnectRoute):
            if state in ('PLAYING', 'TRANSITIONING'):
                self.route.start(candidate.cursor, position, queue=candidate, restarting=True)
                self._transition()
            else:
                if self.route.pending_position is None:
                    self.route.paused_title = self.observation.get('title')
                    self.route.paused_ref = _spotify_ref(self.observation)
                self.route.pending_position = position
        elif state in ('PLAYING', 'TRANSITIONING'):
            self.route.start(self.queue.cursor, position)
            self._transition()
        else:
            if isinstance(self.route, RelayRoute): self.route.station = self.route._reset_station()
            self.route.seek(position)  # invalidate the old decoder even while paused

    # --- transport ------------------------------------------------------------------
    def choose_route(self, entries=None):
        if entries is None: entries = self.queue.snapshot()
        connect = self.service.connect_route(self, entries)
        if connect is not None: return connect
        if self.relay is None: self.relay = self.service.relay_route(self)
        if self.relay is not None and self.relay.eligible(entries): return self.relay
        raise BackendError(self.service.unavailable_reason(self.speaker, entries))

    def play(self):
        with self.lock:
            if not len(self.queue): raise BackendError('The queue is empty')
            previous = self.route or self.idle_route
            state = self.transport()
            if self.route is not None and self.route.foreign(self.observation): self.release()
            if previous is not None and not self.queue_selected:
                raise BackendError('The speaker has a different playback selection.')
            if isinstance(self.route, ConnectRoute) and self.route.pending_position is not None:
                self.route.start(self.queue.cursor, self.route.pending_position, restarting=True)
                self._transition()
            elif state == 'PAUSED_PLAYBACK' and not isinstance(self.route, PausedRoute):
                self.route.resume()
                self._transition()
            elif state in ('PLAYING', 'TRANSITIONING'):
                pass        # already playing (Play Now's Seek TRACK_NR started the chosen track)
            else:
                route = self.choose_route()
                position = self.route.offset if isinstance(self.route, PausedRoute) else 0
                self.log({'event': 'bridge-play', 'room': self.key, 'route': route.name,
                          'tracks': len(self.queue)})
                # Publish the route only once the speaker has accepted it, so a reader
                # never judges a route that has no receiver yet.
                if self.queue.cursor is None: self.queue.select(1)
                route.start(self.queue.cursor, position)
                if self.route is not None and self.route is not route: self.route.release()
                self.route = route
                self.selection = secrets.token_hex(16)
                self._transition()
            self.queue_selected, self.idle_route = True, None
        self.changed()

    def _require_active(self):
        if not self.active: raise BackendError('The bridge queue is not playing in this room')

    def pause(self):
        with self.lock: self._require_active(); self.route.pause()
        self.changed()

    def _stop_owned(self):
        if not self.active: return
        route = self.route
        if isinstance(route, ConnectRoute) and not route.controls(self.observation):
            self.release()
            return
        route.stop()

    def stop(self):
        with self.lock: self._stop_owned()
        self.changed()

    def next(self):
        with self.lock: self._require_active(); self.route.next(); self._transition()
        self.changed()

    def previous(self):
        with self.lock: self._require_active(); self.route.previous(); self._transition()
        self.changed()

    def seek(self, seconds):
        with self.lock: self._require_active(); self.route.seek(seconds); self._transition()
        self.changed()

    def set_mode(self, shuffle, repeat):
        with self.lock:
            if repeat not in ('one', 'off', 'all'): raise ValueError('Invalid repeat mode')
            if not shuffle and self.queue.explicit_order and isinstance(self.route, ConnectRoute):
                state, position = self._edit_state()
                candidate = self.queue.copy()
                candidate.set_mode(shuffle, repeat)
                if state: self._restart_in_place(state, position, candidate)
                elif self.route is not None: self.route.set_mode(shuffle, repeat)
                self.queue = candidate
            else:
                if self.active: self.route.set_mode(shuffle, repeat)
                self.queue.set_mode(shuffle, repeat)
        self.changed()

    def release(self):
        """Another selection (radio, line-in, a station) replaces the bridge queue's playback."""
        with self.lock:
            selected = self.queue_selected or self.route is not None
            if self.transition_timer is not None:
                self.transition_timer.cancel()
                self.transition_timer = None
            if self.route is not None: self.route.release()
            self.route = self.idle_route = None
            self.queue_selected = False
        if selected: self.service.save()

    def close(self):
        self.release()
        if self.relay is not None: self.relay.close()


# --- household service ------------------------------------------------------------------
class BridgePlayback:
    """Media sources, Spotify Connect control and the relay streamer, shared by rooms."""

    def __init__(self, sources, *, connect=None, streamer=None, connect_urls=None, discover=None,
                 relay=True, autoplay=None, state_file=None, log=print, clock=time.monotonic):
        self.sources, self.connect, self.streamer = sources, connect, streamer
        self.connect_urls = dict(connect_urls or {})      # room key -> ZeroConf URL, or False to disable
        self.discover = discover
        self.relay_enabled = relay
        self.autoplay = autoplay          # callable: the Spotify Autoplay setting, read live
        self.log, self.clock = log, clock
        self.players = {}
        self.lock = threading.RLock()
        self.ready = threading.Condition(self.lock)
        self.discovery = threading.Condition()
        self.discovered, self.discovering = {}, None  # normalized name -> (URL or None, expiry)
        # Queues and Connect sessions survive a bridge restart or config reload.
        self.state_file = Path(state_file) if state_file else None
        self.saved, self.loading = self._load(), set()
        self.dirty, self.writer, self.closing = threading.Event(), None, False

    def player(self, key, speaker, on_change=None):
        with self.ready:
            self.ready.wait_for(lambda: key not in self.loading)
            player = self.players.get(key)
            if player is not None:
                player.speaker, player.on_change = speaker, on_change or player.on_change
                return player
            if self.closing: raise BackendError('Bridge playback has stopped.')
            player = BridgePlayer(self, key, speaker, on_change)
            saved = self.saved.get(key)
            self.loading.add(key)
        # Receiver verification can block. Keep the old saved data available
        # to the writer and allow other rooms to open or save in the meantime.
        try:
            if saved is not None: player.restore(saved)
            with self.lock:
                self.saved.pop(key, None)
                self.players[key] = player
            return player
        finally:
            with self.ready:
                self.loading.remove(key)
                self.ready.notify_all()

    # --- persistence -------------------------------------------------------------------
    def _load(self):
        if self.state_file is None: return {}
        try:
            data = json.loads(self.state_file.read_text())
            rooms = data.get('rooms') if data.get('schema') == 1 else None
            return {key: value for key, value in rooms.items() if isinstance(key, str)} if isinstance(rooms, dict) else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def save(self):
        """Schedule a write. Callers may hold a player's lock, so never write here."""
        if self.state_file is None: return
        with self.lock:
            if self.closing: return
            self.dirty.set()
            if self.writer is None:
                self.writer = threading.Thread(target=self._write_loop, name='bridge-state', daemon=True)
                self.writer.start()

    def _write_loop(self):
        while self.dirty.wait():
            if self.closing: return
            time.sleep(.5)                      # coalesce bursts (a Play Now is several actions)
            self.dirty.clear()
            if self.closing: return
            self.write()

    def write(self):
        if self.state_file is None: return
        with self.lock:
            rooms, players = dict(self.saved), list(self.players.items())   # unopened rooms keep their state
        for key, player in players:
            rooms[key] = player.export()                # takes each player's lock on its own
        body = json.dumps({'schema': 1, 'rooms': rooms}, ensure_ascii=False, separators=(',', ':'))
        with self.lock:
            try:
                self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix='.' + self.state_file.name + '.', dir=self.state_file.parent)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as target:
                        os.fchmod(target.fileno(), 0o600)
                        target.write(body)
                    os.replace(temporary, self.state_file)
                finally:
                    try: os.unlink(temporary)
                    except FileNotFoundError: pass
            except OSError as error:
                self.log({'event': 'bridge-state-save-failed', 'error': str(error)})

    # --- routes ------------------------------------------------------------------------
    def autoplay_enabled(self):
        try: return bool(self.autoplay()) if callable(self.autoplay) else False
        except Exception: return False

    def connect_available(self):
        """Local preflight, cached briefly: capability reads happen on every CR100 event."""
        now = self.clock()
        cached = getattr(self, '_connect_ok', None)
        if cached is not None and now - cached[0] < 30: return cached[1]
        try: ok = self.connect is not None and bool(self.connect.available())
        except Exception: ok = False
        self._connect_ok = (now, ok)
        return ok

    def relay_available(self, speaker):
        return bool(self.relay_enabled and self.streamer is not None and self.streamer.available
                    and speaker.can_play_url())

    def connect_url(self, key, name):
        configured = self.connect_urls.get(key)
        if configured is False: return None
        if configured: return configured
        if self.discover is None or not name: return None
        wanted = ' '.join(name.casefold().split())
        if not wanted: return None
        with self.discovery:
            now = self.clock()
            cached = self.discovered.get(wanted)
            if cached and now < cached[1]: return cached[0]
            if self.discovering is not None:
                pending = self.discovering
                pending.add(wanted)
                self.discovery.wait_for(lambda: self.discovering is not pending)
                cached = self.discovered.get(wanted)
                return cached[0] if cached and self.clock() < cached[1] else None
            self.discovering = {wanted}
        try:
            found = {' '.join(label.casefold().split()): url for label, url in self.discover().items()
                     if isinstance(label, str) and isinstance(url, str) and url}
        except Exception as error:
            self.log({'event': 'connect-discovery-failed', 'error': str(error)})
            found = {}
        with self.discovery:
            now = self.clock()
            self.discovered = {k: v for k, v in self.discovered.items() if now < v[1]}
            for label, url in found.items(): self.discovered[label] = url, now + CONNECT_CACHE
            for label in self.discovering - found.keys(): self.discovered[label] = None, now + DISCOVERY_RETRY
            self.discovering = None
            self.discovery.notify_all()
            return self.discovered[wanted][0]

    def connect_route(self, player, entries):
        if not self.connect_available() or not ConnectRoute.eligible(entries): return None
        url = self.connect_url(player.key, getattr(player.speaker, 'name', ''))
        if not url: return None
        current = player.route
        if isinstance(current, ConnectRoute) and current.url == url: return current
        return ConnectRoute(player, self.connect, url)

    def relay_route(self, player):
        if not self.relay_enabled or self.streamer is None: return None
        return RelayRoute(player, self.streamer, self.sources)

    def unavailable_reason(self, speaker, entries):
        if not self.relay_enabled or self.streamer is None:
            return 'This speaker cannot play bridge music: it is not a Spotify Connect speaker and relay playback is off'
        if not speaker.can_play_url():
            return 'This speaker cannot play bridge music: it is not a Spotify Connect speaker and cannot play a URL'
        if self.streamer is None or not self.streamer.available:
            return 'Relay playback needs FFmpeg on the bridge'
        names = sorted({entry.source for entry in entries})
        return 'Relay playback for %s needs the bridge playback sign-in' % ', '.join(n.title() for n in names)

    def close(self):
        with self.ready:
            if self.closing: return
            self.closing = True
            self.dirty.set()                    # wake an idle writer
            self.ready.wait_for(lambda: not self.loading)
            players = list(self.players.values())
        if self.writer is not None: self.writer.join()
        self.write()                            # one final snapshot before teardown
        for player in players: player.close()
        if self.streamer is not None: self.streamer.close()
        close = getattr(self.connect, 'close', None)
        if callable(close): close()


def spotify_connect_discovery(browse, connect, timeout=2.0):
    """name -> ZeroConf URL for every Spotify Connect receiver answering on the LAN."""
    def discover():
        found = {}
        for service in browse('_spotify-connect._tcp.local', timeout):
            path = service['txt'].get('CPath') or '/'
            url = 'http://%s:%d%s' % (service['address'], service['port'], path if path.startswith('/') else '/' + path)
            try:
                info = connect.receiver_info(url)
            except Exception:
                continue
            for label in {info.get('remoteName'), service['instance']}:
                if isinstance(label, str) and label: found.setdefault(label, url)
        return found
    return discover
