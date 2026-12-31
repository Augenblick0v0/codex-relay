"""Read-only controller loop and usage counters. No store or transport dependency."""

import math
import re
import time
from collections import Counter


_PROGRESS = {'queued', 'running', 'retrying', 'done'}
_ATTENTION = {'waiting', 'paused', 'blocked', 'failed', 'stopped', 'cancelled',
              'handoff_ready'}
_INTEGRATING = {'pending', 'waiting', 'queued', 'running', 'integrating', 'not_started'}
_KEY_TYPES = {
    'job': (str, str, int, str, int),
    'pause': (str, str, str, int, int),
    'review': (str, str, str, int),
    'integration': (str, str),
}
_NOTICE_FIELDS = ('notice_id', 'task', 'category', 'kind', 'stage', 'code',
                  'severity', 'summary', 'action', 'needs_human', 'count',
                  'retries', 'retry_limit', 'next_at', 'state', 'escalated',
                  'first_at', 'last_at', 'request', 'session_id', 'request_id', 'error_id',
                  'root_id', 'evidence', 'confidence')
_NOTICE_SEVERITIES = {'info', 'warning', 'critical'}


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _code(value):
    # Reasons are machine codes. Never forward a free-form explanation.
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value):
        return ''
    return value


def _rows(event, key):
    rows = event[key]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError
    return rows


def _latest(rows, field):
    """Collapse exact repeats and prefer the latest version before filtering."""
    latest = {}
    versions = {}
    seen = {}
    for row in rows:
        key = _identifier(row[field])
        version = row.get('version')
        if field == 'name' and version is None and row.get('state') in _PROGRESS:
            version = 0
        version = _count(version)
        # A conflicting pair invalidates the snapshot even when a newer
        # version appeared first. Never authorize work based on row order.
        if seen.setdefault((key, version), row) != row:
            raise ValueError
        if version > versions.get(key, -1):
            versions[key] = version
            latest[key] = row
    return latest


def _resume_keys(rows):
    if not isinstance(rows, list):
        raise ValueError('invalid_cursor')
    keys = set()
    for row in rows:
        if (not isinstance(row, list) or not row or type(row[0]) is not str
                or tuple(map(type, row)) != _KEY_TYPES.get(row[0])):
            raise ValueError('invalid_cursor')
        keys.add(tuple(row))
    return keys


def _notice_rows(event):
    """Validate the optional unacknowledged-notice list (readable summaries)."""
    rows = event.get('notices')
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        notice_id = row.get('notice_id')
        if not isinstance(notice_id, str) or not 1 <= len(notice_id) <= 128:
            raise ValueError
        if not isinstance(row.get('summary'), str):
            raise ValueError
        if row.get('severity') not in _NOTICE_SEVERITIES:
            raise ValueError
        out.append({field: row.get(field) for field in _NOTICE_FIELDS})
    return out


def _notice_key(row):
    return row['notice_id'] + ':' + str(row.get('retries', 0)) + (':escalated' if row.get('escalated') else '')


def _snapshot(event, known):
    """Project a full event onto counts and keyed, allowlisted actions."""
    jobs = _latest(_rows(event, 'jobs'), 'name')
    counts = Counter()
    actions = {}
    for name, row in jobs.items():
        state = row['state']
        if state not in _PROGRESS and state not in _ATTENTION:
            raise ValueError
        counts[state] += 1
        if state in _ATTENTION:
            session = _count(row['session'])
            version = _count(row['version'])
            key = ('job', name, session, state, version)
            actions[key] = ('jobs', dict(name=name, state=state, session=session,
                                         version=version, reason=_code(row.get('reason'))))

    for row in _rows(event, 'interruptions'):
        if row['state'] == 'retrying':
            continue
        if row['state'] != 'paused':
            raise ValueError
        name = _identifier(row['name'])
        job = jobs.get(name)
        if job and job['state'] != 'paused':
            continue
        next_at = row.get('next_at')
        pause = dict(name=name, state='paused', reason=_code(row['reason']),
                     retries=_count(row['retries']), limit=_count(row['limit']),
                     next_at=None if next_at is None else _count(next_at))
        if job:
            # One pause can be reported in both lists. Keep its resume version.
            pause.update(session=job['session'], version=job['version'])
            key = ('job', name, job['session'], 'paused', job['version'])
        else:
            key = ('pause', name, pause['reason'], pause['retries'], pause['limit'])
        actions[key] = ('interruptions', pause)

    closed = set()
    reviews = _latest(_rows(event, 'reviews'), 'stage_id')
    for stage_id, row in reviews.items():
        stage, status = row['stage'], row['status']
        if stage == 'dispatch':
            continue
        if status not in ('pending', 'claimed'):
            closed.add(('review', stage_id, 'closed', row['version']))
            continue
        task = _identifier(row['task'])
        job = jobs.get(task)
        if job and (job['state'] != 'running' or
                    row.get('session') not in (None, job.get('session'))):
            continue  # A closed session cannot accept review answers.
        if stage not in ('review', 'correction'):
            raise ValueError
        version = _count(row['version'])
        key = ('review', stage_id, status, version)
        actions[key] = ('reviews', dict(task=task, stage_id=stage_id, stage=stage,
                                        status=status, version=version))

    integration = event.get('integration', {})
    if not isinstance(integration, dict):
        raise ValueError
    state = integration.get('state')
    if state not in (None, '') and not _code(state):
        raise ValueError
    integration = {'state': state} if state else {}
    if state and state not in _INTEGRATING:
        actions['integration', state] = ('integration', integration)

    # Keep version guards only while an item is in the snapshot. A late
    # pending row must not revive a review already claimed or answered.
    observed = closed | actions.keys()
    previous = {key[:2]: key for key in known if key[0] in ('review', 'job')}
    for key in observed:
        prior = previous.get(key[:2])
        if prior and (key[-1] < prior[-1] or
                      (prior[2] == 'closed' and key[2] != 'closed')):
            raise ValueError
    return dict(counts), actions, integration, observed


def monitor(fetch, run, cursor=None, seconds=600):
    """Wait for controller work using successive full snapshots from fetch.

    Call fetch(run=run, cursor=opaque_string_or_None, seconds=remaining)
    with at most 40 seconds per call. The callback must honor its timeout.
    seconds is a nonnegative finite time budget. Zero skips polling.

    Return a JSON-compatible dict with run, cursor, reason, resume, counts
    (jobs by state), awaiting_integration, integration (state only), and three
    lists of new actions. Jobs contain name, state, session, version and reason.
    Reviews contain task, stage_id, stage, status and version. Interruptions
    contain name, state, reason, retries, limit and next_at. Reasons are codes.
    The result's reason is one of the following.

    * action: waiting, paused, blocked, failed, stopped, cancelled or
      handoff_ready jobs, paused interruptions, or pending/claimed reviews.
      A paired pause appears once in interruptions with session and version.
    * integration: a new integration outcome. Missing state or a state in
      pending/waiting/queued/running/integrating/not_started keeps waiting.
      Simultaneous job or review actions take precedence over this reason.
    * notice: a new unacknowledged controller notice (see result['notices']).
      Every result carries the current notices; acknowledging them is a
      separate explicit action and never follows from reading.
    * heartbeat: budget exhausted. All jobs done alone is not completion.
    * resync: code is resync or truncated. The returned cursor is None so
      resuming requests a fresh full snapshot without trusting partial data.
    * error: code is wrong_run, invalid_event or fetch_failed. Neither the
      offending cursor nor exception details are returned.

    Pass result['resume'] as cursor to continue. It holds run, the opaque
    cursor and identities from the last good snapshot, including version
    guards for closed reviews still listed by the source.
    Changed versions and actions that disappear then recur are new. A bare
    string cursor suppresses a replay of that exact cursor only. Use None to
    inspect everything afresh. Invalid argument types or budgets raise ValueError.
    This function neither claims nor answers work.
    """
    _identifier(run)
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError('invalid_seconds')
    known = set()
    known_notices = set()
    notices = []
    counts, integration = {}, {}
    result = dict(run=run, jobs=[], reviews=[], interruptions=[])

    def finish(reason, code=None):
        resume = dict(run=run, cursor=cursor, known=[list(key) for key in sorted(known)],
                      notices=sorted(known_notices))
        awaiting = set(counts) == {'done'} and (
            not integration or integration['state'] in _INTEGRATING)
        result.update(reason=reason, cursor=cursor, resume=resume, counts=counts,
                      integration=integration, awaiting_integration=awaiting,
                      notices=notices)
        if code:
            result['code'] = code
        return result

    if isinstance(cursor, dict):
        resume = cursor
        cursor = None
        if resume.get('run') != run:
            return finish('error', 'wrong_run')
        if 'cursor' not in resume:
            raise ValueError('invalid_cursor')
        cursor = resume['cursor']
        known = _resume_keys(resume.get('known'))
        raw_notices = resume.get('notices', [])
        if (not isinstance(raw_notices, list) or len(raw_notices) > 10000
                or not all(isinstance(value, str) for value in raw_notices)):
            raise ValueError('invalid_cursor')
        known_notices = set(raw_notices)
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError('invalid_cursor')

    # A zero budget or failed first fetch can wrap a bare cursor in resume.
    bare_cursor = cursor is not None and not known
    deadline = time.monotonic() + seconds
    interval = 0.1
    while True:
        start = time.monotonic()
        if start >= deadline:
            return finish('heartbeat')
        try:
            event = fetch(run=run, cursor=cursor, seconds=min(40, deadline - start))
        except Exception:
            return finish('error', 'fetch_failed')

        if not isinstance(event, dict) or 'run' not in event:
            return finish('error', 'invalid_event')
        if event['run'] != run:
            return finish('error', 'wrong_run')
        reason = event.get('reason')
        truncated = event.get('truncated', False)
        if type(truncated) is not bool:
            return finish('error', 'invalid_event')
        if reason == 'resync' or truncated or event.get('notice_truncated'):
            cursor = None
            return finish('resync', 'truncated' if truncated else 'resync')
        if (reason not in ('snapshot', 'change', 'timeout')
                or not isinstance(event.get('cursor'), str)):
            return finish('error', 'invalid_event')
        try:
            counts, actions, integration, observed = _snapshot(event, known)
            notices = _notice_rows(event)
        except (KeyError, TypeError, ValueError):
            return finish('error', 'invalid_event')

        unchanged = cursor == event['cursor']
        replay = bare_cursor and unchanged
        bare_cursor = False
        cursor = event['cursor']
        new = actions.keys() - known
        new_notices = [row for row in notices
                       if _notice_key(row) not in known_notices]
        known_notices.update(_notice_key(row) for row in notices)
        known = observed
        if new and not replay:
            outcome = 'integration'
            for key, (group, row) in actions.items():
                if key in new and group != 'integration':
                    result[group].append(row)
                    outcome = 'action'
            return finish(outcome)
        if new_notices and not replay:
            return finish('notice')

        # Even a source that returns immediately on each change must not spin.
        now = time.monotonic()
        delay = min(start + interval, deadline) - now
        if delay > 0:
            time.sleep(delay)
        interval = min(1, interval * 2) if unchanged or reason == 'timeout' else 0.1


_KINDS = ('monitor', 'mixed', 'review', 'other')
_TOKENS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')


def aggregate_usage(rows):
    """Count sanitized response dicts in one pass, without estimating charges.

    Require a nonblank response_id, kind (monitor/mixed/review/other), and
    nonnegative integer input_tokens, cached_input_tokens, cache_write_input_tokens
    and output_tokens. Cache reads and writes are disjoint parts of input.
    Uncached input includes cache writes. Optional duration_ms is a nonnegative
    integer. Extra fields are ignored.

    Return by_kind (one bucket for each kind), total, duplicates and invalid.
    Each bucket counts responses, the four token fields, uncached_input_tokens,
    duration_ms and timed_responses. Invalid rows never reserve an ID. The first
    valid row for each ID wins across kinds. Only those IDs and counters are
    retained during aggregation. No identifiers are returned.
    """
    fields = (*_TOKENS, 'responses', 'uncached_input_tokens', 'duration_ms', 'timed_responses')
    by_kind = {kind: dict.fromkeys(fields, 0) for kind in _KINDS}
    seen = set()
    duplicates = invalid = 0
    for row in rows:
        try:
            response_id = _identifier(row['response_id'])
            bucket = by_kind[row['kind']]
            values = {field: _count(row[field]) for field in _TOKENS}
            uncached = values['input_tokens'] - values['cached_input_tokens']
            if values['cache_write_input_tokens'] > uncached:
                raise ValueError
            duration = _count(row.get('duration_ms', 0))
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        if response_id in seen:
            duplicates += 1
            continue
        seen.add(response_id)
        for field, value in values.items():
            bucket[field] += value
        bucket['responses'] += 1
        bucket['uncached_input_tokens'] += uncached
        bucket['duration_ms'] += duration
        bucket['timed_responses'] += int('duration_ms' in row)

    total = {field: sum(bucket[field] for bucket in by_kind.values()) for field in fields}
    return dict(by_kind=by_kind, total=total, duplicates=duplicates, invalid=invalid)
