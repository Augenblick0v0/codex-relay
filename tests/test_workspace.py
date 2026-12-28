"""Offline tests for relay.workspace.

Everything here uses temporary synthetic repositories and copies.  No test
touches the real relay repository, the network, or any host credential.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relay import workspace as ws
from relay.workspace import (
    InvalidPathError,
    PatchConflictError,
    PatchError,
    RejectedChange,
    ScanRejected,
    ScopeViolation,
    WorkspaceError,
    apply_patch,
    collect,
    export,
)


# ---------------------------------------------------------------------------
# helpers


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def _commit_all(repo: Path, message: str = "snapshot") -> None:
    _run_git(repo, "add", "-A", "-f")
    _run_git(
        repo,
        "-c",
        "user.name=Relay Test",
        "-c",
        "user.email=relay-test@example.invalid",
        "commit",
        "-q",
        "--no-verify",
        "-m",
        message,
    )


def _write_tree(root: Path, files: dict[str, bytes | str]) -> None:
    for rel, content in files.items():
        target = root.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            target.write_text(content, encoding="utf-8")
        else:
            target.write_bytes(content)


def _tree_fingerprint(root: Path) -> dict[str, tuple[int, str]]:
    """Fingerprint files without reading .git internals."""

    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if path.is_symlink():
            result[rel] = (-1, "link:" + os.readlink(path))
        elif path.is_file():
            result[rel] = (stat.S_IMODE(path.stat().st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
    return result


def _snapshot_bytes(root: Path) -> dict[str, tuple[int, bytes]]:
    """Snapshot every regular file (used to assert a failed call changed nothing)."""

    result: dict[str, tuple[int, bytes]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            result[path.relative_to(root).as_posix()] = (-1, os.readlink(path).encode())
        elif path.is_file():
            result[path.relative_to(root).as_posix()] = (
                stat.S_IMODE(path.stat().st_mode),
                path.read_bytes(),
            )
    return result


def _git_patch_from_trees(before: dict[str, bytes | str], after: dict[str, bytes | str]) -> bytes:
    """Use a throwaway git repo to produce a normal unified diff patch."""

    with tempfile.TemporaryDirectory(prefix="relay-test-patchgen-") as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _run_git(repo, "init", "-q")
        _write_tree(repo, before)
        _commit_all(repo)
        for child in list(repo.iterdir()):
            if child.name == ".git":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        _write_tree(repo, after)
        _run_git(repo, "add", "-A", "-f")
        proc = _run_git(
            repo,
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--full-index",
            "--binary",
        )
        return proc.stdout


def _symlink_patch() -> bytes:
    with tempfile.TemporaryDirectory(prefix="relay-test-symlink-") as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _run_git(repo, "init", "-q")
        os.symlink("target.txt", repo / "link.txt")
        _run_git(repo, "add", "-A")
        proc = _run_git(repo, "diff", "--cached", "--full-index", "--binary")
        return proc.stdout


class WorkspaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="relay-workspace-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    # -- local repo builders ------------------------------------------------

    def make_repo(self, files: dict[str, bytes | str], name: str = "repo") -> Path:
        repo = self.tmp / name
        repo.mkdir()
        _run_git(repo, "init", "-q")
        _write_tree(repo, files)
        _commit_all(repo)
        return repo

    def make_baseline(self, files: dict[str, bytes | str], paths: list[str] | None = None) -> tuple[Path, Path]:
        repo = self.make_repo(files)
        dest = self.tmp / "base"
        export(repo, dest, paths or list(files), lambda text: None)
        return repo, dest


# ---------------------------------------------------------------------------
# export


class ExportTests(WorkspaceTest):
    def test_export_uses_current_content_and_only_explicit_untracked(self) -> None:
        repo = self.make_repo(
            {
                "app.py": "old code\n",
                "src/a.py": "A = 1\n",
                "src/sub/b.py": "B = 1\n",
                "other.txt": "other\n",
            }
        )
        # Unstaged tracked modification must be reflected in the export.
        (repo / "app.py").write_text("new code\n", encoding="utf-8")
        (repo / "src" / "untracked.txt").write_text("untracked in dir\n", encoding="utf-8")
        (repo / "explicit.txt").write_text("explicit untracked\n", encoding="utf-8")
        (repo / "outside.txt").write_text("not requested\n", encoding="utf-8")

        before = _tree_fingerprint(repo)
        scanned: list[str] = []
        dest = self.tmp / "exported"
        export(repo, dest, ["app.py", "src", "explicit.txt"], scanned.append)

        files = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        self.assertEqual(
            files,
            ["app.py", "explicit.txt", "src/a.py", "src/sub/b.py"],
        )
        self.assertEqual((dest / "app.py").read_text(encoding="utf-8"), "new code\n")
        self.assertFalse((dest / "src" / "untracked.txt").exists())
        self.assertFalse((dest / "other.txt").exists())
        self.assertFalse((dest / "outside.txt").exists())
        self.assertFalse((dest / ".git").exists())
        self.assertEqual(set(scanned), {"new code\n", "explicit untracked\n", "A = 1\n", "B = 1\n"})
        self.assertEqual(before, _tree_fingerprint(repo))

    def test_project_markdown_is_neither_read_nor_exported(self) -> None:
        docs = ["src/README.md", "src/AGENTS.MD", "src/nested/notes.MDX",
                "src/handoff.Markdown", "src/docs/secret.mdown"]
        repo = self.make_repo({**dict.fromkeys(docs, "private content"), "src/app.py": "ok"})
        (repo / docs[0]).write_text("updated private content")
        scanned = []
        export(repo, self.tmp / "out", ["src"], scanned.append)
        self.assertEqual(scanned, ["ok"])
        self.assertEqual([p.name for p in (self.tmp / "out/src").iterdir()], ["app.py"])
        for doc in docs:
            with self.subTest(doc=doc), self.assertRaisesRegex(ValueError, "markdown_not_allowed"):
                export(repo, self.tmp / "denied", [doc], scanned.append)
        self.assertFalse((self.tmp / "denied").exists())

    def test_export_takes_current_tracked_content_even_outside_paths_none(self) -> None:
        repo = self.make_repo({"dir/a.txt": "a\n", "dir/b.txt": "b\n"})
        (repo / "dir" / "a.txt").write_text("changed\n", encoding="utf-8")
        dest = self.tmp / "exported"
        export(repo, dest, ["dir"], lambda text: None)
        self.assertEqual((dest / "dir" / "a.txt").read_text(encoding="utf-8"), "changed\n")

    def test_export_preserves_executable_bit(self) -> None:
        repo = self.make_repo({"run.sh": "#!/bin/sh\necho hi\n"})
        os.chmod(repo / "run.sh", 0o755)
        _commit_all(repo, "mode")
        dest = self.tmp / "exported"
        export(repo, dest, ["run.sh"], lambda text: None)
        self.assertTrue(os.stat(dest / "run.sh").st_mode & stat.S_IXUSR)

    def test_export_existing_destination_and_overlap_rejected(self) -> None:
        repo = self.make_repo({"a.txt": "a\n"})
        dest = self.tmp / "existing"
        dest.mkdir()
        with self.assertRaises(FileExistsError):
            export(repo, dest, ["a.txt"], lambda text: None)

        inside = repo / "inside-out"
        with self.assertRaises(InvalidPathError):
            export(repo, inside, ["a.txt"], lambda text: None)
        self.assertFalse(inside.exists())

    def test_export_rejects_bad_scopes(self) -> None:
        repo = self.make_repo({"a.txt": "a\n", "src/b.txt": "b\n", ".gitignore": "*.pyc\n"})
        bad_scopes = [
            ["../escape"],
            ["/etc/passwd"],
            [""],
            ["src/../a.txt"],
            ["src\\a.txt"],
            [".git"],
            [".env"],
            [".git/config"],
            [],
            "a.txt",
        ]
        for index, scopes in enumerate(bad_scopes):
            with self.subTest(scopes=scopes):
                dest = self.tmp / ("bad-dest-%d" % index)
                with self.assertRaises((InvalidPathError, TypeError)):
                    export(repo, dest, scopes, lambda text: None)  # type: ignore[arg-type]
                self.assertFalse(dest.exists())

    def test_export_dot_scope_is_repository_root_only(self) -> None:
        repo = self.make_repo({"a.txt": "a\n", "src/b.txt": "b\n"})
        (repo / "untracked.txt").write_text("not explicit\n", encoding="utf-8")
        dest = self.tmp / "exported"
        export(repo, dest, ["."], lambda text: None)
        files = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
        self.assertEqual(files, ["a.txt", "src/b.txt"])
        self.assertFalse((dest / ".git").exists())
        self.assertFalse((dest / "untracked.txt").exists())

    def test_export_missing_scope_rejected(self) -> None:
        repo = self.make_repo({"a.txt": "a\n"})
        dest = self.tmp / "exported"
        with self.assertRaises(InvalidPathError):
            export(repo, dest, ["missing.txt"], lambda text: None)
        self.assertFalse(dest.exists())

    def test_export_symlink_rejected(self) -> None:
        repo = self.make_repo({"src/a.txt": "a\n"})
        os.symlink("a.txt", repo / "src" / "link.txt")
        dest = self.tmp / "exported"
        with self.assertRaises(InvalidPathError):
            export(repo, dest, ["src"], lambda text: None)
        self.assertFalse(dest.exists())

        with self.assertRaises(InvalidPathError):
            export(repo, dest, ["src/link.txt"], lambda text: None)

    def test_export_symlink_component_escape_rejected(self) -> None:
        repo = self.make_repo({"a.txt": "a\n"})
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside secret\n", encoding="utf-8")
        os.symlink(outside, repo / "linked")
        dest = self.tmp / "exported"
        with self.assertRaises(InvalidPathError):
            export(repo, dest, ["linked/secret.txt"], lambda text: None)
        self.assertFalse(dest.exists())

    def test_export_scan_rejection_does_not_leak_text(self) -> None:
        marker = "SUPER_SECRET_EXPORT_CANARY"
        repo = self.make_repo({"ok.txt": "fine\n", "secret.txt": marker + "\n"})
        dest = self.tmp / "exported"

        def scan(text: str) -> None:
            if marker in text:
                raise RuntimeError("scanner saw " + text)

        with self.assertRaises(ScanRejected) as ctx:
            export(repo, dest, ["ok.txt", "secret.txt"], scan)
        self.assertNotIn(marker, str(ctx.exception))
        self.assertNotIn("scanner saw", str(ctx.exception))
        self.assertFalse(dest.exists())

    def test_export_skips_default_excluded_tracked_file(self) -> None:
        # make_repo force-adds everything, so .env is genuinely tracked.
        repo = self.make_repo({"pkg/keep.txt": "keep\n", "pkg/.env": "TOKEN=abc\n"})
        dest = self.tmp / "exported"
        export(repo, dest, ["pkg"], lambda text: None)
        self.assertTrue((dest / "pkg" / "keep.txt").exists())
        self.assertFalse((dest / "pkg" / ".env").exists())

    def test_export_normalises_dot_relative_path(self) -> None:
        repo = self.make_repo({"a.txt": "a\n"})
        dest = self.tmp / "exported"
        export(repo, dest, ["./a.txt"], lambda text: None)
        self.assertEqual((dest / "a.txt").read_text(encoding="utf-8"), "a\n")


# ---------------------------------------------------------------------------
# collect


class CollectTests(WorkspaceTest):
    def _base_work(self) -> tuple[Path, Path]:
        files = {
            "pkg/mod.py": "value = 1\n",
            "pkg/data.txt": "data\n",
            "notes.txt": "notes\n",
        }
        repo = self.make_repo(files)
        base = self.tmp / "base"
        export(repo, base, ["pkg", "notes.txt"], lambda text: None)
        work = self.tmp / "work"
        shutil.copytree(base, work)
        return base, work

    def test_same_size_and_timestamp_change_cannot_reuse_cached_blob(self) -> None:
        from unittest.mock import patch
        base, work = self._base_work()
        source = base / 'pkg/mod.py'
        edited = work / 'pkg/mod.py'
        edited.write_text('value = 2\n')
        os.utime(edited, ns=(source.stat().st_atime_ns,source.stat().st_mtime_ns))
        # Reproduce a stale stat cache deterministically in the temporary index.
        run = ws._run_git
        def cached(args, cwd=None):
            result = run(args,cwd)
            if 'add' in args and (Path(args[1])/'pkg/mod.py').read_bytes()==source.read_bytes():
                self.assertEqual(run(['-C',args[1],'update-index','--assume-unchanged','pkg/mod.py']).returncode,0)
            return result
        out = self.tmp/'same.patch'
        with patch.object(ws, '_run_git',cached):
            self.assertEqual(collect(base,work,out,['pkg'],lambda _:None), ['pkg/mod.py'])
        self.assertIn('+value = 2',out.read_text())
        apply_patch(base,out)
        self.assertEqual(source.read_bytes(),edited.read_bytes())

    def test_collect_returns_changed_paths_and_roundtrips(self) -> None:
        base, work = self._base_work()
        (work / "pkg" / "mod.py").write_text("value = 2\n", encoding="utf-8")
        (work / "pkg" / "new.py").write_text("created = True\n", encoding="utf-8")

        patch = self.tmp / "change.patch"
        scanned: list[str] = []
        before = _tree_fingerprint(base), _tree_fingerprint(work)
        changed = collect(base, work, patch, ["pkg"], scanned.append)
        self.assertEqual(changed, ["pkg/mod.py", "pkg/new.py"])
        self.assertEqual((before[0], before[1]), (_tree_fingerprint(base), _tree_fingerprint(work)))
        self.assertIn("value = 2", "\n".join(scanned))
        self.assertIn("created = True", "\n".join(scanned))
        self.assertTrue(patch.is_file())

        text = patch.read_text(encoding="utf-8")
        self.assertIn("diff --git a/pkg/mod.py b/pkg/mod.py", text)
        self.assertIn("new file mode 100644", text)

        # It must be usable by plain git apply (as the name promises).
        applied = self.tmp / "applied"
        shutil.copytree(base, applied)
        proc = subprocess.run(
            ["git", "apply", "--check", str(patch)],
            cwd=str(applied),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # And by our guarded apply_patch.
        apply_patch(applied, patch)
        self.assertEqual((applied / "pkg" / "mod.py").read_text(encoding="utf-8"), "value = 2\n")
        self.assertEqual((applied / "pkg" / "new.py").read_text(encoding="utf-8"), "created = True\n")

    def test_collect_out_of_scope_change_rejected(self) -> None:
        base, work = self._base_work()
        (work / "notes.txt").write_text("changed notes\n", encoding="utf-8")
        patch = self.tmp / "change.patch"
        with self.assertRaises(ScopeViolation):
            collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertFalse(patch.exists())

    def test_collect_out_of_scope_addition_rejected(self) -> None:
        base, work = self._base_work()
        (work / "unlisted.txt").write_text("hello\n", encoding="utf-8")
        patch = self.tmp / "change.patch"
        with self.assertRaises(ScopeViolation):
            collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertFalse(patch.exists())

    def test_collect_deletion_rejected(self) -> None:
        base, work = self._base_work()
        (work / "pkg" / "data.txt").unlink()
        patch = self.tmp / "change.patch"
        with self.assertRaises(RejectedChange):
            collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertFalse(patch.exists())

    def test_collect_symlink_rejected(self) -> None:
        base, work = self._base_work()
        os.symlink("mod.py", work / "pkg" / "link.py")
        patch = self.tmp / "change.patch"
        with self.assertRaises(RejectedChange):
            collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertFalse(patch.exists())

    def test_collect_binary_rejected(self) -> None:
        base, work = self._base_work()
        (work / "pkg" / "mod.py").write_bytes(b"value = 2\x00\n")
        patch = self.tmp / "change.patch"
        with self.assertRaises(RejectedChange):
            collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertFalse(patch.exists())

        (work / "pkg" / "mod.py").write_bytes(b"\xff\xfe not utf8\n")
        with self.assertRaises(RejectedChange):
            collect(base, work, patch, ["pkg"], lambda text: None)

    def test_collect_scan_rejected_without_leaking(self) -> None:
        base, work = self._base_work()
        marker = "SECRET_COLLECT_CANARY"
        (work / "pkg" / "mod.py").write_text("x=" + marker + "\n", encoding="utf-8")
        patch = self.tmp / "change.patch"

        def scan(text: str) -> None:
            if marker in text:
                raise ValueError("saw content: " + text)

        with self.assertRaises(ScanRejected) as ctx:
            collect(base, work, patch, ["pkg"], scan)
        self.assertNotIn(marker, str(ctx.exception))
        self.assertFalse(patch.exists())

    def test_collect_no_change_produces_empty_patch_and_empty_list(self) -> None:
        base, work = self._base_work()
        patch = self.tmp / "change.patch"
        self.assertEqual(collect(base, work, patch, ["pkg"], lambda text: None), [])
        self.assertTrue(patch.exists())
        self.assertEqual(patch.read_bytes(), b"")

    def test_collect_patch_path_inside_trees_rejected(self) -> None:
        base, work = self._base_work()
        with self.assertRaises(InvalidPathError):
            collect(base, work, base / "x.patch", ["pkg"], lambda text: None)
        with self.assertRaises(InvalidPathError):
            collect(base, work, work / "x.patch", ["pkg"], lambda text: None)

    def test_collect_detects_mode_change(self) -> None:
        base, work = self._base_work()
        os.chmod(work / "pkg" / "mod.py", 0o755)
        patch = self.tmp / "change.patch"
        changed = collect(base, work, patch, ["pkg"], lambda text: None)
        self.assertEqual(changed, ["pkg/mod.py"])
        applied = self.tmp / "applied"
        shutil.copytree(base, applied)
        apply_patch(applied, patch)
        self.assertTrue(os.stat(applied / "pkg" / "mod.py").st_mode & stat.S_IXUSR)

    def test_collect_hard_link_rejected(self) -> None:
        base = self.tmp / "base"
        work = self.tmp / "work"
        _write_tree(base, {"a.txt": "a\n"})
        shutil.copytree(base, work)
        os.unlink(work / "a.txt")
        os.link(base / "a.txt", work / "a.txt")
        with self.assertRaises(RejectedChange):
            collect(base, work, self.tmp / "p.patch", ["a.txt"], lambda text: None)

    def test_collect_default_excluded_change_rejected(self) -> None:
        base, work = self._base_work()
        (work / "pkg" / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
        with self.assertRaises(RejectedChange):
            collect(base, work, self.tmp / "c.patch", ["pkg"], lambda text: None)


# ---------------------------------------------------------------------------
# apply_patch


class ApplyPatchTests(WorkspaceTest):
    def _dest(self, files: dict[str, bytes | str]) -> Path:
        dest = self.tmp / "dest"
        dest.mkdir()
        _write_tree(dest, files)
        return dest

    def test_apply_patch_success(self) -> None:
        dest = self._dest({"a.txt": "old\n", "keep.txt": "keep\n"})
        patch = self.tmp / "p.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "old\n"}, {"a.txt": "new\n", "b.txt": "b\n"}))
        apply_patch(dest, patch)
        self.assertEqual((dest / "a.txt").read_text(encoding="utf-8"), "new\n")
        self.assertEqual((dest / "b.txt").read_text(encoding="utf-8"), "b\n")
        self.assertEqual((dest / "keep.txt").read_text(encoding="utf-8"), "keep\n")

    def test_apply_patch_conflict_leaves_destination_unchanged(self) -> None:
        dest = self._dest({"a.txt": "different base\n"})
        patch = self.tmp / "p.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "old\n"}, {"a.txt": "new\n"}))
        before = _snapshot_bytes(dest)
        with self.assertRaises(PatchConflictError):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))

    def test_apply_patch_already_applied_conflict(self) -> None:
        dest = self._dest({"a.txt": "old\n"})
        patch = self.tmp / "p.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "old\n"}, {"a.txt": "new\n"}))
        apply_patch(dest, patch)
        before = _snapshot_bytes(dest)
        with self.assertRaises(PatchConflictError):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))

    def test_apply_patch_rejects_deletion(self) -> None:
        dest = self._dest({"a.txt": "a\n"})
        patch = self.tmp / "delete.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "a\n"}, {}))
        before = _snapshot_bytes(dest)
        with self.assertRaises(RejectedChange):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))
        self.assertTrue((dest / "a.txt").exists())

    def test_apply_patch_rejects_symlink_patch(self) -> None:
        dest = self._dest({"a.txt": "a\n"})
        patch = self.tmp / "symlink.patch"
        patch.write_bytes(_symlink_patch())
        self.assertIn(b"new file mode 120000", patch.read_bytes())
        before = _snapshot_bytes(dest)
        with self.assertRaises(RejectedChange):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))
        self.assertFalse((dest / "link.txt").exists())

    def test_apply_patch_rejects_binary_patch(self) -> None:
        dest = self._dest({"a.txt": "a\n"})
        patch = self.tmp / "binary.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "a\n"}, {"data.bin": b"\x00\x01\x02"}))
        self.assertIn(b"GIT binary patch", patch.read_bytes())
        before = _snapshot_bytes(dest)
        with self.assertRaises(RejectedChange):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))
        self.assertFalse((dest / "data.bin").exists())

    def test_apply_patch_rejects_traversal_path(self) -> None:
        dest = self._dest({"a.txt": "a\n"})
        malicious = (
            "diff --git a/../evil.txt b/../evil.txt\n"
            "new file mode 100644\n"
            "index 0000000..e69de29\n"
            "--- /dev/null\n"
            "+++ b/../evil.txt\n"
            "@@ -0,0 +1 @@\n"
            "+pwn\n"
        )
        patch = self.tmp / "traversal.patch"
        patch.write_text(malicious, encoding="utf-8")
        before = _snapshot_bytes(dest)
        with self.assertRaises(PatchError):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_apply_patch_rejects_rename(self) -> None:
        with tempfile.TemporaryDirectory(prefix="relay-test-rename-") as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _run_git(repo, "init", "-q")
            _write_tree(repo, {"old.txt": "same\n"})
            _commit_all(repo)
            os.rename(repo / "old.txt", repo / "new.txt")
            _run_git(repo, "add", "-A")
            proc = _run_git(repo, "diff", "--cached", "--full-index")
            rename_patch = proc.stdout
        self.assertIn(b"rename from old.txt", rename_patch)
        patch = self.tmp / "rename.patch"
        patch.write_bytes(rename_patch)
        dest = self._dest({"old.txt": "same\n"})
        before = _snapshot_bytes(dest)
        with self.assertRaises((PatchError, RejectedChange)):
            apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))

    def test_apply_patch_empty_patch_is_noop(self) -> None:
        dest = self._dest({"a.txt": "a\n"})
        patch = self.tmp / "empty.patch"
        patch.write_bytes(b"")
        before = _snapshot_bytes(dest)
        apply_patch(dest, patch)
        self.assertEqual(before, _snapshot_bytes(dest))

    def test_apply_patch_rejects_non_regular_destination(self) -> None:
        target = self.tmp / "not-a-dir"
        target.write_text("x", encoding="utf-8")
        patch = self.tmp / "p.patch"
        patch.write_bytes(_git_patch_from_trees({"a.txt": "a\n"}, {"a.txt": "b\n"}))
        with self.assertRaises(InvalidPathError):
            apply_patch(target, patch)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


# ---------------------------------------------------------------------------
# content manifests, repo facts, and replay review


class ManifestTests(WorkspaceTest):
    def _tree(self, name: str, files: dict[str, bytes | str]) -> Path:
        root = self.tmp / name
        root.mkdir()
        _write_tree(root, files)
        return root

    def test_content_manifest_lists_paths_sizes_modes_and_digests(self) -> None:
        root = self._tree("manifest-tree", {"a.txt": "alpha\n", "src/b.txt": "beta\n", "run.sh": "#!/bin/sh\n"})
        os.chmod(root / "run.sh", 0o755)
        manifest = ws.content_manifest(root)

        self.assertEqual(manifest["version"], ws.MANIFEST_VERSION)
        self.assertEqual(manifest["count"], 3)
        self.assertEqual(manifest["total_bytes"], 6 + 5 + 10)
        self.assertEqual([item["path"] for item in manifest["files"]], ["a.txt", "run.sh", "src/b.txt"])
        by_path = {item["path"]: item for item in manifest["files"]}
        self.assertEqual(by_path["a.txt"]["sha256"], hashlib.sha256(b"alpha\n").hexdigest())
        self.assertEqual(by_path["a.txt"]["size"], 6)
        self.assertEqual(by_path["run.sh"]["mode"], 0o755)
        self.assertEqual(manifest["digest"], ws.manifest_digest(manifest["files"]))
        self.assertNotIn("text", json.dumps(manifest))
        self.assertEqual(ws.validate_manifest(manifest), manifest)

    def test_content_manifest_is_deterministic(self) -> None:
        root = self._tree("manifest-repeat", {"a.txt": "same\n"})
        self.assertEqual(ws.content_manifest(root), ws.content_manifest(root))

    def test_content_manifest_rejects_symlink(self) -> None:
        root = self._tree("manifest-link", {"a.txt": "a\n"})
        os.symlink("a.txt", root / "link.txt")
        with self.assertRaises(RejectedChange):
            ws.content_manifest(root)

    def test_validate_manifest_rejects_tampering(self) -> None:
        manifest = ws.content_manifest(self._tree("manifest-tamper", {"a.txt": "a\n"}))
        manifest["files"][0]["size"] = 999
        with self.assertRaises(WorkspaceError):
            ws.validate_manifest(manifest)

    def test_manifest_diff_classifies_added_removed_changed(self) -> None:
        before = ws.content_manifest(self._tree("diff-before", {"same.txt": "s\n", "gone.txt": "g\n", "a.txt": "old\n"}))
        after = ws.content_manifest(self._tree("diff-after", {"same.txt": "s\n", "a.txt": "new\n", "new.txt": "n\n"}))
        diff = ws.manifest_diff(before, after)
        self.assertFalse(diff["equal"])
        self.assertEqual(diff["added"], ["new.txt"])
        self.assertEqual(diff["removed"], ["gone.txt"])
        self.assertEqual(diff["changed"], ["a.txt"])

    def test_manifest_diff_reports_equal_for_identical_trees(self) -> None:
        root = self._tree("diff-equal", {"a.txt": "a\n"})
        diff = ws.manifest_diff(ws.content_manifest(root), ws.content_manifest(root))
        self.assertTrue(diff["equal"])
        self.assertEqual(diff["added"], [])
        self.assertEqual(diff["removed"], [])
        self.assertEqual(diff["changed"], [])


class RepoFactsTests(WorkspaceTest):
    def test_repo_facts_clean_repository(self) -> None:
        repo = self.make_repo({"a.txt": "a\n", "src/b.txt": "b\n"})
        facts = ws.repo_facts(repo, ["a.txt", "src"])
        self.assertTrue(facts["git"])
        self.assertEqual(facts["dirty"], [])
        self.assertEqual(facts["untracked"], [])
        self.assertEqual(len(facts["head"]), 40)

    def test_repo_facts_reports_dirty_and_untracked(self) -> None:
        repo = self.make_repo({"a.txt": "a\n", "src/b.txt": "b\n"})
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (repo / "src" / "new.txt").write_text("new\n", encoding="utf-8")
        facts = ws.repo_facts(repo, ["a.txt", "src"])
        self.assertEqual(facts["dirty"], ["a.txt"])
        self.assertEqual(facts["untracked"], ["src/new.txt"])

    def test_repo_facts_exact_untracked_file(self) -> None:
        repo = self.make_repo({"a.txt": "a\n"})
        (repo / "new.txt").write_text("new\n", encoding="utf-8")
        facts = ws.repo_facts(repo, ["new.txt"])
        self.assertEqual(facts["dirty"], [])
        self.assertEqual(facts["untracked"], ["new.txt"])

    def test_repo_facts_non_git_directory(self) -> None:
        root = self.tmp / "plain"
        root.mkdir()
        (root / "a.txt").write_text("a\n", encoding="utf-8")
        self.assertEqual(ws.repo_facts(root, ["a.txt"]), {"git": False, "dirty": [], "untracked": [], "head": None})


class ReplayPatchTests(WorkspaceTest):
    def _patch(self, before: dict[str, bytes | str], after: dict[str, bytes | str]) -> tuple[Path, Path]:
        before_root = self.tmp / ("replay-before-%d" % len(list(self.tmp.iterdir())))
        before_root.mkdir()
        _write_tree(before_root, before)
        patch = self.tmp / ("replay-%d.patch" % len(list(self.tmp.iterdir())))
        patch.write_bytes(_git_patch_from_trees(before, after))
        return before_root, patch

    def test_replay_patch_reports_before_after_and_keeps_dest(self) -> None:
        dest, patch = self._patch({"a.txt": "old\n", "stay.txt": "s\n"}, {"a.txt": "new\n", "stay.txt": "s\n", "b.txt": "b\n"})
        before_bytes = _snapshot_bytes(dest)
        result = ws.replay_patch(dest, patch)

        self.assertEqual(result["before"], ws.content_manifest(dest))
        self.assertEqual(result["changed"], ["a.txt", "b.txt"])
        self.assertEqual(result["after"]["count"], 3)
        self.assertEqual(result["patch_sha256"], hashlib.sha256(patch.read_bytes()).hexdigest())
        self.assertEqual(result["patch_size"], patch.stat().st_size)
        self.assertEqual(before_bytes, _snapshot_bytes(dest))

    def test_replay_patch_rejects_removed_file(self) -> None:
        dest, patch = self._patch({"a.txt": "a\n", "b.txt": "b\n"}, {"a.txt": "a\n"})
        with self.assertRaises(RejectedChange):
            ws.replay_patch(dest, patch)

    def test_validate_manifest_roundtrip_after_json(self) -> None:
        root = self.tmp / "manifest-json"
        root.mkdir()
        _write_tree(root, {"a.txt": "a\n"})
        manifest = ws.content_manifest(root)
        self.assertEqual(ws.validate_manifest(json.loads(json.dumps(manifest))), manifest)
