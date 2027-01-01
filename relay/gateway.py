"""Offline safety gateway for the Codex Relay.

This module owns the pure, network-free policy boundary used by the relay:

* :func:`check_text` refuses text that carries credentials or personal data.
* :func:`redact_log` cleans a complete, buffered diagnostic log.
* :func:`prepare` strictly validates a Codex CLI Responses request before it
  may be forwarded.
* :func:`finish` validates a fully buffered Responses reply (SSE or JSON) and
  returns the reported token usage.

Every refusal is a :class:`Blocked` exception whose message (and ``code``
attribute) is a short, non-sensitive rule code. The exception never carries
the offending text. Offline validators are strict by default. The transport
supplies a session redactor to filter decoded content before delivery.

The module only uses the Python standard library and performs no I/O.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import Any

__all__ = ["Blocked", "check_text", "redact_log", "prepare", "finish"]


# ---------------------------------------------------------------------------
# Public refusal type
# ---------------------------------------------------------------------------

_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class Blocked(Exception):
    """A policy refusal carrying only a short, non-sensitive rule code."""

    def __init__(self, code: str) -> None:
        if not isinstance(code, str) or _CODE_RE.fullmatch(code) is None:
            code = "blocked"
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------
# Text inspection
# ---------------------------------------------------------------------------

_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_MAX_STRING_CHARS = 2 * 1024 * 1024
_MAX_DEPTH = 64
_MAX_NODES = 200_000

# Newline, carriage return and tab are the only control characters allowed in
# text we inspect.  Everything else (especially NUL) is treated as binary.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ZERO_WIDTH_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]"
)

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN[ _-]+[A-Za-z0-9 ._-]*PRIVATE[ _-]+KEY(?:[ _-]+BLOCK)?-----",
    re.IGNORECASE,
)
_PRIVATE_KEY_HEAD_RE = re.compile(
    r"-----BEGIN[ _-]+[A-Za-z0-9 ._-]*PRIVATE", re.IGNORECASE
)

_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(?:(?:proxy-)?authorization|set-cookie|cookie)\b\s*[:=]\s*\S"
)

_CREDENTIAL_NAMES = (
    r"pirten[_-]?ref|cf_clearance|authorization|cookie|set-cookie|password|passwd|pwd|passphrase|passcode|"
    r"api[_-]?key|apikey|api[_-]?secret|client[_-]?secret|"
    r"secret[_-]?key|secret[_-]?access[_-]?key|access[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|"
    r"session[_-]?token|bearer[_-]?token|token|secret|credentials?|"
    r"private[_-]?key|signing[_-]?key|encryption[_-]?key|"
    r"x-api-key|x-amz-signature|aws[_-]?secret[_-]?access[_-]?key|"
    # Underscores are word characters. The bare API_KEY rule cannot see
    # common environment names such as OPENAI_API_KEY and DB_PASSWORD.
    r"(?:[a-z][a-z0-9]{0,31}[_-]){1,5}(?:api[_-]?(?:key|secret)|password|passwd|"
    r"private[_-]?key|client[_-]?secret|(?:access|auth|session|refresh|bearer)[_-]?token)|"
    r"(?:github|gitlab|npm|pypi|hf|huggingface|slack|docker|pirten|openai|anthropic)[_-]token"
)
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:" + _CREDENTIAL_NAMES + r")\b"
    r"\s*[\"']?\s*[:=]\s*"
    r"(?:\"[^\"\n]*\"?|'[^'\n]*'?|[^\s,;]+)"
)

_DSN = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqp|mssql)://[^\s/]+@[^\s]+")
_ESCAPE = re.compile(r"""\\(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(["'\\]))""")
# Header literals can appear inside a log prefix or truncated source snippet.
# Do not try to find a safe end to an ambiguous value in free text.
_HEADER_LITERAL_RE = re.compile(
    r"""(?i)(?:(?P<pair>[\[(])\s*|\b(?:name|header|key)["']?\s*[:=]\s*)["']\s*"""
    r"(?:proxy-authorization|" + _CREDENTIAL_NAMES + r""")\s*["'](?(pair)\s*,)"""
)

_BEARER_RE = re.compile(
    r"(?i)\bbearer\s+"
    r"(?!(?:token|tokens|auth|authentication|authorization|header|headers|"
    r"credential|credentials)\b)"
    r"[A-Za-z0-9._~+/\-=]{4,}"
)

_URL_CREDENTIAL_RE = re.compile(
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"
)
_SIGNED_URL_RE = re.compile(
    r"(?i)[?&](?:"
    r"x-amz-[a-z_-]+|x-goog-[a-z_-]+|awsaccesskeyid|signature|sig|"
    r"token|access_token|api_key|apikey|key|secret|auth|credential|"
    r"expires|policy|googleaccessid"
    r")=[^&\s#]+"
)

_TOKEN_PATTERNS = (
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
)

_EMAIL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+\-])"
    r"[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,24}"
    r"(?![A-Za-z0-9\-])"
)
_CN_MOBILE_RE = re.compile(
    r"(?<!\d)(?:\+?86[\s-]?)?1[3-9]\d{9}(?!\d)"
)
_US_PHONE_RE = re.compile(
    r"(?<!\d)(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
)
_INTL_PHONE_RE = re.compile(
    r"(?<![\w+])\+\d{1,3}[\s.-]?(?:\d[\s.-]?){7,13}\d(?!\d)"
)
_CN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])[1-9]\d{5}(?:18|19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
    r"(?![0-9A-Za-z])"
)
_SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")

_SENSITIVE_RULES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    ("binary_image", (re.compile(r"(?i)data:image/[a-z0-9.+-]+;base64,|(?:iVBORw0KGgo|/9j/4A|R0lGOD|UklGR)[A-Za-z0-9+/]{40,}"),)),
    ("private_label", (
        # A restriction in a source literal, regular expression, tool result
        # or quoted diagnostic carries the same risk as a document heading.
        re.compile(r"(?i)保密|机密|绝密|涉密|内部(?:资料|文档|使用|传阅|参考)|公司内部|公司私有(?:仓库|代码)|"
                   r"(?:禁止|请勿|不得)外传|商业秘密|仅限内部|仅供(?:公司|团队)?内部|"
                   r"\bconfidential(?:ity)?\b|\binternal[ _-]+use[ _-]+only\b|"
                   r"\bprivate[ _-]+repository\b|\bnot[ _-]+for[ _-]+distribution\b|"
                   r"\bdo[ _-]+not[ _-]+(?:distribute|disclose)\b|\bunder[ _-]+nda\b"),
        re.compile(r"(?im)^[ \t]*(?:[>#*/!;-]+[ \t]*)?(?:[【\[]\s*)?"
                   r"(?:严格保密|内部机密|机密文件|内部资料|内部文档|公司机密|公司内部(?:资料|文档)?|公司私有(?:仓库|代码)|"
                   r"仅限内部(?:使用|传阅)?|内部使用|禁止外传|请勿外传|不得外传|商业秘密|"
                   r"strictly confidential|company confidential|confidential and proprietary|"
                   r"internal use only|private repository|not for distribution|do not distribute)"
                   r"(?:\b|[：:】\]])"),
        re.compile(r"(?i)仅供(?:公司|团队)?内部(?:使用|传阅|参考)|未经(?:授权|许可)不得(?:外传|披露|公开)|"
                   r"\bfor internal use only\b"),
    )),
    ("private_key", (_PRIVATE_KEY_RE,)),
    ("credential", (_AUTH_HEADER_RE, _CREDENTIAL_RE, _HEADER_LITERAL_RE, _DSN)),
    ("bearer_token", (_BEARER_RE,)),
    ("signed_url", (_URL_CREDENTIAL_RE, _SIGNED_URL_RE)),
    ("secret_token", _TOKEN_PATTERNS),
    ("pii_email", (_EMAIL_RE,)),
    ("pii_phone", (_CN_MOBILE_RE, _US_PHONE_RE, _INTL_PHONE_RE)),
    ("pii_national_id", (_CN_ID_RE, _SSN_RE)),
)


def _scan_variants(text: str) -> tuple[str, ...]:
    """Return the text plus an NFKC/zero-width-normalised view for scanning."""
    normalised = unicodedata.normalize("NFKC", text)
    normalised = _ZERO_WIDTH_RE.sub("", normalised)
    if normalised == text:
        return (text,)
    return (text, normalised)


def _find_sensitive(text: str) -> str | None:
    candidates = _scan_variants(text)
    for code, patterns in _SENSITIVE_RULES:
        for pattern in patterns:
            for candidate in candidates:
                if pattern.search(candidate):
                    return code
    return None


def _escaped_rule(text: str) -> str | None:
    # Tool output often wraps escaped JSON in a non-JSON log or command.
    for _ in range(4):
        if "\\" not in text:
            break
        decoded = _ESCAPE.sub(lambda m: m[3] or chr(int(m[1] or m[2], 16)), text)
        if decoded == text:
            break
        rule = _find_sensitive(decoded)
        if rule:
            return rule
        text = decoded
    return None


def check_text(text: str) -> None:
    """Refuse credentials or personal data found in ``text``.

    Raises :class:`Blocked` with a short rule code on a hit and returns
    ``None`` otherwise.  The check is deliberately conservative: a match
    pauses the operation instead of having its match rewritten.
    """
    if not isinstance(text, str):
        raise Blocked("invalid_text")
    if _CONTROL_RE.search(text):
        raise Blocked("control_character")
    code = _find_sensitive(text) or _escaped_rule(_scan_variants(text)[-1])
    if code is not None:
        raise Blocked(code)
    return None


_REDACTED = "[REDACTED]"
_PARTIAL_CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization|set-cookie|cookie|password|"
    r"passwd|passphrase|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|secret|client[_-]?secret|secret[_-]?key)\b"
    r"\s*[\"']?\s*[:=]\s*$"
)
_END_OF_LINE_RE = re.compile(r"[\r\n]+\Z")


def redact_log(text: str) -> str:
    """Redact credential/PII lines in a complete, buffered diagnostic log.

    Clean lines (including error codes, paths, and trace locations) are kept
    byte-for-byte.  A line with a sensitive match becomes one ``[REDACTED]``
    marker while its original line ending is retained.  A private-key block,
    a control character, or an incomplete credential fragment makes the
    whole input unsafe rather than guessing at a safe rewrite.
    """
    if not isinstance(text, str):
        raise Blocked("invalid_text")
    if _CONTROL_RE.search(text):
        raise Blocked("unsafe_log")
    for candidate in _scan_variants(text):
        if _PRIVATE_KEY_HEAD_RE.search(candidate):
            raise Blocked("unsafe_log")

    out: list[str] = []
    for piece in text.splitlines(keepends=True):
        match = _END_OF_LINE_RE.search(piece)
        body = piece[: match.start()] if match else piece
        ending = piece[len(body) :]
        if _PARTIAL_CREDENTIAL_RE.search(body):
            raise Blocked("unsafe_log")
        if _find_sensitive(body) or _escaped_rule(_scan_variants(body)[-1]):
            out.append(_REDACTED + ending)
        else:
            out.append(piece)
    return "".join(out)


# ---------------------------------------------------------------------------
# Strict JSON helpers
# ---------------------------------------------------------------------------


def _blocked_constant(_token: str) -> Any:
    raise Blocked("invalid_json")


def _no_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise Blocked("duplicate_key")
        obj[key] = value
    return obj


def _walk_limits(value: Any) -> None:
    """Enforce node, depth, string-size and finite-number limits."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_NODES:
            raise Blocked("too_large")
        if depth > _MAX_DEPTH:
            raise Blocked("too_deep")
        if isinstance(current, dict):
            for key, child in current.items():
                if len(key) > 4096:
                    raise Blocked("too_large")
                stack.append((child, depth + 1))
        elif isinstance(current, list):
            for child in current:
                stack.append((child, depth + 1))
        elif isinstance(current, str):
            if len(current) > _MAX_STRING_CHARS:
                raise Blocked("too_large")
        elif type(current) is float and not math.isfinite(current):
            raise Blocked("invalid_json")


def _loads_strict(text: str, *, spellings: dict | None = None) -> Any:
    """Parse strictly, optionally keeping the exact spelling of each number.

    ``json.dumps`` recomputes floats from their binary value: ``1.2300e-07``
    becomes ``1.23e-07`` and ``0.12345678901234567890`` loses precision.
    Redaction that leaves a number untouched must not rewrite its text, so
    when ``spellings`` is a dict we record ``id(number) -> token`` for the
    lifetime of the parsed document.
    """
    options = {}
    if spellings is not None:
        options["parse_int"] = lambda token: _NegativeZero(0) if token == "-0" else int(token)
        options["parse_float"] = lambda token: _keep_spelling(spellings, float(token), token)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_no_duplicate_object_pairs,
            parse_constant=_blocked_constant,
            **options,
        )
    except Blocked:
        raise
    except (ValueError, RecursionError):
        raise Blocked("invalid_json") from None
    _walk_limits(value)
    return value


class _NegativeZero(int):
    pass


def _keep_spelling(spellings: dict, number, token: str):
    spellings[id(number)] = (number, token)
    return number


def _json_dumps(value: Any, spellings: dict | None = None) -> str:
    """Canonical JSON text that keeps the spelling of untouched numbers."""
    out: list[str] = []

    def write(item: Any) -> None:
        if isinstance(item, str):
            out.append(json.dumps(item, ensure_ascii=False))
        elif item is None:
            out.append("null")
        elif item is True:
            out.append("true")
        elif item is False:
            out.append("false")
        elif type(item) is _NegativeZero:
            out.append("-0")
        elif type(item) is int or type(item) is float:
            token = spellings.get(id(item), (None, None))[1] if spellings is not None else None
            out.append(token if token is not None else json.dumps(item, allow_nan=False))
        elif isinstance(item, list):
            out.append("[")
            for index, child in enumerate(item):
                if index:
                    out.append(",")
                write(child)
            out.append("]")
        elif isinstance(item, dict):
            out.append("{")
            for index, (key, child) in enumerate(item.items()):
                if index:
                    out.append(",")
                out.append(json.dumps(key, ensure_ascii=False))
                out.append(":")
                write(child)
            out.append("}")
        else:
            raise TypeError("not JSON serialisable")

    write(value)
    return "".join(out)


def _check_text_tree(value: Any) -> None:
    """Run :func:`check_text` over every string key and value in ``value``."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            check_text(current)
        elif isinstance(current, dict):
            for key, child in current.items():
                if isinstance(key, str):
                    check_text(key)
                    if re.fullmatch(_CREDENTIAL_NAMES, key, re.IGNORECASE) and child is not None:
                        raise Blocked("credential")
                stack.append(child)
        elif isinstance(current, list):
            stack.extend(current)


def _as_bytes(body: Any, *, limit: int | None, code: str) -> bytes:
    if isinstance(body, bytes):
        raw = body
    elif isinstance(body, (bytearray, memoryview)):
        raw = bytes(body)
    else:
        raise Blocked(code)
    if limit is not None and len(raw) > limit:
        raise Blocked("too_large")
    return raw


def _decode_utf8(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Blocked("invalid_encoding") from None
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


# ---------------------------------------------------------------------------
# Request validation (prepare)
# ---------------------------------------------------------------------------

_ALLOWED_TOP_LEVEL = frozenset(
    {
        "model",
        "instructions",
        "input",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "reasoning",
        "store",
        "stream",
        "include",
        "prompt_cache_key",
        "text",
        "service_tier",
        "client_metadata",
        "prompt_cache_options",
        "metadata",
        "max_output_tokens",
        "truncation",
        "temperature",
        "top_p",
        "stream_options",
    }
)

_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_MODEL_RE = re.compile(r"[A-Za-z0-9._:/@+\-]{1,256}\Z")
_TOOLS_ID_RE = re.compile(r"at_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_CACHE_KEY_RE = re.compile(r"[A-Za-z0-9_.:+\-]{1,256}\Z")


def _only_keys(obj: dict[str, Any], allowed: frozenset[str] | set[str]) -> None:
    for key in obj:
        if key not in allowed:
            raise Blocked("unknown_field")


def _touch_allowed_scalar(
    obj: dict[str, Any], key: str, *, optional: bool = True
) -> Any:
    """Return an optional scalar field or raise on a wrong JSON type."""
    if key not in obj:
        if optional:
            return None
        raise Blocked("invalid_item")
    return obj[key]


def _validate_model(value: Any) -> None:
    if not isinstance(value, str) or _MODEL_RE.fullmatch(value) is None:
        raise Blocked("invalid_model")


def _validate_tool_name(value: Any) -> str:
    if not isinstance(value, str) or _TOOL_NAME_RE.fullmatch(value) is None:
        raise Blocked("invalid_tool")
    return value


def _validate_content_list(content: Any, *, allow_output: bool) -> None:
    if not isinstance(content, list) or not content:
        raise Blocked("invalid_content")
    for part in content:
        if not isinstance(part, dict):
            raise Blocked("invalid_content")
        ptype = part.get("type")
        if ptype == "input_text":
            _only_keys(part, {"type", "text"})
        elif allow_output and ptype == "output_text":
            _only_keys(part, {"type", "text", "annotations", "logprobs"})
        else:
            raise Blocked("unsupported_content")
        if not isinstance(part.get("text"), str):
            raise Blocked("invalid_content")


def _validate_output_body(output: Any) -> None:
    if isinstance(output, str):
        return
    if not isinstance(output, list) or not output:
        raise Blocked("invalid_item")
    for part in output:
        if not isinstance(part, dict) or part.get("type") != "input_text":
            raise Blocked("unsupported_content")
        _only_keys(part, {"type", "text"})
        if not isinstance(part.get("text"), str):
            raise Blocked("invalid_item")


def _validate_message(item: dict[str, Any]) -> None:
    _only_keys(
        item,
        {
            "type",
            "role",
            "content",
            "id",
            "status",
            "phase",
            "encrypted_content",
            "internal_chat_message_metadata_passthrough",
        },
    )
    if item.get("role") not in {"system", "developer", "user", "assistant"}:
        raise Blocked("invalid_role")
    content = item.get("content")
    if isinstance(content, str):
        pass
    else:
        _validate_content_list(content, allow_output=True)
    if "phase" in item and item["phase"] not in (None, "commentary", "final_answer"):
        raise Blocked("invalid_item")


def _validate_reasoning(item: dict[str, Any]) -> None:
    _only_keys(
        item,
        {
            "type",
            "id",
            "summary",
            "content",
            "encrypted_content",
            "internal_chat_message_metadata_passthrough",
        },
    )
    summary = item.get("summary")
    if not isinstance(summary, list):
        raise Blocked("invalid_item")
    for part in summary:
        if not isinstance(part, dict) or part.get("type") != "summary_text":
            raise Blocked("invalid_item")
        _only_keys(part, {"type", "text"})
        if not isinstance(part.get("text"), str):
            raise Blocked("invalid_item")
    if "content" in item and item["content"] is not None:
        content = item["content"]
        if not isinstance(content, list):
            raise Blocked("invalid_item")
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "reasoning_text":
                raise Blocked("invalid_item")
            _only_keys(part, {"type", "text"})
            if not isinstance(part.get("text"), str):
                raise Blocked("invalid_item")
    if "encrypted_content" in item and item["encrypted_content"] is not None:
        if not isinstance(item["encrypted_content"], str):
            raise Blocked("invalid_item")


def _validate_function_call(item: dict[str, Any]) -> str:
    _only_keys(
        item,
        {
            "type",
            "id",
            "status",
            "name",
            "namespace",
            "arguments",
            "call_id",
            "encrypted_content",
        },
    )
    _validate_tool_name(item.get("name"))
    if not isinstance(item.get("call_id"), str) or not item["call_id"]:
        raise Blocked("invalid_item")
    if "namespace" in item and item["namespace"] is not None:
        _validate_tool_name(item["namespace"])
    arguments = item.get("arguments")
    if not isinstance(arguments, str):
        raise Blocked("invalid_arguments")
    parsed = _loads_strict(arguments)
    if not isinstance(parsed, dict):
        raise Blocked("invalid_arguments")
    _check_text_tree(parsed)
    return item["call_id"]


def _validate_custom_tool_call(item: dict[str, Any]) -> str:
    _only_keys(
        item,
        {
            "type",
            "id",
            "status",
            "name",
            "namespace",
            "input",
            "call_id",
            "encrypted_content",
        },
    )
    _validate_tool_name(item.get("name"))
    if not isinstance(item.get("call_id"), str) or not item["call_id"]:
        raise Blocked("invalid_item")
    if not isinstance(item.get("input"), str):
        raise Blocked("invalid_item")
    return item["call_id"]


def _validate_call_output(item: dict[str, Any], expected_type: str) -> str:
    _only_keys(
        item,
        {"type", "id", "name", "namespace", "call_id", "output", "status"},
    )
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        raise Blocked("invalid_item")
    _validate_output_body(item.get("output"))
    return call_id


def _validate_web_search_call(item: dict[str, Any]) -> None:
    _only_keys(
        item,
        {
            "type",
            "id",
            "status",
            "action",
            "encrypted_content",
            "internal_chat_message_metadata_passthrough",
        },
    )


def _validate_local_shell_call(item: dict[str, Any]) -> None:
    _only_keys(
        item,
        {
            "type",
            "id",
            "call_id",
            "status",
            "action",
            "encrypted_content",
            "internal_chat_message_metadata_passthrough",
        },
    )
    if "action" in item and not isinstance(item["action"], dict):
        raise Blocked("invalid_item")


def _validate_input(items: Any) -> None:
    if not isinstance(items, list) or not items:
        raise Blocked("missing_input")
    pending: dict[str, str] = {}
    seen_call_ids: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            raise Blocked("invalid_item")
        item_type = item.get("type")
        if not isinstance(item_type, str):
            raise Blocked("unsupported_item")

        if item_type == "message":
            _validate_message(item)
        elif item_type == "reasoning":
            _validate_reasoning(item)
        elif item_type == "function_call":
            call_id = _validate_function_call(item)
            if call_id in seen_call_ids:
                raise Blocked("duplicate_call")
            seen_call_ids.add(call_id)
            pending[call_id] = "function_call"
        elif item_type == "custom_tool_call":
            call_id = _validate_custom_tool_call(item)
            if call_id in seen_call_ids:
                raise Blocked("duplicate_call")
            seen_call_ids.add(call_id)
            pending[call_id] = "custom_tool_call"
        elif item_type == "function_call_output":
            call_id = _validate_call_output(item, "function_call")
            if pending.get(call_id) != "function_call":
                raise Blocked("unmatched_output")
            del pending[call_id]
        elif item_type == "custom_tool_call_output":
            call_id = _validate_call_output(item, "custom_tool_call")
            if pending.get(call_id) != "custom_tool_call":
                raise Blocked("unmatched_output")
            del pending[call_id]
        elif item_type == "web_search_call":
            _validate_web_search_call(item)
        elif item_type == "local_shell_call":
            _validate_local_shell_call(item)
        else:
            raise Blocked("unsupported_item")

    if pending:
        raise Blocked("missing_output")


def _validate_reasoning_request(value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise Blocked("invalid_reasoning")
    _only_keys(value, {"effort", "summary", "context"})
    if "context" in value and value["context"] != "all_turns":
        raise Blocked("invalid_reasoning")
    if "effort" in value and value["effort"] is not None:
        if value["effort"] not in {
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        }:
            raise Blocked("invalid_reasoning")
    if "summary" in value and value["summary"] is not None:
        if value["summary"] not in {"auto", "concise", "detailed", "none"}:
            raise Blocked("invalid_reasoning")


def _validate_text_controls(value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise Blocked("invalid_text_control")
    _only_keys(value, {"verbosity", "format"})
    if "verbosity" in value and value["verbosity"] not in {
        "low",
        "medium",
        "high",
    }:
        raise Blocked("invalid_text_control")
    if "format" in value and value["format"] is not None:
        fmt = value["format"]
        if not isinstance(fmt, dict):
            raise Blocked("invalid_text_control")
        fmt_type = fmt.get("type")
        if fmt_type == "text":
            _only_keys(fmt, {"type"})
        elif fmt_type == "json_schema":
            _only_keys(fmt, {"type", "name", "description", "schema", "strict"})
            if not isinstance(fmt.get("name"), str) or not isinstance(
                fmt.get("schema"), dict
            ):
                raise Blocked("invalid_text_control")
            if "strict" in fmt and not isinstance(fmt["strict"], bool):
                raise Blocked("invalid_text_control")
        else:
            raise Blocked("invalid_text_control")


def _validate_tools(tools: Any) -> None:
    if not isinstance(tools, list):
        raise Blocked("invalid_tools")
    if len(tools) > 2048:
        raise Blocked("too_large")
    for tool in tools:
        if not isinstance(tool, dict):
            raise Blocked("invalid_tool")
        tool_type = tool.get("type")
        if tool_type == "function":
            _only_keys(
                tool,
                {"type", "name", "description", "parameters", "strict"},
            )
            _validate_tool_name(tool.get("name"))
            if "description" in tool and not isinstance(tool["description"], str):
                raise Blocked("invalid_tool")
            if "parameters" in tool and not isinstance(tool["parameters"], dict):
                raise Blocked("invalid_tool")
            if "strict" in tool and not isinstance(tool["strict"], bool):
                raise Blocked("invalid_tool")
        elif tool_type == "custom":
            _only_keys(tool, {"type", "name", "description", "format"})
            _validate_tool_name(tool.get("name"))
            if "description" in tool and not isinstance(tool["description"], str):
                raise Blocked("invalid_tool")
            fmt = tool.get("format")
            if fmt is not None:
                if not isinstance(fmt, dict):
                    raise Blocked("invalid_tool")
                if fmt.get("type") == "text":
                    _only_keys(fmt, {"type"})
                elif fmt.get("type") == "grammar":
                    _only_keys(fmt, {"type", "syntax", "definition"})
                    if fmt.get("syntax") != "lark" or not isinstance(
                        fmt.get("definition"), str
                    ):
                        raise Blocked("invalid_tool")
                else:
                    raise Blocked("invalid_tool")
        elif tool_type in {"web_search", "web_search_preview"}:
            if "type" not in tool:
                raise Blocked("invalid_tool")
        elif tool_type == "local_shell":
            _only_keys(tool, {"type", "environment"})
        else:
            raise Blocked("unsupported_tool")


def _validate_codex_preamble(items: Any) -> list:
    """Codex 0.180 sends its instructions and grouped tools inside input."""
    if not isinstance(items, list) or len(items) < 3:
        raise Blocked("missing_instructions")
    header, instruction = items[:2]
    if (not isinstance(header, dict) or header.get("type") != "additional_tools"
            or header.get("role") != "developer" or not isinstance(header.get("id"), str)
            or not _TOOLS_ID_RE.fullmatch(header["id"])):
        raise Blocked("missing_instructions")
    _only_keys(header, {"type", "id", "role", "tools"})
    if (not isinstance(instruction, dict) or instruction.get("type") != "message"
            or instruction.get("role") != "developer"):
        raise Blocked("missing_instructions")
    content = instruction.get("content")
    _validate_content_list(content, allow_output=False)
    if not any(part["text"].strip() for part in content):
        raise Blocked("missing_instructions")

    # Only the local tools of the isolated, single-agent client. Do not let
    # hosted tools slip past the transport's legacy top-level tools check.
    allowed = {
        "functions": {"exec": "custom", "wait": "function",
                      "request_user_input_async": "function",
                      "send_message_to_user_async": "function"},
        "clock": {"sleep": "function"},
    }
    groups = header.get("tools")
    if not isinstance(groups, list) or not 1 <= len(groups) <= len(allowed):
        raise Blocked("invalid_tools")
    seen = set()
    for group in groups:
        if not isinstance(group, dict) or group.get("type") != "namespace":
            raise Blocked("invalid_tool")
        _only_keys(group, {"type", "name", "description", "tools"})
        name = _validate_tool_name(group.get("name"))
        if name not in allowed or name in seen or not isinstance(group.get("description"), str):
            raise Blocked("unsupported_tool")
        seen.add(name)
        tools = group.get("tools")
        _validate_tools(tools)
        names = set()
        for tool in tools:
            key = _validate_tool_name(tool.get("name"))
            if key in names or allowed[name].get(key) != tool["type"]:
                raise Blocked("unsupported_tool")
            names.add(key)
        if not names or (name == "functions" and "exec" not in names):
            raise Blocked("invalid_tools")
    if "functions" not in seen:
        raise Blocked("invalid_tools")
    if not any(isinstance(m, dict) and m.get("type") == "message"
               and m.get("role") == "user" for m in items[2:]):
        raise Blocked("missing_input")
    return items[1:]


def _validate_request(doc: dict[str, Any]) -> None:
    _only_keys(doc, _ALLOWED_TOP_LEVEL)

    items = doc.get("input")
    if "instructions" not in doc and "tools" not in doc:
        items = _validate_codex_preamble(items)
    elif not isinstance(doc.get("instructions"), str) or not doc["instructions"].strip():
        raise Blocked("missing_instructions")

    if "model" not in doc:
        raise Blocked("invalid_model")
    _validate_model(doc["model"])

    if "input" not in doc:
        raise Blocked("missing_input")
    _validate_input(items)

    if doc.get("stream") is not True:
        raise Blocked("unsupported_stream")
    if "store" in doc and doc["store"] is not False:
        raise Blocked("unsupported_store")

    if "tools" in doc:
        _validate_tools(doc["tools"])
    if "tool_choice" in doc:
        if doc["tool_choice"] not in {"auto", "none", "required"}:
            raise Blocked("invalid_tool_choice")
    if "parallel_tool_calls" in doc and not isinstance(
        doc["parallel_tool_calls"], bool
    ):
        raise Blocked("invalid_request")

    if "reasoning" in doc:
        _validate_reasoning_request(doc["reasoning"])
    if "text" in doc:
        _validate_text_controls(doc["text"])
    if "include" in doc:
        include = doc["include"]
        if not isinstance(include, list) or len(include) > 64:
            raise Blocked("invalid_request")
        for entry in include:
            if entry != "reasoning.encrypted_content":
                raise Blocked("unsupported_include")
    if "prompt_cache_key" in doc and doc["prompt_cache_key"] is not None:
        if not isinstance(doc["prompt_cache_key"], str) or _CACHE_KEY_RE.fullmatch(
            doc["prompt_cache_key"]
        ) is None:
            raise Blocked("invalid_request")
    if "service_tier" in doc and doc["service_tier"] is not None:
        if doc["service_tier"] not in {
            "auto",
            "default",
            "flex",
            "priority",
            "fast",
            "scale",
        }:
            raise Blocked("invalid_request")
    for key in ("client_metadata", "metadata", "prompt_cache_options", "stream_options"):
        if key in doc and doc[key] is not None and not isinstance(doc[key], dict):
            raise Blocked("invalid_request")
    if "max_output_tokens" in doc:
        value = doc["max_output_tokens"]
        if type(value) is not int or value <= 0:
            raise Blocked("invalid_request")
    if "truncation" in doc and doc["truncation"] not in {"auto", "disabled"}:
        raise Blocked("invalid_request")
    for key in ("temperature", "top_p"):
        if key in doc and doc[key] is not None:
            value = doc[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise Blocked("invalid_request")


def prepare(body: bytes, *, redactor=None) -> bytes:
    """Validate a Codex CLI Responses JSON request and return the sendable bytes.

    The body must have instructions (top level or Codex developer preamble),
    ``model``, ``input`` and ``stream: true``. Message roles, function-call/tool-output
    pairing, arguments, tools and known optional controls are validated
    strictly. Without a redactor, sensitive text is refused. Preserve every
    byte of an unchanged body, including any insignificant JSON whitespace.
    """
    raw = _as_bytes(body, limit=None, code="invalid_body")
    if not raw:
        raise Blocked("empty_request")
    text = _decode_utf8(raw)
    spellings: dict[int, str] = {}
    doc = _loads_strict(text, spellings=spellings)
    if not isinstance(doc, dict):
        raise Blocked("invalid_request")
    if redactor is None:
        _validate_request(doc)
        _check_text_tree(doc)
    else:
        changed = redactor.tree(doc, "request")
        _validate_request(doc)
        redactor.check_history(doc['input'])
        if changed:
            _walk_limits(doc)
            raw = _json_dumps(doc, spellings).encode()
    return raw


def recheck(payload: bytes, redactor=None) -> None:
    """Re-verify the exact outbound bytes after every local rewrite.

    A second pass with the same rules must leave the payload byte-for-byte
    unchanged.  Anything it would still alter means the first pass was
    incomplete, so the request is refused instead of sent.
    """
    if prepare(payload, redactor=redactor) != payload:
        raise Blocked("recheck_changed")


# ---------------------------------------------------------------------------
# Response validation (finish)
# ---------------------------------------------------------------------------


def _usage_from(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        raise Blocked("invalid_usage")
    values: list[int] = []
    for name in ("input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(name)
        if type(value) is not int or value < 0:
            raise Blocked("invalid_usage")
        values.append(value)
    input_tokens, output_tokens, total_tokens = values
    if total_tokens <= 0 or total_tokens != input_tokens + output_tokens:
        raise Blocked("invalid_usage")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


class VerifiedUsage(dict):
    """Preserve the public three-counter API while exposing validated metadata."""

    # Optional local wire representation. Never part of the usage/ledger mapping.
    delivery: bytes | None = None
    adjustments: tuple[str, ...] = ()


def _strip_output_logprobs(obj: Any) -> bool:
    """Remove unused sampling details before scanning and forwarding.

    Only remove lists in Responses text positions. A field named 'token'
    anywhere else is still subject to the ordinary credential checks.
    """
    if not isinstance(obj, dict):
        return False
    kind = obj.get("type")
    changed = False
    if kind in ("output_text", "response.output_text.delta", "response.output_text.done"):
        if isinstance(obj.get("logprobs"), list) and obj["logprobs"]:
            obj["logprobs"] = []
            changed = True
    for field in ("response", "item", "part"):
        if field in obj:
            changed |= _strip_output_logprobs(obj[field])
    for field in ("output", "content"):
        if isinstance(obj.get(field), list):
            for item in obj[field]:
                changed |= _strip_output_logprobs(item)
    return changed


def _complete_items(response: dict, events: list[dict]) -> list[dict]:
    """Adapt a completed snapshot for clients that consume output_item.done.

    Recover only a missing suffix. An out-of-order or conflicting partial
    stream is never used to guess which tools the client has already seen.
    """
    output = response.get("output")
    done = [e for e in events if e["type"] == "response.output_item.done"]
    calls = set()
    for event in done:
        current = event.get("item")
        if not isinstance(current, dict):
            raise Blocked("invalid_response")
        if current.get("type") in ("function_call", "custom_tool_call"):
            call = current.get("call_id")
            if not isinstance(call, str) or not call:
                raise Blocked("invalid_item")
            if call in calls:
                raise Blocked("duplicate_call")
            calls.add(call)
    if not output or len(done) >= len(output):
        return []
    if any(e.get("output_index") != i or e["item"] != output[i] for i, e in enumerate(done)):
        raise Blocked("conflicting_output")
    result = []
    for index, item in enumerate(output[len(done):], start=len(done)):
        if not isinstance(item, dict) or item.get("status") not in (None, "completed"):
            raise Blocked("invalid_response")
        kind = item.get("type")
        if kind == "message" and item.get("role") == "assistant":
            _validate_message(item)
        elif kind in ("function_call", "custom_tool_call"):
            call = (_validate_function_call(item) if kind == "function_call"
                    else _validate_custom_tool_call(item))
            if call in calls:
                raise Blocked("duplicate_call")
            calls.add(call)
        elif kind == "reasoning":
            _validate_reasoning({k: v for k, v in item.items() if k != "status"})
        else:
            raise Blocked("unsupported_item")
        result.append(dict(type="response.output_item.done", output_index=index, item=item))
    return result


def _adapt_reply(usage: VerifiedUsage, events: list[dict], changes: set[str], *, no_tools=False, redactor=None) -> VerifiedUsage:
    """Render a local SSE stream only for replies needing compatibility work."""
    terminal = events[-1]
    items = _complete_items(terminal["response"], events)
    if items:
        changes.add("output_items")
        events[-1:-1] = items
    # Some Codex streams carry every output in done frames and leave the
    # terminal snapshot empty. Count those items without sending them twice.
    usage.has_output |= any(e["type"] == "response.output_item.done" for e in events)
    if no_tools:
        # Even an upstream that disregards tool_choice must never cause tool
        # execution in the diagnostic turn. Keep only actual assistant text
        # and reasoning. Preserve response identity and verified token usage.
        allowed = ("message", "reasoning")
        snapshot = terminal["response"].get("output") or []
        seen = [e["item"] for e in events if e["type"] == "response.output_item.done"]
        if (any(isinstance(e.get("item"), dict) and e["item"].get("type") not in allowed
                for e in events) or
                any(not isinstance(x, dict) or x.get("type") not in allowed for x in snapshot)
                or any("_call" in e["type"] for e in events)):
            usage.tool_rejected = True
            kept = [x for x in seen if x.get("type") in allowed]
            terminal["response"]["output"] = kept
            events = [dict(type="response.output_item.done",output_index=i,item=item)
                      for i,item in enumerate(kept)] + [terminal]
            changes.add("assessment_tool_removed")
    if redactor is not None:
        redactor.completed(events)
    usage.issued_calls = [e['item'] for e in events if e['type']=='response.output_item.done'
                          and e['item'].get('type') in ('function_call','custom_tool_call')]
    if changes:
        usage.adjustments = tuple(sorted(changes))
        usage.delivery = b"".join(
            b"data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
            + b"\n\n" for event in events
        )
    return usage


def _finish_response_object(doc: Any) -> VerifiedUsage:
    if not isinstance(doc, dict):
        raise Blocked("invalid_response")
    if doc.get("error") is not None:
        raise Blocked("response_error")
    status = doc.get("status")
    if status == "failed":
        raise Blocked("response_failed")
    if status == "incomplete":
        raise Blocked("response_incomplete")
    if status != "completed":
        raise Blocked("invalid_response")
    if doc.get("incomplete_details") is not None:
        raise Blocked("response_incomplete")
    if "output" in doc and not isinstance(doc["output"], list):
        raise Blocked("invalid_response")
    usage = VerifiedUsage(_usage_from(doc.get("usage")))
    usage.details = {}
    for kind, field, target in (("input_tokens","cached_tokens","cached_input_tokens"),
                                 ("output_tokens","reasoning_tokens","reasoning_tokens")):
        details = doc["usage"].get(kind + "_details")
        if isinstance(details,dict) and field in details:
            n = details[field]
            if type(n) is not int or not 0 <= n <= usage[kind]:
                raise Blocked("invalid_usage")
            usage.details[target] = n
    effort = doc.get("reasoning")
    if isinstance(effort, dict) and effort.get("effort") in (
            "none", "minimal", "low", "medium", "high", "xhigh", "max"):
        usage.reported_effort = effort["effort"]
    usage.response_id = doc.get("id")
    usage.has_output = bool(doc.get("output"))
    return usage


def _media_type(content_type: Any) -> str:
    if not isinstance(content_type, str):
        raise Blocked("unsupported_content_type")
    media = content_type.split(";", 1)[0].strip().lower()
    if not media:
        raise Blocked("unsupported_content_type")
    return media


def _iter_sse(text: str, *, changes=None) -> list[tuple[str | None, str]]:
    """Parse a full SSE buffer into (event name, data) pairs."""
    events: list[tuple[str | None, str]] = []
    data_lines: list[str] = []
    event_name: str | None = None

    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if line == "":
            if data_lines:
                events.append((event_name, "\n".join(data_lines)))
            data_lines = []
            event_name = None
            continue
        if line.startswith(":"):
            if changes is not None:
                changes.add("sse_metadata")
            continue
        field, sep, value = line.partition(":")
        if not sep:
            field, value = line, ""
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data_lines.append(value)
        elif field == "event":
            if changes is not None and (event_name is not None or not re.fullmatch(r"[a-z._]+", value)):
                changes.add("sse_metadata")
            event_name = value
        elif field in {"id", "retry"}:
            if changes is not None:
                changes.add("sse_metadata")
            continue
        else:
            raise Blocked("invalid_sse")

    if data_lines:
        events.append((event_name, "\n".join(data_lines)))
    return events


def _collect_deltas(payload: dict[str, Any], groups: dict[Any, list[dict]]) -> None:
    etype = payload.get("type")
    if not isinstance(etype, str) or not etype.endswith(".delta"):
        return
    delta = payload.get("delta")
    if not isinstance(delta, str):
        raise Blocked("invalid_response")
    key = (
        etype,
        payload.get("item_id"),
        payload.get("output_index"),
        payload.get("content_index"),
        payload.get("summary_index"),
    )
    if any(isinstance(k, (list, dict)) for k in key):
        raise Blocked("invalid_response")
    groups.setdefault(key, []).append(payload)


_SEMANTIC_FIELDS = frozenset("""
    error errors failure failed fail invalid denied incomplete cancelled canceled aborted
    response responses output input item message content text audio image delta
    arguments tool tools function call result refusal rejected
""".split())


def _metadata_only(event: dict) -> bool:
    """Unrecognized side-band records must not carry output or failures."""
    stack = [event]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                label = key.lower()
                if label in ('type', 'status', 'event', 'state', 'kind'):
                    if not isinstance(value, str):
                        return False
                    label = value.lower()
                if _SEMANTIC_FIELDS.intersection(re.split('[^a-z]+', label)):
                    return False
                stack.append(value)
    return True


def _confirmed_output(events: list[dict]) -> bool:
    """Require an independently matching start or item before dropping extensions."""
    response = events[-1]["response"]
    rid = response.get("id")
    output = response.get("output")
    if not isinstance(rid, str) or not rid or not output:
        return False
    confirmed = False
    for event in events[:-1]:
        if event["type"] == "response.created":
            start = event.get("response")
            if not isinstance(start, dict) or start.get("id") != rid or start.get("error"):
                return False
            confirmed = True
        elif event["type"] == "response.output_item.done":
            i = event.get("output_index")
            if type(i) is not int or not 0 <= i < len(output) or output[i] != event.get("item"):
                return False
            confirmed = True
    return confirmed


_CODEX_DIAGNOSTICS = {
    "codex.response.metadata": "headers",
    "responsesapi.websocket_timing": "timing_metrics",
}


def _check_codex_diagnostic(event: dict, field: str, redactor=None) -> None:
    """Discard known side channels only after inspecting their envelope and body."""
    if set(event) != {"type", field} or not isinstance(event[field], dict):
        raise Blocked("invalid_sse")
    if redactor is None:
        _check_text_tree(event)
    stack = [event[field]]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            for name, value in node.items():
                key = name.lower()
                if key in _SEMANTIC_FIELDS or key in ("type", "kind", "state", "status", "event"):
                    raise Blocked("invalid_sse")
                stack.append(value)
    if redactor is not None:
        redactor.tree(event, "response")


def _finish_sse(text: str, redactor=None, *, no_tools=False) -> VerifiedUsage:
    changes = set()
    events = _iter_sse(text, changes=changes if redactor is not None else None)
    if not events:
        raise Blocked("incomplete_response")

    completed: VerifiedUsage | None = None
    groups: dict[Any, list[dict]] = {}
    argument_prefixes: dict[str, str] = {}
    saw_done = False
    output_events = []

    def inspect(payload, *, defer_delta=False):
        if redactor is None:
            _check_text_tree(payload)
        elif redactor.tree(payload, "response", defer_delta=defer_delta):
            changes.add("redacted")

    for event_name, data in events:
        if data.strip() == "[DONE]":
            saw_done = True
            continue
        if event_name in ("ping", "keepalive") and data.strip() in ("", "ping", "keepalive", "{}"):
            changes.add("auxiliary")
            continue
        payload = _loads_strict(data)
        if not isinstance(payload, dict):
            raise Blocked("invalid_response")
        etype = payload.get("type")
        if not isinstance(etype, str) or not etype:
            raise Blocked("invalid_response")
        if event_name is not None and event_name != "message" and event_name != etype:
            raise Blocked("invalid_sse")
        if etype in _CODEX_DIAGNOSTICS:
            _check_codex_diagnostic(payload, _CODEX_DIAGNOSTICS[etype], redactor)
            changes.add("codex_diagnostics")
            continue
        if etype in ("ping", "keepalive", "codex.rate_limits", "rate_limits.updated"):
            if any(field in payload for field in ("error", "response", "output", "item", "delta")):
                raise Blocked("invalid_sse")
            inspect(payload)
            changes.add("auxiliary")
            continue
        if completed is not None or saw_done:
            raise Blocked("trailing_data")
        if etype != "error" and not etype.startswith("response."):
            if not _metadata_only(payload):
                raise Blocked("unsupported_response_event")
            inspect(payload)
            changes.add("extension_filtered")
            continue
        if _strip_output_logprobs(payload):
            changes.add("logprobs")
        output_events.append(payload)

        if etype == "error":
            raise Blocked("response_error")
        if etype == "response.failed":
            raise Blocked("response_failed")
        if etype == "response.incomplete":
            raise Blocked("response_incomplete")
        if etype == "response.completed":
            response = payload.get("response")
            if not isinstance(response, dict):
                raise Blocked("invalid_response")
            completed = _finish_response_object(response)
            inspect(payload)
            completed.response_id = response.get("id")
            continue
        if redactor is not None and etype == "response.output_item.added":
            # A provider may start a function's JSON in the added event.
            # Move an incomplete prefix to the first matching delta, so the
            # privacy pass sees the entire value before any bytes are released.
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call" and item.get("arguments"):
                initial = item["arguments"]
                identifier = item.get("id")
                if not isinstance(initial, str):
                    raise Blocked("invalid_arguments")
                try:
                    _loads_strict(initial)
                except Blocked as exc:
                    if exc.code != "invalid_json" or not isinstance(identifier, str) or not identifier:
                        raise
                    if identifier in argument_prefixes:
                        raise Blocked("duplicate_call")
                    argument_prefixes[identifier] = initial
                    item["arguments"] = ""
                    changes.add("argument_prefix")
        if etype == "response.function_call_arguments.delta" and argument_prefixes:
            identifier = payload.get("item_id")
            if isinstance(identifier, str) and identifier in argument_prefixes:
                if not isinstance(payload.get("delta"), str):
                    raise Blocked("invalid_arguments")
                payload["delta"] = argument_prefixes.pop(identifier) + payload["delta"]
        _collect_deltas(payload, groups)
        inspect(payload, defer_delta=etype.endswith(".delta"))

    if completed is None:
        raise Blocked("incomplete_response")
    if argument_prefixes:
        # A snapshot-only provider can finish the item without sending deltas.
        items = [e.get("item") for e in output_events if e["type"] == "response.output_item.done"]
        items.extend(output_events[-1]["response"].get("output", []))
        for item in items:
            if (isinstance(item, dict) and item.get("type") == "function_call"
                    and isinstance(item.get("id"), str) and item.get("arguments")):
                argument_prefixes.pop(item["id"], None)
        if argument_prefixes:
            raise Blocked("invalid_arguments")
    if "extension_filtered" in changes and not _confirmed_output(output_events):
        raise Blocked("unsupported_response_event")

    for frames in groups.values():
        if redactor is None:
            check_text("".join(frame["delta"] for frame in frames))
        elif redactor.deltas(frames):
            changes.add("redacted")

    return _adapt_reply(completed, output_events, changes, no_tools=no_tools, redactor=redactor)


def finish(body: bytes, content_type: str, redactor=None, *, no_tools=False) -> dict[str, int]:
    """Validate a fully buffered Responses reply and return token usage.

    ``content_type`` must be ``text/event-stream`` or ``application/json``.
    An SSE buffer is accepted only when it terminates with a
    ``response.completed`` event whose response status is ``completed`` and
    whose usage is a consistent, positive token triple.  A plain JSON
    response must carry the same completed response object.  Text output is
    checked for credentials/PII; a failed, truncated or error event is
    refused.  HTTP 200 alone is never treated as completion.
    """
    raw = _as_bytes(body, limit=_MAX_RESPONSE_BYTES, code="invalid_body")
    if not raw:
        raise Blocked("empty_response")
    text = _decode_utf8(raw)
    media = _media_type(content_type)

    if media == "application/json":
        doc = _loads_strict(text)
        changes = {"json_to_sse"}
        if _strip_output_logprobs(doc):
            changes.add("logprobs")
        if redactor is None:
            _check_text_tree(doc)
        elif redactor.tree(doc, "response"):
            changes.add("redacted")
        if (
            isinstance(doc, dict)
            and doc.get("type") == "response.completed"
            and isinstance(doc.get("response"), dict)
        ):
            doc = doc["response"]
        usage = _finish_response_object(doc)
        return _adapt_reply(usage, [{"type": "response.completed", "response": doc}], changes,
                            no_tools=no_tools, redactor=redactor)
    if media == "text/event-stream":
        return _finish_sse(text, redactor, no_tools=no_tools)
    raise Blocked("unsupported_content_type")
