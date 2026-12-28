"""Global, provider-independent alarms for the bridge and native CR100 adapters.

Providers resolve canonical references at firing time; credentials and resolved
playback URLs are never written to the alarm database. Executors implement actual
playback and ownership checks. A successful execute/fallback callback MUST return
an opaque ownership handle, not a stream URL or an authentication token.

The scheduler uses UTC occurrence keys and a durable dispatch journal. Ambiguous
speaker acknowledgements are reconciled rather than blindly replayed. Recurring
wall times in a DST gap are skipped, and a repeated wall time fires once, at its
first occurrence. Missed alarms older than ``missed_grace`` are not played late.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time as wall_time, timedelta, timezone
import hashlib
import html
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import quote, unquote
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
NATIVE_TIME_SERVER = '0.sonostime.pool.ntp.org,1.sonostime.pool.ntp.org,2.sonostime.pool.ntp.org,3.sonostime.pool.ntp.org'
SCHEMA_VERSION = 1
ACTIVE = ('preparing', 'playing', 'uncertain')
PENDING = ('claimed', 'preparing', 'retry')
UNFINISHED = PENDING + ('playing', 'uncertain', 'snoozed', 'stopping', 'cancelling')
HISTORY_LIMIT = 256
RECOVERY_SECONDS = 60
_STATUS = "json_extract(data, '$.status')"
_TERMINAL = _STATUS + ' NOT IN ' + str(UNFINISHED)


class AlarmError(Exception):
    def __init__(self, message, code=501):
        super().__init__(message)
        self.code = code


class ExecutionUncertain(Exception):
    """Playback may have started; reconcile before another playback/fallback."""


class _GraceExpired(Exception):
    """A final renderer-side lookup used up the occurrence's grace period."""


class _DispatchContext(dict):
    """Keep the elapsed-time check local to dispatch, out of persisted context."""
    def __init__(self, context, remaining):
        super().__init__(context)
        self.remaining = remaining


def _integer(value, low, high, name):
    if isinstance(value, bool): raise AlarmError('Invalid %s' % name, 402)
    try: result = int(value)
    except (ValueError, TypeError): raise AlarmError('Invalid %s' % name, 402) from None
    if str(value).strip() != str(result) or not low <= result <= high:
        raise AlarmError('Invalid %s' % name, 402)
    return result


def _boolean(value):
    if value is True or value in ('1', 'true'): return True
    if value is False or value in ('0', 'false'): return False
    raise AlarmError('Expected a boolean', 402)


def _duration(value, *, allow_empty=True):
    if value in (None, '') and allow_empty: return None
    if isinstance(value, int) and not isinstance(value, bool):
        return _integer(value, 1, 7 * 86400, 'duration')
    match = re.fullmatch(r'(\d{1,3}):([0-5]\d):([0-5]\d)', str(value))
    if not match: raise AlarmError('Expected H:MM:SS duration', 402)
    seconds = int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3])
    return _integer(seconds, 1, 7 * 86400, 'duration')


def _native_snooze_duration(value):
    # The CR100 sends unpadded fields (for example, 0:9:0 for nine minutes).
    match = re.fullmatch(r'(\d{1,3}):([0-5]?\d):([0-5]?\d)', str(value))
    if match: value = '%s:%02d:%02d' % (match[1], int(match[2]), int(match[3]))
    return _duration(value, allow_empty=False)


def hms(seconds):
    seconds = max(0, int(seconds))
    return '%d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def _zone(value):
    fixed = re.fullmatch(r'UTC([+-])(\d{2}):([0-5]\d)', str(value))
    if fixed:
        minutes = int(fixed[2]) * 60 + int(fixed[3])
        if minutes >= 24 * 60: raise AlarmError('Invalid fixed timezone offset', 402)
        return timezone(timedelta(minutes=minutes if fixed[1] == '+' else -minutes), str(value))
    try: return ZoneInfo(str(value))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise AlarmError('Unknown IANA timezone', 402) from None


def recurrence_days(value):
    """Python weekdays; Sonos ON_ digits use Sunday=0, Monday=1."""
    if value in ('DAILY', 'ONCE'): return set(range(7))
    if value == 'WEEKDAYS': return set(range(5))
    if value == 'WEEKENDS': return {5, 6}
    if isinstance(value, str) and re.fullmatch(r'ON_[0-6]{1,7}', value):
        digits = value[3:]
        if len(set(digits)) != len(digits): raise AlarmError('Duplicate recurrence day', 402)
        return {(int(digit) + 6) % 7 for digit in digits}
    raise AlarmError('Unsupported alarm recurrence', 402)


@dataclass(frozen=True)
class AlarmMediaRef:
    provider: str
    content_id: str
    account_ref: str | None = None

    @classmethod
    def parse(cls, value):
        if isinstance(value, cls): value = asdict(value)
        if not isinstance(value, dict) or set(value) - {'provider', 'content_id', 'account_ref'}:
            raise AlarmError('Expected a canonical media reference, without credentials', 402)
        provider, content = value.get('provider'), value.get('content_id')
        if not isinstance(provider, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', provider):
            raise AlarmError('Invalid alarm provider', 402)
        if not isinstance(content, str) or not content or len(content) > 2048 or any(ord(c) < 32 for c in content):
            raise AlarmError('Invalid canonical content ID', 402)
        if re.match(r'(?i)(https?|rtsp|icy)://', content) or '?' in content or '#' in content:
            raise AlarmError('Store a canonical content ID instead of a temporary URL', 402)
        account = value.get('account_ref')
        if account is not None and (not isinstance(account, str) or not re.fullmatch(r'[\w.:-]{1,160}', account)):
            raise AlarmError('Invalid account reference', 402)
        return cls(provider, content, account)

    def as_dict(self): return asdict(self)

    def uri(self):
        return 'x-cr100-alarm:%s:%s%s' % (self.provider, quote(self.content_id, safe=''),
            '' if self.account_ref is None else '?account=' + quote(self.account_ref, safe=''))


@dataclass(frozen=True)
class PlaybackRequest:
    """Ephemeral; never persisted. kind is live, track, queue, or chime."""
    kind: str
    uri: str
    metadata: str = ''
    title: str = ''
    preserve_queue: bool = True
    items: tuple = ()

    def __post_init__(self):
        if self.kind not in ('live', 'track', 'queue', 'chime') or not isinstance(self.uri, str) or not self.uri:
            raise AlarmError('Provider returned an invalid playback request')


@dataclass(frozen=True)
class NativeAlarmProgram:
    uri: str
    metadata: str = ''
    stable: bool = False
    renderer_reachable: bool = False


class AlarmProviderRegistry:
    """Providers: describe(ref), resolve(ref, context), optional sources/from_native/native_uri."""
    def __init__(self, providers=None):
        self.providers = dict(providers or {})

    def register(self, name, provider):
        AlarmMediaRef.parse({'provider': name, 'content_id': 'validation'})
        if not callable(getattr(provider, 'describe', None)) or not callable(getattr(provider, 'resolve', None)):
            raise TypeError('Alarm providers need describe() and resolve()')
        self.providers[name] = provider
        return provider

    def provider(self, reference):
        provider = self.providers.get(reference.provider)
        if provider is None: raise AlarmError('Alarm source provider is unavailable: %s' % reference.provider)
        return provider

    def describe(self, reference):
        reference = AlarmMediaRef.parse(reference)
        try: result = self.provider(reference).describe(reference)
        except AlarmError: raise
        except Exception as error:
            raise AlarmError('Alarm source is unavailable: ' + type(error).__name__) from error
        if not isinstance(result, dict) or not isinstance(result.get('title'), str) or not result['title']:
            raise AlarmError('Provider cannot describe this alarm source')
        return {'title': result['title'][:256], 'provider': reference.provider,
                'content_id': reference.content_id, 'account_ref': reference.account_ref}

    def resolve(self, reference, context):
        request = self.provider(reference).resolve(reference, context)
        if not isinstance(request, PlaybackRequest): raise AlarmError('Provider returned no playback request')
        return request

    def sources(self):
        result = []
        for name, provider in self.providers.items():
            reader = getattr(provider, 'sources', None)
            try:
                items = [] if reader is None else reader()
                for item in items:
                    ref = AlarmMediaRef.parse(item.get('media_ref', {'provider': name,
                                               'content_id': item.get('content_id'),
                                               'account_ref': item.get('account_ref')}))
                    result.append({'media_ref': ref.as_dict(), **self.describe(ref)})
            except Exception as error:
                result.append({'provider': name, 'available': False, 'error': type(error).__name__})
        return result

    def native_uri(self, reference):
        if reference.provider == 'chime': return 'x-rincon-buzzer:0'
        encode = getattr(self.providers.get(reference.provider), 'native_uri', None)
        return encode(reference) if encode else reference.uri()

    def native_metadata(self, reference, title):
        encode = getattr(self.providers.get(reference.provider), 'native_metadata', None)
        return encode(reference, title) if encode else None

    def from_native(self, uri, metadata=''):
        if uri.startswith('x-cr100-alarm:'):
            body = uri[len('x-cr100-alarm:'):]
            identity, _, account = body.partition('?account=')
            provider, separator, content = identity.partition(':')
            if not separator: raise AlarmError('Invalid alarm reference', 402)
            return AlarmMediaRef.parse({'provider': provider, 'content_id': unquote(content),
                                       'account_ref': unquote(account) if account else None})
        if uri == 'x-rincon-buzzer:0': return AlarmMediaRef('chime', 'default')
        for provider in self.providers.values():
            decoder = getattr(provider, 'from_native', None)
            if decoder:
                result = decoder(uri, metadata)
                if result is not None: return AlarmMediaRef.parse(result)
        raise AlarmError('This alarm source is not registered', 402)


class CallbackAlarmExecutor:
    """Actual backend operations, injected without coupling alarms to HA/Sonos.

    execute(request, context)->opaque handle; owns(context, handle)->bool|None;
    stop(context, handle) may return False when a final ownership check fails.
    Optional fallback(context) and recover(context) also
    return handles. capture(context) supplies ownership for shared sleep timers.
    Callbacks must be bounded. Only explicit True authorizes stopping playback.
    """
    def __init__(self, execute, owns, stop, *, fallback=None, recover=None, capture=None, live_group=None):
        self._execute, self._owns, self._stop = execute, owns, stop
        self._fallback, self._recover, self._capture = fallback, recover, capture
        self.live_group = live_group

    @staticmethod
    def handle(value):
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', value):
            raise ExecutionUncertain('Executor must return an opaque playback ownership handle')
        return value

    def execute(self, request, context): return self.handle(self._execute(request, context))
    def owns(self, context, handle): return self._owns(context, handle)
    def stop(self, context, handle): return self._stop(context, handle)
    def fallback(self, context):
        if self._fallback is None: raise AlarmError('No compatible fallback chime is available')
        return self.handle(self._fallback(context))
    def recover(self, context):
        if self._recover is None: return None
        result = self._recover(context)
        return None if result is None else self.handle(result)
    def capture(self, context):
        if self._capture is None: raise AlarmError('This backend cannot safely own a bridge sleep timer')
        return self.handle(self._capture(context))


class AlarmStore:
    """SQLite transactions serialize native/web edits and occurrence claims."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        with self.lock, self.db:
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            version = self.get_meta('schema_version', SCHEMA_VERSION)
            if version != SCHEMA_VERSION: raise AlarmError('Unsupported alarm database version')
            self.set_meta('schema_version', SCHEMA_VERSION)
            self.db.execute('CREATE TABLE IF NOT EXISTS alarms (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, alarm_id INTEGER NOT NULL, '
                            'occurrence REAL NOT NULL, data TEXT NOT NULL, UNIQUE(alarm_id, occurrence))')
            self.db.execute('CREATE TABLE IF NOT EXISTS sleep (room TEXT PRIMARY KEY, data TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, state TEXT NOT NULL, data TEXT NOT NULL)')
            # Expression indexes work with existing version-one journals. The
            # unique (alarm_id, occurrence) index also serves latest-per-alarm.
            self.db.execute(f'CREATE INDEX IF NOT EXISTS runs_status ON runs({_STATUS}, occurrence)')
            self.db.execute('CREATE INDEX IF NOT EXISTS runs_recent ON runs(occurrence)')
            self.db.execute(f'CREATE INDEX IF NOT EXISTS runs_terminal ON runs(occurrence) WHERE {_TERMINAL}')
            self.db.execute('CREATE INDEX IF NOT EXISTS commands_state ON commands(state)')
            # Retain only exact deduplication keys after retiring the payload.
            # A high-water mark would drop valid occurrences after a clock edit.
            self.db.execute('CREATE TABLE IF NOT EXISTS retired_runs (alarm_id INTEGER, occurrence REAL, '
                            'PRIMARY KEY(alarm_id, occurrence)) WITHOUT ROWID')
            self.db.execute('CREATE TABLE IF NOT EXISTS retired_commands (id TEXT PRIMARY KEY) WITHOUT ROWID')
            self.db.execute('BEGIN IMMEDIATE')
            self._trim_runs()
            self._trim_commands()

    def get_meta(self, key, default=None):
        with self.lock:
            row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value)))

    def increment(self, key):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            value = int(self.get_meta(key, 0)) + 1
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value)))
            return value

    @property
    def version(self): return int(self.get_meta('alarm_version', 1))

    def records(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute('SELECT data FROM alarms ORDER BY id')]

    def records_with_latest(self):
        with self.lock:
            rows = self.db.execute('SELECT a.data, (SELECT r.data FROM runs r WHERE r.alarm_id=a.id '
                                   'ORDER BY r.occurrence DESC LIMIT 1) FROM alarms a ORDER BY a.id')
            return [(json.loads(a), json.loads(r) if r else None) for a, r in rows]

    def get(self, alarm_id):
        with self.lock:
            row = self.db.execute('SELECT data FROM alarms WHERE id=?', (alarm_id,)).fetchone()
            if row is None: raise AlarmError('No such alarm', 701)
            return json.loads(row[0])

    def check_revision(self, alarm_id, expected_revision):
        try: record = self.get(alarm_id)
        except AlarmError as error:
            if expected_revision is None or error.code != 701: raise
            raise AlarmError('Alarm was deleted; reload before continuing', 409) from None
        if expected_revision is not None and record['revision'] != expected_revision:
            raise AlarmError('Alarm changed; reload before continuing', 409)
        return record

    def save(self, record, expected_revision=None):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if record.get('id') is None:
                cursor = self.db.execute('INSERT INTO alarms(data) VALUES (?)', ('{}',))
                record = {**record, 'id': cursor.lastrowid, 'revision': 1}
            else:
                if expected_revision is None: expected_revision = record.get('revision')
                old = self.check_revision(record['id'], expected_revision)
                record = {**record, 'revision': old['revision'] + 1}
                for run in self.runs(PENDING + ('snoozed',), alarm_id=record['id']):
                    self._write_run(run, status='cancelled', resume_at=None)
            self.db.execute('UPDATE alarms SET data=? WHERE id=?', (json.dumps(record), record['id']))
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('alarm_version', json.dumps(self.version + 1)))
            return record

    def delete(self, alarm_id, *, expected_revision=None):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.check_revision(alarm_id, expected_revision)
            # The player drains these exact handles, including after a restart.
            # Nothing can claim/resume a run between cancellation and deletion.
            stopping = []
            for run in self.runs(UNFINISHED, alarm_id=alarm_id):
                if run.get('handle') and run['status'] in ('playing', 'uncertain', 'stopping', 'cancelling'):
                    stopping.append(self._write_run(run, status='cancelling', stop_target='cancelled'))
                else:
                    self._write_run(run, status='cancelled', resume_at=None)
            self.db.execute('DELETE FROM alarms WHERE id=?', (alarm_id,))
            self.db.execute('DELETE FROM retired_runs WHERE alarm_id=?', (alarm_id,))
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('alarm_version', json.dumps(self.version + 1)))
            return stopping

    def _matches(self, alarm, *, manual=False):
        row = self.db.execute('SELECT data FROM alarms WHERE id=?', (alarm['id'],)).fetchone()
        if not row: return False
        current = json.loads(row[0])
        return (current['revision'] == alarm['revision'] and not current.get('handoff')
                and current['execution_owner'] == alarm['execution_owner']
                and current['execution_owner'] in ('bridge', 'native')
                and (current['enabled'] or manual))

    def claim(self, alarm, occurrence, now, *, parent_id=None, manual=False):
        identity = '%s:%.6f' % (alarm['id'], occurrence)
        run_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
        context = {'run_id': run_id, 'alarm_id': alarm['id'], 'room': alarm['room'],
                   'occurrence': occurrence, 'generation': run_id, 'alarm_revision': alarm['revision'],
                   'include_linked': alarm['include_linked'], 'volume': alarm['volume'],
                   'play_mode': alarm['play_mode'], 'duration': alarm['duration'],
                   'media_ref': alarm['media_ref']}
        record = {'id': run_id, 'alarm_id': alarm['id'], 'occurrence': occurrence,
                  'created_at': now, 'status': 'claimed', 'context': context,
                  'alarm_revision': alarm['revision'], 'snapshot': alarm, 'manual': manual,
                  'handle': None, 'deadline': None, 'attempts': 0, 'parent_id': parent_id}
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if not self._matches(alarm, manual=manual): return None
            if parent_id is not None:
                parent = self.run(parent_id)
                if (not parent or parent['status'] != 'snoozed' or parent['alarm_id'] != alarm['id']
                        or parent['alarm_revision'] != alarm['revision'] or parent['resume_at'] != occurrence):
                    return None
                self._write_run(parent, status='resumed')
            if self.db.execute('SELECT 1 FROM retired_runs WHERE alarm_id=? AND occurrence=?',
                               (alarm['id'], occurrence)).fetchone():
                return None
            cursor = self.db.execute('INSERT OR IGNORE INTO runs VALUES (?,?,?,?)',
                                    (run_id, alarm['id'], occurrence, json.dumps(record)))
            return record if cursor.rowcount else None

    def runs(self, statuses=None, *, alarm_id=None, limit=None):
        where, params = [], []
        if statuses is not None:
            where.append(f"{_STATUS} IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)
        if alarm_id is not None:
            where.append('alarm_id=?')
            params.append(alarm_id)
        query = 'SELECT data FROM runs'
        if where: query += ' WHERE ' + ' AND '.join(where)
        if limit is None:
            query += ' ORDER BY occurrence, rowid'
        else:
            query += ' ORDER BY occurrence DESC, rowid DESC LIMIT ?'
            params.append(limit)
        with self.lock:
            records = [json.loads(row[0]) for row in self.db.execute(query, params)]
        return records if limit is None else records[::-1]

    def occurrence(self, alarm_id, occurrence):
        with self.lock:
            row = self.db.execute('SELECT data FROM runs WHERE alarm_id=? AND occurrence=?',
                                  (alarm_id, occurrence)).fetchone()
            return json.loads(row[0]) if row else None

    def run(self, run_id):
        with self.lock:
            row = self.db.execute('SELECT data FROM runs WHERE id=?', (run_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def dispatch_current(self, context):
        """Final read at the renderer boundary, including Radio's stream lookup."""
        with self.lock:
            row = self.db.execute('SELECT r.data, a.data FROM runs r JOIN alarms a ON r.alarm_id=a.id '
                                  'WHERE r.id=?', (context['run_id'],)).fetchone()
            if not row: return False
            run, alarm = map(json.loads, row)
            if isinstance(context, _DispatchContext) and context.remaining() < 0:
                raise _GraceExpired
            return (run['status'] == 'preparing' and alarm['execution_owner'] == 'bridge'
                    and run['alarm_revision'] == alarm['revision'] == context['alarm_revision']
                    and (alarm['enabled'] or run.get('manual', False)))

    def _trim_runs(self):
        # Preserve the last result of rarely firing alarms, even when other
        # alarms fill the recent page. Live entries are never retention victims.
        retired = self.db.execute(f'''
            DELETE FROM runs WHERE rowid IN (
                SELECT rowid FROM runs WHERE {_TERMINAL}
                ORDER BY occurrence DESC, rowid DESC LIMIT -1 OFFSET ?
            ) AND (NOT EXISTS (SELECT 1 FROM alarms WHERE id=runs.alarm_id)
                   OR EXISTS (SELECT 1 FROM runs newer WHERE newer.alarm_id=runs.alarm_id
                              AND newer.occurrence > runs.occurrence))
            RETURNING alarm_id, occurrence''', (HISTORY_LIMIT,)).fetchall()
        if retired:
            self.db.executemany('INSERT OR IGNORE INTO retired_runs SELECT id, ? FROM alarms WHERE id=?',
                                ((occurrence, alarm_id) for alarm_id, occurrence in retired))

    def _write_run(self, record, **values):
        record = {**record, **values, 'version': record.get('version', 0) + 1}
        self.db.execute('UPDATE runs SET data=? WHERE id=?', (json.dumps(record), record['id']))
        if record['status'] not in UNFINISHED:
            if record.get('handle'):
                self._forget_handle(record['handle'])
            elif record['status'] == 'failed':
                # A lost acknowledgement can leave only the runtime half of
                # the handle. No recovery is attempted after a terminal result.
                self._forget_handle(record['id'])
                self._forget_handle('chime:' + record['id'])
            self._trim_runs()
        return record

    def update_run(self, run_id, *, expected=None, require_current=False, expected_revision=None, **values):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            record = self.run(run_id)
            if expected is not None and (not record or record['status'] != expected['status']
                                         or record.get('version') != expected.get('version')):
                return None
            if record is None: raise AlarmError('No such alarm occurrence', 701)
            if expected_revision is not None:
                self.check_revision(record['alarm_id'], expected_revision)
            if require_current and not self._matches(record['snapshot'], manual=record.get('manual')):
                self._write_run(record, status='cancelled')
                return None
            return self._write_run(record, **values)

    def transition(self, run, **values):
        """Only the observer of this exact state can advance the occurrence."""
        return self.update_run(run['id'], expected=run, **values)

    def cancel_pending(self, run_id):
        # Dispatch can advance through several versions during a transport
        # request. Cancel any pending phase, or return the acknowledged owner.
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            run = self.run(run_id)
            if run and run['status'] in PENDING:
                return self._write_run(run, status='cancelled')
            return run

    def _forget_handle(self, handle):
        self.db.execute('DELETE FROM meta WHERE key=?', ('runtime-handle:' + handle,))

    def remember_handle(self, handle, record, *, capture=False):
        """Commit a new owner and its generation together. Captures only observe."""
        key = 'playback-generation:' + record['room']
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if self.get_meta(key, 0) != record['counter']: return False
            if not capture:
                record = {**record, 'counter': record['counter'] + 1}
                self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(record['counter'])))
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('runtime-handle:' + handle, json.dumps(record)))
            return True

    def refresh_handle(self, handle, record):
        with self.lock, self.db:
            # A slow Radio reconnect must not recreate a retired handle.
            cursor = self.db.execute("UPDATE meta SET value=? WHERE key=? AND json_extract(value, '$.counter')=?",
                                     (json.dumps(record), 'runtime-handle:' + handle, record['counter']))
            return bool(cursor.rowcount)

    def forget_handle(self, handle):
        with self.lock, self.db:
            self._forget_handle(handle)

    def retire_orphan_handles(self):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            keep = {r['handle'] for r in self.sleep_records() if r.get('expires') and r.get('handle')}
            for run in self.runs(UNFINISHED):
                if run.get('handle'): keep.add(run['handle'])
                # An interrupted dispatch may only have written the runtime half.
                keep.update((run['id'], 'chime:' + run['id']))
            keys = self.db.execute("SELECT key FROM meta WHERE key GLOB 'runtime-handle:*'").fetchall()
            self.db.executemany('DELETE FROM meta WHERE key=?',
                                ((key,) for key, in keys if key.removeprefix('runtime-handle:') not in keep))

    def sleep_records(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute('SELECT data FROM sleep')]

    def sleep(self, room):
        with self.lock:
            row = self.db.execute('SELECT data FROM sleep WHERE room=?', (room,)).fetchone()
            return json.loads(row[0]) if row else {}

    def save_sleep(self, room, record, *, expiring=None):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            previous = self.sleep(room)
            if expiring is not None:
                if previous.get('generation') != expiring['generation'] or previous.get('expires') is None:
                    return False
                # The successful claimant retains the handle until stop returns.
            elif previous.get('handle') and previous['handle'] != record.get('handle'):
                self._forget_handle(previous['handle'])
            record = {**record, 'generation': int(previous.get('generation', 0)) + 1}
            self.db.execute('INSERT OR REPLACE INTO sleep VALUES (?,?)', (room, json.dumps(record)))
            return True

    def queue_command(self, record):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing = self.command(record['id'])
            if existing:
                if any(existing.get(k) != record.get(k) for k in (
                        'action', 'room', 'alarm_id', 'run_id', 'seconds', 'expected_revision')):
                    raise AlarmError('Request ID is already used for another command', 409)
                return existing
            if self.db.execute('SELECT 1 FROM retired_commands WHERE id=?', (record['id'],)).fetchone():
                raise AlarmError('Request ID has already been processed', 409)
            self.check_revision(record['alarm_id'], record['expected_revision'])
            self.db.execute('INSERT INTO commands VALUES (?,?,?)',
                            (record['id'], 'pending', json.dumps(record)))
            return record

    def command(self, command_id):
        with self.lock:
            row = self.db.execute('SELECT data FROM commands WHERE id=?', (command_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def commands(self, state=None, *, limit=None):
        query, params = 'SELECT data FROM commands', []
        if state is not None:
            query += ' WHERE state=?'
            params.append(state)
        query += ' ORDER BY rowid'
        if limit is not None:
            query += ' DESC LIMIT ?'
            params.append(limit)
        with self.lock:
            records = [json.loads(row[0]) for row in self.db.execute(query, params)]
        return records if limit is None else records[::-1]

    def _trim_commands(self):
        retired = self.db.execute("""
            DELETE FROM commands WHERE rowid IN (
                SELECT rowid FROM commands WHERE state NOT IN ('pending','processing')
                ORDER BY rowid DESC LIMIT -1 OFFSET ?
            ) RETURNING id""", (HISTORY_LIMIT,)).fetchall()
        if retired:
            self.db.executemany('INSERT OR IGNORE INTO retired_commands VALUES (?)', retired)

    def update_command(self, command_id, **values):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            record = self.command(command_id)
            if record is None: raise AlarmError('No such alarm command', 701)
            record.update(values)
            self.db.execute('UPDATE commands SET state=?,data=? WHERE id=?',
                            (record['state'], json.dumps(record), command_id))
            if record['state'] not in ('pending', 'processing'): self._trim_commands()
            return record

    def claim_command(self, command_id):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            record = self.command(command_id)
            if record is None or record['state'] != 'pending': return None
            record['state'] = 'processing'
            self.db.execute('UPDATE commands SET state=?,data=? WHERE id=?',
                            ('processing', json.dumps(record), command_id))
            return record

    def close(self):
        with self.lock: self.db.close()


def next_occurrence(alarm, after, *, inclusive=False):
    """UTC timestamp of the next valid wall time; spring gaps skip, fall repeats once."""
    zone = _zone(alarm['timezone'])
    current = datetime.fromtimestamp(after, UTC)
    start = current.astimezone(zone).date()
    clock = wall_time.fromisoformat(alarm['time'])
    days = recurrence_days(alarm['recurrence'])
    once = date.fromisoformat(alarm['once_date']) if alarm.get('once_date') else None
    if once is not None and once < start: return None
    candidates = (once,) if once is not None else (start + timedelta(days=n) for n in range(370))
    for day in candidates:
        if day.weekday() not in days: continue
        local = datetime.combine(day, clock).replace(tzinfo=zone, fold=0)
        candidate = local.astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None): continue
        stamp = candidate.timestamp()
        if stamp > after or (inclusive and stamp == after): return stamp
        if once is not None and day >= once: return None
    return None


class AlarmScheduler:
    def __init__(self, service, interval=1.0):
        self.service, self.interval = service, interval
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.stopping.clear()
        def run():
            while not self.stopping.is_set():
                try: self.service.tick()
                except Exception as error: self.service.log({'event': 'alarm-scheduler-error', 'error': type(error).__name__})
                self.stopping.wait(self.interval)
        self.thread = threading.Thread(target=run, name='bridge-alarms', daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(15)
            if self.thread.is_alive(): raise AlarmError('Alarm executor has not completed shutdown')


class _ElapsedTimers:
    """Use elapsed time while running and bounded wall time across restarts.

    The public timestamp is also the restart estimate. An earlier system clock
    on restart can add at most the original delay. Anchor that estimate once,
    so subsequent clock changes cannot extend or shorten a recovered timer.
    """
    def __init__(self, wall, monotonic):
        self.wall, self.monotonic = wall, monotonic
        self.epoch = uuid.uuid4().hex
        self.restored = {}

    def after(self, field, seconds, *, now=None):
        wall = self.wall() if now is None else now
        return {field: wall + seconds,
                field + '_elapsed': [self.epoch, self.monotonic() + seconds, seconds]}

    def remaining(self, record, field, *, now=None, maximum=7 * 86400):
        # Explicit tick(now=...) is the existing simulated-time interface.
        if now is not None: return record[field] - now
        epoch, target, delay = record.get(field + '_elapsed', (None, None, maximum))
        if epoch != self.epoch:
            # A timer may also have been set through another connection after
            # startup. Anchor each new generation when we first observe it.
            key = (record.get('id', record.get('room')), field)
            token = (epoch, target, record.get('generation'))
            previous, deadline = self.restored.get(key, (None, None))
            if previous != token:
                deadline = self.monotonic() + min(delay, record[field] - self.wall())
                self.restored[key] = (token, deadline)
            target = deadline
        return target - self.monotonic()


class AlarmService:
    def __init__(self, path, *, providers=None, executor=None, timezone='UTC', clock=time.time,
                 on_change=None, log=print, room_resolver=None, native_room=None,
                 missed_grace=300, retry_delay=5, max_attempts=2, handle_sleep=False,
                 native_delegate=None, timezone_from_index=None, autostart=False,
                 bridge_sleep=None, topology_identity=None, group_id_resolver=None, monotonic=None):
        self.store = path if isinstance(path, AlarmStore) else AlarmStore(path)
        self.providers = providers if providers is not None else AlarmProviderRegistry()
        self.executor, self.system_clock = executor, clock
        self.clock = lambda: self.system_clock() + float(self.store.get_meta('clock_offset', 0))
        # An injected simulation clock traditionally drives both timelines.
        if monotonic is None:
            monotonic = time.monotonic if clock is time.time else getattr(clock, 'monotonic', clock)
        self._timers = _ElapsedTimers(self.clock, monotonic)
        self.on_change, self.log = on_change, log
        self.room_resolver, self.native_room = room_resolver or str, native_room or str
        self.group_id_resolver = group_id_resolver or (lambda room: self.native_room(room) + ':1')
        self.missed_grace, self.retry_delay, self.max_attempts = missed_grace, retry_delay, max_attempts
        self.handle_sleep, self.native_delegate = handle_sleep, native_delegate
        self.bridge_sleep = bridge_sleep or (lambda room: True)
        self.topology_identity = topology_identity or (lambda room: (self.native_room(room), 1))
        self.timezone_from_index = timezone_from_index
        self._tick_lock = threading.Lock()
        self._edit_lock = threading.RLock()
        self._sleep_lock = threading.RLock()
        self._closed = False
        self.store.set_meta('timezone', self.store.get_meta('timezone', str(_zone(timezone))))
        cursor = self.store.get_meta('scheduler_cursor')
        self._scheduler_cursor = self.clock() if cursor is None else float(cursor)
        self._cursor_persisted_at = self._scheduler_cursor
        if cursor is None: self.store.set_meta('scheduler_cursor', self._scheduler_cursor)
        self.scheduler = AlarmScheduler(self)
        if self.executor is not None: self._recover()
        if autostart: self.start()

    @property
    def timezone(self): return self.store.get_meta('timezone', 'UTC')

    def _notify(self, event='alarms-changed', **values):
        message = {'event': event, 'version': self.store.version, **values}
        self.log(message)
        if self.on_change:
            try: self.on_change(message)
            except Exception as error:
                self.log({'event': 'alarm-notification-error', 'error': type(error).__name__})

    def _validate(self, values, old=None):
        if not isinstance(values, dict): raise AlarmError('Expected an alarm object', 402)
        old = old or {}
        data = {**old, **values}
        reference = AlarmMediaRef.parse(data.get('media_ref'))
        # Editing an already unavailable source remains possible (e.g. disable it).
        unchanged = old.get('media_ref') == reference.as_dict()
        if reference.provider == 'chime' and reference.content_id == 'default': title = 'Sonos Chime'
        elif unchanged:
            title = old['title']
        else: title = self.providers.describe(reference)['title']
        raw_time = str(data.get('time', '07:00:00'))
        if re.fullmatch(r'\d\d:\d\d', raw_time): raw_time += ':00'
        if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d:[0-5]\d', raw_time):
            raise AlarmError('Expected a local HH:MM:SS alarm time', 402)
        zone = str(_zone(data.get('timezone', self.timezone)))
        recurrence = data.get('recurrence', 'DAILY'); recurrence_days(recurrence)
        room = data.get('room')
        if not isinstance(room, str) or not room or len(room) > 256 or any(ord(c) < 32 for c in room):
            raise AlarmError('Choose an alarm room', 402)
        # A provider may be available on only a subset of speakers. Keep
        # disabling an existing alarm possible when a player goes offline.
        provider = self.providers.providers.get(reference.provider)
        check_room = getattr(provider, 'validate_room', None)
        if callable(check_room) and (not unchanged or old.get('room') != room
                                     or _boolean(data.get('enabled', True))):
            check_room(reference, room)
        owner = data.get('execution_owner', 'bridge')
        if owner not in ('bridge', 'native', 'blocked'): raise AlarmError('Unknown alarm execution owner', 402)
        play_mode = data.get('play_mode', 'NORMAL')
        if play_mode not in ('NORMAL', 'REPEAT_ALL', 'SHUFFLE_NOREPEAT', 'SHUFFLE', 'REPEAT_ONE', 'SHUFFLE_REPEAT_ONE'):
            raise AlarmError('Unsupported alarm play mode', 402)
        now = self.clock()
        record = {'id': old.get('id'), 'revision': old.get('revision', 0),
                  'created_at': old.get('created_at', now), 'updated_at': now,
                  # The next inclusive scheduler scan must not backdate a new
                  # revision to an occurrence already due during the edit.
                  'owner_since': math.nextafter(now, math.inf) if old else now,
                  'enabled': _boolean(data.get('enabled', True)), 'time': raw_time,
                  'timezone': zone, 'recurrence': recurrence,
                  'room': room, 'include_linked': _boolean(data.get('include_linked', False)),
                  'volume': _integer(data.get('volume', 20), 0, 100, 'alarm volume'),
                  'duration': _duration(data.get('duration')), 'media_ref': reference.as_dict(),
                  'title': title, 'play_mode': play_mode, 'execution_owner': owner,
                  'native_id': old.get('native_id'), 'handoff': old.get('handoff')}
        if recurrence == 'ONCE':
            once_date = data.get('once_date')
            explicit = old.get('once_date_explicit')
            if explicit is None and old.get('once_date'):
                # Legacy rows stored both kinds of date without a marker.
                # Preserve a chosen date that differs from the automatic one.
                initial = next_occurrence({**old, 'once_date': None}, old['created_at'], inclusive=True)
                explicit = old['once_date'] != datetime.fromtimestamp(initial, _zone(old['timezone'])).date().isoformat()
            if once_date != old.get('once_date') or (
                    'once_date' in values and values.get('once_date_explicit') is not False):
                explicit = once_date is not None
            rescheduled = any(old.get(k) != record[k] for k in ('recurrence', 'time', 'timezone'))
            rearmed = record['enabled'] and (not old.get('enabled') or (
                'enabled' in values and old.get('once_date') and next_occurrence(old, now) is None))
            if once_date is None or (not explicit and (rescheduled or rearmed)):
                probe = {**record, 'recurrence': 'DAILY'}
                candidate = next_occurrence(probe, now, inclusive=not old)
                once_date = datetime.fromtimestamp(candidate, _zone(zone)).date().isoformat()
                explicit = False
            try: date.fromisoformat(once_date)
            except (ValueError, TypeError): raise AlarmError('Invalid one-time alarm date', 402) from None
            record.update(once_date=once_date, once_date_explicit=bool(explicit))
        return record

    def save(self, values, *, expected_revision=None):
        with self._edit_lock:
            alarm_id = values.get('id') if isinstance(values, dict) else None
            if alarm_id is not None and expected_revision is None and 'revision' in values:
                expected_revision = values['revision']
            if expected_revision is not None:
                expected_revision = _integer(expected_revision, 1, 2**63-1, 'alarm revision')
            old = self.store.check_revision(_integer(alarm_id, 1, 2**31-1, 'alarm ID'),
                                            expected_revision) if alarm_id is not None else None
            record = self._validate(values, old)
            desired_owner = record['execution_owner']
            old_owner = old['execution_owner'] if old else 'bridge'
            needs_native = desired_owner == 'native' or old_owner == 'native' or bool(old and old.get('handoff'))
            if needs_native:
                record['handoff'] = {'old_native_id': old.get('native_id') if old else None,
                                     'desired_owner': desired_owner, 'desired_enabled': record['enabled'],
                                     'new_native_id': None, 'phase': 'disable-old'}
                record['execution_owner'], record['enabled'] = 'blocked', False
            saved = self.store.save(record, expected_revision)
            if needs_native:
                saved = self._reconcile_native(saved)
            self._notify(alarm_id=saved['id'])
            return saved

    def list(self):
        now, records = self.clock(), []
        active = {r['alarm_id']: r for r in self.store.runs(('playing', 'snoozed', 'uncertain'))
                  if r.get('handle')}
        for record, latest in self.store.records_with_latest():
            upcoming = next_occurrence(record, now)
            record['next_occurrence'] = upcoming if record['enabled'] else None
            record['completed'] = record['recurrence'] == 'ONCE' and upcoming is None
            record['last_run'] = self._public_run(latest) if latest else None
            current = active.get(record['id'])
            record['active_run'] = self._public_run(current) if current else None
            record['run_id'] = current['id'] if current else None
            records.append(record)
        return records

    @staticmethod
    def _public_run(run):
        result = {key: run.get(key) for key in ('id', 'alarm_id', 'alarm_revision', 'occurrence',
                                               'status', 'deadline', 'resume_at', 'error', 'fallback', 'attempts')}
        return {**result, 'run_id': run['id'], 'room': run['context']['room']}

    def delete(self, alarm_id, *, expected_revision=None):
        alarm_id = _integer(alarm_id, 1, 2**31-1, 'alarm ID')
        if expected_revision is not None:
            expected_revision = _integer(expected_revision, 1, 2**63-1, 'alarm revision')
        with self._edit_lock:
            record = self.store.check_revision(alarm_id, expected_revision)
            native_ids = {record.get('native_id')}
            if record.get('handoff'):
                native_ids.update((record['handoff'].get('old_native_id'), record['handoff'].get('new_native_id')))
            for native_id in native_ids - {None}:
                self._disable_native(native_id)
                if self.native_delegate.remove(native_id) is not True:
                    raise AlarmError('Native alarm deletion could not be confirmed')
            stopping = self.store.delete(alarm_id, expected_revision=record['revision'])
            if self.executor:
                for run in stopping: self._reconcile(run)
            self._notify(alarm_id=alarm_id)

    def sources(self): return self.providers.sources()

    def snapshot(self):
        """Safe for a separate web process; constructing/reading starts no scheduler."""
        return {'alarms': self.list(), 'sources': self.sources(), 'timezone': self.timezone,
                'version': self.store.version,
                'runs': [self._public_run(r) for r in self.store.runs(limit=100)],
                'commands': self.store.commands(limit=100),
                'scheduler': {'last_tick': self._scheduler_cursor if self.executor is not None else self.store.get_meta('scheduler_cursor')}}

    @staticmethod
    def _control_statuses(action):
        if action == 'snooze': return ('playing',)
        if action == 'cancel_snooze': return ('snoozed',)
        return ('playing', 'uncertain', 'snoozed')

    def _command_run(self, action, room, alarm_id, run_id):
        statuses = self._control_statuses(action)
        if run_id is not None:
            run = self.store.run(run_id)
        else:
            # Legacy callers specify a room only. Bind it to a run *now*, never
            # let the player pick a different alarm when it drains the queue.
            candidates = self.active(room) if room else self.store.runs(statuses, alarm_id=alarm_id)
            run = next((r for r in reversed(candidates) if r['status'] in statuses
                        and (alarm_id is None or r['alarm_id'] == alarm_id)), None)
        if (not run or run['status'] not in statuses or not run.get('handle')
                or (alarm_id is not None and run['alarm_id'] != alarm_id)
                or (room is not None and self.room_resolver(run['context']['room']) != self.room_resolver(room))):
            raise AlarmError('Alarm occurrence changed; reload before continuing', 409)
        return run

    def command(self, action, *, room=None, alarm_id=None, run_id=None, seconds=540, request_id=None,
                expected_revision=None):
        """Persist the reviewed definition and occurrence with the request."""
        if action not in ('stop', 'snooze', 'run', 'test', 'cancel_snooze'):
            raise AlarmError('Unknown alarm command', 402)
        command_id = request_id or str(uuid.uuid4())
        if not isinstance(command_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', command_id):
            raise AlarmError('Invalid alarm request ID', 402)
        if alarm_id is not None: alarm_id = _integer(alarm_id, 1, 2**31-1, 'alarm ID')
        if expected_revision is not None:
            expected_revision = _integer(expected_revision, 1, 2**63-1, 'alarm revision')
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise AlarmError('Invalid alarm run ID', 402)
        if room is not None and (not isinstance(room, str) or not room):
            raise AlarmError('Choose an alarm room', 402)
        seconds = _integer(seconds, 1, 86400, 'snooze duration')
        existing = self.store.command(command_id)
        if existing:
            requested = dict(action=action, room=room, alarm_id=alarm_id, run_id=run_id,
                             seconds=seconds, expected_revision=expected_revision)
            if any(value is not None and existing.get(key) != value for key, value in requested.items()):
                raise AlarmError('Request ID is already used for another command', 409)
            return existing
        if action in ('run', 'test'):
            if alarm_id is None: raise AlarmError('Choose an alarm', 402)
        else:
            if not run_id and (expected_revision is not None or not room and not alarm_id):
                raise AlarmError('Choose the displayed alarm occurrence', 402)
            run = self._command_run(action, room, alarm_id, run_id)
            alarm_id, run_id, room = run['alarm_id'], run['id'], run['context']['room']
        alarm = self.store.check_revision(alarm_id, expected_revision)
        if action in ('run', 'test') and room and self.room_resolver(alarm['room']) != self.room_resolver(room):
            raise AlarmError('Alarm room changed; reload before continuing', 409)
        return self.store.queue_command({
            'id': command_id, 'action': action, 'room': room, 'alarm_id': alarm_id,
            'expected_revision': alarm['revision'], 'run_id': run_id, 'seconds': seconds,
            'created_at': self.clock(), 'state': 'pending'})

    def _commands(self, now=None):
        for pending in self.store.commands('pending'):
            command = self.store.claim_command(pending['id'])
            if command is None: continue
            try:
                instant = self.clock() if now is None else now
                if abs(instant - command['created_at']) > self.missed_grace:
                    raise AlarmError('Alarm command expired while bridge was unavailable')
                revision = command.get('expected_revision')
                if revision is None or command.get('alarm_id') is None:
                    raise AlarmError('Unversioned alarm command; reload before continuing', 409)
                if command['action'] in ('run', 'test'):
                    result = self.run_now(command['alarm_id'], occurrence=command['created_at'],
                                          expected_revision=revision)
                    if result['status'] in ('cancelled', 'cancelling'):
                        raise AlarmError('Alarm command cancelled during playback preparation', 409)
                else:
                    if not command.get('run_id'): raise AlarmError('Missing alarm occurrence', 409)
                    self.store.check_revision(command['alarm_id'], revision)
                    run = self._command_run(command['action'], command['room'], command['alarm_id'], command['run_id'])
                    if command['action'] == 'snooze':
                        result = self._snooze_run(run, command['seconds'], expected_revision=revision)
                    else:
                        result = bool(self._stop_run(run, expected_revision=revision))
                        if not result: raise AlarmError('Alarm occurrence is no longer owned', 409)
                self.store.update_command(command['id'], state='complete', result=result, completed_at=self.clock())
            except Exception as error:
                self.store.update_command(command['id'], state='failed',
                    error=str(error) if isinstance(error, AlarmError) else type(error).__name__,
                    completed_at=self.clock())

    def references(self, provider, content_id):
        return [r for r in self.store.records() if r['media_ref']['provider'] == provider
                and r['media_ref']['content_id'] == content_id]

    def _context(self, run):
        return {**run['context'], 'alarm_revision': run['alarm_revision'],
                'room': self.room_resolver(run['context']['room'])}

    def _changed(self, run):
        if run: self._notify('alarm-run-changed', run_id=run['id'])
        return run

    def _started(self, run, context):
        self.store.increment('alarm_run_sequence')
        self.store.set_meta('last_alarm_room', context['room'])
        # A shorter chime may have already ended by the time the retry is
        # due. Retire competing attempts as soon as a winner is acknowledged.
        for other in self.store.runs(('retry',)):
            if (not other.get('manual') and other['occurrence'] == run['occurrence']
                    and self._same_target(other, run)):
                self._supersede_duplicate(other)
        self._changed(run)

    def _uncertain(self, run, message, now=None):
        status = 'cancelling' if run['status'] in ('stopping', 'cancelling') else 'uncertain'
        if run.get('recover_until') is not None and status == run['status']: return
        timing = {} if run.get('recover_until') is not None else self._timers.after(
            'recover_until', RECOVERY_SECONDS, now=now)
        changed = self.store.transition(run, status=status, error=message, **timing)
        if run['status'] != status: self._changed(changed)

    def _recover(self):
        # A process may have died between dispatch and acknowledgement. Only a
        # confirmed owner may be promoted. Never issue another play on restart.
        for timer in self.store.sleep_records():
            if timer.get('expires') is not None: self._timers.remaining(timer, 'expires')
        for run in self.store.runs(UNFINISHED):
            for field, limit in (('deadline', run['context']['duration']), ('retry_at', self.retry_delay),
                                 ('resume_at', 86400), ('grace_until', self.missed_grace),
                                 ('recover_until', RECOVERY_SECONDS)):
                if run.get(field) is not None: self._timers.remaining(run, field, maximum=limit)
            if run['status'] not in ('snoozed', 'retry'):
                self._reconcile(run, restarting=True)
        self.store.retire_orphan_handles()
        for command in self.store.commands('processing'):
            self.store.update_command(command['id'], state='uncertain',
                                      error='Restart interrupted command; inspect playback before retrying')

    def _reconcile(self, run, *, now=None, restarting=False):
        if (run.get('recover_until') is not None and
                self._timers.remaining(run, 'recover_until', now=now) <= 0):
            self._changed(self.store.transition(run, status='failed',
                error='Playback ownership could not be confirmed before recovery expired'))
            return
        try:
            context = self._context(run)
        except AlarmError as error:
            if restarting: self._uncertain(run, 'Playback ownership could not be reconciled', now)
            else: self._changed(self.store.transition(run, status='failed', error=str(error)))
            return
        try:
            handle = run.get('handle')
            owned = self.executor.owns(context, handle) if handle else None
            if not handle or (restarting and owned is not True):
                recovered = self.executor.recover(context)
                if recovered:
                    handle, owned = recovered, self.executor.owns(context, recovered)
            if owned is False and (not restarting or run['status'] in ('stopping', 'cancelling')):
                status = 'cancelled' if run.get('stop_target') == 'cancelled' else 'superseded'
                self._changed(self.store.transition(run, status=status))
                return
            if owned is not True:
                self._uncertain(run, 'Playback ownership could not be reconciled', now)
                return
            if run['status'] in ('stopping', 'cancelling'):
                self._stop_run(run, run.get('stop_target', 'cancelled'))
                return
            if run['status'] != 'playing':
                # The handle may already have been persisted when the speaker
                # temporarily disappeared. Retain its original duration budget.
                started = run.get('started_at', run.get('dispatch_at', run['created_at']))
                timing = {}
                if run.get('deadline') is None and context['duration']:
                    remaining = started + context['duration'] - self.clock()
                    timing = self._timers.after('deadline', min(remaining, context['duration']))
                first_ack = 'started_at' not in run
                run = self.store.transition(run, status='playing', handle=handle, started_at=started,
                                            error=None, recover_until=None, **timing)
                if not run: return
                if first_ack: self._started(run, context)
                else: self._changed(run)
            if (run.get('deadline') is not None and not restarting and
                    self._timers.remaining(run, 'deadline', now=now, maximum=context['duration']) <= 0):
                self._stop_run(run, 'expired')
        except Exception as error:
            self._uncertain(run, 'Playback ownership could not be reconciled', now)
            self.log({'event': 'alarm-reconciliation-error', 'run_id': run['id'], 'error': type(error).__name__})

    def _disable_native(self, native_id):
        delegate = self.native_delegate
        if delegate is None: raise AlarmError('Native alarm delegate is unavailable; ownership is blocked')
        delegate.set_enabled(native_id, False)
        state = delegate.inspect(native_id)
        if not isinstance(state, dict) or state.get('enabled') is not False:
            raise AlarmError('Old native alarm disablement was not confirmed; new owner remains blocked')

    def _reconcile_native(self, record):
        handoff = record.get('handoff')
        if not handoff: return record
        delegate = self.native_delegate
        if delegate is None: raise AlarmError('Native execution is unavailable; alarm is blocked')
        try:
            self.store.check_revision(record['id'], record['revision'])
            if handoff['phase'] == 'disable-old':
                if handoff.get('old_native_id'): self._disable_native(handoff['old_native_id'])
                handoff['phase'] = 'install' if handoff['desired_owner'] == 'native' else 'finish'
                record = self.store.save({**record, 'handoff': handoff})
            if handoff['phase'] == 'install':
                reference = AlarmMediaRef.parse(record['media_ref'])
                provider = self.providers.provider(reference)
                reader = getattr(provider, 'native_program', None)
                program = reader(reference, record) if reader else None
                if not isinstance(program, NativeAlarmProgram) or not program.stable or not program.renderer_reachable:
                    raise AlarmError('Native alarms need a verified stable renderer-reachable source')
                if delegate.supports(record, program) is not True:
                    raise AlarmError('Native renderer does not support this alarm program')
                self.store.check_revision(record['id'], record['revision'])
                # The run ID is an idempotency key for install: delegates must
                # recover the same managed native ID after an interrupted call.
                native_id = delegate.install(record, program, enabled=False,
                                             idempotency_key='bridge-alarm:%d' % record['id'])
                if not isinstance(native_id, (str, int)) or str(native_id) == '':
                    raise AlarmError('Native delegate returned no managed alarm ID')
                handoff['new_native_id'], handoff['phase'] = str(native_id), 'enable'
                record = self.store.save({**record, 'handoff': handoff})
            if handoff['phase'] == 'enable':
                self.store.check_revision(record['id'], record['revision'])
                delegate.set_enabled(handoff['new_native_id'], handoff['desired_enabled'])
                state = delegate.inspect(handoff['new_native_id'])
                if not isinstance(state, dict) or state.get('enabled') is not handoff['desired_enabled']:
                    raise AlarmError('Native alarm enablement was not confirmed')
                handoff['phase'] = 'finish'
                record = self.store.save({**record, 'handoff': handoff})
            if handoff['phase'] == 'finish':
                record = self.store.save({**record, 'execution_owner': handoff['desired_owner'],
                    'enabled': handoff['desired_enabled'],
                    'owner_since': self.clock() + 0.000001,
                    'native_id': handoff.get('new_native_id') if handoff['desired_owner'] == 'native' else None,
                    'handoff': None})
            return record
        except Exception:
            self._notify('alarm-ownership-blocked', alarm_id=record['id'])
            raise

    def _same_target(self, run, other):
        try:
            room = self.room_resolver(run['context']['room'])
            target = self.room_resolver(other['context']['room'])
            # A standalone occurrence leaves its group before playing.
            if room == target or not run['context']['include_linked']: return room == target
            group = getattr(self.executor, 'live_group', None) or self.group_id_resolver
            return group(room) == group(target)
        except AlarmError:
            return False  # Dispatch reconciles an unavailable speaker.

    def _supersede_duplicate(self, run):
        self.store.transition(run, status='superseded', error='Another alarm is already ringing in this room')

    def _execute(self, run, now=None, *, age=None):
        if self.executor is None:
            self.store.transition(run, status='failed', error='No alarm playback executor is configured')
            return
        if run['status'] not in ('claimed', 'retry'): return
        # An explicit tick time is a simulation starting point. Account for
        # elapsed lookup/renderer time there just as on the live clock.
        baseline = self._timers.monotonic()
        def sample():
            return None if now is None else now + (self._timers.monotonic() - baseline)
        instant = self.clock() if now is None else now
        if not run.get('manual') and not run.get('parent_id'):
            for other in self.store.runs(('playing',)):
                if ((other['occurrence'] == run['occurrence'] or
                        instant - 60 <= other.get('started_at', other['created_at']) <= instant)
                        and self._same_target(run, other)):
                    self._supersede_duplicate(run)
                    return
        grace = {}
        if 'grace_until' not in run:
            if age is None: age = instant - run['occurrence']
            remaining = self.missed_grace - max(0, age)
            grace = self._timers.after('grace_until', remaining, now=instant)
        else:
            remaining = self._timers.remaining(run, 'grace_until', now=sample())
        if remaining < 0:
            self.store.transition(run, status='missed', error='Alarm retry expired while bridge was unavailable')
            return
        run = self.store.transition(run, require_current=True, status='preparing',
                                    attempts=run['attempts'] + 1, **grace)
        if not run: return
        try: context = self._context(run)
        except AlarmError as error:
            self.store.transition(run, status='failed', error=str(error))
            return
        fallback, request = False, None
        try:
            reference = AlarmMediaRef.parse(context['media_ref'])
            if reference.provider == 'chime': fallback = True
            else: request = self.providers.resolve(reference, context)
        except Exception as error:
            remaining = self._timers.remaining(run, 'grace_until', now=sample())
            if run['attempts'] < self.max_attempts and remaining >= self.retry_delay:
                self.store.transition(run, require_current=True, status='retry',
                    error='Source resolution failed: ' + type(error).__name__,
                    **self._timers.after('retry_at', self.retry_delay, now=sample()))
                return
            fallback = True

        context = _DispatchContext(context, lambda: self._timers.remaining(run, 'grace_until', now=sample()))
        while True:
            # Resolution and every previous attempt may have performed I/O.
            # Commit the intent before dispatch, without holding SQLite across
            # a provider or renderer call. A cancelled attempt cannot retry.
            if context.remaining() < 0:
                self.store.transition(run, status='missed', error='Source lookup exceeded alarm grace period')
                return
            run = self.store.transition(run, require_current=True, fallback=fallback,
                                        dispatch_at=self.clock() if now is None else sample())
            if not run: return
            try:
                handle = self.executor.fallback(context) if fallback else self.executor.execute(request, context)
                handle = CallbackAlarmExecutor.handle(handle)
                break
            except _GraceExpired:
                self.store.transition(run, status='missed', error='Source lookup exceeded alarm grace period')
                return
            except AlarmError as error:
                if fallback:
                    self.store.transition(run, status='failed', error='Fallback failed: ' + type(error).__name__)
                    return
                fallback = True
            except Exception:
                # An unknown acknowledgement must never trigger another play.
                self._uncertain(run, ('Fallback' if fallback else 'Playback') + ' acknowledgement is uncertain', sample())
                return

        started = self.clock() if now is None else sample()
        timing = self._timers.after('deadline', context['duration'], now=started) if context['duration'] else {}
        playing = self.store.transition(run, require_current=True, status='playing', handle=handle,
                                        started_at=started, error=None, **timing)
        if playing:
            self._started(playing, context)
        else:
            # A single play_media write may acknowledge after an edit or
            # transport cancellation. Persist only its cleanup intent so an
            # uncertain Stop is recoverable and never authorizes a replay.
            current = self.store.run(run['id'])
            if current and current['status'] in ('cancelled', 'stopped'):
                cleanup = self.store.transition(current, status='cancelling',
                                                stop_target=current['status'], handle=handle)
                if cleanup:
                    self._reconcile(cleanup)
                    return
            # If the journal retained an owner, it is responsible for cleanup.
            current = self.store.run(run['id'])
            if current and current['status'] in UNFINISHED: return
            try:
                if self.executor.owns(context, handle) is True:
                    self.executor.stop(context, handle)
            finally:
                self.store.forget_handle(handle)

    def _stop_run(self, run, status='stopped', *, expected_revision=None, snooze_seconds=None):
        if run['status'] in ('playing', 'uncertain', 'cancelling', 'stopping'):
            if not self.executor or not run.get('handle'): return False
            try:
                context = self._context(run)
                owned = self.executor.owns(context, run['handle'])
            except Exception:
                owned = None
            if owned is not True:
                if owned is False:
                    changed = self.store.transition(run, expected_revision=expected_revision, status='superseded')
                    self._changed(changed)
                    return False
                self._uncertain(run, 'Cannot confirm alarm playback ownership')
                return False
            run = self.store.transition(run, expected_revision=expected_revision, status='stopping',
                                        stop_target=status)
            if run is None: return False
            try: stopped = self.executor.stop(context, run['handle'])
            except Exception:
                self._uncertain(run, 'Stop acknowledgement is uncertain')
                raise
            if stopped is False:
                self._changed(self.store.transition(run, status='superseded'))
                return False
        elif run['status'] not in PENDING + ('snoozed',):
            return False
        if snooze_seconds is not None:
            result = self.store.transition(run, require_current=True, status='snoozed', deadline=None,
                                            **self._timers.after('resume_at', snooze_seconds))
        else:
            result = self.store.transition(run, expected_revision=expected_revision if run['status'] != 'stopping' else None,
                                           status=status, ended_at=self.clock(), resume_at=None)
        if result is None and run['status'] == 'stopping':
            # A simultaneous deletion may have asked for the same stop. Its
            # acknowledgement satisfies both, without sending another Stop.
            current = self.store.run(run['id'])
            if current and current['status'] == 'cancelling' and current['handle'] == run['handle']:
                result = self.store.transition(current, status='cancelled', ended_at=self.clock())
        return self._changed(result)

    def active(self, room, *, controls=False):
        room = self.room_resolver(room)
        # A linked group's coordinator serves transport controls for every member.
        resolve = (getattr(self.executor, 'live_group', None) if controls else None) or self.group_id_resolver
        statuses = PENDING + ('playing', 'uncertain', 'snoozed') if controls else ACTIVE + ('snoozed',)
        runs = []
        for run in self.store.runs(statuses):
            try:
                target = self.room_resolver(run['context']['room'])
                if target != room:
                    if controls and run['status'] in PENDING and not run['context']['include_linked']: continue
                    if resolve(target) != resolve(room): continue
            except AlarmError: continue  # Another room can disappear before its next tick.
            runs.append(run)
        return runs

    def stop(self, room, run_id=None):
        runs = [r for r in self.active(room, controls=True) if run_id is None or r['id'] == run_id]
        stopped = False
        for run in runs:
            if self._stop_run(run): stopped = True
        return stopped

    def snooze(self, room, seconds=9 * 60):
        seconds = _integer(seconds, 1, 86400, 'snooze duration')
        runs = [r for r in self.active(room, controls=True) if r['status'] == 'playing']
        if not runs: raise AlarmError('No running alarm to snooze', 701)
        return self._snooze_run(runs[-1], seconds)

    def _snooze_run(self, run, seconds, *, expected_revision=None):
        if expected_revision is not None and expected_revision != run['alarm_revision']:
            raise AlarmError('Alarm changed; reload before snoozing', 409)
        result = self._stop_run(run, snooze_seconds=seconds, expected_revision=run['alarm_revision'])
        if not result:
            raise AlarmError('Alarm no longer owns this playback')
        return self._public_run(result)

    def set_sleep_timer(self, room, seconds):
        room = self.room_resolver(room)
        with self._sleep_lock:
            record = {'room': room, 'expires': None, 'handle': None}
            if seconds not in (None, ''):
                seconds = _integer(seconds, 1, 7 * 86400, 'sleep duration')
                if not self.executor: raise AlarmError('No sleep timer playback executor')
                context = {'room': room, 'purpose': 'sleep', 'generation': str(uuid.uuid4())}
                handle = self.executor.capture(context)
                record.update(handle=handle, context=context, **self._timers.after('expires', seconds))
            self.store.save_sleep(room, record)
        self._notify('sleep-timer-changed', room=room)
        return self.sleep_timer(room)

    def sleep_timer(self, room):
        room = self.room_resolver(room)
        record = self.store.sleep(room)
        expires = record.get('expires')
        remaining = '' if expires is None else hms(math.ceil(self._timers.remaining(record, 'expires')))
        return {'RemainingSleepTimerDuration': remaining,
                'CurrentSleepTimerGeneration': str(record.get('generation', 0))}

    def _expire_sleep(self, timer):
        room = timer['room']
        try: owned = self.executor.owns(timer['context'], timer['handle'])
        except Exception as error:
            owned = None
            self.log({'event': 'sleep-timer-ownership-error', 'room': room, 'error': type(error).__name__})
        with self._sleep_lock:
            if not self.store.save_sleep(room, {'room': room, 'expires': None, 'handle': None},
                                         expiring=timer):
                return
            generation = timer['generation'] + 1
            try:
                if owned is True and self.store.sleep(room)['generation'] == generation:
                    self.executor.stop({**timer['context'], 'expiry_generation': generation}, timer['handle'])
            except Exception as error:
                self.log({'event': 'sleep-timer-stop-error', 'room': room, 'error': type(error).__name__})
            finally:
                self.store.forget_handle(timer['handle'])
                self._notify('sleep-timer-changed', room=room)

    def tick(self, now=None):
        if not self._tick_lock.acquire(blocking=False): return
        try:
            as_of = None if now is None else float(now)
            now = self.clock() if as_of is None else as_of
            if self.executor is None:
                raise AlarmError('Only the player process with an executor may run the scheduler')
            changes = self.store.db.total_changes
            self._commands(as_of)
            previous = self._scheduler_cursor
            if now < previous: previous = now - 1   # wall-clock adjustment; journal still deduplicates
            floor = max(previous, now - self.missed_grace)
            for alarm in self.store.records():
                if alarm.get('handoff'):
                    try: self._reconcile_native(alarm)
                    except Exception: pass
                    continue
                if not alarm['enabled'] or alarm['execution_owner'] not in ('bridge', 'native'): continue
                occurrence = next_occurrence(alarm, max(floor, alarm['created_at'], alarm.get('owner_since', 0)), inclusive=True)
                while occurrence is not None and occurrence <= now:
                    run = self.store.claim(alarm, occurrence, now)
                    if run:
                        if alarm['execution_owner'] == 'native':
                            self.store.transition(run, status='delegated', native_id=alarm.get('native_id'))
                        else:
                            self._execute(run, as_of)
                    occurrence = next_occurrence(alarm, occurrence)
                # Record a missed occurrence without playing it hours/days late.
                if previous < floor:
                    missed = next_occurrence(alarm, max(previous, alarm['created_at'], alarm.get('owner_since', 0)),
                                             inclusive=True)
                    if missed is not None and missed < floor:
                        run = self.store.claim(alarm, missed, now)
                        if run: self.store.transition(run, status='missed', error='Missed while bridge was unavailable')
            for run in self.store.runs(('retry', 'snoozed', 'playing', 'uncertain', 'cancelling')):
                if run['status'] == 'retry':
                    if self._timers.remaining(run, 'retry_at', now=as_of, maximum=self.retry_delay) <= 0:
                        self._execute(run, as_of)
                elif run['status'] == 'snoozed':
                    remaining = self._timers.remaining(run, 'resume_at', now=as_of, maximum=86400)
                    if remaining > 0: continue
                    try: alarm = self.store.check_revision(run['alarm_id'], run['alarm_revision'])
                    except AlarmError:
                        self.store.transition(run, status='cancelled')
                        continue
                    if not alarm['enabled'] or alarm['execution_owner'] != 'bridge':
                        self.store.transition(run, status='cancelled')
                        continue
                    if -remaining > self.missed_grace:
                        self.store.transition(run, status='missed')
                        continue
                    child = self.store.claim(alarm, run['resume_at'], self.clock() if as_of is None else now,
                                             parent_id=run['id'])
                    if child: self._execute(child, as_of, age=-remaining)
                else:
                    self._reconcile(run, now=as_of)
            for timer in self.store.sleep_records():
                if timer.get('expires') is not None and self._timers.remaining(timer, 'expires', now=as_of) <= 0:
                    self._expire_sleep(timer)
            self._scheduler_cursor = now
            # Restart scanning is bounded by missed_grace; a cursor up to 60
            # seconds old is safe because the occurrence journal deduplicates.
            if self.store.db.total_changes != changes or now - self._cursor_persisted_at >= 60 or now < self._cursor_persisted_at:
                self.store.set_meta('scheduler_cursor', now)
                self._cursor_persisted_at = now
        finally: self._tick_lock.release()

    def run_now(self, alarm_id, *, occurrence=None, expected_revision=None):
        alarm_id = _integer(alarm_id, 1, 2**31-1, 'alarm ID')
        alarm = self.store.check_revision(alarm_id, expected_revision)
        if alarm['execution_owner'] != 'bridge': raise AlarmError('Alarm is delegated or ownership is blocked')
        now = self.clock()
        occurrence = now if occurrence is None else float(occurrence)
        # Native RunAlarm and explicit tests can preview a disabled definition.
        # They still require the reviewed revision through dispatch.
        run = self.store.claim(alarm, occurrence, now, manual=True)
        if run:
            self._execute(run)
            run = self.store.run(run['id'])
        else:
            self.store.check_revision(alarm_id, alarm['revision'])
            run = self.store.occurrence(alarm_id, occurrence)
        if not run or run['alarm_revision'] != alarm['revision']:
            raise AlarmError('Alarm occurrence changed; reload before continuing', 409)
        return self._public_run(run)

    def set_timezone(self, name, *, apply_existing=False, notify=True):
        self.store.set_meta('timezone', str(_zone(name)))
        if apply_existing:
            for alarm in self.store.records(): self.save({**alarm, 'timezone': str(_zone(name))})
        self.store.set_meta('time_generation', self.store.get_meta('time_generation', 1) + 1)
        if notify: self._notify('alarm-clock-changed')

    def native_time_rule(self):
        from alarm_timezones import native_timezone_rule
        instant = self.clock()
        return native_timezone_rule(self.timezone, datetime.fromtimestamp(instant, UTC).year, instant=instant)

    def set_clock_offset(self, offset, *, time_server):
        # A household clock is independent of the host OS. Alarms share that
        # clock; duration timers retain their remaining real elapsed time when
        # a manual adjustment or Internet-time restoration changes the clock.
        with self._tick_lock, self._edit_lock, self.store.lock, self.store.db:
            self.store.db.execute('BEGIN IMMEDIATE')
            previous = float(self.store.get_meta('clock_offset', 0))
            delta = offset - previous
            for timer in self.store.sleep_records():
                if timer.get('expires') is not None:
                    timer['expires'] += delta
                    self.store.db.execute('UPDATE sleep SET data=? WHERE room=?',
                                          (json.dumps(timer), timer['room']))
            for run in self.store.runs(UNFINISHED):
                shifted = {key: run[key] + delta for key in ('deadline', 'resume_at', 'retry_at',
                           'grace_until', 'recover_until', 'created_at', 'started_at', 'dispatch_at')
                           if run.get(key) is not None}
                self.store.db.execute('UPDATE runs SET data=? WHERE id=?',
                                      (json.dumps({**run, **shifted}), run['id']))
            # Creation/ownership bounds prevent a newly-created alarm from
            # firing before it existed; keep them valid across backwards edits.
            for alarm in self.store.records():
                for key in ('created_at', 'owner_since'):
                    if key in alarm: alarm[key] += delta
                self.store.db.execute('UPDATE alarms SET data=? WHERE id=?', (json.dumps(alarm), alarm['id']))
            values = {'clock_offset': offset, 'time_server': time_server,
                      'scheduler_cursor': self.system_clock() + offset,
                      'time_generation': self.store.get_meta('time_generation', 1) + 1}
            self.store.db.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)',
                                      [(key, json.dumps(value)) for key, value in values.items()])
            self._scheduler_cursor = self._cursor_persisted_at = values['scheduler_cursor']
        self._notify('alarm-clock-changed')

    def native_list(self):
        from xml.etree.ElementTree import Element, SubElement, tostring
        root = Element('Alarms')
        now = self.clock()
        for alarm in self.store.records():
            try: room = self.native_room(alarm['room'])
            except AlarmError:
                self.log({'event': 'alarm-room-unavailable', 'alarm_id': alarm['id']})
                continue
            reference = AlarmMediaRef.parse(alarm['media_ref'])
            uri = self.providers.native_uri(reference)
            metadata = self.providers.native_metadata(reference, alarm['title']) or self._title_metadata(alarm['title'])
            completed = alarm['recurrence'] == 'ONCE' and next_occurrence(alarm, now) is None
            SubElement(root, 'Alarm', {'ID': str(alarm['id']), 'StartTime': alarm['time'],
                'Duration': '' if alarm['duration'] is None else hms(alarm['duration']),
                'Recurrence': alarm['recurrence'], 'Enabled': '1' if alarm['enabled'] and not completed else '0',
                'RoomUUID': room, 'ProgramURI': uri,
                'ProgramMetaData': metadata, 'PlayMode': alarm['play_mode'],
                'Volume': str(alarm['volume']), 'IncludeLinkedZones': '1' if alarm['include_linked'] else '0'})
        return {'CurrentAlarmList': tostring(root, encoding='unicode'),
                'CurrentAlarmListVersion': str(self.store.version)}

    @staticmethod
    def _title_metadata(title):
        return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/"><item id="alarm" parentID="0" restricted="true">'
                '<dc:title>%s</dc:title></item></DIDL-Lite>' % html.escape(title))

    def action(self, service, action, args, room_key=None):
        """Native SOAP out-arguments, or None for another existing action route."""
        if service == 'AlarmClock':
            if action == 'ListAlarms': return self.native_list()
            if action in ('CreateAlarm', 'UpdateAlarm'):
                room = self.room_resolver(args.get('RoomUUID') or room_key or '')
                reference = self.providers.from_native(args.get('ProgramURI', ''), args.get('ProgramMetaData', ''))
                values = {'room': room, 'time': args.get('StartLocalTime'),
                    'recurrence': args.get('Recurrence'), 'enabled': args.get('Enabled'),
                    'include_linked': args.get('IncludeLinkedZones'), 'volume': args.get('Volume'),
                    'duration': args.get('Duration'), 'play_mode': args.get('PlayMode', 'NORMAL'),
                    'media_ref': reference.as_dict()}
                if action == 'UpdateAlarm': values['id'] = args.get('ID')
                saved = self.save(values)
                return {'AssignedID': str(saved['id'])} if action == 'CreateAlarm' else {}
            if action == 'DestroyAlarm': self.delete(args.get('ID')); return {}
            if action == 'GetTimeNow':
                now = datetime.fromtimestamp(self.clock(), UTC)
                return {'CurrentUTCTime': now.strftime('%Y-%m-%d %H:%M:%S'),
                        'CurrentLocalTime': now.astimezone(_zone(self.timezone)).strftime('%Y-%m-%d %H:%M:%S'),
                        'CurrentTimeZone': self.native_time_rule(),
                        'CurrentTimeGeneration': str(self.store.get_meta('time_generation', 1))}
            if action == 'GetHouseholdTimeAtStamp':
                # This is an opaque Sonos synchronization stamp, not a wall
                # clock timestamp. Never fall through to the peer's UTC-now
                # placeholder and claim that the stamp was converted.
                raise AlarmError('Household time synchronization stamps are unsupported', 501)
            if action == 'GetTimeServer':
                return {'CurrentTimeServer': self.store.get_meta('time_server', NATIVE_TIME_SERVER)}
            if action == 'SetTimeServer':
                server = args.get('DesiredTimeServer')
                if not isinstance(server, str) or len(server) > 1024 or any(ord(c) < 32 for c in server):
                    raise AlarmError('Invalid time server', 402)
                # Internet time follows the Pi's synchronized system clock.
                # The native controller sends its built-in pool list or ''.
                self.set_clock_offset(0 if server else float(self.store.get_meta('clock_offset', 0)),
                                      time_server=server)
                return {}
            if action == 'SetTimeNow':
                from alarm_timezones import native_rule_zone
                value, rule = args.get('DesiredTime'), args.get('TimeZoneForDesiredTime')
                try: local = datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError): raise AlarmError('Invalid manual time', 402) from None
                if isinstance(rule, str) and re.fullmatch(r'[0-9a-fA-F]{28}', rule):
                    # A fixed current-offset fallback cannot describe another
                    # date in a complex timezone year. The controller echoes
                    # our current rule, so retain its actual household zone.
                    zone = _zone(self.timezone) if rule.lower() == self.native_time_rule() else native_rule_zone(rule, local)
                elif rule == '':
                    # With an empty field the CR100 has already converted the
                    # selected wall clock to UTC, including the date rollover.
                    zone = UTC
                else: zone = _zone(rule or self.timezone)
                desired = local.replace(tzinfo=zone).timestamp()
                self.set_clock_offset(desired - self.system_clock(), time_server='')
                return {}
            if action == 'GetFormat':
                return {'CurrentTimeFormat': self.store.get_meta('time_format', '24H'),
                        'CurrentDateFormat': self.store.get_meta('date_format', 'YMD')}
            if action == 'SetFormat':
                time_format, date_format = args.get('DesiredTimeFormat'), args.get('DesiredDateFormat')
                if time_format not in ('12H', '24H') or date_format not in ('YMD', 'DMY', 'MDY'):
                    raise AlarmError('Unsupported clock format', 402)
                self.store.set_meta('time_format', time_format); self.store.set_meta('date_format', date_format)
                self._notify('alarm-clock-changed'); return {}
            if action in ('GetTimeZone', 'GetTimeZoneAndRule'):
                from alarm_timezones import native_timezone_index
                index = self.store.get_meta('timezone_index')
                result = {'Index': str(index if index is not None else native_timezone_index(self.timezone)),
                          'AutoAdjustDst': '1' if self.store.get_meta('timezone_dst', True) else '0'}
                if action == 'GetTimeZoneAndRule':
                    # R40 hides the DST switch for a zone with no transitions.
                    # Return the selected zone's rule in the picker, leaving
                    # clock reads, events and scheduling on the effective zone.
                    if (result['AutoAdjustDst'] == '0' and index is not None and self.timezone_from_index
                            and self.timezone == self.timezone_from_index(index, False)):
                        rule = self.action('AlarmClock', 'GetTimeZoneRule', {'Index': str(index)})['TimeZone']
                    else: rule = self.native_time_rule()
                    result['CurrentTimeZone'] = rule
                return result
            if action == 'SetTimeZone':
                if not self.timezone_from_index: raise AlarmError('Native timezone index mapping is unavailable')
                index = _integer(args.get('Index'), 0, 10000, 'timezone index')
                adjust = _boolean(args.get('AutoAdjustDst'))
                name = self.timezone_from_index(index, adjust)
                with self._edit_lock:
                    self.store.set_meta('timezone_index', index)
                    self.store.set_meta('timezone_dst', adjust)
                    self.set_timezone(name, apply_existing=True, notify=False)
                self._notify('alarm-clock-changed'); return {}
            if action == 'GetTimeZoneRule':
                if not self.timezone_from_index: raise AlarmError('Native timezone index mapping is unavailable')
                index = _integer(args.get('Index'), 0, 10000, 'timezone index')
                from alarm_timezones import native_timezone_rule
                instant = self.clock()
                return {'TimeZone': native_timezone_rule(self.timezone_from_index(index, True),
                        datetime.fromtimestamp(instant, UTC).year, instant=instant)}
        if service == 'AVTransport':
            if action == 'GetRunningAlarmProperties':
                try: running = [r for r in self.active(room_key) if r['status'] in ('playing', 'snoozed')]
                except AlarmError: running = []
                run = running[-1] if running else None
                return {'AlarmID': str(run['alarm_id']) if run else '0',
                        'GroupID': str(self.group_id_resolver(self.room_resolver(room_key))) if run else '',
                        'LoggedStartTime': datetime.fromtimestamp(run.get('started_at', run['created_at']), UTC).strftime('%Y-%m-%d %H:%M:%S') if run else ''}
            if action == 'SnoozeAlarm':
                self.snooze(room_key, _native_snooze_duration(args.get('Duration') or '0:09:00')); return {}
            if action == 'RunAlarm':
                self.run_now(args.get('AlarmID')); return {}
            if action in ('Stop', 'Pause'):
                handled = False
                for run in self.active(room_key, controls=True):
                    if run['status'] in PENDING:
                        run = self.store.cancel_pending(run['id'])
                        if not run: continue
                        if run['status'] == 'cancelled':
                            self._changed(run)
                            continue  # Also route this command to the current source.
                    if run['status'] in ('playing', 'uncertain'):
                        if self._stop_run(run): handled = True
                    elif run['status'] == 'snoozed':
                        # CR100 Stop Alarm may send Pause. Only consume a
                        # control when the retained source is still ours.
                        owned = (self.executor and run.get('handle') and
                                 self.executor.owns(self._context(run), run['handle']) is True)
                        if (owned or action == 'Stop') and self._stop_run(run) and owned:
                            handled = True
                if handled: return {}
            if self.handle_sleep and self.bridge_sleep(room_key) and action == 'ConfigureSleepTimer':
                self.set_sleep_timer(room_key, _duration(args.get('NewSleepTimerDuration'))); return {}
            if self.handle_sleep and self.bridge_sleep(room_key) and action == 'GetRemainingSleepTimerDuration': return self.sleep_timer(room_key)
        return None

    def event_values(self, service, room_key=None):
        # Publishers can already be preparing an event when shutdown begins.
        # Keep the complete snapshot and connection close under the same lock.
        with self.store.lock:
            if self._closed: return {}
            return self._event_values(service, room_key)

    def _event_values(self, service, room_key=None):
        if service == 'AlarmClock':
            return {'AlarmListVersion': str(self.store.version),
                    'TimeGeneration': str(self.store.get_meta('time_generation', 1)),
                    'TimeZone': self.native_time_rule(), 'TimeServer': self.store.get_meta('time_server', NATIVE_TIME_SERVER),
                    'TimeFormat': self.store.get_meta('time_format', '24H'),
                    'DateFormat': self.store.get_meta('date_format', 'YMD')}
        if service == 'ZoneGroupTopology':
            source = self.store.get_meta('last_alarm_room', room_key)
            try: identity, boot = self.topology_identity(source)
            except AlarmError:
                try: identity, boot = self.topology_identity(room_key)
                except AlarmError: return {}  # An endpoint may have just disappeared.
            # Observed Sonos wire form is UDN:BootSeq:Sequence, not a bare count.
            # https://github.com/home-assistant/core/issues/88486
            return {'AlarmRunSequence': '%s:%s:%s' % (identity, boot, self.store.get_meta('alarm_run_sequence', 0))}
        if service == 'AVTransport':
            try: runs = [r for r in self.active(room_key) if r['status'] in ('playing', 'snoozed')]
            except AlarmError: return {}  # Informational devices are not alarm targets.
            run = runs[-1] if runs else None
            values = {'AlarmRunning': '1' if run else '0',
                      'SnoozeRunning': '1' if run and run['status'] == 'snoozed' else '0',
                      'AlarmIDRunning': str(run['alarm_id']) if run else '0',
                      'AlarmLoggedStartTime': datetime.fromtimestamp(run.get('started_at', run['created_at']), UTC).strftime('%Y-%m-%d %H:%M:%S') if run else ''}
            if self.handle_sleep and self.bridge_sleep(room_key):
                # R40 uses a nonzero event value to light its timer icon.
                # Only the event goes to zero. Keep the revision in the
                # store and getter monotonic across cancellations and expiry.
                timer = self.sleep_timer(room_key)
                values['SleepTimerGeneration'] = (timer['CurrentSleepTimerGeneration']
                                                  if timer['RemainingSleepTimerDuration'] else '0')
            return values
        return {}

    def start(self): self.scheduler.start()
    def close(self):
        if self._closed: return
        self.scheduler.close()
        with self.store.lock:
            if self._closed: return
            self._closed = True
            if self.executor is not None: self.store.set_meta('scheduler_cursor', self._scheduler_cursor)
            self.store.close()
