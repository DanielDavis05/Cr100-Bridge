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
from queue_policy import can_continue
from sonos_upnp import soap, parse_didl

PREFETCH_TRACKS = 5
RECENT_TRACKS = 100
MAX_SKIPPED_BATCHES = 8
# Spotify on S1/S2 reports TRANSITIONING for several seconds after Play.
ADOPT_WINDOW = 15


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
    coordinator = room.backend.room(members[0]) if members else room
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
        return soap(self.base, 'AVTransport', action, [('InstanceID', 0)] + list(args), timeout=4)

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
        from provider_playback import SpotifyPlaybackAdapter
        from sonos_smapi import NativeSmapiPlan
        from sonos_upnp import container_rejected
        plan = NativeSmapiPlan(tuple(SpotifyPlaybackAdapter().prepare(uri, 'music')), False, 'Spotify')
        try:
            self.room.play_native_smapi(plan)
        except BackendError as error:
            # Only an explicit rejection of the *add* permits Connect fallback.
            # A lost reply, seek or removal failure could follow a committed edit.
            if container_rejected(error) and str(error.__cause__).startswith('AddURIToQueue '):
                return False
            raise
        return True

    def queue(self):
        rows, revision = [], None
        while True:
            result = soap(self.base, 'ContentDirectory', 'Browse', [('ObjectID', 'Q:0'),
                ('BrowseFlag', 'BrowseDirectChildren'), ('Filter', '*'), ('StartingIndex', len(rows)),
                ('RequestedCount', 1 if not rows and self.revision is not None else 100),
                ('SortCriteria', '')], timeout=4)
            total, update = int(result['TotalMatches']), result.get('UpdateID')
            if not rows:
                if update is not None and update == self.revision and total == len(self.rows):
                    return list(self.rows)
                revision = update
            elif revision is None or update != revision:
                raise BackendError('Sonos queue changed during playback check.')
            entries = parse_didl(result.get('Result', ''))
            rows.extend(item['res'] for item in entries)
            if len(rows) == total:
                self.revision, self.rows = revision, tuple(rows)
                return rows
            if not entries or len(rows) > total:
                raise BackendError('Cannot read the complete Sonos queue safely.')

    def clear(self):
        if self.queue():
            self.call('RemoveAllTracksFromQueue')
            self.room.queue_edited()

    def sleep_remaining(self):
        try:
            result = self.call('GetRemainingSleepTimerDuration')
            return seconds(result.get('RemainingSleepTimerDuration'))
        except Exception:
            return None

    def play_queue(self, number):
        self.call('SetAVTransportURI', [('CurrentURI', 'x-rincon-queue:%s#0' % self.uuid), ('CurrentURIMetaData', '')])
        self.call('Seek', [('Unit', 'TRACK_NR'), ('Target', number)])
        self.call('Play', [('Speed', 1)])
        self.room.queue_edited()

    def move_next(self, first, count, before):
        self.call('ReorderTracksInQueue', [('StartingIndex', first), ('NumberOfTracks', count),
            ('InsertBefore', before), ('UpdateID', 0)])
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
    started: float = 0
    members: tuple = ()
    last_index: int = 0
    last_queue_length: int = 0
    last_position: int | None = None
    last_duration: int | None = None   # the current row's, kept across the end-of-queue rewind
    loading: bool = False
    prefetch_failed: bool = False
    recommended: bool = False       # the current track was started by Autoplay, not chosen
    deadline: float | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: object = field(default_factory=threading.RLock)

    def __post_init__(self):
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
        self.pending = {}   # key -> (room, deadline): Play issued, not yet PLAYING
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
        return not run.cancelled.is_set()

    def _cancel(self, room):
        try:
            key = self._key(room)
        except BackendError:
            return
        with self.lock:
            self.pending.pop(key, None)
            run = self.runs.pop(key, None)
            if run:
                run.cancelled.set()

    def _register(self, run):
        run.members = tuple(run.room.group_members())
        reader = getattr(run.transport, 'sleep_remaining', None)
        remaining = reader() if callable(reader) else None
        if remaining:
            run.deadline = self.clock() + remaining
        with self.lock:
            key = (run.transport.uuid, run.transport.base)
            previous = self.runs.get(key)
            if previous:
                previous.cancelled.set()
            self.runs[key] = run
        self.start()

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
        # Explicit selections use Sonos regardless of the household preference.
        # Receivers without a working Sonos Spotify account retain finite Connect.
        replace_track = getattr(transport, 'replace_track', None)
        if kind != 'music' or (replace_track and replace_track(uri)):
            self._cancel(room)
            if kind != 'music':
                room.play_provider(uri, kind)
            # A queue read failure after a successful start must not cause a retry.
            try:
                rows = transport.queue()
            except Exception:
                self._adopt_queue(room, retry=True)
                return True
            self._register(Run(room, transport, 'queue', uri, queue=rows, started=self.clock()))
            return True
        connection = self._connection()
        connection.prepare()
        name = self._track(uri)
        def replace_queue():
            self._cancel(room)
            transport.clear()
        connection.play_track(transport.base, uri, before_play=replace_queue)
        run = Run(room, transport, 'native', uri, expected=name, recent=[uri], started=self.clock())
        self._register(run)
        return True

    def queue_added(self, room, uri, result, as_next=False):
        """Provider Add retains its existing encoding/API, then journals the append."""
        if not self.is_enabled() and not self.runs:
            return
        try:
            key = self._key(room)
        except BackendError:
            return
        try:
            self._added(room, result, as_next)
        except Exception:
            # The enqueue already succeeded. Returning an error would cause
            # controller retries and duplicate explicit music.
            self._cancel(room)
            self.log({'event': 'spotify-autoplay-queue-changed', 'room': key[0],
                      'message': 'Music was queued; continuation was disarmed after a queue change.'})
            return
        if self.is_enabled():
            self._adopt_queue(room)

    def _added(self, room, result, as_next):
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return
        if run is None or run.cancelled.is_set():
            return
        with run.lock:
            if as_next and run.mode == 'native' and result:
                first, count = int(result.get('FirstTrackNumberEnqueued') or 0), int(result.get('NumTracksAdded') or 0)
                if first and count and first > run.cursor + 1:
                    run.transport.move_next(first, count, run.cursor + 1)
            self._queue_sync(run)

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
                snap = run.transport.snapshot()
                if (not snap['source'].startswith('x-sonos-vli:') or snap['title'] != run.expected
                        or snap['state'] not in ('PLAYING', 'PAUSED_PLAYBACK')):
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
        return run is not None and self._still_owned(run) and self._can_skip(run)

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
        try:
            run = self.runs.get(self._key(room))
        except BackendError:
            return None
        if run is None:
            return None
        if action in ('Stop', 'Previous', 'SetAVTransportURI', 'BecomeCoordinatorOfStandaloneGroup'):
            self._cancel(room)
        elif not self._still_owned(run):
            return None
        elif action == 'SetPlayMode' and run.mode == 'native':
            mode = MODE_SETTINGS.get(args.get('NewPlayMode'))
            if mode not in ((False, 'one'), (False, 'off')) or self.finite_repeat(room, mode[1]) != mode[1]:
                raise BackendError('Only Repeat Track is available during a recommendation.')
            return {}
        elif action == 'Pause':
            run.suspended = True
        elif action == 'Seek':
            if args.get('Unit') == 'TRACK_NR':
                self._cancel(room)
            else:
                run.maximum, run.terminal = 0, 0
        elif action == 'Next':
            with run.lock:
                if run.mode == 'native':
                    self._queue_sync(run)
                    # Next skips a repeated occurrence without changing the mode
                    # on the next recommendation.
                    repeating = run.repeat_track
                    if run.cursor < len(run.queue):
                        self._play_pending(run)
                    elif self.is_enabled():
                        run.repeat_track = False
                        try:
                            advanced = self._recommend(run)
                        finally:
                            run.repeat_track = repeating and run.mode == 'native'
                        if not advanced:
                            if run.cancelled.is_set():
                                self._cancel(room)
                                return None
                            raise BackendError('Related music is loading. Try Next again shortly.')
                    else:
                        self._cancel(room)
                        return None
                    return {}
                snap = run.transport.snapshot()
                self._queue_sync(run)
                mode = self._mode(run, fresh=True)
                if (mode == (False, 'off') and snap['source'].startswith('x-rincon-queue:')
                        and snap['index'] > 0 and snap['index'] == len(run.queue)
                        and not run.foreign and self.is_enabled()):
                    if not self._recommend(run):
                        if run.cancelled.is_set():
                            self._cancel(room)
                            return None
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
            self._added(room, result, args.get('EnqueueAsNext') in ('1', 'true'))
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
            run.suspended, run.terminal, run.maximum = False, 0, 0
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
            if key in self.runs:
                self.pending.pop(key, None)
                return True
        try:
            transport = self.transport_factory(room)
            snap = transport.snapshot()
            seed = spotify_track(snap['uri'])
            # Never adopt external autonomous Connect.
            if snap['state'] == 'PLAYING' and snap['source'].startswith('x-rincon-queue:') and seed:
                run = Run(room, transport, 'queue', seed, queue=transport.queue(), started=self.clock())
                with self.lock:
                    self.pending.pop(key, None)
                self._register(run)
                return True
        except Exception:
            pass
        if retry:
            with self.lock:
                self.pending[key] = (room, self.clock() + ADOPT_WINDOW)
        return False

    def _retry_adoptions(self):
        with self.lock:
            pending = list(self.pending.items())
        for key, (room, deadline) in pending:
            if self.clock() >= deadline or not self.is_enabled():
                with self.lock:
                    if self.pending.get(key, (None,))[0] is room:
                        del self.pending[key]
                continue
            self._adopt_queue(room)

    def _queue_sync(self, run):
        new = run.transport.queue()
        # Played rows persist. Unknown edits to history have ambiguous duplicate
        # occurrences; disarm instead of replaying old music.
        if new[:run.cursor] != run.queue[:run.cursor]:
            raise BackendError('Sonos queue history changed; start a new Spotify selection.')
        run.queue = new
        if run.mode == 'queue':
            run.foreign |= any(not spotify_track(row) for row in new)

    def _play_pending(self, run):
        if run.cancelled.is_set() or run.suspended or self.stop.is_set():
            return
        run.mode, run.identity, run.maximum, run.terminal = 'queue', None, 0, 0
        run.last_position, run.last_index, run.last_queue_length = None, 0, 0
        run.last_duration = None
        run.recommended = run.repeat_track = False
        run.foreign |= any(not spotify_track(row) for row in run.queue)
        run.transport.play_queue(run.cursor + 1)
        run.started = self.clock()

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

    def _recommend(self, run):
        if run.cancelled.is_set() or self.stop.is_set() or not self.is_enabled() or run.foreign:
            run.cancelled.set()
            return False
        if run.suspended or not self._eligible(run, fresh=True):
            return False
        connection = self._connection()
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
        before = run.transport.snapshot()
        if ((run.mode == 'native' and (not before['source'].startswith('x-sonos-vli:')
                                      or before['title'] != run.expected))
                or (run.mode == 'queue' and not before['source'].startswith('x-rincon-queue:'))
                or (run.terminal >= 2 and before['state'] == 'PLAYING')):
            run.cancelled.set()
            return False
        name = self._track(uri)
        if run.cancelled.is_set() or run.suspended or self.stop.is_set() or not self.is_enabled():
            return False
        after = run.transport.snapshot()
        if (self._key(run.room) != (run.transport.uuid, run.transport.base)
                or (run.members and tuple(run.room.group_members()) != run.members)
                or (run.deadline is not None and self.clock() >= run.deadline)
                or any(after.get(field) != before.get(field)
                       for field in ('source', 'uri', 'title', 'artist', 'index', 'state'))):
            run.cancelled.set()
            return False
        self._queue_sync(run)
        if pending_cursor < len(run.queue):
            run.cursor = pending_cursor
            self._play_pending(run)
            return True
        if not self._eligible(run, fresh=True):
            return False
        run.candidates.remove(uri)
        # Flag before the speaker reports the new track, so the controller's
        # event for it already reads the recommendation state.
        previous, run.recommended = run.recommended, True
        try:
            connection.play_track(run.transport.base, uri)
        except BaseException:
            run.recommended = previous
            raise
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
        if run.cancelled.is_set():
            return
        if self._key(run.room) != (run.transport.uuid, run.transport.base) \
                or (run.members and tuple(run.room.group_members()) != run.members) \
                or (run.deadline is not None and self.clock() >= run.deadline):
            run.cancelled.set()
            return
        snap = run.transport.snapshot()
        if snap.get('status', 'OK') not in ('OK', ''):
            run.cancelled.set()
            return
        expected_source = 'x-sonos-vli:' if run.mode == 'native' else 'x-rincon-queue:'
        identity = (snap['source'], snap['title'], snap['artist'], snap['index'] if run.mode == 'queue' else 0,
                    snap.get('uri'))
        if run.suspended:
            if run.identity is not None:
                match = identity == run.identity
            elif run.mode == 'native':
                match = snap['title'] == run.expected
            else:
                match = spotify_track(snap['uri']) == run.seed
            if match and snap['source'].startswith(expected_source) and snap['title']:
                run.identity = identity
            else:
                run.cancelled.set()
            return
        if run.identity is None:
            match = snap['source'].startswith(expected_source) and snap['state'] == 'PLAYING' and snap['title']
            if run.mode == 'native':
                match = match and snap['title'] == run.expected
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
        rewound = (run.mode == 'queue' and snap['state'] == 'STOPPED' and identity != run.identity
                   and snap['source'] == run.identity[0] and (snap['position'] or 0) <= 1
                   and run.last_duration and run.maximum >= run.last_duration - 2)
        if snap['title'] and identity != run.identity and not rewound:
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
            if not self.stop.is_set() and not run.cancelled.is_set():
                self._connection().play_track(run.transport.base, run.recent[-1])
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
            self._play_pending(run)
        elif self.is_enabled() and not run.foreign:
            self._recommend(run)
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
            for run in self.runs.values():
                run.cancelled.set()
        if self.connect is not None:
            self.connect.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(2)
