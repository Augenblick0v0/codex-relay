"""In-memory masking at a single Responses thread's transport boundary."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from array import array
from typing import Any
from uuid import UUID

from . import gateway as gw
from . import reasoning

_RULES = dict(gw._SENSITIVE_RULES)
_CREDENTIAL_KEY = re.compile(gw._CREDENTIAL_NAMES + r"|proxy-authorization", re.I)
# The strict scanner only needs to find the prefix. A replacement has to cover
# the complete header value (including multiple cookie attributes) or PEM block.
_HEADER = re.compile(
    r"""(?i)\b(?:(?:proxy-)?authorization|set-cookie|cookie)\b["']?\s*[:=]\s*[^\r\n]+(?:\r?\n[ \t]+[^\r\n]+)*"""
)
_PEM = re.compile(
    r"-----BEGIN[ _-]+[A-Za-z0-9 ._-]*PRIVATE.*?(?:"
    r"-----END[ _-]+[A-Za-z0-9 ._-]*PRIVATE[ _-]+KEY(?:[ _-]+BLOCK)?-----|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_ASSIGNMENT = re.compile(
    r"(?i)\b(?:" + gw._CREDENTIAL_NAMES + r""")\b\s*["']?\s*[:=]\s*"""
    r"""(?:"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?|[^\s,;]+)"""
)
_MASKS = (
    ("credential", gw._DSN),
    ("private_key", _PEM), ("credential", _HEADER),
    *(("signed_url", pattern) for pattern in _RULES["signed_url"]),
    ("credential", _ASSIGNMENT), ("bearer_token", gw._BEARER_RE),
    *((code, pattern) for code in ("secret_token", "pii_email", "pii_national_id", "pii_phone")
      for pattern in _RULES[code]),
)
_WIRE_ID = re.compile(r"(?:resp|msg|rs|fc|ctc|ws|sh|call|item)_[a-zA-Z0-9_-]{22,112}")
_CIPHERTEXT = re.compile(r"gAAAA[A-Za-z0-9_-]{80,}={0,2}")
_ITEM_TYPES = (
    "message", "reasoning", "function_call", "custom_tool_call",
    "function_call_output", "custom_tool_call_output", "local_shell_call", "web_search_call",
)
_TEXT_PARTS = ("input_text", "output_text", "summary_text", "reasoning_text")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _private(text: str) -> bool:
    return any(pattern.search(view) for view in gw._scan_variants(text)
               for pattern in _RULES["private_label"])


def _credential_name(value: Any) -> bool:
    return isinstance(value, str) and bool(
        _CREDENTIAL_KEY.fullmatch(gw._scan_variants(value)[-1].strip()))


def _header_pair(value: Any) -> bool:
    """A bare [credential-name, secret] pair, e.g. a headers array entry."""
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and _credential_name(value[0]))


def _header_value_key(entry: Any) -> str | None:
    """The value key of a {name: <credential>, value: <secret>} header record."""
    if not isinstance(entry, dict):
        return None
    name_key = value_key = None
    for key in entry:
        if not isinstance(key, str):
            continue
        normal = gw._scan_variants(key)[-1].strip().lower()
        if normal in ("name", "header", "key"):
            name_key = key
        elif normal in ("value", "val"):
            value_key = key
    if name_key is None or value_key is None:
        return None
    if any(_credential_name(v) for k,v in entry.items()
           if gw._scan_variants(k)[-1].strip().lower() in ("name","header","key")):
        return value_key
    return None


def _offsets(text: str, normalized: str):
    """Map normalized match boundaries back to the original source characters."""
    ends = array("I", [0])
    for index, char in enumerate(text, 1):
        piece = gw._ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", char))
        ends.extend([index] * len(piece))
    # Combining sequences can compose across two source characters. In that
    # rare case it is safer to filter the normalized view directly.
    return ends if len(ends) == len(normalized) + 1 else None


class Redactor:
    """Per-session one-way aliases. Only fixed rule names and counts go to meta."""

    def __init__(self, *, execution=False, pirten=True) -> None:
        self.execution = execution
        self.pirten = pirten
        self.references = ()
        self._key = secrets.token_bytes(32)
        self._issued: set[bytes] = set()
        self._pending: set[bytes] = set()
        self._clean: set[bytes] = set()
        self.begin({})

    def begin(self, meta: dict) -> None:
        self._meta = meta
        self._next_refs = ()
        self._changed = self._private_hits = 0
        self._pending.clear()

    def verified(self) -> None:
        """Only a complete, validated reply may authorize opaque IDs for reuse."""
        self.references += self._next_refs
        self._next_refs = ()
        self._issued.update(self._pending)
        self._pending.clear()

    def completed(self, events):
        if not self.execution:
            return
        refs = reasoning.completed(events, self.pirten)
        if set(refs).intersection(self.references):
            raise gw.Blocked(reasoning.ERROR)
        self._next_refs = refs
        self._meta['reasoning_integrity'] = dict(items=len(refs), invalid=0)

    def check_history(self, items):
        if self.execution and isinstance(items, list):
            if reasoning.sequence(items, pirten=self.pirten) != self.references:
                raise gw.Blocked(reasoning.ERROR)

    def local_text(self, value: str) -> str:
        # The app-server can aggregate already delivered text concurrently with
        # a new request. Reuse the session key without sharing its counters.
        local = Redactor()
        local._key = self._key
        return local.text(value, "response")

    def _record(self, direction: str, rule: str) -> None:
        counts = self._meta.setdefault("redactions", {}).setdefault(direction, {})
        counts[rule] = counts.get(rule, 0) + 1
        self._changed += 1
        if rule == "private_label":
            self._private_hits += 1

    def _tool_content(self, raw, direction, depth, *, arguments=False):
        previous = self._meta.get('redactions', {}).get(direction, {}).copy()
        safe = self._content(raw, direction, depth, arguments=arguments)
        if self.execution and safe != raw:
            counts = self._meta.get('redactions', {}).get(direction, {})
            self._meta['tool_argument_rules'] = sorted(
                key for key in _RULES if counts.get(key,0) > previous.get(key,0))
            raise gw.Blocked('sensitive_tool_arguments')
        return safe

    def _alias(self, direction: str, rule: str, value: str) -> str:
        self._record(direction, rule)
        digest = hmac.digest(self._key, value.encode(), "sha256")[:10]
        return "[REDACTED_" + rule.upper() + "_" + base64.b32encode(digest).decode() + "]"

    def _protocol_value(self, scope, field, node, text, direction):
        # Scope comes from the envelope path, never from an embedded JSON/key.
        if scope == "item" and node and node.get("type") in _ITEM_TYPES:
            if node.get("role") in ("developer", "system", "user"):
                return False
            if field == "encrypted_content":
                if not _CIPHERTEXT.fullmatch(text):
                    return False
            elif field not in ("id", "call_id") or not _WIRE_ID.fullmatch(text):
                return False
        elif ((scope == "response" and field == "id")
              or (scope == "event" and field in ("response_id", "item_id", "call_id"))):
            if not _WIRE_ID.fullmatch(text):
                return False
        else:
            return False
        digest = hashlib.sha256(text.encode()).digest()
        if direction == "response":
            self._pending.add(digest)
            return True
        return digest in self._issued

    def _mask(self, raw: str, direction: str, view: str) -> str:
        # Match on the full decoded string before replacing: masking the prefix
        # of a longer credential first must not expose its suffix.
        spans = sorted((match.start(), match.end(), rule)
                       for rule, regex in _MASKS for match in regex.finditer(view))
        if not spans:
            return raw
        offsets = None
        if view != raw:
            offsets = _offsets(raw, view)
            if offsets is None:
                raw = view
        merged = []
        for start, end, code in spans:
            if offsets is not None:
                start, end = offsets[start], offsets[end]
            if merged and start < merged[-1][1]:
                old_start, old_end, old_code = merged[-1]
                merged[-1] = old_start, max(end, old_end), old_code
            else:
                merged.append((start, end, code))
        result = []
        pos = 0
        for start, end, code in merged:
            result.extend((raw[pos:start], self._alias(direction, code, raw[start:end])))
            pos = end
        result.append(raw[pos:])
        return "".join(result)

    def text(self, text: str, direction: str, *, scope="", field="", node=None) -> str:
        # A long thread repeats the same history in each payload. Retain only
        # bounded digests of strings which passed every rule without exceptions.
        digest = hashlib.sha256(text.encode()).digest() if len(text) > 512 else None
        if digest is not None and digest in self._clean:
            return text
        if gw._CONTROL_RE.search(text):
            raise gw.Blocked("control_character")
        rule = gw._find_sensitive(text)
        normalized = gw._scan_variants(text)[-1]
        if gw._HEADER_LITERAL_RE.search(normalized) and rule not in ('binary_image', 'private_label'):
            return self._alias(direction, 'credential', text)
        if not rule:
            hidden = gw._escaped_rule(normalized)
            if hidden == "binary_image":
                raise gw.Blocked(hidden)
            if hidden:
                return self._alias(direction, hidden, text)
        if not rule and not gw._PRIVATE_KEY_HEAD_RE.search(normalized):
            if digest is not None and len(self._clean) < 4096:
                self._clean.add(digest)
            return text
        if rule == "pii_phone" and self._protocol_value(scope, field, node, text, direction):
            return text
        if rule == "binary_image":
            raise gw.Blocked(rule)
        if rule == "private_label":
            # Mask the whole content, never just its confidentiality label.
            return self._alias(direction, rule, text)
        value = self._mask(text, direction, normalized)
        leftover = gw._find_sensitive(value) or gw._escaped_rule(value)
        if leftover or gw._PRIVATE_KEY_HEAD_RE.search(value):
            return self._alias(direction, leftover or "private_key", text)
        return value

    def _content(self, raw: str, direction: str, depth: int, *, arguments=False) -> str:
        """Decode JSON-valued messages/tool output (including escaped strings)."""
        stripped = raw.strip()
        if arguments or (stripped.startswith(("{", "[")) and stripped.endswith(("}", "]"))):
            spellings: dict[int, str] = {}
            try:
                obj = gw._loads_strict(raw, spellings=spellings)
            except gw.Blocked as exc:
                if arguments:
                    raise
                if exc.code != "invalid_json":
                    return self._alias(direction, "credential", raw)
            else:
                if arguments and not isinstance(obj, dict):
                    raise gw.Blocked("invalid_arguments")
                if depth >= 4:
                    return self._alias(direction, "credential", raw)
                private_before = self._private_hits
                changed = self.tree(obj, direction, nested=depth + 1, quoted=not arguments)
                if not arguments and self._private_hits > private_before:
                    # Hide the entire embedded document, including sibling data.
                    return "[REDACTED_PRIVATE_LABEL]"
                return gw._json_dumps(obj, spellings) if changed else raw
        return self.text(raw, direction)

    def _parts(self, parts: list, direction: str, depth: int) -> None:
        # A sensitive span can start in one text part and end in the next.
        if len(parts) < 2 or not all(
            isinstance(p, dict) and p.get("type") in _TEXT_PARTS
            and isinstance(p.get("text"), str) for p in parts
        ):
            return
        joined = "".join(p["text"] for p in parts)
        if any(_private(part["text"]) for part in parts):
            safe = self._alias(direction, "private_label", joined)
        else:
            safe = self._content(joined, direction, depth)
        if safe != joined:
            parts[0]["text"] = safe
            for part in parts[1:]:
                part["text"] = ""

    def tree(self, obj: Any, direction: str, *, defer_delta=False, nested=0, quoted=False) -> bool:
        """Filter decoded JSON in place. Track protocol positions separately from data."""
        before = self._changed
        event = obj.get("type") if isinstance(obj, dict) and not nested else None
        if nested:
            root = "data"
        elif direction == "request":
            root = "request"
        elif isinstance(event, str) and event.startswith("response."):
            root = "event"
        else:
            root = "response"

        # Only the actual envelope can designate a protocol field. A string
        # containing serialized JSON, tool output or metadata never can.
        protected = set()
        if self.execution and not nested and isinstance(obj, dict):
            items = []
            if root == 'request':
                items = obj.get('input')
                self.check_history(items)
            elif root == 'response':
                items = obj.get('output')
            elif event == 'response.completed' and isinstance(obj.get('response'), dict):
                items = obj['response'].get('output')
            elif event in ('response.output_item.added', 'response.output_item.done'):
                items = [obj.get('item')]
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get('type') == 'reasoning':
                        cipher = item.get('encrypted_content')
                        if event == 'response.output_item.added' and cipher in (None, ''):
                            continue
                        if root != 'request':
                            reasoning.fingerprint(cipher, pirten=self.pirten)
                        protected.add(id(item))

        def visit(value, scope, field="", parent=None):
            if isinstance(value, str):
                if field == 'encrypted_content' and id(parent) in protected:
                    return value
                if field == "arguments" and (
                    (scope == "item" and parent.get("type") == "function_call")
                    or (scope == "event" and event == "response.function_call_arguments.done")
                ):
                    if event == "response.output_item.added" and not value:
                        return value
                    return self._tool_content(value, direction, nested, arguments=True)
                if field == 'input' and ((scope=='item' and parent.get('type')=='custom_tool_call')
                                        or event=='response.custom_tool_call_input.done'):
                    return self._tool_content(value, direction, nested)
                if scope == "data" or field in ("text", "content", "input", "output", "instructions"):
                    return self._content(value, direction, nested)
                safe = self.text(value, direction, scope=scope, field=field, node=parent)
                if direction == "request" and value != safe:
                    # Preserve strict wire syntax without exempting arbitrary IDs.
                    # A letter inside the 12-hex tail prevents another phone hit.
                    if (scope == "item" and field == "id" and parent.get("type") == "additional_tools"
                            and gw._TOOLS_ID_RE.fullmatch(value)):
                        digest = bytearray(hmac.digest(self._key, value.encode(), "sha256")[:16])
                        digest[12] = 0xaa
                        return "at_" + str(UUID(bytes=bytes(digest), version=4))
                    if scope == "request" and field == "prompt_cache_key" and gw._CACHE_KEY_RE.fullmatch(value):
                        digest = hmac.digest(self._key, value.encode(), "sha256")
                        return "masked-" + base64.b32encode(digest).decode().rstrip("=")
                return safe
            if type(value) is int and scope == "data":
                digits = str(value)
                if len(digits) >= 10 and gw._find_sensitive(digits):
                    return self.text(digits, direction)
            if isinstance(value, list):
                if field in ("content", "summary", "output"):
                    self._parts(value, direction, nested)
                if _header_pair(value):
                    self._record(direction, "credential")
                    value.clear()
                    return value
                items = ((scope == "request" and field == "input") or
                         (scope == "response" and field == "output"))
                kept = []
                for i, item in enumerate(value):
                    if _header_pair(item) or _header_value_key(item) is not None:
                        self._record(direction, "credential")
                        continue
                    kept.append(visit(item, "item" if items else "data"))
                value[:] = kept
            elif isinstance(value, dict):
                header_value = _header_value_key(value)
                if header_value is not None:
                    self._record(direction, "credential")
                    value.clear()
                    return value
                for key in list(value):
                    if defer_delta and value is obj and key == "delta":
                        continue
                    child = value[key]
                    name = self.text(key, direction)
                    if name != key:
                        if name in value:
                            raise gw.Blocked("duplicate_key")
                        del value[key]
                    if _credential_name(key):
                        # Embedded text will be inspected again as text: even
                        # "password":null resembles an assignment there.
                        if quoted:
                            del value[key]
                            self._record(direction, "credential")
                        elif child is not None:
                            value[name] = None
                            self._record(direction, "credential")
                        continue
                    child_scope = scope
                    if scope == "event" and key in ("response", "item"):
                        child_scope = key
                    elif scope == "response" and key == "usage":
                        child_scope = "usage"
                    elif isinstance(child, dict) and scope != "usage":
                        child_scope = "data"
                    value[name] = visit(child, child_scope, key, value)
            return value

        visit(obj, root)
        return self._changed != before

    def deltas(self, frames: list[dict]) -> bool:
        """Rewrite a logical stream in one pass, keeping event order and IDs."""
        raw = "".join(frame["delta"] for frame in frames)
        arguments = frames[0]["type"] == "response.function_call_arguments.delta"
        if arguments or frames[0]['type']=='response.custom_tool_call_input.delta':
            safe = self._tool_content(raw, "response", 0, arguments=arguments)
        else:
            safe = self._content(raw, "response", 0)
        if safe == raw:
            return False
        frames[0]["delta"] = safe
        for frame in frames[1:]:
            frame["delta"] = ""
        return True
