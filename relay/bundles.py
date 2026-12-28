"""Local handoff of explicit public text, without access to the host project.

Only a single content-addressed directory immediately below the private bundle
store can be a managed source. A run always gets its own separate /work copy.
"""
import errno
import os
from pathlib import Path
import re
import tempfile

from . import gateway, workspace


def is_bundle(root, repo):
    return repo.parent == Path(root) / 'bundles' and re.fullmatch('[a-f0-9]{64}', repo.name) is not None


def intact(root, repo):
    if not is_bundle(root, repo):
        return False
    try:
        if (not repo.is_absolute() or repo.resolve(strict=True) != repo
                or repo.parent.stat().st_mode & 0o077 or repo.stat().st_mode & 0o077
                or repo.parent.stat().st_uid != os.geteuid() or repo.stat().st_uid != os.geteuid()):
            return False
        # Ordinary Git snapshots omit VCS internals. Managed inputs cannot have any.
        for folder, dirs, files in os.walk(repo):
            if workspace._VCS_DIRS.intersection(dirs + files):
                return False
        manifest = workspace.content_manifest(repo)
        return (0 < manifest['count'] <= 100 and manifest['digest'] == repo.name
                and not any(workspace.is_markdown(item['path']) for item in manifest['files']))
    except (OSError, RuntimeError, workspace.WorkspaceError):
        return False


def stage(root, args):
    """Only accepts literal UTF-8 content. No path on the host is read from input."""
    from .store import valid_path
    files = args.get('files')
    if (set(args) != {'public', 'files'} or args['public'] is not True
            or not isinstance(files, list) or not 1 <= len(files) <= 100):
        raise ValueError('invalid_bundle')
    entries = {}
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {'path', 'text'}:
            raise ValueError('invalid_bundle')
        path, text = item['path'], item['text']
        if (not valid_path(path) or not isinstance(text, str) or path in entries
                or any(workspace._is_default_excluded(p) for p in path.split('/'))):
            raise ValueError('invalid_bundle_path')
        if workspace.is_markdown(path):
            raise ValueError('markdown_not_allowed')
        data = text.encode('utf-8')
        total += len(data)
        if len(data) > workspace.MAX_FILE_BYTES or total > workspace.MAX_TOTAL_BYTES:
            raise ValueError('bundle_too_large')
        gateway.check_text(path)
        gateway.check_text(text)
        entries[path] = data
    if any(str(part) in entries for path in entries for part in Path(path).parents):
        raise ValueError('invalid_bundle_path')
    parent = Path(root) / 'bundles'
    parent.mkdir(mode=0o700, exist_ok=True)
    if (parent.resolve(strict=True) != parent or parent.stat().st_mode & 0o077
            or parent.stat().st_uid != os.geteuid()):
        raise ValueError('invalid_bundle_store')
    with tempfile.TemporaryDirectory(dir=parent) as td:
        source = Path(td) / 'source'
        source.mkdir(mode=0o700)
        for path, data in entries.items():
            target = source / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open('xb') as output:
                output.write(data)
            target.chmod(0o600)
        manifest = workspace.content_manifest(source)
        repo = parent / manifest['digest']
        try:
            source.rename(repo)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        if not intact(root, repo):
            raise ValueError('bundle_changed')
    return dict(repo=str(repo), paths=sorted({name.split('/')[0] for name in entries}),
                files=sorted(entries), count=len(entries), bytes=total, digest=repo.name)
