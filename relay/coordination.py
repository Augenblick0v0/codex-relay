"""Main-controller review queue for T05.

The main Codex session (not the user) claims a pending review event through the
MCP tools exposed by :mod:`relay.cli`, reads scanned evidence, and answers with
one concrete instruction for the child session.  Everything is stored next to
the existing job queue so a reload or a reconnect keeps the state.

Design notes
------------
* A *stage* is one automatic intervention point of one child session:
  ``dispatch`` (first instruction), ``review`` (first review of a checkable
  result) and ``correction`` (a later round backed by new evidence).
* ``evidence_version`` is a digest of the scanned evidence.  Replayed events
  compute the same stage id and reuse the recorded answer; a new answer for
  the same stage is refused.
* Messages record generated/sent/delivered/failed times.  Answer text is
  stored together with its sha256 (the command summary); secrets are never
  stored because callers pass text through ``gateway.check_text`` first.
* Only a real, version-matched answer from the main controller is accepted
  here.  Human decisions stay on the existing ``question``/``answer`` path.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import html
import json
import sqlite3
import time

from . import gateway

STAGES = ('dispatch', 'review', 'correction')
OPEN_STATUS = ('pending', 'claimed', 'answered', 'sent')

# Check the schema on the connection that will read it. A Store can outlive a
# database replacement, and an empty coord_stages is a valid initialized queue.
_SCHEMA = (
    'coord_stages', 'coord_stages_open', 'coord_stages_session',
    'coord_messages', 'coord_messages_stage', 'coord_snapshots',
    'coord_snapshots_session', 'coord_successors', 'coord_claim_leases',
)

_DDL = """
CREATE TABLE IF NOT EXISTS coord_claim_leases (
  stage_id TEXT PRIMARY KEY, owner_digest TEXT NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS coord_stages (
  stage_id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  task TEXT NOT NULL,
  session_id TEXT NOT NULL,
  session INTEGER NOT NULL DEFAULT 0,
  stage TEXT NOT NULL,
  evidence_version TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  question TEXT NOT NULL DEFAULT '',
  evidence_json TEXT NOT NULL DEFAULT '{}',
  answer TEXT NOT NULL DEFAULT '',
  answer_actor TEXT NOT NULL DEFAULT '',
  answer_sha256 TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL DEFAULT 0,
  claimed_at INTEGER,
  answered_at INTEGER,
  delivered_at INTEGER
);
CREATE INDEX IF NOT EXISTS coord_stages_open ON coord_stages(status, created_at);
CREATE INDEX IF NOT EXISTS coord_stages_session ON coord_stages(session_id, stage);

CREATE TABLE IF NOT EXISTS coord_messages (
  message_id TEXT PRIMARY KEY,
  stage_id TEXT NOT NULL,
  run TEXT NOT NULL DEFAULT '',
  task TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  stage TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  body_sha256 TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'generated',
  detail TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL DEFAULT 0,
  sent_at INTEGER,
  delivered_at INTEGER,
  failed_at INTEGER
);
CREATE INDEX IF NOT EXISTS coord_messages_stage ON coord_messages(stage_id);

CREATE TABLE IF NOT EXISTS coord_snapshots (
  snapshot_id TEXT PRIMARY KEY,
  run TEXT NOT NULL,
  task TEXT NOT NULL,
  session_id TEXT NOT NULL,
  session INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS coord_snapshots_session ON coord_snapshots(session_id, created_at);

CREATE TABLE IF NOT EXISTS coord_successors (
  predecessor_session_id TEXT PRIMARY KEY,
  successor_session_id TEXT NOT NULL UNIQUE,
  run TEXT NOT NULL DEFAULT '',
  task TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL DEFAULT 0
);
"""


def _now():
    return int(time.time())


def digest(value):
    """Stable short digest for ids and evidence versions."""
    blob = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return hashlib.sha256(blob).hexdigest()[:24]


def _ready(sql):
    names = sql.execute("SELECT name FROM sqlite_master WHERE name GLOB 'coord_*'")
    return set(_SCHEMA).issubset(row[0] for row in names)


@contextmanager
def _reader(db):
    """Initialize once on demand, then read without Store.tx's writer lock."""
    with closing(sqlite3.connect(db.path, timeout=15)) as sql:
        sql.row_factory = sqlite3.Row
        sql.execute('PRAGMA query_only=ON')
        if not _ready(sql):
            with db.tx() as writer:
                if not _ready(writer):
                    # executescript would commit the lock before running DDL.
                    for statement in _DDL.split(';'):
                        if statement.strip():
                            writer.execute(statement)
        yield sql


def ensure(db):
    """Create the coordination tables if they are not there yet."""
    with _reader(db):
        pass


def _stage_out(row):
    if row is None:
        return None
    out = dict(row)
    try:
        out['evidence'] = json.loads(out.pop('evidence_json') or '{}')
    except ValueError:
        out['evidence'] = {}
    return out


def _message_out(row):
    return dict(row) if row is not None else None


def get_stage(db, stage_id):
    with _reader(db) as sql:
        return _stage_out(sql.execute('SELECT * FROM coord_stages WHERE stage_id=?',
                                      (stage_id,)).fetchone())


def get_message(db, stage_id):
    with db.tx() as sql:
        return _message_out(sql.execute(
            'SELECT * FROM coord_messages WHERE stage_id=? ORDER BY created_at DESC, rowid DESC '
            'LIMIT 1', (stage_id,)).fetchone())


def list_stages(db, run=None, task=None, session_id=None, stage=None, status=None, limit=50):
    """List stages newest first. ``status='open'`` means not yet delivered."""
    where, args = [], []
    if run is not None:
        where.append('run=?'); args.append(run)
    if task is not None:
        where.append('task=?'); args.append(task)
    if session_id is not None:
        where.append('session_id=?'); args.append(session_id)
    if stage is not None:
        where.append('stage=?'); args.append(stage)
    if status is not None:
        if status == 'open':
            where.append("status IN ('pending','claimed','answered','sent')")
        elif status == 'all':
            pass
        else:
            where.append('status=?'); args.append(status)
    sql = 'SELECT * FROM coord_stages'
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY created_at DESC, rowid DESC LIMIT ?'
    args.append(max(1, min(int(limit or 50), 200)))
    with _reader(db) as sqlite:
        return [_stage_out(r) for r in sqlite.execute(sql, args)]


def stage_for_session(db, session_id, stage='dispatch'):
    """Latest stage of one kind for a session, or None."""
    ensure(db)
    with db.tx() as sql:
        row = sql.execute('SELECT * FROM coord_stages WHERE session_id=? AND stage=? '
                          'ORDER BY rowid DESC LIMIT 1', (session_id, stage)).fetchone()
    return _stage_out(row)


def latest_review(db, session_id):
    """Latest review/correction stage of a session (the first review if only one)."""
    ensure(db)
    with db.tx() as sql:
        row = sql.execute("SELECT * FROM coord_stages WHERE session_id=? AND stage IN "
                          "('review','correction') ORDER BY rowid DESC LIMIT 1",
                          (session_id,)).fetchone()
    return _stage_out(row)


def evidence(spec, files=(), summary='', verify_exit=None, diffstat=None,
             symbols=None, extra=None):
    """Build the scanned evidence bundle used for review and handoff."""
    ev = {
        'goal': spec.get('goal', ''),
        'acceptance': spec.get('verify', ''),
        'write': list(spec.get('write', [])),
        'files': list(files or ()),
        'diffstat': diffstat or {},
        'symbols': list(symbols or ()),
        'verify_exit': verify_exit,
        'summary': (summary or '')[:1200],
    }
    if extra:
        ev.update(extra)
    return ev


def evidence_version(ev):
    return digest({k:v for k,v in ev.items() if k!="patch_ref"})


def record_dispatch(db, key, spec, body):
    """Record the first (auto) instruction for the session and its message.

    Idempotent per session: a replay returns the existing dispatch stage.
    """
    ensure(db)
    row = db.ledger.current_session(*key)
    sid = row['session_id']
    with db.tx() as sql:
        old = sql.execute("SELECT * FROM coord_stages WHERE session_id=? AND stage='dispatch' "
                          "ORDER BY rowid DESC LIMIT 1", (sid,)).fetchone()
        if old is not None:
            return _stage_out(old)
        ev = evidence(spec)
        evv = evidence_version(ev)
        stage_id = 'stg-' + digest([sid, 'dispatch', evv])
        now = _now()
        sql.execute('INSERT INTO coord_stages (stage_id,run,task,session_id,session,stage,'
                    'evidence_version,status,question,evidence_json,version,created_at,updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (stage_id, key[0], key[1], sid, int(row.get('ordinal') or 0), 'dispatch',
                     evv, 'pending', '', json.dumps(ev, ensure_ascii=False), 0, now, now))
        sql.execute('INSERT OR IGNORE INTO coord_messages (message_id,stage_id,run,task,session_id,'
                    'stage,actor,body,body_sha256,state,thread_id,created_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('msg-' + stage_id, stage_id, key[0], key[1], sid, 'dispatch', 'relay',
                     '', hashlib.sha256((body or '').encode()).hexdigest(), 'generated',
                     row.get('thread_id') or '', now))
    try:
        db.ledger.add_event(sid, 'dispatch', actor='relay', outcome='generated',
                            summary=stage_id, source_id='dispatch:' + stage_id,
                            meta={'stage_id': stage_id})
    except Exception:
        pass
    return get_stage(db, stage_id)


def open_review(db, key, stage, ev, question=''):
    """Insert (or reuse) a review/correction stage for the session's evidence.

    The same evidence always maps to the same stage id, so a repeated event
    reuses the previously recorded answer instead of creating a new request.
    """
    ensure(db)
    row = db.ledger.current_session(*key)
    sid = row['session_id']
    evv = evidence_version(ev)
    stage_id = 'stg-' + digest([sid, stage, evv])
    now = _now()
    with db.tx() as sql:
        old = sql.execute('SELECT * FROM coord_stages WHERE stage_id=?', (stage_id,)).fetchone()
        if old is not None:
            return _stage_out(old)
        sql.execute('INSERT INTO coord_stages (stage_id,run,task,session_id,session,stage,'
                    'evidence_version,status,question,evidence_json,version,created_at,updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (stage_id, key[0], key[1], sid, int(row.get('ordinal') or 0), stage,
                     evv, 'pending', question or '', json.dumps(ev, ensure_ascii=False), 0,
                     now, now))
    return get_stage(db, stage_id)


def _owner_digest(owner):
    if not isinstance(owner, str) or not 16 <= len(owner) <= 96 or not owner.isascii() or not owner.isalnum():
        raise ValueError('invalid_arguments')
    return hashlib.sha256(owner.encode()).hexdigest()


def claim_stage(db, stage_id=None, run=None, *, owner=None, version=None):
    """Main controller claims the oldest pending review (or one specific id)."""
    ensure(db)
    owner_key = _owner_digest(owner) if owner is not None else None
    if version is not None and (not stage_id or owner_key is None or type(version) is not int):
        raise ValueError('invalid_arguments')
    with db.tx() as sql:
        now = _now()
        if stage_id:
            row = sql.execute("SELECT * FROM coord_stages WHERE stage_id=? AND stage IN ('review','correction')",
                              (stage_id,)).fetchone()
            if not row or (run and row['run'] != run):
                return None
            if version is not None and row['version'] != version:
                raise ValueError('stale_version')
            if row['status'] == 'claimed' and version is not None:
                lease = sql.execute('SELECT * FROM coord_claim_leases WHERE stage_id=?', (stage_id,)).fetchone()
                if not lease or (lease['owner_digest'] != owner_key and lease['expires_at'] > now):
                    raise ValueError('review_owned')
            elif row['status'] != 'pending':
                return None
        else:
            args, where = [], "status='pending'"
            if run:
                where += ' AND run=?'; args.append(run)
            row = sql.execute('SELECT * FROM coord_stages WHERE ' + where +
                              " AND stage IN ('review','correction') "
                              'ORDER BY created_at, rowid LIMIT 1', args).fetchone()
        if row is None:
            return None
        if owner_key and not sql.execute("""SELECT 1 FROM jobs WHERE run=? AND name=? AND session=?
                                             AND state='running'""", (row['run'],row['task'],row['session'])).fetchone():
            raise ValueError('session_closed')
        sql.execute("UPDATE coord_stages SET status='claimed', claimed_at=?, updated_at=?, "
                    'version=version+1 WHERE stage_id=? AND version=?',
                    (now, now, row['stage_id'], row['version']))
        result = _stage_out(sql.execute('SELECT * FROM coord_stages WHERE stage_id=?',
                                         (row['stage_id'],)).fetchone())
        if owner_key:
            result['lease_until'] = now + 300
            sql.execute('INSERT OR REPLACE INTO coord_claim_leases VALUES(?,?,?)',
                        (row['stage_id'], owner_key, result['lease_until']))
        return result


def answer_stage(db, stage_id, version, text, thread_id=None, actor='main_codex', *, owner=None):
    """Record the main controller's instruction for one review stage.

    Refuses stale versions, wrong threads, cancelled sessions and a second
    contradictory answer.  A byte-identical replay is accepted idempotently.
    """
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 4000:
        raise ValueError('invalid_answer')
    gateway.check_text(text)
    ensure(db)
    sha = hashlib.sha256(text.encode()).hexdigest()
    with db.tx() as sql:
        row = sql.execute('SELECT * FROM coord_stages WHERE stage_id=?', (stage_id,)).fetchone()
        if row is None:
            raise ValueError('unknown_review')
        if row['stage'] not in ('review', 'correction'):
            raise ValueError('not_a_review')
        status = row['status']
        lease = sql.execute('SELECT * FROM coord_claim_leases WHERE stage_id=?', (stage_id,)).fetchone()
        if lease and (owner is None or lease['owner_digest'] != _owner_digest(owner)):
            raise ValueError('review_owned')
        if status in ('answered', 'sent', 'delivered'):
            if row['answer_sha256'] == sha and row['answer'] == text:
                out = _stage_out(row)
                out['duplicate'] = True
                return out
            raise ValueError('already_answered')
        if lease and lease['expires_at'] <= _now():
            raise ValueError('lease_expired')
        if type(version) is not int or row['version'] != version:
            raise ValueError('stale_version')
        if status not in ('pending', 'claimed'):
            raise ValueError('not_open')
        job = sql.execute('SELECT state,session FROM jobs WHERE run=? AND name=?',
                          (row['run'], row['task'])).fetchone()
        if not job or job['state']!='running' or job['session']!=row['session']:
            raise ValueError('session_closed')
        ledger = sql.execute('SELECT thread_id FROM ledger_sessions WHERE session_id=?',
                             (row['session_id'],)).fetchone()
        if thread_id is not None and ledger is not None:
            actual = ledger['thread_id'] or ''
            if actual and actual != thread_id:
                raise ValueError('wrong_thread')
        now = _now()
        changed = sql.execute(
            "UPDATE coord_stages SET status='answered', answer=?, answer_actor=?, "
            'answer_sha256=?, answered_at=?, updated_at=?, version=version+1 '
            "WHERE stage_id=? AND version=? AND status IN ('pending','claimed')",
            (text, actor, sha, now, now, stage_id, int(version))).rowcount
        if changed != 1:
            raise ValueError('stale_version')
        msg = ('msg-' + stage_id)
        old = sql.execute('SELECT * FROM coord_messages WHERE message_id=?', (msg,)).fetchone()
        if old is None:
            sql.execute('INSERT INTO coord_messages (message_id,stage_id,run,task,session_id,'
                        'stage,actor,body,body_sha256,state,thread_id,created_at) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                        (msg, stage_id, row['run'], row['task'], row['session_id'], row['stage'],
                         actor, text, sha, 'answered',
                         (ledger['thread_id'] or '') if ledger else '',
                         now))
        else:
            sql.execute('UPDATE coord_messages SET body=?, body_sha256=?, actor=?, state=?, '
                        'created_at=? WHERE message_id=?', (text, sha, actor, 'answered', now, msg))
        out = _stage_out(sql.execute('SELECT * FROM coord_stages WHERE stage_id=?',
                                     (stage_id,)).fetchone())
    # Ledger events are written after the state commit (own connection).
    try:
        db.ledger.add_event(row['session_id'], 'stage_feedback', actor=actor, outcome='answered',
                            summary=(stage_id + ' ' + text)[:200],
                            source_id='feedback:' + stage_id,
                            meta={'stage_id': stage_id, 'evidence_version': row['evidence_version'],
                                  'message_id': msg})
        db.ledger.add_event(row['session_id'], 'note', actor=actor, outcome='unknown',
                            summary='main controller usage not reported to Relay',
                            source_id='controller_usage:' + stage_id,
                            meta={'stage_id': stage_id})
    except Exception:
        pass
    return out


def mark_sent(db, stage_id, thread_id=None):
    """The message was written to the child's stdio (send time recorded)."""
    ensure(db)
    now = _now()
    with db.tx() as sql:
        row = sql.execute('SELECT * FROM coord_stages WHERE stage_id=?', (stage_id,)).fetchone()
        if row is None:
            return None
        if row['status'] in ('pending', 'claimed', 'answered'):
            sql.execute("UPDATE coord_stages SET status='sent', updated_at=? WHERE stage_id=?",
                        (now, stage_id))
        sql.execute("UPDATE coord_messages SET state='sent', sent_at=COALESCE(sent_at, ?) "
                    'WHERE stage_id=?', (now, stage_id))
        if thread_id:
            sql.execute('UPDATE coord_messages SET thread_id=? WHERE stage_id=?',
                        (thread_id, stage_id))
    return get_stage(db, stage_id)


def mark_delivered(db, stage_id):
    """The child finished the turn that followed the message: delivery confirmed."""
    ensure(db)
    now = _now()
    with db.tx() as sql:
        sql.execute("UPDATE coord_stages SET status='delivered', delivered_at=?, updated_at=? "
                    "WHERE stage_id=? AND status IN ('answered','sent','claimed','pending')",
                    (now, now, stage_id))
        sql.execute("UPDATE coord_messages SET state='delivered', "
                    'delivered_at=COALESCE(delivered_at, ?) WHERE stage_id=?', (now, stage_id))
    return get_stage(db, stage_id)


def mark_failed(db, stage_id, detail=''):
    ensure(db)
    now = _now()
    with db.tx() as sql:
        sql.execute("UPDATE coord_stages SET status='failed', reason=?, updated_at=? "
                    'WHERE stage_id=?', (str(detail)[:200], now, stage_id))
        sql.execute("UPDATE coord_messages SET state='failed', detail=?, "
                    'failed_at=? WHERE stage_id=?', (str(detail)[:200], now, stage_id))
    return get_stage(db, stage_id)


def mark_unknown(db, stage_id, detail=''):
    """Delivery could not be confirmed; do not resend blindly, reconcile first."""
    with db.tx() as sql:
        sql.execute("UPDATE coord_messages SET state='unknown', detail=? WHERE stage_id=?",
                    (str(detail)[:200], stage_id))
    return get_stage(db, stage_id)


def expire_unanswered(db, stage_id):
    """At the worker deadline serialize expiry with an arriving answer."""
    with db.tx() as sql:
        sql.execute("""UPDATE coord_stages SET status='expired',reason='review_timeout',
                       updated_at=?,version=version+1 WHERE stage_id=?
                       AND status IN ('pending','claimed')""", (_now(), stage_id))
        return _stage_out(sql.execute('SELECT * FROM coord_stages WHERE stage_id=?',
                                      (stage_id,)).fetchone())


def wait_for_answer(db, stage_id, timeout, abort=None, poll=0.05, job=None):
    """Block until the main controller answers the review or the wait ends.

    Returns {'status': 'answered'|'timeout'|'aborted', 'text': ...}.
    """
    end = time.monotonic() + max(0.0, float(timeout))
    interval = min(0.5, max(0.01, float(poll)))
    with _reader(db) as sql:
        while True:
            # Finish the SELECT before calling abort or sleeping. Each poll
            # sees new commits, even with SQLite's rollback journal.
            row = sql.execute('SELECT status, answer FROM coord_stages WHERE stage_id=?',
                              (stage_id,)).fetchone()
            if row is None:
                return {'status': 'missing', 'text': ''}
            if row['status'] in ('answered', 'sent', 'delivered'):
                return {'status': 'answered', 'text': row['answer']}
            if row['status'] in ('failed', 'skipped', 'expired'):
                return {'status': 'closed', 'text': '', 'reason': row['status']}
            if job is not None and sql.execute(
                    "SELECT 1 FROM jobs WHERE run=? AND name=? AND state='cancelled'", job).fetchone():
                return {'status': 'aborted', 'text': ''}
            if abort is not None and abort():
                return {'status': 'aborted', 'text': ''}
            remaining = end - time.monotonic()
            if remaining <= 0:
                return {'status': 'timeout', 'text': ''}
            time.sleep(min(interval, remaining))
            interval = min(0.5, interval * 2)


def save_snapshot(db, key, kind, payload):
    """Store a safe progress snapshot keyed by its content hash (idempotent)."""
    ensure(db)
    row = db.ledger.current_session(*key)
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    gateway.check_text(blob)
    sha = hashlib.sha256((kind + '\0' + blob).encode()).hexdigest()
    snapshot_id = 'snp-' + digest([row['session_id'], sha])[:20]
    with db.tx() as sql:
        sql.execute('INSERT OR IGNORE INTO coord_snapshots (snapshot_id,run,task,session_id,'
                    'session,kind,sha256,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                    (snapshot_id, key[0], key[1], row['session_id'],
                     int(row.get('ordinal') or 0), kind, sha, blob, _now()))
        out = sql.execute('SELECT * FROM coord_snapshots WHERE snapshot_id=?',
                          (snapshot_id,)).fetchone()
    result = dict(out)
    result['payload'] = json.loads(result.pop('payload_json') or '{}')
    return result


def latest_snapshot(db, session_id, kinds=None):
    ensure(db)
    sql = 'SELECT * FROM coord_snapshots WHERE session_id=?'
    args = [session_id]
    if kinds:
        sql += ' AND kind IN (%s)' % ','.join('?' * len(kinds))
        args.extend(kinds)
    sql += ' ORDER BY created_at DESC, rowid DESC LIMIT 1'
    with db.tx() as sqlite:
        row = sqlite.execute(sql, args).fetchone()
    if row is None:
        return None
    out = dict(row)
    out['payload'] = json.loads(out.pop('payload_json') or '{}')
    return out


def record_checkpoint(db, key, info):
    """Safe progress snapshot taken at the 60/75 call checkpoints."""
    payload = {'kind': 'checkpoint', 'calls': int(info.get('calls') or 0),
               'tokens': int(info.get('tokens') or 0), 'tools': int(info.get('tools') or 0),
               'note': 'automatic budget checkpoint; not a final report'}
    return save_snapshot(db, key, 'checkpoint', payload)


def bind_successor(db, predecessor_id, successor_id):
    """Record the single successor session of a handoff (at most one allowed)."""
    ensure(db)
    with db.tx() as sql:
        row = sql.execute('SELECT * FROM coord_successors WHERE predecessor_session_id=?',
                          (predecessor_id,)).fetchone()
        if row is not None:
            if row['successor_session_id'] == successor_id:
                return dict(row)
            raise ValueError('multiple_successor')
        sql.execute('INSERT INTO coord_successors (predecessor_session_id,successor_session_id,'
                    'created_at) VALUES (?,?,?)', (predecessor_id, successor_id, _now()))
    return {'predecessor_session_id': predecessor_id, 'successor_session_id': successor_id}


def successors(db, session_id):
    with db.tx() as sql:
        return [dict(r) for r in sql.execute(
            'SELECT * FROM coord_successors WHERE predecessor_session_id=?', (session_id,)).fetchall()]


def summary(db, run=None):
    """Small dashboard view: automatic interventions vs. real user replies."""
    where = ' WHERE run=?' if run else ''
    args = [run] if run else []
    with _reader(db) as sql:
        rows = sql.execute('SELECT stage,status,COUNT(*) AS n FROM coord_stages' + where +
                           ' GROUP BY stage,status', args).fetchall()
        stages = {}
        auto = 0
        for r in rows:
            bucket = stages.setdefault(r['stage'], {'total': 0, 'delivered': 0})
            bucket['total'] += r['n']
            if r['status'] in ('pending','claimed') and r['stage'] in ('review','correction'):
                bucket[r['status']] = r['n']
            if r['status'] == 'delivered':
                bucket['delivered'] += r['n']
                if r['stage'] in ('dispatch', 'review'):
                    auto += r['n']
        sessions = sql.execute('SELECT COUNT(DISTINCT session_id) AS n FROM coord_stages' +
                               where, args).fetchone()['n']
        jobs = sql.execute('SELECT COALESCE(SUM(humans),0) AS n FROM jobs' + where,
                           args).fetchone()['n']
        judged = sql.execute("SELECT COUNT(*) AS n FROM ledger_sessions WHERE platform_status "
                             "NOT IN ('','pending','pending_sync')" +
                             (' AND run=?' if run else ''),
                             args).fetchone()['n']
    return {'run': run, 'sessions': int(sessions), 'stages': stages,
            'auto_interventions': int(auto), 'auto_expected': 2 * int(sessions),
            'human_replies': int(jobs), 'platform': 'pending_sync' if int(judged) == 0
            else 'recorded'}


def review_page(db, run=None):
    """A self-contained read-only HTML page for checking review state."""
    rows = list_stages(db, run=run, status='all', limit=200)
    esc = html.escape
    body = ''.join(
        '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
            esc(r['stage']), esc(r['status']), esc(r['session_id'][-12:]),
            esc(r['evidence_version'][:12]), esc((r['question'] or r['answer'] or '')[:120]),
            esc(str(r['created_at'])))
        for r in rows)
    return ('<!doctype html><html lang="zh"><meta charset="utf-8">'
            '<title>Relay 复核状态</title><style>body{font:14px system-ui;padding:24px}'
            'table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px}'
            '</style><h1>Relay 主控复核状态</h1><p>只读页面 · 证据版本与送达时间见下。</p>'
            '<table><thead><tr><th>阶段</th><th>状态</th><th>会话</th><th>证据版本</th>'
            '<th>问题或指令</th><th>创建时间</th></tr></thead><tbody>' + body +
            '</tbody></table></html>')
