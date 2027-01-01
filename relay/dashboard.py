"""T06 dashboard aggregation: local, read-only views + explicit admin actions.

Everything here reads local SQLite files and small local JSON files:

* ``ROOT/jobs.db``                 — store tables + the ledger tables
* ``ROOT/vision/vision.sqlite3``   — the separate vision call ledger
* ``ROOT/vision/attachments/``     — attachment metadata (``img_*.json``)
* ``CONF/policy.json``             — local review/cost policy
* ``CONF/quota-statement.json``    — manually imported account statistics

No function in this module uses the network or probes a provider.  The only
writes are the explicit admin actions exposed from the authenticated console:
saving ``policy.json``, saving the account statement, approving/revoking a
route consent and answering a waiting question.  Reads never create tables or
files.

``route.pending/approve/revoke`` are called only from here (the trusted admin
layer); the MCP surface never imports them.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from . import allocation, reasoning

SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_CONF = Path("/etc/codex-relay")

_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


# ---------------------------------------------------------------------------
# small time / value helpers
# ---------------------------------------------------------------------------


def _now_dt(value=None):
    if value is None:
        return datetime.now(SHANGHAI)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=SHANGHAI)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1e17:
            number /= 1e9
        elif number > 1e14:
            number /= 1e6
        elif number > 1e11:
            number /= 1e3
        return datetime.fromtimestamp(number, SHANGHAI)
    return _as_datetime(value) or datetime.now(SHANGHAI)


def _as_datetime(value):
    """Accept ISO text, epoch seconds/millis/nanos or datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=SHANGHAI)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1e17:
            number /= 1e9
        elif number > 1e14:
            number /= 1e6
        elif number > 1e11:
            number /= 1e3
        try:
            return datetime.fromtimestamp(number, SHANGHAI)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=SHANGHAI)
    return None


def _dt_text(value):
    dt = _as_datetime(value)
    if dt is None:
        return None
    return dt.astimezone(SHANGHAI).isoformat(timespec="seconds")


def _ns(value):
    """Convert a stored timestamp to nanoseconds (supports legacy seconds)."""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    if number <= 0:
        return 0
    if number >= 10**15:
        return number
    if number >= 10**12:
        return number * 1000
    return number * 10**9


def _epoch_seconds(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number >= 10**15:
        return number // 10**9
    if number >= 10**12:
        return number // 1000
    return number


def _as_int(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number


def _as_nonneg(value, default=None):
    number = _as_int(value, default)
    if number is None or number < 0:
        return default
    return number


def _loads(text, default=None):
    if not isinstance(text, str):
        return default if default is not None else {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return default if default is not None else {}
    return value


def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        parsed = _loads(value, [])
        return parsed if isinstance(parsed, list) else []
    return []


# ---------------------------------------------------------------------------
# read-only sqlite helpers (never create a database)
# ---------------------------------------------------------------------------


def _connect(path):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        connection = sqlite3.connect(
            "file:" + quote(str(path), safe="/") + "?mode=ro",
            uri=True,
            timeout=5,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        return connection
    except sqlite3.Error:
        return None


def _tables(connection):
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    except sqlite3.Error:
        return set()


def _read(path, sql, params=()):
    connection = _connect(path)
    if connection is None:
        return []
    try:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# policy.json — the independent local review / cost policy
# ---------------------------------------------------------------------------

POLICY_FILE = "policy.json"

POLICY_DEFAULTS = {
    "review_timeout": 900,
    "auto_review": True,
    "task_cost_limit_micros": 0,
    "price_input": "0",
    "price_cached": "0",
    "price_output": "0",
}

POLICY_FIELDS = [
    {
        "key": "review_timeout",
        "type": "integer",
        "min": 1,
        "max": 86400,
        "unit": "seconds",
        "default": 900,
        "label": "主控复核等待时限（秒）",
        "description": "主控复核事件等待超过此值即按超时处理，保留进度并释放资源；只约束本机。",
    },
    {
        "key": "auto_review",
        "type": "boolean",
        "default": True,
        "label": "自动复核",
        "description": "允许主控 Codex 自动领取并回复阶段复核事件；不发放授权，也不替代本人决定。",
    },
    {
        "key": "task_cost_limit_micros",
        "type": "integer",
        "min": 0,
        "max": 1000000000000,
        "unit": "micros (1 USD = 1,000,000)",
        "default": 0,
        "label": "单任务本地费用上限（micros）",
        "description": "只约束本机预算，0 表示未设上限；不改变平台授权或额度。",
    },
    {
        "key": "price_input",
        "type": "decimal",
        "min": 0,
        "max": 1000000,
        "unit": "USD per 1M tokens",
        "default": "0",
        "label": "输入单价（USD / 百万 token）",
        "description": "未定价时留 0：估算会显示未知，不会编造金额。",
    },
    {
        "key": "price_cached",
        "type": "decimal",
        "min": 0,
        "max": 1000000,
        "unit": "USD per 1M tokens",
        "default": "0",
        "label": "缓存输入单价（USD / 百万 token）",
        "description": "缓存命中的输入 token 单价。",
    },
    {
        "key": "price_output",
        "type": "decimal",
        "min": 0,
        "max": 1000000,
        "unit": "USD per 1M tokens",
        "default": "0",
        "label": "输出单价（USD / 百万 token）",
        "description": "输出 token 单价。",
    },
]

POLICY_SCHEMA = {
    "version": 1,
    "file": POLICY_FILE,
    "fields": POLICY_FIELDS,
    "defaults": POLICY_DEFAULTS,
}

_POLICY_KEYS = frozenset(POLICY_DEFAULTS)


def _decimal_value(value):
    if isinstance(value, bool):
        raise ValueError("费率必须是数字。")
    if isinstance(value, Decimal):
        candidate = value
    elif isinstance(value, (int, float)):
        candidate = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("费率不能为空。")
        try:
            candidate = Decimal(text)
        except InvalidOperation:
            raise ValueError("费率必须是数字。") from None
    else:
        raise ValueError("费率必须是数字。")
    if not candidate.is_finite():
        raise ValueError("费率必须是有限数字。")
    if candidate < 0:
        raise ValueError("费率不能为负数。")
    if candidate > Decimal(1000000):
        raise ValueError("费率超出上限 1000000。")
    if candidate and candidate.as_tuple().exponent < -12:
        raise ValueError("费率最多保留 12 位小数。")
    # Store a stable, non-scientific decimal text.
    text = format(candidate.normalize(), "f")
    return "0" if text in ("-0", "-0.0") else text


def _validate_policy(values):
    if not isinstance(values, dict):
        raise ValueError("规则必须是 JSON 对象。")
    extra = sorted(set(values) - _POLICY_KEYS)
    if extra:
        raise ValueError("未知规则字段：" + "、".join(extra)[:80])
    out = dict(POLICY_DEFAULTS)
    for key in ("review_timeout", "auto_review", "task_cost_limit_micros"):
        if key not in values:
            continue
        value = values[key]
        if key == "auto_review":
            if not isinstance(value, bool):
                raise ValueError("auto_review 必须是布尔值。")
            out[key] = value
        elif key == "review_timeout":
            number = _as_int(value)
            if isinstance(value, bool) or number is None or number < 1 or number > 86400:
                raise ValueError("review_timeout 必须是 1–86400 的整数秒。")
            out[key] = number
        else:
            number = _as_int(value)
            if isinstance(value, bool) or number is None or number < 0 or number > 10**12:
                raise ValueError("task_cost_limit_micros 必须是 0–1000000000000 的整数。")
            out[key] = number
    for key in ("price_input", "price_cached", "price_output"):
        if key in values:
            out[key] = _decimal_value(values[key])
    return out


def _policy_path(conf):
    return Path(conf) / POLICY_FILE


def _read_policy_state(conf):
    path = _policy_path(conf)
    state = {
        "schema": "relay-policy-v1",
        "path": str(path),
        "exists": path.is_file(),
        "valid": True,
        "values": dict(POLICY_DEFAULTS),
        "error": None,
        "updated_at": None,
    }
    if not path.is_file():
        return state
    try:
        state["updated_at"] = int(path.stat().st_mtime)
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state["valid"] = False
        state["error"] = "policy.json 无法解析，已使用默认值。"
        return state
    try:
        values = _validate_policy(raw)
    except ValueError as exc:
        state["valid"] = False
        state["error"] = str(exc)
        return state
    state["values"] = values
    return state


def policy_view(conf):
    """Return the current policy plus the field schema (no secrets)."""
    state = _read_policy_state(conf)
    import hashlib
    state["version"]=hashlib.sha256(json.dumps([state["exists"],state["values"]],sort_keys=True).encode()).hexdigest()
    return {
        **state,
        "fields": POLICY_FIELDS,
        "defaults": dict(POLICY_DEFAULTS),
        "field_schema": POLICY_SCHEMA,
    }


def read_policy(conf):
    """The plain values (defaults when the file is missing)."""
    return _read_policy_state(conf)["values"]


def save_policy(conf, values, version=None):
    """Validate and atomically save policy.json; returns the current view."""
    if not isinstance(values, dict):
        raise ValueError("规则必须是 JSON 对象。")
    if version is not None and version!=policy_view(conf)["version"]:
        raise ValueError("复核和费用规则已变更，请刷新后重试。")
    current = _read_policy_state(conf)
    if current["exists"] and not current["valid"]:
        raise ValueError("现有 policy.json 无法解析，请先修正或删除后再保存。")
    merged = dict(current["values"])
    merged.update(values)
    clean = _validate_policy(merged)
    directory = Path(conf)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ValueError("配置目录不可写。") from None
    path = _policy_path(conf)
    payload = json.dumps(clean, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    _atomic_text(path, payload)
    return {"saved": True, **policy_view(conf)}


def _atomic_text(path, text, mode=0o600):
    path = Path(path)
    handle = None
    temp_path = None
    try:
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(path.parent), prefix=path.name + ".", delete=False
        )
        temp_path = handle.name
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if handle is not None:
            handle.close()
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _policy_price(conf):
    """Build a quota.estimate_cost price mapping from policy, or None."""
    values = read_policy(conf)
    try:
        numbers = [Decimal(str(values[k])) for k in ("price_input", "price_cached", "price_output")]
    except (InvalidOperation, KeyError):
        return None
    if all(number == 0 for number in numbers):
        return None
    return {
        "input_per_mtok": str(values["price_input"]),
        "cached_input_per_mtok": str(values["price_cached"]),
        "output_per_mtok": str(values["price_output"]),
        "currency": "USD",
        "price_version": "policy@1",
        "provider": "policy",
        "model": "policy",
    }


# ---------------------------------------------------------------------------
# account snapshot / local usage / charges helpers
# ---------------------------------------------------------------------------


def _account_view(state):
    """The whitelisted account snapshot from a webstate snapshot or meta."""
    if isinstance(state, dict) and isinstance(state.get("account"), dict):
        return state["account"]
    return None


def _freshness(account, now_dt):
    if not isinstance(account, dict) or not account:
        return {"state": "missing", "label": "暂无快照", "age_seconds": None}
    if account.get("ok") is False:
        return {
            "state": "failed",
            "label": "采集失败",
            "age_seconds": None,
            "error": account.get("error"),
        }
    observed = _as_datetime(account.get("observed_at"))
    if observed is None:
        return {"state": "invalid", "label": "快照时间无效", "age_seconds": None}
    age = (now_dt - observed).total_seconds()
    if age < -120:
        return {"state": "invalid", "label": "快照时间来自未来", "age_seconds": int(age)}
    if age > 120:
        return {"state": "stale", "label": "快照过期", "age_seconds": int(age)}
    return {"state": "fresh", "label": "快照有效", "age_seconds": max(0, int(age))}


def _day_bounds_ns(day_text):
    """Beijing calendar day -> [start_ns, end_ns) in nanoseconds."""
    try:
        parsed = datetime.strptime(day_text, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    start = datetime(parsed.year, parsed.month, parsed.day, tzinfo=SHANGHAI)
    end = start + timedelta(days=1)
    return int(start.timestamp()) * 10**9, int(end.timestamp()) * 10**9


def _ns_where_time(column, start_ns, end_ns):
    """Where fragment matching both ns and legacy second timestamps."""
    start_s, end_s = start_ns // 10**9, end_ns // 10**9
    return (
        "(({c} >= ? AND {c} < ?) OR ({c} >= ? AND {c} < ?))".format(c=column),
        [start_ns, end_ns, start_s, end_s],
    )


def _request_rows_for_day(root, day_text):
    jobs = Path(root) / "jobs.db"
    bounds = _day_bounds_ns(day_text)
    if bounds is None:
        return []
    sql = (
        "SELECT request_id, session_id, ordinal, turn_id, started_at, ended_at, "
        "duration_ms, terminal, upstream_status, local_status, usage_verified, "
        "input_tokens, output_tokens, total_tokens, cached_input_tokens, "
        "reasoning_tokens, response_id, upstream_request_id, error_id, meta "
        "FROM ledger_requests WHERE " + _ns_where_time("started_at", *bounds)[0] +
        " ORDER BY started_at ASC"
    )
    rows = _read(jobs, sql, _ns_where_time("started_at", *bounds)[1])
    for row in rows:
        meta = _loads(row.get("meta"), {})
        row["model"] = meta.get("model") if isinstance(meta, dict) else None
        row["provider"] = meta.get("provider") if isinstance(meta, dict) else None
    return rows


def _active_charges(root):
    """Best (highest-version) non-void charge per source_id, mirrors net_charge."""
    rows = _read(
        Path(root) / "jobs.db",
        "SELECT charge_id, source_id, version, request_id, session_id, kind, "
        "amount_micros, currency, state, confidence, observed_at, recorded_at "
        "FROM ledger_charges ORDER BY rowid",
    )
    top = {}
    for row in rows:
        source = row.get("source_id") or row.get("charge_id")
        version = _as_int(row.get("version"), 1) or 1
        current = top.get(source)
        if current is None or version >= (_as_int(current.get("version"), 1) or 1):
            top[source] = row
    return [row for row in top.values() if row.get("state") != "void"]


def _estimate(row, fallback):
    from . import quota
    meta = row.get("meta")
    if isinstance(meta, str):
        meta = _loads(meta)
    if not isinstance(meta, dict):
        meta = {}
    if "estimated_micros" in meta:
        amount = _as_nonneg(meta["estimated_micros"])
        return {"amount_micros":amount, "status":"unknown" if amount is None else "full_estimate"}
    return quota.estimate_cost(row, meta.get("price",fallback))


def _cost_summary(requests, charges, price):
    """Estimate each request's cost; return aggregate + unknown count."""
    by_request_charge = {}
    for charge in charges:
        request_id = charge.get("request_id")
        if request_id:
            by_request_charge[request_id] = by_request_charge.get(request_id, 0) + _as_int(
                charge.get("amount_micros"), 0
            )

    from . import quota

    estimated = 0
    actual = 0
    unknown = 0
    unknown_ids = []
    for row in requests:
        request_id = row.get("request_id")
        charged = by_request_charge.get(request_id)
        if charged is not None:
            actual += charged
            continue
        result = _estimate(row, price)
        if result.get("status") == "full_estimate" and result.get("amount_micros") is not None:
            estimated += int(result["amount_micros"])
        else:
            unknown += 1
            if request_id:
                unknown_ids.append(request_id)
    return {
        "estimated_micros": estimated,
        "charged_micros": actual,
        "unknown_count": unknown,
        "unknown_request_ids": unknown_ids[:20],
        "total_known_micros": estimated + actual,
        "has_price": price is not None,
    }


def _today_stats(root, conf, now_dt):
    from . import quota

    day_text = quota.beijing_date(now_dt)
    requests = _request_rows_for_day(root, day_text)
    usage = quota.usage_summary(requests)
    cost = _cost_summary(requests, _active_charges(root), _policy_price(conf))
    return {
        "date": day_text,
        "requests": len(requests),
        "usage": usage,
        "cost": cost,
        "unknown_count": cost["unknown_count"],
    }


# ---------------------------------------------------------------------------
# session listing and detail
# ---------------------------------------------------------------------------


def _like(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _safe_page(value, default=1, low=1, high=10**6):
    number = _as_int(value, default)
    if number is None:
        number = default
    return max(low, min(high, number))


def _session_search_where(q, day):
    where = []
    args = []
    if q:
        pattern = _like(q)
        where.append(
            "(s.session_id LIKE ? ESCAPE '\\' OR s.source_id LIKE ? ESCAPE '\\' "
            "OR s.run LIKE ? ESCAPE '\\' OR s.task LIKE ? ESCAPE '\\' "
            "OR s.thread_id LIKE ? ESCAPE '\\' OR s.platform_session_id LIKE ? ESCAPE '\\' "
            "OR s.state LIKE ? ESCAPE '\\' OR s.reason LIKE ? ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM ledger_requests r WHERE r.session_id = s.session_id "
            "AND (r.request_id LIKE ? ESCAPE '\\' OR r.response_id LIKE ? ESCAPE '\\' "
            "OR r.upstream_request_id LIKE ? ESCAPE '\\' OR r.meta LIKE ? ESCAPE '\\')) "
            "OR EXISTS (SELECT 1 FROM ledger_errors e WHERE e.session_id = s.session_id "
            "AND (e.error_id LIKE ? ESCAPE '\\' OR e.code LIKE ? ESCAPE '\\' "
            "OR e.message LIKE ? ESCAPE '\\' OR e.action LIKE ? ESCAPE '\\')) "
            "OR EXISTS (SELECT 1 FROM ledger_judgments j WHERE j.session_id = s.session_id "
            "AND (j.result LIKE ? ESCAPE '\\' OR j.reason LIKE ? ESCAPE '\\')))"
        )
        args.extend([pattern] * 18)
    if day:
        bounds = _day_bounds_ns(day)
        if bounds is not None:
            fragment, time_args = _ns_where_time("s.started_at", *bounds)
            where.append(fragment)
            args.extend(time_args)
    return (" WHERE " + " AND ".join(where)) if where else "", args


def _enrich_sessions(root, sessions):
    """Attach request/token/judgment/coordination summaries to session rows."""
    from . import quota

    if not sessions:
        return []
    ids = [row["session_id"] for row in sessions if row.get("session_id")]
    sync_states = _judgment_sync_states(root, ids)
    audits = reasoning.audits(root, ids)
    marks = ",".join("?" for _ in ids)
    jobs = Path(root) / "jobs.db"
    req_rows = _read(
        jobs,
        "SELECT request_id, session_id, sent, delivered, upstream_status, local_status, terminal, usage_verified, input_tokens, "
        "output_tokens, total_tokens, cached_input_tokens, reasoning_tokens, meta "
        "FROM ledger_requests WHERE session_id IN (" + marks + ")",
        ids,
    )
    by_session_requests = {}
    models = {}
    for row in req_rows:
        by_session_requests.setdefault(row["session_id"], []).append(row)
        meta = _loads(row.get("meta"), {})
        if isinstance(meta, dict) and meta.get("model"):
            models.setdefault(row["session_id"], set()).add(str(meta.get("model")))

    error_counts = {}
    for row in _read(
        jobs,
        "SELECT session_id, COUNT(*) AS n FROM ledger_errors WHERE session_id IN ("
        + marks + ") GROUP BY session_id",
        ids,
    ):
        error_counts[row["session_id"]] = int(row["n"])

    judgments = {}
    for row in _read(
        jobs,
        "SELECT session_id, result, passed, reason, state, at, version "
        "FROM ledger_judgments WHERE session_id IN (" + marks + ") ORDER BY rowid",
        ids,
    ):
        current = judgments.get(row["session_id"])
        if current is None or (row.get("version") or 0) >= (current.get("version") or 0):
            judgments[row["session_id"]] = row

    stage_counts = {}
    for row in _read(
        jobs,
        "SELECT session_id, stage, status, COUNT(*) AS n FROM coord_stages "
        "WHERE session_id IN (" + marks + ") GROUP BY session_id, stage, status",
        ids,
    ):
        bucket = stage_counts.setdefault(row["session_id"], {"delivered": 0, "total": 0})
        bucket["total"] += int(row["n"])
        if row["status"] == "delivered" and row["stage"] in ("dispatch", "review"):
            bucket["delivered"] += int(row["n"])

    human_counts = {}
    for row in _read(
        jobs,
        "SELECT session_id, COUNT(*) AS n FROM ledger_events "
        "WHERE kind IN ('human_input') AND session_id IN (" + marks + ") GROUP BY session_id",
        ids,
    ):
        human_counts[row["session_id"]] = int(row["n"])

    out = []
    for session in sessions:
        sid = session["session_id"]
        rows = by_session_requests.get(sid, [])
        usage = quota.usage_summary(rows)
        judgment = judgments.get(sid)
        item = dict(session)
        item.update(
            {
                "requests": len(rows),
                "assessment": allocation.summary(session, rows),
                "reasoning_integrity": reasoning.summary(session, rows, audits.get(sid)),
                "usage": usage,
                "errors": error_counts.get(sid, 0),
                "models": sorted(models.get(sid, set()))[:8],
                "judgment": None
                if judgment is None
                else {
                    "result": judgment.get("result"),
                    "passed": judgment.get("passed"),
                    "reason": judgment.get("reason"),
                    "state": judgment.get("state"),
                    "at": judgment.get("at"),
                },
                "auto": {
                    "delivered": stage_counts.get(sid, {}).get("delivered", 0),
                    "expected": 2,
                },
                "human_replies": human_counts.get(sid, 0),
                "judgment_sync": sync_states.get(sid),
            }
        )
        out.append(item)
    return out


def daily_summary(root, days=14, now=None):
    """Per-day aggregates (Beijing dates), with unknown counts kept apart."""
    from . import quota

    now_dt = _now_dt(now)
    try:
        days = max(1, min(90, int(days)))
    except (TypeError, ValueError):
        days = 14
    today = now_dt.astimezone(SHANGHAI).date()
    first = today - timedelta(days=days - 1)
    rows = _read(
        Path(root) / "jobs.db",
        "SELECT session_id, started_at, recorded_at FROM ledger_sessions "
        "ORDER BY COALESCE(started_at, recorded_at) DESC LIMIT 5000",
    )
    reqs = _read(
        Path(root) / "jobs.db",
        "SELECT request_id, session_id, started_at, usage_verified, input_tokens, "
        "output_tokens, total_tokens, cached_input_tokens, reasoning_tokens, meta "
        "FROM ledger_requests ORDER BY started_at DESC LIMIT 5000",
    )
    buckets = {}

    def bucket_for(dt):
        day = dt.astimezone(SHANGHAI).date() if isinstance(dt, datetime) else None
        if day is None or day < first or day > today:
            return None
        key = day.isoformat()
        return buckets.setdefault(
            key,
            {"day": key, "sessions": 0, "requests": 0, "tokens": 0, "no_usage": 0,
             "unknown": 0, "errors": 0},
        )

    for row in rows:
        when = _as_datetime(row.get("started_at") or row.get("recorded_at"))
        bucket = bucket_for(when)
        if bucket is not None:
            bucket["sessions"] += 1

    for row in reqs:
        when = _as_datetime(row.get("started_at"))
        bucket = bucket_for(when)
        if bucket is None:
            continue
        bucket["requests"] += 1
        covered = bool(row.get("usage_verified")) and row.get("total_tokens") is not None
        if covered:
            bucket["tokens"] += _as_nonneg(row.get("total_tokens"), 0) or 0
        else:
            bucket["no_usage"] += 1
            bucket["unknown"] += 1

    out = []
    for key in sorted(buckets, reverse=True):
        out.append(buckets[key])
    return out


def sessions_page(root, q="", page=1, size=20, day=None):
    """Paginated, searchable session history (plus per-day rollup)."""
    from . import quota  # noqa: F401  (usage_summary lives here)

    size = _safe_page(size, 20, 1, 100)
    page = _safe_page(page, 1, 1, 10**6)
    q_text = q.strip()[:200] if isinstance(q, str) else ""
    day_text = day.strip() if isinstance(day, str) and day.strip() else None
    if day_text is not None and _day_bounds_ns(day_text) is None:
        raise ValueError("日期格式应为 YYYY-MM-DD。")

    where, args = _session_search_where(q_text, day_text)
    jobs = Path(root) / "jobs.db"
    total_rows = _read(jobs, "SELECT COUNT(*) AS n FROM ledger_sessions s" + where, args)
    total = int(total_rows[0]["n"]) if total_rows else 0
    rows = _read(
        jobs,
        "SELECT s.session_id, s.source_id, s.run, s.task, s.ordinal, s.predecessor_id, "
        "s.thread_id, s.platform_session_id, s.judgment_id, s.state, s.reason, "
        "s.handoff_reason, s.local_status, s.platform_status, s.recorded_at, "
        "s.started_at, s.ended_at, s.judged_at, s.meta "
        "FROM ledger_sessions s" + where +
        " ORDER BY COALESCE(s.started_at, s.recorded_at) DESC, s.rowid DESC LIMIT ? OFFSET ?",
        args + [size, (page - 1) * size],
    )
    items = _enrich_sessions(root, rows)
    pages = max(1, (total + size - 1) // size) if total else 1
    return {
        "schema": "relay-sessions-page-v1",
        "q": q_text,
        "day": day_text,
        "page": page,
        "size": size,
        "total": total,
        "pages": pages,
        "sessions": items,
        "days": daily_summary(root, 14),
    }


def _find_session(root, ident):
    if not isinstance(ident, str) or not ident.strip():
        return None
    ident = ident.strip()[:200]
    jobs = Path(root) / "jobs.db"
    row = _read(jobs, "SELECT session_id FROM ledger_sessions WHERE session_id=?", [ident])
    if row:
        return row[0]["session_id"]
    for sql in (
        "SELECT session_id FROM ledger_requests WHERE request_id=? OR response_id=? "
        "OR upstream_request_id=? ORDER BY rowid DESC LIMIT 1",
        "SELECT session_id FROM ledger_errors WHERE error_id=? OR source_id=? LIMIT 1",
        "SELECT session_id FROM ledger_sessions WHERE source_id=? OR thread_id=? "
        "OR platform_session_id=? LIMIT 1",
    ):
        params = [ident, ident, ident] if "?" in sql and sql.count("?") == 3 else [ident, ident]
        found = _read(jobs, sql, params)
        if found and found[0].get("session_id"):
            return found[0]["session_id"]
    return None


def _attachment_view(root, session_id, now_ts):
    folder = Path(root) / "vision" / "attachments" / session_id
    if not folder.is_dir():
        return []
    out = []
    try:
        paths = sorted(folder.glob("img_*.json"))
    except OSError:
        return []
    for path in paths[:200]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        expires = _as_int(value.get("expires_at"), 0) or 0
        out.append(
            {
                "attachment_id": value.get("attachment_id"),
                "name": value.get("name"),
                "format": value.get("format"),
                "width": value.get("width"),
                "height": value.get("height"),
                "processed_width": value.get("processed_width"),
                "processed_height": value.get("processed_height"),
                "bytes": value.get("original_size"),
                "created_at": value.get("created_at"),
                "expires_at": expires,
                "expired": bool(expires and expires <= now_ts),
            }
        )
    return out


def _vision_calls(root, session_id):
    path = Path(root) / "vision" / "vision.sqlite3"
    rows = _read(
        path,
        "SELECT call_id, session_id, run, task, profile_id, model, at_ns, day, state, "
        "status, error_code, input_tokens, output_tokens, total_tokens, cost_micros, "
        "images, tiles, response FROM calls WHERE session_id=? ORDER BY at_ns DESC LIMIT 200",
        [session_id],
    )
    for row in rows:
        result = _loads(row.pop("response"), {})
        if not result.get("usage_verified", bool(row["total_tokens"])):
            for k in ("total_tokens", "input_tokens", "output_tokens"):
                row[k] = None
        if row["state"] != "done" or result.get("cost_micros") is None:
            row["cost_micros"] = None
    stats = {
        "unknown_costs": sum(r["cost_micros"] is None for r in rows),
        "unknown_usage": sum(r["total_tokens"] is None for r in rows),
        "calls": len(rows),
        "done": sum(1 for row in rows if row.get("state") == "done"),
        "input_tokens": sum(_as_nonneg(row.get("input_tokens"), 0) for row in rows),
        "output_tokens": sum(_as_nonneg(row.get("output_tokens"), 0) for row in rows),
        "total_tokens": sum(_as_nonneg(row.get("total_tokens"), 0) for row in rows),
        "cost_micros": sum(_as_nonneg(row.get("cost_micros"), 0) for row in rows),
    }
    return rows, stats


def _provider_breakdown(request_rows, price, charges, vision_rows):
    """Split text cost by request provider and vision cost by profile."""
    from . import quota

    text = {}
    for row in request_rows:
        name = row.get("provider") or "text"
        bucket = text.setdefault(name, {"provider": name, "requests": 0, "tokens": 0,
                                          "estimated_micros": 0, "charged_micros": 0,
                                          "unknown": 0})
        bucket["requests"] += 1
        bucket["tokens"] += _as_nonneg(row.get("total_tokens"), 0) or 0
        cost = _cost_summary([row], charges, price)
        bucket["estimated_micros"] += cost["estimated_micros"]
        bucket["charged_micros"] += cost["charged_micros"]
        bucket["unknown"] += cost["unknown_count"]

    vision = {}
    for row in vision_rows:
        name = row.get("profile_id") or "vision"
        bucket = vision.setdefault(name, {"provider": "vision:" + name, "calls": 0,
                                            "tokens": 0, "cost_micros": 0, "unknown": 0, "errors": 0})
        bucket["calls"] += 1
        bucket["unknown"] += int(row.get("cost_micros") is None)
        bucket["tokens"] += _as_nonneg(row.get("total_tokens"), 0) or 0
        bucket["cost_micros"] += _as_nonneg(row.get("cost_micros"), 0) or 0
        if row.get("error_code"):
            bucket["errors"] += 1

    return {
        "text": list(text.values()),
        "vision": list(vision.values()),
    }


_RETENTION_STATES = frozenset(("active", "retained", "expired", "cleanup_pending", "unavailable"))


def _retention_summary(root, session_id):
    """Allow only the three non-sensitive lifecycle fields in session details."""
    from . import retention
    try:
        status = retention.public_status(root, session_id)
    except Exception:
        return {"state": "unavailable", "expires_at": None, "has_history": False}
    if status is None:
        return None
    if not isinstance(status, dict):
        return {"state": "unavailable", "expires_at": None, "has_history": False}
    state = status.get("state")
    if not isinstance(state, str) or state not in _RETENTION_STATES:
        state = "unavailable"
    expires_at = status.get("expires_at")
    if type(expires_at) is not int or not 0 <= expires_at <= 253402300799:
        expires_at = None
    has_history = state == 'retained' and status.get("has_history") is True
    return {"state": state, "expires_at": expires_at, "has_history": has_history}


_JUDGMENT_SYNC_STATES = frozenset((
    "pending", "unmatched", "ambiguous", "error", "expired",
    "passed", "failed", "excluded",
))
_JUDGMENT_PHASES = ("check", "cooling", "confirmation", "unused", "delivered", "confirmed")
_JUDGMENT_SYNC_TS_MAX = 253402300799


def _judgment_module():
    """Load the optional judgment reader; old installs have no such module."""
    import importlib

    try:
        return importlib.import_module(".judgment", __package__)
    except Exception:
        return None


def _judgment_sync_int(value, maximum=_JUDGMENT_SYNC_TS_MAX):
    if type(value) is int and 0 <= value <= maximum:
        return value
    return None


def _judgment_sync_view(value):
    """Copy only the fixed judgment_sync contract fields (never echo extras)."""
    if not isinstance(value, dict):
        return None
    state = value.get("state")
    if not isinstance(state, str) or state not in _JUDGMENT_SYNC_STATES:
        return None
    match = value.get("match")
    if match not in ("minute_turns", "settlement_turns"):
        match = None
    reason = value.get("reason")
    if not isinstance(reason, str):
        reason = ""
    phase = value.get("phase")
    hint = value.get("candidate")
    extra = {}
    if state == 'unmatched' and type(hint) is dict:
        clean = {k: _judgment_sync_int(hint.get(k), limit) for k, limit in (
            ('recorded_at', _JUDGMENT_SYNC_TS_MAX), ('replies', 9999), ('expected', 9999))}
        if None not in clean.values() and clean['replies'] < clean['expected']:
            extra['candidate'] = clean
    return {
        **extra,
        "state": state,
        "checked_at": _judgment_sync_int(value.get("checked_at")),
        "recorded_at": _judgment_sync_int(value.get("recorded_at")),
        "settled_at": _judgment_sync_int(value.get("settled_at")),
        "phase": phase if phase in _JUDGMENT_PHASES else "",
        "user_turns": _judgment_sync_int(value.get("user_turns"), 9999),
        "assistant_turns": _judgment_sync_int(value.get("assistant_turns"), 9999),
        "match": match,
        "reason": reason[:300],
    }


def _judgment_sync_states(root, session_ids):
    """One batched optional read for a session list page or one detail."""
    ids = [sid for sid in session_ids if isinstance(sid, str) and sid]
    if not ids:
        return {}
    module = _judgment_module()
    if module is None:
        return {}
    try:
        raw = module.public_states(root, ids)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    states = {}
    for sid in ids:
        view = _judgment_sync_view(raw.get(sid))
        if view is not None:
            states[sid] = view
    return states


def _platform_judged(session, judgment, judgment_sync):
    """True only for a real qualified/failed verdict; excluded is neither."""
    if judgment_sync is not None:
        return judgment_sync.get("state") in ("passed", "failed")
    if isinstance(judgment, dict) and judgment.get("state") == "excluded":
        return False
    if session.get("platform_status") == "excluded":
        return False
    return bool(
        judgment
        and session.get("platform_status") not in ("", "pending", "pending_sync")
    )


_JUDGMENT_WAITING = frozenset(("pending", "unmatched", "ambiguous", "error"))


def _judgment_pending_rows(root, limit=50):
    """Bounded current pending states from the optional judgment controller."""
    module = _judgment_module()
    if module is None:
        return []
    try:
        rows = module.pending_rows(root, limit=limit)
    except Exception:
        return []
    if not isinstance(rows, (list, tuple)):
        return []
    out = []
    for row in rows[:max(1, min(int(limit), 50))]:
        if not isinstance(row, dict):
            continue
        sid = row.get("session_id")
        state = row.get("state")
        if (not isinstance(sid, str) or not sid
                or not isinstance(state, str) or state not in _JUDGMENT_WAITING):
            continue
        checked_at = _judgment_sync_int(row.get("checked_at"))
        out.append({"session_id": sid, "state": state, "checked_at": checked_at})
    return out


def _legacy_pending_judgments(root):
    """Latest version per source only; a concluded row is never relearned."""
    return _read(
        Path(root) / "jobs.db",
        "SELECT j.judgment_id, j.source_id, j.version, j.session_id, j.result, "
        "j.passed, j.reason, j.state, j.at FROM ledger_judgments j "
        "WHERE j.passed IS NULL "
        "AND j.state NOT IN ('withdrawn','void','inactive','excluded','expired') "
        "AND COALESCE(j.result,'') NOT IN ('excluded','passed','failed') "
        "AND j.version = (SELECT MAX(k.version) FROM ledger_judgments k "
        "WHERE k.source_id = j.source_id) "
        "ORDER BY j.at DESC LIMIT 50",
    )


def _merge_pending_judgments(root):
    """Merge current controller rows over legacy pending, one entry per session."""
    merged = []
    seen = set()
    current = _judgment_pending_rows(root, 50)
    for row in current:
        sid = row["session_id"]
        if sid not in seen:
            seen.add(sid)
            merged.append(row)
    legacy = _legacy_pending_judgments(root)
    legacy_ids = [row.get("session_id") for row in legacy if row.get("session_id")]
    current_states = _judgment_sync_states(root, legacy_ids) if legacy_ids else {}
    for row in legacy:
        sid = row.get("session_id")
        if sid and sid in seen:
            continue
        # A session with a recorded conclusion (passed/failed/excluded) or a
        # current non-pending state must not resurface through an old row.
        if sid and sid in current_states:
            continue
        if sid:
            seen.add(sid)
        merged.append(row)
    return merged[:50]


def session_detail(root, ident, limit=200, conf=None):
    """Everything the console shows for one session (and resolved IDs)."""
    from . import quota

    limit = _safe_page(limit, 200, 1, 500)
    session_id = _find_session(root, ident)
    if session_id is None:
        return {"schema": "relay-session-detail-v1", "found": False,
                "query": str(ident)[:200], "judgment_sync": None}
    jobs = Path(root) / "jobs.db"
    rows = _read(jobs, "SELECT * FROM ledger_sessions WHERE session_id=?", [session_id])
    if not rows:
        return {"schema": "relay-session-detail-v1", "found": False,
                "query": str(ident)[:200], "judgment_sync": None}
    session = rows[0]
    requests = _read(
        jobs,
        "SELECT request_id, source_id, session_id, ordinal, turn_id, started_at, ended_at, "
        "duration_ms, sent, delivered, has_output, upstream_status, local_status, terminal, "
        "upstream_request_id, response_id, error_id, usage_source, usage_verified, "
        "input_tokens, output_tokens, total_tokens, cached_input_tokens, reasoning_tokens, meta "
        "FROM ledger_requests WHERE session_id=? ORDER BY ordinal ASC, rowid ASC LIMIT ?",
        [session_id, limit],
    )
    for row in requests:
        meta = _loads(row.get("meta"), {})
        row["model"] = meta.get("model") if isinstance(meta, dict) else None
        row["provider"] = meta.get("provider") if isinstance(meta, dict) else None
    return _detail_payload(root, session, requests, _active_charges(root),
                           _policy_price(conf or DEFAULT_CONF), limit)


def _detail_payload(root, session, requests, charges, price, limit):
    from . import quota

    for row in requests:
        row["cost"] = _estimate(row, price)

    session_id = session["session_id"]
    jobs = Path(root) / "jobs.db"
    events = _read(
        jobs,
        "SELECT event_id, session_id, request_id, kind, seq, at, actor, outcome, summary, meta "
        "FROM ledger_events WHERE session_id=? ORDER BY seq ASC, rowid ASC LIMIT ?",
        [session_id, limit],
    )
    errors = _read(
        jobs,
        "SELECT error_id, session_id, request_id, stage, code, message, evidence, confidence, "
        "action, retryable, resolution, at FROM ledger_errors WHERE session_id=? "
        "ORDER BY at DESC LIMIT ?",
        [session_id, limit],
    )
    judgments = _read(
        jobs,
        "SELECT judgment_id, source_id, version, session_id, result, passed, reason, state, at "
        "FROM ledger_judgments WHERE session_id=? ORDER BY at DESC, version DESC LIMIT ?",
        [session_id, limit],
    )
    session_charges = [row for row in charges if row.get("session_id") == session_id]
    stages = _read(
        jobs,
        "SELECT * FROM coord_stages WHERE session_id=? ORDER BY created_at ASC, rowid ASC LIMIT ?",
        [session_id, limit],
    )
    for stage in stages:
        evidence = _loads(stage.pop("evidence_json", None), {})
        stage["evidence"] = evidence if isinstance(evidence, (dict, list)) else {}
    messages = _read(
        jobs,
        "SELECT message_id, stage_id, run, task, session_id, stage, actor, state, detail, "
        "thread_id, created_at, sent_at, delivered_at, failed_at FROM coord_messages "
        "WHERE session_id=? ORDER BY created_at ASC LIMIT ?",
        [session_id, limit],
    )
    successors = _read(
        jobs,
        "SELECT successor_session_id FROM coord_successors WHERE predecessor_session_id=?",
        [session_id],
    )
    now_ts = int(time.time())
    attachments = _attachment_view(root, session_id, now_ts)
    vision_rows, vision_stats = _vision_calls(root, session_id)

    usage = quota.usage_summary(requests)
    cost = _cost_summary(requests, charges, price)
    delivered = sum(
        1 for stage in stages
        if stage.get("stage") in ("dispatch", "review") and stage.get("status") == "delivered"
    )
    count = _read(jobs, "SELECT COUNT(*) AS n FROM ledger_events WHERE session_id=? AND kind='human_input'",[session_id])
    human_events = count[0]["n"] if count else 0
    judgment = judgments[0] if judgments else None
    judgment_sync = _judgment_sync_states(root, [session_id]).get(session_id)

    return {
        "schema": "relay-session-detail-v1",
        "found": True,
        "session": session,
        "assessment": allocation.summary(session,requests),
        "reasoning_integrity": reasoning.summary(session,requests,reasoning.audits(root,[session_id]).get(session_id)),
        "handoff": allocation.handoff_view(requests),
        "context": {
            "run": session.get("run"),
            "task": session.get("task"),
            "ordinal": session.get("ordinal"),
            "predecessor_id": session.get("predecessor_id"),
            "successors": [row["successor_session_id"] for row in successors],
            "thread_id": session.get("thread_id"),
            "platform_session_id": session.get("platform_session_id"),
        },
        "usage": usage,
        "cost": cost,
        "requests": requests,
        "timeline": events,
        "errors": errors,
        "charges": session_charges,
        "judgments": judgments,
        "stages": stages,
        "messages": messages,
        "attachments": attachments,
        "vision_calls": vision_rows,
        "vision_stats": vision_stats,
        "providers": _provider_breakdown(requests, price, charges, vision_rows),
        "interventions": {
            "auto_expected": 2,
            "auto_delivered": delivered,
            "human_replies": human_events,
            "platform_judged": _platform_judged(session, judgment, judgment_sync),
        },
        "judgment": judgment,
        "judgment_sync": judgment_sync,
        "retention": _retention_summary(root, session_id),
        "notices": _notice_feed(root, session_id),
    }


# ---------------------------------------------------------------------------
# todos / anomalies
# ---------------------------------------------------------------------------


def _notice_feed(root, session_id=None):
    # Never expose the internal metadata blob or the acknowledgement actor.
    from . import notices
    where, args = (' WHERE session_id=?', (session_id,)) if session_id else ('', ())
    rows = _read(Path(root)/'jobs.db', 'SELECT * FROM relay_notices'+where+
                 ' ORDER BY last_at DESC, rowid DESC LIMIT 60', args)
    result = []
    for row in rows:
        item = notices._view(row)
        item.pop('meta', None)
        item.pop('ack_by', None)
        result.append(item)
    return result


def _rules_view(root):
    values=_read(Path(root)/'jobs.db', "SELECT value FROM meta WHERE key='public_rules'")
    try:
        value=json.loads(values[0]['value']) if values else {}
        return {k:value[k] for k in ('state','changes','version','checked_at','last_verified') if k in value}
    except (ValueError,TypeError,KeyError):
        return {}


def _coord_open_stages(root):
    return _read(
        Path(root) / "jobs.db",
        "SELECT stage_id, run, task, session_id, session, stage, evidence_version, status, "
        "question, evidence_json, created_at, updated_at FROM coord_stages "
        "WHERE status IN ('pending','claimed') ORDER BY created_at ASC LIMIT 100",
    )


def _stage_evidence_preview(text):
    value = _loads(text, {})
    if isinstance(value, dict):
        keep = {}
        for key in ("goal", "acceptance", "summary", "verify_exit", "diffstat", "files",
                    "symbols", "reason"):
            if key in value:
                keep[key] = value[key]
        text_out = json.dumps(keep, ensure_ascii=False)
    else:
        text_out = json.dumps(value, ensure_ascii=False)
    return text_out[:1500]


def _waiting_jobs(root):
    return _read(
        Path(root) / "jobs.db",
        "SELECT run, name, state, session, calls, tokens, tools, humans, reason, question, version "
        "FROM jobs WHERE state='waiting' ORDER BY rowid LIMIT 100",
    )


def _route_consent_rows(root):
    connection = _connect(Path(root) / "jobs.db")
    if connection is None:
        return []
    try:
        if "route_consents" not in _tables(connection):
            return []
        rows = [
            dict(row)
            for row in connection.execute(
                "SELECT consent_id, status, plan_id, plan_version, source, source_id, repo, "
                "paths, tasks, destination, material_digest, material_count, material_bytes, "
                "baseline, vision, vision_version, vision_destination, plan_digest, created_at, "
                "approved_at, revoked_at, used_run, used_at FROM route_consents "
                "ORDER BY created_at DESC"
            ).fetchall()
        ]
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    out = []
    for row in rows:
        item = dict(row)
        for key in ("paths", "tasks", "destination", "baseline", "vision_destination"):
            item[key] = _loads(item.get(key), {} if key in ("destination", "vision_destination") else [])
        if item.get("vision"):
            dest = item.get("vision_destination") if isinstance(item.get("vision_destination"), dict) else {}
            item["vision"] = {
                "version": item.get("vision_version"),
                "destination": dest,
                "image_export": True,
                "text_handoff": True,
                "confirmation_required": True,
                "notice": "图片将外发给上述视觉目的地；识图返回的文字将转交文本上游。",
            }
        else:
            item["vision"] = None
        out.append(item)
    return out


def _consent_brief(row):
    """A small, UI-ready consent summary (no file content)."""
    if not isinstance(row, dict):
        return None
    return {
        "consent_id": row.get("consent_id"),
        "status": row.get("status"),
        "created_at": row.get("created_at"),
        "source": {"name": row.get("source"), "id": row.get("source_id")},
        "repo": row.get("repo"),
        "paths": row.get("paths"),
        "tasks": row.get("tasks"),
        "destination": row.get("destination"),
        "material": {"digest": row.get("material_digest"),
                     "count": row.get("material_count"),
                     "bytes": row.get("material_bytes")},
        "vision": row.get("vision"),
        "vision_confirmation_required": bool(row.get("vision")),
        "used_run": row.get("used_run"),
        "approved_at": row.get("approved_at"),
        "revoked_at": row.get("revoked_at"),
    }


def _open_errors(root):
    rows = _read(
        Path(root) / "jobs.db",
        "SELECT error_id, session_id, request_id, stage, code, message, evidence, confidence, "
        "action, retryable, resolution, at FROM ledger_errors "
        "WHERE resolution='open' ORDER BY at DESC LIMIT 100",
    )
    for row in rows:
        message = row.get("message") or ""
        row["message"] = message[:500]
    return rows


def _looks_safety(error):
    text = (
        str(error.get("code") or "") + " " + str(error.get("stage") or "") + " " +
        str(error.get("message") or "") + " " + str(error.get("action") or "")
    ).lower()
    return any(word in text for word in ("block", "safety", "sensitive", "secret", "credential"))


def todos(root, conf=None, now=None):
    """Classify anomalies and todos; main-controller vs user decision are split."""
    from . import quota, recovery

    conf = Path(conf or DEFAULT_CONF)
    now_dt = _now_dt(now)
    policy = _read_policy_state(conf)["values"]

    stages = _coord_open_stages(root)
    for stage in stages:
        stage["evidence_preview"] = _stage_evidence_preview(stage.pop("evidence_json", None))
    human = _waiting_jobs(root)
    for job in human:
        question = job.get("question")
        job["question"] = (question or "")[:4000]

    consents = [row for row in _route_consent_rows(root) if row.get("status") == "pending"]

    requests = _read(
        Path(root) / "jobs.db",
        "SELECT request_id, session_id, terminal, usage_verified, input_tokens, output_tokens, "
        "total_tokens, cached_input_tokens, reasoning_tokens, started_at FROM ledger_requests "
        "WHERE (usage_verified IS NULL OR usage_verified = 0 "
        "OR (input_tokens IS NULL AND output_tokens IS NULL AND total_tokens IS NULL)) "
        "AND terminal NOT IN ('cancelled') ORDER BY started_at DESC LIMIT 100",
    )
    errors = _open_errors(root)
    safety = [error for error in errors if _looks_safety(error)]
    other_errors = [error for error in errors if not _looks_safety(error)]

    # Cooldown (written by the engine on HTTP 429).
    meta_rows = _read(Path(root) / "jobs.db",
                      "SELECT key, value FROM meta WHERE key='pause_until'")
    pause_until = None
    if meta_rows:
        raw = _loads(meta_rows[0].get("value"), None)
        pause_until = _as_int(raw)
    cooldown = {
        "until": pause_until,
        "active": bool(pause_until and pause_until > int(now_dt.timestamp())),
        "seconds_remaining": max(0, int(pause_until - now_dt.timestamp()))
        if pause_until else 0,
    }

    try:
        account_state = None
        from . import webstate
        account_state = webstate.snapshot(root).get("account")
    except Exception:
        account_state = None
    quality = {
        "judged": (account_state or {}).get("judged") if isinstance(account_state, dict) else None,
        "passed": (account_state or {}).get("passed") if isinstance(account_state, dict) else None,
        "pass_rate": (account_state or {}).get("pass_rate") if isinstance(account_state, dict) else None,
    }

    pending_judgments = _merge_pending_judgments(root)
    suspected_misjudgment = _read(
        Path(root) / "jobs.db",
        "SELECT session_id, run, task, local_status, platform_status, state, reason, "
        "judgment_id, judged_at, started_at FROM ledger_sessions "
        "WHERE local_status='passed' AND platform_status IN ('failed','reject','rejected','not_passed') "
        "ORDER BY judged_at DESC LIMIT 50",
    )

    categories = [
        {
            "key": "pending_judgment",
            "title": "待判",
            "count": len(pending_judgments),
            "hint": "尚待平台判定的结果，保留未判状态，不猜结论。",
            "items": pending_judgments[:30],
        },
        {
            "key": "main_review",
            "title": "待主控复核",
            "count": len(stages),
            "hint": "只有主控 Codex 可以领取并回复；不会进入本人待办。",
            "items": stages,
        },
        {
            "key": "human_decision",
            "title": "需本人决定",
            "count": len(human),
            "hint": "已暂停的子会话等待本人答复；回答只生效一次，且绑定问题版本。",
            "items": human,
        },
        {
            "key": "pending_consent",
            "title": "待授权",
            "count": len(consents),
            "hint": "route.pending 尚未批准的派工授权，需在授权页逐项确认。",
            "items": [_consent_brief(row) for row in consents],
        },
        {
            "key": "unknown_usage",
            "title": "用量未知",
            "count": len(requests),
            "hint": "缺少可信用量或未完成终态；未知不计为已用，不编造金额。",
            "items": requests[:30],
        },
        {
            "key": "safety_blocked",
            "title": "安全拦截",
            "count": len(safety),
            "hint": "敏感内容或凭证拦截：不自动外发，保留本地记录与解除条件。",
            "items": safety[:30],
        },
        {
            "key": "suspected_misjudgment",
            "title": "疑似误判",
            "count": len(suspected_misjudgment),
            "hint": "本地验收通过但平台判定未过，仅做复核提示，不自动申诉、不自动外发。",
            "items": suspected_misjudgment[:30],
        },
        {
            "key": "open_errors",
            "title": "故障",
            "count": len(other_errors),
            "hint": "保留脱敏报错与建议动作；解释暂停范围与解除条件。",
            "items": other_errors[:30],
        },
    ]
    counts = {item["key"]: item["count"] for item in categories}
    return {
        "schema": "relay-todos-v1",
        "notices": _notice_feed(root),
        "interruptions": [recovery.describe(row) for row in _read(
            Path(root)/"jobs.db", recovery.QUERY + " ORDER BY j.state,j.rowid")],
        "generated_at": int(now_dt.timestamp()),
        "counts": counts,
        "categories": categories,
        "cooldown": cooldown,
        "quality": quality,
        "policy": {
            "auto_review": bool(policy.get("auto_review")),
            "review_timeout": policy.get("review_timeout"),
            "task_cost_limit_micros": policy.get("task_cost_limit_micros"),
        },
        "no_auto_send": True,
    }


# ---------------------------------------------------------------------------
# route consents: list, approve, revoke (authenticated admin only)
# ---------------------------------------------------------------------------

_ROUTE_ERROR_TEXT = {
    "images_changed": "附件清单已变化，请刷新并重新核对。",
    "untracked_confirmation_required": "请单独确认所选未跟踪文件。",
    "consent_not_found": "未找到该授权申请。",
    "consent_revoked": "该授权已撤销，不能批准。",
    "consent_not_pending": "该授权已不在待批准状态。",
    "vision_confirmation_required": "该申请包含图片外发与文字转交，请先确认这两项。",
}


def _route_error(exc):
    code = str(exc)
    return _ROUTE_ERROR_TEXT.get(code, "授权操作未完成，请刷新后重试。")


def consents(root):
    """All route consents via route.pending(include_all=True)."""
    from . import route
    from .store import Store

    db = Store(Path(root))
    items = route.pending(db, include_all=True)
    for item in items:
        item["vision_confirmation_required"] = bool(item.get("vision"))
        if item.get("vision"):
            from . import media
            item["attachments"] = media.inventory(db.root,item)
            item["confirmation_labels"] = ["图片外发", "文字转交"]
    return {
        "schema": "relay-consents-v1",
        "items": items,
        "pending": sum(1 for item in items if item.get("status") == "pending"),
        "approved": sum(1 for item in items if item.get("status") == "approved"),
        "revoked": sum(1 for item in items if item.get("status") == "revoked"),
    }


def approve_consent(root, consent_id, confirm_vision=False, *, confirm_untracked=False, attachments=None):
    """Approve one route consent from the authenticated admin layer."""
    from . import route
    from .store import Store

    if not isinstance(consent_id, str) or not consent_id.strip():
        raise ValueError("授权编号不能为空。")
    # Only a literal JSON true confirms the vision (图片外发 + 文字转交) notice.
    confirm = confirm_vision is True
    try:
        result = route.approve(Store(Path(root)), consent_id.strip(), confirm_vision=confirm,
                               confirm_untracked=confirm_untracked,attachments=attachments)
    except route.RouteError as exc:
        raise ValueError(_route_error(exc)) from None
    return {
        "schema": "relay-consent-action-v1",
        "ok": True,
        "consent": result,
        "confirmed_vision": bool(result.get("vision")) and confirm,
        "message": "已批准该授权。" if not result.get("vision") else "已批准该授权；图片外发与文字转交已确认。",
    }


def revoke_consent(root, consent_id):
    from . import route
    from .store import Store

    if not isinstance(consent_id, str) or not consent_id.strip():
        raise ValueError("授权编号不能为空。")
    try:
        result = route.revoke(Store(Path(root)), consent_id.strip())
    except route.RouteError as exc:
        raise ValueError(_route_error(exc)) from None
    return {
        "schema": "relay-consent-action-v1",
        "ok": True,
        "consent": result,
        "message": "已撤销该授权，后续派工将立即拒绝。",
    }


# ---------------------------------------------------------------------------
# real, version-matched human answer from the authenticated console
# ---------------------------------------------------------------------------


def _answer_error_text(exc):
    text = str(exc)
    if text == "stale_question":
        return "问题已更新或已回复，请刷新后再试。"
    return "答复未保存，请检查当前问题状态。"


def answer_human(root, run, name, version, text):
    """Store a real person's answer (human=True) from the logged-in console."""
    from . import gateway
    from .store import Store

    if not isinstance(run, str) or not run.strip() or len(run) > 200:
        raise ValueError("运行编号无效。")
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        raise ValueError("任务名无效。")
    number = _as_int(version)
    if isinstance(version, bool) or number is None or number < 0:
        raise ValueError("问题版本无效。")
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("答复内容需为 1–4000 个字符。")
    try:
        gateway.check_text(text)
    except gateway.Blocked:
        raise ValueError("答复包含敏感内容，已拒绝发送。") from None
    try:
        Store(Path(root)).answer((run.strip(), name.strip()), number, text,
                                  gateway.check_text, human=True)
    except ValueError as exc:
        raise ValueError(_answer_error_text(exc)) from None
    return {"schema": "relay-human-answer-v1", "ok": True, "run": run.strip(),
            "name": name.strip(), "version": number}


# ---------------------------------------------------------------------------
# quota page: account snapshot + manual statement + reconciliation
# ---------------------------------------------------------------------------

STATEMENT_FILE = "quota-statement.json"


def _statement_path(conf):
    return Path(conf) / STATEMENT_FILE


def _read_statement(conf):
    path = _statement_path(conf)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _admission(root,snapshot,now):
    from . import quota_ledger
    sql=_connect(Path(root)/'jobs.db')
    if sql is None:
        return {}
    try:
        if 'quota_ledger' not in _tables(sql):
            return {}
        result=quota_ledger.view(sql,snapshot,now)
        result.pop('account_key',None)
        return result
    finally:
        sql.close()


def quota_page(root, conf=None, now=None, state=None):
    """Side-by-side local/account quota view + manual statement reconciliation."""
    from . import account, quota

    conf = Path(conf or DEFAULT_CONF)
    now_dt = _now_dt(now)
    if state is None:
        try:
            from . import webstate
            state = webstate.snapshot(root)
        except Exception:
            state = None
    snapshot = _account_view(state) if state else None
    statement = _read_statement(conf)
    view = account.account_quota_view(snapshot, statement, now=now_dt)
    gap = account.upgrade_gap(snapshot, statement)

    today = _today_stats(root, conf, now_dt)
    price = _policy_price(conf)
    charges = _active_charges(root)
    today_requests = _request_rows_for_day(root, today["date"])
    local_records = []
    for row in today_requests:
        rid = row.get("request_id")
        cost = _estimate(row, price)
        amount = cost.get("amount_micros")
        if amount is not None:
            local_records.append({"request_id": rid, "amount_micros": int(amount),
                                   "currency": "USD"})
    reconciliation = None
    if statement is not None:
        reconciliation = quota.reconcile_account(statement, local_records)

    amounts = (statement or {}).get("amounts") or {}
    counts = (statement or {}).get("counts") or {}
    quality = (statement or {}).get("quality") or {}
    judged,passed=view["judged"],view["passed"]
    view["pass_rate"] = f"{100*passed/judged:.2f}%" if judged and passed is not None else None
    view["unlimited"] = quota.unlimited_gate(judged=judged,passed=passed,current_limit=view["authorized_limit"],
        recent_passed=quality.get("recent_passed") if judged and judged>=20 else None,
        efficiency=quality.get("efficiency"),hard_violations=quality.get("hard_violations"),
        low_cache_loss=quality.get("low_cache_loss"))
    view["estimate"]=None
    if judged is not None and judged<10:
        qualified=counts.get("qualified") if counts.get("qualified") is not None else passed
        view["trial"]=quota.trial_tier(qualified) if qualified is not None else None
        view["estimate"]=quota.trial_quote(qualified=qualified,judged=judged,gross_micros=amounts.get("gross_micros"),
            released_micros=amounts.get("released_micros"),held_micros=amounts.get("held_micros"),
            cycle_matches=(statement or {}).get("quota_type","trial")=="trial")
    elif (statement and statement.get("quota_type")=="daily" and statement.get("period")==today["date"]
          and all(amounts.get(k) is not None for k in ("daily_limit_micros","gross_micros","held_micros"))):
        view["estimate"]=quota.daily_quote(day=today["date"],daily_limit_micros=amounts["daily_limit_micros"],
            settled_micros=amounts["gross_micros"],reservations=[dict(amount_micros=amounts["held_micros"],attribution_date=today["date"])])
    local_side = {
        "requests": today["requests"],
        "usage": today["usage"],
        "estimated_micros": today["cost"]["estimated_micros"],
        "charged_micros": today["cost"]["charged_micros"],
        "unknown_count": today["unknown_count"],
    }
    account_side = {
        key: amounts.get(key)
        for key in ("gross_micros", "released_micros", "held_micros",
                    "official_remaining_micros", "daily_limit_micros")
    } if amounts else None

    return {
        "schema": "relay-quota-page-v1",
        "admission": _admission(root,snapshot,now_dt),
        "rules": _rules_view(root),
        "observed": account.normalize_snapshot(snapshot) if snapshot else None,
        "freshness": _freshness(snapshot, now_dt),
        "generated_at": int(now_dt.timestamp()),
        "view": view,
        "upgrade": gap,
        "today": today,
        "local": local_side,
        "account": account_side,
        "statement": {
            "present": statement is not None,
            "path": str(_statement_path(conf)),
            "current": statement,
        },
        "reconciliation": reconciliation,
        "statement_schema": {
            "schema": quota.STATEMENT_SCHEMA,
            "fields": [
                "observed_at", "currency", "account_id", "provider", "quota_type", "period",
                "amounts.gross_micros", "amounts.released_micros", "amounts.held_micros",
                "amounts.official_remaining_micros", "amounts.daily_limit_micros",
                "quality.recent_passed", "quality.efficiency", "quality.hard_violations", "quality.low_cache_loss",
                "counts.judged", "counts.passed", "counts.qualified",
                "usage.input_tokens", "usage.output_tokens", "usage.cached_input_tokens",
                "usage.reasoning_tokens", "lines[].line_id", "lines[].amount_micros",
                "lines[].request_id", "lines[].kind", "lines[].version",
            ],
            "statistics_only": True,
            "grants_authorization": False,
            "limit_change": 0,
        },
        "notes": [
            "手动导入只做统计，不增加或改变平台授权。",
            "授权并发只来自平台快照；缺失时为未知，不用预测补值。",
            "未知费用与已确认金额分栏显示，不混入实耗。",
        ],
    }


def save_statement(root, conf, payload, now=None):
    """Validate + atomically store a manual statement; cannot grant anything."""
    from . import account, quota

    conf = Path(conf or DEFAULT_CONF)
    if payload is None:
        try:
            _statement_path(conf).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            raise ValueError("额度统计文件无法清除。") from None
        return {"ok": True, "cleared": True, "page": quota_page(root, conf, now=now)}

    # Never trust a client-provided authorized_limit: derive it from the snapshot.
    try:
        from . import webstate
        snap = webstate.snapshot(root).get("account")
        authorized = snap.get("limit") if isinstance(snap, dict) and snap.get("ok") is not False else None
    except Exception:
        authorized = None
    from . import gateway
    fields={
        "amounts":{"gross_micros","released_micros","held_micros","official_remaining_micros","daily_limit_micros"},
        "counts":{"judged","passed","qualified"},
        "usage":{"input_tokens","output_tokens","cached_input_tokens","reasoning_tokens"},
        "lines":{"line_id","amount_micros","request_id","kind","version","currency"},
        "quality":{"recent_passed","efficiency","hard_violations","low_cache_loss"},
    }
    scalar={"observed_at","currency","account_id","provider","quota_type","period","source","schema"}
    if not isinstance(payload,dict) or set(payload)-scalar-fields.keys():
        raise ValueError("统计字段不在允许范围内。")
    try:
        for k,v in payload.items():
            if k in scalar:
                if not isinstance(v,str):
                    raise ValueError("统计字段类型无效。")
                gateway.check_text(v)
                continue
            if k=="lines" and not isinstance(v,list):
                raise ValueError("请提供账单明细列表。")
            for obj in v if k=="lines" else [v]:
                if not isinstance(obj,dict) or set(obj)-fields[k]:
                    raise ValueError("存在未知的统计明细字段。")
                for name,entry in obj.items():
                    if isinstance(entry,str):
                        gateway.check_text(entry)
                    if entry is None:
                        continue
                    if name in {"line_id","request_id","kind","currency"}:
                        if not isinstance(entry,str) or len(entry)>120:
                            raise ValueError("明细标识无效。")
                    elif name=="low_cache_loss":
                        if type(entry) is not bool:
                            raise ValueError("低缓存亏损状态须为布尔值。")
                    elif name=="efficiency":
                        _decimal_value(entry)
                    elif type(entry) is not int or not 0<=entry<2**63:
                        raise ValueError("计数和金额必须使用非负整数。")
    except gateway.Blocked:
        raise ValueError("导入内容包含敏感信息。") from None
    counts=payload.get("counts",{})
    if counts.get("judged") is not None and any((counts.get(k) or 0)>counts["judged"] for k in ("passed","qualified")):
        raise ValueError("通过或合格数量超过已判数量。")
    if (payload.get("quality",{}).get("recent_passed") or 0)>20:
        raise ValueError("最近 20 条的通过数量超出范围。")
    if payload.get("currency","USD")!="USD" or any(x.get("currency","USD")!="USD" for x in payload.get("lines",[])):
        raise ValueError("目前仅支持美元账单。")
    result = quota.import_account_statement(payload, authorized_limit=authorized, now=now)
    if not result.get("ok"):
        detail = ",".join(str(item) for item in result.get("errors", [])[:6])
        raise ValueError("额度统计格式无效：" + detail)
    if "quality" in payload:
        result["statement"]["quality"]=payload["quality"]
    import hashlib
    from .store import Store
    serialized = json.dumps(result["statement"], ensure_ascii=False, sort_keys=True)
    try:
        gateway.check_text(serialized)
    except gateway.Blocked:
        raise ValueError("导入内容包含敏感信息。") from None
    Store(Path(root)).ledger.record_snapshot("statement", "manual:"+hashlib.sha256(serialized.encode()).hexdigest(),
                                            result["statement"], source="manual")
    out = dict(result)
    out.pop("authorized_limit", None)
    _atomic_text(_statement_path(conf),
                 json.dumps(result["statement"], ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return {"ok": True, "statement": result["statement"], "imported": out,
            "page": quota_page(root, conf, now=now)}


# ---------------------------------------------------------------------------
# redacted export + review-page preview
# ---------------------------------------------------------------------------


def export_view(root, session_id=None, day=None):
    """Redacted JSON-ready export; scope by session or Beijing day."""
    from .store import Store
    from . import quota

    limit = 5000
    store = Store(Path(root))
    if session_id is not None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("会话编号无效。")
        try:
            data = store.ledger.export(session_id.strip(), limit=limit)
        except ValueError:
            return {"ok": False, "error": "未找到该会话。"}
        scope = {"session_id": session_id.strip()}
    else:
        data = store.ledger.export(None, limit=limit)
        scope = {}
        if day:
            bounds = _day_bounds_ns(day)
            if bounds is None:
                raise ValueError("日期格式应为 YYYY-MM-DD。")
            keep = set()
            for row in data.get("sessions", []):
                when = _as_datetime(row.get("started_at") or row.get("recorded_at"))
                if when is not None and when.astimezone(SHANGHAI).date().isoformat() == day:
                    keep.add(row.get("session_id"))
            for key in ("sessions", "requests", "events", "errors", "charges", "judgments",
                        "snapshots"):
                data[key] = [item for item in data.get(key, []) if item.get("session_id") in keep]
            scope["day"] = day
    return {
        "schema": "relay-dashboard-export-v1",
        "format": "relay-ledger-v1",
        "generated_at": int(time.time()),
        "redacted": True,
        "scope": scope,
        "counts": {key: len(data.get(key, [])) for key in
                   ("sessions", "requests", "events", "errors", "charges", "judgments", "snapshots")},
        "data": data,
    }


def review_html(root, run=None):
    """Read-only coordination review page (same HTML as CLI reviews --html)."""
    from . import coordination
    from .store import Store

    store = Store(Path(root))
    text = coordination.review_page(store, run if isinstance(run, str) and run else None)
    return {"schema": "relay-review-html-v1", "html": text}


# ---------------------------------------------------------------------------
# overview — the answer to “can we dispatch right now?”
# ---------------------------------------------------------------------------


def _read_config_view(conf):
    try:
        from .webconfig import read_config
        return read_config(Path(conf))
    except Exception:
        return {"values": {}}


def resume(root,conf,error_id):
    from .store import Store
    cfg=_read_config_view(conf)["values"]
    key="hold:"+cfg["api_base_url"]
    with Store(Path(root)).tx() as sql:
        row=sql.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        hold=_loads(row[0]) if row else {}
        if not error_id or hold.get("error_id")!=error_id or time.time()<hold["review_after"]:
            raise ValueError("暂停记录已变更或仍在冷却中。")
        sql.execute("UPDATE meta SET key=? WHERE key=?", ("reviewed:"+error_id,key))
    return {"ok": True}


def dispatch_limit(root, values, account_snap, now_dt):
    from . import account
    root = Path(root)
    # Use the same lease and freshness checks as the daemon. A snapshot
    # being replaced can still be displayed as history, never as free slots.
    usable = account_snap
    if values.get("follow_platform"):
        leases = {row["key"]: _loads(row["value"]) for row in _read(
            root/"jobs.db", "SELECT key,value FROM meta WHERE key IN ('sampled','account_sync')")}
        sampled = leases.get("sampled")
        sync = leases.get("account_sync") or {}
        if (not isinstance(sync,dict) or sync.get("state","success") != "success" or type(sampled) not in (int,float)
                or not 0 <= now_dt.timestamp()-sampled <= values.get("account_interval",60)):
            usable = None
    return account.effective_limit(values, usable, now_dt)


def _controller_view(root):
    """Only numeric aggregates and closed status fields cross the broker."""
    db = root / 'jobs.db'
    imports = _read(db, "SELECT run,recorded,summary FROM controller_usage ORDER BY recorded DESC,rowid DESC LIMIT 1")
    usage = None
    if imports:
        record = imports[0]
        data = _loads(record['summary'], {})
        if isinstance(data, dict):
            usage = {k: _as_nonneg(data.get(k)) for k in ('requests', 'input_tokens', 'cached_input_tokens',
                      'cache_write_input_tokens', 'output_tokens', 'duration_ms')}
            usage['recorded'] = _as_nonneg(record['recorded'])
            usage['run'] = str(record['run'])[:8]
    requests = _read(db, "SELECT upstream_status,ended_at FROM ledger_requests WHERE sent=1 AND ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1")
    reviews = _read(db, "SELECT COUNT(*) AS n, MAX(answered_at-created_at) AS longest FROM coord_stages "
                        "WHERE stage IN ('review','correction') AND answered_at >= created_at")
    failures = _read(db, """SELECT COUNT(*) AS requests, COUNT(DISTINCT r.session_id) AS sessions,
                     COUNT(DISTINCT s.run || '/' || s.task) AS tasks FROM ledger_requests r
                     JOIN ledger_sessions s USING(session_id) WHERE r.sent=1 AND r.upstream_status=503""")
    budgets = _read(db, """SELECT COALESCE(SUM(retries),0) AS used, COALESCE(SUM(retry_limit),0) AS budget
                    FROM task_interruptions WHERE reason='http_503'""")
    return {'monitor': usage,
            'http_503': {**(failures[0] if failures else {}), **(budgets[0] if budgets else {})},
            'last_http': _as_nonneg(requests[0]['upstream_status']) if requests else None,
            'last_at': _epoch_seconds(requests[0]['ended_at']) if requests else None,
            'reviews': reviews[0]['n'] if reviews else 0,
            'longest_seconds': reviews[0]['longest'] if reviews else None}


def overview(root, conf=None, state=None, config=None, now=None):
    """One read-only overview object for the consoles overview page."""
    from . import account

    root = Path(root)
    conf = Path(conf or DEFAULT_CONF)
    now_dt = _now_dt(now)
    if state is None:
        try:
            from . import webstate
            state = webstate.snapshot(root)
        except Exception:
            state = {}
    if config is None:
        config = _read_config_view(conf)
    values = config.get("values") if isinstance(config, dict) else {}
    if not isinstance(values, dict):
        values = {}

    from . import guard,webextras
    key = "hold:" + values.get("api_base_url","")
    records = _read(root/"jobs.db","SELECT value FROM meta WHERE key=?", [key])
    hold = _loads(records[0]["value"]) if records else None
    version = webextras.read_update_status(root)
    account_snap = _account_view(state)
    fresh = _freshness(account_snap, now_dt)
    counts = state.get("counts") if isinstance(state, dict) else {}
    if not isinstance(counts, dict):
        counts = {}

    authorized_limit = None
    if isinstance(account_snap, dict) and account_snap.get("ok") is not False:
        authorized_limit = _as_nonneg(account_snap.get("limit"))
    local_limit = dispatch_limit(root, values, account_snap, now_dt)
    available = None
    if fresh["state"] == "fresh" and local_limit is not None:
        try:
            available = account.slots(
                account_snap, local_limit, 0,
                (_as_nonneg(counts.get("running"), 0) or 0)+(_as_nonneg(counts.get("waiting"), 0) or 0),
                now_dt,
            )
        except Exception:
            available = None

    pending_consents = [row for row in _route_consent_rows(root) if row.get("status") == "pending"]
    active_consents = [
        row for row in _route_consent_rows(root)
        if row.get("status") == "approved" and not row.get("revoked_at") and not row.get("used_run")
    ]
    latest_consent = (active_consents or pending_consents or [None])[0]
    latest_scope = None
    if latest_consent is not None:
        latest_scope = {
            "consent_id": latest_consent.get("consent_id"),
            "status": latest_consent.get("status"),
            "repo": latest_consent.get("repo"),
            "paths": latest_consent.get("paths"),
            "tasks": latest_consent.get("tasks"),
            "destination": latest_consent.get("destination"),
            "vision": bool(latest_consent.get("vision")),
        }

    today = _today_stats(root, conf, now_dt)
    pol = _read_policy_state(conf)["values"]
    todo = todos(root, conf, now_dt)
    errors = _open_errors(root)

    return {
        "schema": "relay-dashboard-overview-v1",
        "controller": _controller_view(root),
        "generated_at": int(now_dt.timestamp()),
        "service": {
            "state": (state or {}).get("service") if isinstance(state, dict) else None,
            "database": (state or {}).get("database") if isinstance(state, dict) else None,
        },
        "dispatch": {
            "endpoint_supported": guard.supported_endpoint(values),
            "client_ready": bool(version["current"] and version["verified"]),
            "hold": hold,
            "enabled": bool(values.get("enabled")),
            "auto_start": bool(values.get("auto_start")),
            "ability_check": bool(values.get("ability_check")),
            "follow_platform": bool(values.get("follow_platform")),
            "key_ready": bool(config.get("key_ready")) if isinstance(config, dict) else False,
            "local_limit": local_limit,
        },
        "default_executor": {
            "value": "controller",
            "label": "沿用主控默认设置",
            "note": "只有用户当前消息明确指定时，本次任务或指定范围才交给 Codex Relay；不因忙闲或失败自动切换。",
            "relay_selected": bool(active_consents),
            "selected_scope": latest_scope,
        },
        "freshness": fresh,
        "concurrency": {
            "authorized_limit": authorized_limit,
            "in_progress": account_snap.get("in_progress") if isinstance(account_snap, dict) else None,
            "local_limit": local_limit,
            "running": _as_nonneg(counts.get("running"), 0) or 0,
            "queued": _as_nonneg(counts.get("queued"), 0) or 0,
            "available": available,
        },
        "today": today,
        "counts": {
            "main_review": todo["counts"].get("main_review", 0),
            "human_decision": todo["counts"].get("human_decision", 0),
            "pending_consent": todo["counts"].get("pending_consent", 0),
            "unknown_usage": todo["counts"].get("unknown_usage", 0),
            "open_errors": todo["counts"].get("open_errors", 0),
            "safety_blocked": todo["counts"].get("safety_blocked", 0),
            "pending_judgment": todo["counts"].get("pending_judgment", 0),
            "suspected_misjudgment": todo["counts"].get("suspected_misjudgment", 0),
        },
        "recent_anomalies": [
            {
                "error_id": row.get("error_id"),
                "session_id": row.get("session_id"),
                "stage": row.get("stage"),
                "code": row.get("code"),
                "message": (row.get("message") or "")[:200],
                "action": row.get("action"),
                "at": row.get("at"),
            }
            for row in errors[:5]
        ],
        "policy": {
            "auto_review": bool(pol.get("auto_review")),
            "review_timeout": pol.get("review_timeout"),
            "task_cost_limit_micros": pol.get("task_cost_limit_micros"),
            "has_price": _policy_price(conf) is not None,
        },
    }


__all__ = [
    "POLICY_DEFAULTS",
    "POLICY_FIELDS",
    "POLICY_SCHEMA",
    "daily_summary",
    "export_view",
    "overview",
    "policy_view",
    "quota_page",
    "read_policy",
    "review_html",
    "save_policy",
    "save_statement",
    "sessions_page",
    "session_detail",
    "todos",
    "consents",
    "approve_consent",
    "revoke_consent",
    "answer_human",
]
