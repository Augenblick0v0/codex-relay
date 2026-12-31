"""Fail closed at dispatch and at the network boundary. Estimates never grant slots."""
import hashlib
import json
import os
from pathlib import Path
from . import endpoint, release, route, gateway
from .store import CONF, config

def supported_endpoint(cfg):
    return cfg.get('api_base_url') in (endpoint.DEFAULT_BASE_URL, endpoint.LEGACY_BASE_URL)

def dispatch_enabled(cfg):
    return cfg.get('enabled') is True and cfg.get('model') != 'your-model-id' and supported_endpoint(cfg)

def policy(conf=CONF):
    path=conf/'policy.json'
    data=json.loads(path.read_text()) if path.exists() else {}
    return data.get('values',data)

def resource_slots(cfg,running):
    # Docker enforces each container's memory limit independently of scheduling.
    # A per-container CPU quota is a ceiling, not a reservation of dedicated cores.
    # Platform-following sessions share CPU. The caller still applies account.slots.
    if cfg.get('follow_platform'):
        return max(0,32-running)
    cpu=max(0,int((os.cpu_count() or 1)/cfg['cpu_limit'])-running)
    return min(cpu,max(0,cfg['local_limit']-running))

def ready(db,cfg):
    if not dispatch_enabled(cfg) or db.meta('hold:'+cfg['api_base_url']):
        return False
    releases=release.ReleaseStore(db.root/'releases')
    record=releases.current()
    return bool(record and record.get('source')=='official-sigstore'
                and record['version'] not in releases.summary()['paused'])

def pin(db,run,cfg):
    auth=route.check_run(db,run,cfg)
    if not dispatch_enabled(cfg):
        raise ValueError('dispatch_disabled_or_unsupported_endpoint')
    versions=release.ReleaseStore(db.root/'releases')
    env=versions.claim(run)
    verified=versions.verify_run(run)
    record=versions.state()['releases'][env['codex_version']]
    if (record.get('source')!='official-sigstore'
            or env['runtime_image']!=record['runtime_image']
            or env['codex_version'] in versions.summary()['paused']
            or Path(env['codex_dir'])!=versions.root/record['package']
            or env['bridge_path']!=verified['bridge_path']
            or env['bridge_sha256']!=verified['bridge_sha256']
            or release._package_files(Path(env['codex_dir']))!=record['package_files']):
        raise ValueError('pinned_release_invalid')
    if auth['vision']:
        shim=versions.root/'bridge'/(record['vision_sha256']+'.py')
        if release.sha256_file(shim)!=record['vision_sha256']:
            raise ValueError('vision_bridge_changed')
        env['vision_path']=str(shim)
    options=policy()
    return dict(cfg,image=env['runtime_image'],pin=env,authorization=auth,
                review_timeout=int(options.get('review_timeout',900)),
                auto_review=options.get('auto_review',True))

def live(db,key,cfg,vision=False):
    current=config()
    if not dispatch_enabled(current) or db.meta('hold:'+current['api_base_url']):
        raise ValueError('dispatch_paused')
    authorization=route.check_run(db,key[0],current)
    if (authorization['plan_digest']!=cfg['authorization']['plan_digest']
            or (vision and not authorization['vision']) or db.get(key)['state']!='running'):
        raise ValueError('authorization_changed')
    return True

def scan_artifact(path, data):
    if path.suffix == '.patch':
        from .patchscan import check_patch
        check_patch(data.decode(), gateway.check_text)
    else:
        gateway.check_text(data.decode())


def seal(db,path):
    if not path.is_file() or path.is_symlink():
        raise ValueError('artifact_invalid')
    data=path.read_bytes()
    scan_artifact(path, data)
    db.meta('sealed:'+str(path.relative_to(db.root)),hashlib.sha256(data).hexdigest())

def check(db,path):
    digest=db.meta('sealed:'+str(path.relative_to(db.root)))
    if not digest or path.is_symlink() or not path.is_file():
        raise ValueError('artifact_unsealed')
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=digest:
        raise ValueError('artifact_changed')
    scan_artifact(path, data)
    return path

def _await_snapshot(db):
    """Wait for one already scheduled read without sending or using stale grants."""
    import time
    from .quota_ledger import snapshot_status
    deadline=time.monotonic()+45
    while True:
        snap=db.meta('account')
        if snapshot_status(snap).get('reason') not in ('snapshot_not_ok','snapshot_stale'):
            return
        sync=db.meta('account_sync') or {}
        if sync.get('state') not in ('queued','running') or time.monotonic()>=deadline:
            return
        time.sleep(.5)


def budget(db,key,meta,options):
    """One active session per task. Carry cost across handoffs and price changes."""
    from decimal import Decimal, ROUND_CEILING
    cap=int(options.get('task_cost_limit_micros',0))
    prices=[Decimal(str(options.get(k,0))) for k in ('price_input','price_cached','price_output')]
    if any(not n.is_finite() or n<0 for n in prices):
        raise ValueError('invalid_price')
    price=dict(input_per_mtok=str(prices[0]),cached_input_per_mtok=str(prices[1]),
               output_per_mtok=str(prices[2]),currency='USD',model=meta['model'],provider='text')
    price['price_version']=hashlib.sha256(json.dumps(price,sort_keys=True).encode()).hexdigest()[:16]
    meta['price']=price if prices[0] and prices[2] else None
    # T05: the account-quota ledger is part of the same pre-send gate.  It is
    # enforced even when the per-task budget cap is zero; a snapshot that has
    # no money fields (old reader) fails closed here.
    from . import quota_ledger
    quote=None
    if meta['price'] and meta.get('max_output'):
        billable=max(meta['estimated_input'],meta.get('budget_input_upper_bound',0))
        quote=int((max(prices[:2])*billable+prices[2]*meta['max_output']).to_integral_value(rounding=ROUND_CEILING))
    if meta.get('attempt_id'):
        _await_snapshot(db)
    if not cap:
        if db.meta('account') is not None or meta.get('attempt_id'):
            if quote is None:
                raise ValueError('unknown_price_or_max_output')
            decision=quota_ledger.admit_for_budget(db,key,meta,quote)
            if decision is not None and not decision.get('allowed'):
                raise ValueError('quota_'+str(decision.get('reason') or 'denied'))
        return
    if not meta['price'] or not meta.get('max_output'):
        raise ValueError('unknown_price_or_max_output')
    # Context can reuse verified history, but the provider bills the full input.
    reserve=quote
    with db.tx() as sql:
        rows=sql.execute("""SELECT r.meta FROM ledger_requests r JOIN ledger_sessions s USING(session_id)
                 WHERE s.run=? AND s.task=? AND r.sent=1""",key).fetchall()
    for row in rows:
        previous=json.loads(row['meta']).get('estimated_micros')
        if previous is None:
            raise ValueError('previous_cost_unknown')
        reserve+=previous
    if reserve>cap:
        raise ValueError('task_budget_exhausted')
    decision=quota_ledger.admit_for_budget(db,key,meta,quote)
    if decision is not None and not decision.get('allowed'):
        raise ValueError('quota_'+str(decision.get('reason') or 'denied'))
    meta.update(task_reserved_micros=reserve,task_limit_micros=cap)
