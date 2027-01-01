"""Proof of origin for opaque Responses reasoning. Never store the wire values here."""
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import gateway, endpoint

ERROR = 'reasoning_integrity'
MESSAGE = '思考引用缺失、被改写或无法核实来源，已阻止继续发送'
ACTION = '核对同一线程和提供方的原始历史。缺失原件时停止续接，不重放请求'
# The shape alone is never authority. The next request must match the ordered
# sequence from completed replies, including across a sealed thread restore.
_REFERENCE = re.compile(r'pirten_ref:[A-Za-z0-9_./~+:-]+={0,2}')
_OPAQUE = re.compile(r'[A-Za-z0-9_./~+-]+={0,2}')


def fingerprint(value, *, pirten=True):
    if not isinstance(value, str) or not value or len(value) > 2 * 1024 * 1024:
        raise gateway.Blocked(ERROR)
    if value.startswith('pirten_ref:'):
        body = value.partition(':')[2]
        if (not pirten or not _REFERENCE.fullmatch(value) or value.endswith(':') or '::' in value
                or any(part.lower().startswith('redacted') for part in body.split(':'))
                or gateway._find_sensitive(body) not in (None, 'pii_phone')):
            raise gateway.Blocked(ERROR)
    elif (not _OPAQUE.fullmatch(value) or value.lower().startswith(('redacted', 'pirten_ref'))
          or gateway._find_sensitive(value) not in (None, 'pii_phone')):
        raise gateway.Blocked(ERROR)
    return hashlib.sha256(value.encode()).digest()


def sequence(items, *, pirten=True):
    return tuple(fingerprint(item.get('encrypted_content'), pirten=pirten)
                 for item in items if isinstance(item, dict) and item.get('type') == 'reasoning')


def completed(events, pirten):
    """Count done items once. Added and final snapshots can repeat them."""
    done = [e for e in events if e['type'] == 'response.output_item.done']
    snapshot = events[-1]['response'].get('output') or []
    items = [e['item'] for e in done]
    refs = sequence(items, pirten=pirten)
    def positions(output):
        return [i for i, x in enumerate(output) if isinstance(x, dict) and x.get('type') == 'reasoning']
    if snapshot and (sequence(snapshot, pirten=pirten) != refs or positions(snapshot) != positions(items)):
        raise gateway.Blocked(ERROR)
    if len(set(refs)) != len(refs):
        raise gateway.Blocked(ERROR)
    for i, e in enumerate(done):
        item = e['item']
        if item.get('type') == 'reasoning':
            gateway._validate_reasoning({k:v for k,v in item.items() if k != 'status'})
            if item.get('status') not in (None, 'completed') or e.get('output_index', i) != i:
                raise gateway.Blocked(ERROR)
    added = set()
    for event in events:
        if event['type'] != 'response.output_item.added':
            continue
        item = event.get('item')
        if not isinstance(item, dict) or item.get('type') != 'reasoning':
            continue
        idx = event.get('output_index')
        if (type(idx) is not int or not 0 <= idx < len(items) or idx in added
                or items[idx].get('type') != 'reasoning'):
            raise gateway.Blocked(ERROR)
        added.add(idx)
        if item.get('encrypted_content') and item['encrypted_content'] != items[idx].get('encrypted_content'):
            raise gateway.Blocked(ERROR)
    return refs


def _proof(sid, thread, base, model, refs):
    binding = json.dumps([sid, thread, base, model], separators=(',', ':')).encode()
    return hashlib.sha256(binding + b'\0' + b''.join(refs)).hexdigest()


def checkpoint(gate):
    refs = gate.redactor.references
    if refs and gate.sid:
        gate.store.meta('reasoning:' + gate.sid, _proof(gate.sid, gate.thread_id,
                        gate.api_base_url, gate.cfg['model'], refs))


def archived_items(payload):
    for line in payload.splitlines():
        row = gateway._loads_strict(line.decode())
        if not isinstance(row, dict):
            raise ValueError(ERROR)
        if row.get('type') == 'response_item':
            item = row.get('payload')
            if not isinstance(item, dict):
                raise ValueError(ERROR)
            if item.get('type') == 'reasoning':
                yield item


def restore(db, sid, thread, cfg, payload):
    """The guest's archived text is not an issuer. Compare to the host checkpoint."""
    base = endpoint.normalize_base_url(cfg.get('api_base_url', endpoint.DEFAULT_BASE_URL))
    try:
        refs = sequence(archived_items(payload), pirten=base == endpoint.DEFAULT_BASE_URL)
    except (gateway.Blocked, ValueError, RecursionError):
        raise ValueError(ERROR) from None
    saved = db.meta('reasoning:' + sid)
    if refs or saved is not None:
        if not refs or not thread or not cfg.get('model') or saved != _proof(sid, thread, base, cfg['model'], refs):
            raise ValueError(ERROR)
        for row in db.ledger.requests(sid):
            if (row.get('sent') and not row.get('delivered') and row.get('upstream_status') == 200):
                raise ValueError(ERROR)
    return refs


def audit_legacy(db):
    """Only count damage in unexpired archives. Never mint a checkpoint from them."""
    from . import ledger, retention
    with db.tx() as sql:
        if not ledger._has_table(sql, 'session_retention'):
            return
        ids = [r[0] for r in sql.execute("""SELECT r.session_id FROM session_retention r
            JOIN ledger_sessions s USING(session_id) WHERE r.has_history=1 AND r.state='retained'
            AND r.expires_at>? AND s.ended_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM meta WHERE key IN ('reasoning:'||r.session_id,'ref_audit:'||r.session_id))
            ORDER BY r.expires_at DESC LIMIT 128""", (time.time(),))]
    errors = (gateway.Blocked,) + retention._ERRORS
    for sid in ids:
        try:
            _, payload = retention.history(db.root, sid)
            count = bad = 0
            for item in archived_items(payload):
                count += 1
                try:
                    fingerprint(item.get('encrypted_content'))
                except gateway.Blocked:
                    bad += 1
            if bad:
                db.meta('ref_audit:' + sid, dict(items=count, invalid=bad))
        except errors:
            continue


def audits(root, ids):
    if not ids:
        return {}
    keys = ['ref_audit:' + sid for sid in ids]
    uri = (Path(root)/'jobs.db').absolute().as_uri() + '?mode=ro'
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as sql:
            rows = sql.execute('SELECT key,value FROM meta WHERE key IN (' + ','.join('?' for _ in keys) + ')', keys)
            return {k.removeprefix('ref_audit:'):json.loads(v) for k,v in rows}
    except (sqlite3.Error, ValueError, TypeError):
        return {}


def summary(session, rows, audit=None):
    """Expose bounded counts only. Legacy archives may have an offline audit."""
    def counts(value):
        if isinstance(value, dict) and all(type(value.get(k)) is int and
                0 <= value[k] <= 1000000 for k in ('items','invalid')):
            return value['items'], value['invalid']

    def read(row):
        try:
            meta = json.loads(row.get('meta') or '{}')
            value = meta.get('reasoning_integrity') if isinstance(meta, dict) else None
        except (ValueError, TypeError):
            return None
        if isinstance(value, dict) and value.get('state') == 'damaged':
            return ERROR
        return counts(value)
    legacy = counts(audit)
    if legacy and 0 < legacy[1] <= legacy[0]:
        return dict(state='damaged', items=legacy[0], invalid=legacy[1], scope='archive')
    values = [read(row) for row in rows if row.get('delivered') or row.get('local_status') == 400]
    if ERROR in values:
        return dict(state='damaged', items=None, invalid=None)
    if not any(values):
        return dict(state='unknown', items=None, invalid=None)
    count = sum(x[0] for x in values if x)
    invalid = sum(x[1] for x in values if x)
    state = ('damaged' if invalid else 'unknown' if not values or None in values else
             'verified' if count else 'none')
    return dict(state=state, items=count, invalid=invalid)
