"""Read-only snapshot of Relay runtime state for the local dashboard.

``snapshot(root)`` only reads: it opens ``root/jobs.db`` through SQLite's
``mode=ro`` URI, parses cached scheduler meta JSON, and asks
``systemctl is-active codex-relay.service``. It never writes the database,
never starts the browser helper or a container, and never uses the network.

The result is a fixed, whitelisted shape. Task specs, goals, questions,
answers, repositories, paths and keys are never selected or returned.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote

from . import account

STATES = ("paused", "queued", "running", "waiting", "done", "failed", "blocked", "cancelled", "stopped", "handoff_ready")
RECENT_RUNS = 30
SERVICE_NAME = "codex-relay.service"
SERVICE_TIMEOUT = 2

_SERVICE_STATES = frozenset(
    {
        "active",
        "inactive",
        "failed",
        "activating",
        "deactivating",
        "reloading",
        "maintenance",
        "refreshing",
        "unknown",
    }
)
_FORECAST_FIELDS = (
    "due",
    "boundary",
    "advisory",
    "band",
    "action",
    "current_limit",
    "suggested_limit",
    "max_limit",
    "dedupe_key",
)
_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SAFE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _service_state() -> str:
    """Return the actual systemd state, or ``unknown`` when it cannot be read."""
    try:
        completed = subprocess.run(
            ["systemctl", "is-active", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=SERVICE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = (completed.stdout or "").strip().splitlines()
    state = lines[0].strip() if lines else ""
    return state if state in _SERVICE_STATES else "unknown"


def _nonneg(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return number if number >= 0 else 0


def _created_seconds(value: object) -> int:
    """Normalise ``runs.created`` (stored by Store.submit as time.time_ns())."""
    number = _nonneg(value)
    if number >= 10**15:
        return number // 1_000_000_000
    if number >= 10**12:
        return number // 1000
    return number


def _loads(value: object) -> object:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value, parse_constant=lambda _: None)
    except (TypeError, ValueError):
        return None


def _account_snapshot(value: object) -> dict | None:
    """Whitelist the cached ``account.read_status()`` result.

    Success snapshots ship ``{"ok": True, ...SNAPSHOT_FIELDS}``. A failed
    collection is a small object with a code-like ``error`` (never raw
    stdout); the page uses it to tell "no sample yet" from "collection failed".
    """
    if not isinstance(value, dict):
        return None
    if value.get("ok") is False:
        code = value.get("error")
        if isinstance(code, str) and _SAFE_CODE.fullmatch(code):
            return {"ok": False, "error": code}
        return {"ok": False}
    try:
        clean = account.normalize_snapshot(value)
    except Exception:
        clean = None
    if clean is None:
        return None
    if value.get("ok") is True:
        return {"ok": True, **clean}
    return clean


def _forecast_snapshot(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    out = {}
    for key in _FORECAST_FIELDS:
        if key not in value:
            continue
        item = value[key]
        if isinstance(item, (bool, int, float)) or item is None or (
            isinstance(item, str) and len(item) <= 128
        ):
            out[key] = item
    return out or None


def _last_failure(value: object) -> dict | None:
    """A small, code-like error summary; free text is never copied."""
    if not isinstance(value, dict):
        return None
    out = {}
    reason = value.get("reason")
    if isinstance(reason, str) and _SAFE_CODE.fullmatch(reason):
        out["reason"] = reason
    when = value.get("time")
    if isinstance(when, (int, float)) and not isinstance(when, bool) and when >= 0:
        out["time"] = int(when)
    return out or None


def _integration(root: Path, run_id: str) -> str | None:
    path = root / run_id / "integration.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    state = value.get("state") if isinstance(value, dict) else None
    return state if state in ("verified", "blocked") else None


def _read_database(root: Path) -> dict:
    empty = {
        "database": "unavailable",
        "counts": {state: 0 for state in STATES},
        "account": None,
        "forecast": None,
        "last_failure": None,
        "runs": [],
    }
    connection = None
    try:
        connection = sqlite3.connect(
            "file:" + quote(str(root / "jobs.db"), safe="/") + "?mode=ro",
            uri=True,
            timeout=1.0,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
    except (sqlite3.Error, ValueError):
        if connection is not None:
            connection.close()
        return empty
    try:
        counts = {state: 0 for state in STATES}
        for row in connection.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"):
            if row["state"] in counts:
                counts[row["state"]] = int(row["n"])

        run_rows = connection.execute(
            "SELECT id, created FROM runs ORDER BY created DESC, rowid DESC LIMIT ?",
            (RECENT_RUNS,),
        ).fetchall()
        valid = [
            (row["id"], _created_seconds(row["created"]))
            for row in run_rows
            if isinstance(row["id"], str) and _SAFE_ID.fullmatch(row["id"])
        ]
        ids = [run_id for run_id, _ in valid]
        jobs: dict[str, list[dict]] = {run_id: [] for run_id in ids}
        if ids:
            marks = ",".join("?" for _ in ids)
            rows = connection.execute(
                "SELECT run,name,state,session,calls,tools,tokens,humans,reason "
                f"FROM jobs WHERE run IN ({marks}) ORDER BY rowid",
                ids,
            ).fetchall()
            for row in rows:
                bucket = jobs.get(row["run"])
                if bucket is None:
                    continue
                state = row["state"] if row["state"] in STATES else "unknown"
                name = row["name"] if isinstance(row["name"], str) and _SAFE_NAME.fullmatch(row["name"]) else ""
                reason = row["reason"] if isinstance(row["reason"], str) and _SAFE_CODE.fullmatch(row["reason"]) else ""
                bucket.append(
                    {
                        "name": name,
                        "state": state,
                        "session": _nonneg(row["session"]),
                        "calls": _nonneg(row["calls"]),
                        "tools": _nonneg(row["tools"]),
                        "tokens": _nonneg(row["tokens"]),
                        "humans": _nonneg(row["humans"]),
                        "reason": reason,
                    }
                )

        try:
            meta_rows = connection.execute(
                "SELECT key, value FROM meta WHERE key IN ('account','forecast','last_failure')"
            ).fetchall()
            meta = {row["key"]: _loads(row["value"]) for row in meta_rows}
        except sqlite3.Error:
            meta = {}
    except sqlite3.Error:
        return empty
    finally:
        connection.close()

    runs = [
        {
            "id": run_id,
            "created": created,
            "jobs": jobs.get(run_id, []),
            "integration": _integration(root, run_id),
        }
        for run_id, created in valid
    ]
    return {
        "database": "ok",
        "counts": counts,
        "account": _account_snapshot(meta.get("account")),
        "forecast": _forecast_snapshot(meta.get("forecast")),
        "last_failure": _last_failure(meta.get("last_failure")),
        "runs": runs,
    }


def snapshot(root: Path) -> dict:
    """Return the fixed read-only state snapshot for a Relay data directory."""
    root = Path(root)
    state = _read_database(root)
    return {
        "service": _service_state(),
        "database": state["database"],
        "counts": state["counts"],
        "account": state["account"],
        "forecast": state["forecast"],
        "last_failure": state["last_failure"],
        "runs": state["runs"],
    }


__all__ = ["snapshot"]
