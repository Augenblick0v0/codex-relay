"""Match visible Pirten verdicts to completed local sessions, never to account deltas.

Only normalized counters, times and closed-vocabulary codes cross the browser
boundary. The quality page currently shows no per-thread ID. Both sides of a
(recording minute, assistant turns) match must therefore be unique. A record
updated after settlement needs additional evidence from the delivered turns.
"""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import time

from . import ledger

DEFAULT_MINUTES = 5
WINDOW = 7 * 86400
FINAL = ('passed', 'failed', 'excluded')
WAITING = ('pending', 'unmatched', 'ambiguous', 'error')
PHASES = ('', 'check', 'cooling', 'confirmation', 'unused', 'delivered', 'confirmed')
REASONS = {'': '', 'no_reasoning': '本步模型未思考（不计入通过率）',
           'user_turns': '用户轮数不足', 'assistant_turns': '助手轮数不足',
           'turns': '轮数不足', 'tools': '工具调用不足', 'instructions': '系统指令不足',
           'reasoning_incomplete': '思考设置或回复信息不完整',
           'restricted_material': '平台标记了受限材料，请停止外发并核查', 'secret': '泄露密钥'}


def _count(n):
    return type(n) is int and 0 <= n <= 9999


def _stamp(n):
    return type(n) is int and 0 < n <= 253402300799


def normalize(rows, observed):
    """Return a bounded whitelist or None if the detail view was not verified."""
    if type(rows) is not list or len(rows) > 200:
        return None
    clean = []
    for row in rows:
        if type(row) is not dict:
            return None
        state, stamp = row.get('state'), row.get('recorded_at')
        users, replies = row.get('user_turns'), row.get('assistant_turns')
        phase, reason, settled = row.get('phase', ''), row.get('reason', ''), row.get('settled_at')
        if (state not in (*FINAL, 'pending') or not _stamp(stamp) or stamp % 60 or stamp > observed
                or not _count(users) or not _count(replies) or phase not in PHASES
                or not isinstance(reason, str) or reason not in REASONS
                or (reason and state not in ('failed', 'excluded'))
                or (settled is not None and (not _stamp(settled) or settled % 60
                                             or settled > observed
                                             or (settled < stamp and (state not in FINAL
                                                 or stamp - settled > WINDOW))))):
            return None
        clean.append(dict(state=state, recorded_at=stamp, user_turns=users,
                          assistant_turns=replies, phase=phase, settled_at=settled, reason=reason))
    return clean


def _resume_link(meta):
    """The explicit ``meta.resume_from`` marker, or None.  Never guess a link."""
    try:
        value = json.loads(meta)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    link = value.get('resume_from')
    return link if isinstance(link, str) and link else None


def _resume_chain(sql, tail):
    """The complete ordered resume chain ending at *tail*, or None.

    Every link must be explicit and agree with the ordinary next-attempt
    column: meta.resume_from names the predecessor that predecessor_id also
    names, ordinals are adjacent, and run/task/thread stay the same all the
    way to the root.  A handoff has no meta marker and stays independent.
    """
    if tail['state'] in ('running', 'waiting') or not tail['thread_id']:
        return None
    members = [tail]
    seen = {tail['session_id']}
    current = tail
    while True:
        link = _resume_link(current['meta'])
        if link is None:
            break
        if current['predecessor_id'] != link:
            return None
        prev = sql.execute('SELECT * FROM ledger_sessions WHERE session_id=?',
                           (link,)).fetchone()
        if prev is None or prev['session_id'] in seen:
            return None
        if (prev['run'] != current['run'] or prev['task'] != current['task']
                or prev['ordinal'] != current['ordinal'] - 1
                or prev['thread_id'] != current['thread_id']):
            return None
        if prev['state'] in ('running', 'waiting') or not prev['ended_at']:
            return None
        members.append(prev)
        seen.add(prev['session_id'])
        current = prev
    if len(members) < 2:
        return None
    members.reverse()
    return members


def _resume_sample(sql, members):
    """(recording minute, expected turns) for the whole chain, at its tail.

    An undelivered response from a previous segment never became part of the
    restored history. The tail's final 200 still identifies a recorded input,
    even when that final response could not be delivered locally.
    """
    ids = [row['session_id'] for row in members]
    marks = ','.join('?' for _ in ids)
    tail = ids[-1]
    row = sql.execute(f"""SELECT COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN r.session_id=? THEN 1 ELSE 0 END),0) AS tail_count,
            MAX(CASE WHEN r.session_id=? THEN r.ended_at END) AS tail_last
        FROM ledger_requests r WHERE r.session_id IN ({marks})
          AND (r.session_id=? OR r.delivered=1)
          AND r.sent=1 AND r.upstream_status=200 AND r.ended_at>0
          AND CASE WHEN json_valid(r.meta) THEN json_extract(r.meta,'$.provider') END='text'""",
        (tail, tail, *ids, tail)).fetchone()
    if not row['tail_count']:
        return None
    return row['tail_last']//60000000000*60, row['total']-1


def _resume_chains(sql, now):
    """Valid resume chains ending in the current discovery window.

    The ordinary no-resume path only adds one indexed range scan and decodes
    no request history.  Sessions that fail any link check are simply left to
    the original one-session logic.
    """
    rows = sql.execute("""SELECT s.* FROM ledger_sessions s INDEXED BY ledger_sessions_ended
        WHERE s.ended_at>? AND s.ended_at<=? AND s.state NOT IN ('running','waiting')
          AND CASE WHEN json_valid(s.meta)
                   THEN json_extract(s.meta,'$.resume_from') END IS NOT NULL
        ORDER BY s.ended_at""", (int((now-WINDOW)*1e9), int(now*1e9))).fetchall()
    chains = []
    for tail in rows:
        members = _resume_chain(sql, tail)
        if members is None:
            continue
        sample = _resume_sample(sql, members)
        if sample is None:  # the new segment had no success: do not merge
            continue
        chains.append((members, sample[0], sample[1]))
    # Include already graded tails in coverage: their predecessors must not
    # return on the next scan. A three-part thread also produces a two-part
    # prefix. Only its latest successful segment owns a queue entry.
    earlier = {m['session_id'] for group, _, _ in chains for m in group[:-1]}
    return [chain for chain in chains if chain[0][-1]['session_id'] not in earlier]


def _apply_resume_chain(sql, members, minute, expected):
    """Move the chain's queue entry to its tail without erasing history."""
    ids = [row['session_id'] for row in members]
    tail = ids[-1]
    marks = ','.join('?' for _ in ids)
    existing = {row['session_id']: row for row in sql.execute(
        f'SELECT session_id,state,minute,expected FROM judgment_checks '
        f'WHERE session_id IN ({marks})', ids)}
    # Earlier non-terminal queue entries for the same chain leave the queue.
    # Terminal checks and ledger_judgments are history and are never deleted.
    for sid in ids[:-1]:
        row = existing.get(sid)
        if row is not None and row['state'] in WAITING:
            sql.execute('DELETE FROM judgment_checks WHERE session_id=?', (sid,))
    if members[-1]['platform_status'] not in ('', 'pending', 'pending_sync'):
        return
    row = existing.get(tail)
    if row is not None:
        if row['state'] not in WAITING:
            return
        if (row['minute'], row['expected']) == (minute, expected):
            return
        sql.execute('DELETE FROM judgment_checks WHERE session_id=?', (tail,))
    sql.execute("""INSERT INTO judgment_checks(session_id, ended_at, minute, expected)
        VALUES (?,?,?,?)""", (tail, members[-1]['ended_at']//1000000000, minute, expected))


def discover(sql, now):
    """Backfill the same queue after upgrade/restart and after ordinary exit.

    Called by the scheduler, never by web readers and never on the worker's
    critical path. Session verification can finish minutes after the last
    model response. Use the last *upstream* success for the recording minute.
    Linked segments are one local candidate for matching. The platform may
    split or count them differently; an exact unique match is still required.
    """
    sql.execute("""CREATE TABLE IF NOT EXISTS judgment_checks (
        session_id TEXT PRIMARY KEY, ended_at INTEGER NOT NULL,
        minute INTEGER NOT NULL, expected INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', checked_at INTEGER,
        recorded_at INTEGER, user_turns INTEGER, assistant_turns INTEGER,
        settled_at INTEGER, phase TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '')""")
    sql.execute("""CREATE TABLE IF NOT EXISTS judgment_hints (
        session_id TEXT PRIMARY KEY REFERENCES judgment_checks(session_id) ON DELETE CASCADE,
        observed INTEGER NOT NULL, recorded INTEGER NOT NULL, replies INTEGER NOT NULL,
        expected INTEGER NOT NULL)""")
    sql.execute('CREATE INDEX IF NOT EXISTS judgment_by_minute ON judgment_checks(minute,expected)')
    sql.execute('CREATE INDEX IF NOT EXISTS judgment_by_state ON judgment_checks(state,ended_at)')
    sql.execute('CREATE INDEX IF NOT EXISTS ledger_sessions_ended ON ledger_sessions(ended_at)')
    # Start with recent, untracked sessions. CROSS JOIN fixes the SQLite
    # loop order so idle scans never decode the entire request history.
    # Old main_codex experiments, local checks and HTTP failures do not count.
    # In the observed Pirten view N calls show N-1 prior assistant turns.
    chains = _resume_chains(sql, now)
    covered = sorted({row['session_id'] for members, _, _ in chains for row in members})
    statement = """INSERT OR IGNORE INTO judgment_checks(session_id, ended_at, minute, expected)
        SELECT s.session_id, s.ended_at/1000000000,
               MAX(r.ended_at)/60000000000*60, COUNT(*)-1
        FROM ledger_sessions s INDEXED BY ledger_sessions_ended
        CROSS JOIN ledger_requests r ON r.session_id=s.session_id
        WHERE s.ended_at>? AND s.ended_at<=? AND s.state NOT IN ('running','waiting')
          AND NOT EXISTS(SELECT 1 FROM judgment_checks c WHERE c.session_id=s.session_id)
          AND s.platform_status IN ('','pending','pending_sync')"""
    arguments = [int((now-WINDOW)*1e9), int(now*1e9)]
    if covered:
        # A valid chain is one sample at its tail; its members must not get
        # the old per-session entries back on later discover calls.
        statement += ' AND s.session_id NOT IN (SELECT value FROM json_each(?))'
        arguments.append(json.dumps(covered))
    statement += """
          AND r.sent=1 AND r.upstream_status=200 AND r.ended_at>0
          AND CASE WHEN json_valid(r.meta) THEN json_extract(r.meta,'$.provider') END='text'
        GROUP BY s.session_id"""
    sql.execute(statement, arguments)
    for members, minute, expected in chains:
        _apply_resume_chain(sql, members, minute, expected)
    sql.execute("""UPDATE judgment_checks SET state='expired'
        WHERE ended_at<=? AND state IN ('pending','unmatched','ambiguous','error')""",
                (int(now)-WINDOW,))


def schedule(sql, minutes, now):
    """Number pending and earliest due time in seconds. Inert for old stores."""
    if not ledger._has_table(sql, 'judgment_checks'):
        return 0, None
    count, first = sql.execute("""SELECT COUNT(*),
        MIN(CASE WHEN COALESCE(checked_at,ended_at)+? < ended_at+?
                 THEN COALESCE(checked_at,ended_at) END)
        FROM judgment_checks WHERE state IN ('pending','unmatched','ambiguous','error')
        AND ended_at>?""", (minutes*60, WINDOW, int(now)-WINDOW)).fetchone()
    return count, first + minutes*60 if first and minutes else None


def failed(sql, started):
    """A missing page is never a rejection or a reason to erase a prior grade."""
    sql.execute("""UPDATE judgment_checks SET state='error',checked_at=?
        WHERE state IN ('pending','unmatched','ambiguous','error') AND ended_at<=?
        AND (checked_at IS NULL OR checked_at<?)""", (started, started, started))


def _matches_settled_input(sql, check, entry):
    """Require an exact, independently dated input in a verified thread.

    Pirten can update the recording minute even when its counters refer to
    an earlier settlement. Never search a range of possible turn counts.
    Accept only the final verified reasoning step when all subsequent replies
    have explicitly zero reasoning usage and belong to a new turn.
    """
    settled = entry['settled_at']
    if (entry['state'] not in FINAL or settled is None or settled >= check['minute']
            or entry['assistant_turns'] >= check['expected']):
        return False
    tail = sql.execute('SELECT * FROM ledger_sessions WHERE session_id=?',
                       (check['session_id'],)).fetchone()
    members = _resume_chain(sql, tail) if tail else None
    if not members:
        # A completed, standalone thread can also have a zero-reasoning
        # closing reply after settlement. Never downgrade a broken chain
        # to a standalone match or guess across a handoff.
        if (not tail or tail['state'] != 'done' or tail['ordinal'] != 1
                or tail['predecessor_id'] is not None or not tail['thread_id']):
            return False
        try:
            meta = json.loads(tail['meta'])
        except (TypeError, ValueError):
            return False
        if not isinstance(meta, dict) or 'resume_from' in meta:
            return False
        if sql.execute("""SELECT 1 FROM ledger_sessions WHERE thread_id=? AND session_id<>?
                          LIMIT 1""", (tail['thread_id'], tail['session_id'])).fetchone():
            return False
        if sql.execute("""SELECT 1 FROM ledger_requests WHERE session_id=? AND
                         (sent<>1 OR delivered<>1 OR local_status IS NOT 200 OR upstream_status IS NOT 200)
                         LIMIT 1""", (tail['session_id'],)).fetchone():
            return False
        members = [tail]
    ids = [m['session_id'] for m in members]
    requests = sql.execute("""SELECT r.session_id,r.turn_id,r.ended_at,r.usage_verified,
                r.reasoning_tokens,r.has_output,r.terminal
            FROM ledger_requests r JOIN ledger_sessions s USING(session_id)
            WHERE r.session_id IN (SELECT value FROM json_each(?))
              AND r.sent=1 AND r.upstream_status=200 AND r.delivered=1
              AND CASE WHEN json_valid(r.meta) THEN json_extract(r.meta,'$.provider') END='text'
            ORDER BY s.ordinal,r.ordinal""", (json.dumps(ids),)).fetchall()
    if len(requests) != check['expected'] + 1 or any(
            not r['turn_id'] or not r['usage_verified'] or not r['has_output']
            or r['terminal'] != 'complete' or not r['ended_at'] for r in requests):
        return False
    index = entry['assistant_turns']
    step = requests[index]
    earlier_turns = {r['turn_id'] for r in requests[:index+1]}
    # The isolated Codex client includes one environment user message before
    # the first turn. These are platform counters, not verified human replies.
    return (step['session_id'] == tail['session_id']
            and step['ended_at']//60000000000*60 == settled
            and (step['reasoning_tokens'] or 0) > 0
            and len(earlier_turns) + 1 == entry['user_turns']
            and requests[-1]['ended_at']//60000000000*60 == check['minute']
            and all(r['reasoning_tokens'] == 0 and r['turn_id'] not in earlier_turns
                    and r['ended_at'] > step['ended_at'] for r in requests[index+1:]))


def _record(sql, sid, entry, observed, match):
    source = 'pirten:' + sid
    last = sql.execute('SELECT version,result,reason FROM ledger_judgments WHERE source_id=? '
                       'ORDER BY version DESC LIMIT 1', (source,)).fetchone()
    result = entry['state']
    reason = REASONS[entry['reason']]
    if last and (last['result'], last['reason']) == (result, reason):
        return
    # The page labels the second timestamp "settlement", not grading time.
    # Keep it as evidence, and timestamp the ledger event at observation.
    jid = ledger.insert_judgment(
        sql, source, version=last['version']+1 if last else 1, session_id=sid,
        result=result, passed=None if result == 'excluded' else result == 'passed',
        reason=reason, state='excluded' if result == 'excluded' else 'active',
        at=observed*1_000_000_000,
        meta=dict(entry, source='pirten_profile', match=match))
    sql.execute('UPDATE ledger_sessions SET platform_status=?,judgment_id=? WHERE session_id=?',
                (result, jid, sid))
    if entry['reason'] == 'reasoning_incomplete' and ledger._has_table(sql, 'relay_notices'):
        from . import notices
        run, task = notices._run_task(sql, sid)
        notices.judgment(sql, code=entry['reason'], stage='platform_verdict', run=run, task=task, session_id=sid,
                         message=reason, action='核对思考设置与原始历史，引用损坏时不要续接', at=observed)


def _hint(sql, check, by_minute, minute_count, observed):
    # A separately recorded reasoning step is a clue only. Never promote it
    # into a platform verdict, budget decision or scheduling input.
    minute = check['minute'] - 60
    rows = by_minute.get(minute, ())
    if (len(rows) != 1 or minute_count[minute] or by_minute.get(check['minute'])
            or minute_count[check['minute']] != 1):
        return
    row = rows[0]
    if row['assistant_turns'] >= check['expected'] or row['settled_at'] not in (None, minute):
        return
    if _matches_settled_input(sql, check, dict(row, settled_at=minute)):
        sql.execute('INSERT OR REPLACE INTO judgment_hints VALUES (?,?,?,?,?)',
                    (check['session_id'], observed, minute, row['assistant_turns'], check['expected']))


def reconcile(sql, rows, started, observed):
    """Apply a single stable, sanitized view inside the account lease transaction."""
    visible = defaultdict(list)
    by_minute = defaultdict(list)
    for item in rows:
        visible[(item['recorded_at'], item['assistant_turns'])].append(item)
        by_minute[item['recorded_at']].append(item)
    # Include already matched sessions in collision detection. An unrelated
    # later refresh may report a regrade, but an absent row cannot undo one.
    local = defaultdict(list)
    minute_count = defaultdict(int)
    for r in sql.execute("""SELECT session_id,minute,expected,state,checked_at,ended_at,reason,recorded_at,assistant_turns
            FROM judgment_checks WHERE state IN ('pending','unmatched','ambiguous','error')
            OR minute>=?""", (min((k[0] for k in visible), default=started),)):
        local[r['minute'], r['expected']].append(r)
        minute_count[r['minute']] += 1
    for key, checks in local.items():
        entries = visible.get(key, ())
        match = 'minute_turns'
        # For a shifted settlement both sides must be unique across the
        # entire minute, including other sessions and already graded rows.
        minute = key[0]
        shifted = any(e['settled_at'] is not None and e['settled_at'] < minute
                      for e in by_minute[minute])
        collision = shifted and (minute_count[minute] != 1 or len(by_minute[minute]) != 1)
        if shifted and not collision and not entries:
            if _matches_settled_input(sql, checks[0], by_minute[minute][0]):
                entries = by_minute[minute]
                match = 'settlement_turns'
        for check in checks:
            sid = check['session_id']
            if check['ended_at'] > started or (check['checked_at'] or 0) >= observed:
                continue
            prior = check['state'] in FINAL
            sql.execute('DELETE FROM judgment_hints WHERE session_id=?', (sid,))
            if collision or len(checks) != 1 or len(entries) != 1:
                if not prior and check['state'] != 'expired':
                    state = 'ambiguous' if collision or len(checks) > 1 or entries else 'unmatched'
                    if state == 'unmatched':
                        _hint(sql, check, by_minute, minute_count, observed)
                    sql.execute('UPDATE judgment_checks SET state=?,checked_at=? WHERE session_id=?',
                                (state, observed, sid))
                continue
            entry = entries[0]
            if entry['state'] in FINAL:
                if (not entry['reason'] and check['reason'] in REASONS and check['reason']
                        and all(check[k] == entry[k] for k in ('state','recorded_at','assistant_turns'))):
                    entry = dict(entry, reason=check['reason'])
                _record(sql, sid, entry, observed, match)
            elif prior or check['state'] == 'expired':
                continue
            sql.execute("""UPDATE judgment_checks SET state=:state,checked_at=:observed,
                recorded_at=:recorded_at,user_turns=:user_turns,assistant_turns=:assistant_turns,
                settled_at=:settled_at,phase=:phase,reason=:reason WHERE session_id=:sid""",
                        dict(entry, sid=sid, observed=observed))


def _read(root, query, args):
    uri = (Path(root)/'jobs.db').absolute().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as sql:
            sql.row_factory = sqlite3.Row
            if not ledger._has_table(sql, 'judgment_checks'):
                return []
            return sql.execute(query, args).fetchall()
    except sqlite3.Error:
        return []


def public_states(root, session_ids):
    """One read for a dashboard or MCP page. Never expose a raw browser field."""
    ids = list(dict.fromkeys(session_ids))
    if not ids:
        return {}
    marks = ','.join('?' for _ in ids)
    result = {}
    hints = {r['session_id']: r for r in _read(
        root, f'SELECT * FROM judgment_hints WHERE session_id IN ({marks})', ids)}
    for r in _read(root, f'SELECT * FROM judgment_checks WHERE session_id IN ({marks})', ids):
        state = r['state']
        if state not in (*FINAL, *WAITING, 'expired'):
            continue
        if state in WAITING and r['ended_at'] <= time.time()-WINDOW:
            state = 'expired'
        times = {k: r[k] if _stamp(r[k]) else None for k in ('checked_at','recorded_at','settled_at')}
        turns = {k: r[k] if _count(r[k]) else None for k in ('user_turns','assistant_turns')}
        match = None
        if times['recorded_at'] and state in (*FINAL, 'pending'):
            match = 'minute_turns' if r['expected'] == r['assistant_turns'] else 'settlement_turns'
        result[r['session_id']] = dict(
            state=state, **times, **turns, reason=REASONS.get(r['reason'], ''),
            phase=r['phase'] if r['phase'] in PHASES else '',
            match=match)
        hint = hints.get(r['session_id'])
        if (state == 'unmatched' and hint and hint['observed'] == r['checked_at']
                and hint['recorded'] == r['minute'] - 60 and _stamp(hint['recorded'])
                and _count(hint['replies']) and hint['expected'] == r['expected']
                and _count(hint['expected'])):
            result[r['session_id']]['candidate'] = dict(recorded_at=hint['recorded'],
                replies=hint['replies'], expected=hint['expected'])
    return result


def pending_rows(root, limit=50):
    return [dict(row) for row in _read(root, """SELECT session_id,state,checked_at
        FROM judgment_checks WHERE state IN ('pending','unmatched','ambiguous','error')
        AND ended_at>? ORDER BY ended_at DESC,session_id LIMIT ?""", (int(time.time())-WINDOW,limit))]
