"""Pure validation for app-server thread/resume parameters and replies.

This module performs no I/O and reads no environment, log, network or DB.
"""
import datetime
import re
from uuid import UUID

__all__ = ('make_params', 'check_reply')

_PREFIX = r'/relay-state/relay-session-[a-z0-9_-]+/home/\.codex/sessions/'
_UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
_PATH = re.compile(
    _PREFIX
    + r'([0-9]{4})/([0-9]{2})/([0-9]{2})/'
    + r'rollout-([0-9]{4})-([0-9]{2})-([0-9]{2})T'
    + r'([0-9]{2})-([0-9]{2})-([0-9]{2})-('
    + _UUID
    + r')\.jsonl')


def _thread_id(value):
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError('invalid_thread_id')
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValueError('invalid_thread_id') from None
    if str(parsed) != value:
        raise ValueError('invalid_thread_id')
    return value


def _path(value, thread_id):
    if not isinstance(value, str):
        raise ValueError('invalid_path')
    match = _PATH.fullmatch(value)
    if not match:
        raise ValueError('invalid_path')
    year, month, day, fyear, fmonth, fday, hour, minute, second, found = match.groups()
    if (year, month, day) != (fyear, fmonth, fday) or found != thread_id:
        raise ValueError('invalid_path')
    try:
        datetime.datetime(int(year), int(month), int(day),
                          int(hour), int(minute), int(second))
    except ValueError:
        raise ValueError('invalid_path') from None
    return value


def make_params(thread_id, model):
    """Build the exact app-server thread/resume params for a retained rollout."""
    _thread_id(thread_id)
    if not isinstance(model, str) or not model.strip():
        raise ValueError('invalid_model')
    # Stable app-server discovers the rollout in its own private HOME.
    return {
        'threadId': thread_id,
        'model': model,
        'cwd': '/work',
        'modelProvider': 'relay',
        'approvalPolicy': 'never',
        'config': {'agents': {'enabled': False}},
    }


def check_reply(result, expected_thread, expected_path):
    """Validate a thread/resume result; return its number of turn objects."""
    _thread_id(expected_thread)
    thread = result.get('thread') if isinstance(result, dict) else None
    if not isinstance(thread, dict):
        raise ValueError('invalid_result')
    if thread.get('id') != expected_thread:
        raise ValueError('thread_mismatch')
    if thread.get('ephemeral') is not False:
        raise ValueError('ephemeral_thread')
    turns = thread.get('turns')
    if not isinstance(turns, list):
        raise ValueError('invalid_turns')
    if not turns:
        raise ValueError('empty_turns')
    if not all(isinstance(turn, dict) for turn in turns):
        raise ValueError('invalid_turn')
    if _path(thread.get('path'), expected_thread) != expected_path:
        raise ValueError('path_mismatch')
    return len(turns)
