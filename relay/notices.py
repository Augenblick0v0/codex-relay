"""Durable, redacted notices for the main controller.

A notice is a short structured summary of something the main controller has
to know about: a transport fault, a task paused after its retry budget ran
out, an account sampling fault, or the recovery of one of them.  Notices are
stored in the local store so they survive a restart and can be read by
``codex-relay notices`` / the ``notices`` MCP tool.

Design rules
------------
* Every text field goes through ``ledger.scrub`` and is bounded.  Callers pass
  closed codes and their own messages; raw provider text, headers, keys and
  tool output must never be passed here.
* A fault is keyed by (run, task, stage, code).  Repeating the same fault
  while the latest notice for that key is still open merges into that row:
  ``count`` grows, ``last_at`` moves and the event revision wakes observers.
* A higher severity returns an acknowledged fault to the unacknowledged list
  and is flagged ``escalated`` - escalation always wakes the controller.
* Reading is not acknowledgement.  ``pending`` returns every unacknowledged
  notice on every call; only ``ack`` sets ``ack_at``.  An acknowledged open
  fault keeps merging silently.  Once a fault is recovered, a later episode
  starts a new notice.
* ``recover`` closes matching open faults and records one linked recovery
  notice per fault.  Recovery never rewrites the original cause.
"""

from contextlib import contextmanager
import json
import time

from .ledger import new_id, scrub

CATEGORIES = ('transport', 'delivery', 'isolation', 'account', 'judgment')
KINDS = ('fault', 'recovery', 'paused', 'retrying', 'sampling', 'judgment', 'isolation', 'note')
SEVERITIES = ('info', 'warning', 'critical')
_RANK = {'info': 0, 'warning': 1, 'critical': 2}
SEVERITY_RANK = _RANK

# Closed reasons that are by definition blocking/administrative.
_CRITICAL_CODES = frozenset((
    'invalid_api_key', 'account_suspended', 'insufficient_permissions',
    'model_not_allowed', 'region_not_supported', 'ip_not_allowed',
    'gateway_challenge', 'unsupported_client', 'needs_interactive_login',
    'page_not_verified',
))

# Names documented in the plan and reused by later tasks (isolation is wired
# by the isolation task through notify()); keeping the constants here means
# the vocabulary never drifts.
FILTERABLE = ('run', 'task', 'category', 'kind', 'severity', 'state',
              'acknowledged', 'after', 'limit')

_DDL = (
    """CREATE TABLE IF NOT EXISTS relay_notices (
        notice_id TEXT PRIMARY KEY,
        run TEXT NOT NULL DEFAULT '',
        task TEXT NOT NULL DEFAULT '',
        session_id TEXT NOT NULL DEFAULT '',
        request_id TEXT NOT NULL DEFAULT '',
        error_id TEXT NOT NULL DEFAULT '',
        root_id TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'transport',
        kind TEXT NOT NULL DEFAULT 'fault',
        stage TEXT NOT NULL DEFAULT '',
        code TEXT NOT NULL DEFAULT '',
        confidence TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        severity TEXT NOT NULL DEFAULT 'warning',
        summary TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT '',
        needs_human INTEGER NOT NULL DEFAULT 0,
        count INTEGER NOT NULL DEFAULT 1,
        retries INTEGER NOT NULL DEFAULT 0,
        retry_limit INTEGER NOT NULL DEFAULT 0,
        next_at INTEGER,
        state TEXT NOT NULL DEFAULT 'open',
        escalated INTEGER NOT NULL DEFAULT 0,
        first_at INTEGER NOT NULL,
        last_at INTEGER NOT NULL,
        recovered_at INTEGER,
        ack_at INTEGER,
        ack_by TEXT NOT NULL DEFAULT '',
        meta TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS relay_notices_run_v1 ON relay_notices(run, ack_at)",
    "CREATE INDEX IF NOT EXISTS relay_notices_dedupe_v1 ON relay_notices(run, task, stage, code, kind)",
)

_FIELDS = ('notice_id', 'run', 'task', 'session_id', 'request_id', 'error_id',
           'root_id', 'category', 'kind', 'stage', 'code', 'confidence',
           'evidence', 'severity', 'summary', 'action', 'needs_human', 'count',
           'retries', 'retry_limit', 'next_at', 'state', 'escalated',
           'first_at', 'last_at', 'recovered_at', 'ack_at', 'ack_by')


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return '{}'


def _safe_meta(meta):
    request = meta.get('request') if isinstance(meta, dict) else None
    if not isinstance(request, dict):
        return {}
    clean = {}
    for key in ('sent', 'delivered', 'upstream_status', 'local_status'):
        v = request.get(key)
        if v is None or (type(v) is int and 0 <= v <= (1 if key in ('sent','delivered') else 999)):
            clean[key] = v
    if request.get('delivery') in ('delivered','not_sent','rejected','unknown'):
        clean['delivery'] = request['delivery']
    if request.get('terminal') in ('complete','error','timeout','pending','interrupted'):
        clean['terminal'] = request['terminal']
    return {'request': clean}


def _clean(value, limit=300):
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    return scrub(value, limit)


@contextmanager
def _conn(conn):
    """Yield a transaction for a Store, or the open connection as-is."""
    if hasattr(conn, 'tx'):
        with conn.tx() as sql:
            yield sql
    else:
        yield conn


def ensure(db):
    """Idempotently create the notice ledger (called by Store.__init__)."""
    with db.tx() as sql:
        for statement in _DDL:
            sql.execute(statement)


def _install(sql):
    for statement in _DDL:
        sql.execute(statement)


def _wake(sql, run):
    """Bump the event revision in the caller's transaction, if it exists."""
    if not run:
        return
    try:
        found = sql.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_event_revisions'"
        ).fetchone()
        if found:
            sql.execute('UPDATE relay_event_revisions SET seq=seq+1 WHERE run=?', (run,))
    except Exception:
        # Event revisions are an optional wake channel; a notice must still
        # be recorded when the reader has not installed it yet.
        pass


def _severity(kind, code, severity):
    if severity in SEVERITIES:
        return severity
    if kind == 'recovery':
        return 'info'
    if kind == 'paused':
        return 'critical'
    if code in _CRITICAL_CODES:
        return 'critical'
    return 'warning'


def _default_summary(kind, task, stage, code, message, retries, retry_limit, count):
    who = task or '运行'
    reason = message or code or '未知原因'
    if code and code not in reason:
        reason = '%s（%s）' % (reason, code)
    if kind == 'fault':
        return '%s · %s｜%s' % (who, stage or '故障', reason)
    if kind == 'retrying':
        return '%s · 重试 %s/%s · %s' % (who, retries, retry_limit, reason)
    if kind == 'paused':
        return '%s · 已暂停（重试 %s/%s）｜%s。其他独立任务继续。' % (
            who, retries, retry_limit, reason)
    if kind == 'recovery':
        return '%s · 已恢复｜%s' % (who, reason)
    if kind == 'sampling':
        return '%s · 采样异常｜%s' % (who, reason)
    if kind == 'judgment':
        return '%s · 判卷异常｜%s' % (who, reason)
    if kind == 'isolation':
        return '%s · 本地预检｜已隔离 %s 条工具输出，原文未发送，原线程继续。' % (who, count)
    return '%s｜%s' % (who, reason)


def _run_task(sql, session_id):
    if not session_id:
        return '', ''
    row = sql.execute('SELECT run, task FROM ledger_sessions WHERE session_id=?',
                      (session_id,)).fetchone()
    if row is None:
        return '', ''
    return row[0], row[1]


def _emit(sql, *, kind='fault', category='transport', severity=None, run='',
          task='', session_id='', request_id='', error_id='', root_id='',
          stage='', code='', message='', confidence='', evidence='', action='',
          needs_human=None, count=1, retries=0, retry_limit=0, next_at=None,
          summary='', meta=None, at=None):
    """Insert or merge one notice on an open transaction.  Internal core."""
    if category not in CATEGORIES:
        raise ValueError('invalid_category')
    if kind not in KINDS:
        raise ValueError('invalid_kind')
    now = int(at if at is not None else time.time())
    count = max(1, int(count))
    retries = max(0, int(retries))
    retry_limit = max(0, int(retry_limit))
    sev = _severity(kind, code, severity)
    text = _clean(summary, 500) or _clean(
        _default_summary(kind, task, stage, code, message, retries, retry_limit, count), 500)
    message = _clean(message, 300)
    stage = _clean(stage, 80)
    code = _clean(code, 80)
    confidence = _clean(confidence, 40)
    evidence = _clean(evidence, 200)
    action = _clean(action, 200)
    if needs_human is None:
        needs_human = sev == 'critical'
    meta = _safe_meta(meta)

    if kind in ('fault', 'paused', 'retrying', 'sampling', 'judgment', 'isolation'):
        row = sql.execute(
            """SELECT * FROM relay_notices
               WHERE run=? AND task=? AND stage=? AND code=? AND kind=? AND state='open'
               ORDER BY rowid DESC LIMIT 1""",
            (run, task, stage, code, kind)).fetchone()
        if row is not None:
            notice_id = row['notice_id']
            total = int(row['count']) + count
            old_rank = _RANK.get(row['severity'], 1)
            new_rank = max(old_rank, _RANK.get(sev, 1))
            sev = SEVERITIES[new_rank]
            new_need = bool(needs_human) and not bool(row['needs_human'])
            needs_human = needs_human or row['needs_human']
            escalated = 1 if (new_rank > old_rank or new_need) else int(row['escalated'] or 0)
            ack_at = row['ack_at']
            ack_by = row['ack_by']
            if new_rank > old_rank or new_need or retries > row['retries']:
                # Escalation always wakes the controller again.
                ack_at = None
                ack_by = ''
            sql.execute(
                """UPDATE relay_notices SET count=?, last_at=?, summary=?,
                       confidence=?, evidence=?, action=?, needs_human=?,
                       retries=MAX(retries,?), retry_limit=MAX(retry_limit,?),
                       next_at=COALESCE(?,next_at), severity=?, escalated=?,
                       ack_at=?, ack_by=?, error_id=CASE WHEN ?!='' THEN ? ELSE error_id END,
                       request_id=CASE WHEN ?!='' THEN ? ELSE request_id END,
                       session_id=CASE WHEN ?!='' THEN ? ELSE session_id END,
                       meta=?
                   WHERE notice_id=?""",
                (total, now, text, confidence, evidence, action, 1 if needs_human else 0,
                 retries, retry_limit, next_at, sev, escalated, ack_at, ack_by,
                 error_id, error_id, request_id, request_id, session_id, session_id,
                 _json(meta) if meta else row['meta'], notice_id))
            _wake(sql, run)
            return notice_id

    notice_id = new_id('ntc')
    sql.execute(
        """INSERT INTO relay_notices
           (notice_id, run, task, session_id, request_id, error_id, root_id,
            category, kind, stage, code, confidence, evidence, severity,
            summary, action, needs_human, count, retries, retry_limit,
            next_at, state, escalated, first_at, last_at, meta)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (notice_id, run, task, session_id, request_id, error_id, root_id,
         category, kind, stage, code, confidence, evidence, sev, text, action,
         1 if needs_human else 0, count, retries, retry_limit, next_at,
         'open', 0, now, now, _json(meta) if meta else '{}'))
    _wake(sql, run)
    return notice_id


def emit(conn, **fields):
    """Reusable interface for later tasks: record a prepared notice.

    Accepts a Store (opens its own transaction) or an open sqlite connection.
    Field names match the column names documented in the module docstring.
    """
    if hasattr(conn, 'tx'):
        with conn.tx() as sql:
            return _emit(sql, **fields)
    return _emit(conn, **fields)


def notify(conn, *, kind='note', category='transport', run='', task='',
           stage='', code='', summary='', **fields):
    """Convenience wrapper around emit() for callers that only have text."""
    return emit(conn, kind=kind, category=category, run=run, task=task,
                stage=stage, code=code, summary=summary, **fields)


def from_error(sql, *, error_id, session_id='', request_id='', stage='',
               code='', message='', evidence='', confidence='', action='',
               retryable=False, resolution='open', at=None):
    """Called by ledger.record_error inside its transaction."""
    run, task = _run_task(sql, session_id)
    extra = {'retryable': bool(retryable), 'resolution': resolution,
             'source': 'ledger.record_error'}
    if request_id:
        row = sql.execute('SELECT sent, delivered, local_status, upstream_status, terminal '
                          'FROM ledger_requests WHERE request_id=?',
                          (request_id,)).fetchone()
        if row is not None:
            extra['request'] = {'sent': row['sent'], 'delivered': row['delivered'],
                                'local_status': row['local_status'],
                                'upstream_status': row['upstream_status'],
                                'delivery': ('delivered' if row['delivered'] else
                                    'not_sent' if not row['sent'] else
                                    'rejected' if (row['upstream_status'] or 0) >= 400 else 'unknown'),
                                'terminal': row['terminal']}
    # Preserve only locally generated identifiers, never free-form error text.
    import re
    def token(value):
        return value if isinstance(value,str) and re.fullmatch('[a-z0-9_./-]{1,80}',value) else ''
    stage, code, confidence, evidence = map(token,(stage,code,confidence,evidence))
    message = ''
    from .diagnostics import LIMITS, REJECTIONS
    actions = {k: v[1] for k, v in {**LIMITS, **REJECTIONS}.items()}
    actions.update(sensitive_material_rejected='停止相关材料外发，不重试原请求。核查来源、授权和凭据风险',
                   http_403='核对认证、账号状态及客户端授权，不自动更换线路',
                   http_429='限流原因未知，请核对额度、并发与平台状态')
    action = actions.get(code, '核对请求状态和授权，禁止盲重放')
    if code == 'reasoning_integrity':
        from . import reasoning
        message, action = reasoning.MESSAGE, reasoning.ACTION
    if stage=='response' and code=='sensitive_response' and evidence.split('/')[0]=='sensitive_tool_arguments':
        message='本机拒绝执行需要改写的工具参数'
        from .diagnostics import _SENSITIVE_RESPONSE
        rule=evidence.partition('/')[2]
        if rule in _SENSITIVE_RESPONSE:
            message+=' · '+rule
        else:
            evidence='sensitive_tool_arguments'
        action='核对工具参数与脱敏规则，未执行该工具，不重放请求'
    return _emit(sql, kind='fault', category='transport', run=run, task=task,
                 session_id=session_id, request_id=request_id, error_id=error_id,
                 stage=stage, code=code, message=message, confidence=confidence,
                 evidence=evidence, action=action, at=at, meta=extra)


def pause(conn, *, run, task, stage, code, retries, retry_limit, next_at=None,
          message='', summary='', **fields):
    """Record the pause after the retry budget is exhausted."""
    kind = 'paused'
    return emit(conn, kind=kind, category=fields.pop('category', 'transport'),
                severity=fields.pop('severity', 'critical'), run=run, task=task,
                stage=stage, code=code, message=message, summary=summary,
                retries=retries, retry_limit=retry_limit, next_at=next_at,
                **fields)


def sampling(conn, *, code, message='', run='', task='', **fields):
    return emit(conn, kind='sampling', category='account', run=run, task=task,
                stage=fields.pop('stage', 'account_sync'), code=code,
                message=message, **fields)


def judgment(conn, *, code, message='', run='', task='', **fields):
    return emit(conn, kind='judgment', category='judgment', run=run, task=task,
                stage=fields.pop('stage', 'judgment'), code=code,
                message=message, **fields)


def isolation(conn, *, run='', task='', count=1, summary='', **fields):
    return emit(conn, kind='isolation', category='isolation', run=run, task=task,
                count=count, summary=summary, **fields)


def recover(conn, *, run='', task='', session_id='', stage='', code='',
            at=None, reason='success', by='ledger', limit=100):
    """Close matching open faults and record linked recovery notices.

    Returns the list of new recovery notice ids.  Recovery is driven by
    ledger lifecycle events (a successful request or a finished job); it is
    not a blanket reset.
    """
    now = int(at if at is not None else time.time())
    wording = {'success': '后续请求成功', 'job_done': '任务完成'}.get(reason, reason)
    with _conn(conn) as sql:
        where = ["state='open'", "kind IN ('fault','paused','retrying','sampling','judgment')"]
        args = []
        if reason == 'job_done' or session_id:
            where.append("category IN ('transport','delivery')")
        if session_id:
            where.append('session_id=?'); args.append(session_id)
        if run:
            where.append('run=?'); args.append(run)
        if task:
            where.append('task=?'); args.append(task)
        if stage:
            where.append('stage=?'); args.append(stage)
        if code:
            where.append('code=?'); args.append(code)
        rows = list(sql.execute('SELECT * FROM relay_notices WHERE ' + ' AND '.join(where) +
                                ' ORDER BY rowid LIMIT ?', (*args, limit)))
        made = []
        for row in rows:
            sql.execute("UPDATE relay_notices SET state='recovered', recovered_at=? WHERE notice_id=?",
                        (now, row['notice_id']))
            rid = _emit(sql, kind='recovery', category=row['category'], severity='info',
                        run=row['run'], task=row['task'], session_id=row['session_id'],
                        request_id=row['request_id'], error_id=row['error_id'],
                        root_id=row['notice_id'], stage=row['stage'], code=row['code'],
                        message=wording, summary='', count=1, at=now,
                        meta={'by': by})
            made.append(rid)
        return made


def ack(conn, *, ids=None, all=False, run=None, by='main-controller', at=None):
    """Acknowledge notices.  Reading never acknowledges; this does."""
    now = int(at if at is not None else time.time())
    with _conn(conn) as sql:
        if ids:
            ids = list(ids)
            marks = ','.join('?' for _ in ids)
            cur = sql.execute('UPDATE relay_notices SET ack_at=?, ack_by=? '
                              "WHERE notice_id IN (%s) AND ack_at IS NULL" % marks +
                              (" AND run=?" if run is not None else ""),
                              (now, _clean(by, 80), *ids, *([run] if run is not None else [])))
            return {'acked': cur.rowcount, 'ids': ids}
        if all:
            where = ['ack_at IS NULL']
            args = []
            if run:
                where.append('run=?'); args.append(run)
            cur = sql.execute('UPDATE relay_notices SET ack_at=?, ack_by=? WHERE ' +
                              ' AND '.join(where), (now, _clean(by, 80), *args))
            return {'acked': cur.rowcount}
        raise ValueError('invalid_arguments')


def _view(row):
    out = {name: row[name] for name in _FIELDS}
    for name in ('needs_human', 'escalated'):
        out[name] = bool(out[name])
    try:
        out['meta'] = _safe_meta(json.loads(row['meta'] or '{}'))
    except (TypeError, ValueError):
        out['meta'] = {}
    out['request'] = out['meta'].get('request')
    return out


def list_notices(conn, *, run=None, task=None, category=None, kind=None,
                 severity=None, state=None, acknowledged=None, after=None,
                 limit=50):
    """Read a page of notices (oldest-first by rowid).  Never acks."""
    where, args = [], []
    if run:
        where.append('run=?'); args.append(run)
    if task:
        where.append('task=?'); args.append(task)
    if category:
        where.append('category=?'); args.append(category)
    if kind:
        where.append('kind=?'); args.append(kind)
    if severity:
        where.append('severity=?'); args.append(severity)
    if state:
        where.append('state=?'); args.append(state)
    if acknowledged is True:
        where.append('ack_at IS NOT NULL')
    elif acknowledged is False:
        where.append('ack_at IS NULL')
    if after is not None:
        where.append('rowid>?'); args.append(int(after))
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    limit = max(1, min(500, int(limit)))
    with _conn(conn) as sql:
        rows = list(sql.execute('SELECT rowid AS _rowid, * FROM relay_notices' + clause +
                                ' ORDER BY rowid LIMIT ?', (*args, limit)))
        items = []
        for row in rows:
            item = _view(row)
            item['cursor'] = row['_rowid']
            items.append(item)
        cursor = rows[-1]['_rowid'] if rows else (int(after) if after is not None else 0)
        return {'notices': items, 'cursor': cursor, 'count': len(items)}


def pending(sql, run=None, limit=50, kind=None):
    """Unacknowledged notices for one run ordered oldest-first."""
    where = ['ack_at IS NULL', 'run=?']
    args = [run]
    if kind:
        where.append('kind=?'); args.append(kind)
    rows = sql.execute('SELECT * FROM relay_notices WHERE ' + ' AND '.join(where) +
                       ' ORDER BY rowid LIMIT ?', (*args, int(limit))).fetchall()
    return [_view(row) for row in rows]


def count_pending(conn, run=None):
    with _conn(conn) as sql:
        if run:
            row = sql.execute('SELECT COUNT(*) FROM relay_notices WHERE ack_at IS NULL AND run=?',
                              (run,)).fetchone()
        else:
            row = sql.execute('SELECT COUNT(*) FROM relay_notices WHERE ack_at IS NULL').fetchone()
        return row[0]


def summary(conn, run=None):
    """Small overview for `info` without returning any notice text."""
    with _conn(conn) as sql:
        where = ' WHERE run=?' if run else ''
        args = (run,) if run else ()
        row = sql.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN ack_at IS NULL THEN 1 ELSE 0 END) AS unacknowledged,
                      SUM(CASE WHEN ack_at IS NULL AND severity='critical' THEN 1 ELSE 0 END) AS critical,
                      SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open,
                      MAX(last_at) AS last_at
               FROM relay_notices""" + where, args).fetchone()
        return {'total': row[0] or 0, 'unacknowledged': row[1] or 0,
                'critical': row[2] or 0, 'open': row[3] or 0,
                'last_at': row[4]}


def sync_account(db, now=None):
    """Turn account_sync state changes into sampling/judgment notices.

    account_sync lives in the ordinary ``meta`` table and is written by the
    browser broker from another connection, so no SQL trigger can see it.
    The daemon loop (and read paths) call this after refreshing; a stored
    signature keeps it idempotent.  Repeated failed attempts merge into the
    same notice because last_attempt is part of the signature.
    """
    from .account_sync import _get, _put
    with _conn(db) as sql:
        return _sync_account(sql, _get, _put, now)


def _sync_account(db, get, put, now):
    data = get(db, 'account_sync') or {}
    if not isinstance(data, dict) or not data:
        return []
    signature = {'state': data.get('state') or '',
                 'error_code': data.get('error_code') or '',
                 'judgment_error': data.get('judgment_error') or '',
                 'last_attempt': data.get('last_attempt')}
    if signature['state'] not in ('success','failed'):
        return []
    previous = get(db,'notices:account_sync') or {}
    if previous == signature:
        return []
    out = []
    state, code = signature['state'], signature['error_code']
    grade = signature['judgment_error']
    if state == 'failed' and code:
        out.append(sampling(db, code=code, message='账号自动采样失败', at=now))
    elif state == 'success' and previous.get('state') == 'failed':
        out.extend(recover(db, stage='account_sync', at=now, reason='success',
                           by='account_sync'))
    if grade and previous.get('judgment_error') != grade:
        out.append(judgment(db, code=grade, message='平台判卷读取异常', at=now))
    elif not grade and previous.get('judgment_error'):
        out.extend(recover(db, stage='judgment', at=now, reason='success',
                           by='account_sync'))
    put(db,'notices:account_sync', signature)
    return out


__all__ = ['CATEGORIES', 'KINDS', 'SEVERITIES', 'ensure', 'emit', 'notify',
           'from_error', 'pause', 'sampling', 'judgment', 'isolation',
           'recover', 'ack', 'list_notices', 'pending', 'count_pending',
           'summary', 'sync_account']
