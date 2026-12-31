"""Small, reconnectable controller snapshots over a local Store.

Call ensure(store) at startup, or let the first wait initialize an older store.
Triggers advance one revision per run in the writer's own transaction. They
retain no payload or history. A cursor acknowledges the whole snapshot, even
when the caller needs to fetch additional details because it was truncated.
"""
from contextlib import contextmanager
import json
import os
import re
import stat
import time

from . import coordination, gateway, notices


_LIMIT = 50
_WINDOW = 1024
_POLL = 0.2
_FILE_LIMIT = 64 * 1024
_ACTIONABLE = ('waiting', 'paused', 'failed', 'cancelled', 'blocked', 'stopped', 'handoff_ready')
_REVIEW = "stage IN ('review','correction') AND status IN ('pending','claimed')"
_INTERRUPTED = "state IN ('paused', 'queued')"

# All inputs to the trigger builder are local SQL constants. Check both sides
# of updates so that closing, moving or removing an item also wakes observers.
def _triggers():
    sources = (
        ('jobs', ('name', 'state', 'session', 'reason'), '1'),
        ('coord_stages', ('stage_id', 'task', 'stage', 'status', 'version'),
         "@.stage IN ('review','correction') AND @.status IN ('pending','claimed')"),
        ('task_interruptions', ('name', 'reason', 'retries', 'retry_limit', 'next_at'),
         f'EXISTS (SELECT 1 FROM jobs WHERE run=@.run AND name=@.name AND {_INTERRUPTED})'),
    )
    for table, fields, visible in sources:
        changed = ' OR '.join(f'OLD.{field} IS NOT NEW.{field}' for field in ('run', *fields))
        if table == 'jobs':
            changed += f' OR (NEW.state IN {_ACTIONABLE} AND OLD.version IS NOT NEW.version)'
        old = visible.replace('@', 'OLD')
        new = visible.replace('@', 'NEW')
        for operation, condition, row in (
            ('insert', new, 'NEW'),
            ('delete', old, 'OLD'),
            ('update', f'({old} OR {new}) AND ({changed})', 'NEW'),
        ):
            name = f'relay_event_{table}_{operation}'
            # Store keys are normally immutable. Also invalidate the old run
            # if an administrative update moves a row between runs.
            move = ''
            if operation == 'update':
                move = """UPDATE relay_event_revisions SET seq=seq+1
                          WHERE run=OLD.run AND OLD.run IS NOT NEW.run;"""
            yield name, f"""
                CREATE TRIGGER {name} AFTER {operation} ON {table} WHEN {condition}
                BEGIN
                  INSERT INTO relay_event_revisions(run,seq) VALUES ({row}.run,1)
                    ON CONFLICT(run) DO UPDATE SET seq=seq+1;
                  {move}
                END"""


_TRIGGERS = dict(_triggers())
_OBJECTS = {'relay_event_revisions', 'relay_event_reviews_v1', *_TRIGGERS}


def _ready(sql):
    return _OBJECTS.issubset(row[0] for row in sql.execute(
        "SELECT name FROM sqlite_master WHERE name GLOB 'relay_event_*'"))


def _install(sql):
    # The versioned index doubles as a migration marker. Rebuild our triggers
    # and invalidate pre-upgrade cursors if the installation was incomplete.
    sql.execute("""CREATE TABLE IF NOT EXISTS relay_event_revisions(
        run TEXT PRIMARY KEY, seq INTEGER NOT NULL,
        generation TEXT NOT NULL DEFAULT (hex(randomblob(16)))
    ) WITHOUT ROWID""")
    sql.execute(f"""CREATE INDEX IF NOT EXISTS relay_event_reviews_v1
                    ON coord_stages(run,created_at) WHERE {_REVIEW}""")
    sql.execute('UPDATE relay_event_revisions SET generation=hex(randomblob(16))')
    sql.execute("""INSERT OR IGNORE INTO relay_event_revisions(run,seq)
                   SELECT DISTINCT run,0 FROM jobs""")
    for name, statement in _TRIGGERS.items():
        sql.execute(f'DROP TRIGGER IF EXISTS {name}')
        sql.execute(statement)


@contextmanager
def _reader(db):
    with coordination._reader(db) as sql:
        if not _ready(sql):
            with db.tx() as writer:
                if not _ready(writer):
                    _install(writer)
        yield sql


def ensure(db):
    """Idempotently initialize coordination and event tracking on a Store."""
    with _reader(db):
        pass


def _cursor(run, generation, seq, stamp):
    check = coordination.digest([run, generation, seq, stamp])
    return f'v1.{seq:x}.{stamp}.{check}'


def _reason(cursor, run, generation, seq, stamp):
    if cursor is None:
        return 'snapshot'
    if not isinstance(cursor, str) or not re.fullmatch(
            r'v1\.[0-9a-f]{1,16}\.[0-9a-f]{24}\.[0-9a-f]{24}', cursor):
        return 'resync'
    _, counter, previous, _ = cursor.split('.')
    acknowledged = int(counter, 16)
    if not 0 <= seq - acknowledged <= _WINDOW or (
            cursor != _cursor(run, generation, acknowledged, previous)):
        return 'resync'
    if (seq, stamp) != (acknowledged, previous):
        return 'change'
    return None


def _code(value):
    """Reasons and integration states are short codes, never diagnostic text."""
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,96}', value):
        return ''
    try:
        gateway.check_text(value)
    except gateway.Blocked:
        return ''
    return value


_ABSENT = (coordination.digest(None), {}, False)


def _integration(root, run, previous):
    """Watch replacements as well as writes. Never follow a run or file link."""
    try:
        folder = os.open(root / run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open('integration.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=folder)
        finally:
            os.close(folder)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return _ABSENT
            stamp = coordination.digest([info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns])
            if stamp == previous[0]:
                return previous
            data = source.read(_FILE_LIMIT + 1)
    except OSError:
        return _ABSENT
    if len(data) > _FILE_LIMIT:
        return stamp, {}, True
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        return stamp, {}, False
    state = payload.get('state') if isinstance(payload, dict) else None
    code = _code(state)
    return stamp, {'state': code} if code else {}, bool(state and not code)


_QUERIES = {
    'jobs': f"""SELECT name,state,session,substr(reason,1,97) AS reason,
                       CASE WHEN state IN {_ACTIONABLE} THEN version END AS version
                FROM jobs WHERE run=? ORDER BY rowid LIMIT ?""",
    'reviews': f"""SELECT task,stage_id,stage,status,version,session FROM coord_stages
                   WHERE run=? AND {_REVIEW} ORDER BY created_at DESC,rowid DESC LIMIT ?""",
    'interruptions': f"""SELECT j.name,
                         CASE j.state WHEN 'paused' THEN 'paused' ELSE 'retrying' END AS state,
                         substr(i.reason,1,97) AS reason,i.retries,i.retry_limit AS "limit",i.next_at
                         FROM jobs j JOIN task_interruptions i USING(run,name)
                         WHERE j.run=? AND j.{_INTERRUPTED} ORDER BY j.rowid LIMIT ?""",
}


def _summaries(sql, run, integration):
    _, state, truncated = integration
    result = {'integration': dict(state)}
    for kind, query in _QUERIES.items():
        items = [dict(row) for row in sql.execute(query, (run, _LIMIT + 1))]
        if len(items) > _LIMIT:
            items.pop()
            truncated = True
        for item in items:
            if kind == 'jobs' and item['version'] is None:
                del item['version']
            if 'reason' in item:
                raw = item['reason'] or ''
                item['reason'] = _code(raw)
                if item['reason'] != raw:
                    truncated = True
        result[kind] = items
    if truncated:
        result['truncated'] = True
    pending = notices.pending(sql, run, _LIMIT)
    if pending:
        result['notices'] = pending
        total = sql.execute(
            'SELECT COUNT(*) FROM relay_notices WHERE run=? AND ack_at IS NULL',
            (run,)).fetchone()[0]
        if total > len(pending):
            result['notice_truncated'] = True
    return result


def wait_event(db, run, cursor=None, seconds=30):
    """Return a snapshot now, or wait for a semantic change since cursor.

    Malformed, foreign, future and expired cursors get a fresh resync. Changes
    are coalesced. The current summary is returned even on a timeout.
    """
    if not isinstance(run, str) or run in ('', '.', '..') or '/' in run or '\0' in run:
        raise ValueError('unknown_run')
    end = time.monotonic() + max(0.0, float(seconds))
    with _reader(db) as sql:
        if not sql.execute('SELECT 1 FROM jobs WHERE run=? LIMIT 1', (run,)).fetchone():
            raise ValueError('unknown_run')
        integration = _ABSENT
        while True:
            integration = _integration(db.root, run, integration)
            # Pin the revision and all returned rows to one SQLite snapshot.
            # Never hold that snapshot across a filesystem read or a sleep.
            with sql:
                sql.execute('BEGIN')
                head = sql.execute('SELECT generation,seq FROM relay_event_revisions WHERE run=?',
                                   (run,)).fetchone()
                if head is None:
                    raise ValueError('unknown_run')
                generation, seq = head
                reason = _reason(cursor, run, generation, seq, integration[0])
                remaining = end - time.monotonic()
                if reason or remaining <= 0:
                    result = _summaries(sql, run, integration)
                    result.update(run=run, reason=reason or 'timeout',
                                  cursor=_cursor(run, generation, seq, integration[0]))
                    return result
            time.sleep(min(remaining, _POLL))
