"""Local controller feedback on verified work in a still-open, authorized run.

The original job, consent, task spec and first result stay intact. A continuation
has its own execution record, workspace and retention period, but must use the
same verified Codex thread. A new thread is never a fallback.
"""
import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from . import gateway, guard, ledger, retention, workspace


def instruction(text):
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 4000 or '\0' in text:
        raise ValueError('invalid_feedback')
    prompt = (
        'Continue the same authorized task after controller review. Keep the existing '
        'solution and the original scope, verification command and file restrictions. '
        'Work only in /work, offline. Do not use personal data, credentials, other '
        'projects or external resources. Extend the real implementation and its '
        'tests as needed. Use REPORT for a checkable diff and tests before DONE. '
        'If blocked, use QUESTION. Follow the existing HANDOFF protocol when needed.\n'
        'Aim for at least 16 substantive programming steps across the original thread (exclude the preliminary check) '
        'with real programming and validation. Never split commands just for counts '
        'or repeat completed work.\nController feedback:\n' + text.strip())
    gateway.check_text(prompt)
    return prompt


def _check_rejected_assessment(db, session, history):
    """Only an unambiguously rejected, unanswered initial diagnostic can resume."""
    meta = json.loads(session['meta'])
    if (len(history) != 1 or session['legacy_tools'] or session['legacy_humans']
            or session['legacy_tokens'] or meta.get('assessment') is not None
            or meta.get('prior_programming_calls', 0) or session['handoff_ref']):
        raise ValueError('incomplete_prior_session')
    request = history[0]
    fields = json.loads(request['meta'])
    if (fields.get('provider') != 'text' or fields.get('phase') != 'assessment'
            or fields.get('transport_phase') != 'verify' or fields.get('model') != meta.get('model')
            or not request['turn_id'] or not request['sent'] or request['delivered']
            or request['has_output'] or request['response_id'] or request['usage_verified']
            or request['total_tokens'] is not None or request['terminal'] != 'error'
            or request['upstream_status'] != 400 or request['local_status'] != 400):
        raise ValueError('incomplete_prior_session')
    sid = session['session_id']
    errors = db.ledger.errors(sid, request['request_id'])
    if (len(errors) != 1 or errors[0]['error_id'] != request['error_id']
            or errors[0]['stage'] != 'upstream'
            or errors[0]['code'] not in ('http_400', 'invalid_parameter', 'invalid_reasoning', 'invalid_tool')):
        raise ValueError('incomplete_prior_session')
    events = db.ledger.events(sid)
    if any(e['kind'] in ('dispatch', 'tool_call', 'tool_result', 'model_reply') for e in events):
        raise ValueError('incomplete_prior_session')
    if not any(e['kind'] == 'thread' and e['outcome'] == 'exited'
               and json.loads(e['meta']).get('exit') == 0 for e in events):
        raise ValueError('incomplete_prior_session')


def _assessment_history(db, previous):
    from .assessment import QUESTION
    path, data = retention.history(db.root, previous['session_id'])
    if retention._check_rollout(path.name, data, previous['thread_id']) != path:
        raise ValueError('wrong_thread')
    found = False
    for line in data.splitlines():
        event = json.loads(line)
        if event.get('type') != 'response_item':
            continue
        item = event['payload']
        if (item.get('type') not in ('message', 'additional_tools') or
                item.get('role') not in ('user', 'developer', 'system')):
            raise ValueError('incomplete_prior_session')
        if item['role'] == 'user':
            found |= any(p.get('text') == QUESTION for p in item.get('content', []))
    if not found:
        raise ValueError('incomplete_prior_session')
    return hashlib.sha256(data).hexdigest()


def _counter(db, session, cfg, interrupted=False, resume_assessment=False):
    """Audit the whole linked thread. An ordinary handoff starts a new budget."""
    total = 0
    thread = session['thread_id']
    expected = None
    while True:
        sid = session['session_id']
        history = db.ledger.requests(sid)
        meta = json.loads(session['meta'])
        expected_result = ('done', 'verified')
        successful = history
        if resume_assessment:
            _check_rejected_assessment(db, session, history)
            expected_result = ('blocked', 'upstream_error')
            successful = []
        elif interrupted and total == 0:
            expected_result = ('blocked', session['reason'])
            last = history[-1] if history else {}
            if not last.get('sent') or last.get('delivered') or last.get('upstream_status') != 200:
                raise ValueError('incomplete_prior_session')
            phase = json.loads(last['meta']).get('transport_phase')
            body_timeout = (session['reason'] == 'timeout' and phase == 'body'
                            and last['terminal'] == 'timeout' and not last['usage_verified'])
            lost_delivery = (session['reason'] == 'incomplete_turn' and phase == 'verify'
                             and last['terminal'] == 'complete' and last['usage_verified']
                             and last['local_status'] == 200 and last['has_output'])
            if not (body_timeout or lost_delivery):
                raise ValueError('incomplete_prior_session')
            successful = history[:-1]
        if ((session['state'], session['reason']) != expected_result or
                not thread or session['thread_id'] != thread or not history or
                session['legacy_calls'] != len(history) or
                meta.get('model') != cfg['model'] or
                meta.get('manifest') != cfg['pin']['manifest_id'] or
                any(not (r['sent'] and r['delivered'] and r['usage_verified'] and
                         r['terminal'] == 'complete' and r['upstream_status'] == r['local_status'] == 200)
                    for r in successful)):
            raise ValueError('incomplete_prior_session')
        total += len(history)
        parent = meta.get('resume_from')
        prior = meta.get('prior_calls', 0)
        if (type(prior) is not int or prior < 0 or
                (expected is not None and prior + len(history) != expected)):
            raise ValueError('invalid_resume_chain')
        prev = None
        if session['ordinal'] > 1:
            prev = db.ledger.session_for(session['run'], session['task'], session['ordinal'] - 1)
            if not prev or session['predecessor_id'] != prev['session_id']:
                raise ValueError('invalid_resume_chain')
        if resume_assessment and bool(parent) != (meta.get('resumed_assessment') is True):
            raise ValueError('invalid_resume_chain')
        resume_assessment = meta.get('resumed_assessment') is True
        if not parent:
            if prior or (prev and (prev['thread_id'] == thread or prev['state'] != 'queued'
                                    or prev['reason'] != 'handoff')):
                raise ValueError('invalid_resume_chain')
            return total
        if not prev or prev['session_id'] != parent or not prior:
            raise ValueError('invalid_resume_chain')
        expected = prior
        session = prev


def _recovery_patch(db, previous, digest):
    """Only an explicitly reviewed, scoped, inactive workspace can be recovered."""
    sid = previous['session_id']
    folder = db.root / previous['run'] / previous['task']
    segment = folder / ('s%d' % previous['ordinal'])
    row = retention._lookup(db.root, sid)
    owned = retention._owned(db.root, sid, row) if row else None
    if not owned or owned['running'] or not owned.get('finished_at'):
        raise ValueError('history_unavailable')
    from .engine import safe_workspace
    safe_workspace(segment / 'work')
    spec = json.loads(db.get((previous['run'], previous['task']))['spec'])
    with tempfile.TemporaryDirectory(dir=segment) as t:
        temp = Path(t) / 'recovery.patch'
        files = workspace.collect(folder/'base', segment/'work', temp, spec['write'], gateway.check_text)
        candidate = temp.read_bytes()
        if previous['reason'] == 'upstream_error' and (files or candidate):
            raise ValueError('artifact_changed')
        if not files and (previous['reason'] not in ('incomplete_turn', 'upstream_error') or candidate or
                          workspace.content_manifest(segment/'work') != workspace.content_manifest(folder/'base')):
            raise ValueError('artifact_changed')
        if hashlib.sha256(candidate).hexdigest() != digest:
            raise ValueError('artifact_changed')
        gateway.check_text(candidate.decode())
        output = segment / 'recovery.patch'
        if output.exists():
            if guard.check(db, output).read_bytes() != candidate:
                raise ValueError('artifact_changed')
        else:
            os.replace(temp, output)
            guard.seal(db, output)
    return candidate


def _binding(db, previous, cfg, recovery_digest=None, *, resume_assessment=False):
    sid = previous['session_id']
    auth = cfg['authorization']
    run, name, num = previous['run'], previous['task'], previous['ordinal']
    if (auth['run'] != run or auth['vision'] or num >= cfg['max_sessions'] or
            previous['handoff_ref'] or not cfg.get('auto_review', True)):
        raise ValueError('followup_not_available')
    status = retention.public_status(db.root, sid)
    if not status or not status['has_history'] or status['expires_at'] <= time.time():
        raise ValueError('history_unavailable')
    folder = db.root / run / name
    # Only independent work with the exact original base can be reopened.
    if workspace.content_manifest(folder / 'base')['digest'] != auth['material_digest']:
        raise ValueError('snapshot_changed')
    interrupted = recovery_digest is not None
    if resume_assessment and (not cfg.get('ability_check')
            or recovery_digest != hashlib.sha256(b'').hexdigest()):
        raise ValueError('invalid_assessment_recovery')
    calls = _counter(db, previous, cfg, interrupted=interrupted, resume_assessment=resume_assessment)
    assessment = {}
    if resume_assessment:
        assessment = dict(resume_assessment=True, history_digest=_assessment_history(db, previous))
    if interrupted:
        candidate = _recovery_patch(db, previous, recovery_digest)
    else:
        candidate = guard.check(db, folder / f's{num}' / 'candidate.patch').read_bytes()
        if not candidate or guard.check(db, folder / 'result.patch').read_bytes() != candidate:
            raise ValueError('artifact_changed')
    # Leave room to implement, check and receive review before the warning.
    if (calls + 3 >= min(cfg['handoff_at'], cfg['stop_at'], 80) or
            previous['legacy_tokens'] >= cfg['warn_tokens']):
        raise ValueError('thread_budget_exhausted')
    return dict(resume_from=sid, thread_id=previous['thread_id'], calls=calls,
                digest=hashlib.sha256(candidate).hexdigest(), plan=auth['plan_digest'],
                expires_at=status['expires_at'], **assessment, **(
                    dict(recovery_digest=recovery_digest, recovery_reason=previous['reason']) if interrupted else {}))


def enqueue(db, cfg, items):
    """Queue one versioned batch atomically without opening a model connection."""
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError('invalid_feedback')
    prepared = {}
    run = None
    for item in items:
        resume_assessment = isinstance(item, dict) and item.get('resume_assessment') is True
        field = 'resume_assessment' if resume_assessment else 'feedback'
        if (not isinstance(item, dict) or set(item) - {'recovery_digest'} != {'session_id', 'version', field}
                or type(item['version']) is not int or not isinstance(item['session_id'], str)):
            raise ValueError('invalid_feedback')
        # A refused pre-task check has no previous programming assignment.
        # Engine will reconstruct the original authorized task, without extra text.
        prompt = '' if resume_assessment else instruction(item['feedback'])
        previous = db.ledger.session(item['session_id'])
        if not previous or previous['task'] in prepared or (run and previous['run'] != run):
            raise ValueError('invalid_followup_target')
        if run is None:
            run = previous['run']
            live = guard.pin(db, run, cfg)
        target = previous['task']
        recovery = item.get('recovery_digest')
        if 'recovery_digest' in item and (not isinstance(recovery, str) or
                not re.fullmatch('[a-f0-9]{64}', recovery)):
            raise ValueError('invalid_feedback')
        binding = _binding(db, previous, live, recovery, resume_assessment=resume_assessment)
        record = dict(binding, prompt=prompt, prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest())
        prepared[target] = (item['version'], previous['ordinal'], record)
    with db.tx() as sql:
        if ((db.root / run / 'integration.json').exists() or (db.root / run / 'merged').exists()
                or (not any('recovery_digest' in rec for _, _, rec in prepared.values())
                    and not sql.execute("SELECT 1 FROM jobs WHERE run=? AND state IN ('queued','running','waiting')",
                                        (run,)).fetchone())):
            raise ValueError('integration_closed')
        jobs = sql.execute('SELECT name,state,spec FROM jobs WHERE run=?', (run,)).fetchall()
        for job in jobs:
            deps = json.loads(job['spec']).get('deps', [])
            if ((job['name'] in prepared and deps) or
                    (set(deps) & prepared.keys() and job['state'] != 'queued')):
                raise ValueError('dependent_work_started')
        if not sql.execute("""SELECT 1 FROM route_consents WHERE used_run=? AND status='used'
                            AND revoked_at IS NULL AND plan_digest=?""",
                           (run, live['authorization']['plan_digest'])).fetchone():
            raise ValueError('consent_revoked')
        for name, (version, ordinal, record) in prepared.items():
            recovery = 'recovery_digest' in record
            expected = ('blocked', record['recovery_reason']) if recovery else ('done', 'verified')
            if sql.execute("""UPDATE jobs SET state='queued',reason='followup',version=version+1
                WHERE run=? AND name=? AND state=? AND reason=?
                  AND session=? AND version=?""", (run, name, *expected, ordinal, version)).rowcount != 1:
                raise ValueError('stale_followup')
            if recovery:
                # Carry only this task's existing one-run reservation. No extra
                # capacity or extension of its expiry. Never replay a request.
                source = sql.execute('SELECT value FROM meta WHERE key=?',
                                     ('operator-admission:' + record['resume_from'],)).fetchone()
                limit = sql.execute("SELECT value FROM meta WHERE key='operator-admission'").fetchone()
                if source and limit:
                    source, limit = json.loads(source[0]), json.loads(limit[0])
                    if (limit['run'] == run == source['run'] and source['task'] == name
                            and limit['digest'] == record['plan'] and name in limit['tasks']
                            and limit['expires_at'] == source['expires_at'] > time.time()):
                        limit['tasks'][name] = version + 1
                        sql.execute("UPDATE meta SET value=? WHERE key='operator-admission'",
                                    (json.dumps(limit),))
            next_id = ledger.session_id_for(run, name, ordinal + 1)
            sql.execute('INSERT INTO meta(key,value) VALUES(?,?)',
                        ('followup:' + next_id, json.dumps(record)))
    return dict(run=run, queued=list(prepared), state='queued')


def pickup(db, key, session, cfg):
    """Validate immutable feedback and carry the spent calls into this segment."""
    num = session['ordinal']
    if num == 1:
        return None
    previous = db.ledger.session_for(*key, num - 1)
    record = db.meta('followup:' + session['session_id'])
    if not record and (not previous or previous['state'] != 'done'):
        return None
    if not record or not previous or session['predecessor_id'] != previous['session_id']:
        raise ValueError('invalid_followup_target')
    prompt = record.pop('prompt')
    digest = record.pop('prompt_sha256', None)
    if (not isinstance(prompt, str) or digest != hashlib.sha256(prompt.encode()).hexdigest()
            or (record.get('resume_assessment') and prompt)
            or record != _binding(db, previous, cfg, record.get('recovery_digest'),
                                  resume_assessment=record.get('resume_assessment') is True)):
        raise ValueError('followup_changed')
    gateway.check_text(prompt)
    return dict(cfg, resume=record, handoff_at=cfg['handoff_at'] - record['calls'],
                stop_at=min(80, cfg['stop_at']) - record['calls']), prompt


def restore(db, live, resume):
    """Install one history in the pinned client's newly created private HOME.

    Called immediately after initialize and before any task input. Traverse
    directories with dir_fd handles, never replacing files or following links.
    """
    if resume['expires_at'] <= time.time():
        raise ValueError('history_unavailable')
    relative, payload = retention.history(db.root, resume['resume_from'])
    if resume.get('resume_assessment') and hashlib.sha256(payload).hexdigest() != resume['history_digest']:
        raise ValueError('history_unavailable')
    if retention._check_rollout(relative.name, payload, resume['thread_id']) != relative:
        raise ValueError('wrong_thread')
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    with contextlib.ExitStack() as stack:
        def directory(name, parent=None):
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        current = directory(live)
        homes = [n for n in os.listdir(current) if re.fullmatch(r'relay-session-[a-z0-9_-]+', n)]
        if len(homes) != 1:
            raise ValueError('invalid_runtime_tree')
        for part in (homes[0], 'home', '.codex'):
            current = directory(part, current)
        owner = os.fstat(current)
        for part in relative.parts[:-1]:
            try:
                os.mkdir(part, mode=0o700, dir_fd=current)
            except FileExistsError:
                current = directory(part, current)
            else:
                current = directory(part, current)
                os.fchown(current, owner.st_uid, owner.st_gid)
        fd = os.open(relative.name, os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT,
                     0o600, dir_fd=current)
        with os.fdopen(fd, 'wb') as out:
            out.write(payload)
            out.flush()
            os.fchown(fd, owner.st_uid, owner.st_gid)
        return '/relay-state/' + homes[0] + '/home/.codex/' + relative.as_posix()
