"""Workspace snapshot export and safe patch collection for Codex Relay.

The module deliberately works only with text files: every file that is read
for export or accepted in a candidate patch is passed through the caller's
``scan`` callback and must be valid UTF-8 without NUL bytes.  The public
functions accept :class:`pathlib.Path` objects and never modify the source
trees they read.

Public API
----------
``export(repo, dest, paths, scan)``
    Make a minimal, clean copy of the requested (relative) files/directories
    from a Git working tree.  Tracked files reflect their current working-tree
    content (including unstaged modifications).  Untracked files are only
    included when their exact relative path is named in ``paths``.

``collect(base, work, patch, paths, scan)``
    Compare a read-only baseline tree with a working copy.  Only additions
    and modifications inside ``paths`` are accepted.  Deletions, links,
    binary files and text rejected by ``scan`` cause an exception.  A
    ``git apply``-able patch file is written and the changed relative paths
    are returned.

``apply_patch(dest, patch)``
    Validate a candidate patch, apply it to a temporary copy of ``dest`` and
    only publish the result after every check passed.  Conflicts and unsafe
    patch content are rejected without changing ``dest``.

``content_manifest(root)`` / ``validate_manifest(manifest)`` / ``manifest_diff``
    Dict-only actual-content manifests (path, size, sha256, mode, digest),
    their validation, and a path-level before/after comparison.

``repo_facts(repo, paths)``
    Dirty tracked files and untracked files for an export scope, so those
    need separate confirmation instead of being silently included.

``replay_patch(dest, patch)``
    Replay a patch on a private copy and return its before/after manifests
    and changed paths without touching ``dest``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping, Sequence

__all__ = [
    "WorkspaceError",
    "InvalidPathError",
    "ScanRejected",
    "ScopeViolation",
    "RejectedChange",
    "PatchError",
    "PatchConflictError",
    "export",
    "collect",
    "apply_patch",
    "MANIFEST_VERSION",
    "manifest_digest",
    "content_manifest",
    "validate_manifest",
    "manifest_diff",
    "repo_facts",
    "replay_patch",
]

# Text workspaces only.  These caps stop a runaway snapshot from exhausting
# memory; they are intentionally well above ordinary source files.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024

_VCS_DIRS = frozenset({".git", ".hg", ".svn", ".bzr", "_darcs"})
_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".bzr",
        "_darcs",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".venv",
        "venv",
        "node_modules",
        ".idea",
        ".vscode",
        ".codex",
        ".agents",
        ".claude",
        ".cursor", ".ssh", ".aws", ".kube", ".docker", ".gnupg",
    }
)
_EXCLUDED_NAMES = frozenset({".env", ".netrc", ".npmrc", ".pypirc", ".gitconfig", ".git-credentials", ".dockerconfigjson", "auth.json", "credentials.json"})
_EXCLUDED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".pyc",
    ".pyo",
)
_EXCLUDED_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")


class WorkspaceError(Exception):
    """Base class for all workspace snapshot and patch failures."""


class InvalidPathError(WorkspaceError, ValueError):
    """A path or scope is malformed, absolute, or escapes the workspace."""


class ScanRejected(WorkspaceError):
    """The caller-provided content scanner rejected some text."""


class ScopeViolation(WorkspaceError):
    """A candidate change lies outside the permitted path list."""


class RejectedChange(WorkspaceError):
    """A change kind that is not allowed (deletion, link, binary, ...)."""


class PatchError(WorkspaceError):
    """A candidate patch is malformed or contains unsafe constructs."""


class PatchConflictError(PatchError):
    """A structurally valid patch does not apply to the destination."""


# ---------------------------------------------------------------------------
# small shared helpers


def _abspath(value: Path) -> str:
    return os.path.realpath(os.path.abspath(os.fspath(value)))


def _reject_symlink_components(root: Path, rel: str) -> None:
    """Reject a scope when any path component below ``root`` is a link."""

    if rel == ".":
        return
    current = root
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink():
            raise InvalidPathError("symbolic link not allowed: " + rel)


def _overlaps(a: Path, b: Path) -> bool:
    """Return True when two paths are equal or one contains the other."""

    pa = _abspath(a)
    pb = _abspath(b)
    return pa == pb or pa.startswith(pb + os.sep) or pb.startswith(pa + os.sep)


def _is_within(rel: str, scope: str) -> bool:
    if scope == ".":
        return True
    return rel == scope or rel.startswith(scope + "/")


def _normalise_scope(value: object) -> str:
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str):
        raise InvalidPathError("path must be a string")
    if not value:
        raise InvalidPathError("path must not be empty")
    if "\x00" in value:
        raise InvalidPathError("path must not contain NUL bytes")
    if "\\" in value:
        raise InvalidPathError("path must use '/' separators")
    candidate = PurePosixPath(value)
    if candidate.is_absolute():
        raise InvalidPathError("path must be relative: " + value)
    # "." denotes the explicitly supplied project directory itself, not the
    # host filesystem root; all traversal still happens inside ``repo``.
    if candidate.as_posix() == ".":
        return "."
    parts = candidate.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise InvalidPathError("path must stay inside the workspace: " + value)
    return candidate.as_posix()


def _is_default_excluded(rel: str) -> bool:
    """Names which must never leave the host by default (plan exclusion list)."""

    parts = PurePosixPath(rel).parts
    if not parts:
        return False
    for part in parts[:-1]:
        if part.lower() in _EXCLUDED_DIRS:
            return True
    name = parts[-1].lower()
    if name in _EXCLUDED_DIRS:
        return True
    if name in _EXCLUDED_NAMES:
        return True
    if name.startswith(".env."):
        return True
    if name.endswith(_EXCLUDED_SUFFIXES):
        return True
    if name.startswith(_EXCLUDED_PREFIXES):
        return True
    return False


def _normalise_paths(paths: object) -> list[str]:
    if isinstance(paths, (str, bytes)):
        raise InvalidPathError("paths must be a list of relative paths")
    try:
        items = list(paths)  # type: ignore[arg-type]
    except TypeError:
        raise InvalidPathError("paths must be a list of relative paths") from None
    if not items:
        raise InvalidPathError("paths must not be empty")
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        scope = _normalise_scope(item)
        if _is_default_excluded(scope):
            raise InvalidPathError("path is excluded by default: " + scope)
        if scope not in seen:
            seen.add(scope)
            result.append(scope)
    return result


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(args: Sequence[str], cwd: Path | str | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=os.fspath(cwd) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            env=_clean_git_env(),
        )
    except OSError:
        raise WorkspaceError("git executable is required") from None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_text(path: Path, rel: str) -> tuple[bytes, str]:
    """Read a candidate text file; never put its bytes into error messages."""

    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise RejectedChange("symbolic link not allowed: " + rel)
    if not stat.S_ISREG(st.st_mode):
        raise RejectedChange("not a regular file: " + rel)
    if st.st_nlink != 1:
        raise RejectedChange("hard link not allowed: " + rel)
    if st.st_size > MAX_FILE_BYTES:
        raise RejectedChange("file too large: " + rel)
    data = path.read_bytes()
    if b"\x00" in data:
        raise RejectedChange("binary file not allowed: " + rel)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RejectedChange("binary file not allowed: " + rel) from None
    return data, text


def _call_scan(scan: Callable[[str], None], text: str, rel: str) -> None:
    try:
        scan(text)
    except Exception:
        # Deliberately do not chain the scanner exception: its message may
        # contain the very text that triggered the hit.
        raise ScanRejected("sensitive content detected: " + rel) from None


def scan_prepared(root: Path, scan: Callable[[str], None]) -> None:
    """Check filenames and full content after applying sealed predecessors."""
    for rel in _snapshot_tree(root):
        _call_scan(scan, rel, rel)
        _, text = _read_text(root / rel, rel)
        _call_scan(scan, text, rel)


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    """Return rel path -> (size, mode bits, sha256) for a text-safe tree."""

    if os.path.islink(root):
        raise RejectedChange("symbolic link not allowed: " + os.fspath(root))
    snapshot: dict[str, tuple[int, int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for name in list(dirnames):
            full = Path(dirpath, name)
            if full.is_symlink():
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                raise RejectedChange("symbolic link not allowed: " + rel)
            if name in _VCS_DIRS:
                dirnames.remove(name)
        for name in filenames:
            full = Path(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise RejectedChange("symbolic link not allowed: " + rel)
            if not stat.S_ISREG(st.st_mode):
                raise RejectedChange("not a regular file: " + rel)
            if st.st_nlink != 1:
                raise RejectedChange("hard link not allowed: " + rel)
            try:
                digest = _sha256_file(full)
            except OSError:
                raise WorkspaceError("cannot read file: " + rel) from None
            snapshot[rel] = (st.st_size, stat.S_IMODE(st.st_mode), digest)
    return snapshot


# ---------------------------------------------------------------------------
# export


def _ls_tracked(repo: Path) -> set[str] | None:
    """Return tracked paths, or None when repo is not a git work tree."""

    top = _run_git(["-C", os.fspath(repo), "rev-parse", "--show-toplevel"])
    if top.returncode != 0:
        return None
    try:
        top_path = Path(top.stdout.decode("utf-8", "surrogateescape").strip()).resolve()
    except OSError:
        return None
    try:
        if top_path != repo.resolve():
            return None
    except OSError:
        return None
    proc = _run_git(["-C", os.fspath(repo), "ls-files", "-z", "--cached"])
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", "surrogateescape")
    return {item for item in raw.split("\0") if item}


def is_markdown(path: str) -> bool:
    """Host documents stay local. Relay creates its own handoff after export."""
    return path.rstrip(" .").casefold().endswith((".md", ".mdx", ".markdown", ".mdown", ".mkd", ".mkdn", ".mdwn"))


def _input_paths(paths: object) -> list[str]:
    scopes = _normalise_paths(paths)
    if any(is_markdown(scope) for scope in scopes):
        raise InvalidPathError("markdown_not_allowed")
    return scopes


def _walk_scope(repo: Path, scope: str) -> list[str]:
    """Enumerate files below an allowed directory scope (no symlink following)."""

    full = repo.joinpath(*scope.split("/"))
    if full.is_symlink():
        raise InvalidPathError("symbolic link not allowed: " + scope)
    if not os.path.lexists(full):
        raise InvalidPathError("path does not exist: " + scope)
    if os.path.isdir(full):
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(full, topdown=True, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for name in list(dirnames):
                child = Path(dirpath, name)
                rel = os.path.relpath(child, repo).replace(os.sep, "/")
                if child.is_symlink():
                    raise InvalidPathError("symbolic link not allowed: " + rel)
                if _is_default_excluded(rel):
                    dirnames.remove(name)
            for name in filenames:
                child = Path(dirpath, name)
                rel = os.path.relpath(child, repo).replace(os.sep, "/")
                if child.is_symlink():
                    raise InvalidPathError("symbolic link not allowed: " + rel)
                if is_markdown(rel) or _is_default_excluded(rel):
                    continue
                if not child.is_file():
                    raise InvalidPathError("not a regular file: " + rel)
                found.append(rel)
        return found
    if os.path.isfile(full):
        return [scope]
    raise InvalidPathError("not a regular file or directory: " + scope)


def export(
    repo: Path,
    dest: Path,
    paths: list[str],
    scan: Callable[[str], None],
) -> None:
    """Export the allowed text files from ``repo`` into new directory ``dest``.

    ``repo`` is never written.  ``dest`` must not exist; it is created only
    after every candidate has passed the binary/NUL/UTF-8 and ``scan`` checks.
    """

    repo_path = Path(repo)
    dest_path = Path(dest)

    if repo_path.is_symlink() or not repo_path.is_dir():
        raise InvalidPathError("repository must be an existing directory")
    if os.path.lexists(dest_path):
        raise FileExistsError("destination already exists: " + os.fspath(dest_path))
    if _overlaps(dest_path, repo_path):
        raise InvalidPathError("destination must be outside the repository")

    scopes = _input_paths(paths)
    tracked = _ls_tracked(repo_path)
    if tracked is None and (repo_path / ".git").exists():
        raise InvalidPathError("cannot verify tracked files")

    candidates: set[str] = set()
    for scope in scopes:
        _reject_symlink_components(repo_path, scope)
        full = repo_path.joinpath(*scope.split("/"))
        if full.resolve() != repo_path.resolve() / scope:
            raise InvalidPathError("non-canonical project path")
        if full.is_symlink():
            raise InvalidPathError("symbolic link not allowed: " + scope)
        if not os.path.lexists(full):
            raise InvalidPathError("path does not exist: " + scope)
        if os.path.isdir(full):
            for rel in _walk_scope(repo_path, scope):
                # Untracked files only enter a snapshot when named exactly.
                if tracked is not None and rel not in tracked:
                    continue
                candidates.add(rel)
        elif os.path.isfile(full):
            candidates.add(scope)
        else:
            raise InvalidPathError("not a regular file or directory: " + scope)

    entries: list[tuple[str, bytes, int]] = []
    total = 0
    for rel in sorted(candidates):
        file_path = repo_path.joinpath(*rel.split("/"))
        st = file_path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise InvalidPathError("symbolic link not allowed: " + rel)
        data, text = _read_text(file_path, rel)
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise RejectedChange("export is too large")
        _call_scan(scan, text, rel)
        entries.append((rel, data, stat.S_IMODE(st.st_mode)))

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        dest_path.mkdir()
    except FileExistsError:
        raise FileExistsError("destination already exists: " + os.fspath(dest_path)) from None
    created = True
    try:
        for rel, data, mode in entries:
            target = dest_path.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            try:
                os.chmod(target, mode)
            except OSError:
                pass
    except BaseException:
        if created:
            shutil.rmtree(dest_path, ignore_errors=True)
        raise


# ---------------------------------------------------------------------------
# collect


def _make_git_patch(base: Path, work: Path, patch_path: Path) -> None:
    """Create a git-apply compatible diff by using a throwaway git index."""

    with tempfile.TemporaryDirectory(prefix="relay-workspace-") as td:
        staging = Path(td) / "repo"
        staging.mkdir()
        shutil.copytree(
            base,
            staging,
            dirs_exist_ok=True,
            symlinks=True,
            ignore=shutil.ignore_patterns(*_VCS_DIRS),
        )

        proc = _run_git(["init", "-q", "--initial-branch=relay-base", os.fspath(staging)])
        if proc.returncode != 0:
            raise WorkspaceError("cannot initialize temporary git repository")

        proc = _run_git(["-C", os.fspath(staging), "add", "-A", "-f", "--", "."])
        if proc.returncode != 0:
            raise WorkspaceError("cannot stage baseline for patch generation")

        env = _clean_git_env()
        env.update(
            {
                "GIT_AUTHOR_NAME": "relay",
                "GIT_AUTHOR_EMAIL": "relay@localhost",
                "GIT_COMMITTER_NAME": "relay",
                "GIT_COMMITTER_EMAIL": "relay@localhost",
            }
        )
        try:
            commit = subprocess.run(
                [
                    "git",
                    "-C",
                    os.fspath(staging),
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-q",
                    "--no-verify",
                    "-m",
                    "baseline",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                env=env,
            )
        except OSError:
            raise WorkspaceError("git executable is required") from None
        if commit.returncode != 0:
            raise WorkspaceError("cannot commit temporary baseline")

        for child in list(staging.iterdir()):
            if child.name == ".git":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        shutil.copytree(
            work,
            staging,
            dirs_exist_ok=True,
            symlinks=True,
            ignore=shutil.ignore_patterns(*_VCS_DIRS),
        )

        # The entire working tree was replaced. Its inode numbers, timestamps
        # and sizes can be identical even when file bytes changed. Restage
        # from an empty temporary index instead of reusing cached blobs.
        proc = _run_git(["-C", os.fspath(staging), "read-tree", "--empty"])
        if proc.returncode != 0:
            raise WorkspaceError("cannot refresh temporary index")

        proc = _run_git(["-C", os.fspath(staging), "add", "-A", "-f", "--", "."])
        if proc.returncode != 0:
            raise WorkspaceError("cannot stage working copy for patch generation")

        proc = _run_git(
            [
                "-C",
                os.fspath(staging),
                "diff",
                "--cached",
                "--no-color",
                "--no-ext-diff",
                "--no-renames",
                "--full-index",
                "--binary",
            ]
        )
        if proc.returncode != 0:
            raise WorkspaceError("cannot generate patch")
        _atomic_write_bytes(patch_path, proc.stdout)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".relay-patch-", dir=os.fspath(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def collect(
    base: Path,
    work: Path,
    patch: Path,
    paths: list[str],
    scan: Callable[[str], None],
) -> list[str]:
    """Collect allowed additions/modifications into a git-apply-able patch."""

    base_path = Path(base)
    work_path = Path(work)
    patch_path = Path(patch)

    for label, root in (("base", base_path), ("work", work_path)):
        if root.is_symlink() or not root.is_dir():
            raise InvalidPathError(label + " must be an existing directory")
    if _overlaps(patch_path, base_path) or _overlaps(patch_path, work_path):
        raise InvalidPathError("patch path must be outside the compared trees")

    scopes = _normalise_paths(paths)
    base_snapshot = _snapshot_tree(base_path)
    work_snapshot = _snapshot_tree(work_path)

    base_names = set(base_snapshot)
    work_names = set(work_snapshot)

    deleted = sorted(base_names - work_names)
    if deleted:
        raise RejectedChange("deletion not allowed: " + deleted[0])

    changed: list[str] = []
    for rel in sorted(work_names):
        if rel not in base_snapshot:
            changed.append(rel)
        elif work_snapshot[rel] != base_snapshot[rel]:
            changed.append(rel)

    for rel in changed:
        if not any(_is_within(rel, scope) for scope in scopes):
            raise ScopeViolation("change outside allowed paths: " + rel)
        if _is_default_excluded(rel):
            raise RejectedChange("excluded path changed: " + rel)

    total = 0
    for rel in changed:
        file_path = work_path.joinpath(*rel.split("/"))
        st = file_path.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise RejectedChange("symbolic link not allowed: " + rel)
        data, text = _read_text(file_path, rel)
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise RejectedChange("change set is too large")
        _call_scan(scan, text, rel)

    _make_git_patch(base_path, work_path, patch_path)
    return changed


# ---------------------------------------------------------------------------
# apply_patch


def _validate_patch_path(rel: str) -> str:
    """Validate a path taken from git's parsed patch metadata."""

    if not rel or "\x00" in rel:
        raise PatchError("patch contains an invalid path")
    if rel.startswith("/") or "\\" in rel:
        raise PatchError("patch contains an absolute or non-POSIX path")
    candidate = PurePosixPath(rel)
    parts = candidate.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PatchError("patch path escapes the destination")
    if any(part in _VCS_DIRS for part in parts):
        raise PatchError("patch must not touch VCS metadata")
    return candidate.as_posix()


def _patch_entries(patch_path: Path) -> list[str]:
    """Parse a patch with git and enforce the patch-shape safety policy."""

    try:
        text = patch_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise PatchError("patch must be a readable UTF-8 file") from None
    if "\x00" in text:
        raise PatchError("patch must not contain NUL bytes")
    if not text.strip():
        return []

    for line in text.splitlines():
        if line.startswith("deleted file mode "):
            raise RejectedChange("patch deletes a file")
        if line.startswith("rename from ") or line.startswith("rename to "):
            raise PatchError("patch renames are not allowed")
        if line.startswith("copy from ") or line.startswith("copy to "):
            raise PatchError("patch copies are not allowed")
        if line.startswith("similarity index "):
            raise PatchError("patch renames are not allowed")
        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            raise RejectedChange("binary patch is not allowed")
        if line == "+++ /dev/null":
            raise RejectedChange("patch deletes a file")
        if (
            line.startswith("new file mode ")
            or line.startswith("old mode ")
            or line.startswith("new mode ")
            or line.startswith("deleted file mode ")
        ):
            mode = line.rsplit(" ", 1)[-1]
            if mode not in ("100644", "100755"):
                raise RejectedChange("patch contains a non-regular file mode")

    proc = _run_git(["apply", "--numstat", "-z", "--", os.fspath(patch_path)])
    if proc.returncode != 0:
        raise PatchError("patch is not a valid git patch")
    raw = proc.stdout.decode("utf-8", "surrogateescape")
    entries: list[str] = []
    for item in raw.split("\0"):
        if not item:
            continue
        fields = item.split("\t", 2)
        if len(fields) != 3:
            raise PatchError("patch numstat is malformed")
        entry = _validate_patch_path(fields[2])
        if _is_default_excluded(entry):
            raise RejectedChange("patch touches an excluded path: " + entry)
        entries.append(entry)
    if not entries and text.strip():
        raise PatchError("patch has no file entries")
    if len(set(entries)) != len(entries):
        raise PatchError("patch contains duplicate paths")
    return entries


def _apply_to_temp(dest: Path, patch_path: Path) -> None:
    proc = _run_git(
        [
            "-C",
            os.fspath(dest),
            "apply",
            "--check",
            "--whitespace=nowarn",
            "--",
            os.fspath(patch_path),
        ]
    )
    if proc.returncode != 0:
        raise PatchConflictError("patch does not apply cleanly to destination")
    proc = _run_git(
        ["-C", os.fspath(dest), "apply", "--whitespace=nowarn", "--", os.fspath(patch_path)]
    )
    if proc.returncode != 0:
        raise PatchConflictError("patch does not apply cleanly to destination")


def apply_patch(dest: Path, patch: Path) -> None:
    """Safely apply a candidate patch to ``dest``.

    Work is performed in a temporary copy; the caller's tree is only updated
    after every structural check, the application, and the post-checks pass.
    """

    dest_path = Path(dest)
    patch_path = Path(patch)

    if dest_path.is_symlink() or not dest_path.is_dir():
        raise InvalidPathError("destination must be an existing directory")
    if not patch_path.is_file() or patch_path.is_symlink():
        raise PatchError("patch must be an existing regular file")

    entries = _patch_entries(patch_path)
    if not entries:
        return

    with tempfile.TemporaryDirectory(prefix="relay-apply-") as td:
        temp_tree = Path(td) / "tree"
        shutil.copytree(dest_path, temp_tree, symlinks=True)
        before = _snapshot_tree(temp_tree)

        _apply_to_temp(temp_tree, patch_path)

        after = _snapshot_tree(temp_tree)
        removed = set(before) - set(after)
        if removed:
            raise RejectedChange("patch deletes a file: " + sorted(removed)[0])

        # New or changed entries must all be text; the patch parser already
        # rejects binary hunks, but stay defensive for odd payloads.
        for rel in entries:
            target = temp_tree.joinpath(*rel.split("/"))
            if not target.exists():
                raise PatchError("patch did not produce expected file: " + rel)
            if not target.is_file() or target.is_symlink():
                raise RejectedChange("patch produced a non-regular file: " + rel)

        for rel in sorted(set(after) - set(before)):
            if _is_default_excluded(rel):
                raise RejectedChange("patch touches an excluded path: " + rel)
            data, text = _read_text(temp_tree.joinpath(*rel.split("/")), rel)
            del data, text

        # Publish only after the whole patch has applied and checks passed.
        for rel in sorted(set(after) - set(before)):
            src = temp_tree.joinpath(*rel.split("/"))
            dst = dest_path.joinpath(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        for rel in sorted(set(before) & set(after)):
            if before[rel] == after[rel]:
                continue
            src = temp_tree.joinpath(*rel.split("/"))
            dst = dest_path.joinpath(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


# ---------------------------------------------------------------------------
# content manifests and replay review


MANIFEST_VERSION = 1

_HEX = frozenset("0123456789abcdef")


def manifest_digest(files: Sequence[Mapping[str, object]]) -> str:
    """Return the canonical digest for a manifest's ``files`` entries.

    The canonical form is compact JSON of the sorted ``path, size, sha256,
    mode`` rows.  Content is represented only by its digest; no file text is
    ever placed in a manifest or in an error message.
    """

    rows: list[list[object]] = []
    try:
        for item in files:
            rows.append([item["path"], item["size"], item["sha256"], item["mode"]])
    except (KeyError, TypeError):
        raise WorkspaceError("manifest is invalid") from None
    rows.sort(key=lambda row: str(row[0]))
    payload = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _manifest_from_snapshot(snapshot: dict[str, tuple[int, int, str]]) -> dict:
    files = [
        {"path": rel, "size": size, "sha256": digest, "mode": mode}
        for rel, (size, mode, digest) in sorted(snapshot.items())
    ]
    return {
        "version": MANIFEST_VERSION,
        "count": len(files),
        "total_bytes": sum(item["size"] for item in files),
        "digest": manifest_digest(files),
        "files": files,
    }


def content_manifest(root: Path) -> dict:
    """Return the actual-content manifest of a directory tree.

    Every regular file below *root* is listed with ``path``, ``size``,
    ``sha256`` and ``mode``; ``digest`` is the self-digest of that list.  This
    is the "actual file list and content digest" a task approval can lock.
    """

    root_path = Path(root)
    if root_path.is_symlink() or not root_path.is_dir():
        raise InvalidPathError("tree must be an existing directory")
    return _manifest_from_snapshot(_snapshot_tree(root_path))


def validate_manifest(manifest: object) -> dict:
    """Validate an untrusted manifest object, including its self-digest."""

    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION:
        raise WorkspaceError("manifest is invalid")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise WorkspaceError("manifest is invalid")
    seen: set[str] = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256", "mode"}:
            raise WorkspaceError("manifest is invalid")
        rel = item["path"]
        if (
            not isinstance(rel, str)
            or not rel
            or rel.startswith("/")
            or "\\" in rel
            or "\x00" in rel
        ):
            raise WorkspaceError("manifest is invalid")
        if any(part in ("", ".", "..") for part in rel.split("/")):
            raise WorkspaceError("manifest is invalid")
        if rel in seen:
            raise WorkspaceError("manifest is invalid")
        seen.add(rel)
        size = item["size"]
        if type(size) is not int or size < 0:
            raise WorkspaceError("manifest is invalid")
        sha = item["sha256"]
        if not isinstance(sha, str) or len(sha) != 64 or any(ch not in _HEX for ch in sha):
            raise WorkspaceError("manifest is invalid")
        mode = item["mode"]
        if type(mode) is not int or not 0 <= mode <= 0o7777:
            raise WorkspaceError("manifest is invalid")
        total += size
    if manifest.get("count") != len(files) or manifest.get("total_bytes") != total:
        raise WorkspaceError("manifest is invalid")
    if manifest.get("digest") != manifest_digest(files):
        raise WorkspaceError("manifest is invalid")
    return manifest


def manifest_diff(before: Mapping[str, object], after: Mapping[str, object]) -> dict:
    """Compare two manifests; paths are relative to the ``after`` state."""

    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        raise WorkspaceError("manifest is invalid")
    validate_manifest(before)
    validate_manifest(after)
    first = {
        item["path"]: (item["size"], item["sha256"], item["mode"])
        for item in before["files"]
    }
    second = {
        item["path"]: (item["size"], item["sha256"], item["mode"])
        for item in after["files"]
    }
    added = sorted(set(second) - set(first))
    removed = sorted(set(first) - set(second))
    changed = sorted(rel for rel in set(first) & set(second) if first[rel] != second[rel])
    return {
        "equal": not (added or removed or changed),
        "added": added,
        "removed": removed,
        "changed": changed,
    }


def repo_facts(repo: Path, paths: Sequence[str]) -> dict:
    """Report dirty tracked candidates and untracked files for an export scope.

    ``dirty`` lists tracked files that an export would take whose current
    working-tree bytes differ from ``HEAD`` (staged or unstaged changes).
    ``untracked`` lists files below the same scopes outside the default
    excluded directories that Git does not track; an exact-file scope
    includes such a file in the export, which then needs separate
    confirmation.  ``head`` is the commit id, or None.
    """

    repo_path = Path(repo)
    if repo_path.is_symlink() or not repo_path.is_dir():
        raise InvalidPathError("repository must be an existing directory")
    scopes = _input_paths(paths)
    tracked = _ls_tracked(repo_path)
    if tracked is None:
        return {"git": False, "dirty": [], "untracked": [], "head": None}

    candidates: set[str] = set()
    untracked: set[str] = set()
    for scope in scopes:
        _reject_symlink_components(repo_path, scope)
        full = repo_path.joinpath(*scope.split("/"))
        if full.is_symlink():
            raise InvalidPathError("symbolic link not allowed: " + scope)
        if not os.path.lexists(full):
            raise InvalidPathError("path does not exist: " + scope)
        if os.path.isdir(full):
            for rel in _walk_scope(repo_path, scope):
                if rel in tracked:
                    candidates.add(rel)
                else:
                    untracked.add(rel)
        else:
            candidates.add(scope)
            if scope not in tracked:
                untracked.add(scope)

    head = _run_git(["-C", os.fspath(repo_path), "rev-parse", "--verify", "HEAD"])
    if head.returncode == 0:
        head_text = head.stdout.decode("utf-8", "surrogateescape").strip()
        proc = _run_git(
            ["-C", os.fspath(repo_path), "diff", "--name-only", "-z", "HEAD", "--"]
        )
        if proc.returncode != 0:
            raise WorkspaceError("cannot read repository state")
        names = proc.stdout.decode("utf-8", "surrogateescape").split("\0")
        dirty = {name for name in names if name in candidates}
    else:
        # Without a commit there is no baseline to compare: be conservative.
        head_text = None
        dirty = set(candidates)

    return {
        "git": True,
        "dirty": sorted(dirty),
        "untracked": sorted(untracked),
        "head": head_text,
    }


def replay_patch(dest: Path, patch: Path) -> dict:
    """Replay ``patch`` on a private copy of ``dest`` and report the result.

    ``dest`` is never modified.  Returns the before and after content
    manifests, the sorted changed paths, and the patch's size and sha256.
    This is the local half of the "rewind then re-verify" boundary check.
    """

    dest_path = Path(dest)
    patch_path = Path(patch)
    if dest_path.is_symlink() or not dest_path.is_dir():
        raise InvalidPathError("destination must be an existing directory")
    if not patch_path.is_file() or patch_path.is_symlink():
        raise PatchError("patch must be an existing regular file")

    entries = _patch_entries(patch_path)
    with tempfile.TemporaryDirectory(prefix="relay-replay-") as td:
        temp_tree = Path(td) / "tree"
        shutil.copytree(dest_path, temp_tree, symlinks=True)
        before = content_manifest(temp_tree)
        if entries:
            _apply_to_temp(temp_tree, patch_path)
        after = content_manifest(temp_tree)
        diff = manifest_diff(before, after)
        if diff["removed"]:
            raise RejectedChange("patch deletes a file: " + diff["removed"][0])
        for rel in entries:
            target = temp_tree.joinpath(*rel.split("/"))
            if not target.exists():
                raise PatchError("patch did not produce expected file: " + rel)
            if not target.is_file() or target.is_symlink():
                raise RejectedChange("patch produced a non-regular file: " + rel)
        for rel in diff["added"]:
            if _is_default_excluded(rel):
                raise RejectedChange("patch touches an excluded path: " + rel)
            data, text = _read_text(temp_tree.joinpath(*rel.split("/")), rel)
            del data, text
        changed = sorted(set(diff["added"]) | set(diff["changed"]))

    return {
        "before": before,
        "after": after,
        "changed": changed,
        "patch_sha256": _sha256_file(patch_path),
        "patch_size": patch_path.stat().st_size,
    }
