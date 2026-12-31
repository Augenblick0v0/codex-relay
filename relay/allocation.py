"""Bind a pre-task diagnostic to its original Codex thread and usage."""
from functools import partial
import json

from . import settings

PRIORITIES = ('simple', 'normal', 'important')
MIN_PROGRAMMING_CALLS = 16


def _meta(row):
    try:
        data = json.loads(row.get('meta') or '{}')
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def successful(rows):
    """Only verified replies delivered to the client count as programming work."""
    return sum(1 for r in rows if r.get('sent') and r.get('delivered')
               and r.get('usage_verified') and r.get('terminal') == 'complete'
               and r.get('local_status') == r.get('upstream_status') == 200
               and _meta(r).get('phase') != 'assessment')


def programming_calls(session, rows):
    prior = _meta(session).get('prior_programming_calls', 0)
    return successful(rows) + (prior if type(prior) is int and 0 <= prior <= 80 else 0)


def _effort_counts(rows):
    """Keep actual wire and reported values separate, per phase of this segment."""
    counts = {}
    for row in rows:
        if not row.get('sent'):
            continue
        meta = _meta(row)
        phase = meta.get('phase')
        if phase not in ('assessment', 'programming'):
            continue
        for field in ('wire_effort', 'reported_effort'):
            value = meta.get(field)
            if value not in settings.EFFORTS or value == 'auto':
                continue
            if field == 'reported_effort' and not (row.get('usage_verified')
                    and row.get('upstream_status') == 200 and row.get('terminal') == 'complete'):
                continue
            bucket = counts.setdefault(phase, {}).setdefault(field, {})
            bucket[value] = bucket.get(value, 0) + 1
    return counts


def handoff_view(rows):
    """Show the latest attempted request's counters without raw headers or text."""
    for row in reversed(rows):
        meta = _meta(row)
        view = {k:meta[k] for k in ('thread_calls','history_assistants','estimated_input','pending_tools')
                if type(meta.get(k)) is int and 0 <= meta[k] <= 2**31-1}
        if 'history_assistants' in view:
            view['history_assistants_estimated'] = True
        if meta.get('handoff_status') in ('warn','rotate_required','unknown'):
            view['handoff_status'] = meta['handoff_status']
        reasons = meta.get('handoff_reasons')
        if isinstance(reasons, list):
            view['handoff_reasons'] = [key for key in ('calls','urgent','assistants','input','warn','rotate_required')
                                       if key in reasons]
        if view:
            return view
    return {}


def summary(session, rows):
    """Whitelist public fields. Neither the response nor the prompt is logged here."""
    result = _meta(session).get('assessment')
    if (not isinstance(result, dict) or result.get('grade') not in ('correct','incorrect','invalid')
            or result.get('effort') not in settings.EFFORTS or result.get('priority') not in PRIORITIES):
        return None
    out = dict(grade=result['grade'], effort=result['effort'], priority=result['priority'],
               programming_calls=programming_calls(session, rows))
    counts = _effort_counts(rows)
    if counts:
        out['effort_counts'] = counts
    return out


def choose_effort(cfg, grade):
    default = cfg.get('reasoning_effort', 'auto')
    return default if grade == 'correct' else cfg.get('degraded_reasoning_effort', default)


def record(db, sid, grade, effort, priority):
    meta = _meta(db.ledger.session(sid))
    result = dict(grade=grade, effort=effort, priority=priority)
    meta['assessment'] = result
    db.ledger.update_session(sid, meta=meta)
    db.ledger.add_event(sid, 'validation', outcome=grade, actor='relay',
                        summary='ability_check', meta=result)


def carry(db, previous, meta, cfg):
    """Restore the original assessment and counter on an actual thread/resume."""
    rows = db.ledger.requests(previous['session_id'])
    meta['prior_programming_calls'] = programming_calls(previous, rows)
    result = summary(previous, rows)
    if result:
        effort = choose_effort(cfg, result['grade'])
        meta['assessment'] = dict(grade=result['grade'], priority=result['priority'], effort=effort)
        return dict(cfg, reasoning_effort=effort)
    return cfg


def rebind(db, run, seats, mapping):
    """Commit a permutation of fresh seats, without touching authorized task specs.

    The batch is stopped at the end of the diagnostic turn. Each slot owns
    its immutable session_id, thread, billing rows and container. Only its
    logical task and the corresponding live task counters can move.
    """
    if set(mapping) != set(seats) or set(mapping.values()) != set(seats):
        raise ValueError('invalid_assignment')
    with db.tx() as sql:
        counters = {}
        for name, sid in seats.items():
            row = sql.execute("""SELECT j.calls,j.tokens,j.tools,j.humans,j.spec
                FROM jobs j JOIN ledger_sessions s ON s.run=j.run AND s.task=j.name
                WHERE j.run=? AND j.name=? AND j.session=s.ordinal AND s.ordinal=1
                AND s.session_id=? AND s.thread_id IS NOT NULL
                AND j.state='running' AND s.state='running'
                AND NOT EXISTS (SELECT 1 FROM coord_stages c WHERE c.session_id=s.session_id)
                AND NOT EXISTS (SELECT 1 FROM ledger_requests r WHERE r.session_id=s.session_id
                    AND (r.terminal!='complete' OR r.delivered!=1
                         OR COALESCE(json_extract(r.meta,'$.phase'),'')!='assessment'))""",
                (run,name,sid)).fetchone()
            if not row or row['calls'] != 1 or row['tools'] or row['humans']:
                raise ValueError('seat_changed')
            counters[name] = row
        if len({tuple(json.loads(r['spec'])['deps']) for r in counters.values()}) != 1:
            raise ValueError('different_baselines')
        # Task names cannot start with a dot. Temporaries never leave this transaction.
        for name, sid in seats.items():
            sql.execute("UPDATE ledger_sessions SET task=? WHERE session_id=?", ('.'+name, sid))
        for name, task in mapping.items():
            sql.execute("UPDATE ledger_sessions SET task=? WHERE session_id=?", (task, seats[name]))
            row = counters[name]
            sql.execute("""UPDATE jobs SET calls=?,tokens=?,version=version+1
                           WHERE run=? AND name=?""", (row['calls'], row['tokens'], run, task))


def batches(db, claimed):
    """Only compete for interchangeable tasks from the same authorized snapshot."""
    from .assessment import Batch
    groups = {}
    for key, cfg in claimed:
        if not cfg.get('ability_check') or cfg.get('authorization', {}).get('vision'):
            continue
        job = db.get(key)
        if job['session'] != 1:
            continue
        spec = json.loads(job['spec'])
        group = (key[0], tuple(spec['deps']))
        groups.setdefault(group, {})[key[1]] = spec.get('priority', 'normal')
    result = {}
    for (run, _), priorities in groups.items():
        if len(set(priorities.values())) < 2:
            continue
        seats = {n: db.ledger.current_session(run, n)['session_id'] for n in priorities}
        batch = Batch(priorities, partial(rebind, db, run, seats))
        for name in priorities:
            result[run,name] = batch
    return result
