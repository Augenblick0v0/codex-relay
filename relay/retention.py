"""One stopped worker and its sealed Codex rollout per ledger session, for 24h.

Only the scheduler owns this lifecycle. A status read never starts a client,
changes the deadline, reads the transcript or contacts Docker.
"""
import contextlib
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import time
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TTL = 24 * 60 * 60
LABEL = 'io.codex-relay.retained-session'
_MAX_FILE = 32 * 1024 * 1024  # same maximum file size as the isolated runner
_SID = re.compile(r'ses_[0-9a-f]{24}')
_ID = re.compile(r'[a-f0-9]{64}')
_ERRORS = (OSError, ValueError, RecursionError, subprocess.SubprocessError, sqlite3.Error)
_ROLLOUT = re.compile(r'rollout-(\d{4})-(\d\d)-(\d\d)T\d\d-\d\d-\d\d-([0-9a-f-]{36})\.jsonl')
_SCHEMA = """CREATE TABLE IF NOT EXISTS session_retention (
    session_id TEXT PRIMARY KEY REFERENCES ledger_sessions(session_id),
    container_id TEXT, state TEXT NOT NULL, expires_at INTEGER,
    has_history INTEGER NOT NULL DEFAULT 0
)"""


def _valid(sid):
    if not isinstance(sid, str) or not _SID.fullmatch(sid):
        raise ValueError('invalid_session')
    return sid


def _name(sid):
    return 'relay-' + _valid(sid).replace('_', '-')


def _root(root):
    path = Path(root) / 'retention'
    if path.is_symlink():
        raise ValueError('unsafe_retention_path')
    return path


def _folder(root, sid):
    path = _root(root) / _valid(sid)
    if path.is_symlink():
        raise ValueError('unsafe_retention_path')
    return path


def _key_path(root, sid):
    # Keep the per-session key out of both the worker mount and the archive.
    path = Path(root) / '.retention-keys'
    if path.is_symlink():
        raise ValueError('unsafe_retention_path')
    return path / (_valid(sid) + '.bin')


def _lookup(root, sid):
    _valid(sid)
    with contextlib.closing(sqlite3.connect((Path(root) / 'jobs.db').absolute().as_uri() + '?mode=ro',
                                            uri=True, timeout=3)) as sql:
        sql.row_factory = sqlite3.Row
        if not sql.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_retention'").fetchone():
            return None
        return sql.execute("""SELECT r.*,s.thread_id,s.ended_at,s.run,s.task
            FROM session_retention r JOIN ledger_sessions s USING(session_id)
            WHERE session_id=?""", (sid,)).fetchone()


def public_status(root, session_id, *, now=None):
    """Return only closed, non-sensitive lifecycle fields. Legacy sessions lack a row."""
    try:
        row = _lookup(root, session_id)
    except (ValueError, OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    state, deadline = row['state'], row['expires_at']
    available = state == 'retained' and bool(row['has_history'])
    if state == 'active' and row['ended_at'] is not None:
        state = 'unavailable'
    if state != 'expired' and deadline is not None and (time.time() if now is None else now) >= deadline:
        state, available = 'cleanup_pending', False
    if available:
        try:
            for path in (_key_path(root, session_id), _folder(root, session_id) / 'history.enc'):
                meta = path.lstat()
                if not stat.S_ISREG(meta.st_mode) or not meta.st_size or meta.st_nlink != 1:
                    raise ValueError('missing_history')
        except (ValueError, OSError):
            state, available = 'unavailable', False
    if state not in ('active', 'retained', 'expired', 'cleanup_pending', 'unavailable'):
        state, available = 'unavailable', False
    return dict(state=state, expires_at=deadline, has_history=available)


def register(db, sid):
    """Register before Docker starts, so a scheduler crash leaves a recoverable record."""
    folder = _folder(db.root, sid)
    with db.tx() as sql:
        sql.execute(_SCHEMA)
        if not sql.execute("""SELECT 1 FROM ledger_sessions WHERE session_id=?
                AND state='running' AND ended_at IS NULL""", (sid,)).fetchone():
            raise ValueError('session_closed')
        sql.execute("INSERT INTO session_retention(session_id,state) VALUES(?,'active')", (sid,))
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700)
    live = folder / 'live'
    live.mkdir(mode=0o700)
    if os.geteuid() == 0:
        os.chown(live, 65532, 65532)
    return dict(name=_name(sid), live=live, session_id=sid)


def _inspect(name):
    # No config, environment, filesystem paths or guest output in the result.
    fmt = ('{{.Id}} {{.Name}} {{.State.Status}} {{.State.FinishedAt}} '
           '{{index .Config.Labels "' + LABEL + '"}}')
    result = subprocess.run(['docker', 'container', 'inspect', '--format', fmt, name],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    if result.returncode:
        if re.search(rb'No such (?:object|container): ', result.stderr):
            return None
        raise OSError('docker_inspect_failed')
    fields = result.stdout.decode('ascii').strip().split()
    if len(fields) != 5:
        raise ValueError('container_unrecognized')
    cid, actual, state, finished, sid = fields
    data = dict(id=cid, name=actual.removeprefix('/'), session_id=sid,
                paused=state == 'paused', running=state not in ('created', 'exited', 'dead'))
    if state in ('exited', 'dead') and not finished.startswith('0001-'):
        data['finished_at'] = datetime.datetime.fromisoformat(finished).timestamp()
    return data


def _owned(root, sid, row):
    info = _inspect(_name(sid))
    cidfile = _folder(root, sid) / 'container.id'
    if info is None:
        return None
    # A matching name or label alone is insufficient. The Docker CLI writes
    # this file outside the guest mount before it attaches to the container.
    cid = _read_file(cidfile, 128).decode('ascii').strip() if cidfile.exists() else row['container_id']
    if (info.get('name') != _name(sid) or info.get('session_id') != sid
            or not _ID.fullmatch(info.get('id', ''))
            or cid != info['id']
            or row['container_id'] not in (None, info['id'])):
        raise ValueError('container_ownership_mismatch')
    return info


def _stop(info):
    if info and info['running']:
        if info.get('paused'):
            subprocess.run(['docker', 'container', 'unpause', info['id']], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        subprocess.run(['docker', 'container', 'stop', '--time', '8', info['id']],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)


def interrupt(db, sid):
    """Stop a stalled or orphaned worker. Never remove it on interruption."""
    with _lock(db.root, sid):
        row = _lookup(db.root, sid)
        if row and row['state'] == 'active':
            _stop(_owned(db.root, sid, row))


def _remove(cid):
    # No force option. If someone starts the container between inspect and rm,
    # Docker refuses the removal and the next sweep retries.
    subprocess.run(['docker', 'container', 'rm', cid], check=True, timeout=15,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _read_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= limit:
            raise ValueError('invalid_rollout')
        data = stream.read(limit + 1)
        if len(data) != st.st_size:
            raise ValueError('rollout_changed')
        return data


def _check_rollout(name, data, thread):
    match = _ROLLOUT.fullmatch(name)
    if not match or match[4] != thread or str(UUID(thread)) != thread:
        raise ValueError('wrong_thread')
    header = json.loads(data.partition(b'\n')[0])
    if (not isinstance(header, dict) or header.get('type') != 'session_meta'
            or not isinstance(header.get('payload'), dict) or header['payload'].get('id') != thread):
        raise ValueError('wrong_thread')
    return Path('sessions', *match.groups()[:3], name)


def _find_rollout(live, thread):
    """Read only the claimed thread after Docker has stopped. Never follow guest links."""
    if not thread or not live.exists() or live.is_symlink():
        return None
    levels = (r'relay-session-[a-z0-9_-]+', 'home', r'\.codex', 'sessions',
              r'\d{4}', r'\d{2}', r'\d{2}')
    parents = [live]
    for pattern in levels:
        children = []
        for parent in parents:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if re.fullmatch(pattern, entry.name) and entry.is_dir(follow_symlinks=False):
                        children.append(Path(entry.path))
                        if len(children) > 512:
                            raise ValueError('invalid_runtime_tree')
        parents = children
    found = None
    for parent in parents:
        with os.scandir(parent) as entries:
            for entry in entries:
                m = _ROLLOUT.fullmatch(entry.name)
                if m and m[4] == thread:
                    if found or not entry.is_file(follow_symlinks=False):
                        raise ValueError('invalid_rollout')
                    data = _read_file(entry.path, _MAX_FILE)
                    _check_rollout(entry.name, data, thread)
                    found = (entry.name, data)
    return found


def _write(path, data):
    temp = path.with_suffix('.part')
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), 'wb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _open_archive(root, row, deadline):
    sid = row['session_id']
    key = _read_file(_key_path(root, sid), 32)
    sealed = _read_file(_folder(root, sid) / 'history.enc', _MAX_FILE + 256)
    aad = (sid + ':' + str(deadline)).encode()
    try:
        data = AESGCM(key).decrypt(sealed[:12], sealed[12:], aad)
    except InvalidTag:
        raise ValueError('invalid_rollout') from None
    name, _, rollout = data.partition(b'\n')
    path = _check_rollout(name.decode('ascii'), rollout, row['thread_id'])
    return path, rollout


def _seal(root, row, deadline):
    # The worker only sees live/. Archive a single rollout, never the entire
    # HOME, guest configuration, logs, process state or credential cache.
    folder = _folder(root, row['session_id'])
    archive = folder / 'history.enc'
    if archive.exists():
        try:
            _open_archive(root, row, deadline)
            return True
        except (ValueError, FileNotFoundError, RecursionError):
            # Interrupted sealing. Try the original if it still exists.
            pass
    try:
        found = _find_rollout(folder / 'live', row['thread_id'])
    except (ValueError, RecursionError):
        return False
    if found is None:
        return False
    name, payload = found
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    aad = (row['session_id'] + ':' + str(deadline)).encode()
    sealed = AESGCM(key).encrypt(nonce, name.encode() + b'\n' + payload, aad)
    key_file = _key_path(root, row['session_id'])
    key_file.parent.mkdir(mode=0o700, exist_ok=True)
    _write(key_file, key)
    _write(archive, nonce + sealed)
    return True


def history(root, sid, *, now=None):
    """Decrypt into memory only, with the original deadline, session and thread binding."""
    row = _lookup(root, sid)
    if (not row or row['state'] != 'retained' or not row['has_history']
            or (time.time() if now is None else now) >= row['expires_at']):
        raise ValueError('history_unavailable')
    return _open_archive(root, row, row['expires_at'])


def _delete_tree(path):
    if path.is_symlink() or not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError('unsafe_retention_path')
    if path.exists():
        shutil.rmtree(path)


@contextlib.contextmanager
def _lock(root, sid):
    folder = _folder(root, sid)
    if not folder.exists():
        yield
        return
    with os.fdopen(os.open(folder / 'lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def finish(db, sid, *, now=None, stop=False):
    """Record the first stop exactly once, before sealing or removing scratch files."""
    with _lock(db.root, sid):
        row = _lookup(db.root, sid)
        if not row or row['state'] not in ('active', 'unavailable'):
            return
        info = _owned(db.root, sid, row)
        if stop and row['state'] == 'active' and info and info['running']:
            _stop(info)
            info = _owned(db.root, sid, row)
        if info and info['running']:
            return
        stopped = (info or {}).get('finished_at')
        if not stopped:
            stopped = row['ended_at'] / 1e9 if row['ended_at'] else time.time()
        deadline = row['expires_at'] or math.ceil(now if now is not None else stopped) + TTL
        with db.tx() as sql:
            sql.execute("""UPDATE session_retention SET state='unavailable', expires_at=?,
                container_id=COALESCE(container_id,?) WHERE session_id=?""",
                        (deadline, info and info['id'], sid))
        folder = _folder(db.root, sid)
        sealed = _seal(db.root, row, deadline)
        _delete_tree(folder / 'live')
        with db.tx() as sql:
            sql.execute("""UPDATE session_retention SET state='retained',has_history=?
                           WHERE session_id=?""", (int(sealed), sid))


def _expire_one(db, sid, now):
    with _lock(db.root, sid):
        row = _lookup(db.root, sid)
        if not row or row['state'] == 'expired' or not row['expires_at'] or now < row['expires_at']:
            return
        with db.tx() as sql:
            sql.execute("UPDATE session_retention SET state='cleanup_pending',has_history=0 WHERE session_id=?", (sid,))
        # Close access even if the Docker daemon is offline or removal fails.
        key = _key_path(db.root, sid)
        key.unlink(missing_ok=True)
        key.with_suffix('.part').unlink(missing_ok=True)
        info = _owned(db.root, sid, row)
        if info:
            if info['running']:
                return
            _remove(info['id'])
        _delete_tree(_folder(db.root, sid))
        with db.tx() as sql:
            sql.execute("UPDATE session_retention SET state='expired' WHERE session_id=?", (sid,))


def expire(db, *, now=None):
    """Reconcile interrupted closes and reap only registered, expired, stopped sessions."""
    now = time.time() if now is None else now
    with db.tx() as sql:
        if not sql.execute("SELECT 1 FROM sqlite_master WHERE name='session_retention' AND type='table'").fetchone():
            return
        rows = sql.execute("""SELECT r.session_id,r.expires_at
            FROM session_retention r JOIN ledger_sessions s USING(session_id)
            WHERE (r.state!='expired' AND r.expires_at<=?)
               OR (r.state IN ('active','unavailable') AND s.ended_at IS NOT NULL)""", (now,)).fetchall()
    for row in rows:
        sid = row['session_id']
        try:
            if not row['expires_at'] or row['expires_at'] > now:
                # An unfinished close is retried only after the ledger is closed.
                finish(db, sid, stop=True)
            _expire_one(db, sid, now)
        except _ERRORS:
            # Preserve the record for the next pass. Do not block dispatch or
            # prevent another session's resources from expiring.
            continue


def close_worker(db, sid):
    """On exit or scheduler restart, stop the matching worker before sealing."""
    try:
        finish(db, sid, stop=True)
    except _ERRORS:
        # Never replace a successful job outcome with a housekeeping failure.
        # The scheduler will retry this exact session after it becomes terminal.
        with contextlib.suppress(sqlite3.Error, OSError):
            db.meta('last_retention_failure', {'time': int(time.time()), 'session_id': sid})
