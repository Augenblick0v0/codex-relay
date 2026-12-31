"""Construct a temporary, media-free continuation. Never write the sealed history."""
import json

from . import gateway, redaction

OMITTED = '[Relay withheld this entire local tool result. No media was sent. Verify the work locally.]'


def _media(value):
    try:
        gateway.check_text(value)
    except gateway.Blocked as exc:
        if exc.code == 'binary_image':
            return True
        raise ValueError('unsafe_history') from None
    return False


def sanitized(payload, *, turn_id=None):
    """Only the final exec result and its local UI copy can be withheld."""
    lines = payload.splitlines(keepends=True)
    try:
        rows = [gateway._loads_strict(line.decode('utf-8')) for line in lines]
        indices = [i for i, row in enumerate(rows) if row['type'] == 'response_item']
        before, last = indices[-2:]
        call, result = (rows[i]['payload'] for i in (before, last))
        key = call.get('call_id')
        if (call.get('type') != 'custom_tool_call' or call.get('name') != 'exec'
                or not isinstance(key, str) or not key or key != result.get('call_id')
                or result.get('type') != 'custom_tool_call_output'
                or any(rows[i]['payload'].get('call_id') == key for i in indices[:-2])):
            raise ValueError('unpaired_result')
        parts = result['output']
        if (not isinstance(parts, list) or not parts or any(
                set(part) != {'type', 'text'} or part['type'] != 'input_text'
                or not isinstance(part['text'], str) for part in parts)):
            raise ValueError('unexpected_output')
        if not any(_media(p['text']) for p in parts):
            raise ValueError('not_media')
        # The official client records the same stdout in an item_completed event.
        # Bind it to this turn and compare the actual bytes before discarding it.
        replaced = [last]
        if turn_id is not None:
            end = rows[-1]['payload']
            if (not turn_id or rows[-1]['type'] != 'event_msg' or end['type'] != 'task_complete'
                    or end['turn_id'] != turn_id or end.get('last_agent_message') is not None
                    or json.loads(end['error']['message'])['error']['message'] != 'request_blocked'):
                raise ValueError('unexpected_termination')
            event = rows[last-1]['payload']
            item = event['item']
            if (last-1 <= before or rows[last-1]['type'] != 'event_msg'
                    or event['type'] != 'item_completed' or event['turn_id'] != turn_id
                    or item['type'] != 'CommandExecution' or item['status'] != 'completed'
                    or item['exit_code'] != 0 or not _media(item['aggregated_output'])
                    or json.loads(parts[-1]['text'])['output'] != item['aggregated_output']):
                raise ValueError('unexpected_event')
            item['aggregated_output'] = OMITTED
            replaced.append(last-1)
        result['output'] = [dict(type='input_text', text=OMITTED)]
        for i in replaced:
            lines[i] = (json.dumps(rows[i], ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        # Scan all decoded strings, including event metadata, for residual media.
        # Other checks still run in the normal gateway on every outbound request.
        inspector = redaction.Redactor()
        inspector.begin({})
        stack = list(rows)
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                stack.extend(value.keys())
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
            elif isinstance(value, str):
                try:
                    inspector.text(value, 'request')
                except gateway.Blocked as exc:
                    raise ValueError('remaining_media' if exc.code == 'binary_image' else 'unsafe_history') from None
        return b''.join(lines)
    except (gateway.Blocked, KeyError, IndexError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError('invalid_media_history') from exc
