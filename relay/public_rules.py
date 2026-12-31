"""Pure parsing and comparison for the public Pirten contribution-tier rules.

This module never reads the network, the account page or any private data.  A
caller that already obtained the public page text passes it in; the functions
below return a small, normalised document containing only the facts that have
rule meaning (thresholds, review periods, limits, exceptions, column
semantics and effective-date-like values).

Everything else on the page (navigation, styling, random identifiers and
unrelated copy) is deliberately ignored, so a harmless page redecorate does
not look like a rule change.  ``compare`` reports the remaining changes and
``change_event`` wraps them in a small event dict for the controller.

The accepted input is the visible text/HTML of https://free.pirten.com/'.
"""
from __future__ import annotations

from decimal import Decimal
from html.parser import HTMLParser
import hashlib
import json
import re
from typing import Any, Iterable

SCHEMA = "pirten-public-rules/v1"
COMPARE_VERSION = 1

_WS = re.compile(r"\s+")
_CN_NUMBERS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})


class _Invalid(ValueError):
    """A required semantic field was absent or unreadable."""


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str]):
        self.tag = tag
        self.attrs = attrs
        self.children: list[Any] = []


class _Parser(HTMLParser):
    """A tiny tolerant DOM builder; it keeps no content outside the tree."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", {})
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag.lower() not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].children.append(_Node(tag.lower(), {k.lower(): (v or "") for k, v in attrs}))

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return


def _clean(value: str) -> str:
    return _WS.sub(" ", value.replace("\u00a0", " ").replace("\u200b", "")).strip()


def _hidden(node: _Node) -> bool:
    if "hidden" in node.attrs:
        return True
    if node.attrs.get("aria-hidden", "").lower() == "true":
        return True
    # Closed help blocks are not visible page text.  The rules parser never
    # depends on help wording, but skipping them also keeps long help copy out
    # of the semantic fingerprint.
    return node.tag == "details" and "open" not in node.attrs


def _text(node: Any) -> str:
    parts: list[str] = []

    def walk(item: Any) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        if item.tag in ("script", "style", "noscript", "template") or _hidden(item):
            return
        for child in item.children:
            walk(child)

    walk(node)
    return _clean(" ".join(parts))


def _walk(node: Any) -> Iterable[_Node]:
    if not isinstance(node, _Node):
        return
    yield node
    for child in node.children:
        if isinstance(child, _Node):
            yield from _walk(child)


def _cells(tr: _Node) -> list[str]:
    return [_text(child) for child in tr.children if isinstance(child, _Node) and child.tag in ("th", "td")]


def _int_text(value: str) -> int:
    text = value.replace(",", "").replace(" ", "")
    if not text.isdigit():
        raise _Invalid(value)
    return int(text)


def _cents(value: str) -> int:
    try:
        amount = Decimal(value.replace(",", "").strip())
    except Exception as exc:  # noqa: BLE001 - normalise to a private sentinel
        raise _Invalid(value) from exc
    if amount < 0:
        raise _Invalid(value)
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise _Invalid(value)
    return int(cents)


def _need(pattern: str, text: str, flags: int = 0) -> re.Match[str]:
    match = re.search(pattern, text, flags)
    if match is None:
        raise _Invalid(pattern)
    return match


def _cn_small_int(token: str) -> int:
    if token.isdigit():
        return int(token)
    return _CN_NUMBERS.get(token, -1)


def _tier_name(label: str) -> str:
    text = _clean(label).lower().replace(" ", "")
    if "新号" in text or text == "new":
        return "new"
    if text.startswith("s"):
        return "S"
    if text.startswith("a"):
        return "A"
    if text.startswith("b"):
        return "B"
    if text.startswith("c"):
        return "C"
    raise _Invalid(label)


# Column order is not significant; the visible header text identifies the
# meaning.  The canonical order below is fixed in the output so reordering the
# columns does not look like a rule change.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "tier": ("档位", "tier"),
    "pass_rate": ("通过率", "pass rate"),
    "quality": ("工程质量", "quality"),
    "allowance": ("额度", "allowance"),
    "concurrency": ("并发上限", "concurrency limit"),
    "rights": ("权益与限制", "rights"),
}


def _column_key(label: str) -> str | None:
    text = _clean(label).lower()
    if not text:
        return None
    matches = [key for key, aliases in _COLUMN_ALIASES.items() if any(alias in text for alias in aliases)]
    return matches[0] if len(matches) == 1 else None


def _parse_columns(row: list[str]) -> dict[str, str]:
    columns: dict[str, str] = {}
    for label in row:
        key = _column_key(label)
        if key is None or key in columns:
            raise _Invalid("header")
        columns[key] = _clean(label)
    if set(columns) != set(_COLUMN_ALIASES):
        raise _Invalid("header")
    return columns


def _parse_levels(text: str) -> list[dict[str, int | None]]:
    """Read B's "≥80% → 8 · 60%–<80% → 4 · <60% → 2" ladder."""
    levels: list[dict[str, int | None]] = []
    for part in text.split("·"):
        part = _clean(part)
        if not part:
            continue
        with_both = re.search(r"(\d+)\s*%\s*[–—\-~]\s*<\s*(\d+)\s*%\s*→\s*(\d+)", part)
        lower = re.search(r"≥\s*(\d+)\s*%\s*→\s*(\d+)", part)
        upper = re.search(r"<\s*(\d+)\s*%\s*→\s*(\d+)", part)
        if with_both:
            levels.append({"lower_inclusive": int(with_both[1]), "upper_exclusive": int(with_both[2]),
                           "limit": int(with_both[3])})
        elif lower:
            levels.append({"lower_inclusive": int(lower[1]), "upper_exclusive": None, "limit": int(lower[2])})
        elif upper:
            levels.append({"lower_inclusive": None, "upper_exclusive": int(upper[1]),
                           "limit": int(upper[2])})
        else:
            raise _Invalid("concurrency levels")
    if len(levels) != 3:
        raise _Invalid("concurrency levels")
    return levels


def _parse_tier(tier: str, cells: dict[str, str]) -> dict[str, Any]:
    if tier == "new":
        rate = _need(r"满\s*(\d+)\s*判\s*且\s*通过率\s*[≥>]=?\s*(\d+)\s*%", cells["pass_rate"])
        step = _need(r"前\s*([一二三四五六七八九十\d]+)\s*次\s*合格", cells["quality"])
        amounts = re.findall(r"\$([0-9][0-9,]*(?:\.[0-9]{1,2})?)", cells["allowance"])
        if not amounts:
            raise _Invalid("allowance")
        conc = _need(
            r"起步\s*(\d+)\s*[,，]\s*[≥>]=?\s*(\d+)\s*%\s*时\s*满\s*(\d+)\s*/\s*(\d+)\s*判\s*升至\s*(\d+)\s*/\s*(\d+)\s*[,，]\s*低于\s*(\d+)\s*%\s*限\s*(\d+)",
            cells["concurrency"],
        )
        inherit = _need(r"已满\s*(\d+)\s*判", cells["rights"])
        return {
            "unlock_min_judged": int(rate[1]),
            "unlock_min_pass_percent": int(rate[2]),
            "first_review_steps": _cn_small_int(step[1]),
            "allowance_steps_cents": [_cents(a) for a in amounts],
            "concurrency_start": int(conc[1]),
            "concurrency_high": [
                {"min_percent": int(conc[2]), "min_judged": int(conc[3]), "limit": int(conc[5])},
                {"min_percent": int(conc[2]), "min_judged": int(conc[4]), "limit": int(conc[6])},
            ],
            "concurrency_low_percent": int(conc[7]),
            "concurrency_low_limit": int(conc[8]),
            "inherit_min_judged": int(inherit[1]),
            "inherit_requires_verified": "已核验" in cells["rights"],
            "inherit_requires_no_restriction": "无停权或重放限制" in cells["rights"],
        }
    if tier == "S":
        rate = _need(r"[≥>]=?\s*(\d+)\s*%", cells["pass_rate"])
        review = _need(r"每\s*\$([0-9][0-9,]*)\s*复核", cells["allowance"])
        limit = _need(r"^\s*(\d+)\s*$", cells["concurrency"])
        return {"min_pass_percent": int(rate[1]), "review_step_cents": _cents(review[1]),
                "limit": int(limit[1])}
    if tier == "A":
        rate = _need(r"[≥>]=?\s*(\d+)\s*%", cells["pass_rate"])
        review = _need(r"每\s*\$([0-9][0-9,]*)\s*复核", cells["allowance"])
        conc = _need(r"^\s*(\d+)(?:\s*[,，]\s*[≥>]=?\s*(\d+)\s*%\s*时\s*(\d+))?\s*$", cells["concurrency"])
        out: dict[str, Any] = {"min_pass_percent": int(rate[1]), "review_step_cents": _cents(review[1]),
                               "limit": int(conc[1])}
        if conc[2] is not None:
            out.update(high_min_percent=int(conc[2]), high_limit=int(conc[3]))
        return out
    if tier == "B":
        first = _need(r"首次基础额度\s*\$([0-9][0-9,]*)", cells["allowance"])
        review = _need(r"每\s*\$([0-9][0-9,]*)\s*复核", cells["allowance"])
        return {"first_allowance_cents": _cents(first[1]),
                "review_step_cents": _cents(review[1]),
                "concurrency_levels": _parse_levels(cells["concurrency"])}
    if tier == "C":
        usual = _need(r"通常\s*(\d+)", cells["concurrency"])
        top = _need(r"最高\s*(\d+)", cells["concurrency"])
        return {"usual_concurrency": int(usual[1]), "eligible_max_concurrency": int(top[1])}
    raise _Invalid(tier)


def parse_rules(text: str) -> dict[str, Any] | None:
    """Parse the *quality tiers* section from visible page text.

    Returns ``None`` for an unknown or incomplete layout instead of guessing a
    grant.  Callers must treat ``None`` as "unknown layout", not as permission.
    """
    match = _need_section(text)
    if match is None:
        return None
    section = match
    try:
        if "质量分档已启用" in section:
            enabled = True
        elif "质量分档已停用" in section:
            enabled = False
        else:
            return None
        dedupe = _need(r"近\s*(\d+)\s*条有效会话", section)
        tables = re.findall(r"<table\b.*?</table>", section, flags=re.S | re.I)
        if len(tables) != 1:
            return None
        parser = _Parser()
        parser.feed(tables[0])
        rows: list[list[str]] = []
        for node in _walk(parser.root):
            if node.tag == "tr":
                cells = _cells(node)
                if cells:
                    rows.append(cells)
        if len(rows) != 6:
            return None
        columns = _parse_columns(rows[0])
        tiers: dict[str, Any] = {}
        for row in rows[1:]:
            if len(row) != len(columns):
                return None
            cell = {key: row[index] for index, key in enumerate(columns)}
            tiers[_tier_name(cell["tier"])] = _parse_tier(_tier_name(cell["tier"]), cell)
        if set(tiers) != {"new", "S", "A", "B", "C"}:
            return None
        columns = {key: columns[key] for key in _COLUMN_ALIASES}
        _check_repeated_notes(section, tiers)
        notes = _parse_notes(section)
        handoff = _parse_handoff(text)
        return {"schema": SCHEMA, "tiers_enabled": enabled, "dedupe_window": int(dedupe[1]),
                "columns": columns, "tiers": tiers, "notes": notes, "handoff": handoff}
    except _Invalid:
        return None


def _need_section(text: str) -> str | None:
    """Locate exactly one complete quality-tiers section by its id/heading."""
    openings = list(re.finditer(r'(?i)<section\b[^>]*\bid=["\']quality-tiers["\'][^>]*>', text))
    if len(openings) != 1:
        return None
    start = openings[0].end()
    depth = 1
    for tag in re.finditer(r'(?i)<(/?)section\b[^>]*>', text[start:]):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return text[openings[0].start():start + tag.end()]
    return None


def _plain_text(section: str) -> str:
    parser = _Parser()
    parser.feed(section)
    return _text(parser.root)


def _parse_notes(section: str) -> dict[str, Any]:
    text = _plain_text(section)
    pre = _need(r"用到\s*(\d+)\s*%\s*启动预审", text)
    buffer = _need(r"滚动期最多\s*\$([0-9][0-9,]*)\s*缓冲", text)
    tokens = _need(r"输入上限\s*([0-9]+(?:\.[0-9]+)?)\s*([KkMm]?)\s*tokens", text)
    amount = Decimal(tokens[1]) * (Decimal(1000) if tokens[2].lower() == "k" else Decimal(1000000) if tokens[2].lower() == "m" else Decimal(1))
    if amount != amount.to_integral_value():
        raise _Invalid("tokens")
    body = _need(r"单次请求体上限\s*(\d+)\s*MiB", text)
    shared = _need(r"同一出口共享\s*(\d+)\s*并发", text)
    gemini = _need(r"Gemini[^。]{0,80}?共享\s*(\d+)\s*并发", text)
    return {"pre_review_percent": int(pre[1]), "buffer_max_cents": _cents(buffer[1]),
            "input_tokens_limit": int(amount), "request_body_mib": int(body[1]),
            "shared_egress_concurrency": int(shared[1]), "gemini_shared_concurrency": int(gemini[1])}


def _check_repeated_notes(section: str, tiers: dict[str, Any]) -> None:
    """Reject a page whose summary copy contradicts the tier table."""
    text = _plain_text(section)
    for tier in ("S", "A"):
        conc = re.search(rf"(?<![A-Za-z]){tier}\s*并发\s*(\d+)", text)
        if conc and int(conc.group(1)) != tiers[tier]["limit"]:
            raise _Invalid("duplicate concurrency")
        review = re.search(rf"(?<![A-Za-z]){tier}[^。]*?每\s*\$([0-9][0-9,]*)\s*复核", text)
        if review and _cents(review.group(1)) != tiers[tier]["review_step_cents"]:
            raise _Invalid("duplicate review step")
        high = re.search(rf"(?<![A-Za-z]){tier}[^。]*?≥\s*(\d+)\s*%\s*时\s*(\d+)", text)
        if high and tiers[tier].get("high_limit") is not None:
            if int(high.group(1)) != tiers[tier]["high_min_percent"] or int(high.group(2)) != tiers[tier]["high_limit"]:
                raise _Invalid("duplicate high concurrency")
    first_b = re.search(r"B[^。]*?首次基础额度\s*\$([0-9][0-9,]*)", text)
    if first_b and _cents(first_b.group(1)) != tiers["B"]["first_allowance_cents"]:
        raise _Invalid("duplicate B allowance")
    review_b = re.search(r"B[^。]*?每\s*\$([0-9][0-9,]*)\s*复核", text)
    if review_b and _cents(review_b.group(1)) != tiers["B"]["review_step_cents"]:
        raise _Invalid("duplicate B review")


def _parse_handoff(section: str) -> dict[str, int]:
    text = _plain_text(section)
    calls = _need(r"(\d+)\s*次调用上限", text)
    turns = _need(r"(\d+)\s*个助手轮次", text)
    tokens = _need(r"([0-9]+(?:\.[0-9]+)?)\s*([KkMm]?)\s*输入令牌", text)
    warn = _need(r"达到上限的\s*(\d+)\s*%", text)
    amount = Decimal(tokens[1]) * (Decimal(1000) if tokens[2].lower() == "k" else Decimal(1000000) if tokens[2].lower() == "m" else Decimal(1))
    return {"warn_percent": int(warn[1]), "calls_limit": int(calls[1]),
            "assistant_turns_limit": int(turns[1]), "input_tokens_limit": int(amount)}


def parse_template(text: str) -> dict[str, Any] | None:
    """Extract the few numeric rules from the official Chinese template text."""
    match = _need(r"(\d+)\s*条规则", text) if "条规则" in text else None
    try:
        rules = int(match[1]) if match else None
        user = _need(r"至少\s*(\d+)\s*轮用户交互", text)
        assistant = _need(r"至少\s*(\d+)\s*轮有效历史助手消息", text)
        sections = _need(r"以下\s*(\d+)\s*节", text)
        warn = _need(r"上限的\s*(\d+)\s*%", text)
        if rules is None:
            raise _Invalid("rule count")
        return {"rule_count": rules, "min_user_turns": int(user[1]),
                "min_assistant_turns": int(assistant[1]), "handoff_sections": int(sections[1]),
                "warn_percent": int(warn[1]), "handoff_filename": "HANDOFF.md" if "HANDOFF.md" in text else ""}
    except _Invalid:
        return None


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key in sorted(value):
            out.update(_flatten(value[key], f"{prefix}.{key}" if prefix else str(key)))
        return out
    return {prefix: value}


def _kind(path: str) -> str:
    if path.startswith("columns"):
        return "header"
    if "review_step" in path or "window" in path or "period" in path:
        return "period"
    if any(word in path for word in ("percent", "limit", "cents", "count", "tokens", "mib")):
        return "threshold"
    if "inherit" in path or "exception" in path:
        return "exception"
    if any(word in path for word in ("valid", "date", "started", "ends")):
        return "validity"
    return "other"


def compare(before: dict[str, Any] | None, after: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the semantic differences between two parsed rule documents.

    A column permutation is not a change (headers are keyed by meaning); a
    header label change is.  Unrelated page copy never reaches the parsed
    document, so it cannot be reported here.
    """
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    old, new = _flatten(before), _flatten(after)
    changes: list[dict[str, Any]] = []
    for path in sorted(set(old) | set(new)):
        if old.get(path) != new.get(path):
            changes.append({"path": path, "kind": _kind(path), "before": old.get(path),
                            "after": new.get(path)})
    return changes


def fingerprint(rules: dict[str, Any] | None) -> str:
    """A short stable structural fingerprint; contains no page text."""
    if not isinstance(rules, dict):
        return ""
    blob = json.dumps(rules, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def change_event(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a controller-facing rule-change event, or None when unchanged."""
    changes = compare(before, after)
    if not changes or not isinstance(after, dict):
        return None
    return {"type": "public_rules_changed", "schema": SCHEMA, "compare_version": COMPARE_VERSION,
            "fingerprint_before": fingerprint(before), "fingerprint_after": fingerprint(after),
            "changes": changes}


__all__ = ["SCHEMA", "parse_rules", "parse_template", "compare", "fingerprint", "change_event"]
