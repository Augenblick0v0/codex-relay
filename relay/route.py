"""Consent-bound routing for Codex Relay dispatch (T11).

The MCP surface can dispatch a validated plan under the configured local
policy. Manual requests use ``prepare`` and require a separate approval.
``approve`` and ``revoke`` are imported by the trusted web administration layer only.

A consent binds the actual material snapshot digest, repository, destination,
plan/source references and versions.  One approved consent can be consumed by
exactly one run; every later check re-reads the live configuration and the
local snapshot, so a revoked consent or changed destination stops the engine.
"""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from . import store as _store
from . import bundles, vision_config, workspace
from .store import CONF


class RouteError(ValueError):
    """A consent, scope or destination check failed."""


# ---------------------------------------------------------------------------
# small canonical helpers


def _now() -> int:
    return time.time_ns()


def _canon(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def _digest(value) -> str:
    return hashlib.sha256(_canon(value)).hexdigest()


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def destination(cfg) -> dict:
    """The text destination a consent is bound to (not a secret)."""
    return {'api_base_url': cfg.get('api_base_url', ''), 'model': cfg.get('model', '')}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS route_consents(
  consent_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  plan_version TEXT NOT NULL,
  source TEXT NOT NULL,
  source_id TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL,
  paths TEXT NOT NULL,
  tasks TEXT NOT NULL,
  destination TEXT NOT NULL,
  material_digest TEXT NOT NULL,
  material_count INTEGER NOT NULL,
  material_bytes INTEGER NOT NULL,
  baseline TEXT NOT NULL,
  vision INTEGER NOT NULL DEFAULT 0,
  vision_version TEXT NOT NULL DEFAULT '',
  vision_destination TEXT NOT NULL DEFAULT '',
  plan_digest TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  approved_at INTEGER,
  revoked_at INTEGER,
  used_run TEXT,
  used_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS route_consents_used_run
  ON route_consents(used_run) WHERE used_run IS NOT NULL;
CREATE TABLE IF NOT EXISTS route_runs(
  run TEXT PRIMARY KEY,
  consent_id TEXT NOT NULL,
  plan_digest TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS route_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  consent_id TEXT NOT NULL,
  action TEXT NOT NULL,
  actor TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS route_policy(
  consent_id TEXT PRIMARY KEY,
  plan_digest TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  used_run TEXT,
  used_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS route_policy_digest
  ON route_policy(plan_digest);
"""


def _ensure(db) -> None:
    with db.tx() as conn:
        conn.executescript(_SCHEMA)


def _event(conn, consent_id, action, actor, detail=None) -> None:
    conn.execute(
        'INSERT INTO route_events(consent_id,action,actor,detail,at) VALUES(?,?,?,?,?)',
        (consent_id, action, actor, _dump(detail or {}), _now()))


def _reference(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise RouteError('bad_plan_reference_' + field)
    return value.strip()


def _scope(args) -> dict:
    return {'repo': args['repo'], 'public': args['public'],
            'paths': copy.deepcopy(args['paths']),
            'tasks': copy.deepcopy(args['tasks'])}


def _preview_manifest(db, spec, scan, export) -> dict:
    """Run the same export the real submit would do, into a throwaway tree."""
    holder = Path(tempfile.mkdtemp(prefix='.route-', dir=str(db.root)))
    try:
        dest = holder / 'base'
        (export or workspace.export)(Path(spec['repo']), dest, spec['paths'], scan)
        return workspace.content_manifest(dest)
    finally:
        shutil.rmtree(holder, ignore_errors=True)


def _vision_destination(view):
    values = view.get('values') or {}
    pid = values.get('default_profile') or ''
    for profile in values.get('profiles') or []:
        if profile.get('id') == pid:
            return {'profile': pid,
                    'protocol': profile.get('protocol'),
                    'api_base_url': profile.get('api_base_url'),
                    'model': profile.get('model')}
    return None


def _vision_binding() -> dict:
    try:
        view = vision_config.read_config(CONF)
    except Exception as exc:
        raise RouteError('vision_unavailable') from exc
    values = view.get('values') or {}
    if not values.get('enabled'):
        raise RouteError('vision_unavailable')
    dest = _vision_destination(view)
    if dest is None:
        raise RouteError('vision_unavailable')
    ready = view.get('key_ready') or {}
    if dest['profile'] in ready and not ready[dest['profile']]:
        raise RouteError('vision_unavailable')
    return {'version': view.get('version', ''), 'destination': dest}


def _summary(row) -> dict:
    r = dict(row)
    vision = None
    if r['vision']:
        vision = {
            'version': r['vision_version'],
            'destination': json.loads(r['vision_destination']),
            'image_export': True,
            'text_handoff': True,
            'confirmation_required': True,
            'notice': '图片将外发给上述视觉目的地；识图返回的文字将转交文本上游。',
        }
    return {
        'consent_id': r['consent_id'],
        'status': r['status'],
        'created_at': r['created_at'],
        'plan': {'id': r['plan_id'], 'version': r['plan_version']},
        'source': {'name': r['source'], 'id': r['source_id']},
        'repo': r['repo'],
        'paths': json.loads(r['paths']),
        'tasks': json.loads(r['tasks']),
        'destination': json.loads(r['destination']),
        'material': {'digest': r['material_digest'],
                     'count': r['material_count'],
                     'bytes': r['material_bytes']},
        'baseline': json.loads(r['baseline']),
        'plan_digest': r['plan_digest'],
        'vision': vision,
        'vision_version': r['vision_version'] if r['vision'] else '',
        'approved_at': r['approved_at'],
        'revoked_at': r['revoked_at'],
        'used_run': r['used_run'],
        'used_at': r['used_at'],
    }


# ---------------------------------------------------------------------------
# MCP-reachable: prepare / submit


def _scope_facts(root, repo, paths):
    if bundles.is_bundle(root, Path(repo)):
        # Present the exact file list in the approval view, including nested names.
        selected = [item['path'] for item in workspace.content_manifest(Path(repo))['files']
                    if _store.under(item['path'], paths)]
        return dict(git=False, head=None, dirty=[], untracked=[], files=selected, source='bundle')
    facts = workspace.repo_facts(Path(repo), paths)
    # Directory exports select tracked files only. Never publish sibling names.
    facts['untracked'] = sorted(set(facts['untracked']).intersection(paths))
    return facts


def _validated_request(db, args, cfg, scan, export, *, enforce_enabled=False):
    """Run the shared plan and material checks used by both entry points.

    ``prepare`` keeps its historical preview behaviour (scope validation is
    independent of the global dispatch switch).  The trusted policy entry
    point passes ``enforce_enabled=True`` so store.validate sees the live
    switch exactly as submit would.
    """
    allowed = {'repo', 'public', 'paths', 'tasks', 'plan_id', 'plan_version',
               'source', 'source_id', 'vision', 'confirm_untracked'}
    if not isinstance(args, dict) or set(args) - allowed:
        raise RouteError('invalid_arguments')
    for key in ('repo', 'public', 'paths', 'tasks', 'plan_id', 'plan_version', 'source'):
        if key not in args:
            raise RouteError('invalid_arguments')
    plan_id = _reference(args['plan_id'], 'plan_id')
    plan_version = _reference(args['plan_version'], 'plan_version')
    source = _reference(args['source'], 'source')
    source_id = args.get('source_id', '')
    if not isinstance(source_id, str) or len(source_id) > 200:
        raise RouteError('bad_plan_reference_source_id')
    vision = args.get('vision', False)
    if type(vision) is not bool:
        raise RouteError('invalid_arguments')
    for text in (plan_id, plan_version, source, source_id):
        if text:
            scan(text)

    spec = _scope(args)
    if enforce_enabled:
        check_cfg = cfg
    else:
        # Scope validation is independent of the global dispatch switch: a plan
        # may be prepared while disabled, but submit will still be refused by
        # store.validate until an administrator enables the service.
        check_cfg = dict(cfg)
        check_cfg['enabled'] = True
    _store.validate(spec, check_cfg, scan, root=db.root)

    facts = _scope_facts(db.root, spec['repo'], spec['paths'])
    manifest = _preview_manifest(db, spec, scan, export)
    for item in manifest['files']:
        scan(item['path'])
    selected = set(item['path'] for item in manifest['files'])
    if not selected:
        raise RouteError('empty_material')
    if facts.get('source') == 'bundle' and set(facts['files']) != selected:
        raise RouteError('material_changed')
    if set(facts['untracked']) & selected and args.get('confirm_untracked') is not True:
        raise RouteError('untracked_confirmation_required')
    vision_binding = _vision_binding() if vision else None

    binding = {
        'plan_id': plan_id,
        'plan_version': plan_version,
        'source': source,
        'source_id': source_id,
        'repo': spec['repo'],
        'paths': spec['paths'],
        'tasks': spec['tasks'],
        'destination': destination(cfg),
        'material_digest': manifest['digest'],
        'material_count': manifest['count'],
        'material_bytes': manifest['total_bytes'],
        'baseline': facts,
        'vision': vision_binding,
    }
    plan_digest = _digest(binding)
    return {'spec': spec, 'plan_id': plan_id, 'plan_version': plan_version,
            'source': source, 'source_id': source_id, 'facts': facts,
            'manifest': manifest, 'vision_binding': vision_binding,
            'plan_digest': plan_digest}


def prepare(db, args, cfg, scan=None, export=None):
    """Record a pending, material-bound consent request.  Never approves it."""
    _ensure(db)
    scan = scan or (lambda _text: None)
    export = export or workspace.export
    req = _validated_request(db, args, cfg, scan, export)
    spec = req['spec']
    manifest = req['manifest']
    facts = req['facts']
    vision_binding = req['vision_binding']
    plan_digest = req['plan_digest']
    plan_id = req['plan_id']
    plan_version = req['plan_version']
    source = req['source']
    source_id = req['source_id']
    consent_id = 'cns-' + uuid.uuid4().hex[:20]
    with db.tx() as conn:
        prior=conn.execute("SELECT * FROM route_consents WHERE plan_digest=? AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",(plan_digest,)).fetchone()
        if prior is not None:
            return _summary(prior)
        conn.execute(
            """INSERT INTO route_consents(
                consent_id,status,plan_id,plan_version,source,source_id,repo,paths,tasks,
                destination,material_digest,material_count,material_bytes,baseline,
                vision,vision_version,vision_destination,plan_digest,created_at)
               VALUES(?, 'pending', ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (consent_id, plan_id, plan_version, source, source_id, spec['repo'],
             _dump(spec['paths']), _dump(spec['tasks']), _dump(destination(cfg)),
             manifest['digest'], manifest['count'], manifest['total_bytes'], _dump(facts),
             int(bool(vision_binding)),
             vision_binding['version'] if vision_binding else '',
             _dump(vision_binding['destination']) if vision_binding else '',
             plan_digest, _now()))
        _event(conn, consent_id, 'prepared', 'mcp', {'vision': bool(vision_binding)})
        row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                           (consent_id,)).fetchone()
    return _summary(row)


def submit(db, args, cfg, scan=None, export=None):
    """Consume one approved consent and create exactly one run."""
    _ensure(db)
    scan = scan or (lambda _text: None)
    export = export or workspace.export
    if not isinstance(args, dict):
        raise RouteError('invalid_arguments')
    consent_id = args.get('consent')
    if not isinstance(consent_id, str) or not consent_id:
        raise RouteError('consent_not_found')

    with db.tx() as conn:
        row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                           (consent_id,)).fetchone()
    if row is None:
        raise RouteError('consent_not_found')
    if row['revoked_at'] is not None:
        raise RouteError('consent_revoked')
    if row['status'] == 'pending':
        raise RouteError('consent_not_approved')
    if row['status'] == 'used' or row['used_run'] is not None:
        raise RouteError('consent_already_used')
    if row['status'] != 'approved':
        raise RouteError('consent_not_approved')

    allowed = {'consent', 'repo', 'public', 'paths', 'tasks', 'plan_id',
               'plan_version', 'source', 'source_id'}
    if set(args) - allowed:
        raise RouteError('invalid_arguments')
    for key in ('repo', 'public', 'paths', 'tasks', 'plan_id', 'plan_version', 'source'):
        if key not in args:
            raise RouteError('invalid_arguments')
    if args.get('source_id', '') != row['source_id']:
        raise RouteError('plan_mismatch')
    if (args['plan_id'] != row['plan_id'] or args['plan_version'] != row['plan_version']
            or args['source'] != row['source']):
        raise RouteError('plan_mismatch')
    spec = _scope(args)
    _store.validate(spec, cfg, scan, root=db.root)
    if (row['repo'] != spec['repo'] or json.loads(row['paths']) != spec['paths']
            or json.loads(row['tasks']) != spec['tasks']):
        raise RouteError('plan_mismatch')
    if json.loads(row['destination']) != destination(cfg):
        raise RouteError('destination_changed')
    if row['vision']:
        try:
            view = vision_config.read_config(CONF)
        except Exception as exc:
            raise RouteError('vision_unavailable') from exc
        if not (view.get('values') or {}).get('enabled'):
            raise RouteError('vision_disabled')
        if view.get('version') != row['vision_version']:
            raise RouteError('vision_version_changed')
        if _vision_destination(view) != json.loads(row['vision_destination']):
            raise RouteError('vision_destination_changed')
    if _scope_facts(db.root, spec['repo'], spec['paths']) != json.loads(row['baseline']):
        raise RouteError('baseline_changed')
    rid = uuid.uuid4().hex
    def bind(conn, base):
        # Consume approval and expose the verified queue in the same transaction.
        manifest = workspace.content_manifest(base)
        if (manifest['digest'] != row['material_digest'] or manifest['count'] != row['material_count']
                or manifest['total_bytes'] != row['material_bytes']):
            raise RouteError('material_changed')
        changed = conn.execute(
            "UPDATE route_consents SET status='used', used_run=?, used_at=? "
            "WHERE consent_id=? AND status='approved' AND used_run IS NULL AND revoked_at IS NULL",
            (rid, _now(), consent_id)).rowcount
        if changed != 1:
            raise RouteError('consent_already_used')
        conn.execute('INSERT INTO route_runs(run,consent_id,plan_digest,created_at) '
                     'VALUES(?,?,?,?)', (rid, consent_id, row['plan_digest'], _now()))
        _event(conn, consent_id, 'submitted', 'mcp', {'run': rid})

    try:
        db.submit(spec,cfg,scan,export,rid=rid,bind=bind)
    except Exception:
        # Remove only this request's uncommitted copy, never an existing run.
        with db.tx() as conn:
            if not conn.execute("SELECT 1 FROM runs WHERE id=?",(rid,)).fetchone():
                shutil.rmtree(db.root/rid,ignore_errors=True)
        raise
    return {'run': rid, 'consent_id': consent_id}


# ---------------------------------------------------------------------------
# Trusted local policy: one-shot plan dispatch (T02)


class _PolicyReuse(Exception):
    """Internal signal: a concurrent caller already consumed this plan."""

    def __init__(self, result):
        super().__init__('policy_reuse')
        self.result = result


def _policy_rows(conn, source, plan_id, plan_version, repo):
    return conn.execute(
        'SELECT consent_id,plan_digest,status,used_run,revoked_at FROM route_consents '
        'WHERE source=? AND plan_id=? AND plan_version=? AND repo=? '
        'ORDER BY created_at, rowid',
        (source, plan_id, plan_version, repo)).fetchall()


def _policy_outcome(rows, plan_digest):
    """Classify what an auto request for this plan identity may do.

    ``None`` means no record for this identity exists and a policy consent
    may be minted.  A dict means the exact same material was already
    dispatched and is returned as reused.  Revoked, differing, or not yet
    approved records always refuse: auto dispatch never approves anything.
    """
    for row in rows:
        if row['revoked_at'] is not None or row['status'] == 'revoked':
            raise RouteError('policy_revoked')
    for row in rows:
        if row['used_run'] is not None:
            if row['plan_digest'] == plan_digest:
                return {'run': row['used_run'], 'consent_id': row['consent_id'],
                        'reused': True}
            raise RouteError('policy_plan_changed')
    if rows:
        raise RouteError('policy_consent_exists')
    return None


def _overlap(conn, req, cfg):
    """Do not fund duplicate work just because the caller changed a plan id."""
    spec=req['spec']
    rows=conn.execute("""SELECT c.* FROM route_consents c WHERE repo=? AND used_run IS NOT NULL
        AND revoked_at IS NULL AND status='used' AND EXISTS (SELECT 1 FROM jobs j
        WHERE j.run=c.used_run AND j.state IN ('queued','running','waiting','paused','done','handoff_ready'))""",
        (spec['repo'],)).fetchall()
    for row in rows:
        old=json.loads(row['tasks'])
        if (row['material_digest']==req['manifest']['digest'] and json.loads(row['baseline'])==req['facts']
                and json.loads(row['destination'])==destination(cfg) and json.loads(row['paths'])==spec['paths']
                and not row['vision'] and req['vision_binding'] is None and old==spec['tasks']):
            raise RouteError('duplicate_task_existing_run')
        if conn.execute("SELECT 1 FROM jobs WHERE run=? AND state IN ('queued','running','waiting','paused')",
                        (row['used_run'],)).fetchone():
            for first in old:
                for second in spec['tasks']:
                    if (any(_store.under(p, first['write']) for p in second['write']) or
                            any(_store.under(p,second['write']) for p in first['write'])):
                        raise RouteError('overlapping_active_work')


def _assert_vision_live(binding):
    """Re-read the live vision view against a previously captured binding."""
    try:
        view = vision_config.read_config(CONF)
    except Exception as exc:
        raise RouteError('vision_unavailable') from exc
    if not (view.get('values') or {}).get('enabled'):
        raise RouteError('vision_disabled')
    if view.get('version') != binding['version']:
        raise RouteError('vision_version_changed')
    if _vision_destination(view) != binding['destination']:
        raise RouteError('vision_destination_changed')


def dispatch_plan(db, args, cfg, scan=None, export=None):
    """One-shot trusted dispatch for a plan when the host has enabled it.

    ``cfg['auto_start']`` is administrator-controlled configuration, never
    request input.  This entry point reuses prepare's complete validation
    and material binding, then in one write transaction records an
    actor='policy' event and consumes its private pending policy record.
    A later call for the same plan returns the existing run as reused; a
    revoked or changed plan is refused and never replayed.
    """
    _ensure(db)
    from . import gateway
    scan = scan or gateway.check_text
    export = export or workspace.export
    if not isinstance(args, dict):
        raise RouteError('invalid_arguments')
    allowed = {'repo', 'public', 'paths', 'tasks', 'plan_id', 'plan_version',
               'source', 'source_id', 'vision', 'confirm_untracked'}
    if set(args) - allowed:
        raise RouteError('invalid_arguments')
    for key in ('repo', 'public', 'paths', 'tasks', 'plan_id', 'plan_version', 'source'):
        if key not in args:
            raise RouteError('invalid_arguments')
    if cfg.get('auto_start') is not True:
        raise RouteError('policy_auto_start_disabled')
    if not cfg.get('enabled'):
        raise RouteError('dispatch_disabled')
    source = args.get('source')
    if not isinstance(source, str) or source.strip() != 'plan':
        raise RouteError('policy_source_required')
    if args.get('public') is not True:
        raise RouteError('policy_public_required')

    req = _validated_request(db, args, cfg, scan, export, enforce_enabled=True)
    plan_digest = req['plan_digest']
    vision_binding = req['vision_binding']
    if vision_binding is not None:
        _assert_vision_live(vision_binding)

    with db.tx() as conn:
        outcome = _policy_outcome(
            _policy_rows(conn, req['source'], req['plan_id'],
                         req['plan_version'], req['spec']['repo']),
            plan_digest)
    if outcome is not None:
        return dict(outcome, plan_digest=plan_digest)

    rid = uuid.uuid4().hex
    consent_id = 'cns-' + uuid.uuid4().hex[:20]

    def bind(conn, base):
        manifest = workspace.content_manifest(base)
        if (manifest['digest'] != req['manifest']['digest']
                or manifest['count'] != req['manifest']['count']
                or manifest['total_bytes'] != req['manifest']['total_bytes']):
            raise RouteError('material_changed')
        if vision_binding is not None:
            _assert_vision_live(vision_binding)
        outcome = _policy_outcome(
            _policy_rows(conn, req['source'], req['plan_id'],
                         req['plan_version'], req['spec']['repo']),
            plan_digest)
        if outcome is not None:
            raise _PolicyReuse(outcome)
        _overlap(conn,req,cfg)
        conn.execute(
            """INSERT INTO route_consents(
                consent_id,status,plan_id,plan_version,source,source_id,repo,paths,tasks,
                destination,material_digest,material_count,material_bytes,baseline,
                vision,vision_version,vision_destination,plan_digest,created_at)
               VALUES(?, 'pending', ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (consent_id, req['plan_id'], req['plan_version'], req['source'],
             req['source_id'], req['spec']['repo'],
             _dump(req['spec']['paths']), _dump(req['spec']['tasks']),
             _dump(destination(cfg)), req['manifest']['digest'],
             req['manifest']['count'], req['manifest']['total_bytes'],
             _dump(req['facts']), int(bool(vision_binding)),
             vision_binding['version'] if vision_binding else '',
             _dump(vision_binding['destination']) if vision_binding else '',
             plan_digest, _now()))
        conn.execute(
            'INSERT INTO route_policy(consent_id,plan_digest,status,created_at) '
            "VALUES(?,?, 'pending', ?)", (consent_id, plan_digest, _now()))
        _event(conn, consent_id, 'policy_authorized', 'policy',
               {'plan_digest': plan_digest, 'vision': bool(vision_binding)})
        changed = conn.execute(
            "UPDATE route_policy SET status='used', used_run=?, used_at=? "
            "WHERE consent_id=? AND status='pending'",
            (rid, _now(), consent_id)).rowcount
        if changed != 1:
            raise RouteError('policy_not_pending')
        changed = conn.execute(
            "UPDATE route_consents SET status='used', used_run=?, used_at=? "
            "WHERE consent_id=? AND status='pending' AND used_run IS NULL AND revoked_at IS NULL",
            (rid, _now(), consent_id)).rowcount
        if changed != 1:
            raise RouteError('policy_not_pending')
        conn.execute('INSERT INTO route_runs(run,consent_id,plan_digest,created_at) '
                     'VALUES(?,?,?,?)', (rid, consent_id, plan_digest, _now()))
        _event(conn, consent_id, 'policy_dispatched', 'policy',
               {'run': rid, 'plan_digest': plan_digest})

    try:
        db.submit(req['spec'], cfg, scan, export, rid=rid, bind=bind)
    except _PolicyReuse as reuse:
        with db.tx() as conn:
            if not conn.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone():
                shutil.rmtree(db.root / rid, ignore_errors=True)
        return dict(reuse.result, plan_digest=plan_digest)
    except Exception:
        with db.tx() as conn:
            if not conn.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone():
                shutil.rmtree(db.root / rid, ignore_errors=True)
        raise
    return {'run': rid, 'consent_id': consent_id, 'reused': False,
            'plan_digest': plan_digest}


# ---------------------------------------------------------------------------
# Web administration only: approval, revocation, listing


def pending(db, include_all=False):
    """Return redacted consent summaries (only pending by default)."""
    _ensure(db)
    with db.tx() as conn:
        if include_all:
            rows = conn.execute('SELECT * FROM route_consents ORDER BY created_at DESC').fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM route_consents WHERE status='pending' "
                "ORDER BY created_at DESC").fetchall()
    return [_summary(row) for row in rows]


def approve(db, consent_id, confirm_vision=False, *, confirm_untracked=False, attachments=None):
    """Move a pending consent to approved.  Call this from the Web admin only.

    For a vision consent the administrator must pass ``confirm_vision=True``
    after the page has shown both 图片外发 and 文字转交.
    """
    _ensure(db)
    with db.tx() as conn:
        row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                           (consent_id,)).fetchone()
        if row is None:
            raise RouteError('consent_not_found')
        if row['revoked_at'] is not None:
            raise RouteError('consent_revoked')
        if row['status'] == 'approved':
            return _summary(row)
        if row['status'] != 'pending':
            raise RouteError('consent_not_pending')
        if json.loads(row['baseline']).get('untracked') and confirm_untracked is not True:
            raise RouteError('untracked_confirmation_required')
        if row['vision'] and confirm_vision is not True:
            raise RouteError('vision_confirmation_required')
        if row['vision']:
            from .media import inventory
            if inventory(db.root, _summary(row)) != ({} if attachments is None else attachments):
                raise RouteError('images_changed')
        conn.execute(
            "UPDATE route_consents SET status='approved', approved_at=? "
            "WHERE consent_id=? AND status='pending'", (_now(), consent_id))
        _event(conn, consent_id, 'approved', 'admin',
               {'confirm_vision': bool(confirm_vision), 'confirm_untracked':confirm_untracked is True, 'attachments':attachments or {}})
        row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                           (consent_id,)).fetchone()
    return _summary(row)


def revoke(db, consent_id):
    """Revoke a consent at any time.  check_run then fails immediately."""
    _ensure(db)
    with db.tx() as conn:
        row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                           (consent_id,)).fetchone()
        if row is None:
            raise RouteError('consent_not_found')
        if row['revoked_at'] is None:
            conn.execute(
                "UPDATE route_consents SET status='revoked', revoked_at=? WHERE consent_id=?",
                (_now(), consent_id))
            _event(conn, consent_id, 'revoked', 'admin', {})
            row = conn.execute('SELECT * FROM route_consents WHERE consent_id=?',
                               (consent_id,)).fetchone()
    return _summary(row)


def events(db, consent_id):
    _ensure(db)
    with db.tx() as conn:
        rows = conn.execute(
            'SELECT seq,action,actor,detail,at FROM route_events WHERE consent_id=? '
            'ORDER BY seq', (consent_id,)).fetchall()
    return [dict(row) for row in rows]


def lookup(db, reference):
    """Resolve an existing consent by consent id, run id or plan id."""
    _ensure(db)
    if not isinstance(reference, str) or not reference:
        return None
    with db.tx() as conn:
        row = conn.execute(
            'SELECT * FROM route_consents WHERE consent_id=? OR used_run=? '
            'ORDER BY created_at DESC LIMIT 1', (reference, reference)).fetchone()
        if row is None:
            row = conn.execute(
                'SELECT * FROM route_consents WHERE plan_id=? '
                'ORDER BY created_at DESC LIMIT 1', (reference,)).fetchone()
    return _summary(row) if row is not None else None


# ---------------------------------------------------------------------------
# Engine call: live verification before every dispatched turn


def check_run(db, run, cfg):
    """Re-check a run against its consent, live config and local snapshot.

    Raises RouteError on any mismatch; returns a verification dict otherwise.
    ``vision_version`` is always present and empty when vision was not bound.
    """
    _ensure(db)
    with db.tx() as conn:
        row = conn.execute('SELECT * FROM route_consents WHERE used_run=?',
                           (run,)).fetchone()
        if row is None:
            raise RouteError('run_not_consented')
        link = conn.execute('SELECT consent_id,plan_digest FROM route_runs WHERE run=?',
                            (run,)).fetchone()
        policy = conn.execute('SELECT status,used_run,plan_digest FROM route_policy '
                              'WHERE consent_id=?', (row['consent_id'],)).fetchone()
        runrow = conn.execute('SELECT repo,paths FROM runs WHERE id=?', (run,)).fetchone()
        jobs = conn.execute('SELECT name,spec FROM jobs WHERE run=? ORDER BY rowid',
                            (run,)).fetchall()
    if row['revoked_at'] is not None:
        raise RouteError('consent_revoked')
    if row['status'] != 'used':
        raise RouteError('consent_not_used')
    if link is None or link['consent_id'] != row['consent_id']:
        raise RouteError('route_link_missing')
    if link['plan_digest'] != row['plan_digest']:
        raise RouteError('consent_corrupt')
    # A policy dispatch deliberately has no human approval timestamp. Its
    # consumed policy record must agree on both the plan and the one run.
    if row['approved_at'] is None or policy is not None:
        if (row['approved_at'] is not None or not policy or policy['status'] != 'used'
                or policy['used_run'] != run or policy['plan_digest'] != row['plan_digest']):
            raise RouteError('policy_binding_invalid')
    if runrow is None:
        raise RouteError('unknown_run')
    if not cfg.get('enabled'):
        raise RouteError('dispatch_disabled')
    if not _store.source_allowed(row['repo'], cfg, db.root):
        raise RouteError('repository_not_approved')
    if row['repo'] != runrow['repo']:
        raise RouteError('plan_mismatch')
    if json.loads(row['paths']) != json.loads(runrow['paths']):
        raise RouteError('plan_mismatch')
    tasks = [json.loads(job['spec']) for job in jobs]
    if not tasks:
        raise RouteError('unknown_run')
    if tasks != json.loads(row['tasks']):
        raise RouteError('plan_mismatch')
    if destination(cfg) != json.loads(row['destination']):
        raise RouteError('destination_changed')
    try:
        facts = _scope_facts(db.root, row['repo'], json.loads(row['paths']))
    except Exception as exc:
        raise RouteError('baseline_changed') from exc
    if facts != json.loads(row['baseline']):
        raise RouteError('baseline_changed')

    base = db.root / run / 'base'
    if not base.is_dir():
        raise RouteError('snapshot_missing')
    try:
        manifest = workspace.content_manifest(base)
    except Exception as exc:  # a replaced/symlinked snapshot must not pass
        raise RouteError('snapshot_invalid') from exc
    if any(workspace.is_markdown(item['path']) for item in manifest['files']):
        raise RouteError('markdown_not_allowed')
    if manifest['digest'] != row['material_digest']:
        raise RouteError('snapshot_changed')
    if (manifest['count'] != row['material_count']
            or manifest['total_bytes'] != row['material_bytes']):
        raise RouteError('snapshot_changed')

    if row['vision']:
        try:
            view = vision_config.read_config(CONF)
        except Exception as exc:
            raise RouteError('vision_unavailable') from exc
        values = view.get('values') or {}
        if not values.get('enabled'):
            raise RouteError('vision_disabled')
        if view.get('version') != row['vision_version']:
            raise RouteError('vision_version_changed')
        current = _vision_destination(view)
        if current is None:
            raise RouteError('vision_unavailable')
        if current != json.loads(row['vision_destination']):
            raise RouteError('vision_destination_changed')
        vision_version = row['vision_version']
        vision_destination = json.loads(row['vision_destination'])
    else:
        vision_version = ''
        vision_destination = None

    # A consent row is immutable except for lifecycle columns; make sure its
    # digest still covers the stored binding before handing the run to the engine.
    binding = {
        'plan_id': row['plan_id'],
        'plan_version': row['plan_version'],
        'source': row['source'],
        'source_id': row['source_id'],
        'repo': row['repo'],
        'paths': json.loads(row['paths']),
        'tasks': json.loads(row['tasks']),
        'destination': json.loads(row['destination']),
        'material_digest': row['material_digest'],
        'material_count': row['material_count'],
        'material_bytes': row['material_bytes'],
        'baseline': json.loads(row['baseline']),
        'vision': ({'version': row['vision_version'],
                    'destination': json.loads(row['vision_destination'])}
                   if row['vision'] else None),
    }
    if _digest(binding) != row['plan_digest']:
        raise RouteError('consent_corrupt')

    return {
        'ok': True,
        'run': run,
        'consent_id': row['consent_id'],
        'plan_id': row['plan_id'],
        'plan_version': row['plan_version'],
        'source': row['source'],
        'source_id': row['source_id'],
        'repo': row['repo'],
        'paths': json.loads(row['paths']),
        'destination': json.loads(row['destination']),
        'material_digest': row['material_digest'],
        'material_count': row['material_count'],
        'material_bytes': row['material_bytes'],
        'baseline': json.loads(row['baseline']),
        'plan_digest': row['plan_digest'],
        'vision': bool(row['vision']),
        'vision_version': vision_version,
        'vision_destination': vision_destination,
        'checked_at': _now(),
    }
