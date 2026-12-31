"""Single-use isolation of an unsent optional tool result.

A tool result may carry binary media (base64 image data).  It cannot be
redacted textually -- any textual edit would corrupt or leak the payload --
so the only safe automatic action is to withhold that one result entirely and
tell the model a fixed notice.  That is allowed only when the request itself
proves the result has never left the machine:

* it is a function_call_output / custom_tool_call_output item,
* exactly one matching earlier function_call / custom_tool_call pairs with it
  and no other output uses that call_id,
* the session has not already sent that call (or answered it before),
* it is the first isolation this session (single use, avoids loops),
* the result carries no other restricted material (e.g. a mixed restricted
  file), and the surrounding reasoning evidence is still a valid ciphertext,
* the whole request passes the ordinary gateway validator.

Anything else is left to the ordinary preflight, which blocks the request.
"""

from __future__ import annotations

import hashlib
import json
import re

from . import gateway, notices

ISOLATED = '该工具输出已在本地隔离，未提供给模型，请使用安全的文本检查'
MAX_ISOLATIONS = 1
_CIPHERTEXT = re.compile(r"gAAAA[A-Za-z0-9_-]{80,}={0,2}")
_CALL_TYPES = {
    'function_call_output': 'function_call',
    'custom_tool_call_output': 'custom_tool_call',
}


def _blocked(text: str) -> str | None:
    """Return the blocking rule code for ``text`` without raising."""
    try:
        gateway.check_text(text)
    except gateway.Blocked as exc:
        return exc.code
    return None


def _strings(value):
    """Yield every string key and value in a decoded JSON item."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _output_texts(item: dict) -> list[str]:
    output = item.get('output')
    if isinstance(output, str):
        return [output]
    if isinstance(output, list):
        return [part.get('text', '') for part in output
                if isinstance(part, dict) and isinstance(part.get('text'), str)]
    return []


def _is_media(text: str) -> bool:
    return _blocked(text) == 'binary_image'


def _candidates(doc: dict) -> list[int]:
    items = doc.get('input')
    if not isinstance(items, list):
        return []
    found = []
    for index, item in enumerate(items):
        if (isinstance(item, dict) and item.get('type') in _CALL_TYPES
                and any(_is_media(text) for text in _output_texts(item))):
            found.append(index)
    return found


def _digest(item: dict) -> str:
    raw = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _call_digest(item):
    return _digest([item.get(k) for k in ('type','call_id','name','namespace','arguments','input')])


def _state(gate):
    if not hasattr(gate, '_isolation_state'):
        raw = gate.store.meta('isolation:' + gate.sid) if gate.sid else None
        if raw is not None and (not isinstance(raw,dict) or raw.get('version') != 1):
            raise gateway.Blocked('isolation_state')
        gate._isolation_state = raw if raw is not None else dict(version=1, isolated={}, outputs={}, issued={})
    return gate._isolation_state


def _save(gate, state):
    if gate.sid:
        gate.store.meta('isolation:' + gate.sid, state)


def _paired(doc: dict, index: int) -> str:
    """Return the call_id of an exactly paired tool result or raise Blocked."""
    items = doc['input']
    item = items[index]
    call_type = _CALL_TYPES[item['type']]
    call_id = item.get('call_id')
    if not isinstance(call_id, str) or not call_id:
        raise gateway.Blocked('invalid_item')
    calls = [j for j, other in enumerate(items)
             if isinstance(other, dict) and other.get('type') == call_type
             and other.get('call_id') == call_id]
    outputs = [j for j, other in enumerate(items)
               if isinstance(other, dict) and other.get('type') == item['type']
               and other.get('call_id') == call_id]
    if len(calls) != 1 or calls[0] >= index or len(outputs) != 1:
        raise gateway.Blocked('unmatched_output')
    return call_id, items[calls[0]]


def _withhold(item: dict) -> None:
    """Replace only the result text; keep call id, status and exit metadata."""
    output = item['output']
    if isinstance(output, str):
        if output.lstrip().startswith('{'):
            parsed = gateway._loads_strict(output)
            if not isinstance(parsed, dict) or not isinstance(parsed.get('output'), str):
                raise gateway.Blocked('isolation_format')
            metadata = parsed.get('metadata', {})
            if not isinstance(metadata,dict):
                raise gateway.Blocked('isolation_format')
            safe = {'output':ISOLATED}
            for src, dst in ((parsed, safe), (metadata, safe.setdefault('metadata', {}))):
                if 'exit_code' in src:
                    if type(src['exit_code']) is not int:
                        raise gateway.Blocked('isolation_format')
                    dst['exit_code'] = src['exit_code']
            item['output'] = gateway._json_dumps(safe)
        else:
            status = re.findall(r'(?m)^Process exited with code (-?\d{1,5})$',output)
            item['output'] = ('Process exited with code '+status[0]+'\n' if len(status)==1 else '') + ISOLATED
    else:
        item['output'] = [{'type':'input_text','text':ISOLATED}]


def prepare(gate, body: bytes) -> bytes:
    """Withhold at most one eligible media result before the request is sent.

    Returns the original ``body`` byte-for-byte when no candidate exists.  A
    candidate that fails any proof raises :class:`gateway.Blocked`, which the
    caller turns into ``request_blocked``.
    """
    try:
        text = body.decode('utf-8')
    except (UnicodeDecodeError, AttributeError):
        return body
    spellings: dict[int, str] = {}
    try:
        doc = gateway._loads_strict(text, spellings=spellings)
    except gateway.Blocked:
        return body
    if not isinstance(doc, dict):
        return body

    candidates = _candidates(doc)
    if not candidates:
        return body
    if len(candidates) != 1:
        raise gateway.Blocked('multiple_media_results')

    index = candidates[0]
    item = doc['input'][index]
    call_id, call = _paired(doc, index)
    if not gate.sid or gate.cfg.get('resume'):
        raise gateway.Blocked('isolation_history_unknown')
    state = _state(gate)
    key = _digest(call_id)
    if state['issued'].get(key) != _call_digest(call):
        raise gateway.Blocked('isolation_source_unknown')

    # A result mixed with any other restricted material cannot be isolated:
    # the whole item is withheld only when dropping it leaves no other risk.
    for value in _strings(item):
        code = _blocked(value)
        if (code and code != 'binary_image') or any(pattern.search(v) for v in gateway._scan_variants(value) for pattern in dict(gateway._SENSITIVE_RULES)['private_label']):
            raise gateway.Blocked('mixed_restricted')

    # Reasoning evidence ("encrypted content") must still be an opaque
    # provider ciphertext; anything else means the protocol is not trustworthy.
    for other in doc['input']:
        if isinstance(other, dict) and other.get('type') == 'reasoning':
            cipher = other.get('encrypted_content')
            if isinstance(cipher, str) and cipher and not _CIPHERTEXT.fullmatch(cipher):
                raise gateway.Blocked('reasoning_evidence')

    # The full request must validate before the rewrite is considered.
    gateway._validate_input(doc['input'])

    digest = _digest(item)
    if key in state['isolated']:
        if state['isolated'][key] != digest:
            raise gateway.Blocked('isolation_changed')
        gate.meta['isolation'] = 'replay'
    else:
        if key in state['outputs'] or len(state['isolated']) >= MAX_ISOLATIONS:
            raise gateway.Blocked('isolation_limit')
        gate.meta.update(isolation='first', isolation_index=index, isolation_version=1)
        state['isolated'][key] = digest
    _withhold(item)
    if gate.meta['isolation']=='first':
        _save(gate,state)
        notices.isolation(gate.store, run=gate.key[0], task=gate.key[1], count=1,
                          stage='preflight', code='media_isolated', request_id=gate.attempt,
                          summary='工具结果第 %d 项含媒体，首次发送前已隔离。需用安全文本补验。' % (index+1))
    return gateway._json_dumps(doc, spellings).encode('utf-8')


def verify_history(gate, request):
    items = [item for item in request['input'] if item.get('type') in _CALL_TYPES]
    if not items or not gate.sid:
        return
    state = _state(gate)
    for item in items:
        key = _digest(item['call_id'])
        current = _digest(item['output'])
        if state['outputs'].setdefault(key,current) != current:
            raise gateway.Blocked('tool_history_changed')
    _save(gate,state)


def committed(gate, usage):
    calls = getattr(usage, 'issued_calls', [])
    if calls and gate.sid:
        state = _state(gate)
        for item in calls:
            key = _digest(item['call_id'])
            digest = _call_digest(item)
            if state['issued'].setdefault(key,digest) != digest:
                raise gateway.Blocked('tool_call_changed')
        _save(gate,state)
