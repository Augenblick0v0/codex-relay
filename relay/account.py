"""账户级并发策略（T03）。

本模块只做两层事情：

1. ``read_status``：仅在被调用时执行本机只读脚本
   ``/usr/local/sbin/pirten-browser-status``，把输出规范成白名单快照。
2. ``slots`` 及一组纯函数：按平台当前授权计算本机还能启动的并发数，
   并对五条评估、最近 20 条窗口、短会话豁免做纯预测。

它不包含调度数据库，不保存状态，也不做任何网络访问。平台快照里的
``limit`` 是唯一权威的并发上限；``evaluate`` 等预测函数的结果只用于
展示，绝不能被传给 ``slots`` 当作额度来放大授权。
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

STATUS_COMMAND = "/usr/local/sbin/pirten-browser-status"
# 脚本内部最多轮询约 28 秒，再留出虚拟显示与浏览器启动的时间。
STATUS_TIMEOUT = 60
DEFAULT_TTL = 120
SHANGHAI_TZ = timezone(timedelta(hours=8))

# 快照的完整字段白名单。read_status 只保留这里列出的字段。
SNAPSHOT_FIELDS: tuple[str, ...] = (
    "observed_at",
    "pass_rate",
    "passed",
    "judged",
    "failed",
    "in_progress",
    "limit",
    "max_limit",
    "next_review",
    "threshold_percent",
)

_INT_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "passed",
    "judged",
    "failed",
    "in_progress",
    "limit",
    "max_limit",
)

# 可选的版本/观测元数据。这些字段只在读取器明确给出时保留，不参与并发
# 授权；旧版读取器的快照（没有这些键）保持原样。
# T05 可消费的可选观测字段（非派工依据）：amount_cents（页面所示金额，分）、
# current_period_balance_cents（当期余额，分；无证据时为 null）、
# authorization_status（只有 active 可派工）、effective_tier（页面明确标注的
# 有效档位，例如 new；95% + 32 不推定 S）。并发只认 limit。
OPTIONAL_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "reader_version",
    "language",
    "layout",
    "field_count",
    "structure_fingerprint",
    "effective_tier",
    "authorization_status",
    "amount_cents",
    "current_period_balance_cents",
)

READER_VERSIONS = frozenset({"pirten-visible-v2"})
SNAPSHOT_LAYOUTS = frozenset({
    "zh-standard-v1",
    "zh-first-review-v1",
    "en-standard-v1",
    "en-first-review-v1",
})
SNAPSHOT_LANGUAGES = frozenset({"zh", "en"})
SNAPSHOT_TIERS = frozenset({"new", "S", "A", "B", "C"})
SNAPSHOT_AUTHORIZATION = frozenset({"active", "suspended", "expired", "unknown"})

SHORT_SESSION_MAX_TURNS = 15

# 只有这些失败原因可以进入短会话豁免候选；还有一个其他原因就不算候选。
SHORT_SESSION_FAILURE_REASONS = frozenset(
    {
        "insufficient_turns",
        "insufficient_tools",
        "missing_system_instruction",
    }
)

_REASON_ALIASES = {
    "轮数不足": "insufficient_turns",
    "助手轮数不足": "insufficient_turns",
    "turns": "insufficient_turns",
    "tool": "insufficient_tools",
    "tools": "insufficient_tools",
    "工具不足": "insufficient_tools",
    "工具调用不足": "insufficient_tools",
    "系统指令不足": "missing_system_instruction",
    "缺少系统指令": "missing_system_instruction",
    "system_instruction": "missing_system_instruction",
    "system_instructions": "missing_system_instruction",
}


# ---------------------------------------------------------------------------
# 时间与数值的小工具
# ---------------------------------------------------------------------------


def _parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO datetime; naive values are treated as Asia/Shanghai (+08)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed


def _as_nonneg_int(value: Any) -> int | None:
    """Return a non-negative int for plain JSON scalars, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


# ---------------------------------------------------------------------------
# 按需读取平台状态
# ---------------------------------------------------------------------------


def _status_error(code: str) -> dict[str, Any]:
    return {"ok": False, "error": code}


def normalize_snapshot(payload: object) -> dict | None:
    """按白名单把脚本 JSON 规范成快照 dict；任何字段无法确认时返回 None。

    仅保留 :data:`SNAPSHOT_FIELDS` 中的字段（未知字段直接丢弃）。这里不读
    时间：过期判断由 :func:`slots` 用调用方给的 ``now`` 和 ``ttl`` 做。
    ``next_review`` 与 ``threshold_percent`` 仅在都显式为 JSON null 时接受，
    表示平台明确维持当前档位。
    """
    if not isinstance(payload, Mapping):
        return None

    observed = payload.get("observed_at")
    if not isinstance(observed, str) or _parse_datetime(observed) is None:
        return None

    pass_rate = payload.get("pass_rate")
    if pass_rate is not None and not isinstance(pass_rate, str):
        return None

    snapshot: dict[str, Any] = {
        "observed_at": observed,
        "pass_rate": pass_rate,
    }

    for field in _INT_SNAPSHOT_FIELDS:
        value = _as_nonneg_int(payload.get(field))
        if value is None:
            return None
        snapshot[field] = value

    # 平台明确“维持当前档位”时，浏览器会把 next_review 与 threshold_percent
    # 同时输出为 JSON null。只接受这一对键同时显式为 null；缺任一键、只有
    # 一个 null 或其它非法值仍拒绝，两者的类型范围和计数校验保持不变。
    if "next_review" not in payload or "threshold_percent" not in payload:
        return None
    next_review = payload["next_review"]
    threshold = payload["threshold_percent"]
    if next_review is None or threshold is None:
        if next_review is not None or threshold is not None:
            return None
        snapshot["next_review"] = None
        snapshot["threshold_percent"] = None
    else:
        next_review_value = _as_nonneg_int(next_review)
        if next_review_value is None:
            return None
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            return None
        threshold_value = float(threshold)
        if not 0 <= threshold_value <= 100:
            return None
        snapshot["next_review"] = next_review_value
        snapshot["threshold_percent"] = threshold_value

    if snapshot["limit"] > snapshot["max_limit"]:
        return None
    if snapshot["passed"] + snapshot["failed"] > snapshot["judged"]:
        return None

    optional, optional_errors = _optional_snapshot_fields(payload)
    if optional_errors:
        return None
    snapshot.update(optional)
    return snapshot


def _optional_snapshot_fields(payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate optional reader metadata; return (values, field-level errors)."""
    values: dict[str, Any] = {}
    errors: list[str] = []

    def reject(name: str) -> None:
        errors.append(name)

    if "reader_version" in payload:
        value = payload["reader_version"]
        if isinstance(value, str) and value in READER_VERSIONS:
            values["reader_version"] = value
        else:
            reject("reader_version")
    if "language" in payload:
        value = payload["language"]
        if isinstance(value, str) and value in SNAPSHOT_LANGUAGES:
            values["language"] = value
        else:
            reject("language")
    if "layout" in payload:
        value = payload["layout"]
        if isinstance(value, str) and value in SNAPSHOT_LAYOUTS:
            values["layout"] = value
        else:
            reject("layout")
    if "field_count" in payload:
        value = _as_nonneg_int(payload["field_count"])
        if value is None or value > 100:
            reject("field_count")
        else:
            values["field_count"] = value
    if "structure_fingerprint" in payload:
        value = payload["structure_fingerprint"]
        if (not isinstance(value, str) or len(value) != 16
                or any(ch not in "0123456789abcdef" for ch in value)):
            reject("structure_fingerprint")
        else:
            values["structure_fingerprint"] = value
    if "effective_tier" in payload:
        value = payload["effective_tier"]
        if isinstance(value, str) and value in SNAPSHOT_TIERS:
            values["effective_tier"] = value
        else:
            reject("effective_tier")
    if "authorization_status" in payload:
        value = payload["authorization_status"]
        if isinstance(value, str) and value in SNAPSHOT_AUTHORIZATION:
            values["authorization_status"] = value
        else:
            reject("authorization_status")
    for name in ("amount_cents", "current_period_balance_cents"):
        if name in payload:
            value = payload[name]
            if value is None:
                values[name] = None
            else:
                parsed = _as_nonneg_int(value)
                if parsed is None:
                    reject(name)
                else:
                    values[name] = parsed
    for name in ('delivery_suspended','review_pending'):
        if name in payload:
            if type(payload[name]) is bool:
                values[name] = payload[name]
            else:
                reject(name)
    if 'inherited' in payload:
        if payload['inherited'] is True and values.get('effective_tier')=='new':
            values['inherited']=True
        else:
            reject('inherited')
    if 'window_passed' in payload or 'window_judged' in payload:
        wins, total = payload.get('window_passed'), payload.get('window_judged')
        if type(wins) is int and type(total) is int and 0<=wins<=total<=50:
            values.update(window_passed=wins,window_judged=total)
        else:
            reject('window_judged')
    if 'balance_basis' in payload or 'lifetime_cost_micros' in payload:
        cost=payload.get('lifetime_cost_micros')
        grant=values.get('amount_cents')
        if (payload.get('balance_basis')=='inherited_lifetime_bound' and values.get('inherited')
                and type(cost) is int and 0<=cost<=10**16 and type(grant) is int
                and values.get('current_period_balance_cents')==max(0, grant-(cost+9999)//10000)):
            values.update(balance_basis='inherited_lifetime_bound',lifetime_cost_micros=cost)
        else:
            reject('balance_basis')
    return values, errors


def validate_snapshot(payload: object) -> dict[str, Any]:
    """Return ``{ok, snapshot, errors}`` so callers can separate validation.

    The snapshot value keeps the same whitelist semantics as
    :func:`normalize_snapshot`. ``errors`` contains only field names, never
    values from the page. An unknown ``layout`` or reader version is an
    error: callers fall back to the visibility gate rather than trusting
    values parsed from an unfamiliar page.
    """
    snapshot = normalize_snapshot(payload)
    if snapshot is not None:
        return {"ok": True, "snapshot": snapshot, "errors": []}
    if not isinstance(payload, Mapping):
        return {"ok": False, "snapshot": None, "errors": ["shape"]}

    errors: list[str] = []
    if not isinstance(payload.get("observed_at"), str) or _parse_datetime(payload.get("observed_at")) is None:
        errors.append("observed_at")
    if payload.get("pass_rate") is not None and not isinstance(payload.get("pass_rate"), str):
        errors.append("pass_rate")
    for field in _INT_SNAPSHOT_FIELDS:
        if _as_nonneg_int(payload.get(field)) is None:
            errors.append(field)
    if "next_review" not in payload or "threshold_percent" not in payload:
        errors.extend(["next_review", "threshold_percent"])
    else:
        nr, th = payload["next_review"], payload["threshold_percent"]
        if (nr is None) != (th is None):
            errors.append("next_review")
            errors.append("threshold_percent")
        elif nr is not None:
            if _as_nonneg_int(nr) is None:
                errors.append("next_review")
            if isinstance(th, bool) or not isinstance(th, (int, float)) or not 0 <= float(th) <= 100:
                errors.append("threshold_percent")
    _, optional_errors = _optional_snapshot_fields(payload)
    errors.extend(optional_errors)
    if not errors:
        # 仅剩跨字段关系时再补一个稳定代码。
        errors.append("snapshot")
    # 去重并保持稳定顺序。
    seen: list[str] = []
    for name in errors:
        if name not in seen:
            seen.append(name)
    return {"ok": False, "snapshot": None, "errors": seen[:16]}


def read_status() -> dict:
    """按需读取一次平台账号状态快照。

    只有调用本函数才会执行 ``/usr/local/sbin/pirten-browser-status``：固定
    argv、不经 shell、``timeout=STATUS_TIMEOUT``。脚本成功时输出一行 JSON，
    失败时可能输出 ``NEEDS_INTERACTIVE_LOGIN`` 或 ``PAGE_NOT_VERIFIED``。
    成功时返回白名单账户统计和可选的 judgment_rows，后者独立校验，
    不进入账户快照或并发计算。失败时返回错误代码，不携带原始输出。
    """
    try:
        completed = subprocess.run(
            [STATUS_COMMAND],
            capture_output=True,
            text=True,
            timeout=STATUS_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _status_error("timeout")
    except OSError:
        return _status_error("unavailable")

    stdout = (completed.stdout or "").strip()
    first_token = stdout.split(None, 1)[0] if stdout else ""
    if first_token == "NEEDS_INTERACTIVE_LOGIN":
        return _status_error("needs_interactive_login")
    if first_token == "PAGE_NOT_VERIFIED":
        result = _status_error("page_not_verified")
        parts = stdout.split()
        if len(parts) > 1 and parts[1] in ("menu", "profile", "summary", "judgment", "layout"):
            result["stage"] = parts[1][:32]
        return result
    if completed.returncode != 0:
        return {
            "ok": False,
            "error": "exit_status",
            "exit_code": completed.returncode,
        }
    if not stdout:
        return _status_error("empty_output")

    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return _status_error("invalid_json")

    if isinstance(payload, dict) and payload.get('detail_only') is True:
        from . import judgment
        result = dict(ok=False, error='page_not_verified', stage='summary')
        observed = _parse_datetime(payload.get('observed_at'))
        if observed:
            rows = judgment.normalize(payload.get('judgment_rows'), observed.timestamp())
            if rows:
                result.update(detail_only=True, observed_at=observed.isoformat(), judgment_rows=rows)
        return result
    report = validate_snapshot(payload)
    if not report["ok"]:
        result = _status_error("invalid_snapshot")
        result["errors"] = report["errors"]
        result["stage"] = "summary"
        return result
    snapshot = report["snapshot"]

    if "judgment_rows" in payload:
        from . import judgment
        observed = _parse_datetime(snapshot["observed_at"]).timestamp()
        snapshot["judgment_rows"] = judgment.normalize(payload["judgment_rows"], observed)
        # 明细与账户快照是两条独立的域；明确告知调用方本次明细是否可用。
        snapshot["judgment_status"] = (
            "ok" if snapshot["judgment_rows"] is not None else "invalid"
        )
    return {"ok": True, **snapshot}


# ---------------------------------------------------------------------------
# 并发余量
# ---------------------------------------------------------------------------


def effective_limit(cfg, snapshot, now):
    """Return the current local cap, or None when automatic admission is unknown."""
    if not cfg.get('follow_platform'):
        return cfg.get('local_limit', 0)
    if not isinstance(snapshot, Mapping) or snapshot.get("ok") is False:
        return None
    # 只有页面明确「生效中」才允许自动派工；未知/暂停/过期都不放大授权。
    if snapshot.get("authorization_status") not in (None, "active"):
        return None
    limit = _as_nonneg_int(snapshot.get("limit"))
    age = snapshot_age_seconds(snapshot, now)
    if (limit is None or _as_nonneg_int(snapshot.get('in_progress')) is None
            or age is None or age > DEFAULT_TTL):
        return None
    return min(limit, 32)


def slots(
    snapshot: dict,
    local_limit: int,
    running: int,
    pending: int,
    now: datetime,
    ttl: int = DEFAULT_TTL,
) -> int:
    """返回现在还能新开的本地并发数（整数，最小为 0）。

    ``running`` 是本机已经在运行、且已经计入平台 ``in_progress`` 的数量；
    ``pending`` 是本机已预占但平台统计尚未反映的数量。所以：

    * 平台侧余量 = ``limit - max(in_progress, running)``（不再重复扣 running）；
    * 本地侧余量 = ``local_limit - running``；
    * 两者取最小，再扣一次 ``pending``，最后截到非负。

    快照过期（``now - observed_at > ttl``）、时间来自未来、字段缺失或非法
    均视为未知并返回 0。``slots`` 只读平台当前授权的 ``limit``；不使用
    ``max_limit``，也不调用任何升档预测来放大额度。
    """
    if not isinstance(snapshot, Mapping):
        return 0
    if snapshot.get("ok") is False:
        return 0
    if snapshot.get("authorization_status") not in (None, "active"):
        return 0

    limit = _as_nonneg_int(snapshot.get("limit"))
    in_progress = _as_nonneg_int(snapshot.get("in_progress"))
    observed = _parse_datetime(snapshot.get("observed_at"))
    if limit is None or in_progress is None or observed is None:
        return 0

    if not isinstance(now, datetime):
        return 0
    reference = now if now.tzinfo is not None else now.replace(tzinfo=SHANGHAI_TZ)

    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl < 0:
        return 0
    age = (reference - observed).total_seconds()
    if age < 0 or age > ttl:
        return 0

    for value in (local_limit, running, pending):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0

    # running 已在 in_progress 里；max() 只防快照不一致，绝不重复扣一次。
    platform_room = limit - max(in_progress, running)
    local_room = local_limit - running
    return max(0, min(platform_room, local_room) - pending)


# ---------------------------------------------------------------------------
# 五条评估梯度（仅供预测，平台授权才是准）
# ---------------------------------------------------------------------------


def parse_pass_rate(value: object) -> Decimal | None:
    """把 ``pass_rate`` 解析成 0~100 的 Decimal；'统计中' / null 返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            text = text[:-1].strip()
        parsed = _as_decimal(text)
    elif isinstance(value, (int, float, Decimal)):
        parsed = _as_decimal(value)
    else:
        return None
    if parsed is None or parsed < 0 or parsed > 100:
        return None
    return parsed


def evaluate(pass_rate: object, current_limit: int, max_limit: int = 32) -> dict:
    """预测“一次五条评估”按平台梯度会给出的并发档位。

    只看平台认定的通过率字符串和当前授权，不自行统计最后 5 条。返回的
    ``suggested_limit`` 只是 **展示用预测**（advisory），不能直接作为
    ``slots`` 的输入；真实授权仍必须以快照的 ``limit`` 为准。
    """
    if (
        isinstance(current_limit, bool)
        or not isinstance(current_limit, int)
        or current_limit < 0
        or isinstance(max_limit, bool)
        or not isinstance(max_limit, int)
        or max_limit < 0
    ):
        raise ValueError("current_limit and max_limit must be non-negative ints")

    rate = parse_pass_rate(pass_rate)
    if rate is None:
        return {
            "band": "unknown",
            "action": "hold",
            "current_limit": current_limit,
            "suggested_limit": current_limit,
            "max_limit": max_limit,
            "advisory": True,
        }

    if rate >= 95:
        band = "ge_95"
        candidate = 8 if current_limit < 8 else current_limit * 2
        candidate = min(candidate, 32)
    elif rate >= 90:
        band = "90_to_95"
        candidate = min(current_limit * 2, 16)
    elif rate >= 85:
        band = "85_to_90"
        candidate = min(current_limit * 2, 8)
    elif rate >= 80:
        band = "80_to_85"
        candidate = min(current_limit * 2, 4)
    elif rate >= 60:
        band = "60_to_80"
        candidate = min(current_limit, 2)
    else:
        band = "below_60"
        candidate = 1

    suggested = max(0, min(candidate, max_limit))
    if suggested > current_limit:
        action = "up"
    elif suggested < current_limit:
        action = "down"
    else:
        action = "hold"
    return {
        "band": band,
        "action": action,
        "current_limit": current_limit,
        "suggested_limit": suggested,
        "max_limit": max_limit,
        "advisory": True,
    }


def evaluation_boundary(judged: int) -> int | None:
    """累计已判条数对应的最近一个五条评估边界（5, 10, 15, ...）。"""
    if isinstance(judged, bool) or not isinstance(judged, int) or judged < 0:
        raise ValueError("judged must be a non-negative int")
    if judged < 5:
        return None
    return (judged // 5) * 5


def evaluation_due(judged: int, last_evaluated_judged: int = 0) -> int | None:
    """若有一个尚未处理的评估边界，返回该边界；否则返回 None（去重）。

    ``last_evaluated_judged`` 是已经应用过的最高评估边界。重复事件、重启或
    延迟判定重复调用时，只要边界不大于它就不会再次“升档”。
    """
    if (
        isinstance(last_evaluated_judged, bool)
        or not isinstance(last_evaluated_judged, int)
        or last_evaluated_judged < 0
    ):
        raise ValueError("last_evaluated_judged must be a non-negative int")
    boundary = evaluation_boundary(judged)
    if boundary is None or boundary <= last_evaluated_judged:
        return None
    return boundary


def evaluation_dedupe_key(account_id: str, boundary: int) -> str:
    """评估批次的稳定幂等键：同一账户同一评估边界只应生效一次。"""
    account = str(account_id).strip()
    if not account:
        raise ValueError("account_id must not be empty")
    return f"{account}:eval:{boundary}"


def evaluation_forecast(
    judged: int,
    last_evaluated_judged: int = 0,
    *,
    pass_rate: object = None,
    current_limit: int = 1,
    max_limit: int = 32,
) -> dict:
    """合并“是否到期 + 预测档位”的只读视图。

    ``due`` 为 False 时不预测任何变动；为 True 时附带 :func:`evaluate`
    的 advisory 结果和 ``evaluation_dedupe_key``。调用方仍须以平台真实
    快照的 ``limit`` 为准，不能把这个预测写回授权。
    """
    boundary = evaluation_due(judged, last_evaluated_judged)
    out: dict[str, Any] = {
        "due": boundary is not None,
        "boundary": boundary,
        "advisory": True,
    }
    if boundary is None:
        return out
    out.update(evaluate(pass_rate, current_limit, max_limit))
    out["dedupe_key"] = f"eval:{boundary}"
    return out


# ---------------------------------------------------------------------------
# 最近 20 条窗口（按录制时间）
# ---------------------------------------------------------------------------


def _record_time(record: Mapping[str, Any]) -> datetime:
    parsed = _parse_datetime(record.get("recorded_at"))
    if parsed is None:
        raise ValueError("record is missing a valid recorded_at")
    return parsed


def recent_window(
    records: Sequence[Mapping[str, Any]], size: int = 20
) -> list[Mapping[str, Any]]:
    """按 ``recorded_at`` 取最新 ``size`` 条（从新到旧）；入参乱序也可。"""
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ValueError("size must be a positive int")
    return sorted(records, key=_record_time, reverse=True)[:size]


def recent_window_pass_rate(records: Sequence[Mapping[str, Any]]) -> Decimal | None:
    """最近 20 条窗口的通过率（百分数 Decimal）；未满窗返回 None。

    每条记录至少带 ``recorded_at`` 和 ``passed``（bool）。满窗才检查。
    """
    window = recent_window(records, 20)
    if len(window) < 20:
        return None
    passed = sum(1 for record in window if record.get("passed") is True)
    return Decimal(passed) * Decimal(100) / Decimal(20)


def recent_window_cap(records: Sequence[Mapping[str, Any]]) -> int | None:
    """返回最近 20 条窗口触发的即时并发封顶（2/4），无限制或未满窗返回 None。

    低于 40% 封顶 2；达到 40% 且低于 60% 封顶 4；达到 60% 无此限制。
    """
    rate = recent_window_pass_rate(records)
    if rate is None:
        return None
    if rate < 40:
        return 2
    if rate < 60:
        return 4
    return None


def leak_cap(leak_events_7d: int, total_7d: int | None = None) -> int | None:
    """近 7 天泄露密钥的即时封顶。

    平台最新文字是“近 7 天泄露密钥（占比超过 5%）达到 10 次立即封顶 4”。
    分母口径未明确前，只有调用方明确给出 ``total_7d`` 时才校验占比；
    没有分母时按累计 10 次的旧文字保守处理。边界处是“超过 5%”，不是达到。
    """
    if isinstance(leak_events_7d, bool) or not isinstance(leak_events_7d, int) or leak_events_7d < 0:
        raise ValueError("leak_events_7d must be a non-negative int")
    if leak_events_7d < 10:
        return None
    if total_7d is not None:
        if isinstance(total_7d, bool) or not isinstance(total_7d, int) or total_7d <= 0:
            raise ValueError("total_7d must be a positive int or None")
        if leak_events_7d * 100 <= total_7d * 5:
            return None
    return 4


# ---------------------------------------------------------------------------
# 短会话豁免：候选判断与上限（候选不等于已获豁免）
# ---------------------------------------------------------------------------


def _canonical_reason(reason: object) -> str | None:
    if not isinstance(reason, str):
        return None
    text = reason.strip().lower().replace("-", "_").replace(" ", "_")
    if text in SHORT_SESSION_FAILURE_REASONS:
        return text
    return _REASON_ALIASES.get(reason.strip(), _REASON_ALIASES.get(text, text or None))


def is_short_session_candidate(
    assistant_turns: int,
    failed: bool,
    failure_reasons: Iterable[str],
) -> bool:
    """判断一条失败会话是否只是“短会话豁免”的候选（不是已获豁免）。

    条件：助手不足 15 轮、判定失败、且失败原因全部属于轮数不足/工具不足/
    系统指令不足。只要还有一个其他失败原因，就不纳入候选。
    """
    if isinstance(assistant_turns, bool) or not isinstance(assistant_turns, int):
        return False
    if assistant_turns < 0 or assistant_turns >= SHORT_SESSION_MAX_TURNS:
        return False
    if failed is not True:
        return False

    reasons = list(failure_reasons)
    if not reasons:
        return False
    for reason in reasons:
        canonical = _canonical_reason(reason)
        if canonical not in SHORT_SESSION_FAILURE_REASONS:
            return False
    return True


def exemption_count_cap(judged_count: int) -> int:
    """全局豁免条数上限：已判条数的 20%，向下取整。"""
    if isinstance(judged_count, bool) or not isinstance(judged_count, int) or judged_count < 0:
        raise ValueError("judged_count must be a non-negative int")
    return judged_count * 20 // 100


def exemption_spend_cap(total_spend: Decimal | int | float | str) -> Decimal:
    """全局豁免的金额上限：本人总花费的 20%（保留原始币种，不取整）。"""
    amount = _as_decimal(total_spend)
    if amount is None or amount < 0:
        raise ValueError("total_spend must be a non-negative number")
    return amount * Decimal("0.2")


def window_exemption_count_cap(window_size: int) -> int:
    """最近 20 条窗口单独的豁免条数上限（满窗时最多 4 条，不得复用全局名单）。"""
    if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 0:
        raise ValueError("window_size must be a non-negative int")
    if window_size < 20:
        return 0
    return window_size * 20 // 100


__all__ = [
    "STATUS_COMMAND",
    "STATUS_TIMEOUT",
    "DEFAULT_TTL",
    "SNAPSHOT_FIELDS",
    "SHORT_SESSION_MAX_TURNS",
    "SHORT_SESSION_FAILURE_REASONS",
    "normalize_snapshot",
    "read_status",
    "slots",
    "parse_pass_rate",
    "evaluate",
    "evaluation_boundary",
    "evaluation_due",
    "evaluation_dedupe_key",
    "evaluation_forecast",
    "recent_window",
    "recent_window_pass_rate",
    "recent_window_cap",
    "leak_cap",
    "is_short_session_candidate",
    "exemption_count_cap",
    "exemption_spend_cap",
    "window_exemption_count_cap",
    "T04_ACCOUNT_STATEMENT_SCHEMA",
    "account_stats_from_snapshot",
    "import_account_stats_file",
    "snapshot_age_seconds",
    "account_quota_view",
    "upgrade_gap",
]


# ---------------------------------------------------------------------------
# T04：账户统计的手动导入适配（只做统计，不增加授权；旧接口原样保留）
# ---------------------------------------------------------------------------

T04_ACCOUNT_STATEMENT_SCHEMA = "relay-account-statement-v1"
_T04_STATEMENT_FIELDS = (
    "observed_at",
    "passed",
    "judged",
    "failed",
    "in_progress",
    "next_review",
    "threshold_percent",
)


def account_stats_from_snapshot(snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """把一次 :func:`read_status` 的白名单快照转成「手动账户统计」载荷。

    只复制白名单里的统计字段，不包含任何凭据、Cookie 或页面原文。返回值
    可以直接传给 :func:`relay.quota.import_account_statement`；它只是统计
    快照，不带 ``authorized_limit``，也不能改变授权。
    """
    if not isinstance(snapshot, Mapping):
        return None
    if snapshot.get("ok") is False:
        return None
    payload: dict[str, Any] = {"source": "account.read_status"}
    for field in _T04_STATEMENT_FIELDS:
        if field in snapshot and snapshot[field] is not None:
            payload[field] = snapshot[field]
    if "observed_at" not in payload:
        return None
    return payload


def import_account_stats_file(
    path: str, *, authorized_limit: int | None = None
):
    """从本机 JSON 文件读取一份手动账户统计并走 :mod:`relay.quota` 的校验。

    * 只读本地文件，不联网、不执行脚本、不读取浏览器状态；
    * 文件必须 ≤ 2 MiB、UTF-8 JSON；遇到凭据字段直接拒绝；
    * 返回 ``relay.quota.import_account_statement`` 的结果，恒有
      ``statistics_only=True, grants_authorization=False, limit_change=0``。

    出错时也返回同形状的 dict（``ok=False``，``errors=[...]``），不抛出
    文件内容。路径由调用方提供，本函数不拼存储目录。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read(2 * 1024 * 1024 + 1)
    except OSError:
        return {
            "ok": False,
            "errors": ["unreadable_file"],
            "statistics_only": True,
            "grants_authorization": False,
            "authorization_changed": False,
            "authorized_limit": authorized_limit,
            "limit_change": 0,
            "statement": None,
        }
    if len(raw) > 2 * 1024 * 1024:
        return {
            "ok": False,
            "errors": ["file_too_large"],
            "statistics_only": True,
            "grants_authorization": False,
            "authorization_changed": False,
            "authorized_limit": authorized_limit,
            "limit_change": 0,
            "statement": None,
        }
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "errors": ["invalid_json"],
            "statistics_only": True,
            "grants_authorization": False,
            "authorization_changed": False,
            "authorized_limit": authorized_limit,
            "limit_change": 0,
            "statement": None,
        }
    from . import quota

    return quota.import_account_statement(payload, authorized_limit=authorized_limit)


def snapshot_age_seconds(snapshot: Mapping[str, Any] | None, now: datetime | None = None) -> float | None:
    """快照年龄（秒）。时间来自未来或无法解析时返回 None。"""
    if not isinstance(snapshot, Mapping):
        return None
    observed = _parse_datetime(snapshot.get("observed_at"))
    if observed is None:
        return None
    if now is None:
        now = datetime.now(SHANGHAI_TZ)
    reference = now if now.tzinfo is not None else now.replace(tzinfo=SHANGHAI_TZ)
    age = (reference - observed).total_seconds()
    return age if age >= 0 else None


def account_quota_view(
    snapshot: Mapping[str, Any] | None = None,
    statement: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """T04 账户页的只读合并视图：平台快照为准，手动统计只做补充。

    ``snapshot`` 是 :func:`read_status` 的返回值；``statement`` 是
    :func:`relay.quota.import_account_statement` 返回的 ``statement``。
    合并只展示统计，不做任何授权变更：``authorized_limit`` 永远来自平台
    快照的 ``limit``，缺失就是 ``None``（未知），不会用预测抬高。
    """
    from . import quota

    snap = snapshot if isinstance(snapshot, Mapping) else None
    stmt = statement if isinstance(statement, Mapping) else None

    authorized_limit = None
    if snap is not None:
        authorized_limit = _as_nonneg_int(snap.get("limit"))
    if authorized_limit is None and stmt is not None:
        # 手动统计不是授权，不能填补 limit；这里保持 None。
        authorized_limit = None

    judged = None
    passed = None
    if snap is not None:
        judged = _as_nonneg_int(snap.get("judged"))
        passed = _as_nonneg_int(snap.get("passed"))
    if judged is None and stmt is not None:
        counts = stmt.get("counts") if isinstance(stmt.get("counts"), Mapping) else {}
        judged = _as_nonneg_int(counts.get("judged"))
        passed = _as_nonneg_int(counts.get("passed"))

    out: dict[str, Any] = {
        "schema": "relay-account-quota-view-v1",
        "advisory": True,
        "grants_authorization": False,
        "statistics_only": True,
        "authorized_limit": authorized_limit,
        "authorized_limit_source": "snapshot" if authorized_limit is not None else None,
        "judged": judged,
        "passed": passed,
        "trial": None,
        "first_eval": None,
        "t1": None,
    }

    if passed is not None:
        out["trial"] = quota.trial_tier(passed)
    if judged is not None and passed is not None and passed <= judged:
        out["first_eval"] = quota.first_eval_gate(passed, judged)
        out["t1"] = quota.t1_gate(passed, judged)

    age = snapshot_age_seconds(snap, now) if snap is not None else None
    pause = quota.pause_status(
        judged=judged,
        passed=passed,
        platform_paused=None,
        authorization_known=snap is not None and authorized_limit is not None,
        snapshot_age_seconds=age,
    )
    out["pause"] = pause
    out["snapshot_age_seconds"] = age
    out["statement_observed_at"] = stmt.get("observed_at") if stmt is not None else None
    return out


def upgrade_gap(
    snapshot: Mapping[str, Any] | None = None,
    statement: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """升档差距：离下一个 5 判评估边界还有几条、当前五档差多少。"""
    from . import quota

    snap = snapshot if isinstance(snapshot, Mapping) else None
    stmt = statement if isinstance(statement, Mapping) else None
    judged = None
    passed = None
    if snap is not None:
        judged = _as_nonneg_int(snap.get("judged"))
        passed = _as_nonneg_int(snap.get("passed"))
    if judged is None and stmt is not None and isinstance(stmt.get("counts"), Mapping):
        judged = _as_nonneg_int(stmt["counts"].get("judged"))
        passed = _as_nonneg_int(stmt["counts"].get("passed"))

    out: dict[str, Any] = {
        "advisory": True,
        "grants_authorization": False,
        "judged": judged,
        "passed": passed,
        "next_evaluation_boundary": None,
        "judged_until_next_evaluation": None,
    }
    if judged is not None:
        boundary = (judged // 5 + 1) * 5
        out["next_evaluation_boundary"] = boundary
        out["judged_until_next_evaluation"] = boundary - judged
    if passed is not None:
        tier = quota.trial_tier(passed)
        out["trial_tier"] = tier
        out["trial_gap_micros"] = tier.get("gap_micros")
        out["trial_gap_usd"] = tier.get("gap_usd")
    return out
