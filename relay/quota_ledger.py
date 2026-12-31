"""T05 account-quota ledger: period-scoped reservation and settlement.

The account page's *amount* (``amount_cents``) and *current period balance*
(``current_period_balance_cents``) are observations, not independent
authorizations.  This module turns them into a small, auditable ledger whose
rows are keyed by the unique request id (``ledger_requests.request_id``)::

    reserved  -> pending -> settled
    reserved  -> released   (only after confirmation that nothing was sent)

All amounts are integer cents.  ``guard.budget`` reserves an estimate before
a request may leave; ``ledger.finish_request`` settles it from the recorded
usage/price; an unconfirmed outcome stays ``pending`` and keeps its reservation
(unknown is never released).  The period follows an explicit review identity, never a calendar boundary,
so a tiered allowance accumulates across days.

Fail-closed rule: a snapshot that lacks the money fields (an old reader
without amounts) must not be used for a new dispatch.  A balance whose
relation to local reservations is ambiguous (no ``balance_basis``) also
blocks the value-dependent part; the missing fields are reported to the main
controller through the decision dict / the small ledger view.
"""

from __future__ import annotations

import contextlib
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from . import quota

SHANGHAI_TZ = timezone(timedelta(hours=8))
MICROS_PER_CENT = 10_000
PREREVIEW_PERCENT = 80
REVIEW_MARKS = (60, 80, 90, 95)

STATE_RESERVED = "reserved"
STATE_PENDING = "pending"
STATE_SETTLED = "settled"
STATE_RELEASED = "released"
ACTIVE_STATES = (STATE_RESERVED, STATE_PENDING)

# ``balance_basis`` values that make the balance's relation to local holds
# unambiguous.  ``inherited_lifetime_bound`` is the first-review inherited
# bound documented by account.normalize_snapshot: a conservative bound that
# does NOT include local in-flight reservations.
BASIS_INHERITED = "inherited_lifetime_bound"
BASIS_NET = "platform_net_balance"
BASIS_GROSS = "platform_balance_includes_reservations"
KNOWN_BASES = (BASIS_INHERITED, BASIS_NET, BASIS_GROSS)



_DDL = (
    """CREATE TABLE IF NOT EXISTS quota_ledger (
        request_id TEXT PRIMARY KEY,
        account_key TEXT NOT NULL DEFAULT 'default',
        period_key TEXT NOT NULL,
        state TEXT NOT NULL,
        estimate_cents INTEGER NOT NULL DEFAULT 0,
        settled_cents INTEGER,
        reason TEXT NOT NULL DEFAULT '',
        meta TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS quota_ledger_period "
    "ON quota_ledger(account_key, period_key, state)",
)


def ensure(db) -> None:
    """Create the quota-ledger table.  ``db`` may be a sqlite connection."""
    for statement in _DDL:
        db.execute(statement)


@contextlib.contextmanager
def _tx(store):
    if hasattr(store, "tx"):
        with store.tx() as sql:
            yield sql
    else:  # already a sqlite3.Connection (inside ledger.migrate)
        yield store


def _now_seconds(now=None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, (int, float)):
        return float(now)
    if isinstance(now, datetime):
        return now.timestamp()
    return time.time()


def _as_int(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _meta_dict(row) -> dict:
    try:
        value = json.loads(row["meta"] or "{}")
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _parse_observed(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed


def period_key(snapshot: Mapping[str, Any], now=None) -> str:
    """Do not infer a reset from the calendar or a remaining judgment count."""
    key = snapshot.get('review_period') if isinstance(snapshot, Mapping) else None
    if type(key) is int and key > 0:
        return 'review:' + str(key)
    return 'continuous'


def account_key(snapshot: Mapping[str, Any] | None = None) -> str:
    """Stable account identity for this single-account relay."""
    if isinstance(snapshot, Mapping):
        for name in ("account_id", "account"):
            value = snapshot.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()[:120]
    return "default"


def snapshot_status(snapshot: Mapping[str, Any] | None, now=None) -> dict:
    """Classify a snapshot for quota admission without touching the ledger."""
    missing: list[str] = []
    if not isinstance(snapshot, Mapping):
        return {"usable": False, "reason": "snapshot_missing", "missing": ["snapshot"]}
    if snapshot.get("ok") is False:
        return {"usable": False, "reason": "snapshot_not_ok", "missing": []}

    status = snapshot.get("authorization_status")
    if status is None:
        missing.append("authorization_status")
    elif status != "active":
        return {"usable": False, "reason": "authorization_not_active", "missing": []}

    if snapshot.get("effective_tier") not in (None, "new", "S", "A", "B", "C"):
        return {"usable": False, "reason": "invalid_effective_tier", "missing": []}
    if snapshot.get("effective_tier") is None:
        missing.append("effective_tier")

    observed = _parse_observed(snapshot.get("observed_at"))
    if observed is None:
        missing.append("observed_at")
        age = None
    else:
        reference = datetime.now(SHANGHAI_TZ) if now is None else (
            now if isinstance(now, datetime) else datetime.fromtimestamp(_now_seconds(now), SHANGHAI_TZ))
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=SHANGHAI_TZ)
        age = (reference - observed).total_seconds()
    if age is None or age < 0 or age > 120:
        return {"usable": False, "reason": "snapshot_stale", "missing": missing,
                "age_seconds": age}

    amount = _as_int(snapshot.get("amount_cents"))
    balance = _as_int(snapshot.get("current_period_balance_cents"))
    basis = snapshot.get("balance_basis")
    if (amount is not None and amount < 0 or balance is not None and balance < 0 or
            balance is not None and amount is not None and balance > amount):
        return {"usable":False,"reason":"invalid_balance","missing":[]}
    if snapshot.get('review_pending') or snapshot.get('delivery_suspended'):
        return {"usable":False,"reason":"delivery_suspended","missing":[]}
    if balance is None:
        missing.append('current_period_balance_cents')
    if amount is None and balance is None:
        missing.extend(["amount_cents", "current_period_balance_cents"])
    if balance is not None and basis not in KNOWN_BASES:
        missing.append("balance_basis")
    # window_judged / window_passed are part of the review evidence.  If only
    # one is present the pair is unusable; report rather than guess.
    judged = snapshot.get("window_judged")
    passed = snapshot.get("window_passed")
    if (judged is None) != (passed is None):
        missing.append("window_judged")
    elif judged is not None:
        if (type(judged) is not int or type(passed) is not int
                or not (0 <= passed <= judged <= 50)):
            return {"usable": False, "reason": "window_invalid", "missing": ["window_judged"]}

    if missing:
        return {"usable": False, "reason": "snapshot_fields_missing",
                "missing": sorted(set(missing)), "age_seconds": age}

    if judged is not None:
        pause = quota.pause_status(judged=judged, passed=passed)
        if pause.get("triggered"):
            return {"usable": False, "reason": "review_paused",
                    "missing": [], "pause": pause, "age_seconds": age}

    return {
        "usable": True, "reason": None, "missing": [],
        "age_seconds": age,
        "observed": int(observed.timestamp()),
        "period_key": period_key(snapshot),
        "account_key": account_key(snapshot),
        "amount_cents": amount,
        "balance_cents": balance,
        "balance_basis": basis if basis in KNOWN_BASES else None,
        "tier": snapshot.get("effective_tier"),
        "window_judged": judged,
        "window_passed": passed,
    }


def _usage_sums(sql, account, period, st):
    # Net balances already cover the holds the platform saw. New local
    # reservations and settlements since observation must still be deducted.
    cutoff = st['observed']
    included = st['balance_basis'] in (BASIS_NET, BASIS_GROSS)
    row = sql.execute("""SELECT
       COALESCE(SUM(CASE WHEN state='settled' THEN settled_cents END),0),
       COALESCE(SUM(CASE WHEN state IN ('reserved','pending') THEN estimate_cents END),0),
       COALESCE(SUM(CASE WHEN state='settled' AND updated_at>=? THEN settled_cents
        WHEN state IN ('reserved','pending') AND (NOT ? OR created_at>=? OR state='pending')
        THEN estimate_cents END),0),
       COALESCE(SUM(CASE WHEN state='pending' THEN estimate_cents END),0)
       FROM quota_ledger WHERE account_key=? AND (period_key=? OR state IN ('reserved','pending'))""",
       (cutoff, included, cutoff, account, period)).fetchone()
    st.update(local_debit_cents=row[2],pending_cents=row[3])
    return row[0], row[1]


def _capacity(st, settled, open_cents):
    if st.get('balance_basis') not in KNOWN_BASES or st.get('balance_cents') is None:
        return None
    return max(0, st['balance_cents']-st['local_debit_cents'])


def _pre_review(st: Mapping[str, Any], settled: int, open_cents: int) -> dict:
    amount = st.get("amount_cents")
    balance = st.get("balance_cents")
    if amount and amount > 0:
        if balance is not None and st.get("balance_basis") in KNOWN_BASES:
            used = amount - balance + st.get("local_debit_cents",0)
        else:
            used = settled + open_cents
        percent = used * 100.0 / amount
        marks = {str(m): used * 100 >= amount * m for m in REVIEW_MARKS}
    else:
        used = settled + open_cents
        percent = None
        marks = {str(m): False for m in REVIEW_MARKS}
    return {
        "due": bool(amount and used * 100 >= amount * PREREVIEW_PERCENT),
        "used_cents": used,
        "base_cents": amount,
        "percent": round(percent, 2) if percent is not None else None,
        "marks": marks,
    }


def view(store, snapshot: Mapping[str, Any] | None = None, now=None) -> dict:
    """Read-only admission view for the main controller (includes missing)."""
    st = snapshot_status(snapshot, now)
    if not st.get("usable"):
        return {
            "schema": "relay-quota-ledger-view-v1",
            "usable": False,
            "reason": st.get("reason"),
            "missing": st.get("missing", []),
            "period_key": None,
            "available_cents": None,
        }
    account = st["account_key"]
    period = st["period_key"]
    with _tx(store) as sql:
        settled, open_cents = _usage_sums(sql, account, period, st)
    capacity = _capacity(st, settled, open_cents)
    out = {
        "schema": "relay-quota-ledger-view-v1",
        "usable": capacity is not None,
        "reason": None if capacity is not None else "capacity_unknown",
        "missing": [] if capacity is not None else ["balance_basis"],
        "period_key": period,
        "account_key": account,
        "tier": st.get("tier"),
        "reference": quota.quality_reference(st['tier'],st['window_judged'],st['window_passed'],
                                              inherited=snapshot.get('inherited',False)),
        "amount_cents": st.get("amount_cents"),
        "balance_cents": st.get("balance_cents"),
        "balance_basis": st.get("balance_basis"),
        "settled_cents": settled,
        "open_cents": open_cents,
        "pending_cents": st["pending_cents"],
        "reserved_cents": open_cents-st["pending_cents"],
        "available_cents": capacity,
        "pre_review": _pre_review(st, settled, open_cents),
        "window_judged": st.get("window_judged"),
        "window_passed": st.get("window_passed"),
    }
    return out


def admit(store, request_id: str, snapshot: Mapping[str, Any] | None,
          estimate_cents: int, *, now=None) -> dict:
    """Reserve ``estimate_cents`` for one unique request id, transactionally.

    The same request id is idempotent: a second admission returns the first
    decision instead of counting twice.  A missing/legacy snapshot or an
    ambiguous balance fails closed with the missing field names.
    """
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("quota_request_id_required")
    cents = _as_int(estimate_cents)
    if cents is None or cents < 0:
        raise ValueError("quota_estimate_invalid")
    st = snapshot_status(snapshot, now)
    if not st.get("usable"):
        return {"allowed": False, "reason": st.get("reason") or "snapshot_unusable",
                "missing": st.get("missing", []), "request_id": request_id,
                "state": None, "period_key": None}

    account = st["account_key"]
    period = st["period_key"]
    with _tx(store) as sql:
        existing = sql.execute(
            "SELECT * FROM quota_ledger WHERE request_id=?", (request_id,)).fetchone()
        if existing is not None:
            if (existing['state'] != STATE_RESERVED or existing['estimate_cents'] != cents
                    or existing['account_key'] != account or existing['period_key'] != period):
                return {'allowed':False,'reason':'reservation_conflict','request_id':request_id}
            meta = _meta_dict(existing)
            return {"allowed": True, "reused": True, "request_id": request_id,
                    "state": existing["state"], "period_key": existing["period_key"],
                    "estimate_cents": existing["estimate_cents"],
                    "pre_review": meta.get("pre_review")}
        settled, open_cents = _usage_sums(sql, account, period, st)
        capacity = _capacity(st, settled, open_cents)
        if capacity is None:
            return {"allowed": False, "reason": "capacity_unknown",
                    "missing": ["balance_basis"], "request_id": request_id,
                    "state": None, "period_key": period}
        if cents > capacity:
            return {"allowed": False, "reason": "insufficient_quota",
                    "missing": [], "request_id": request_id, "state": None,
                    "period_key": period, "available_cents": capacity,
                    "estimate_cents": cents}
        now_sec = _now_seconds(now)
        pr = _pre_review(st, settled, open_cents)
        meta = {"pre_review": pr, "amount_cents": st.get("amount_cents"),
                "balance_cents": st.get("balance_cents"),
                "balance_basis": st.get("balance_basis")}
        sql.execute(
            """INSERT INTO quota_ledger(request_id, account_key, period_key, state,
                   estimate_cents, settled_cents, reason, meta, created_at, updated_at)
               VALUES(?,?,?,?,?,NULL,'',?,?,?)""",
            (request_id, account, period, STATE_RESERVED, cents,
             json.dumps(meta, ensure_ascii=False), int(now_sec), int(now_sec)))
    return {"allowed": True, "reused": False, "request_id": request_id,
            "state": STATE_RESERVED, "period_key": period,
            "estimate_cents": cents, "available_cents_before": capacity,
            "pre_review": pr}


def _transition(store, request_id: str, state: str, *, settled_cents=None,
                reason: str = "") -> dict:
    with _tx(store) as sql:
        row = sql.execute(
            "SELECT * FROM quota_ledger WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "unknown_request", "request_id": request_id}
        current = row["state"]
        # Terminal states are final: a settled charge is never double counted
        # and a released reservation is never revived.
        if current == STATE_SETTLED:
            return {"ok": True, "changed": False, "state": current,
                    "settled_cents": row["settled_cents"], "request_id": request_id}
        if current == STATE_RELEASED:
            return {"ok": True, "changed": False, "state": current,
                    "settled_cents": 0, "request_id": request_id}
        sql.execute(
            "UPDATE quota_ledger SET state=?, settled_cents=?, reason=?, updated_at=? "
            "WHERE request_id=?",
            (state, settled_cents, reason, int(time.time()), request_id))
        return {"ok": True, "changed": True, "state": state,
                "settled_cents": settled_cents, "request_id": request_id}


def settle(store, request_id: str, settled_cents: int) -> dict:
    """Turn a reservation into a settled charge (idempotent, once)."""
    cents = _as_int(settled_cents)
    if cents is None or cents < 0:
        raise ValueError("quota_settled_invalid")
    return _transition(store, request_id, STATE_SETTLED, settled_cents=cents)


def release(store, request_id: str, reason: str = "") -> dict:
    """Release a reservation.  Only valid after confirmed not-sent."""
    return _transition(store, request_id, STATE_RELEASED,
                       settled_cents=0, reason=str(reason)[:200])


def _pending(store, request_id: str, reason: str) -> dict:
    return _transition(store, request_id, STATE_PENDING,
                       settled_cents=None, reason=str(reason)[:200])


def _settled_from_request(request: Mapping[str, Any]) -> int | None:
    """Settle amount in cents derived from the ledger row + policy price."""
    try:
        meta = request.get("meta")
        if isinstance(meta, str):
            meta = json.loads(meta)
        price = meta.get("price") if isinstance(meta, Mapping) else None
        result = quota.estimate_cost(dict(request), price)
    except Exception:
        return None
    if result.get("status") not in ("full_estimate", "platform_actual"):
        return None
    micros = result.get("amount_micros")
    if not isinstance(micros, int) or micros < 0:
        return None
    return (micros + MICROS_PER_CENT - 1) // MICROS_PER_CENT


def on_request_closed(store, request: Mapping[str, Any] | None) -> dict | None:
    """Settlement hook called by ledger.finish_request for every attempt.

    * complete + verified usage → settle the computed cost once.
    * complete but cost unknown → stay pending (待对账), reservation kept.
    * not sent (sent == 0) → release, but only that confirmed case.
    * sent but outcome not complete → stay pending; unknown is never released.
    """
    if not isinstance(request, Mapping):
        return None
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return None
    with _tx(store) as sql:
        row = sql.execute(
            "SELECT state FROM quota_ledger WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None
    if row["state"] in (STATE_SETTLED, STATE_RELEASED):
        return {"request_id": request_id, "state": row["state"], "changed": False}

    terminal = request.get("terminal") or "pending"
    sent = int(request.get("sent") or 0)
    if not sent:
        # Confirmed not sent: only this branch may release.
        return release(store, request_id, "not_sent:" + str(terminal)[:60])
    if terminal == "complete":
        cents = _settled_from_request(request)
        if cents is None:
            return _pending(store, request_id, "usage_unknown")
        return settle(store, request_id, cents)
    if terminal in ("error", "timeout", "cancelled", "unknown"):
        return _pending(store, request_id, "unconfirmed:" + str(terminal))
    return None


def _latest_request_id(store, key) -> str | None:
    """The pending request attempt this guard.budget call belongs to."""
    with store.tx() as sql:
        row = sql.execute(
            """SELECT r.request_id FROM ledger_requests r
               JOIN ledger_sessions s USING(session_id)
               WHERE s.run=? AND s.task=? AND r.terminal='pending'
               ORDER BY r.rowid DESC LIMIT 1""", (key[0], key[1])).fetchone()
    return row[0] if row is not None else None


def admit_for_budget(store, key, meta: Mapping[str, Any], estimate_micros: int, *, now=None) -> dict | None:
    """Wire guard.budget into the quota ledger.

    Returns ``None`` when no account snapshot exists (feature not configured,
    old saved flow).  Otherwise returns the decision and records it in meta;
    the caller raises when ``allowed`` is false.
    """
    snapshot = store.meta("account")
    if snapshot is None and not meta.get("attempt_id"):
        return None  # standalone per-task cost calculation, outside a live transport
    if snapshot is None:
        return {"allowed":False,"reason":"snapshot_missing"}
    estimate_cents = (int(estimate_micros) + MICROS_PER_CENT - 1) // MICROS_PER_CENT
    request_id = meta.get("attempt_id") or _latest_request_id(store, key)
    if request_id is None:
        # A budget call without a ledger request cannot be attributed to a
        # unique request id: fail closed rather than guess.
        return {"allowed": False, "reason": "quota_request_missing",
                "missing": ["request_id"], "request_id": None}
    decision = admit(store, request_id, snapshot, estimate_cents, now=now)
    if not decision.get('allowed'):
        from . import notices
        notices.emit(store,run=key[0],task=key[1],request_id=request_id,category='account',
                     stage='admission',code=decision['reason'],message='额度准入未通过，原请求未发送')
    try:
        meta["quota_admission"] = {
            "allowed": bool(decision.get("allowed")),
            "reason": decision.get("reason"),
            "period_key": decision.get("period_key"),
            "estimate_cents": estimate_cents,
            "request_id": request_id,
        }
    except TypeError:
        pass
    return decision


def dispatch_allowed(store, snapshot: Mapping[str, Any] | None, now=None) -> bool:
    """No fresh, attributable balance means no new work."""
    st = snapshot_status(snapshot, now)
    if not st.get("usable"):
        return False
    with _tx(store) as sql:
        settled, open_cents = _usage_sums(sql, st["account_key"], st["period_key"], st)
    capacity = _capacity(st, settled, open_cents)
    return capacity is not None and capacity > 0
