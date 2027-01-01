"""One durable, rate-limited queue for account reads. Only the scheduler runs Chrome."""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import json
import re
import sqlite3
import time

from . import account, judgment

INTERVALS = (0, 1, 5, 15, 30, 60)
MIN_GAP = 60
# A failed page check is not a request to keep opening the browser every minute.
PAGE_RETRY_SECONDS = (5 * 60, 15 * 60, 30 * 60)
EXCESS_SAMPLES = 3
EXCESS_DEMAND_GAP = 5 * 60
# The dedicated browser transient unit has a 75 s lifetime and 6 s stop timeout.
LEASE = 90
ERRORS = {'needs_interactive_login', 'page_not_verified', 'timeout', 'unavailable',
          'interrupted', 'invalid_snapshot', 'failed'}


def _get(sql, key, default=None):
    row = sql.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _put(sql, key, value):
    sql.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, json.dumps(value)))


def _clean(snap):
    if not isinstance(snap, dict) or snap.get('ok') is False:
        return None
    clean = account.normalize_snapshot(snap)
    if clean is None:
        return None
    rate = clean['pass_rate']
    if rate == '统计中':
        clean['pass_rate'] = None
    elif rate is not None and (not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,6})?%', rate)
                               or account.parse_pass_rate(rate) is None):
        return None
    clean['observed_at'] = account._parse_datetime(clean['observed_at']).isoformat()
    return clean


def _fresh(snap, now):
    age = account.snapshot_age_seconds(snap, datetime.fromtimestamp(now, account.SHANGHAI_TZ))
    return age is not None and age <= account.DEFAULT_TTL


def _load(sql):
    data = _get(sql, 'account_sync')
    if data is not None:
        data.setdefault('judgment_minutes', judgment.DEFAULT_MINUTES)
        return data
    # Preserve a valid pre-upgrade snapshot without enabling idle account polling.
    previous = _get(sql, 'account')
    last = _clean(previous)
    return dict(version=0, auto_minutes=0, judgment_minutes=judgment.DEFAULT_MINUTES,
                state='success' if last else 'idle',
                last_attempt=int(_get(sql, 'attempt') or 0) or None,
                last_success=last, error_code='')


def _retry_at(data):
    gap = MIN_GAP
    if data['error_code'] == 'page_not_verified':
        # A pre-upgrade failure has no counter and gets the first delay.
        index = min(max(data.get('page_failures', 1), 1), len(PAGE_RETRY_SECONDS)) - 1
        gap = PAGE_RETRY_SECONDS[index]
    return (data['last_attempt'] or 0) + gap


def _due(data, now):
    if not data['auto_minutes'] or data['error_code'] == 'needs_interactive_login':
        return None
    return (max(_retry_at(data), data['last_attempt'] + data['auto_minutes'] * 60)
            if data['last_attempt'] else int(now))


def _view(sql, data, now):
    last = _clean(data['last_success'])
    busy = data['state'] in ('running', 'queued')
    retry = _retry_at(data)
    count, grade_due = judgment.schedule(sql, data['judgment_minutes'], now)
    if busy or data['error_code'] == 'needs_interactive_login':
        grade_due = None
    grade_error = data.get('judgment_error', '')
    grade_error = grade_error if grade_error in (
        'detail_unavailable','needs_interactive_login','failed') else ''
    summary_fresh = not data['error_code'] and _fresh(last, now)
    judgment_observed = data.get('judgment_observed_at')
    judgment_fresh = (not grade_error and isinstance(judgment_observed, str)
                      and _fresh({'observed_at': judgment_observed}, now))
    stage = data.get('failure_stage', '')
    summary_stage = '' if summary_fresh or stage == 'judgment' else stage
    domains = {
        'summary': {
            'fresh': summary_fresh,
            'observed_at': last.get('observed_at') if isinstance(last, dict) else None,
            'failure_stage': summary_stage,
        },
        'judgment': {
            'fresh': judgment_fresh,
            'observed_at': judgment_observed,
            'failure_stage': grade_error if not judgment_fresh else '',
        },
    }
    return dict(source='browser', state=data['state'], version=data['version'],
                judgment_minutes=data['judgment_minutes'], judgment_pending=count,
                judgment_next_at=max(retry, grade_due) if grade_due else None,
                judgment_error=grade_error,
                auto_minutes=data['auto_minutes'], last_attempt=data['last_attempt'],
                error_code=data['error_code'], last_success=last,
                fresh=summary_fresh, summary_fresh=summary_fresh,
                judgment_fresh=judgment_fresh, failure_stage=stage,
                domains=domains,
                next_at=None if busy else _due(data, now),
                retry_at=retry if retry > now and not busy else None)


def handle(root, action, payload):
    """Authenticated broker/CLI. No browser, shell, key or model access here."""
    if action not in ('read', 'refresh', 'settings') or type(payload) is not dict:
        raise ValueError('账号获取参数无效')
    if action == 'settings':
        if (set(payload) not in ({'auto_minutes', 'version'},
                                {'auto_minutes', 'version', 'judgment_minutes'})
                or type(payload['version']) is not int
                or type(payload.get('judgment_minutes', 0)) is not int
                or payload.get('judgment_minutes', 0) not in INTERVALS
                or type(payload['auto_minutes']) is not int or payload['auto_minutes'] not in INTERVALS):
            raise ValueError('请选择有效的自动获取间隔')
    elif payload:
        raise ValueError('账号获取不接受额外参数')
    readonly = action == 'read'
    uri = (Path(root)/'jobs.db').absolute().as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as sql, sql:
        sql.execute('BEGIN' if readonly else 'BEGIN IMMEDIATE')
        now = time.time()
        data = _load(sql)
        if action == 'settings':
            if payload['version'] != data['version']:
                raise ValueError('账号同步设置已更新，请刷新后重试')
            data.update(auto_minutes=payload['auto_minutes'], version=data['version']+1)
            if 'judgment_minutes' in payload:
                data['judgment_minutes'] = payload['judgment_minutes']
            _put(sql, 'account_sync', data)
        elif action == 'refresh' and data['state'] not in ('queued', 'running'):
            if not _view(sql, data, now)['retry_at']:
                data.update(state='queued', queued_at=int(now))
                _put(sql, 'account_sync', data)
        return _view(sql, data, now)


def _fail(sql, data, code, stage='', *, reviews=False):
    if code == 'page_not_verified':
        previous = data.get('page_failures', int(data['error_code'] == code))
        data['page_failures'] = min(previous + 1, len(PAGE_RETRY_SECONDS))
    else:
        data.pop('page_failures', None)
    data.pop('excess_samples', None)
    data.update(state='failed', error_code=code)
    data['judgment_error'] = 'needs_interactive_login' if code == 'needs_interactive_login' else 'failed'
    if stage:
        data['failure_stage'] = stage
    elif code == 'needs_interactive_login':
        data['failure_stage'] = 'login'
    elif code == 'invalid_snapshot':
        data['failure_stage'] = 'summary'
    elif code == 'interrupted':
        data['failure_stage'] = 'lease'
    if not reviews:
        judgment.failed(sql, int(time.time()))
    _put(sql, 'account', {'ok': False, 'error': code})
    _put(sql, 'account_sync', data)


def _claim(db, demand_interval):
    with db.tx() as sql:
        data = _load(sql)
        now = time.time()
        if data['state'] == 'queued' or now >= getattr(db, '_judgment_scan_at', 0):
            judgment.discover(sql, now)
            db._judgment_scan_at = now + 30
        last = data['last_attempt'] or 0
        if data['state'] == 'running':
            if now - last > LEASE:
                _fail(sql, data, 'interrupted')
            return None
        if data['state'] == 'queued':
            if now - data['queued_at'] > LEASE:
                _fail(sql, data, 'interrupted')
                return None
        else:
            if data['error_code'] == 'needs_interactive_login':
                return None
            # Only slow queue-driven reads. A healthy page can still be
            # refreshed by the user or a configured account / judgment timer.
            if demand_interval is not None and data.get('excess_samples', 0) >= EXCESS_SAMPLES:
                demand_interval = max(demand_interval, EXCESS_DEMAND_GAP)
            due = _due(data, now)
            _, grade_due = judgment.schedule(sql, data['judgment_minutes'], now)
            if (due is None or now < due) and (grade_due is None or now < grade_due) and (
                    demand_interval is None or now - last < demand_interval):
                return None
        if now < _retry_at(data):
            return None
        started = int(now)
        data.update(state='running', last_attempt=started)
        data.pop('queued_at', None)
        _put(sql, 'account_sync', data)
        _put(sql, 'attempt', started)
        return started


def dispatch_snapshot(db, interval):
    """Do not start work on historical data while a newer read is pending."""
    with db.tx() as sql:
        data = _load(sql)
        if data['state'] != 'success':
            return None
        if not 0 <= time.time() - (_get(sql, 'sampled') or 0) <= interval:
            return None
        return _get(sql, 'account')


def _record_reviews(sql, data, result, started, timestamp):
    observed = int(account._parse_datetime(timestamp).timestamp())
    rows = judgment.normalize(result.get('judgment_rows'), observed)
    if rows is None or observed < started:
        judgment.failed(sql, started)
        data['judgment_error'] = 'detail_unavailable'
    else:
        sql.execute('SAVEPOINT record_verdicts')
        try:
            # Also detect collisions with sessions completed during the read.
            judgment.discover(sql, time.time())
            judgment.reconcile(sql, rows, started, observed)
            data['judgment_error'] = ''
            data['judgment_observed_at'] = timestamp
        except sqlite3.Error:
            sql.execute('ROLLBACK TO record_verdicts')
            judgment.failed(sql, started)
            data['judgment_error'] = 'failed'
        finally:
            sql.execute('RELEASE record_verdicts')


def _collect(db, started):
    # Never hold a database transaction across browser startup or network I/O.
    stage = ''
    result = None
    try:
        result = account.read_status()
        stage = result.get('stage', '') if isinstance(result, dict) else ''
        clean = _clean(result) if result.get('ok') is True else None
        if not _fresh(clean, time.time()):
            clean = None
        reason = result.get('error', 'invalid_snapshot')
        if reason not in ERRORS:
            reason = 'failed'
    except Exception:
        clean, reason, stage = None, 'failed', 'process'
    snap = dict(ok=True, **clean) if clean else dict(ok=False, error=reason)
    with db.tx() as sql:
        data = _load(sql)
        if data['state'] != 'running' or data['last_attempt'] != started:
            return
        if not clean:
            reviews = (reason == 'page_not_verified' and stage == 'summary' and isinstance(result, dict)
                       and result.get('detail_only') is True and _fresh(result, time.time()))
            _fail(sql, data, reason, stage, reviews=reviews)
            if reviews:
                _record_reviews(sql, data, result, started, result['observed_at'])
                _put(sql, 'account_sync', data)
        else:
            # An unrecognised detail layout must not invalidate an independently
            # verified account summary, or write a negative verdict.
            _record_reviews(sql, data, result, started, clean['observed_at'])
            data['failure_stage'] = 'judgment' if data['judgment_error'] else ''
            data.pop('page_failures', None)
            previous = data['last_success'] or {}
            from . import notices, quota_ledger
            if previous and any(previous.get(k)!=clean.get(k) for k in
                                ('effective_tier','inherited','limit','amount_cents','authorization_status')):
                notices.notify(sql,category='account',stage='authorization',code='grant_changed',
                               message='账户档位、额度或并发变更，请核实当前授权')
            admission=quota_ledger.view(sql,clean,now=time.time())
            reason=admission.get('reason') or ('insufficient_quota' if not admission.get('available_cents') else '')
            if reason:
                notices.sampling(sql,stage='quota_snapshot',code=reason,message='余额或授权待核对，暂停新派工')
            else:
                notices.recover(sql,stage='quota_snapshot',reason='额度与授权已确认')
            if admission.get('pre_review',{}).get('due'):
                notices.sampling(sql,stage='pre_review',code='review_threshold',message='本地预审提醒已达 80%，请核实平台复核状态')
            elif admission.get('usable'):
                notices.recover(sql,stage='pre_review',reason='最新用量低于本地预审线')
            if clean['in_progress'] > clean['limit']:
                same = all(clean[k] == previous.get(k) for k in ('limit', 'in_progress'))
                count = data.get('excess_samples', 0) if same else 0
                data['excess_samples'] = min(count + 1, EXCESS_SAMPLES)
            else:
                data.pop('excess_samples', None)
            data.update(state='success', error_code='', last_success=clean)
            _put(sql, 'account', snap)
            _put(sql, 'account_sync', data)
            _put(sql, 'sampled', time.time())
            forecast = account.evaluation_forecast(
                clean['judged'], _get(sql, 'boundary', 0), pass_rate=clean['pass_rate'],
                current_limit=clean['limit'], max_limit=clean['max_limit'])
            if forecast['due']:
                _put(sql, 'forecast', forecast)
                _put(sql, 'boundary', forecast['boundary'])
    db.ledger.record_snapshot('account', 'account:'+str(snap.get('observed_at', started)),
                              snap, source='platform')


def tick(db, pool=None, *, demand_interval=None):
    """Manual, periodic and pending-grade reads share a lease even with dispatch off."""
    started = _claim(db, demand_interval)
    if started is not None:
        if pool is None:
            _collect(db, started)
        else:
            return pool.submit(_collect, db, started)
