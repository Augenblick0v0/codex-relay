"""Durable retry policy for interrupted tasks. Never replay a provider request."""
import json
import time

HTTP = (408, 500, 502, 503, 504, 520, 521, 522, 523, 524)
MESSAGES = {
    'pickup_failed': '自动续接首次失败，须人工核对原始错误和检查点',
    'client_closed': '隔离客户端意外退出',
    'client_error': '客户端报告执行异常',
    'client_shutdown_failed': '客户端未正常收尾',
    'incomplete_turn': '客户端未完成本轮执行',
    'session_timeout': '会话运行超时',
    'timeout': '上游请求超时',
    'response_incomplete': '上游响应中断',
    'transport_error': '本机传输中断',
    'restart_inspect_checkpoint': '调度服务重启，原执行已中断',
    'worker_start_failed': '隔离执行器未能启动',
    **{'http_'+str(n): f'上游暂时不可用（HTTP {n}）' for n in HTTP},
    **{'transport_'+phase+'_failed': '网络传输失败（'+message+'）'
       for phase, message in (('connect','建立连接'), ('resolve','地址解析'), ('write','发送'),
                              ('headers','等待响应头'), ('body','读取响应'), ('provider','上游'))},
}

DDL = """
CREATE TABLE IF NOT EXISTS run_cooldowns(
    run TEXT PRIMARY KEY, until_at INTEGER NOT NULL, probe TEXT
);
CREATE TABLE IF NOT EXISTS task_interruptions(
    run TEXT NOT NULL, name TEXT NOT NULL, retries INTEGER NOT NULL,
    retry_limit INTEGER NOT NULL, reason TEXT NOT NULL, next_at INTEGER,
    PRIMARY KEY(run,name)
);
"""
# Shared by read-only web views and the controller. Never include raw error bodies.
QUERY = """SELECT j.run,j.name,j.version,j.state,i.reason,i.retries,i.retry_limit,i.next_at
           FROM jobs j JOIN task_interruptions i USING(run,name)
           WHERE j.state IN ('queued','paused')"""


def describe(row):
    paused = row['state'] == 'paused'
    reason = row['reason']
    message = MESSAGES.get(reason, '执行中断')
    if paused:
        message += '，自动重试次数已用尽，任务已暂停' if row['retry_limit'] else '，已关闭自动重试，任务已暂停'
    return dict(run=row['run'], name=row['name'], version=row['version'],
                state='paused' if paused else 'retrying', reason=reason, message=message,
                retries=row['retries'], limit=row['retry_limit'], next_at=row['next_at'],
                resumable=paused)


def classify(db, sid, reason):
    """Use a closed set of local causes, refined by the last recorded HTTP status."""
    if reason not in MESSAGES and reason != 'upstream_error':
        return None
    requests = db.ledger.requests(sid)
    if requests:
        last = requests[-1]
        status = last['upstream_status']
        if status and status != 200:
            return 'http_'+str(status) if status in HTTP else None
        meta = json.loads(last['meta'] or '{}')
        if meta.get('transport_error') in ('certificate','invalid_value','invalid_status','http_protocol'):
            return None
        if last['error_id']:
            errors = db.ledger.errors(request_id=last['request_id'])
            if errors and errors[-1]['code'] not in MESSAGES:
                return None
    return reason if reason in MESSAGES else None


def schedule(sql, key, reason, limit, not_before=0):
    """Called inside the same transaction that closes the previous execution."""
    if reason not in MESSAGES or type(limit) is not int or not 0 <= limit <= 20:
        raise ValueError('invalid_interruption')
    old = sql.execute('SELECT retries FROM task_interruptions WHERE run=? AND name=?', key).fetchone()
    count = old[0] if old else 0
    due = None
    if count < limit:
        due = max(int(time.time()) + min(300, 10 * 2**count), not_before)
        count += 1
    sql.execute('INSERT OR REPLACE INTO task_interruptions VALUES(?,?,?,?,?,?)',
                (*key, count, limit, reason, due))
    if reason == 'http_503':
        # Even a task with no retries left must respect Retry-After for its peers.
        until = due or max(int(time.time()) + min(300, 10 * 2**count), not_before)
        sql.execute("""INSERT INTO run_cooldowns(run,until_at) VALUES(?,?)
                       ON CONFLICT(run) DO UPDATE SET until_at=max(until_at,excluded.until_at)""",
                    (key[0], until))
    return 'queued' if due else 'paused'


def can_claim(sql, key, now):
    """Reserve one ready task as the probe inside Store.claim's transaction."""
    run, task = key
    gate = sql.execute('SELECT until_at,probe FROM run_cooldowns WHERE run=?', (run,)).fetchone()
    if not gate:
        return True
    if gate[0] > now:
        return False
    if gate[1] and sql.execute("""SELECT 1 FROM jobs WHERE run=? AND name=?
                                   AND state IN ('running','waiting')""", (run, gate[1])).fetchone():
        return False
    sql.execute('UPDATE run_cooldowns SET probe=? WHERE run=?', (task, run))
    return True


def on_finish(sql, key, state):
    """A successful probe restores parallel claims. Unrelated finishes cannot."""
    if state == 'done':
        sql.execute('DELETE FROM run_cooldowns WHERE run=? AND probe=? AND until_at<=?',
                    (*key, time.time()))
    sql.execute('UPDATE run_cooldowns SET probe=NULL WHERE run=? AND probe=?', key)
    sql.execute("""DELETE FROM run_cooldowns WHERE run=? AND NOT EXISTS (
        SELECT 1 FROM jobs WHERE run=? AND state IN ('running','waiting','queued','paused'))""",
                (key[0], key[0]))


def resume(db, run, name, version):
    """A versioned admin action only requeues an existing, sealed checkpoint."""
    from . import guard
    if type(version) is not int or not isinstance(run, str) or not isinstance(name, str):
        raise ValueError('任务参数错误。')
    key = (run, name)
    row = db.get(key)
    if row['state'] != 'paused' or row['version'] != version:
        raise ValueError('任务状态已变更，请刷新。')
    folder = db.root/run/name/('s%d' % row['session'])
    try:
        for filename in ('candidate.patch', 'HANDOFF.md'):
            guard.check(db, folder/filename)
    except Exception:
        raise ValueError('检查点不可用，请先核对任务记录。') from None
    with db.tx() as sql:
        changed = sql.execute("""UPDATE jobs SET state='queued',reason='retry_requested',version=version+1
            WHERE run=? AND name=? AND version=? AND state='paused' AND EXISTS
            (SELECT 1 FROM task_interruptions WHERE run=? AND name=? AND next_at IS NULL)""",
            (*key, version, *key)).rowcount
        if changed != 1:
            raise ValueError('任务状态已变更，请刷新。')
        sql.execute('DELETE FROM task_interruptions WHERE run=? AND name=?', key)
    return dict(ok=True, message='任务已重新排队，将按当前设置和授权继续。')
