"""版本化额度试算与账户对账（Relay T04，2026-12-26 方案第 02、03 节）。

本模块是纯标准库、纯函数的「试算」层：

* 不读网络、不执行平台脚本、不读取任何凭据或浏览器状态；
* 不写数据库，不改变平台或本机授权；
* 所有结果都带 ``advisory=True``、``grants_authorization=False``，
  只能用于页面展示与决策参考。实际并发仍以 ``account.slots`` 读取的
  ``limit`` 快照为唯一权威，任何推算不得抬高实际授权。

规则有日期、出处和生效状态（见 :data:`RULE_VERSIONS`）。新证据晚于
旧证据时只作为「提示」展示（``advisory=True, confirmed=False``），
不用于提高授权；旧版本的函数与阈值继续保留，供历史回放与对照。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

USD_MICROS = 1_000_000
SHANGHAI_TZ = timezone(timedelta(hours=8))

# §02 用户指定的新人毛耗档：累计已判 0–9，按合格条数 0/1/2/3/4–9。
TRIAL_TIERS: tuple[tuple[int, int], ...] = (
    (0, 25 * USD_MICROS),
    (1, 45 * USD_MICROS),
    (2, 70 * USD_MICROS),
    (3, 95 * USD_MICROS),
    (4, 120 * USD_MICROS),
)
TRIAL_RISK_CAP_MICROS = 25 * USD_MICROS

# §02 全天候不限日额条件：产出效率 ≥0.45 Mtok/USD。
EFFICIENCY_THRESHOLD_MTOK_PER_USD = Decimal("0.45")

# 规则版本表：key 是稳定的规则 id；日期/出处/状态供页面并排展示。
# status: effective（用户指定、当前生效）/ hint（晚期材料，仅提示）/
#         legacy（早期材料，保留旧版回放）
RULE_VERSIONS: dict[str, dict[str, Any]] = {
    "trial_tier@2026-12-26": {
        "date": "2026-12-26",
        "source": "用户指定阶梯（与 #10748 一致）",
        "status": "effective",
        "confirmed": True,
        "note": "合格 0/1/2/3/4–9 → 毛耗档 $25/$45/$70/$95/$120；每笔风险帽 $25；"
                "另受全站新人 3 小时 6% 防刷池影响，池余量未知。",
    },
    "first_eval@2026-12-26": {
        "date": "2026-12-26",
        "source": "#10748",
        "status": "effective",
        "confirmed": True,
        "note": "首次满 5 判且通过率 ≥85% → 预计 4 并发；4/5=80% 不达标，5/5 才达标；"
                "豁免后的判定看平台。",
    },
    "t1_gate@2026-12-26": {
        "date": "2026-12-26",
        "source": "#10748",
        "status": "effective",
        "confirmed": True,
        "note": "满 10 判、≥85%、原始至少 9 条合格 → T1；高质量档 C8 参考 $3,200/天；"
                "并发随判卷 8→16→32，不外推。",
    },
    "unlimited_gate@2026-12-26": {
        "date": "2026-12-26",
        "source": "用户指定阶梯（#10748）",
        "status": "effective",
        "confirmed": True,
        "note": "满 30 判及以后：并发上限 ≥32、累计通过率 ≥95%、最近 20 条 ≥19、"
                "效率 ≥0.45 Mtok/$、硬违规 0、无低缓存亏损。",
    },
    "window_cap@early": {
        "date": "2026-12-26",
        "source": "早期材料（#10748 前）",
        "status": "legacy",
        "confirmed": False,
        "note": "最近 20 条低于 60% 封顶 4；旧函数 account.recent_window_cap 保留此口径。",
    },
    "window_cap@late": {
        "date": "2026-12-26",
        "source": "#11865 / #12020",
        "status": "hint",
        "confirmed": False,
        "note": "晚期证据：低于 65% 封顶 4，低于 40% 封顶 2；先满 20 再算，叠加时从严。"
                "未证实，只作提示。",
    },
    "short_session@early": {
        "date": "2026-12-26",
        "source": "#895 / 现有 account.py",
        "status": "legacy",
        "confirmed": False,
        "note": "20% 金额及 20% 条数；旧函数保留。",
    },
    "short_session@late": {
        "date": "2026-12-26",
        "source": "#11865 / #12020",
        "status": "hint",
        "confirmed": False,
        "note": "5% 金额及 5% 条数；仅限不足 15 轮且失败原因完全符合的候选；"
                "取整/扣减顺序不清时只列候选。",
    },
    "leak_cap@late": {
        "date": "2026-12-26",
        "source": "#11865 / #12020",
        "status": "hint",
        "confirmed": False,
        "note": "近 7 天 ≥10 次且占比严格超过 5% 封顶 4；分母未知标待核。",
    },
    "pause@late": {
        "date": "2026-12-26",
        "source": "#11943",
        "status": "hint",
        "confirmed": False,
        "note": "已判 ≥10 且低于 30%，或 ≥25 且低于 50% 可触发暂停；暂停范围是自动外发。",
    },
}

# 缺失值的中文解释。页面可以直接按 key 显示，避免自己造原因。
MISSING_VALUE_EXPLANATIONS: dict[str, str] = {
    "efficiency": "缺平台认可的产出 Token、费用为 0 或平台指标缺失 → 未知。",
    "recent_20": "最近 20 条窗口未满，或没有可信的逐条判定 → 未知。",
    "current_limit": "缺平台当前授权并发上限 → 未知。",
    "hard_violations": "缺平台硬违规记录 → 未知；本地没有拦截记录不能替代。",
    "low_cache_loss": "缺低缓存亏损数据 → 未知；缓存命中率高不能替代。",
    "daily_limit": "缺可靠的当日额度上限 → 未知。",
    "price": "缺价表或必要费率 → 费用未知，不编造美元。",
    "cache_breakdown": "缺可信且有明细的缓存输入 → 缓存率未知。",
    "judged": "缺累计已判条数 → 阶段未知。",
    "qualified": "缺合格条数 → 新人毛耗档未知。",
    "gross": "缺已确认累计实耗 G → 对账未完成。",
    "released": "缺已释放金额 R → 对账未完成。",
    "held": "缺有效预占 H → 对账未完成。",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _as_nonneg_int(value: Any) -> int | None:
    """Accept a JSON-like non-negative integer, else None."""
    if isinstance(value, bool) or value is None:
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


def _as_dt(value: Any) -> datetime | None:
    """Parse ISO date/datetime; naive values are Asia/Shanghai (+08:00)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day, tzinfo=SHANGHAI_TZ)
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            try:
                d = date.fromisoformat(value.strip())
            except ValueError:
                return None
            parsed = datetime(d.year, d.month, d.day, tzinfo=SHANGHAI_TZ)
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed


def beijing_date(value: Any = None) -> str:
    """Return a ``YYYY-MM-DD`` Beijing date for now or for an ISO value."""
    if value is None:
        return datetime.now(SHANGHAI_TZ).date().isoformat()
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            parsed = _as_dt(text)
            if parsed is None:
                raise ValueError("invalid day")
            return parsed.astimezone(SHANGHAI_TZ).date().isoformat()
    if isinstance(value, (datetime, date)):
        parsed = _as_dt(value)
        assert parsed is not None
        return parsed.astimezone(SHANGHAI_TZ).date().isoformat()
    raise ValueError("invalid day")


def usd_text(micros: int | None) -> str | None:
    """Format integer USD micros as a display string (two decimals)."""
    if micros is None:
        return None
    return f"{Decimal(int(micros)) / USD_MICROS:.2f}"


def rule_info(rule_id: str) -> dict[str, Any]:
    """Return a copy of one rule version row (unknown ids simply lack a row)."""
    entry = RULE_VERSIONS.get(rule_id)
    return dict(entry) if entry is not None else {}


# ---------------------------------------------------------------------------
# §02 新人毛耗档与试用额度试算
# ---------------------------------------------------------------------------


def trial_limit_micros(qualified: int) -> int:
    """Return the trial spend tier L (USD micros) for a qualified count."""
    if isinstance(qualified, bool) or not isinstance(qualified, int) or qualified < 0:
        raise ValueError("qualified must be a non-negative int")
    for minimum, limit in TRIAL_TIERS:
        if qualified >= minimum:
            chosen = limit
    return chosen  # type: ignore[used-before-assignment]  # every non-negative input matches 0


def trial_tier(qualified: int) -> dict[str, Any]:
    """Show the trial tier for a qualified count (only the table, no claim)."""
    limit = trial_limit_micros(qualified)
    index = min(qualified, 4)
    out: dict[str, Any] = {
        "rule": "trial_tier@2026-12-26",
        "qualified": qualified,
        "tier_index": index,
        "limit_micros": limit,
        "limit_usd": usd_text(limit),
        "per_request_risk_cap_micros": TRIAL_RISK_CAP_MICROS,
        "per_request_risk_cap_usd": usd_text(TRIAL_RISK_CAP_MICROS),
        "advisory": True,
        "grants_authorization": False,
    }
    if index < 4:
        next_limit = TRIAL_TIERS[index + 1][1]
        out["next_qualified"] = index + 1
        out["next_limit_micros"] = next_limit
        out["next_limit_usd"] = usd_text(next_limit)
        out["qualified_needed"] = index + 1 - qualified
        out["gap_micros"] = next_limit - limit
        out["gap_usd"] = usd_text(next_limit - limit)
    else:
        out["next_qualified"] = None
        out["next_limit_micros"] = None
        out["qualified_needed"] = None
        out["gap_micros"] = None
    return out


def trial_quote(
    *,
    qualified: int | None,
    gross_micros: int | None,
    released_micros: int | None = 0,
    held_micros: int | None = 0,
    judged: int | None = None,
    currency_matches: bool = True,
    cycle_matches: bool = True,
    reservation_dedupe_ok: bool = True,
    held_overlaps_gross: bool = False,
) -> dict[str, Any]:
    """Compute the trial-credit arithmetic from §03.

    ``G`` = 已确认累计实耗 ``gross_micros``；``R`` = 已由合格会话确认释放
    ``released_micros``；``H`` = 尚未转实耗且仍有效的预占 ``held_micros``；
    ``L`` = 当前合格数对应毛耗档。净占用 = G − R + H；估计可用 =
    max(0, L − 净占用)；单笔参考空间 = min(25, 估计可用)。

    This is the pure "试算" only.  The result carries
    ``grants_authorization=False`` and must not be used to raise any
    actual limit.  Structural failures (release > gross, currency/cycle
    mismatch, failed reservation dedupe, missing key data) surface as
    ``status='reconciliation_incomplete'`` instead of a number.
    """
    reasons: list[str] = []

    q = _as_nonneg_int(qualified)
    if qualified is None:
        reasons.append("missing_qualified")
    elif q is None:
        reasons.append("invalid_qualified")

    g = _as_nonneg_int(gross_micros)
    if gross_micros is None:
        reasons.append("missing_gross")
    elif g is None:
        reasons.append("invalid_gross")

    r = _as_nonneg_int(released_micros)
    if released_micros is None:
        reasons.append("missing_released")
    elif r is None:
        reasons.append("invalid_released")

    h = _as_nonneg_int(held_micros)
    if held_micros is None:
        reasons.append("missing_held")
    elif h is None:
        reasons.append("invalid_held")

    j = None
    if judged is not None:
        j = _as_nonneg_int(judged)
        if j is None:
            reasons.append("invalid_judged")

    if q is not None and j is not None and q > j:
        reasons.append("qualified_exceeds_judged")
    if g is not None and r is not None and r > g:
        reasons.append("released_exceeds_gross")
    if not currency_matches:
        reasons.append("currency_mismatch")
    if not cycle_matches:
        reasons.append("cycle_mismatch")
    if not reservation_dedupe_ok:
        reasons.append("reservation_dedupe_failed")
    if held_overlaps_gross:
        reasons.append("held_overlaps_gross")

    tier_limit = trial_limit_micros(q) if q is not None else None
    out: dict[str, Any] = {
        "rule": "trial_quote@2026-12-26",
        "advisory": True,
        "grants_authorization": False,
        "status": "reconciliation_incomplete" if reasons else "ok",
        "reasons": reasons,
        "qualified": q,
        "judged": j,
        "tier_limit_micros": tier_limit,
        "tier_limit_usd": usd_text(tier_limit),
        "gross_micros": g,
        "released_micros": r,
        "held_micros": h,
        "per_request_risk_cap_micros": TRIAL_RISK_CAP_MICROS,
        "per_request_risk_cap_usd": usd_text(TRIAL_RISK_CAP_MICROS),
        "gross_history_kept": True,
    }

    if reasons:
        out.update(
            {
                "net_occupancy_micros": None,
                "available_micros": None,
                "available_usd": None,
                "per_request_reference_micros": None,
                "per_request_reference_usd": None,
                "overage_micros": None,
            }
        )
        return out

    assert q is not None and g is not None and r is not None and h is not None
    assert tier_limit is not None
    net = g - r + h
    available = max(0, tier_limit - net)
    per_request = min(TRIAL_RISK_CAP_MICROS, available)
    out.update(
        {
            "net_occupancy_micros": net,
            "net_occupancy_usd": usd_text(net),
            "available_micros": available,
            "available_usd": usd_text(available),
            "per_request_reference_micros": per_request,
            "per_request_reference_usd": usd_text(per_request),
            "overage_micros": max(0, net - tier_limit),
            "overage_usd": usd_text(max(0, net - tier_limit)),
        }
    )
    return out


# ---------------------------------------------------------------------------
# 判卷版本：唯一来源 ID + 版本去重，旧事件晚到不覆盖新判定
# ---------------------------------------------------------------------------


def latest_effective(
    events: Sequence[Mapping[str, Any]],
    *,
    source_key: str = "source_id",
    version_key: str = "version",
) -> list[dict[str, Any]]:
    """Return the highest-version record per source, order by first appearance.

    Duplicate samples of the same source+version are collapsed to one.  A
    late-arriving older version never overrides a newer decision because
    comparison is by version number, not by arrival order.
    """
    order: list[str] = []
    best: dict[str, tuple[int, int, Mapping[str, Any]]] = {}
    for index, event in enumerate(events or ()):
        if not isinstance(event, Mapping):
            continue
        source = event.get(source_key)
        if not isinstance(source, str) or not source:
            continue
        version = _as_nonneg_int(event.get(version_key, 1))
        if version is None or version < 1:
            continue
        if source not in best:
            order.append(source)
            best[source] = (version, index, event)
        elif version > best[source][0]:
            best[source] = (version, index, event)
    return [dict(best[source][2]) for source in order]


def judgment_summary(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarise the current effective judgement set (by source + version)."""
    raw = list(events or ())
    latest = latest_effective(raw)
    active = [
        item
        for item in latest
        if str(item.get("state", "active")).lower() not in ("withdrawn", "void", "inactive")
    ]
    judged = 0
    passed = 0
    failed = 0
    released = 0
    for item in active:
        value = item.get("passed")
        if value is None:
            continue
        judged += 1
        if value is True or value == 1:
            passed += 1
            released += _as_nonneg_int(item.get("released_micros", 0)) or 0
        elif value is False or value == 0:
            failed += 1
    return {
        "judged": judged,
        "passed": passed,
        "failed": failed,
        "qualified": passed,
        "released_micros": released,
        "released_usd": usd_text(released),
        "withdrawn": sum(
            1
            for item in latest
            if str(item.get("state", "active")).lower() in ("withdrawn", "void", "inactive")
        ),
        "duplicates_ignored": max(0, len(raw) - len(latest)),
        "latest": latest,
        "advisory": True,
        "grants_authorization": False,
    }


# ---------------------------------------------------------------------------
# §02 阶段门槛：首次 5 判 / T1 10 判 / 全天候 30 判
# ---------------------------------------------------------------------------


def _condition(key: str, label: str, status: str, detail: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "status": status, "detail": detail}


def _overall(conditions: Sequence[Mapping[str, Any]]) -> str:
    statuses = [str(c.get("status")) for c in conditions]
    if any(status == "fail" for status in statuses):
        return "fail"
    if statuses and all(status == "pass" for status in statuses):
        return "pass"
    return "unknown"


def _missing_conditions(conditions: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "key": str(item.get("key", "")),
            "label": str(item.get("label", "")),
            "explanation": MISSING_VALUE_EXPLANATIONS.get(
                str(item.get("key", "")), "缺少数据，状态未知。"
            ),
        }
        for item in conditions
        if item.get("status") == "unknown"
    ]


def first_eval_gate(passed: int, judged: int) -> dict[str, Any]:
    """「首次满 5 判 + 通过率 ≥85% → 预计 4 并发」only as a hint."""
    p = _as_nonneg_int(passed)
    j = _as_nonneg_int(judged)
    if p is None or j is None or p > j:
        raise ValueError("passed/judged must be non-negative ints with passed <= judged")
    base: dict[str, Any] = {
        "stage": "first_eval",
        "rule": "first_eval@2026-12-26",
        "advisory": True,
        "grants_authorization": False,
    }
    if j < 5:
        base.update(
            {
                "due": False,
                "status": "not_due",
                "passed": p,
                "judged": j,
                "conditions": [],
                "projected_limit": None,
                "note": "尚未满 5 判，不推算。",
            }
        )
        return base
    rate = Decimal(p) * 100 / Decimal(j)
    cond = _condition(
        "pass_rate_85",
        "通过率 ≥85%",
        "pass" if rate >= 85 else "fail",
        f"{rate.quantize(Decimal('0.01'))}% ({p}/{j})",
    )
    base.update(
        {
            "due": True,
            "status": cond["status"],
            "passed": p,
            "judged": j,
            "pass_rate_percent": str(rate.quantize(Decimal("0.01"))),
            "conditions": [cond],
            "projected_limit": 4 if cond["status"] == "pass" else None,
            "note": "4/5=80% 不达标，5/5 才达到此情景门槛；豁免后的判定看平台。",
        }
    )
    return base


def t1_gate(passed: int, judged: int) -> dict[str, Any]:
    """「满 10 判 + 通过率 ≥85% + 原始至少 9 条合格 → T1」."""
    p = _as_nonneg_int(passed)
    j = _as_nonneg_int(judged)
    if p is None or j is None or p > j:
        raise ValueError("passed/judged must be non-negative ints with passed <= judged")
    base: dict[str, Any] = {
        "stage": "t1",
        "rule": "t1_gate@2026-12-26",
        "advisory": True,
        "grants_authorization": False,
    }
    if j < 10:
        base.update(
            {
                "due": False,
                "status": "not_due",
                "passed": p,
                "judged": j,
                "conditions": [],
                "projected_stage": None,
            }
        )
        return base
    rate = Decimal(p) * 100 / Decimal(j)
    rate_status = "pass" if rate >= 85 else "fail"
    raw_status = "pass" if p >= 9 else "fail"
    conditions = [
        _condition(
            "pass_rate_85",
            "通过率 ≥85%",
            rate_status,
            f"{rate.quantize(Decimal('0.01'))}% ({p}/{j})",
        ),
        _condition("raw_count_9", "10 判原始数量至少 9 条合格", raw_status, f"已合格 {p} 条"),
    ]
    status = _overall(conditions)
    base.update(
        {
            "due": True,
            "status": status,
            "passed": p,
            "judged": j,
            "conditions": conditions,
            "projected_stage": "T1" if status == "pass" else None,
            "reference_daily_usd": "3200" if status == "pass" else None,
            "note": "高质量档 C8 参考 $3,200/天，不乘红灯折扣；并发可能 8→16→32，"
                    "未到 85%、恢复期、非 C8 的金额及何时翻倍均不外推。",
        }
    )
    return base


def efficiency_value(output_tokens: int | None, cost_micros: int | None) -> Decimal | None:
    """Return 平台认可产出 Token 的 Mtok/USD 值；费用为 0 或缺失 → None.

    0.45 Mtok/$ = 每美元 45 万个平台认可产出 Token（= output_tokens /
    cost_micros，单位换算后相同）。费用为 0、缺少用量或平台指标缺失时
    无法确认，返回 None（页面显示未知，不编造）。
    """
    tokens = _as_nonneg_int(output_tokens)
    cost = _as_nonneg_int(cost_micros)
    if tokens is None or cost is None or cost == 0:
        return None
    return Decimal(tokens) / Decimal(cost)


def efficiency_gate(value: Any) -> dict[str, Any]:
    """Return the condition record for 「产出效率 ≥0.45 Mtok/$」."""
    if value is None:
        return {
            "key": "efficiency",
            "label": "产出效率 ≥0.45 Mtok/$",
            "status": "unknown",
            "detail": "平台指标缺失或费用为 0",
            "value": None,
            "threshold": str(EFFICIENCY_THRESHOLD_MTOK_PER_USD),
        }
    parsed = _as_decimal(value)
    if parsed is None:
        return {
            "key": "efficiency",
            "label": "产出效率 ≥0.45 Mtok/$",
            "status": "unknown",
            "detail": "无法解析",
            "value": None,
            "threshold": str(EFFICIENCY_THRESHOLD_MTOK_PER_USD),
        }
    status = "pass" if parsed >= EFFICIENCY_THRESHOLD_MTOK_PER_USD else "fail"
    gap = max(Decimal(0), EFFICIENCY_THRESHOLD_MTOK_PER_USD - parsed)
    return {
        "key": "efficiency",
        "label": "产出效率 ≥0.45 Mtok/$",
        "status": status,
        "detail": f"实测 {parsed} Mtok/$；门槛 0.45",
        "value": str(parsed),
        "threshold": str(EFFICIENCY_THRESHOLD_MTOK_PER_USD),
        "gap": str(gap),
    }


def _recent_passed_from_records(records: Sequence[Mapping[str, Any]] | None) -> int | None:
    """Count passed in the latest-20 window, if the window is full."""
    if not records:
        return None
    rows = list(records)
    try:
        from . import account as _account

        window = _account.recent_window(rows, 20)
    except Exception:
        window = rows[-20:] if len(rows) >= 20 else rows
    if len(window) < 20:
        return None
    return sum(1 for row in window if row.get("passed") is True)


def unlimited_gate(
    *,
    judged: int | None,
    passed: int | None,
    current_limit: int | None = None,
    recent_passed: int | None = None,
    recent_window_records: Sequence[Mapping[str, Any]] | None = None,
    efficiency: Any = None,
    hard_violations: int | None = None,
    low_cache_loss: bool | None = None,
    cache_hit_rate: Any = None,
) -> dict[str, Any]:
    """Evaluate the six conditions for 「全天候不限日额」 plus the 30 判门槛.

    Every condition is one of ``pass`` / ``fail`` / ``unknown`` and each
    unknown is accompanied by a missing-value explanation.  ``cache_hit_rate``
    is accepted only to document that it cannot substitute for
    ``low_cache_loss``; it is never used to decide the condition.
    """
    j = _as_nonneg_int(judged) if judged is not None else None
    p = _as_nonneg_int(passed) if passed is not None else None
    if recent_passed is None:
        recent_passed = _recent_passed_from_records(recent_window_records)

    conditions: list[dict[str, Any]] = []

    if j is None:
        conditions.append(_condition("judged", "累计已判 ≥30", "unknown", "缺累计已判条数"))
    else:
        conditions.append(
            _condition("judged", "累计已判 ≥30", "pass" if j >= 30 else "fail", f"{j} 判")
        )

    if j is None or p is None or j == 0:
        conditions.append(_condition("pass_rate_95", "累计通过率 ≥95%", "unknown", "缺已判或合格数"))
    else:
        rate = Decimal(p) * 100 / Decimal(j)
        conditions.append(
            _condition(
                "pass_rate_95",
                "累计通过率 ≥95%",
                "pass" if rate >= 95 else "fail",
                f"{rate.quantize(Decimal('0.01'))}% ({p}/{j})",
            )
        )

    if p is None:
        conditions.append(_condition("raw_30_29", "原始 30 判至少 29 条合格", "unknown", "缺合格数"))
    else:
        conditions.append(
            _condition(
                "raw_30_29",
                "原始 30 判至少 29 条合格",
                "pass" if p >= 29 else "fail",
                f"已合格 {p} 条",
            )
        )

    if current_limit is None:
        conditions.append(_condition("concurrency_32", "平台并发上限 ≥32", "unknown", "缺平台授权上限"))
    else:
        limit = _as_nonneg_int(current_limit)
        conditions.append(
            _condition(
                "concurrency_32",
                "平台并发上限 ≥32",
                "pass" if limit is not None and limit >= 32 else "fail",
                f"当前 {current_limit}",
            )
        )

    if recent_passed is None:
        conditions.append(
            _condition("recent_20_19", "最近 20 条合格 ≥19", "unknown", "窗口未满或无可信记录")
        )
    else:
        conditions.append(
            _condition(
                "recent_20_19",
                "最近 20 条合格 ≥19",
                "pass" if recent_passed >= 19 else "fail",
                f"最近 20 条合格 {recent_passed} 条",
            )
        )

    efficiency_cond = efficiency_gate(efficiency)
    conditions.append(efficiency_cond)

    if hard_violations is None:
        conditions.append(
            _condition("hard_violations", "硬违规为 0", "unknown", "缺平台硬违规记录")
        )
    else:
        hv = _as_nonneg_int(hard_violations)
        conditions.append(
            _condition(
                "hard_violations",
                "硬违规为 0",
                "pass" if hv == 0 else "fail",
                f"硬违规 {hard_violations}",
            )
        )

    if low_cache_loss is None:
        conditions.append(
            _condition("low_cache_loss", "无低缓存亏损", "unknown", "缺低缓存亏损数据")
        )
    elif low_cache_loss is True:
        conditions.append(_condition("low_cache_loss", "无低缓存亏损", "fail", "存在低缓存亏损"))
    else:
        conditions.append(_condition("low_cache_loss", "无低缓存亏损", "pass", "无低缓存亏损"))

    status = _overall(conditions)
    return {
        "stage": "unlimited",
        "rule": "unlimited_gate@2026-12-26",
        "advisory": True,
        "grants_authorization": False,
        "status": status,
        "qualified": status == "pass",
        "conditions": conditions,
        "missing": _missing_conditions(conditions),
        "projected_result": "全天候不限日额，红黄绿灯均生效" if status == "pass" else None,
        "reversible": True,
        "other_limits_still_apply": True,
        "note": "每项分开展示达标/未达标/未知；可回退；其他限制持续有效。"
                "缓存命中率与本地无拦截记录不能替代低缓存亏损/硬违规。",
    }


# ---------------------------------------------------------------------------
# 晚期近 20 条窗口封顶（提示，不用于提高授权）
# ---------------------------------------------------------------------------


def late_window_cap(
    records: Sequence[Mapping[str, Any]] | None = None,
    *,
    passed_in_window: int | None = None,
    window_size: int = 20,
) -> dict[str, Any]:
    """Late-evidence recent-20 cap: <40% → 2, <65% → 4 (hint only).

    ``window_size`` below 20 means the window is not full → no judgement.
    Passing a count directly is for callers that already computed it.
    """
    if records is not None and passed_in_window is None:
        rows = list(records)
        try:
            from . import account as _account

            window = _account.recent_window(rows, 20)
        except Exception:
            window = rows[-20:] if len(rows) >= 20 else rows
        window_size = len(window)
        passed_in_window = sum(1 for row in window if row.get("passed") is True)

    if passed_in_window is None:
        return {
            "rule": "window_cap@late",
            "advisory": True,
            "confirmed": False,
            "status": "unknown",
            "cap": None,
            "passed_in_window": None,
            "window_size": window_size,
            "rate_percent": None,
        }
    p = _as_nonneg_int(passed_in_window)
    if p is None or window_size < 20 or p > window_size:
        status = "not_full" if window_size < 20 else "unknown"
        return {
            "rule": "window_cap@late",
            "advisory": True,
            "confirmed": False,
            "status": status,
            "cap": None,
            "passed_in_window": p,
            "window_size": window_size,
            "rate_percent": None,
        }
    rate = Decimal(p) * 100 / Decimal(window_size)
    if rate < 40:
        cap: int | None = 2
    elif rate < 65:
        cap = 4
    else:
        cap = None
    return {
        "rule": "window_cap@late",
        "advisory": True,
        "confirmed": False,
        "status": "hint" if cap is not None else "none",
        "cap": cap,
        "passed_in_window": p,
        "window_size": window_size,
        "rate_percent": str(rate.quantize(Decimal("0.01"))),
    }


def strictest_cap(*caps: int | None) -> int | None:
    """Return the strictest (smallest) non-None cap; None if none apply."""
    values = [cap for cap in caps if cap is not None]
    return min(values) if values else None


# ---------------------------------------------------------------------------
# §03 正式日额（按北京时间分日；跨日按平台归属日期）
# ---------------------------------------------------------------------------


def daily_quote(
    *,
    day: Any = None,
    daily_limit_micros: int | None = None,
    settled_micros: int | None = 0,
    reservations: Sequence[Mapping[str, Any]] | None = None,
    unlimited: bool = False,
) -> dict[str, Any]:
    """Estimate the formal daily quota for one Beijing date.

    available = max(0, 日上限 − 当日已结实耗 − 当日未结预占).
    试用释放不参与。跨日未决按输入的 ``attribution_date``（平台归属日期）
    处理：只有归属当天才扣；其他日期计入 excluded，绝不挪到今天。
    """
    day_key = beijing_date(day)
    settled = _as_nonneg_int(settled_micros)
    if settled is None:
        settled = 0

    same_day = 0
    cross_day = 0
    unattributed = 0
    invalid = 0
    for item in reservations or ():
        if not isinstance(item, Mapping):
            invalid += 1
            continue
        state = str(item.get("state", "pending")).lower()
        if state in ("settled", "void", "cancelled", "canceled"):
            continue
        amount = _as_nonneg_int(item.get("amount_micros"))
        if amount is None:
            invalid += 1
            continue
        attribution = item.get("attribution_date", item.get("date"))
        if attribution is None:
            unattributed += amount
            continue
        try:
            attribution_key = beijing_date(attribution)
        except ValueError:
            invalid += amount
            continue
        if attribution_key == day_key:
            same_day += amount
        else:
            cross_day += amount

    out: dict[str, Any] = {
        "rule": "daily_quote@2026-12-26",
        "day": day_key,
        "advisory": True,
        "grants_authorization": False,
        "unlimited": bool(unlimited),
        "settled_micros": settled,
        "settled_usd": usd_text(settled),
        "same_day_open_micros": same_day,
        "same_day_open_usd": usd_text(same_day),
        "excluded_cross_day_micros": cross_day,
        "unattributed_micros": unattributed,
        "invalid_reservations": invalid,
        "cross_day_note": "跨日未决、旧账更正按平台归属日期处理；不在今日重复扣。",
    }

    if unlimited:
        out.update(
            {
                "status": "unlimited",
                "quota_label": "不限日额，仍受并发等限制",
                "daily_limit_micros": None,
                "available_micros": None,
                "available_usd": None,
            }
        )
        return out

    limit = _as_nonneg_int(daily_limit_micros)
    if limit is None:
        out.update(
            {
                "status": "unknown",
                "quota_label": None,
                "daily_limit_micros": None,
                "available_micros": None,
                "available_usd": None,
                "missing": ["daily_limit"],
            }
        )
        return out

    available = max(0, limit - settled - same_day)
    status = "ok"
    if invalid or unattributed:
        status = "incomplete"
    out.update(
        {
            "status": status,
            "quota_label": None,
            "daily_limit_micros": limit,
            "daily_limit_usd": usd_text(limit),
            "available_micros": available,
            "available_usd": usd_text(available),
            "missing": [] if status == "ok" else ["reservation_attribution"],
        }
    )
    return out


# ---------------------------------------------------------------------------
# Token 汇总与缓存（§03）
# ---------------------------------------------------------------------------


def _is_verified_usage(row: Mapping[str, Any]) -> bool:
    if "usage_verified" in row:
        value = row.get("usage_verified")
        return bool(value) and value not in ("", None)
    if "verified" in row:
        return bool(row.get("verified"))
    return any(key in row for key in ("input_tokens", "output_tokens", "total_tokens"))


def _row_tokens(row: Mapping[str, Any]) -> dict[str, int | None] | None:
    """Extract input/output/cached/reasoning values for one usage row."""
    inp = _as_nonneg_int(row.get("input_tokens"))
    out = _as_nonneg_int(row.get("output_tokens"))
    total = _as_nonneg_int(row.get("total_tokens"))
    if out is None and inp is not None and total is not None and total >= inp:
        out = total - inp
    if inp is None and out is not None and total is not None and total >= out:
        inp = total - out
    if inp is None or out is None:
        return None
    cached_raw = row.get("cached_input_tokens")
    cached_known = "cached_input_tokens" in row and cached_raw is not None
    cached = _as_nonneg_int(cached_raw) if cached_known else None
    if cached_known and (cached is None or cached > inp):
        cached_known = False
        cached = None
    reasoning = _as_nonneg_int(row.get("reasoning_tokens")) or 0
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "cached_input_tokens": cached if cached_known else None,
        "cached_known": 1 if cached_known else 0,  # type: ignore[dict-item]
        "reasoning_tokens": reasoning,
    }


def _dedupe_request_samples(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Collapse repeated request samples; highest version wins per request_id."""
    order: list[int] = []
    best: dict[str, tuple[int, int]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            order.append(index)
            continue
        request_id = row.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            order.append(index)
            continue
        version = _as_nonneg_int(row.get("version", 1)) or 1
        if request_id not in best:
            best[request_id] = (version, index)
            order.append(index)
        elif version > best[request_id][0]:
            best[request_id] = (version, index)
    out: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    for index in order:
        row = rows[index]
        rid = row.get("request_id") if isinstance(row, Mapping) else None
        if isinstance(rid, str) and rid:
            chosen = best[rid][1]
            if chosen in seen:
                continue
            seen.add(chosen)
            out.append(rows[chosen])
        else:
            out.append(row)
    return out


def usage_summary(
    requests: Sequence[Mapping[str, Any]], *, dedupe: bool = True
) -> dict[str, Any]:
    """Aggregate verified per-request usage for a session/day/model group."""
    rows = [row for row in (requests or ()) if isinstance(row, Mapping)]
    if dedupe:
        rows = list(_dedupe_request_samples(rows))

    total = len(rows)
    verified: list[dict[str, int | None]] = []
    invalid_usage = 0
    for row in rows:
        if not _is_verified_usage(row):
            continue
        tokens = _row_tokens(row)
        if tokens is None:
            invalid_usage += 1
            continue
        verified.append(tokens)

    input_tokens = sum(int(item["input_tokens"]) for item in verified)
    output_tokens = sum(int(item["output_tokens"]) for item in verified)
    reasoning = sum(int(item["reasoning_tokens"] or 0) for item in verified)
    cached_known = bool(verified) and all(item["cached_known"] for item in verified)
    cached = sum(int(item["cached_input_tokens"] or 0) for item in verified) if cached_known else None

    cache_status = "unknown"
    cache_rate: str | None = None
    uncached: int | None = None
    if cached_known and cached is not None:
        if input_tokens == 0:
            cache_status = "unknown"
        else:
            rate = Decimal(cached) * 100 / Decimal(input_tokens)
            cache_rate = str(rate.quantize(Decimal("0.01")))
            cache_status = "ok"
            uncached = input_tokens - cached

    failed = 0
    for row in rows:
        if row.get("failed") is True or str(row.get("terminal", "")).lower() in (
            "failed",
            "error",
            "timeout",
            "cancelled",
        ):
            failed += 1

    return {
        "requests": total,
        "with_usage": len(verified),
        "no_usage": total - len(verified),
        "invalid_usage": invalid_usage,
        "coverage": f"{len(verified)}/{total}",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "reasoning_tokens": reasoning,
        "cache_hit_rate_percent": cache_rate,
        "cache_status": cache_status,
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# §03 费率版本与费用估算
# ---------------------------------------------------------------------------


_PRICE_FIELDS = (
    "input_per_mtok",
    "cached_input_per_mtok",
    "output_per_mtok",
    "reasoning_per_mtok",
)


def make_price_version(
    *,
    price_version: str,
    provider: str,
    model: str,
    currency: str = "USD",
    effective_from: Any,
    input_per_mtok: Any,
    cached_input_per_mtok: Any = None,
    output_per_mtok: Any = None,
    reasoning_per_mtok: Any = None,
    effective_to: Any = None,
    source: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Build one dated price version (USD per million tokens, as strings)."""
    if not isinstance(price_version, str) or not price_version.strip():
        raise ValueError("price_version is required")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider is required")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model is required")
    if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
        raise ValueError("currency must be a 3-letter code")
    when = _as_dt(effective_from)
    if when is None:
        raise ValueError("effective_from must be an ISO datetime")
    if effective_to is not None and _as_dt(effective_to) is None:
        raise ValueError("effective_to must be an ISO datetime")

    out: dict[str, Any] = {
        "schema": "relay-price-version-v1",
        "price_version": price_version.strip(),
        "provider": provider.strip(),
        "model": model.strip(),
        "currency": currency.upper(),
        "effective_from": str(effective_from).strip(),
        "effective_to": None if effective_to is None else str(effective_to).strip(),
        "source": str(source)[:200],
        "notes": str(notes)[:500],
    }
    raw = {
        "input_per_mtok": input_per_mtok,
        "cached_input_per_mtok": cached_input_per_mtok,
        "output_per_mtok": output_per_mtok,
        "reasoning_per_mtok": reasoning_per_mtok,
    }
    for field, value in raw.items():
        if value is None:
            out[field] = None
            continue
        parsed = _as_decimal(value)
        if parsed is None or parsed < 0:
            raise ValueError(f"{field} must be a non-negative number")
        out[field] = str(parsed)
    if out["input_per_mtok"] is None:
        raise ValueError("input_per_mtok is required")
    return out


def _price_time(price: Mapping[str, Any]) -> datetime | None:
    return _as_dt(price.get("effective_from"))


def select_price_version(
    versions: Sequence[Mapping[str, Any]],
    *,
    provider: str,
    model: str,
    currency: str = "USD",
    at: Any = None,
) -> dict[str, Any] | None:
    """Pick the most recent valid price version at ``at`` (old versions kept)."""
    if at is None:
        when = datetime.now(SHANGHAI_TZ)
    else:
        when = _as_dt(at)
        if when is None:
            raise ValueError("at must be an ISO datetime")
    candidates: list[Mapping[str, Any]] = []
    for item in versions or ():
        if not isinstance(item, Mapping):
            continue
        if item.get("provider") != provider or item.get("model") != model:
            continue
        if str(item.get("currency", "USD")).upper() != currency.upper():
            continue
        start = _price_time(item)
        if start is None or start > when:
            continue
        end = _as_dt(item.get("effective_to")) if item.get("effective_to") else None
        if end is not None and when >= end:
            continue
        candidates.append(item)
    if not candidates:
        return None
    chosen = max(
        candidates,
        key=lambda item: (_price_time(item) or when, str(item.get("price_version", ""))),
    )
    return dict(chosen)


def _unknown_cost(reason: str, **extra: Any) -> dict[str, Any]:
    out = {
        "status": "unknown",
        "label": "未知",
        "amount_micros": None,
        "amount_usd": None,
        "reason": reason,
        "confidence": "unknown",
    }
    out.update(extra)
    return out


def estimate_cost(
    usage: Mapping[str, Any],
    price: Mapping[str, Any] | None = None,
    *,
    actual_micros: int | None = None,
) -> dict[str, Any]:
    """Estimate one usage row's cost from a dated price version (§03).

    If a platform actual amount exists it is shown as ``platform_actual``.
    Otherwise a full estimate is returned only when every needed rate and
    the cache split are present; missing price/breakdown/valid usage is
    ``unknown`` and never fabricated.
    """
    if actual_micros is not None:
        actual = _as_nonneg_int(actual_micros)
        if actual is None:
            return _unknown_cost("invalid_actual")
        return {
            "status": "platform_actual",
            "label": "平台实额",
            "amount_micros": actual,
            "amount_usd": usd_text(actual),
            "currency": (price or {}).get("currency", "USD"),
            "price_version": (price or {}).get("price_version"),
            "confidence": "platform_actual",
            "reason": None,
        }

    if not isinstance(usage, Mapping):
        return _unknown_cost("missing_usage")
    if "usage_verified" in usage and not bool(usage.get("usage_verified")):
        return _unknown_cost("usage_unverified")

    tokens = _row_tokens(usage)
    if tokens is None:
        return _unknown_cost("missing_usage")
    # _row_tokens exposes cached_known as int; missing cache split is unknown.
    if not tokens.get("cached_known"):
        return _unknown_cost("missing_cache_breakdown")

    if price is None:
        return _unknown_cost("missing_price")
    if not isinstance(price, Mapping):
        return _unknown_cost("invalid_price")

    inp = int(tokens["input_tokens"])
    out = int(tokens["output_tokens"])
    cached = int(tokens["cached_input_tokens"] or 0)
    reasoning = int(tokens["reasoning_tokens"] or 0)
    uncached = inp - cached
    rate_input = _as_decimal(price.get("input_per_mtok"))
    rate_cached = _as_decimal(price.get("cached_input_per_mtok"))
    rate_output = _as_decimal(price.get("output_per_mtok"))
    rate_reasoning = _as_decimal(price.get("reasoning_per_mtok"))

    if uncached > 0 and (rate_input is None or rate_input < 0):
        return _unknown_cost("missing_input_price")
    if cached > 0 and (rate_cached is None or rate_cached < 0):
        return _unknown_cost("missing_cached_input_price")
    if out > 0 and (rate_output is None or rate_output < 0):
        return _unknown_cost("missing_output_price")
    if rate_reasoning is not None and reasoning > out:
        return _unknown_cost("invalid_reasoning")
    if rate_reasoning is not None and reasoning > 0:
        if reasoning > out:
            return _unknown_cost("invalid_reasoning")
        billable_output = out - reasoning
        output_cost = Decimal(billable_output) * rate_output / USD_MICROS
        reasoning_cost = Decimal(reasoning) * rate_reasoning / USD_MICROS
    else:
        output_cost = Decimal(out) * (rate_output or Decimal(0)) / USD_MICROS
        reasoning_cost = Decimal(0)

    input_cost = Decimal(uncached) * (rate_input or Decimal(0)) / USD_MICROS
    cached_cost = Decimal(cached) * (rate_cached or Decimal(0)) / USD_MICROS
    total_usd = input_cost + cached_cost + output_cost + reasoning_cost
    amount_micros = int(
        (total_usd * USD_MICROS).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )

    def _micros(value: Decimal) -> int:
        return int((value * USD_MICROS).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    return {
        "status": "full_estimate",
        "label": "完整计价估算",
        "amount_micros": amount_micros,
        "amount_usd": usd_text(amount_micros),
        "currency": price.get("currency", "USD"),
        "price_version": price.get("price_version"),
        "provider": price.get("provider"),
        "model": price.get("model"),
        "confidence": "full_estimate",
        "components_micros": {
            "uncached_input": _micros(input_cost),
            "cached_input": _micros(cached_cost),
            "output": _micros(output_cost),
            "reasoning": _micros(reasoning_cost),
        },
        "reason": None,
    }


# ---------------------------------------------------------------------------
# §03 账户统计手动导入与对账（只做统计，不增加授权）
# ---------------------------------------------------------------------------


STATEMENT_SCHEMA = "relay-account-statement-v1"
_PROHIBITED_STATEMENT_KEYS = frozenset(
    {"api_key", "apikey", "authorization", "cookie", "cookies", "password",
     "secret", "credential", "credentials", "token", "access_token"}
)


def _contains_prohibited(value: Any, depth: int = 0) -> bool:
    if depth > 4:
        return False
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).strip().lower() in _PROHIBITED_STATEMENT_KEYS:
                return True
            if _contains_prohibited(item, depth + 1):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_prohibited(item, depth + 1) for item in value)
    return False


def import_account_statement(
    payload: Any, *, authorized_limit: int | None = None, now: Any = None
) -> dict[str, Any]:
    """Validate/normalise one manually imported account statistic snapshot.

    The import is **statistics only**: it never grants, raises or changes any
    authorization.  ``authorized_limit`` is copied back untouched and
    ``limit_change`` is always 0.  No network, no credential fields.
    """
    result: dict[str, Any] = {
        "ok": False,
        "errors": [],
        "statistics_only": True,
        "grants_authorization": False,
        "authorization_changed": False,
        "authorized_limit": authorized_limit,
        "limit_change": 0,
        "statement": None,
    }
    errors: list[str] = []
    if not isinstance(payload, Mapping):
        errors.append("invalid_statement")
        result["errors"] = errors
        return result
    if _contains_prohibited(payload):
        errors.append("credential_field_rejected")
        result["errors"] = errors
        return result

    observed = payload.get("observed_at")
    if _as_dt(observed) is None:
        errors.append("invalid_observed_at")
    currency = str(payload.get("currency", "USD")).upper()
    if len(currency) != 3 or not currency.isalpha():
        errors.append("invalid_currency")

    norm: dict[str, Any] = {
        "schema": STATEMENT_SCHEMA,
        "source": "manual",
        "observed_at": str(observed) if observed is not None else None,
        "currency": currency,
    }
    for key in ("account_id", "provider", "quota_type", "period"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            norm[key] = value.strip()[:120]

    amounts_payload = payload.get("amounts")
    if isinstance(amounts_payload, Mapping):
        amounts_source = amounts_payload
    else:
        amounts_source = payload
    amounts: dict[str, int] = {}
    for key in ("gross_micros", "released_micros", "held_micros",
                "official_remaining_micros", "daily_limit_micros"):
        if key in amounts_source and amounts_source.get(key) is not None:
            parsed = _as_nonneg_int(amounts_source.get(key))
            if parsed is None:
                errors.append("invalid_" + key)
            else:
                amounts[key] = parsed
    if amounts:
        norm["amounts"] = amounts

    counts_payload = payload.get("counts")
    if isinstance(counts_payload, Mapping):
        counts_source = counts_payload
    else:
        counts_source = payload
    counts: dict[str, int] = {}
    for key in ("judged", "passed", "qualified"):
        if key in counts_source and counts_source.get(key) is not None:
            parsed = _as_nonneg_int(counts_source.get(key))
            if parsed is None:
                errors.append("invalid_" + key)
            else:
                counts[key] = parsed
    if counts:
        norm["counts"] = counts

    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        kept = {}
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens"):
            if key in usage and usage.get(key) is not None:
                parsed = _as_nonneg_int(usage.get(key))
                if parsed is None:
                    errors.append("invalid_usage_" + key)
                else:
                    kept[key] = parsed
        if kept:
            norm["usage"] = kept

    lines = payload.get("lines")
    if lines is not None:
        if not isinstance(lines, Sequence) or isinstance(lines, (str, bytes)) or len(lines) > 200:
            errors.append("invalid_lines")
        else:
            clean_lines = []
            for index, item in enumerate(lines):
                if not isinstance(item, Mapping):
                    errors.append("invalid_line")
                    continue
                line_id = item.get("line_id")
                amount = _as_nonneg_int(item.get("amount_micros"))
                if not isinstance(line_id, str) or not line_id.strip() or amount is None:
                    errors.append("invalid_line")
                    continue
                line = {"line_id": line_id.strip()[:80], "amount_micros": amount}
                for name in ("request_id", "kind"):
                    value = item.get(name)
                    if isinstance(value, str) and value.strip():
                        line[name] = value.strip()[:120]
                version = _as_nonneg_int(item.get("version", 1))
                line["version"] = version if version is not None and version >= 1 else 1
                if "currency" in item:
                    line["currency"] = str(item.get("currency", currency)).upper()
                clean_lines.append(line)
            norm["lines"] = clean_lines

    result["errors"] = errors
    if errors:
        return result
    result["ok"] = True
    result["statement"] = norm
    if counts.get("qualified") is not None:
        result["derived_trial_tier"] = trial_tier(counts["qualified"])
    return result


def _line_amount(line: Mapping[str, Any]) -> int | None:
    return _as_nonneg_int(line.get("amount_micros"))


def reconcile_account(
    statement: Mapping[str, Any],
    local_records: Sequence[Mapping[str, Any]],
    *,
    snapshot_delta_micros: int | None = None,
    delta_confirmed_uncovered: bool = False,
) -> dict[str, Any]:
    """Reconcile a statement's account lines with local request records.

    Exact stable IDs only (line_id / request_id → request_id).  Amount or
    time similarities never auto-merge; they are listed as candidates only.
    Unmatched account lines are shown separately as "其他客户端或未匹配".
    Where both sides cover the same request, the platform amount replaces
    (never adds to) the local estimate.  Duplicate lines are deduped by
    ``line_id`` + highest ``version``.
    """
    reasons: list[str] = []
    if not isinstance(statement, Mapping):
        return {
            "status": "reconciliation_incomplete",
            "reasons": ["invalid_statement"],
            "matched": [],
            "other_or_unmatched": [],
        }
    currency = str(statement.get("currency", "USD")).upper()
    raw_lines = list(statement.get("lines") or [])

    lines: list[dict[str, Any]] = []
    seen: dict[str, tuple[int, dict[str, Any]]] = {}
    for index, item in enumerate(raw_lines):
        if not isinstance(item, Mapping):
            reasons.append("invalid_line")
            continue
        line_id = item.get("line_id")
        amount = _line_amount(item)
        if not isinstance(line_id, str) or not line_id or amount is None:
            reasons.append("invalid_line")
            continue
        version = _as_nonneg_int(item.get("version", 1)) or 1
        record = dict(item)
        record["line_id"] = line_id
        record["amount_micros"] = amount
        if line_id not in seen or version > seen[line_id][0]:
            seen[line_id] = (version, record)
    lines = [value[1] for value in seen.values()]
    duplicates_ignored = max(0, len(raw_lines) - len(lines))

    for line in lines:
        line_currency = str(line.get("currency", currency)).upper()
        if line_currency != currency:
            reasons.append("currency_mismatch")

    local: list[dict[str, Any]] = []
    for index, item in enumerate(local_records or ()):
        if not isinstance(item, Mapping):
            reasons.append("invalid_local_record")
            continue
        amount = _as_nonneg_int(item.get("amount_micros"))
        if amount is None:
            reasons.append("invalid_local_record")
            continue
        rec = dict(item)
        rec["_index"] = index
        rec["amount_micros"] = amount
        if "currency" in rec and str(rec.get("currency")).upper() != currency:
            reasons.append("currency_mismatch")
        local.append(rec)

    by_request: dict[str, dict[str, Any]] = {}
    by_line_id: dict[str, dict[str, Any]] = {}
    for line in lines:
        rid = line.get("request_id")
        if isinstance(rid, str) and rid:
            by_request.setdefault(rid, line)
        by_line_id[line["line_id"]] = line

    used_lines: set[str] = set()
    matched: list[dict[str, Any]] = []
    used_local: set[int] = set()
    for rec in local:
        candidates = []
        rid = rec.get("request_id")
        if isinstance(rid, str) and rid:
            candidates.append(by_request.get(rid))
            candidates.append(by_line_id.get(rid))
        record_id = rec.get("record_id")
        if isinstance(record_id, str) and record_id:
            candidates.append(by_line_id.get(record_id))
        line = next((c for c in candidates if c is not None), None)
        if line is None or line["line_id"] in used_lines:
            continue
        used_lines.add(line["line_id"])
        used_local.add(rec["_index"])
        matched.append(
            {
                "line_id": line["line_id"],
                "request_id": line.get("request_id") or rid or record_id,
                "platform_amount_micros": int(line["amount_micros"]),
                "local_estimate_micros": int(rec["amount_micros"]),
                "replaced_not_added": True,
            }
        )

    other = [line for line in lines if line["line_id"] not in used_lines]
    local_unmatched = [rec for rec in local if rec["_index"] not in used_local]

    # Candidate association: same amount only, never auto-merged.
    candidates_report = []
    for line in other:
        for rec in local_unmatched:
            if rec["amount_micros"] == line["amount_micros"]:
                candidates_report.append(
                    {
                        "line_id": line["line_id"],
                        "possible_record": rec.get("request_id")
                        or rec.get("record_id")
                        or ("index:%d" % rec["_index"]),
                        "merged": False,
                    }
                )

    platform_total = sum(int(line["amount_micros"]) for line in lines)
    matched_platform = sum(int(item["platform_amount_micros"]) for item in matched)
    other_micros = sum(int(line["amount_micros"]) for line in other)
    local_total = sum(int(rec["amount_micros"]) for rec in local)
    local_matched = sum(int(item["local_estimate_micros"]) for item in matched)
    local_unmatched_micros = sum(int(rec["amount_micros"]) for rec in local_unmatched)

    delta_applied = 0
    delta_ignored = None
    if snapshot_delta_micros is not None:
        delta = _as_nonneg_int(snapshot_delta_micros)
        if delta is None:
            reasons.append("invalid_snapshot_delta")
        elif delta_confirmed_uncovered:
            delta_applied = delta
        else:
            delta_ignored = delta

    out: dict[str, Any] = {
        "status": "reconciliation_incomplete" if reasons else "reconciled",
        "reasons": reasons,
        "currency": currency,
        "counts": {
            "statement_lines": len(lines),
            "matched": len(matched),
            "other_or_unmatched": len(other),
            "local_unmatched": len(local_unmatched),
            "duplicates_ignored": duplicates_ignored,
        },
        "matched": matched,
        "other_or_unmatched": [
            {"line_id": line["line_id"], "amount_micros": int(line["amount_micros"])}
            for line in other
        ],
        "other_or_unmatched_micros": other_micros,
        "other_or_unmatched_usd": usd_text(other_micros),
        "local_unmatched_micros": local_unmatched_micros,
        "local_unmatched_usd": usd_text(local_unmatched_micros),
        "platform_total_micros": platform_total,
        "platform_total_usd": usd_text(platform_total),
        "matched_platform_micros": matched_platform,
        "matched_platform_usd": usd_text(matched_platform),
        "local_estimate_total_micros": local_total,
        "local_estimate_matched_micros": local_matched,
        "double_count_avoided_micros": local_matched,
        "candidates": candidates_report,
        "snapshot_delta_applied_micros": delta_applied,
        "snapshot_delta_ignored_micros": delta_ignored,
        "adjusted_total_micros": platform_total + delta_applied,
        "adjusted_total_usd": usd_text(platform_total + delta_applied),
        "advisory": True,
        "statistics_only": True,
        "grants_authorization": False,
    }
    return out


# ---------------------------------------------------------------------------
# 暂停范围：平台不明/暂停/快照陈旧 → 自动外发保持停止
# ---------------------------------------------------------------------------


def pause_status(
    *,
    judged: int | None = None,
    passed: int | None = None,
    pass_rate: Any = None,
    platform_paused: bool | None = None,
    authorization_known: bool | None = None,
    snapshot_age_seconds: float | None = None,
    snapshot_ttl: int = 120,
) -> dict[str, Any]:
    """Report whether the late-evidence pause triggers apply.

    The only scope is ``auto_outbound``: automatic outbound stays stopped
    when platform authorization is unknown/paused or the snapshot is stale.
    A pause never changes any existing authorization.
    """
    reasons: list[str] = []
    rate: Decimal | None = None

    j = _as_nonneg_int(judged) if judged is not None else None
    p = _as_nonneg_int(passed) if passed is not None else None
    if j is not None and p is not None and j > 0:
        rate = Decimal(p) * 100 / Decimal(j)
    elif pass_rate is not None:
        parsed = _as_decimal(pass_rate)
        if parsed is not None and 0 <= parsed <= 100:
            rate = parsed
            if j is None and parsed is not None:
                pass

    if j is not None and rate is not None:
        if j >= 10 and rate < 30:
            reasons.append("judged_ge_10_below_30")
        if j >= 25 and rate < 50:
            reasons.append("judged_ge_25_below_50")
    if platform_paused is True:
        reasons.append("platform_paused")
    if authorization_known is False:
        reasons.append("authorization_unknown")
    if snapshot_age_seconds is not None:
        if snapshot_age_seconds < 0:
            reasons.append("snapshot_time_from_future")
        elif snapshot_age_seconds > snapshot_ttl:
            reasons.append("snapshot_stale")

    if reasons:
        status = "paused"
    elif platform_paused is False and authorization_known is True and (
        snapshot_age_seconds is not None and snapshot_age_seconds <= snapshot_ttl
    ):
        status = "clear"
    else:
        status = "unknown"

    return {
        "rule": "pause@late",
        "advisory": True,
        "confirmed": False,
        "scope": "auto_outbound",
        "status": status,
        "triggered": bool(reasons),
        "reasons": reasons,
        "allow_auto_outbound": status == "clear",
        "does_not_change_authorization": True,
        "note": "暂停范围仅为自动外发；不改变已有授权。平台授权不明、已暂停或快照陈旧时，"
                "自动外发保持停止。",
    }


# ---------------------------------------------------------------------------
# 任何推算不得抬高实际授权
# ---------------------------------------------------------------------------


def bounded_limit(actual_limit: int, predicted_limit: int | None) -> int:
    """Return a display suggestion that never exceeds the actual limit."""
    actual = _as_nonneg_int(actual_limit)
    if actual is None:
        raise ValueError("actual_limit must be a non-negative int")
    if predicted_limit is None:
        return actual
    predicted = _as_nonneg_int(predicted_limit)
    if predicted is None:
        return actual
    return min(actual, predicted)


def missing_explanations(conditions: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Return page-ready missing-value explanations for unknown conditions."""
    return [
        {
            "key": str(item.get("key", "")),
            "label": str(item.get("label", "")),
            "explanation": MISSING_VALUE_EXPLANATIONS.get(
                str(item.get("key", "")), "缺少数据，状态未知。"
            ),
        }
        for item in conditions
        if item.get("status") == "unknown"
    ]


# ---------------------------------------------------------------------------
# 模拟数据与网页调用样例（全部是合成数字，与真实账户无关）
# ---------------------------------------------------------------------------


def sample_web_view() -> dict[str, Any]:
    """A JSON-serialisable example payload the web quota panel can render.

    Uses the §03 synthetic example only: 3 判 2 合格，G=$42，R=$18，H=$7；
    two requests with input 1,000/1,500 etc.  No real account is involved.
    """
    quote = trial_quote(
        qualified=2,
        judged=3,
        gross_micros=42 * USD_MICROS,
        released_micros=18 * USD_MICROS,
        held_micros=7 * USD_MICROS,
    )
    usage = usage_summary(
        [
            {
                "request_id": "sample-1",
                "input_tokens": 1000,
                "output_tokens": 200,
                "cached_input_tokens": 600,
                "reasoning_tokens": 80,
                "usage_verified": True,
            },
            {
                "request_id": "sample-2",
                "input_tokens": 1500,
                "output_tokens": 300,
                "cached_input_tokens": 900,
                "reasoning_tokens": 120,
                "usage_verified": True,
            },
            {
                "request_id": "sample-3",
                "usage_verified": False,
            },
        ]
    )
    return {
        "schema": "relay-quota-view-v1",
        "advisory": True,
        "grants_authorization": False,
        "missing_explanations": [MISSING_VALUE_EXPLANATIONS["price"]],
        "trial": quote,
        "usage": usage,
        "cost": _unknown_cost("missing_price"),
        "window_cap": late_window_cap(passed_in_window=12),
        "pause": pause_status(judged=30, passed=29),
    }


__all__ = [
    "USD_MICROS",
    "SHANGHAI_TZ",
    "TRIAL_TIERS",
    "TRIAL_RISK_CAP_MICROS",
    "EFFICIENCY_THRESHOLD_MTOK_PER_USD",
    "RULE_VERSIONS",
    "MISSING_VALUE_EXPLANATIONS",
    "rule_info",
    "usd_text",
    "beijing_date",
    "trial_limit_micros",
    "trial_tier",
    "trial_quote",
    "latest_effective",
    "judgment_summary",
    "first_eval_gate",
    "t1_gate",
    "unlimited_gate",
    "efficiency_value",
    "efficiency_gate",
    "late_window_cap",
    "strictest_cap",
    "daily_quote",
    "usage_summary",
    "make_price_version",
    "select_price_version",
    "estimate_cost",
    "STATEMENT_SCHEMA",
    "import_account_statement",
    "reconcile_account",
    "pause_status",
    "bounded_limit",
    "missing_explanations",
    "sample_web_view",
]


# ---------------------------------------------------------------------------
# T05 —— 预审（80%）与分档额度基数（只做展示/预审提示，不增加授权）
# ---------------------------------------------------------------------------

PREREVIEW_PERCENT = 80

# 计划原文：B 档「核验后首次基础额度 $600，每 $300 复核」；A 档「每 $500 复核」。
# 两者必须分开：预审按账户展示的当期基数算，不拿复核步长当总额。
TIER_QUOTA_CENTS: dict[str, dict[str, int]] = {
    "S": {"review_step_cents": 60_000},
    "A": {"review_step_cents": 50_000},
    "B": {"first_grant_cents": 60_000, "review_step_cents": 30_000},
}


def tier_quota_cents(tier: object) -> dict[str, int] | None:
    """Return a copy of the documented quota shape for a known tier."""
    if not isinstance(tier, str):
        return None
    shape = TIER_QUOTA_CENTS.get(tier)
    return dict(shape) if shape is not None else None


def pre_review_gate(
    used_cents: int | None,
    base_cents: int | None,
    *,
    percent: int = PREREVIEW_PERCENT,
) -> dict[str, Any]:
    """Whether the period's used amount reached the pre-review line.

    ``base_cents`` is the account-displayed current-period base (not the
    review step); an unknown base never produces a due pre-review.
    """
    used = _as_nonneg_int(used_cents)
    base = _as_nonneg_int(base_cents)
    if used is None or base is None or base == 0:
        return {"due": False, "known": False, "threshold_percent": percent,
                "advisory": True, "grants_authorization": False}
    hit = used * 100 >= base * percent
    return {"due": bool(hit), "known": True, "threshold_percent": percent,
            "used_cents": used, "base_cents": base,
            "percent": str(Decimal(used) * 100 / Decimal(base)),
            "advisory": True, "grants_authorization": False}


def quality_reference(tier, judged, passed, *, inherited=False):
    """Only evaluate an observed tier. Percent thresholds never assign it."""
    out = dict(advisory=True,grants_authorization=False,limit=None,allowance_cents=None)
    if not (type(judged) is type(passed) is int and 0 <= passed <= judged <= 50):
        return out
    def reached(percent):
        return judged > 0 and passed*100 >= judged*percent
    if tier=='new' and not inherited:
        out['limit'] = (1 if judged and not reached(60) else 8 if judged>=10 and reached(95)
                        else 4 if judged>=5 and reached(95) else 2)
        out['allowance_cents'] = 20000 if judged>=10 and reached(80) else (2500,4500,7000,9500,12000)[min(passed,4)]
    elif tier=='S' and reached(95):
        out['limit']=32
    elif tier=='A' and reached(90):
        out['limit']=32 if reached(95) else 16
    elif tier=='B' and judged:
        out['limit']=8 if reached(80) else 4 if reached(60) else 2
    elif tier=='C':
        out['limit']=1
    return out


def quality_window(records):
    """Newest-first, local visibility only. An incomplete sample is not a platform window."""
    seen={}
    for item in records:
        key=item.get('task_id')
        if isinstance(key,str) and key and type(item.get('passed')) is bool:
            seen.setdefault(key,item['passed'])
        if len(seen)==50:
            break
    return dict(visible=len(seen),passed=sum(seen.values()),complete=len(seen)==50,
                advisory=True,grants_authorization=False)
