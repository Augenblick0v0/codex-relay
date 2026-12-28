"""Material inventories, authorisations, and patch-summary verification.

This module is the offline, deterministic material layer used by the relay
review flow.  It records *what* was allowed to be sent (never the text
itself in the compact forms) and checks that the patch a review sees is the
same patch that was reported.

The vocabulary follows the relay plan:

* an **inventory** is the actual ordered material list of one outbound
  request (prompt text, screenshots, quoted files, ...);
* an **authorisation** references inventory entries by content digest only
  and is bound to the whole inventory digest;
* a **patch summary** names the changed paths and their content digests and
  can be bound to the exact patch bytes;
* :func:`review` only ever reports ``pending`` -- it has no auto-approval
  branch.

Everything here is local: no network, no model calls, no credentials.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .workspace import WorkspaceError, manifest_diff, validate_manifest

INVENTORY_VERSION = 1
AUTHORIZATION_VERSION = 1
PATCH_SUMMARY_VERSION = 1

MAX_ENTRY_BYTES = 4 * 1024 * 1024
_HEX = frozenset("0123456789abcdef")


class MaterialError(ValueError):
    """Raised when material data is malformed or fails a structural check."""


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX for ch in value)


def _json_copy(value: object) -> object:
    """Return a JSON-round-tripped copy, rejecting non-JSON values."""

    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError):
        raise MaterialError("value is not JSON data") from None


def _id_list(value: object, field: str) -> list[str]:
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise MaterialError(field + " must be a list of strings")
    for item in items:
        if not isinstance(item, str) or not item:
            raise MaterialError(field + " must be a list of strings")
    if len(set(items)) != len(items):
        raise MaterialError("duplicate id in " + field)
    return items


# ---------------------------------------------------------------------------
# Permission policy: only an explicit allow is open


PERMISSION_ALLOWED = "allowed"
PERMISSION_BLOCKED = "blocked"
PERMISSION_UNKNOWN = "unknown"


def permission_state(value: object) -> str:
    """Classify a platform/permission claim; anything unclear is unknown."""

    if value is True or value in ("allow", "allowed", "approved"):
        return PERMISSION_ALLOWED
    if value is False or value in ("deny", "denied", "blocked", "forbidden", "rejected"):
        return PERMISSION_BLOCKED
    return PERMISSION_UNKNOWN


def permission_granted(value: object) -> bool:
    """Default-closed gate: only an explicit allow returns True."""

    return permission_state(value) == PERMISSION_ALLOWED


# ---------------------------------------------------------------------------
# Inventory


def inventory_digest(entries: Sequence[Mapping[str, object]]) -> str:
    """Return the canonical digest of the ordered inventory entries."""

    try:
        rows = [[item["id"], item["kind"], item["sha256"], item["size"]] for item in entries]
    except (KeyError, TypeError):
        raise MaterialError("inventory entry is invalid") from None
    rows.sort(key=lambda row: str(row[0]))
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalise_material(item: Mapping[str, object], seen: set[str]) -> dict:
    if not isinstance(item, Mapping):
        raise MaterialError("inventory item must be an object")
    mid = item.get("id")
    if not isinstance(mid, str) or not mid or any(ord(ch) < 32 for ch in mid):
        raise MaterialError("inventory item needs a printable id")
    if mid in seen:
        raise MaterialError("duplicate material id: " + mid)
    seen.add(mid)
    kind = item.get("kind", "text")
    if not isinstance(kind, str) or not kind:
        raise MaterialError("inventory item kind is invalid")

    text = item.get("text")
    raw = item.get("bytes")
    if text is not None and raw is not None:
        raise MaterialError("inventory item has both text and bytes")
    if raw is not None:
        if not isinstance(raw, (bytes, bytearray)):
            raise MaterialError("inventory item bytes must be bytes")
        data = bytes(raw)
        # A bytes item is summarised only: the raw payload is not retained.
        entry = {"id": mid, "kind": kind, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    else:
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise MaterialError("inventory item text must be text")
        data = text.encode("utf-8")
        if len(data) > MAX_ENTRY_BYTES:
            raise MaterialError("inventory item is too large: " + mid)
        entry = {
            "id": mid,
            "kind": kind,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "text": text,
        }

    label = item.get("label")
    if label is not None:
        if not isinstance(label, str):
            raise MaterialError("inventory item label must be text")
        entry["label"] = label
    media_type = item.get("media_type")
    if media_type is not None:
        if not isinstance(media_type, str):
            raise MaterialError("inventory item media_type must be text")
        entry["media_type"] = media_type
    metadata = item.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise MaterialError("inventory item metadata must be an object")
        entry["metadata"] = _json_copy(dict(metadata))
    return entry


def build_inventory(
    items: Sequence[Mapping[str, object]],
    *,
    name: str = "materials",
    metadata: Mapping[str, object] | None = None,
    chunk_chars: int | None = 1600,
) -> dict:
    """Build the actual-content inventory for one outbound request.

    ``items`` is the ordered material list.  Each item needs ``id`` and a
    ``text`` (or binary ``bytes``); ``kind`` defaults to ``"text"``.  The
    returned inventory contains per-entry ``sha256``/``size`` values, a
    whole-list ``digest`` and (when requested) line-windowed ``chunks``.
    """

    if not isinstance(name, str) or not name:
        raise MaterialError("inventory name is invalid")
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
        raise MaterialError("inventory items must be a sequence")

    seen: set[str] = set()
    entries = [_normalise_material(item, seen) for item in items]
    inventory = {
        "version": INVENTORY_VERSION,
        "name": name,
        "count": len(entries),
        "total_bytes": sum(int(entry["size"]) for entry in entries),
        "digest": inventory_digest(entries),
        "entries": entries,
    }
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise MaterialError("inventory metadata must be an object")
        inventory["metadata"] = _json_copy(dict(metadata))
    if chunk_chars is not None:
        inventory["chunks"] = split_inventory(inventory, chunk_chars)["chunks"]
    return inventory


def validate_inventory(inventory: object) -> dict:
    """Validate an untrusted inventory and return it unchanged."""

    if not isinstance(inventory, dict) or inventory.get("version") != INVENTORY_VERSION:
        raise MaterialError("inventory is invalid")
    entries = inventory.get("entries")
    if not isinstance(entries, list):
        raise MaterialError("inventory is invalid")
    seen: set[str] = set()
    total = 0
    for item in entries:
        if not isinstance(item, dict):
            raise MaterialError("inventory entry is invalid")
        mid = item.get("id")
        if not isinstance(mid, str) or not mid or any(ord(ch) < 32 for ch in mid) or mid in seen:
            raise MaterialError("inventory entry is invalid")
        seen.add(mid)
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind:
            raise MaterialError("inventory entry is invalid")
        sha = item.get("sha256")
        size = item.get("size")
        if not _is_sha256(sha) or type(size) is not int or size < 0:
            raise MaterialError("inventory entry is invalid")
        if "text" in item:
            text = item["text"]
            if not isinstance(text, str):
                raise MaterialError("inventory entry is invalid")
            raw = text.encode("utf-8")
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                raise MaterialError("inventory entry digest mismatch")
        if "bytes" in item:
            raise MaterialError("inventory must not retain raw bytes")
        total += size
    if inventory.get("count") != len(entries) or inventory.get("total_bytes") != total:
        raise MaterialError("inventory counts are invalid")
    try:
        if inventory.get("digest") != inventory_digest(entries):
            raise MaterialError("inventory digest mismatch")
    except (KeyError, TypeError):
        raise MaterialError("inventory is invalid") from None
    return inventory


def split_inventory(inventory: Mapping[str, object], chars: int = 1600) -> dict:
    """Window textual inventory entries into small, individually addressed chunks."""

    checked = validate_inventory(inventory)
    if type(chars) is not int or chars <= 0:
        raise MaterialError("chunk size is invalid")
    chunks: list[dict] = []
    for entry in checked["entries"]:
        text = entry.get("text")
        if not isinstance(text, str) or not text:
            continue
        part = 0
        for start in range(0, len(text), chars):
            part += 1
            piece = text[start : start + chars]
            raw = piece.encode("utf-8")
            chunks.append(
                {
                    "id": str(entry["id"]) + "#" + str(part),
                    "source_id": entry["id"],
                    "kind": entry["kind"],
                    "part": part,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                    "text": piece,
                }
            )
    return {
        "version": 1,
        "inventory_digest": checked["digest"],
        "chars": chars,
        "count": len(chunks),
        "chunks": chunks,
    }


# ---------------------------------------------------------------------------
# Authorisation list


def _authorization_digest(body: Mapping[str, object]) -> str:
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _authorization_body(authorization: Mapping[str, object]) -> dict:
    return {
        "version": authorization.get("version"),
        "inventory_digest": authorization.get("inventory_digest"),
        "decision": authorization.get("decision"),
        "allowed": authorization.get("allowed"),
        "allowed_entries": authorization.get("allowed_entries"),
        "denied_count": authorization.get("denied_count"),
        "reason": authorization.get("reason"),
        "approved_by": authorization.get("approved_by"),
        "authorized_at": authorization.get("authorized_at"),
        "max_uses": authorization.get("max_uses"),
        "destination": authorization.get("destination"),
    }


def build_authorization(
    inventory: Mapping[str, object],
    allowed: Iterable[str],
    *,
    decision: str = "approved",
    reason: str = "",
    approved_by: str | None = None,
    authorized_at: str | None = None,
    max_uses: int | None = None,
    destination: str | None = None,
) -> dict:
    """Record which inventory ids the user expressly allowed.

    The authorisation never copies material text: it only stores entry ids
    and their content digests and is bound to the inventory's whole digest.
    ``destination`` optionally pins the approved outbound destination; a
    later destination change is then reported as a mismatch.
    """

    checked = validate_inventory(inventory)
    allowed_ids = _id_list(list(allowed), "allowed")
    entries = {str(item["id"]): item for item in checked["entries"]}
    for mid in allowed_ids:
        if mid not in entries:
            raise MaterialError("unknown material id: " + mid)
    if decision not in ("approved", "rejected", "pending"):
        raise MaterialError("authorisation decision is invalid")
    if not isinstance(reason, str):
        raise MaterialError("authorisation reason is invalid")
    for field_value in (approved_by, authorized_at):
        if field_value is not None and not isinstance(field_value, str):
            raise MaterialError("authorisation metadata is invalid")
    if max_uses is not None and (type(max_uses) is not int or max_uses < 0):
        raise MaterialError("authorisation max_uses is invalid")
    if destination is not None and not isinstance(destination, str):
        raise MaterialError("authorisation destination is invalid")

    allowed_entries = [
        {"id": mid, "sha256": entries[mid]["sha256"], "size": entries[mid]["size"]}
        for mid in allowed_ids
    ]
    authorization = {
        "version": AUTHORIZATION_VERSION,
        "inventory_digest": checked["digest"],
        "decision": decision,
        "allowed": allowed_ids,
        "allowed_entries": allowed_entries,
        "denied_count": len(entries) - len(allowed_ids),
        "reason": reason,
        "approved_by": approved_by,
        "authorized_at": authorized_at,
        "max_uses": max_uses,
        "destination": destination,
    }
    authorization["digest"] = _authorization_digest(_authorization_body(authorization))
    return authorization


def validate_authorization(authorization: object, inventory: Mapping[str, object] | None = None) -> dict:
    """Validate an authorisation structurally and against its inventory."""

    if not isinstance(authorization, dict) or authorization.get("version") != AUTHORIZATION_VERSION:
        raise MaterialError("authorization is invalid")
    if authorization.get("decision") not in ("approved", "rejected", "pending"):
        raise MaterialError("authorization is invalid")
    allowed = _id_list(authorization.get("allowed"), "allowed")
    allowed_entries = authorization.get("allowed_entries")
    if not isinstance(allowed_entries, list) or len(allowed_entries) != len(allowed):
        raise MaterialError("authorization is invalid")
    for index, entry in enumerate(allowed_entries):
        if not isinstance(entry, dict):
            raise MaterialError("authorization is invalid")
        if entry.get("id") != allowed[index] or not _is_sha256(entry.get("sha256")):
            raise MaterialError("authorization is invalid")
        if type(entry.get("size")) is not int or entry["size"] < 0:
            raise MaterialError("authorization is invalid")
    if authorization.get("digest") != _authorization_digest(_authorization_body(authorization)):
        raise MaterialError("authorization digest mismatch")
    if inventory is not None:
        checked = validate_inventory(inventory)
        if authorization.get("inventory_digest") != checked["digest"]:
            raise MaterialError("authorization binds a different inventory")
        entries = {str(item["id"]): item for item in checked["entries"]}
        for entry in allowed_entries:
            actual = entries.get(str(entry["id"]))
            if actual is None or actual["sha256"] != entry["sha256"] or actual["size"] != entry["size"]:
                raise MaterialError("authorization entry is not in its inventory")
    return authorization


def verify_authorization(
    authorization: object,
    inventory: Mapping[str, object] | None = None,
    *,
    require_approved: bool = True,
    destination: str | None = None,
) -> dict:
    """Return a review report; ``ok`` is false for any mismatch or pending state.

    Supplying the *current* inventory catches newly added material: its
    digest no longer matches the authorisation, so the caller must ask the
    user again instead of reusing the old approval.
    """

    try:
        checked = validate_authorization(authorization)
    except MaterialError:
        return {"ok": False, "reasons": ["invalid_authorization"], "allowed": [], "denied": [], "decision": None}
    reasons: list[str] = []
    if require_approved and checked["decision"] != "approved":
        reasons.append("not_approved")
    if destination is not None and checked.get("destination") != destination:
        reasons.append("destination_mismatch")
    denied: list[str] = []
    if inventory is not None:
        try:
            current = validate_inventory(inventory)
        except MaterialError:
            return {"ok": False, "reasons": ["invalid_inventory"], "allowed": list(checked["allowed"]), "denied": [], "decision": checked["decision"]}
        if checked["inventory_digest"] != current["digest"]:
            reasons.append("inventory_changed")
        else:
            entries = {str(item["id"]): item for item in current["entries"]}
            for entry in checked["allowed_entries"]:
                actual = entries.get(str(entry["id"]))
                if actual is None or actual["sha256"] != entry["sha256"] or actual["size"] != entry["size"]:
                    reasons.append("authorization_entry_mismatch")
                    break
        all_ids = [str(item["id"]) for item in current["entries"]]
        denied = sorted(set(all_ids) - set(checked["allowed"]))
    return {
        "ok": not reasons,
        "reasons": reasons,
        "allowed": list(checked["allowed"]),
        "denied": denied,
        "decision": checked["decision"],
        "inventory_digest": checked["inventory_digest"],
    }


def authorization_allows(
    authorization: object, inventory: Mapping[str, object], entry_id: str
) -> bool:
    report = verify_authorization(authorization, inventory)
    return bool(report["ok"] and entry_id in report["allowed"])


# ---------------------------------------------------------------------------
# Patch summary binding


def _patch_entry(entry: object) -> dict:
    if not isinstance(entry, Mapping):
        raise MaterialError("patch summary entry is invalid")
    path = entry.get("path")
    ident = entry.get("id", path)
    if not isinstance(path, str) or not path:
        path = ident
    if not isinstance(ident, str) or not ident:
        ident = path
    if not isinstance(path, str) or not path or not isinstance(ident, str) or not ident:
        raise MaterialError("patch summary entry is invalid")
    sha = entry.get("sha256")
    size = entry.get("size")
    if not _is_sha256(sha) or type(size) is not int or size < 0:
        raise MaterialError("patch summary entry is invalid")
    return {"id": ident, "path": path, "sha256": sha, "size": size}


def _text_ids(value: object, field: str) -> list[str]:
    if value is None:
        return []
    return _id_list(value, field)


def patch_summary_digest(summary: Mapping[str, object]) -> str:
    """Canonical digest of a patch summary body."""

    try:
        changed = sorted(
            ([entry["id"], entry["path"], entry["sha256"], entry["size"]] for entry in summary["changed"]),
            key=lambda row: (str(row[1]), str(row[0])),
        )
        body = {
            "version": summary["version"],
            "base": summary.get("base", ""),
            "base_digest": summary.get("base_digest"),
            "post_digest": summary.get("post_digest"),
            "changed": changed,
            "added": sorted(summary.get("added", [])),
            "removed": sorted(summary.get("removed", [])),
        }
    except (KeyError, TypeError):
        raise MaterialError("patch summary is invalid") from None
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_patch_summary(
    changed: Sequence[Mapping[str, object]] | None = None,
    *,
    added: Iterable[str] = (),
    removed: Iterable[str] = (),
    base: str = "",
    pre_manifest: Mapping[str, object] | None = None,
    post_manifest: Mapping[str, object] | None = None,
) -> dict:
    """Build a patch's change summary: paths, digests, and manifest linkage.

    ``changed`` entries need ``path`` and ``sha256``/``size`` (``id`` is
    optional and defaults to the path).  ``pre_manifest``/``post_manifest``
    optionally anchor the summary to the before/after content manifests.
    """

    entries = [_patch_entry(item) for item in (changed or [])]
    ids = [entry["id"] for entry in entries]
    if len(set(ids)) != len(ids):
        raise MaterialError("duplicate id in changed")
    added_ids = _text_ids(added, "added")
    removed_ids = _text_ids(removed, "removed")
    if set(added_ids) & set(removed_ids):
        raise MaterialError("added and removed overlap")
    if (set(added_ids) | set(removed_ids)) & set(ids):
        raise MaterialError("changed overlaps added or removed")

    summary = {
        "version": PATCH_SUMMARY_VERSION,
        "base": base if isinstance(base, str) else "",
        "base_digest": None,
        "post_digest": None,
        "changed": entries,
        "added": added_ids,
        "removed": removed_ids,
    }
    if pre_manifest is not None:
        summary["base_digest"] = validate_manifest(pre_manifest)["digest"]
    if post_manifest is not None:
        summary["post_digest"] = validate_manifest(post_manifest)["digest"]
    summary["digest"] = patch_summary_digest(summary)
    return summary


def validate_patch_summary(summary: object) -> dict:
    """Validate an untrusted patch summary, including optional binding fields."""

    if not isinstance(summary, dict) or summary.get("version") != PATCH_SUMMARY_VERSION:
        raise MaterialError("patch summary is invalid")
    changed = summary.get("changed")
    added = summary.get("added")
    removed = summary.get("removed")
    if not isinstance(changed, list) or not isinstance(added, list) or not isinstance(removed, list):
        raise MaterialError("patch summary is invalid")
    for item in changed:
        if not isinstance(item, dict) or set(item) != {"id", "path", "sha256", "size"}:
            raise MaterialError("patch summary is invalid")
        if not isinstance(item["id"], str) or not item["id"]:
            raise MaterialError("patch summary is invalid")
        if not isinstance(item["path"], str) or not item["path"]:
            raise MaterialError("patch summary is invalid")
        if not _is_sha256(item["sha256"]) or type(item["size"]) is not int or item["size"] < 0:
            raise MaterialError("patch summary is invalid")
    for value in list(added) + list(removed):
        if not isinstance(value, str) or not value:
            raise MaterialError("patch summary is invalid")
    if len(set(added)) != len(added) or len(set(removed)) != len(removed):
        raise MaterialError("patch summary is invalid")
    if summary.get("digest") != patch_summary_digest(summary):
        raise MaterialError("patch summary digest mismatch")
    if "patch_sha256" in summary:
        if not _is_sha256(summary["patch_sha256"]):
            raise MaterialError("patch summary is invalid")
        if type(summary.get("patch_size")) is not int or summary["patch_size"] < 0:
            raise MaterialError("patch summary is invalid")
        expected_binding = _binding_digest(summary["digest"], summary["patch_sha256"], summary["patch_size"])
        if summary.get("binding_digest") != expected_binding:
            raise MaterialError("patch summary binding mismatch")
    elif "binding_digest" in summary or "patch_size" in summary:
        raise MaterialError("patch summary is invalid")
    return summary


def _binding_digest(summary_digest: str, patch_sha256: str, patch_size: int) -> str:
    body = [summary_digest, patch_sha256, patch_size]
    payload = json.dumps(body, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def bind_patch_summary(
    summary: Mapping[str, object],
    *,
    patch: Path | str | None = None,
    patch_text: str | bytes | None = None,
) -> dict:
    """Bind a patch summary to the exact patch bytes (hash + size).

    Provide exactly one of a path or the patch text.  If the summary already
    carries a different bound hash this raises: a binding is not rewritten.
    """

    checked = validate_patch_summary(summary)
    if (patch is None) == (patch_text is None):
        raise MaterialError("provide exactly one patch source")
    if patch is not None:
        try:
            data = Path(patch).read_bytes()
        except OSError:
            raise MaterialError("patch cannot be read") from None
    elif isinstance(patch_text, str):
        data = patch_text.encode("utf-8")
    elif isinstance(patch_text, bytes):
        data = patch_text
    else:
        raise MaterialError("patch text is invalid")
    digest = hashlib.sha256(data).hexdigest()
    if checked.get("patch_sha256") is not None and checked["patch_sha256"] != digest:
        raise MaterialError("patch does not match the bound summary")
    bound = dict(checked)
    bound["patch_sha256"] = digest
    bound["patch_size"] = len(data)
    bound["binding_digest"] = _binding_digest(bound["digest"], digest, len(data))
    return bound


def verify_patch_summary(
    summary: object,
    *,
    expected: Mapping[str, object] | None = None,
    actual: Mapping[str, object] | None = None,
    patch_blob: str | bytes | None = None,
    require_bound: bool = False,
) -> dict:
    """Re-check a patch summary against the manifests and patch bytes.

    Any missing anchor is simply not checked; the returned ``ok`` means
    "everything supplied agreed".  Pass both ``expected`` and ``actual`` for
    the full before/after check; pass ``patch_blob`` to confirm the patch
    bytes, and ``require_bound`` to refuse an unbound summary.
    """

    try:
        checked = validate_patch_summary(summary)
    except MaterialError:
        return {"ok": False, "reasons": ["invalid_summary"]}

    reasons: list[str] = []
    if require_bound and checked.get("patch_sha256") is None:
        reasons.append("patch_not_bound")
    if patch_blob is not None:
        if isinstance(patch_blob, str):
            data = patch_blob.encode("utf-8")
        elif isinstance(patch_blob, bytes):
            data = patch_blob
        else:
            return {"ok": False, "reasons": ["invalid_summary"]}
        blob_digest = hashlib.sha256(data).hexdigest()
        if checked.get("patch_sha256") is None:
            reasons.append("patch_not_bound")
        elif checked["patch_sha256"] != blob_digest:
            reasons.append("patch_mismatch")
        if checked.get("patch_size") != len(data):
            reasons.append("patch_size_mismatch")

    exp = act = None
    if expected is not None:
        try:
            exp = validate_manifest(expected)
        except (MaterialError, WorkspaceError):
            reasons.append("invalid_expected_manifest")
    if actual is not None:
        try:
            act = validate_manifest(actual)
        except (MaterialError, WorkspaceError):
            reasons.append("invalid_actual_manifest")

    if exp is not None:
        if checked.get("base_digest") != exp["digest"]:
            reasons.append("expected_digest_mismatch")
    if act is not None:
        if checked.get("post_digest") != act["digest"]:
            reasons.append("actual_digest_mismatch")

    if exp is not None and act is not None:
        diff = manifest_diff(exp, act)
        summary_added = sorted(str(item) for item in checked["added"])
        summary_removed = sorted(str(item) for item in checked["removed"])
        if summary_added != sorted(diff["added"]):
            reasons.append("added_paths_mismatch")
        if summary_removed != sorted(diff["removed"]):
            reasons.append("removed_paths_mismatch")
        diff_changed = sorted(diff["changed"])
        reported = sorted(item["path"] for item in checked["changed"])
        if reported != diff_changed:
            reasons.append("changed_paths_mismatch")
        by_path = {str(item["path"]): item for item in act["files"]}
        for entry in checked["changed"]:
            file = by_path.get(str(entry["path"]))
            if file is None or file["sha256"] != entry["sha256"] or file["size"] != entry["size"]:
                reasons.append("changed_digest_mismatch")
                break

    return {
        "ok": not reasons,
        "reasons": reasons,
        "summary_digest": checked.get("digest"),
        "patch_sha256": checked.get("patch_sha256"),
        "changed": [item["path"] for item in checked["changed"]],
        "added": list(checked["added"]),
        "removed": list(checked["removed"]),
    }


# ---------------------------------------------------------------------------
# Review entry point


def review(
    inventory: Mapping[str, object],
    authorization: Mapping[str, object] | None = None,
    *,
    summary: Mapping[str, object] | None = None,
    expected: Mapping[str, object] | None = None,
    actual: Mapping[str, object] | None = None,
    patch_blob: str | bytes | None = None,
) -> dict:
    """Combine the checks and return ``pending`` unless all supplied agree.

    This function never approves anything by itself: the best state it can
    return is ``pending`` together with the reasons that need a human.  The
    CLI must present that state to the user; only a separately recorded
    authorisation object can say ``approved``.
    """

    state = "pending"
    reasons: list[str] = []
    checked = None
    try:
        checked = validate_inventory(inventory)
    except MaterialError:
        reasons.append("invalid_inventory")

    auth_report = None
    if authorization is not None:
        auth_report = verify_authorization(authorization, checked if checked is not None else inventory)
        if not auth_report["ok"]:
            reasons.extend(auth_report["reasons"])
    elif checked is not None and checked["count"]:
        reasons.append("authorization_required")

    if summary is not None:
        summary_report = verify_patch_summary(
            summary,
            expected=expected,
            actual=actual,
            patch_blob=patch_blob,
        )
        if not summary_report["ok"]:
            reasons.extend(summary_report["reasons"])
    elif expected is not None or actual is not None or patch_blob is not None:
        reasons.append("summary_required")

    if not reasons:
        state = "pending"
    return {
        "state": state,
        "ok": not reasons,
        "reasons": reasons,
        "authorization": auth_report,
    }


__all__ = [
    "INVENTORY_VERSION",
    "AUTHORIZATION_VERSION",
    "PATCH_SUMMARY_VERSION",
    "MAX_ENTRY_BYTES",
    "MaterialError",
    "PERMISSION_ALLOWED",
    "PERMISSION_BLOCKED",
    "PERMISSION_UNKNOWN",
    "permission_state",
    "permission_granted",
    "inventory_digest",
    "build_inventory",
    "validate_inventory",
    "split_inventory",
    "build_authorization",
    "validate_authorization",
    "verify_authorization",
    "authorization_allows",
    "patch_summary_digest",
    "build_patch_summary",
    "validate_patch_summary",
    "bind_patch_summary",
    "verify_patch_summary",
    "review",
]
