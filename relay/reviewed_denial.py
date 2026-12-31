"""Local-only follow-up after an operator reviewed a rejected first resumed turn."""
import hashlib
import json
import time

from . import endpoint, retention


def verify(db, previous, history, cfg, error_id):
    sid = previous['session_id']
    meta = json.loads(previous['meta'])
    if (cfg.get('api_base_url') != endpoint.DEFAULT_BASE_URL or not meta.get('resume_from')
            or not meta.get('withheld_local_media') or previous['ordinal'] != 2
            or len(history) != 1 or previous['legacy_tools'] or previous['legacy_humans']
            or previous['legacy_tokens'] or previous['legacy_calls'] != 1):
        raise ValueError('incomplete_prior_session')
    row = history[0]
    fields = json.loads(row['meta'])
    if (row['ordinal'] != 1 or row['error_id'] != error_id or not row['turn_id']
            or not row['sent'] or row['delivered'] or row['has_output'] or row['response_id']
            or row['usage_verified'] or row['total_tokens'] is not None or row['terminal'] != 'error'
            or row['upstream_status'] != 403 or row['local_status'] != 403
            or fields.get('transport_phase') != 'verify' or fields.get('provider') != 'text'
            or fields.get('phase') != 'programming' or fields.get('model') != cfg['model']):
        raise ValueError('incomplete_prior_session')
    errors = db.ledger.errors(sid, row['request_id'])
    reviewed = db.meta('reviewed:' + error_id) or {}
    if (len(errors) != 1 or errors[0]['stage'] != 'upstream' or errors[0]['error_id'] != error_id
            or errors[0]['code'] not in ('http_403', 'region_not_supported')
            or reviewed.get('scope') != 'destination' or reviewed.get('code') != errors[0]['code']
            or reviewed.get('error_id') != error_id or reviewed.get('review_after', float('inf')) > time.time()
            or db.meta('hold:' + cfg['api_base_url'])):
        raise ValueError('unreviewed_denial')
    events = db.ledger.events(sid)
    if (any(e['kind'] in ('tool_call', 'tool_result', 'model_reply') for e in events)
            or not any(e['kind'] == 'thread' and e['outcome'] == 'resumed' for e in events)
            or not any(e['kind'] == 'thread' and e['outcome'] == 'exited'
                       and json.loads(e['meta']).get('exit') == 0 for e in events)):
        raise ValueError('incomplete_prior_session')


def clean_prefix(raw, digest, turn):
    """Use exactly the reviewed media-free bytes preceding the unanswered turn."""
    lines = raw.splitlines(keepends=True)
    end = json.loads(lines[-1])
    if (end['type'] != 'event_msg' or end['payload']['type'] != 'task_complete'
            or end['payload'].get('turn_id') != turn or end['payload'].get('last_agent_message')
            or end['payload']['error']['codex_error_info']['http_connection_failed']['http_status_code'] != 403):
        raise ValueError('invalid_denial_history')
    for i in range(len(lines)-2, 0, -1):
        event = json.loads(lines[i])
        item = event['payload']
        if event['type'] == 'event_msg' and item.get('type') == 'task_started':
            prefix = b''.join(lines[:i])
            if item.get('turn_id') == turn and hashlib.sha256(prefix).hexdigest() == digest:
                return prefix
            break
        if event['type'] == 'response_item' and (item.get('type') != 'message'
                or item.get('role') not in ('user', 'developer')):
            break
    raise ValueError('invalid_denial_history')


def bind(db, previous, digest, error_id):
    sid = previous['session_id']
    record = db.meta('followup:' + sid) or {}
    if (record.get('withhold_media') is not True or not record.get('sanitized_digest')
            or record.get('resume_from') != previous['predecessor_id']
            or record.get('thread_id') != previous['thread_id'] or record.get('digest') != digest):
        raise ValueError('artifact_changed')
    path, raw = retention.history(db.root, sid)
    if retention._check_rollout(path.name, raw, previous['thread_id']) != path:
        raise ValueError('wrong_thread')
    turn = db.ledger.requests(sid)[0]['turn_id']
    clean_prefix(raw, record['sanitized_digest'], turn)
    return dict(reviewed_denial=error_id, denied_turn=turn, sanitized_digest=record['sanitized_digest'],
                history_digest=hashlib.sha256(raw).hexdigest())
