"""Broker-side helpers for the console's vision-model and Codex-version pages.

Only :func:`relay.web.operation` calls these functions.  They read and write
local files (``CONF/vision.json`` through :mod:`relay.vision_config`,
``CONF/updates.json`` and ``ROOT/update-status.json``) and never open a
network connection.  Stored secrets never enter any return value.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
import uuid
from pathlib import Path

from . import vision_config

UPDATE_STATUS_NAME = "update-status.json"
UPDATES_NAME = "updates.json"
UPDATE_LOCK_NAME = "updates.lock"

# The only three settings the console may change.  Defaults match the plan.
UPDATE_DEFAULTS = {"automatic": False, "auto_apply": False, "interval_hours": 24}
UPDATE_INTERVAL_MIN = 1
UPDATE_INTERVAL_MAX = 168
UPDATE_ACTIONS = ("check", "rollback")
UPDATE_ACTION_KEEP = 20

_MAX_STATUS_BYTES = 256 * 1024
_MAX_UPDATES_BYTES = 64 * 1024


class UpdateSettingsError(ValueError):
    """Static, user-facing error for the Codex version page."""


def _update_error(message):
    raise UpdateSettingsError(message)


def _short_text(value, limit):
    """Return a bounded string (or None) without trusting the stored type."""
    if not isinstance(value, str):
        return None
    value = value.replace("\x00", "")
    return value[:limit]


# ---------------------------------------------------------------------------
# Codex version page
# ---------------------------------------------------------------------------


def _empty_status():
    return {
        "present": False,
        "current": None,
        "previous": None,
        "latest": None,
        "checked_at": None,
        "verified": None,
        "error": None,
        "usage": {},
        "problem": "",
    }


def _checked_at(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


def read_update_status(root):
    """Read ROOT/update-status.json into a defensive, display-ready snapshot.

    Fields (per contract): current, previous, latest, checked_at (Unix
    seconds), verified, error, usage (mapping version -> count).  Missing or
    malformed data never raises; it is reported through present/problem.
    """
    out = _empty_status()
    path = Path(root) / UPDATE_STATUS_NAME
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return out
    except OSError:
        out["problem"] = "更新状态文件无法读取"
        return out
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        out["problem"] = "更新状态文件类型无效"
        return out
    if st.st_size > _MAX_STATUS_BYTES:
        out["problem"] = "更新状态文件过大"
        return out
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        out["problem"] = "更新状态文件格式无效"
        return out
    if not isinstance(data, dict):
        out["problem"] = "更新状态文件格式无效"
        return out

    out["present"] = True
    for key in ("current", "previous", "latest"):
        out[key] = _short_text(data.get(key), 120) or None

    out["checked_at"] = _checked_at(data.get("checked_at"))
    out["signature_verified"] = data.get("signature_verified") is True
    verified = data.get("verified")
    out["verified"] = verified if isinstance(verified, bool) else None
    out["error"] = _short_text(data.get("error"), 300) or None

    usage = data.get("usage")
    if isinstance(usage, dict):
        clean = {}
        for version, count in list(usage.items())[:200]:
            if (
                isinstance(version, str)
                and version
                and len(version) <= 120
                and isinstance(count, int)
                and not isinstance(count, bool)
                and 0 <= count <= 10**9
            ):
                clean[version] = count
        out["usage"] = clean
    return out


def _update_version(document):
    encoded = json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _validate_updates_for_save(value):
    if not isinstance(value, dict):
        _update_error("更新设置必须为对象")
    unknown = sorted(set(value) - set(UPDATE_DEFAULTS))
    if unknown:
        _update_error("更新设置包含不支持的字段")
    missing = sorted(set(UPDATE_DEFAULTS) - set(value))
    if missing:
        _update_error("更新设置缺少必需字段")
    out = {}
    for key in ("automatic", "auto_apply"):
        if type(value[key]) is not bool:
            _update_error("更新开关必须为布尔值")
        out[key] = value[key]
    interval = value["interval_hours"]
    if type(interval) is not int or not (
        UPDATE_INTERVAL_MIN <= interval <= UPDATE_INTERVAL_MAX
    ):
        _update_error("检查周期必须为 1–168 的整数小时")
    out["interval_hours"] = interval
    return out


def _coerce_stored_settings(value):
    """Tolerantly merge settings read from disk with defaults."""
    out = dict(UPDATE_DEFAULTS)
    if value is None:
        return out
    if not isinstance(value, dict):
        _update_error("更新设置文件格式无效")
    unknown = set(value) - set(UPDATE_DEFAULTS)
    if unknown:
        _update_error("更新设置文件包含不支持的字段")
    for key in ("automatic", "auto_apply"):
        if key in value:
            if type(value[key]) is not bool:
                _update_error("更新设置文件格式无效")
            out[key] = value[key]
    if "interval_hours" in value:
        interval = value["interval_hours"]
        if type(interval) is not int or not (
            UPDATE_INTERVAL_MIN <= interval <= UPDATE_INTERVAL_MAX
        ):
            _update_error("更新设置文件格式无效")
        out["interval_hours"] = interval
    return out


def _clean_action(raw):
    if not isinstance(raw, dict):
        _update_error("更新操作记录格式无效")
    action_id = raw.get("action_id")
    action = raw.get("action")
    if not isinstance(action_id, str) or not isinstance(action, str):
        _update_error("更新操作记录格式无效")
    if action not in UPDATE_ACTIONS:
        _update_error("更新操作记录格式无效")
    entry = {
        "action_id": action_id[:64],
        "action": action,
        "status": _short_text(raw.get("status"), 32) or "requested",
        "requested_at": _checked_at(raw.get("requested_at")),
    }
    if "completed_at" in raw and raw.get("completed_at") is not None:
        entry["completed_at"] = _checked_at(raw.get("completed_at"))
    message = _short_text(raw.get("message"), 200)
    if message:
        entry["message"] = message
    return entry


def _clean_actions(value):
    if value is None:
        return []
    if not isinstance(value, list):
        _update_error("更新操作记录格式无效")
    if len(value) > 100:
        _update_error("更新操作记录格式无效")
    out = []
    for item in value:
        out.append(_clean_action(item))
    return out


def _default_updates_document():
    return {"settings": dict(UPDATE_DEFAULTS), "actions": []}


def _normalize_updates_document(data):
    if not isinstance(data, dict):
        _update_error("更新设置文件格式无效")
    return {
        "settings": _coerce_stored_settings(data.get("settings")),
        "actions": _clean_actions(data.get("actions")),
    }


def _load_updates_document(directory):
    path = Path(directory) / UPDATES_NAME
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return _default_updates_document(), False
    except OSError:
        _update_error("更新设置文件无法读取")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        _update_error("更新设置文件类型无效")
    if st.st_size > _MAX_UPDATES_BYTES:
        _update_error("更新设置文件过大")
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        _update_error("更新设置文件损坏，请检查或恢复")
    return _normalize_updates_document(data), True


@contextlib.contextmanager
def _update_lock(directory):
    path = Path(directory) / UPDATE_LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(temporary)
    with contextlib.suppress(OSError):
        directory = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _write_updates_document(directory, document):
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    _atomic_write(Path(directory) / UPDATES_NAME, text)


def read_updates(directory):
    """Return the current updates.json view plus its CAS version token."""
    document, exists = _load_updates_document(directory)
    return {
        "exists": exists,
        "version": _update_version(document),
        "settings": document["settings"],
        "actions": document["actions"],
    }


def updates_view(root, directory):
    """Everything the Codex version page renders: settings + status snapshot."""
    view = read_updates(directory)
    view["status"] = read_update_status(root)
    if view['status']['present'] and not view['status']['problem']:
        try:
            states=json.loads((Path(root)/UPDATE_STATUS_NAME).read_text()).get('consumed',{})
            for action in view['actions']:
                actual=states.get(action['action_id'])
                if actual in ('running','failed','done'):
                    action['status']=actual
        except (AttributeError,ValueError,OSError):
            pass
    view["now"] = int(time.time())
    return view


def save_update_settings(directory, values, version):
    """Save the three update settings with compare-and-swap on `version`."""
    with _update_lock(directory):
        current = read_updates(directory)
        if not isinstance(version, str) or version != current["version"]:
            _update_error("更新设置已被修改，请刷新后重试")
        settings = _validate_updates_for_save(values)
        document, _ = _load_updates_document(directory)
        document["settings"] = settings
        _write_updates_document(directory, document)
        return read_updates(directory)


def _canonical_action_id(value):
    if not isinstance(value, str):
        _update_error("动作编号必须为 UUID")
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        _update_error("动作编号必须为 UUID")


def request_update_action(directory, action, action_id, version):
    """Append a one-shot `check`/`rollback` request idempotently by UUID.

    Replaying the same action_id with the same action returns the stored
    request and does not append a second row.  A fresh UUID requires a
    matching `version` (compare-and-swap).
    """
    if action not in UPDATE_ACTIONS:
        _update_error("更新操作必须为 check 或 rollback")
    normalized = _canonical_action_id(action_id)
    with _update_lock(directory):
        current = read_updates(directory)
        for entry in current["actions"]:
            if entry["action_id"] == normalized:
                if entry["action"] != action:
                    _update_error("动作编号已用于其他操作")
                result = dict(current)
                result["duplicate"] = True
                result["requested"] = entry
                return result
        if not isinstance(version, str) or version != current["version"]:
            _update_error("更新设置已被修改，请刷新后重试")
        document, _ = _load_updates_document(directory)
        entry = {
            "action_id": normalized,
            "action": action,
            "status": "requested",
            "requested_at": int(time.time()),
        }
        document["actions"] = (document["actions"] + [entry])[-UPDATE_ACTION_KEEP:]
        _write_updates_document(directory, document)
        result = read_updates(directory)
        result["duplicate"] = False
        result["requested"] = entry
        return result


# ---------------------------------------------------------------------------
# Vision model page
# ---------------------------------------------------------------------------


def vision_view(directory):
    """Read-only view of vision_config plus safe history and metadata."""
    config = vision_config.read_config(directory)
    try:
        allowlist = vision_config.load_allowlist(directory)
        allowlist_error = ""
    except ValueError as exc:
        allowlist = []
        allowlist_error = str(exc)[:200]
    return {
        "config": config,
        "history": vision_config.history(directory),
        "allowlist": allowlist,
        "allowlist_error": allowlist_error,
        "defaults": dict(vision_config.PROFILE_DEFAULTS),
        "limits": {
            "max_profiles": vision_config.MAX_PROFILES,
            "history_keep": vision_config.HISTORY_KEEP,
        },
        "now": int(time.time()),
    }


def vision_save(
    directory,
    values,
    version,
    api_key=None,
    api_key_profile=None,
    clear_key_profile=None,
    key_updates=None,
):
    """Save vision settings through the merged vision_config contract.

    Secret parameters are write-only: an empty api_key means "unchanged".
    ``key_updates`` is the batch form (profile id -> new secret / None to
    clear / "" to keep).  It cannot be mixed with the legacy single-key
    fields.  The returned view never includes the secret.
    """
    if not isinstance(values, dict) or not isinstance(version, str):
        raise ValueError("视觉设置参数无效")
    if api_key == "":
        api_key = None
    if api_key is not None and not isinstance(api_key, str):
        raise vision_config.VisionConfigError("视觉密钥无效")
    if api_key_profile == "":
        api_key_profile = None
    if clear_key_profile == "":
        clear_key_profile = None
    if api_key_profile is not None and not isinstance(api_key_profile, str):
        raise ValueError("视觉设置参数无效")
    if clear_key_profile is not None and not isinstance(clear_key_profile, str):
        raise ValueError("视觉设置参数无效")

    saved = vision_config.save_config(
        directory,
        values,
        version,
        api_key=api_key,
        api_key_profile=api_key_profile,
        clear_key_profile=clear_key_profile,
        key_updates=key_updates,
    )
    view = vision_view(directory)
    notice = saved.get("notice") if isinstance(saved, dict) else None
    if isinstance(notice, str) and notice:
        view["notice"] = notice
    return view


def vision_set_enabled(directory, enabled, version):
    """Toggle vision enablement (still requires a ready default profile)."""
    if type(enabled) is not bool:
        raise vision_config.VisionConfigError("启用开关必须为布尔值")
    if not isinstance(version, str):
        raise ValueError("视觉设置参数无效")
    vision_config.set_enabled(directory, enabled, version)
    return vision_view(directory)


def vision_rollback(directory, snapshot_id=None, version=None):
    """Restore a non-secret vision snapshot (secrets are never restored)."""
    if snapshot_id is not None and not isinstance(snapshot_id, str):
        raise ValueError("视觉设置参数无效")
    if not isinstance(version, str):
        raise ValueError("视觉设置参数无效")
    vision_config.rollback(directory, snapshot_id=snapshot_id, version=version)
    return vision_view(directory)
