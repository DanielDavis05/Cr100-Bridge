"""Bridge-owned Spotify continuation with an explicit, native Sonos queue.

Explicit selections use the speaker queue. Recommendations and the fallback
for speakers rejecting a single Spotify row use finite Connect tracks. Only
sessions owned by this policy may advance. Account preferences stay untouched.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
import time
from urllib.parse import unquote

from backends import BackendError, MODE_SETTINGS
from provider_playback import PlaybackTargetChanged, SpotifyPlaybackAdapter, check_writes, guard_writes, play_queue
from queue_policy import can_continue
from sonos_upnp import UPnPFault, container_rejected, parse_didl, soap

PREFETCH_TRACKS = 5
RECENT_TRACKS = 100
MAX_SKIPPED_BATCHES = 8
# Spotify on S1/S2 reports TRANSITIONING for several seconds after Play.
ADOPT_WINDOW = 15


class _Superseded(PlaybackTargetChanged):
    """A newer playback decision withdrew a command before it was sent."""


def spotify_track(uri):
    value = unquote(uri or '')
    match = re.match(r'(?:(?:x-sonos-spotify|x-sonos-http):)?(spotify:track:[A-Za-z0-9]{22})(?:$|[?./])', value)
    return match[1] if match else None


def seconds(value):
    try:
        a, b, c = map(int, value.split(':'))
        return a * 3600 + b * 60 + c
    except (ValueError, AttributeError):
        return None


def target(room):
    if not room.available or not room.binding.native_sonos:
        raise BackendError('Spotify Autoplay requires a verified Sonos speaker.')
    members = room.group_members()
    if members and room.key not in members:
        raise BackendError('Spotify Autoplay group changed.')
    try:
        coordinator = room.backend.room(members[0]) if members else room
    except KeyError:
        raise BackendError('Spotify Autoplay coordinator is unavailable.') from None
    if not coordinator or not coordinator.available:
        raise BackendError('Spotify Autoplay coordinator is unavailable.')
    binding = coordinator.binding
    if not binding.native_sonos:
        raise BackendError('Spotify Autoplay coordinator is unavailable.')
    return binding.native_id, binding.native_url


class NativeTransport:
    """A verified room's native endpoint; no provider or account API here."""
    def __init__(self, room):
        self.room = room
        self.uuid, self.base = target(room)
        self.revision, self.rows = None, ()

    def call(self, action, args=()):
        if not action.startswith('Get'):
            check_writes()
        try:
            return soap(self.base, 'AVTransport', action, [('InstanceID', 0)] + list(args), timeout=4)
        except UPnPFault as error:
            raise BackendError('Sonos could not confirm the Spotify playback action.') from error

    def snapshot(self):
        position = self.call('GetPositionInfo')
        media = self.call('GetMediaInfo')
        state = self.call('GetTransportInfo')
        entries = parse_didl(position.get('TrackMetaData', ''))
        item = entries[0] if entries else {}
        return {'state': state.get('CurrentTransportState'), 'source': media.get('CurrentURI', ''),
                'status': state.get('CurrentTransportStatus', 'OK'), 'length': int(media.get('NrTracks') or 0),
                'uri': position.get('TrackURI', ''), 'title': item.get('title', ''),
                'artist': item.get('artist', ''), 'duration': seconds(position.get('TrackDuration')),
                'position': seconds(position.get('RelTime')), 'index': int(position.get('Track') or 0)}

    def mode(self):
        return MODE_SETTINGS.get(self.call('GetTransportSettings').get('PlayMode'), (False, None))

    def replace_track(self, uri):
        """Stage a single row before dropping the old queue, including via HA."""
        from sonos_smapi import NativeSmapiPlan
        plan = NativeSmapiPlan(tuple(SpotifyPlaybackAdapter().prepare(uri, 'music')), False, 'Spotify')
        try:
            self.room.play_native_smapi(plan)
        except BackendError as error:
            # Only an explicit rejection of the *add* permits Connect fallback.
            # A lost reply, seek or removal failure could follow a committed edit.
            if container_rejected(error, 'AddURIToQueue'):
                return False
            raise
        return True

    def queue(self, *, fresh=False):
        from sonos_smapi import queue_page
        rows, revision, total = [], None, None
        while True:
            probe = not fresh and not rows and self.revision is not None
            page_total, update, entries = queue_page(self.base, len(rows), 1 if probe else 100)
            if total is None:
                if (probe and str(update) == self.revision and page_total == len(self.rows)
                        and tuple(item[0] for item in entries) == self.rows[:1]):
                    return list(self.rows)
                revision, total = update, page_total
            elif update != revision or page_total != total:
                raise BackendError('Sonos queue changed during playback check.')
            rows.extend(item[0] for item in entries)
            if len(rows) == total:
                self.revision, self.rows = str(revision), tuple(rows)
                return rows

    def clear(self, *, before_dispatch):
        rows = self.queue(fresh=True)
        if rows:
            if not self.revision or not int(self.revision):
                raise BackendError('Cannot verify the Sonos queue revision.')
            before_dispatch()
            self.call('RemoveTrackRangeFromQueue', [('StartingIndex', 1), ('NumberOfTracks', len(rows)),
                                                    ('UpdateID', self.revision)])
            self.room.queue_edited()

    def sleep_remaining(self):
        try:
            result = self.call('GetRemainingSleepTimerDuration')
            return seconds(result.get('RemainingSleepTimerDuration'))
        except Exception:
            return None

    def play_queue(self, number, *, before_dispatch):
        from sonos_smapi import queue_page
        uri = 'x-rincon-queue:%s#0' % self.uuid
        revision, rows = self.revision, self.rows

        def dispatch(action, args):
            before_dispatch()
            self.call(action, args)

        def verify():
            before_dispatch()
            total, update, page = queue_page(self.base, number - 1, 1)
            if (str(update) != revision or total != len(rows) or not page or page[0][0] != rows[number - 1]
                    or self.call('GetMediaInfo').get('CurrentURI') != uri):
                raise BackendError('Sonos playback changed while selecting the next track.')

        play_queue(dispatch, number, uri, verify=verify)
        self.room.queue_edited()

    def move_next(self, first, count, before, revision):
        if not revision or revision != self.revision or not 0 < int(revision) <= 0xffffffff:
            raise BackendError('Cannot verify the Sonos queue revision.')
        self.call('ReorderTracksInQueue', [('StartingIndex', first), ('NumberOfTracks', count),
            ('InsertBefore', before), ('UpdateID', revision)])
        self.room.queue_edited()


@dataclass
class Run:
    room: object
    transport: object
    mode: str
    seed: str
    queue: list = field(default_factory=list)
    cursor: int = 0                 # played historical prefix; never replay it
    candidates: list = field(default_factory=list)
    recent: list = field(default_factory=list)
    played: set = field(default_factory=set)
    stream: object = None
    stream_seed: str = ''
    stream_generation: int = 0
    exhausted: bool = False
    expected: str = ''
    repeat_track: bool = False  # finite bridge-owned Connect only
    identity: tuple | None = None
    maximum: int = 0
    terminal: int = 0
    foreign: bool = False
    suspended: bool = False
    pause_requested: bool = False
    started: float = 0
    key: tuple = field(init=False)
    members: tuple = field(init=False)
    addressed: tuple = field(init=False)
    last_index: int = 0
    last_queue_length: int = 0
    last_position: int | None = None
    last_duration: int | None = None   # the current row's, kept across the end-of-queue rewind
    loading: bool = False
    prefetch_failed: bool = False
    recommended: bool = False       # the current track was started by Autoplay, not chosen
    deadline: float | None = None
    adopt_until: float | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: object = field(default_factory=threading.RLock)

    def __post_init__(self):
        self.key = self.transport.uuid, self.transport.base
        self.members = tuple(self.room.group_members())
        binding = self.room.binding
        self.addressed = binding.native_id, binding.native_url
        self.played.update(self.recent)
        if self.mode == 'queue':
            self.foreign |= any(not spotify_track(row) for row in self.queue)
        if spotify_track(self.seed) == self.seed:
            self.played.add(self.seed)


class SpotifyAutoplay:
    def __init__(self, client, folder_provider, enabled, log=print, rooms=None, *,
                 connect_factory=None, transport_factory=NativeTransport, clock=time.monotonic,
                 poll_interval=.75, submit=None):
        self.client, self.folder_provider, self.enabled, self.log = client, folder_provider, enabled, log
        self.rooms = rooms or (lambda: ())
        self.connect_factory, self.transport_factory = connect_factory, transport_factory
        self.clock, self.poll_interval = clock, poll_interval
        self.submit = submit or (lambda job: threading.Thread(target=job,
            name='spotify-related-metadata', daemon=True).start())
        self.runs = {}
        self.pending = {}   # key -> Run, reserved before receiver or queue I/O
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread, self.connect = None, None

    def is_enabled(self):
        try:
            return self.enabled() is True
        except Exception:
            return False

    def start(self):
        with self.lock:
            if self.thread is None and not self.stop.is_set():
                self.thread = threading.Thread(target=self._loop, name='spotify-continuation', daemon=True)
                self.thread.start()

    def _connection(self):
        with self.lock:
            if self.stop.is_set():
                raise BackendError('Spotify playback is closed.')
            if self.connect is None:
                factory = self.connect_factory
                if factory is None:
                    from spotify_connect import SpotifyConnect
                    factory = SpotifyConnect
                self.connect = factory(self.client, self.folder_provider, log=self.log)
            return self.connect

    def _key(self, room):
        return target(room)

    def _current(self, run, *, pending=False):
        """A newer selection or Stop can retire this run while it waits on I/O."""
        if run.cancelled.is_set():
            return False
        try:
            binding = run.room.binding
            same_target = (self._key(run.room) == run.key == (run.transport.uuid, run.transport.base)
                           and run.addressed == (binding.native_id, binding.native_url)
                           and tuple(run.room.group_members()) == run.members)
        except BackendError:
            same_target = False
        with self.lock:
            owners = self.pending if pending else self.runs
            if (not same_target or self.stop.is_set() or owners.get(run.key) is not run
                    or (pending and run.adopt_until is not None and self.clock() >= run.adopt_until)
                    or (run.deadline is not None and self.clock() >= run.deadline)):
                run.cancelled.set()
            return not run.cancelled.is_set()

    @staticmethod
    def _identity(snap):
        return snap['source'], snap['title'], snap['artist'], snap['index'], snap.get('uri')

    def _matches(self, run, snap):
        source = 'x-sonos-vli:' if run.mode == 'native' else 'x-rincon-queue:'
        if not snap['source'].startswith(source) or not snap['title']:
            return False
        if run.identity is not None:
            return self._identity(snap) == run.identity
        if run.mode == 'native':
            track = spotify_track(snap['uri'])
            return snap['title'] == run.expected and (not track or track == (run.recent[-1] if run.recent else run.seed))
        return spotify_track(snap['uri']) == run.seed

    def _owned_snapshot(self, run, expected=None, *, activated=False):
        """Check the exact occurrence again after any blocking preparation."""
        if not self._current(run):
            return None
        snap = run.transport.snapshot()
        if expected is None:
            matches = self._matches(run, snap)
        elif activated and run.mode == 'queue' and snap['source'].startswith('x-sonos-vli:'):
            # A successful addUser can switch away from Q:0 and briefly
            # resume a cached track before our finite Play reaches Sonos.
            matches = True
        else:
            # A completed Sonos queue can legitimately be rewound to row 1.
            # Compare with the terminal report already verified by _tick.
            matches = self._identity(snap) == self._identity(expected) and snap['state'] == expected['state']
        if not matches or snap.get('status', 'OK') not in ('OK', '') or not self._current(run):
            run.cancelled.set()
            return None
        return snap

    def owns_native_queue(self, room):
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return False
        return run is not None and run.mode == 'native' and self._still_owned(run)

    def _still_owned(self, run):
        # Actions and Up Next can arrive between polls, including after takeover.
        if run.suspended:
            with run.lock:
                try:
                    if run.suspended:
                        self._tick(run)
                except Exception:
                    run.cancelled.set()
        return self._current(run)

    def _cancel(self, room):
        try:
            key = self._key(room)
        except BackendError:
            key = None
        with self.lock:
            for table in (self.pending, self.runs):
                for target_key, run in list(table.items()):
                    if key == target_key or getattr(run, 'room', None) is room:
                        del table[target_key]
                        run.cancelled.set()

    def _discard_pending(self, run):
        with self.lock:
            if self.pending.get(run.key) is run:
                del self.pending[run.key]

    def _register(self, run, *, pending=False):
        reader = getattr(run.transport, 'sleep_remaining', None)
        remaining = reader() if callable(reader) else None
        if remaining:
            run.deadline = self.clock() + remaining
        if pending and not self._current(run, pending=True):
            return False
        with self.lock:
            if self.stop.is_set() or (pending and self.pending.get(run.key) is not run):
                return False
            self.pending.pop(run.key, None)
            run.adopt_until = None
            previous = self.runs.get(run.key)
            if previous:
                previous.cancelled.set()
            self.runs[run.key] = run
        self.start()
        return True

    def _track(self, uri):
        try:
            item = self.client.get('/tracks/' + uri.rpartition(':')[2])
        except Exception:
            raise BackendError('Spotify cannot load the selected track. Try again.') from None
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not item['name']:
            raise BackendError('Spotify cannot identify the selected track.')
        return item['name']

    def play_provider(self, room, uri, kind):
        if not self.is_enabled():
            return False
        if not room.available or not room.binding.native_sonos:
            return False                              # bridge-owned queues play it themselves
        transport = self.transport_factory(room)       # validate route before any mutation
        if kind == 'music' and spotify_track(uri) != uri:
            raise BackendError('Unsupported Spotify Autoplay selection.')
        run = Run(room, transport, 'queue', uri, started=self.clock())
        with self.lock:
            previous = self.runs.pop(run.key, None)
            if previous:
                previous.cancelled.set()
            self.pending[run.key] = run

        def guard():
            if not self._current(run, pending=True):
                raise _Superseded('This Spotify selection is no longer active.')

        try:
            # Add, removal of the old rows, selection, Seek and Play can
            # each be separated by a newer Stop or selection.
            with guard_writes(guard):
                guard()
                self._start_selection(run, kind, guard)
        except _Superseded:
            pass  # The controller's newer Stop or selection owns the room.
        finally:
            if run.adopt_until is None:
                self._discard_pending(run)
        return True

    def _start_selection(self, run, kind, guard):
        room, transport, uri = run.room, run.transport, run.seed
        if kind == 'music':
            replace_track = getattr(transport, 'replace_track', None)
            native_queue = replace_track and replace_track(uri)
        else:
            room.play_provider(uri, kind)
            native_queue = True
        guard()
        if native_queue:
            # A queue read failure after a successful start must not cause a retry.
            try:
                run.queue = transport.queue()
            except Exception:
                run.adopt_until = self.clock() + ADOPT_WINDOW
                return
            run.foreign = any(not spotify_track(row) for row in run.queue)
        else:
            connection = self._connection()
            connection.prepare()
            run.expected = self._track(uri)
            def replace_queue():
                guard()
                transport.clear(before_dispatch=guard)
                guard()
            connection.play_track(transport.base, uri, before_activate=guard, before_play=replace_queue)
            run.mode, run.recent = 'native', [uri]
        run.started = self.clock()
        self._register(run, pending=True)

    def queue_added(self, room, uri, result, as_next=False):
        """Provider Add retains its existing encoding/API, then journals the append."""
        if not self.is_enabled() and not self.runs:
            return
        try:
            key = self._key(room)
        except BackendError:
            return
        try:
            self._added(room, uri, result, as_next)
        except Exception:
            # The enqueue already succeeded. Returning an error would cause
            # controller retries and duplicate explicit music.
            self.log({'event': 'spotify-autoplay-queue-changed', 'room': key[0],
                      'message': 'Music was queued; continuation was disarmed after a queue change.'})
            return
        if self.is_enabled():
            self._adopt_queue(room)

    def _added(self, room, uri, result, as_next):
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return
        if run is None or run.cancelled.is_set():
            return
        with run.lock:
            try:
                if as_next and run.mode == 'native' and result:
                    first = int(result.get('FirstTrackNumberEnqueued') or 0)
                    count = int(result.get('NumTracksAdded') or 0)
                    if first > run.cursor + 1 and count > 0:
                        self._move_added(run, uri, result, first, count)
                self._queue_sync(run)
            except Exception:
                run.cancelled.set()
                raise

    def _move_added(self, run, uri, result, first, count):
        """Move only the acknowledged insertion, conditional on the speaker's revision."""
        rows = run.transport.queue(fresh=True)
        revision = run.transport.revision
        start, end = first - 1, first - 1 + count
        if (not revision or not 0 < int(revision) <= 0xffffffff or end > len(rows)
                or int(result.get('NewQueueLength', len(rows))) != len(rows)
                or rows[:start] + rows[end:] != run.queue):
            raise BackendError('Sonos queue changed after adding music.')
        track = spotify_track(uri)
        if track and (count != 1 or spotify_track(rows[start]) != track):
            raise BackendError('Sonos returned a different Spotify track.')
        # A native receipt pins the full verified post-add queue, including
        # expanded collections. HA play_media can only prove a unique single
        # insertion against the exact pre-add queue.
        if hasattr(result, 'queue_revision'):
            if (result.queue_base != run.transport.base or result.queue_revision != revision
                    or result.queue_rows != tuple(rows)):
                raise BackendError('Sonos queue changed after adding music.')
        else:
            expected = track or uri
            def matches(row):
                return (spotify_track(row) or row) == expected
            if (count != 1 or not expected or not matches(rows[start])
                    or (start and matches(rows[start - 1])) or (end < len(rows) and matches(rows[end]))):
                raise BackendError('Cannot identify the new Sonos queue occurrence.')
        if self._current(run):
            run.transport.move_next(first, count, run.cursor + 1, revision)

    @staticmethod
    def _mode(run, fresh=False):
        if run.mode == 'native':
            return False, 'one' if run.repeat_track else 'off'
        if fresh and run.mode == 'queue' and hasattr(run.transport, 'mode'):
            return run.transport.mode()
        return getattr(run.room, 'shuffle_repeat', lambda: (False, 'off'))()

    def finite_repeat(self, room, desired=None):
        """Only the bridge can repeat a finite recommendation outside Q:0."""
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return None
        if run is None or run.mode != 'native' or run.cancelled.is_set():
            return None
        if desired is not None:
            with run.lock:
                if run.mode != 'native' or run.cancelled.is_set() or not run.recent:
                    raise BackendError('Spotify playback changed. Reopen Play Mode.')
                snap = self._owned_snapshot(run)
                if not snap or snap['state'] not in ('PLAYING', 'PAUSED_PLAYBACK'):
                    raise BackendError('Spotify playback changed. Reopen Play Mode.')
                run.repeat_track = desired == 'one'
        return 'one' if run.repeat_track else 'off'

    def _eligible(self, run, fresh=False):
        return can_continue(self.is_enabled(), self._mode(run, fresh)[1], not run.foreign)

    def status(self, room):
        """'active' on an Autoplay recommendation, 'armed' when Spotify will continue, else None.

        Read-only: uses the run table and the room's cached transport state.
        The caller checks the saved preference.
        """
        try:
            key = self._key(room)
        except BackendError:
            return None
        with self.lock:
            run = self.runs.get(key)
        if run is not None:
            if (run.cancelled.is_set() or not self._eligible(run) or run.prefetch_failed
                    or (run.exhausted and not run.candidates and not run.recommended)):
                return None
            return 'active' if run.recommended else 'armed'
        if getattr(room, 'shuffle_repeat', lambda: (False, 'off'))()[1] != 'off':
            return None
        # A Spotify row in the Sonos queue is adopted as soon as it plays.
        # External Spotify Connect (x-sonos-vli without a run) is never adopted.
        avt = getattr(room, 'avt', None) or {}
        if (avt.get('AVTransportURI') or '').startswith('x-rincon-queue:') \
                and spotify_track(avt.get('CurrentTrackURI') or ''):
            return 'armed'
        return None

    def _announce(self):
        """Let controllers refresh their Autoplay icon after the setting changes."""
        try:
            rooms = list(self.rooms())
        except Exception:
            return
        for _, _, room in rooms:
            try:
                room.backend.changed(room.key)
            except Exception:
                pass

    def claims_action(self, room, service, action, args):
        """Next on an armed run is ours even when the player omits it (last queue row)."""
        if service == 'AVTransport' and action == 'SetPlayMode':
            return args.get('NewPlayMode') in ('NORMAL', 'REPEAT_ONE') and self.finite_repeat(room) is not None
        if service != 'AVTransport' or action != 'Next':
            return False
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return False
        if run is None or not self._still_owned(run):
            return False
        with run.lock:
            snap = self._owned_snapshot(run) if self._can_skip(run) else None
            return bool(snap and snap['state'] == 'PLAYING')

    def offers_next(self, room):
        # Event and SOAP reads cannot poll a paused speaker for ownership.
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return False
        return run is not None and self._can_skip(run)

    def _can_skip(self, run):
        if run.cancelled.is_set() or run.suspended: return False
        if run.mode == 'native':
            return run.cursor < len(run.queue) or (self.is_enabled() and not run.foreign)
        return (self._eligible(run) and not self._mode(run)[0]
                and run.last_index > 0 and run.last_index == len(run.queue))

    def before_action(self, room, service, action, args):
        if service != 'AVTransport':
            return None
        if (action in ('Stop', 'Previous', 'SetAVTransportURI', 'BecomeCoordinatorOfStandaloneGroup')
                or (action == 'Seek' and args.get('Unit') == 'TRACK_NR')):
            # A Play can still be awaiting adoption, with no registered run.
            self._cancel(room)
            return None
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return None
        if run is None or not self._still_owned(run):
            return None
        elif action == 'SetPlayMode' and run.mode == 'native':
            mode = MODE_SETTINGS.get(args.get('NewPlayMode'))
            if mode not in ((False, 'one'), (False, 'off')) or self.finite_repeat(room, mode[1]) != mode[1]:
                raise BackendError('Only Repeat Track is available during a recommendation.')
            return {}
        elif action == 'Pause':
            run.suspended = run.pause_requested = True
        elif action == 'Seek':
            run.maximum, run.terminal = 0, 0
        elif action == 'Next':
            with run.lock:
                snap = self._owned_snapshot(run)
                if not snap or run.suspended or snap['state'] != 'PLAYING':
                    return None
                self._queue_sync(run)
                if run.mode == 'native':
                    # Next skips a repeated occurrence without changing the mode
                    # on the next recommendation.
                    repeating = run.repeat_track
                    if run.cursor < len(run.queue):
                        self._play_pending(run, snap)
                    elif self.is_enabled():
                        run.repeat_track = False
                        try:
                            advanced = self._recommend(run, snap)
                        finally:
                            run.repeat_track = repeating and run.mode == 'native'
                        if not advanced:
                            if run.cancelled.is_set() or run.suspended:
                                return {}
                            raise BackendError('Related music is loading. Try Next again shortly.')
                    else:
                        run.cancelled.set()
                        return None
                    return {}
                mode = self._mode(run, fresh=True)
                if (mode == (False, 'off') and snap['source'].startswith('x-rincon-queue:')
                        and snap['index'] > 0 and snap['index'] == len(run.queue)
                        and not run.foreign and self.is_enabled()):
                    if not self._recommend(run, snap):
                        if run.cancelled.is_set() or run.suspended:
                            return {}
                        raise BackendError('Related music is loading. Try Next again shortly.')
                    return {}
        return None

    def after_action(self, room, service, action, args, result=None):
        if service != 'AVTransport':
            return
        try:
            key = self._key(room)
        except BackendError:
            return
        run = self.runs.get(key)
        if action == 'AddURIToQueue':
            self._added(room, args.get('EnqueuedURI', ''), result, args.get('EnqueueAsNext') in ('1', 'true'))
        elif run and action == 'RemoveTrackFromQueue':
            with run.lock:
                index = int(args.get('ObjectID', '').rpartition('/')[2]) - 1
                if run.mode == 'queue' and index == run.cursor:
                    run.cancelled.set()            # explicit removal of the playing occurrence
                if index < run.cursor:
                    run.cursor -= 1
                if 0 <= index < len(run.queue):
                    del run.queue[index]
                self._queue_sync(run)
        elif run and action == 'RemoveAllTracksFromQueue':
            with run.lock:
                if run.mode == 'queue': run.cancelled.set()
                run.queue, run.cursor = [], 0
        elif run and action == 'Play':
            self._resume(run)
        elif run and action == 'ConfigureSleepTimer':
            interval = seconds(args.get('NewSleepTimerDuration', ''))
            run.deadline = self.clock() + interval if interval else None
        if self.is_enabled() and action in ('Play', 'Seek'):
            self._adopt_queue(room, retry=True)

    def _adopt_queue(self, room, retry=False):
        """Arm continuation for a Spotify row already PLAYING from the Sonos queue.

        The player usually reports TRANSITIONING right after Play, so with
        retry the service loop keeps checking for ADOPT_WINDOW seconds.
        """
        try:
            key = self._key(room)
        except BackendError:
            return False
        with self.lock:
            if key in self.runs or key in self.pending:
                return True
            if self.stop.is_set():
                return False
            # Reserve before the first snapshot. Stop must be able to retire
            # even the initial attempt or one already copied by the retry loop.
            run = Run(room, self.transport_factory(room), 'queue', '', started=self.clock())
            if run.key != key:
                return False
            self.pending[key] = run
        return self._try_adoption(run, retry)

    def _try_adoption(self, run, retry):
        try:
            if not self.is_enabled() or not self._current(run, pending=True):
                run.cancelled.set()
                return False
            snap = run.transport.snapshot()
            if not self._current(run, pending=True):
                return False
            seed = spotify_track(snap['uri'])
            # Never follow another queue, including a different occurrence
            # of the same song while the original Play is transitioning.
            if (snap['source'] != 'x-rincon-queue:%s#0' % run.transport.uuid
                    or snap.get('status', 'OK') not in ('OK', '')
                    or (run.seed and seed and spotify_track(run.seed) not in (None, seed))
                    or (run.last_index and snap['index'] and snap['index'] != run.last_index)):
                run.cancelled.set()
                return False
            if seed:
                run.seed = seed
                run.last_index = snap['index'] or run.last_index
            if snap['state'] != 'PLAYING' or not seed:
                return False
            rows = run.transport.queue()
            if not self._current(run, pending=True):
                return False
            if not 0 < snap['index'] <= len(rows) or spotify_track(rows[snap['index'] - 1]) != seed:
                run.cancelled.set()
                return False
            current = run.transport.snapshot()
            if (current['source'] != snap['source'] or current['index'] != snap['index']
                    or spotify_track(current['uri']) != seed or current.get('status', 'OK') not in ('OK', '')):
                run.cancelled.set()
                return False
            if current['state'] != 'PLAYING' or not self._current(run, pending=True):
                return False
            run.queue, run.started = rows, self.clock()
            run.foreign = any(not spotify_track(row) for row in rows)
            run.played.add(seed)
            return self.is_enabled() and self._register(run, pending=True)
        except Exception:
            return False
        finally:
            if not retry or run.cancelled.is_set():
                self._discard_pending(run)
            elif run.adopt_until is None:
                with self.lock:
                    if self.pending.get(run.key) is run:
                        run.adopt_until = run.started + ADOPT_WINDOW

    def _retry_adoptions(self):
        with self.lock:
            pending = [run for run in self.pending.values() if run.adopt_until is not None]
        for run in pending:
            self._try_adoption(run, retry=True)

    def _queue_sync(self, run):
        new = run.transport.queue()
        # Played rows persist. Unknown edits to history have ambiguous duplicate
        # occurrences; disarm instead of replaying old music.
        if new[:run.cursor] != run.queue[:run.cursor]:
            raise BackendError('Sonos queue history changed; start a new Spotify selection.')
        run.queue = new
        if run.mode == 'queue':
            run.foreign |= any(not spotify_track(row) for row in new)

    @staticmethod
    def _resume(run):
        run.suspended = run.pause_requested = False
        run.terminal = run.maximum = 0
        run.last_position = run.last_duration = None

    def _play_pending(self, run, expected):
        if run.suspended or not self._owned_snapshot(run, expected):
            return False
        def guard():
            if run.suspended or not self._current(run):
                raise _Superseded
        try:
            run.transport.play_queue(run.cursor + 1, before_dispatch=guard)
        except _Superseded:
            return False
        except Exception:
            run.cancelled.set()
            raise
        run.mode, run.identity, run.maximum, run.terminal = 'queue', None, 0, 0
        run.last_position, run.last_index, run.last_queue_length = None, 0, 0
        run.last_duration = None
        run.recommended = run.repeat_track = False
        run.foreign |= any(not spotify_track(row) for row in run.queue)
        run.started = self.clock()
        return True

    def _prefetch(self, run):
        if run.loading or len(run.candidates) >= PREFETCH_TRACKS or run.exhausted \
                or run.prefetch_failed or run.cancelled.is_set() \
                or self.stop.is_set() or not self.is_enabled() or run.foreign:
            return
        run.loading = True
        seed = run.seed
        generation = run.stream_generation
        def fetch():
            try:
                if run.cancelled.is_set() or self.stop.is_set() or not self.is_enabled():
                    return
                connection = self._connection()
                factory = getattr(connection, 'recommendation_stream', None)
                stream = run.stream
                if callable(factory) and (stream is None or run.stream_seed != seed):
                    stream = factory(seed, recent=run.recent[-RECENT_TRACKS:])
                    with run.lock:
                        if generation != run.stream_generation or run.cancelled.is_set() or self.stop.is_set():
                            return
                        run.stream, run.stream_seed = stream, seed
                for _ in range(MAX_SKIPPED_BATCHES):
                    if run.cancelled.is_set() or self.stop.is_set() or not self.is_enabled() \
                            or generation != run.stream_generation:
                        return
                    candidates = (stream.next_batch(recent=run.recent[-RECENT_TRACKS:]) if stream is not None
                                  else connection.recommendations(seed, run.recent[-RECENT_TRACKS:]))
                    with run.lock:
                        if run.cancelled.is_set() or self.stop.is_set() or generation != run.stream_generation:
                            return
                        seen = run.played | set(run.candidates)
                        fresh = []
                        for uri in candidates:
                            if spotify_track(uri) == uri and uri not in seen:
                                fresh.append(uri)
                                seen.add(uri)
                        run.candidates.extend(fresh)
                        if not candidates or getattr(stream, 'exhausted', False):
                            run.exhausted = True
                        if fresh or run.exhausted:
                            return
                        if stream is None:
                            run.exhausted = True   # legacy injection has no cursor to advance
                            return
                # A station yielding only previously played music must not spin
                # forever or silently relax the no-repeat rule.
                with run.lock:
                    if generation == run.stream_generation:
                        run.exhausted = True
            except Exception:
                with run.lock:
                    if generation == run.stream_generation:
                        run.prefetch_failed = True
            finally:
                with run.lock:
                    run.loading = False
        try:
            self.submit(fetch)
        except Exception:
            run.loading, run.prefetch_failed = False, True

    def _play_connect(self, run, uri, expected, *, repeat=False):
        """The receiver sign-in and server lookup can each outlive the run."""
        activated = False

        def guard():
            if run.suspended or not self._current(run):
                raise _Superseded
            if repeat:
                if not run.repeat_track:
                    raise _Superseded
            elif (not activated and not self._eligible(run, fresh=True)) or run.transport.queue() != run.queue:
                raise _Superseded
            if (not self._owned_snapshot(run, expected, activated=activated) or run.suspended
                    or (not repeat and not self.is_enabled()) or not self._current(run)):
                raise _Superseded

        def before_activate():
            nonlocal activated
            guard()
            activated = True  # before_play is only reached after a successful addUser.

        try:
            self._connection().play_track(run.transport.base, uri, before_activate=before_activate, before_play=guard)
        except _Superseded:
            return False
        return self._current(run)

    def _recommend(self, run, expected=None):
        if not self._current(run) or not self.is_enabled() or run.foreign:
            run.cancelled.set()
            return False
        if run.suspended or not self._eligible(run, fresh=True):
            return False
        # Polling can miss short songs and shuffled occurrences entirely. Exclude
        # every explicit recording from recommendations, including unseen rows.
        run.played.update(filter(None, map(spotify_track, run.queue)))
        # Recheck at dispatch as a queued song may have played since prefetch.
        run.candidates = [uri for uri in run.candidates if uri not in run.played]
        if not run.candidates:
            if run.prefetch_failed:
                raise BackendError('Spotify related music is unavailable. Start a new selection to retry.')
            if run.exhausted:
                run.cancelled.set()
                self.log({'event': 'spotify-autoplay-exhausted', 'room': run.transport.uuid})
                return False
            self._prefetch(run)
            return False
        uri = run.candidates[0]
        # Queue callers have reached the end (or pressed Next on its final
        # row). Native playback retains an already-consumed historical prefix.
        # A physical enqueue can complete while its callback waits on run.lock.
        pending_cursor = len(run.queue) if run.mode == 'queue' else run.cursor
        before = expected or self._owned_snapshot(run)
        if not before:
            return False
        name = self._track(uri)
        if run.suspended or not self.is_enabled() or not self._owned_snapshot(run, before):
            return False
        self._queue_sync(run)
        if pending_cursor < len(run.queue):
            run.cursor = pending_cursor
            return self._play_pending(run, before)
        if not self._eligible(run, fresh=True):
            return False
        # Flag before the speaker reports the new track, so the controller's
        # event for it already reads the recommendation state.
        previous, run.recommended = run.recommended, True
        try:
            played = self._play_connect(run, uri, before)
        except BaseException:
            run.recommended = previous
            raise
        if not played:
            run.recommended = previous
            if not run.suspended and self._current(run):
                # An explicit enqueue may have landed during receiver setup.
                self._queue_sync(run)
                if pending_cursor < len(run.queue):
                    run.cursor = pending_cursor
                    return self._play_pending(run, before)
            return False
        run.candidates.remove(uri)
        # Every existing row is now history; a later Next must not replay the
        # final queue row that Next-on-last-row just left.
        run.cursor = max(run.cursor, pending_cursor)
        run.mode, run.expected, run.identity = 'native', name, None
        run.maximum, run.terminal, run.started = 0, 0, self.clock()
        run.last_position, run.last_index, run.last_queue_length = None, 0, 0
        run.last_duration = None
        run.played.add(uri)
        run.recent.append(uri)
        run.recent = run.recent[-RECENT_TRACKS:]
        self.log({'event': 'spotify-autoplay-next', 'room': run.transport.uuid})
        return True

    def _tick(self, run):
        if not self._current(run):
            return
        snap = run.transport.snapshot()
        if snap.get('status', 'OK') not in ('OK', '') or not self._current(run):
            run.cancelled.set()
            return
        expected_source = 'x-sonos-vli:' if run.mode == 'native' else 'x-rincon-queue:'
        identity = self._identity(snap)
        if run.suspended:
            if not self._matches(run, snap):
                run.cancelled.set()
                return
            run.identity = identity
            if snap['state'] != 'PLAYING':
                run.pause_requested = False
                return
            if run.pause_requested:
                return  # A PLAYING report can predate our in-flight Pause.
            self._resume(run)
        if run.identity is None:
            match = snap['source'].startswith(expected_source) and snap['state'] == 'PLAYING' and snap['title']
            if run.mode == 'native':
                match = match and self._matches(run, snap)
            if not match:
                if self.clock() - run.started > 20:
                    raise BackendError('Spotify Autoplay did not start the selected source.')
                return
            run.identity = identity
        if not snap['source'].startswith(expected_source):
            run.cancelled.set()
            return
        if snap['state'] == 'PLAYING':
            if identity != run.identity:
                if run.mode == 'native':           # external takeover, even on same vli URI
                    run.cancelled.set()
                    return
                run.identity, run.maximum = identity, 0
                run.last_position = None
            if run.mode == 'queue':
                uri = spotify_track(snap['uri'])
                if uri:
                    run.played.add(uri)
                    if not run.recent or run.recent[-1] != uri:
                        run.recent.append(uri)
                        run.recent = run.recent[-RECENT_TRACKS:]
                    if run.seed != uri:
                        run.seed = uri
                        run.stream_generation += 1
                        run.stream, run.stream_seed, run.candidates = None, '', []
                        run.exhausted, run.prefetch_failed = False, False
                else:
                    run.foreign = True
                run.cursor = max(0, snap['index'] - 1)
                if (run.last_index != snap['index'] or run.last_queue_length != len(run.queue)
                        or snap.get('length', len(run.queue)) != len(run.queue)):
                    self._queue_sync(run)
                run.last_index = snap['index']
                run.last_queue_length = len(run.queue)
            if snap['position'] is not None:
                if run.last_position is not None and snap['position'] < run.last_position - 2:
                    run.maximum = 0                # external seek/repeat must not look finished
                run.last_position = snap['position']
            run.maximum = max(run.maximum, snap['position'] or 0)
            run.last_duration = snap['duration']
            run.terminal = 0
            # Metadata only: the current finite track is untouched while this loads.
            if self._eligible(run): self._prefetch(run)
            return
        if snap['state'] not in ('PAUSED_PLAYBACK', 'STOPPED', 'NO_MEDIA_PRESENT'):
            return
        # At the end of a queue, S1 and S2 players stop and rewind to row 1, so a
        # finished multi-row queue reports the first row's title at 0:00.
        rewound = (run.mode == 'queue' and snap['state'] == 'STOPPED' and snap['index'] in (0, 1)
                   and identity != run.identity
                   and snap['source'] == run.identity[0] and (snap['position'] or 0) <= 1
                   and run.last_duration and run.maximum >= run.last_duration - 2)
        if (run.mode == 'native' or snap['title']) and identity != run.identity and not rewound:
            run.cancelled.set()                    # a different externally selected item
            return
        duration, position = snap['duration'], snap['position']
        if rewound:
            duration, position = run.last_duration, 0
        complete = duration and run.maximum >= duration - 2 and position is not None \
            and (position <= 1 or position >= duration)
        if not complete:
            run.suspended = True                   # manual/external pause, never exhaustion
            return
        run.terminal += 1
        if run.terminal < 2:
            return
        if run.mode == 'native' and run.repeat_track and run.recent:
            if self._play_connect(run, run.recent[-1], snap, repeat=True):
                run.identity, run.maximum, run.terminal = None, 0, 0
                run.last_position, run.started = None, self.clock()
            return
        if self._mode(run, fresh=True)[1] != 'off':
            # Leave transient terminal reports to the repeating speaker. A later
            # mode change must not turn this old stop into a new completion.
            run.maximum, run.terminal = 0, 0
            return
        self._queue_sync(run)
        if run.mode == 'queue':
            # A shuffled queue can finish on any original row. All entries that
            # existed at the last playing observation are history at a natural
            # stop; entries appended after that observation remain pending.
            run.cursor = max(run.cursor, run.last_queue_length, run.last_index, snap['index'])
        if run.cursor < len(run.queue):
            self._play_pending(run, snap)
        elif self.is_enabled() and not run.foreign:
            self._recommend(run, snap)
        else:
            run.cancelled.set()                    # finish current, no stop/pause command

    def _loop(self):
        previous_enabled = False
        while not self.stop.wait(self.poll_interval):
            now_enabled = self.is_enabled()
            if now_enabled and not previous_enabled:
                try:
                    for _, _, room in self.rooms():
                        self._adopt_queue(room)
                except Exception:
                    pass
            if now_enabled != previous_enabled:
                self._announce()
            previous_enabled = now_enabled
            try:
                self._retry_adoptions()
            except Exception:
                pass
            with self.lock:
                runs = list(self.runs.items())
            for key, run in runs:
                try:
                    with run.lock:
                        self._tick(run)
                except Exception:
                    run.cancelled.set()
                    self.log({'event': 'spotify-autoplay-stopped', 'room': run.transport.uuid,
                              'message': 'Playback changed or continuation is unavailable; start a new selection.'})
                if run.cancelled.is_set():
                    with self.lock:
                        if self.runs.get(key) is run:
                            del self.runs[key]
            # An Off installation has no native SDK session or keepalive once
            # its last already-playing finite track has finished.
            idle = None
            with self.lock:
                if not self.runs and not self.is_enabled() and self.connect is not None:
                    idle, self.connect = self.connect, None
            if idle is not None:
                idle.close()

    def close(self):
        self.stop.set()
        with self.lock:
            for run in (*self.runs.values(), *self.pending.values()):
                run.cancelled.set()
            self.pending.clear()
        if self.connect is not None:
            self.connect.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(2)
