"""Traceable local ledger for relay sessions, requests, events and costs.

The ledger is a set of additive SQLite tables stored in the same ``jobs.db``
as the task graph.  It never stores raw prompts, responses or headers:
callers record local IDs, timings, statuses, numeric usage and short redacted
summaries only.

Minimal event convention
------------------------
Every timeline row carries a session/request binding, ``kind``, an integer
``seq`` (per session), ``at`` (epoch nanoseconds), ``actor`` (the source),
``outcome`` and a short redacted ``summary``.  ``EVENT_KINDS`` is the agreed
vocabulary.  Use a stable ``source_id`` whenever an operation may be retried;
the first row wins and later copies return the same local ID.

Quick start for T03::

    store = Store(root)
    led = store.ledger
    sid = led.current_session(run, name)["session_id"]
    req = led.begin_request(sid, turn_id=turn_id)
    led.add_event(sid, "request_sent", summary="POST /responses", actor="relay",
                  outcome="sent", request_id=req)
    led.finish_request(req, terminal="complete", upstream_status=200,
                       response_id=response_id,
                       usage={"input_tokens": 100, "total_tokens": 150})
    led.record_error(sid, req, stage="validation", code="400",
                     message="bad tool schema", confidence="high",
                     action="fix request", retryable=False)

Every write is local and offline.  The module depends only on the standard
library.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid

SCHEMA_VERSION = 1

#: Closed vocabulary for timeline rows (see the module docstring).
EVENT_KINDS = frozenset({
    'session_start', 'session_end', 'state_change', 'restart', 'cancelled',
    'dispatch', 'stage_feedback', 'correction', 'human_input', 'relay_input',
    'system', 'model_reply', 'tool_call', 'tool_result', 'verification',
    'handoff', 'withdrawal', 'rejudge', 'request_sent', 'request_result',
    'error', 'legacy_import', 'snapshot', 'thread', 'validation', 'budget',
    'note',
})

TERMINALS = ('pending', 'complete', 'error', 'timeout', 'cancelled', 'unknown')

_SENSITIVE_KEYS = frozenset({
    'authorization', 'proxy-authorization', 'cookie', 'set-cookie',
    'api_key', 'apikey', 'api-key', 'access_token', 'refresh_token',
    'password', 'passwd', 'secret', 'prompt', 'prompts', 'messages',
    'body', 'request_body', 'response_body', 'headers',
})

_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+')
_HEADER_RE = re.compile(r'(?i)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*[^\n,;]+')
_PARAM_RE = re.compile(r'(?i)((?:api[_-]?key|token|secret|password)=)[^&\s]+')
_SK_RE = re.compile(r'\bsk-[A-Za-z0-9_-]{6,}')

_USAGE_FIELDS = ('input_tokens', 'output_tokens', 'total_tokens',
                 'cached_input_tokens', 'reasoning_tokens')
_REQUEST_FIELDS = frozenset((
    'turn_id', 'sent', 'delivered', 'has_output', 'upstream_status',
    'local_status', 'terminal', 'upstream_request_id', 'response_id',
    'error_id', 'ended_at', 'duration_ms', 'usage_source', 'usage_verified',
    *_USAGE_FIELDS,
))
_SESSION_FIELDS = frozenset((
    'thread_id', 'platform_session_id', 'judgment_id', 'state', 'reason',
    'handoff_reason', 'handoff_ref', 'local_status', 'platform_status',
    'recorded_at', 'judged_at', 'meta',
))
_CHARGE_FIELDS = frozenset((
    'kind', 'amount_micros', 'currency', 'state', 'confidence',
))
_JUDGMENT_FIELDS = frozenset((
    'result', 'passed', 'reason', 'state',
))
_TABLES = ('ledger_sessions', 'ledger_requests', 'ledger_events',
           'ledger_errors', 'ledger_charges', 'ledger_judgments',
           'ledger_snapshots', 'ledger_aliases')


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now_ns():
    return time.time_ns()


def new_id(prefix):
    """A fresh local ID.  Persist it before work starts; never recompute it."""
    return prefix + '_' + uuid.uuid4().hex[:20]


def session_id_for(run, task, ordinal):
    """Deterministic local session ID: migration and claim agree on it."""
    raw = ('%s\0%s\0%d' % (run, task, int(ordinal))).encode()
    return 'ses_' + hashlib.sha256(raw).hexdigest()[:24]


def _digest(text):
    return hashlib.sha1(text.encode()).hexdigest()[:24]


def scrub(text, limit=500):
    """Collapse whitespace and remove common credential shapes, then bound."""
    if text is None:
        return ''
    if not isinstance(text, str):
        text = str(text)
    text = _HEADER_RE.sub(lambda m: m.group(1) + ' [REDACTED]', text)
    text = _BEARER_RE.sub('Bearer [REDACTED]', text)
    text = _PARAM_RE.sub(lambda m: m.group(1) + '[REDACTED]', text)
    text = _SK_RE.sub('[REDACTED]', text)
    text = ' '.join(text.split())
    if limit and len(text) > limit:
        text = text[: max(0, limit - 1)] + '…'
    return text


def redact(value, depth=0):
    """Recursively replace sensitive-looking metadata with a placeholder."""
    if depth > 8:
        return '[TRUNCATED]'
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return scrub(value, 1000)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                out[str(key)] = '[REDACTED]'
            else:
                out[str(key)] = redact(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item, depth + 1) for item in value]
    return scrub(repr(value), 1000)


def _json(value, limit=8000):
    try:
        text = json.dumps(redact(value), ensure_ascii=False, sort_keys=True,
                          default=str)
    except Exception:
        text = json.dumps({'repr': scrub(repr(value), 200)})
    if len(text) > limit:
        text = json.dumps({'truncated': True, 'preview': text[:limit - 20]},
                          ensure_ascii=False)
    return text


def _meta_json(meta):
    return _json(meta if meta is not None else {})


def _loads(text):
    try:
        value = json.loads(text)
    except Exception:
        return {}
    return value


def _dict(row):
    return dict(row) if row is not None else None


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (name,)).fetchone() is not None


# ---------------------------------------------------------------------------
# schema and migration
# ---------------------------------------------------------------------------

_DDL = (
    """CREATE TABLE IF NOT EXISTS ledger_sessions (
        session_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL UNIQUE,
        run TEXT NOT NULL,
        task TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        predecessor_id TEXT,
        thread_id TEXT,
        platform_session_id TEXT,
        judgment_id TEXT,
        state TEXT NOT NULL DEFAULT 'running',
        reason TEXT NOT NULL DEFAULT '',
        handoff_reason TEXT NOT NULL DEFAULT '',
        handoff_ref TEXT NOT NULL DEFAULT '',
        local_status TEXT NOT NULL DEFAULT '',
        platform_status TEXT NOT NULL DEFAULT '',
        recorded_at INTEGER NOT NULL DEFAULT 0,
        judged_at INTEGER,
        started_at INTEGER NOT NULL DEFAULT 0,
        ended_at INTEGER,
        legacy_calls INTEGER NOT NULL DEFAULT 0,
        legacy_tokens INTEGER NOT NULL DEFAULT 0,
        legacy_tools INTEGER NOT NULL DEFAULT 0,
        legacy_humans INTEGER NOT NULL DEFAULT 0,
        legacy_tokens_kind TEXT NOT NULL DEFAULT 'latest_input',
        meta TEXT NOT NULL DEFAULT '{}',
        UNIQUE(run, task, ordinal)
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_sessions_run ON ledger_sessions(run, task, ordinal)",
    """CREATE TABLE IF NOT EXISTS ledger_requests (
        request_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        turn_id TEXT,
        started_at INTEGER NOT NULL,
        ended_at INTEGER,
        duration_ms INTEGER,
        sent INTEGER NOT NULL DEFAULT 0,
        delivered INTEGER NOT NULL DEFAULT 0,
        has_output INTEGER NOT NULL DEFAULT 0,
        upstream_status INTEGER,
        local_status INTEGER,
        terminal TEXT NOT NULL DEFAULT 'pending',
        upstream_request_id TEXT,
        response_id TEXT,
        error_id TEXT,
        usage_source TEXT NOT NULL DEFAULT '',
        usage_verified INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER,
        output_tokens INTEGER,
        total_tokens INTEGER,
        cached_input_tokens INTEGER,
        reasoning_tokens INTEGER,
        meta TEXT NOT NULL DEFAULT '{}',
        UNIQUE(session_id, ordinal)
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_requests_session ON ledger_requests(session_id, ordinal)",
    """CREATE TABLE IF NOT EXISTS ledger_events (
        event_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL UNIQUE,
        session_id TEXT,
        request_id TEXT,
        kind TEXT NOT NULL,
        seq INTEGER NOT NULL,
        at INTEGER NOT NULL,
        actor TEXT NOT NULL DEFAULT 'relay',
        outcome TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        meta TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_events_session ON ledger_events(session_id, seq)",
    "CREATE INDEX IF NOT EXISTS ledger_events_request ON ledger_events(request_id)",
    """CREATE TABLE IF NOT EXISTS ledger_errors (
        error_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL UNIQUE,
        session_id TEXT,
        request_id TEXT,
        stage TEXT NOT NULL,
        code TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        confidence TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT '',
        retryable INTEGER NOT NULL DEFAULT 0,
        resolution TEXT NOT NULL DEFAULT 'open',
        at INTEGER NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_errors_session ON ledger_errors(session_id)",
    "CREATE INDEX IF NOT EXISTS ledger_errors_request ON ledger_errors(request_id)",
    """CREATE TABLE IF NOT EXISTS ledger_charges (
        charge_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        request_id TEXT,
        session_id TEXT,
        kind TEXT NOT NULL DEFAULT 'settlement',
        amount_micros INTEGER NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD',
        state TEXT NOT NULL DEFAULT 'active',
        confidence TEXT NOT NULL DEFAULT '',
        observed_at INTEGER NOT NULL,
        recorded_at INTEGER NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}',
        UNIQUE(source_id, version)
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_charges_session ON ledger_charges(session_id)",
    "CREATE INDEX IF NOT EXISTS ledger_charges_request ON ledger_charges(request_id)",
    """CREATE TABLE IF NOT EXISTS ledger_judgments (
        judgment_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        session_id TEXT,
        result TEXT NOT NULL DEFAULT '',
        passed INTEGER,
        reason TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'active',
        at INTEGER NOT NULL,
        recorded_at INTEGER NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}',
        UNIQUE(source_id, version)
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_judgments_session ON ledger_judgments(session_id)",
    """CREATE TABLE IF NOT EXISTS ledger_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        session_id TEXT,
        observed_at INTEGER NOT NULL,
        recorded_at INTEGER NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_snapshots_kind ON ledger_snapshots(kind, observed_at)",
    """CREATE TABLE IF NOT EXISTS ledger_aliases (
        alias_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        object_id TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_aliases_object ON ledger_aliases(kind, object_id)",
    "CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


def migrate(db):
    """Create ledger tables and backfill a pre-ledger jobs.db, idempotently.

    Returns a small counter dict.  Running this twice (or opening the same
    store twice) inserts nothing the second time: every row has a natural
    source key and is written with ``INSERT OR IGNORE``.
    """
    for statement in _DDL:
        db.execute(statement)
    from . import quota_ledger
    quota_ledger.ensure(db)

    added = 0
    now = now_ns()

    # Old `sessions` rows are completed attempts; `jobs.session` is the
    # current attempt for a job.  Both become ledger sessions.  Old counters
    # (especially tokens) are copied only to legacy_* columns: in the old
    # schema `tokens` is the last request's input_tokens, NOT a cumulative
    # total, so it must never enter usage_totals().
    if _has_table(db, 'sessions'):
        for row in db.execute('SELECT run,name,n,calls,tokens,tools,humans,state,reason '
                              'FROM sessions ORDER BY rowid').fetchall():
            if _migrate_session_row(db, row, 'sessions', now):
                added += 1
    if _has_table(db, 'jobs'):
        for row in db.execute('SELECT run,name,session,calls,tokens,tools,humans,state,reason '
                              'FROM jobs ORDER BY rowid').fetchall():
            if not row['session']:
                continue
            if _migrate_session_row(db, row, 'jobs', now):
                added += 1

    db.execute("INSERT OR REPLACE INTO ledger_meta(key,value) VALUES('schema_version',?)",
               (str(SCHEMA_VERSION),))
    return {'schema_version': SCHEMA_VERSION, 'sessions_added': added}


def _bound_id(db, run, task, ordinal):
    """A seat may receive another task before its first programming turn."""
    row = db.execute('SELECT session_id FROM ledger_sessions WHERE run=? AND task=? AND ordinal=?',
                     (run, task, ordinal)).fetchone()
    return row[0] if row is not None else session_id_for(run, task, ordinal)


def _migrate_session_row(db, row, origin, now):
    """Insert one ledger session from an old row; returns True when inserted."""
    ordinal = int(row['n'] if origin == 'sessions' else row['session'])
    sid = _bound_id(db, row['run'], row['name'], ordinal)
    exists = db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                        (sid,)).fetchone()
    if exists:
        return False
    state = row['state'] or 'unknown'
    reason = row['reason'] or ''
    ended = None if state in ('running', 'waiting') else now
    predecessor = _bound_id(db, row['run'], row['name'], ordinal - 1) if ordinal > 1 else None
    if predecessor and not db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                                      (predecessor,)).fetchone():
        predecessor = None
    db.execute(
        """INSERT OR IGNORE INTO ledger_sessions
           (session_id, source_id, run, task, ordinal, predecessor_id, state,
            reason, handoff_reason, recorded_at, started_at, ended_at,
            legacy_calls, legacy_tokens, legacy_tools, legacy_humans,
            legacy_tokens_kind)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'latest_input')""",
        (sid, 'legacy:%s:%s' % (origin, sid), row['run'], row['name'], ordinal,
         predecessor, state, reason, reason if state == 'queued' else '',
         now, 0, ended, row['calls'] or 0, row['tokens'] or 0,
         row['tools'] or 0, row['humans'] or 0))
    _add_event(db, session_id=sid, kind='legacy_import', actor='system',
               outcome=state,
               summary='legacy import state=%s reason=%s' % (state, reason or '-'),
               source_id='legacy:event:' + sid, at=now,
               meta={'origin': origin, 'legacy_tokens_kind': 'latest_input'})
    return True


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------

def _add_event(db, *, session_id=None, request_id=None, kind, summary='',
               actor='relay', outcome='', source_id=None, at=None, meta=None):
    """Insert a timeline row.  Duplicate source_id is a no-op returning its ID."""
    if kind not in EVENT_KINDS:
        raise ValueError('invalid_event_kind:' + str(kind))
    if source_id is not None:
        old = db.execute('SELECT event_id FROM ledger_events WHERE source_id=?',
                         (source_id,)).fetchone()
        if old is not None:
            return old[0]
    if request_id and not session_id:
        row = db.execute('SELECT session_id FROM ledger_requests WHERE request_id=?',
                         (request_id,)).fetchone()
        if row is not None:
            session_id = row[0]
    event_id = new_id('evt')
    if source_id is None:
        source_id = 'event:' + event_id
    if session_id is None:
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM ledger_events '
                         'WHERE session_id IS NULL').fetchone()[0]
    else:
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM ledger_events '
                         'WHERE session_id=?', (session_id,)).fetchone()[0]
    db.execute(
        """INSERT INTO ledger_events
           (event_id, source_id, session_id, request_id, kind, seq, at, actor,
            outcome, summary, meta)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (event_id, source_id, session_id, request_id, kind, seq,
         at if at is not None else now_ns(), actor, scrub(outcome, 80),
         scrub(summary, 500), _meta_json(meta)))
    return event_id


# ---------------------------------------------------------------------------
# store lifecycle hooks (called inside Store transactions)
# ---------------------------------------------------------------------------

def on_claim(db, run, task, ordinal):
    """Create the ledger session for a freshly claimed attempt."""
    sid = _bound_id(db, run, task, ordinal)
    row = db.execute('SELECT session_id FROM ledger_sessions WHERE session_id=?',
                     (sid,)).fetchone()
    if row is None:
        predecessor = None
        handoff = ''
        if ordinal > 1:
            prev = db.execute('SELECT session_id, state, reason FROM ledger_sessions '
                              'WHERE run=? AND task=? AND ordinal=?',
                              (run, task, ordinal - 1)).fetchone()
            if prev is not None:
                predecessor = prev['session_id']
                if prev['state'] == 'queued':
                    handoff = prev['reason'] or 'handoff'
        db.execute(
            """INSERT INTO ledger_sessions
               (session_id, source_id, run, task, ordinal, predecessor_id,
                state, handoff_reason, recorded_at, started_at)
               VALUES (?,?,?,?,?,?,'running',?,?,?)""",
            (sid, 'store:claim:' + sid, run, task, ordinal, predecessor,
             handoff, now_ns(), now_ns()))
        _add_event(db, session_id=sid, kind='session_start', actor='store',
                   outcome='running', summary='session %d claimed' % ordinal,
                   source_id='store:claim:' + sid)
    else:
        db.execute("UPDATE ledger_sessions SET state='running', reason='', "
                   "ended_at=NULL WHERE session_id=?", (sid,))
    return sid


def on_finish(db, run, task, ordinal, state, reason):
    """Close the ledger session and copy the old store counters verbatim."""
    sid = _bound_id(db, run, task, ordinal)
    row = db.execute('SELECT calls,tokens,tools,humans FROM jobs '
                     'WHERE run=? AND name=?', (run, task)).fetchone()
    if row is not None:
        db.execute(
            """UPDATE ledger_sessions
               SET state=?, reason=?,
                   handoff_reason=CASE WHEN ? IN ('queued','handoff_ready') THEN ? ELSE handoff_reason END,
                   ended_at=COALESCE(ended_at, ?),
                   legacy_calls=?, legacy_tokens=?, legacy_tools=?, legacy_humans=?
               WHERE session_id=?""",
            (state, reason, state, reason, now_ns(), row['calls'] or 0,
             row['tokens'] or 0, row['tools'] or 0, row['humans'] or 0, sid))
    else:
        db.execute('UPDATE ledger_sessions SET state=?, reason=?, '
                   'ended_at=COALESCE(ended_at, ?) WHERE session_id=?',
                   (state, reason, now_ns(), sid))
    _add_event(db, session_id=sid, kind='session_end', actor='store',
               outcome=state, summary='session end state=%s reason=%s' %
               (state, reason or '-'), source_id='store:finish:%s:%s' % (sid, state))
    if state in ('queued', 'handoff_ready') and reason == 'handoff':
        _add_event(db, session_id=sid, kind='handoff', actor='store',
                   outcome=state, summary='handoff to next session' if state == 'queued' else 'ready for manual pickup',
                   source_id='store:handoff:' + sid)
    if state == 'done':
        from . import notices
        notices.recover(db, run=run, task=task, reason='job_done', by='ledger.on_finish')


def on_recover(db, rows):
    """Mark sessions cut by a restart; keep the last known state on disk."""
    for row in rows:
        ordinal = int(row['session'] or 0)
        if not ordinal:
            continue
        sid = _bound_id(db, row['run'], row['name'], ordinal)
        exists = db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                            (sid,)).fetchone()
        if exists is None:
            continue
        db.execute("UPDATE ledger_sessions SET state='blocked', "
                   "reason='restart_inspect_checkpoint', "
                   "ended_at=COALESCE(ended_at, ?) WHERE session_id=?",
                   (now_ns(), sid))
        _add_event(db, session_id=sid, kind='restart', actor='system',
                   outcome='blocked', summary='restart_inspect_checkpoint',
                   source_id='store:recover:' + sid)


def on_change(db, run, task, values):
    """Reflect a jobs.change() state/counter update into the ledger."""
    row = db.execute('SELECT session, state, reason FROM jobs '
                     'WHERE run=? AND name=?', (run, task)).fetchone()
    if row is None or not row['session']:
        return
    sid = _bound_id(db, run, task, int(row['session']))
    if db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                  (sid,)).fetchone() is None:
        return
    sets, args = [], []
    if 'state' in values:
        sets.append('state=?')
        args.append(values['state'])
    if 'reason' in values:
        sets.append('reason=?')
        args.append(values['reason'] or '')
    for name in ('calls', 'tokens', 'tools', 'humans'):
        if name in values:
            sets.append('legacy_%s=?' % name)
            args.append(values[name] or 0)
    if sets:
        args.append(sid)
        db.execute('UPDATE ledger_sessions SET %s WHERE session_id=?' %
                   ','.join(sets), args)
    if 'state' in values:
        _add_event(db, session_id=sid, kind='state_change', actor='store',
                   outcome=values['state'],
                   summary='state -> %s' % values['state'])


def on_answer(db, run, task, human):
    """Record that an answer was accepted, without copying its text."""
    row = db.execute('SELECT session FROM jobs WHERE run=? AND name=?',
                     (run, task)).fetchone()
    if row is None or not row['session']:
        return
    sid = _bound_id(db, run, task, int(row['session']))
    db.execute("UPDATE ledger_sessions SET state='running' WHERE session_id=?",
               (sid,))
    _add_event(db, session_id=sid,
               kind='human_input' if human else 'relay_input',
               actor='user' if human else 'relay', outcome='accepted',
               summary='answer accepted')


def on_cancel(db, run, rows):
    """Mark cancelled ledger sessions for the run."""
    for row in rows:
        ordinal = int(row['session'] or 0)
        if not ordinal:
            continue
        sid = _bound_id(db, row['run'], row['name'], ordinal)
        exists = db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                            (sid,)).fetchone()
        if exists is None:
            continue
        db.execute("UPDATE ledger_sessions SET state='cancelled', "
                   "reason='cancelled', ended_at=COALESCE(ended_at, ?) "
                   "WHERE session_id=?", (now_ns(), sid))
        _add_event(db, session_id=sid, kind='cancelled', actor='store',
                   outcome='cancelled', summary='run cancelled',
                   source_id='store:cancel:' + sid)


# ---------------------------------------------------------------------------
# Ledger public API
# ---------------------------------------------------------------------------

def insert_judgment(db, source_id, *, version=1, session_id=None,
                    result='', passed=None, reason='', state='active',
                    at=None, meta=None):
    """Insert within the caller's transaction, including any session update."""
    version = int(version)
    old = db.execute('SELECT judgment_id FROM ledger_judgments '
                     'WHERE source_id=? AND version=?',
                     (source_id, version)).fetchone()
    if old is not None:
        return old[0]
    judgment_id = 'jdg_' + _digest('%s\0%d' % (source_id, version))
    db.execute(
        """INSERT INTO ledger_judgments
           (judgment_id, source_id, version, session_id, result, passed,
            reason, state, at, recorded_at, meta)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (judgment_id, source_id, version, session_id, result,
         None if passed is None else int(bool(passed)), scrub(reason, 500),
         state, at if at is not None else now_ns(), now_ns(),
         _meta_json(meta)))
    return judgment_id


class Ledger:
    """Thin store-bound facade; every method opens a short transaction."""

    def __init__(self, store):
        self.store = store

    # -- sessions ------------------------------------------------------

    def session(self, session_id):
        with self.store.tx() as db:
            return _dict(db.execute('SELECT * FROM ledger_sessions WHERE session_id=?',
                                    (session_id,)).fetchone())

    def session_for(self, run, task, ordinal):
        with self.store.tx() as db:
            return _dict(db.execute(
                'SELECT * FROM ledger_sessions WHERE run=? AND task=? AND ordinal=?',
                (run, task, ordinal)).fetchone())

    def current_session(self, run, task):
        with self.store.tx() as db:
            return _dict(db.execute(
                'SELECT * FROM ledger_sessions WHERE run=? AND task=? '
                'ORDER BY ordinal DESC LIMIT 1', (run, task)).fetchone())

    def sessions(self, run=None, task=None, limit=100):
        sql = 'SELECT * FROM ledger_sessions'
        args, where = [], []
        if run is not None:
            where.append('run=?'); args.append(run)
        if task is not None:
            where.append('task=?'); args.append(task)
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY rowid LIMIT ?'; args.append(int(limit))
        with self.store.tx() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def update_session(self, session_id, **fields):
        """Update whitelisted session metadata (thread/judgment/handoff refs...)."""
        bad = set(fields) - _SESSION_FIELDS
        if bad:
            raise ValueError('invalid_session_field:' + ','.join(sorted(bad)))
        if not fields:
            return self.session(session_id)
        values = dict(fields)
        if 'meta' in values:
            values['meta'] = _meta_json(values['meta'])
        with self.store.tx() as db:
            if db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                          (session_id,)).fetchone() is None:
                raise ValueError('unknown_session')
            assignments = ','.join('%s=?' % k for k in values)
            db.execute('UPDATE ledger_sessions SET %s WHERE session_id=?' % assignments,
                       (*values.values(), session_id))
            return _dict(db.execute('SELECT * FROM ledger_sessions WHERE session_id=?',
                                    (session_id,)).fetchone())

    def timeline(self, session_id, after_seq=0, limit=200):
        with self.store.tx() as db:
            rows = db.execute(
                'SELECT * FROM ledger_events WHERE session_id=? AND seq>? '
                'ORDER BY seq LIMIT ?', (session_id, int(after_seq), int(limit)))
            return [dict(r) for r in rows.fetchall()]

    # -- events --------------------------------------------------------

    def add_event(self, session_id=None, kind='', *, summary='', actor='relay',
                  outcome='', request_id=None, source_id=None, at=None, meta=None):
        with self.store.tx() as db:
            return _add_event(db, session_id=session_id, request_id=request_id,
                              kind=kind, summary=summary, actor=actor,
                              outcome=outcome, source_id=source_id, at=at, meta=meta)

    event = add_event

    def events(self, session_id=None, request_id=None, limit=200):
        where, args = [], []
        if session_id is not None:
            where.append('session_id=?'); args.append(session_id)
        if request_id is not None:
            where.append('request_id=?'); args.append(request_id)
        sql = 'SELECT * FROM ledger_events'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY rowid LIMIT ?'; args.append(int(limit))
        with self.store.tx() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    # -- requests ------------------------------------------------------

    def begin_request(self, session_id, *, turn_id=None, ordinal=None,
                      source_id=None, at=None, meta=None):
        """Persist a request attempt before sending.  Returns its local ID.

        Calling twice with the same source_id returns the same request_id.
        """
        with self.store.tx() as db:
            if db.execute('SELECT 1 FROM ledger_sessions WHERE session_id=?',
                          (session_id,)).fetchone() is None:
                raise ValueError('unknown_session')
            if ordinal is None:
                ordinal = db.execute(
                    'SELECT COALESCE(MAX(ordinal),0)+1 FROM ledger_requests '
                    'WHERE session_id=?', (session_id,)).fetchone()[0]
            ordinal = int(ordinal)
            if source_id is None:
                source_id = 'request:%s:%d' % (session_id, ordinal)
            old = db.execute('SELECT request_id FROM ledger_requests WHERE source_id=?',
                             (source_id,)).fetchone()
            if old is not None:
                return old[0]
            request_id = new_id('req')
            try:
                db.execute(
                    """INSERT INTO ledger_requests
                       (request_id, source_id, session_id, ordinal, turn_id,
                        started_at, meta)
                       VALUES (?,?,?,?,?,?,?)""",
                    (request_id, source_id, session_id, ordinal, turn_id,
                     at if at is not None else now_ns(), _meta_json(meta)))
            except sqlite3.IntegrityError:
                old = db.execute(
                    'SELECT request_id FROM ledger_requests WHERE source_id=? '
                    'OR (session_id=? AND ordinal=?)',
                    (source_id, session_id, ordinal)).fetchone()
                if old is not None:
                    return old[0]
                raise
            return request_id

    def mark_request(self, request_id, **fields):
        """Patch a request attempt.  Only whitelisted scalar fields are allowed."""
        bad = set(fields) - _REQUEST_FIELDS - {'meta'}
        if bad:
            raise ValueError('invalid_request_field:' + ','.join(sorted(bad)))
        with self.store.tx() as db:
            row = db.execute('SELECT * FROM ledger_requests WHERE request_id=?',
                             (request_id,)).fetchone()
            if row is None:
                raise ValueError('unknown_request')
            values = dict(fields)
            if 'meta' in values:
                values['meta'] = _meta_json(values['meta'])
            if 'terminal' in values and values['terminal'] not in TERMINALS:
                raise ValueError('invalid_terminal')
            if ('ended_at' not in values and values.get('terminal', row['terminal'])
                    != 'pending' and row['ended_at'] is None):
                values['ended_at'] = now_ns()
            if 'ended_at' in values and 'duration_ms' not in values:
                start = row['started_at'] or 0
                values['duration_ms'] = max(0, (int(values['ended_at']) - int(start)) // 1000000)
            if values:
                assignments = ','.join('%s=?' % k for k in values)
                db.execute('UPDATE ledger_requests SET %s WHERE request_id=?' % assignments,
                           (*values.values(), request_id))
            result = _dict(db.execute('SELECT * FROM ledger_requests WHERE request_id=?',
                                      (request_id,)).fetchone())
            if (result['terminal']=='complete' and result['delivered'] and result['has_output']
                    and not row['delivered']):
                from . import notices
                notices.recover(db, session_id=result['session_id'], reason='success')
            return result

    def finish_request(self, request_id, *, terminal='complete', usage=None, **fields):
        """Close an attempt and (optionally) attach its verified usage once."""
        fields = dict(fields)
        fields['terminal'] = terminal
        if usage is not None:
            for name in _USAGE_FIELDS:
                if name in usage and usage[name] is not None:
                    fields[name] = int(usage[name])
            if ('output_tokens' not in fields and 'total_tokens' in fields
                    and 'input_tokens' in fields):
                fields['output_tokens'] = max(
                    0, int(fields['total_tokens']) - int(fields['input_tokens']))
            fields.setdefault('usage_verified', 1 if usage.get('verified', True) else 0)
            if usage.get('source'):
                fields['usage_source'] = scrub(usage['source'], 80)
        if terminal == 'complete':
            fields.setdefault('has_output', 1)
            fields.setdefault('delivered', 1)
        result = self.mark_request(request_id, **fields)
        # T05: settle/release the account-quota reservation for this unique
        # request id in the same closing step (idempotent; never double counts).
        from . import quota_ledger
        quota_ledger.on_request_closed(self.store, result)
        return result

    def set_usage(self, request_id, usage, *, verified=True, source=''):
        """Attach usage to a request once; repeated calls replace the same row."""
        fields = {name: int(usage[name]) for name in _USAGE_FIELDS
                  if name in usage and usage[name] is not None}
        if ('output_tokens' not in fields and 'total_tokens' in fields
                and 'input_tokens' in fields):
            fields['output_tokens'] = max(
                0, int(fields['total_tokens']) - int(fields['input_tokens']))
        fields['usage_verified'] = 1 if verified else 0
        fields['usage_source'] = scrub(source, 80)
        return self.mark_request(request_id, **fields)

    def request(self, request_id):
        with self.store.tx() as db:
            return _dict(db.execute('SELECT * FROM ledger_requests WHERE request_id=?',
                                    (request_id,)).fetchone())

    def requests(self, session_id=None, limit=100, after=0):
        """Newest-row page of request attempts (ascending rowid)."""
        out = self.page('requests', after=after, limit=limit, session_id=session_id)
        return out['items']

    def usage_totals(self, session_id=None, request_id=None):
        """Sum each request row at most once (the row is the dedupe unit)."""
        where, args = [], []
        if session_id is not None:
            where.append('session_id=?'); args.append(session_id)
        if request_id is not None:
            where.append('request_id=?'); args.append(request_id)
        clause = ' AND '.join(where) if where else '1=1'
        with self.store.tx() as db:
            row = db.execute(
                """SELECT COUNT(*) AS requests,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN 1 ELSE 0 END),0) AS verified_requests,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN input_tokens END),0) AS input_tokens,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN output_tokens END),0) AS output_tokens,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN total_tokens END),0) AS total_tokens,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN cached_input_tokens END),0) AS cached_input_tokens,
                          COALESCE(SUM(CASE WHEN usage_verified=1 THEN reasoning_tokens END),0) AS reasoning_tokens
                   FROM ledger_requests WHERE """ + clause, args).fetchone()
            out = dict(row)
        out['uncached_input_tokens'] = max(0, out['input_tokens'] - out['cached_input_tokens'])
        return out

    # -- errors --------------------------------------------------------

    def record_error(self, session_id=None, request_id=None, *, stage, code='',
                     message='', evidence='', confidence='', action='',
                     retryable=False, resolution='open', source_id=None,
                     at=None, meta=None):
        with self.store.tx() as db:
            if request_id and not session_id:
                r = db.execute('SELECT session_id FROM ledger_requests WHERE request_id=?',
                               (request_id,)).fetchone()
                if r is not None:
                    session_id = r[0]
            if source_id is not None:
                old = db.execute('SELECT error_id FROM ledger_errors WHERE source_id=?',
                                 (source_id,)).fetchone()
                if old is not None:
                    return old[0]
            error_id = new_id('err')
            if source_id is None:
                source_id = 'error:' + error_id
            db.execute(
                """INSERT INTO ledger_errors
                   (error_id, source_id, session_id, request_id, stage, code,
                    message, evidence, confidence, action, retryable,
                    resolution, at, meta)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (error_id, source_id, session_id, request_id, scrub(stage, 80),
                 scrub(code, 80), scrub(message, 300), scrub(evidence, 1000),
                 scrub(confidence, 40), scrub(action, 200), int(bool(retryable)),
                 scrub(resolution, 40), at if at is not None else now_ns(),
                 _meta_json(meta)))
            _add_event(db, session_id=session_id, request_id=request_id,
                       kind='error', actor='relay', outcome='error',
                       summary='%s %s: %s' % (stage, code, message or ''),
                       source_id='event:' + error_id, at=at,
                       meta={'error_id': error_id})
            from . import notices
            notices.from_error(db, error_id=error_id, session_id=session_id or '',
                               request_id=request_id or '', stage=stage, code=code,
                               message=message, evidence=evidence,
                               confidence=confidence, action=action,
                               retryable=bool(retryable), resolution=resolution)
            return error_id

    def errors(self, session_id=None, request_id=None, limit=200):
        where, args = [], []
        if session_id is not None:
            where.append('session_id=?'); args.append(session_id)
        if request_id is not None:
            where.append('request_id=?'); args.append(request_id)
        sql = 'SELECT * FROM ledger_errors'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY rowid LIMIT ?'; args.append(int(limit))
        with self.store.tx() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    # -- charges -------------------------------------------------------

    def record_charge(self, source_id, *, version=1, kind='settlement',
                      amount_micros=0, currency='USD', state='active',
                      confidence='', request_id=None, session_id=None,
                      observed_at=None, meta=None):
        """Append one version of a charge; duplicates are ignored.

        Old versions are kept for audit.  Totals always use the highest
        version per source_id, so a late-arriving old version can not
        overwrite a newer decision.
        """
        version = int(version)
        with self.store.tx() as db:
            old = db.execute('SELECT charge_id FROM ledger_charges '
                             'WHERE source_id=? AND version=?',
                             (source_id, version)).fetchone()
            if old is not None:
                return old[0]
            if session_id is None and request_id:
                r = db.execute('SELECT session_id FROM ledger_requests WHERE request_id=?',
                               (request_id,)).fetchone()
                if r is not None:
                    session_id = r[0]
            charge_id = 'chg_' + _digest('%s\0%d' % (source_id, version))
            db.execute(
                """INSERT INTO ledger_charges
                   (charge_id, source_id, version, request_id, session_id, kind,
                    amount_micros, currency, state, confidence, observed_at,
                    recorded_at, meta)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (charge_id, source_id, version, request_id, session_id, kind,
                 int(amount_micros), currency, state, scrub(confidence, 60),
                 observed_at if observed_at is not None else now_ns(), now_ns(),
                 _meta_json(meta)))
            return charge_id

    def charges(self, session_id=None, request_id=None, limit=500):
        where, args = [], []
        if session_id is not None:
            where.append('session_id=?'); args.append(session_id)
        if request_id is not None:
            where.append('request_id=?'); args.append(request_id)
        sql = 'SELECT * FROM ledger_charges'
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY rowid LIMIT ?'; args.append(int(limit))
        with self.store.tx() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def charge_history(self, source_id):
        with self.store.tx() as db:
            rows = db.execute('SELECT * FROM ledger_charges WHERE source_id=? '
                              'ORDER BY version', (source_id,)).fetchall()
            return [dict(r) for r in rows]

    def net_charge(self, session_id=None, request_id=None, kinds=None):
        """Sum the current (highest-version) non-void charge per source once."""
        where = ["c.state != 'void'",
                 'c.version = (SELECT MAX(d.version) FROM ledger_charges d '
                 'WHERE d.source_id = c.source_id)']
        args = []
        if session_id is not None:
            where.append('c.session_id=?'); args.append(session_id)
        if request_id is not None:
            where.append('c.request_id=?'); args.append(request_id)
        if kinds:
            where.append('c.kind IN (%s)' % ','.join('?' for _ in kinds))
            args.extend(kinds)
        with self.store.tx() as db:
            row = db.execute('SELECT COALESCE(SUM(c.amount_micros),0) '
                             'FROM ledger_charges c WHERE ' + ' AND '.join(where),
                             args).fetchone()
            return int(row[0])

    # -- judgments -----------------------------------------------------

    def record_judgment(self, source_id, *, version=1, session_id=None,
                        result='', passed=None, reason='', state='active',
                        at=None, meta=None):
        with self.store.tx() as db:
            return insert_judgment(db, source_id, version=version, session_id=session_id,
                                   result=result, passed=passed, reason=reason, state=state,
                                   at=at, meta=meta)

    def judgments(self, session_id=None, latest=False, limit=500):
        where, args = [], []
        if session_id is not None:
            where.append('session_id=?'); args.append(session_id)
        sql = 'SELECT * FROM ledger_judgments j'
        if latest:
            where.append('j.version = (SELECT MAX(k.version) FROM ledger_judgments k '
                         'WHERE k.source_id = j.source_id)')
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY j.rowid LIMIT ?'; args.append(int(limit))
        with self.store.tx() as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    # -- snapshots -----------------------------------------------------

    def record_snapshot(self, kind, source_id, payload, *, source='',
                        session_id=None, observed_at=None):
        with self.store.tx() as db:
            old = db.execute('SELECT snapshot_id FROM ledger_snapshots '
                             'WHERE source_id=?', (source_id,)).fetchone()
            if old is not None:
                return old[0]
            snapshot_id = new_id('snp')
            db.execute(
                """INSERT INTO ledger_snapshots
                   (snapshot_id, source_id, kind, source, session_id,
                    observed_at, recorded_at, payload)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (snapshot_id, source_id, kind, source, session_id,
                 observed_at if observed_at is not None else now_ns(), now_ns(),
                 _json(payload)))
            return snapshot_id

    # -- lookup, pages, export ----------------------------------------

    def page(self, kind, *, after=0, limit=100, session_id=None):
        """Keyset page over ledger rows: returns items + opaque next_cursor."""
        table = {'sessions': 'ledger_sessions', 'requests': 'ledger_requests',
                 'events': 'ledger_events', 'errors': 'ledger_errors',
                 'charges': 'ledger_charges', 'judgments': 'ledger_judgments',
                 'snapshots': 'ledger_snapshots'}.get(kind)
        if table is None:
            raise ValueError('unknown_page_kind')
        limit = max(1, min(int(limit), 500))
        where, args = ['rowid > ?'], [int(after)]
        if session_id is not None and kind != 'sessions':
            where.append('session_id=?'); args.append(session_id)
        sql = 'SELECT rowid AS _cursor, * FROM %s WHERE %s ORDER BY rowid LIMIT ?' % (
            table, ' AND '.join(where))
        args.append(limit + 1)
        with self.store.tx() as db:
            rows = [dict(r) for r in db.execute(sql, args).fetchall()]
        more = len(rows) > limit
        rows = rows[:limit]
        return {'items': rows,
                'next_cursor': rows[-1]['_cursor'] if more and rows else None}

    def _lookup_record(self, any_id):
        queries = (
            ('session', 'SELECT * FROM ledger_sessions WHERE session_id=?', (any_id,)),
            ('session', 'SELECT * FROM ledger_sessions WHERE thread_id=? LIMIT 1', (any_id,)),
            ('session', 'SELECT * FROM ledger_sessions WHERE platform_session_id=? LIMIT 1', (any_id,)),
            ('session', 'SELECT * FROM ledger_sessions WHERE judgment_id=? LIMIT 1', (any_id,)),
            ('request', 'SELECT * FROM ledger_requests WHERE request_id=?', (any_id,)),
            ('request', 'SELECT * FROM ledger_requests WHERE response_id=? LIMIT 1', (any_id,)),
            ('request', 'SELECT * FROM ledger_requests WHERE upstream_request_id=? LIMIT 1', (any_id,)),
            ('event', 'SELECT * FROM ledger_events WHERE event_id=?', (any_id,)),
            ('error', 'SELECT * FROM ledger_errors WHERE error_id=?', (any_id,)),
            ('judgment', 'SELECT * FROM ledger_judgments WHERE judgment_id=?', (any_id,)),
            ('judgment', 'SELECT * FROM ledger_judgments WHERE source_id=? ORDER BY version DESC LIMIT 1', (any_id,)),
            ('charge', 'SELECT * FROM ledger_charges WHERE charge_id=?', (any_id,)),
            ('snapshot', 'SELECT * FROM ledger_snapshots WHERE snapshot_id=?', (any_id,)),
            # Caller-chosen source IDs are stable lookup handles too.
            ('session', 'SELECT * FROM ledger_sessions WHERE source_id=?', (any_id,)),
            ('request', 'SELECT * FROM ledger_requests WHERE source_id=? LIMIT 1', (any_id,)),
            ('event', 'SELECT * FROM ledger_events WHERE source_id=? LIMIT 1', (any_id,)),
            ('error', 'SELECT * FROM ledger_errors WHERE source_id=? LIMIT 1', (any_id,)),
            ('charge', 'SELECT * FROM ledger_charges WHERE source_id=? ORDER BY version DESC LIMIT 1', (any_id,)),
            ('snapshot', 'SELECT * FROM ledger_snapshots WHERE source_id=?', (any_id,)),
        )
        for kind, sql, args in queries:
            with self.store.tx() as db:
                row = db.execute(sql, args).fetchone()
            if row is not None:
                rec = dict(row)
                return kind, rec
        with self.store.tx() as db:
            alias = db.execute('SELECT * FROM ledger_aliases WHERE alias_id=?',
                               (any_id,)).fetchone()
        if alias is not None:
            return self._lookup_record(alias['object_id'])
        return None

    def lookup(self, any_id):
        """Resolve any known local/external ID and attach its neighbours.

        Returns ``{'kind', 'object_id', 'record', 'related'}`` or None.
        ``related`` carries the session, request, errors, charges and timeline
        that matter for tracing an ID back to its source, cost and failures.
        """
        if any_id is None or any_id == '':
            return None
        found = self._lookup_record(any_id)
        if found is None:
            return None
        kind, rec = found
        if kind == 'session':
            oid = rec['session_id']; session_id = oid; request_id = None
        elif kind == 'request':
            oid = rec['request_id']; session_id = rec['session_id']; request_id = oid
        elif kind == 'event':
            oid = rec['event_id']; session_id = rec['session_id']; request_id = rec['request_id']
        elif kind == 'error':
            oid = rec['error_id']; session_id = rec['session_id']; request_id = rec['request_id']
        elif kind == 'judgment':
            oid = rec['judgment_id']; session_id = rec['session_id']; request_id = None
        elif kind == 'charge':
            oid = rec['charge_id']; session_id = rec['session_id']; request_id = rec['request_id']
        else:  # snapshot
            oid = rec['snapshot_id']; session_id = rec['session_id']; request_id = None
        related = {}
        if session_id:
            related['session'] = self.session(session_id)
            related['requests'] = self.requests(session_id=session_id, limit=100)
            related['errors'] = self.errors(session_id=session_id, limit=100)
            related['charges'] = self.charges(session_id=session_id, limit=100)
            related['events'] = self.timeline(session_id, limit=200)
        if request_id:
            related['request'] = self.request(request_id)
        return {'kind': kind, 'object_id': oid, 'record': rec, 'related': related}

    def add_alias(self, alias_id, kind, object_id, source=''):
        """Map an arbitrary external-safe ID to a ledger object for lookup()."""
        with self.store.tx() as db:
            db.execute('INSERT OR REPLACE INTO ledger_aliases '
                       '(alias_id, kind, object_id, source, created_at) '
                       'VALUES (?,?,?,?,?)',
                       (alias_id, kind, object_id, source, now_ns()))
        return alias_id

    def counts(self):
        with self.store.tx() as db:
            return {t.replace('ledger_', ''): db.execute(
                'SELECT COUNT(*) FROM ' + t).fetchone()[0] for t in _TABLES}

    def export(self, session_id=None, limit=1000):
        """Redacted, JSON-ready view; safe to ship for debugging."""
        with self.store.tx() as db:
            def fetch(table, key=None):
                if key and session_id is not None:
                    sql = 'SELECT * FROM %s WHERE %s=? ORDER BY rowid LIMIT ?' % (table, key)
                    return [dict(r) for r in db.execute(sql, (session_id, limit)).fetchall()]
                sql = 'SELECT * FROM %s ORDER BY rowid LIMIT ?' % table
                return [dict(r) for r in db.execute(sql, (limit,)).fetchall()]
            if session_id is not None:
                s = db.execute('SELECT * FROM ledger_sessions WHERE session_id=?',
                               (session_id,)).fetchone()
                if s is None:
                    raise ValueError('unknown_session')
                sessions = [dict(s)]
                requests = fetch('ledger_requests', 'session_id')
                events = fetch('ledger_events', 'session_id')
                errors = fetch('ledger_errors', 'session_id')
                charges = fetch('ledger_charges', 'session_id')
                judgments = fetch('ledger_judgments', 'session_id')
                snapshots = fetch('ledger_snapshots', 'session_id')
            else:
                sessions = fetch('ledger_sessions')
                requests = fetch('ledger_requests')
                events = fetch('ledger_events')
                errors = fetch('ledger_errors')
                charges = fetch('ledger_charges')
                judgments = fetch('ledger_judgments')
                snapshots = fetch('ledger_snapshots')
        return redact({
            'format': 'relay-ledger-v1',
            'exported_at': now_ns(),
            'sessions': sessions,
            'requests': requests,
            'events': events,
            'errors': errors,
            'charges': charges,
            'judgments': judgments,
            'snapshots': snapshots,
        })
