"""Web 控制台用的 relay.toml 读写层。

密钥独立写入并校验地址绑定，仅返回就绪状态。
写操作在目录内文件锁下完成：版本比对、校验、备份、临时文件原子替换。
数值范围与 ``relay.store.config`` 保持一致。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import tempfile
import time
import tomllib

from . import settings
from .settings import DEPRECATED_FIELDS, DEFAULTS, FIELDS, KEY_NAME

CONFIG_NAME = 'relay.toml'
BACKUP_DIR = 'backups'
BACKUP_KEEP = 20
MAX_PATH = 250

# 绝不作为公开项目根目录的系统目录（含子树）。
_SYSTEM_DIRS = ('/bin', '/boot', '/dev', '/etc', '/lib', '/lib32', '/lib64', '/libx32',
                '/opt', '/proc', '/run', '/sbin', '/snap', '/sys', '/usr', '/var')
# 路径里任意一段命中这些名字，就视为凭据或私密配置区域。
_CREDENTIAL_PARTS = frozenset({
    '.ssh', '.gnupg', '.gpg', '.aws', '.azure', '.config', '.docker', '.kube', '.local',
    '.cache', '.password-store', '.1password', '.vault', '.codex', '.claude', '.dsh',
    '.netrc', '.git-credentials', '.npmrc', '.pypirc', '.git', '.env',
})
_CREDENTIAL_NAMES = frozenset({
    'id_rsa', 'id_dsa', 'id_ecdsa', 'id_ed25519', 'authorized_keys', 'known_hosts',
})


def _version(directory, raw):
    try:
        st = (directory / KEY_NAME).lstat()
    except FileNotFoundError:
        return _sha256(raw)
    # Include key-only rotations without exposing a digest of the credential.
    return _sha256(raw + f"\0{st.st_ino}:{st.st_ctime_ns}".encode())


def _view(directory, raw, values):
    try:
        settings.bound_key(settings.key_bytes(directory), values['api_base_url'])
        ready = True
    except (OSError, ValueError):
        ready = False
    return {'version': _version(directory, raw), 'values': values, 'key_ready': ready}


def read_config(directory: Path) -> dict:
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('配置目录不存在')
    with settings.config_lock(directory):
        raw = _read_raw(directory)
        _, data = _parse(raw)
        return _view(directory, raw, settings.validate(settings.extract(data)))


def save_config(directory: Path, values: dict, version: str, confirm: bool = False,
                api_key: str = '', clear_key: bool = False) -> dict:
    if type(confirm) is not bool or type(clear_key) is not bool or not isinstance(api_key, str):
        raise ValueError('密钥操作或确认参数无效')
    if type(version) is not str or not version:
        raise ValueError('版本标识无效')
    if clear_key and api_key:
        raise ValueError('不能同时清除和写入密钥')
    if api_key:
        settings.validate_key(api_key)
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('配置目录不存在')

    with settings.config_lock(directory, write=True):
        raw = _read_raw(directory)
        if version != _version(directory, raw):
            raise ValueError('配置版本冲突，请刷新后重试')
        text, data = _parse(raw)
        current = settings.validate(settings.extract(data))
        new = settings.validate(values)
        if new != dict(current, enabled=False):
            for repo in new['public_repositories']:
                _check_repo_path(repo, directory)
        destination = new['api_base_url']
        changed = destination != current['api_base_url']
        edit_key = bool(api_key or clear_key)
        if (changed or edit_key) and not confirm:
            raise ValueError('修改上游或密钥需要明确确认')
        if clear_key and new['enabled']:
            raise ValueError('清除密钥前必须关闭派工')
        key_path = directory / KEY_NAME
        if changed and not edit_key and os.path.lexists(key_path):
            raise ValueError('更换地址必须同时更换或清除密钥')
        ready = bool(api_key) if edit_key else _view(directory, raw, current)['key_ready']
        _check_transition(current, new, ready, confirm)
        new_text = _render(text, new)
        expected = copy.deepcopy(data)
        for field in DEPRECATED_FIELDS:
            expected.pop(field, None)
        expected.update(new)
        try:
            written = tomllib.loads(new_text)
        except tomllib.TOMLDecodeError:
            raise ValueError('配置写回校验失败') from None
        if written != expected:
            raise ValueError('配置写回校验失败')
        new_raw = new_text.encode('utf-8')
        old_key = settings.key_bytes(directory) if edit_key else None
        if api_key and changed and old_key and api_key.encode() in old_key.splitlines():
            raise ValueError('请为新地址填写不同的密钥')
        _backup(directory, raw)
        try:
            if api_key:
                _atomic_write(key_path, f'{destination}\n{api_key}\n'.encode('ascii'))
            elif clear_key:
                key_path.unlink(missing_ok=True)
            _atomic_write(directory / CONFIG_NAME, new_raw)
        except OSError:
            # Readers share the directory lock. An interrupted cross-host edit
            # also fails closed because the key carries its own destination.
            if edit_key:
                if old_key is None:
                    key_path.unlink(missing_ok=True)
                else:
                    _atomic_write(key_path, old_key)
            raise ValueError('无法写入配置文件，请刷新检查') from None
        return _view(directory, new_raw, new)


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_raw(directory: Path) -> bytes:
    path = directory / CONFIG_NAME
    try:
        if path.is_symlink():
            raise ValueError('配置文件不能是符号链接')
        return path.read_bytes()
    except FileNotFoundError:
        raise ValueError('配置文件不存在') from None
    except OSError:
        raise ValueError('无法读取配置文件') from None


def _parse(raw: bytes):
    try:
        text = raw.decode('utf-8')
        data = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError('配置文件格式无效') from None
    if not isinstance(data, dict):
        raise ValueError('配置文件格式无效')
    return text, data


def _home_dirs() -> set:
    homes = set()
    try:
        homes.add(str(Path.home()))
    except RuntimeError:
        pass
    try:
        homes.update(entry.pw_dir for entry in pwd.getpwall() if entry.pw_dir)
    except (KeyError, OSError):
        pass
    homes.update(('/home', '/root'))
    homes.discard('/')
    return homes


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip('/') + '/')


def _check_repo_path(value: str, directory: Path) -> None:
    """拒绝危险或非规范的仓库路径，成功则返回（抛 ValueError）。"""
    if not value or len(value) > MAX_PATH:
        raise ValueError('仓库路径长度无效')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('仓库路径包含控制字符')
    if not value.startswith('/'):
        raise ValueError('仓库路径必须为绝对路径')
    path = Path(value)
    if str(path) != value:
        raise ValueError('仓库路径必须为规范绝对路径')
    if len(path.parts) < 3:
        raise ValueError('仓库路径范围过宽')
    for root in _SYSTEM_DIRS:
        if _within(value, root):
            raise ValueError('仓库路径不能位于系统目录')
    if value in _home_dirs():
        raise ValueError('仓库路径不能是家目录')
    for part in path.parts[1:]:
        low = part.lower()
        if low in _CREDENTIAL_PARTS or low in _CREDENTIAL_NAMES:
            raise ValueError('仓库路径不能包含凭据或私密目录')

    try:
        config_dir = str(directory.resolve())
    except OSError:
        config_dir = str(directory)
    for root in {config_dir, str(directory)}:
        if _within(value, root):
            raise ValueError('仓库路径不能位于配置目录')

    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise ValueError('仓库路径不存在') from None
    if str(resolved) != value:
        raise ValueError('仓库路径必须为规范路径')
    if not path.is_dir():
        raise ValueError('仓库路径不是目录')
    git = path / '.git'
    if git.is_symlink() or not git.is_dir():
        raise ValueError('仓库路径不是有效的 Git 目录')


def _check_transition(old: dict, new: dict, key_ready: bool, confirm: bool) -> None:
    # 仓库列表只限制 Git 直读。store.source_allowed 单独核验主控暂存的材料。
    added = set(new['public_repositories']) - set(old['public_repositories'])
    gated = (new['enabled'] and not old['enabled']) or (
        old['enabled'] and new['enabled'] and bool(added))
    if new.get('auto_start') and not old.get('auto_start') and not confirm:
        raise ValueError('开启主控计划自动启动需要确认此设置')
    if gated and not confirm:
        raise ValueError('启用或扩大仓库白名单需要明确确认')
    if new['enabled'] and not key_ready:
        raise ValueError('上游密钥文件未就绪，不能启用派工')
    if new['enabled'] and new['model'] == 'your-model-id':
        raise ValueError('请先将示例模型名替换为平台支持的模型 ID')


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _serialize(name: str, value) -> str:
    if name == 'enabled' or type(value) is bool:
        return 'true' if value else 'false'
    if name == 'public_repositories':
        return '[' + ', '.join(_toml_string(item) for item in value) + ']'
    if isinstance(value, str):
        return _toml_string(value)
    return str(value)


def _string_end(text: str, i: int) -> int:
    quote = text[i]
    if text.startswith(quote * 3, i):
        end = text.find(quote * 3, i + 3)
        if end < 0:
            raise ValueError('配置文件格式无效')
        return end + 3
    i += 1
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == '\\':
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    raise ValueError('配置文件格式无效')


def _value_end(text: str, i: int) -> int:
    """从值的首字符找到值结束后的下标（不含行尾注释和空白）。"""
    if i >= len(text):
        raise ValueError('配置文件格式无效')
    ch = text[i]
    if ch in '"\'':
        return _string_end(text, i)
    if ch in '[{':
        pairs = {'[': ']', '{': '}'}
        stack = []
        j = i
        while j < len(text):
            c = text[j]
            if c in '"\'':
                j = _string_end(text, j)
                continue
            if c == '#':
                nl = text.find('\n', j)
                j = len(text) if nl < 0 else nl + 1
                continue
            if c in '[{':
                stack.append(c)
            elif c in ']}':
                if not stack or pairs[stack.pop()] != c:
                    raise ValueError('配置文件格式无效')
                if not stack:
                    return j + 1
            j += 1
        raise ValueError('配置文件格式无效')
    j = i
    while j < len(text) and text[j] not in '\r\n#':
        j += 1
    while j > i and text[j - 1] in ' \t':
        j -= 1
    if j == i:
        raise ValueError('配置文件格式无效')
    return j


def _render(text: str, values: dict) -> str:
    """只替换可编辑字段的值并删除已废弃字段，保留注释、顺序、image 和其它未知内容。"""
    replacements = []
    seen = set()
    n = len(text)
    i = 0
    while i < n:
        j = i
        while j < n and text[j] in ' \t':
            j += 1
        if j >= n:
            break
        if text[j] in '\r\n':
            i = j + 1
            continue
        if text[j] == '#':
            nl = text.find('\n', j)
            i = n if nl < 0 else nl + 1
            continue
        if text[j] == '[':
            break  # 顶层赋值结束，后面的表不归本模块管
        match = re.match(r'([A-Za-z0-9_-]+)[ \t]*=', text[j:])
        if not match:
            nl = text.find('\n', j)
            i = n if nl < 0 else nl + 1
            continue
        name = match.group(1)
        start = j + match.end()
        while start < n and text[start] in ' \t\r\n':
            start += 1
        end = _value_end(text, start)
        if name in values:
            if name in seen:
                raise ValueError('配置文件格式无效')
            seen.add(name)
            replacements.append((start, end, _serialize(name, values[name])))
        elif name in DEPRECATED_FIELDS:
            # 已废弃字段整行删除，写回时不再保留。
            nl = text.find('\n', end)
            replacements.append((i, n if nl < 0 else nl + 1, ''))
        nl = text.find('\n', end)
        i = n if nl < 0 else nl + 1
    if set(FIELDS) - seen - DEFAULTS.keys():
        raise ValueError('配置文件字段缺失')
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    # Prefix missing defaults so they stay at top level even before [tables].
    prefix = ''.join(f'{k} = {_serialize(k, values[k])}\n' for k in DEFAULTS if k not in seen)
    return prefix + text


def _backup(directory: Path, raw: bytes) -> None:
    folder = directory / BACKUP_DIR
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    except OSError:
        raise ValueError('无法创建配置备份') from None
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    target = folder / ('relay-%s-%s.toml' % (stamp, _sha256(raw)[:12]))
    if not target.exists():
        try:
            _atomic_write(target, raw)
        except OSError:
            raise ValueError('无法创建配置备份') from None
    try:
        old = sorted(folder.glob('relay-*.toml'), key=lambda p: p.name)[:-BACKUP_KEEP]
        for path in old:
            path.unlink()
    except OSError:
        pass


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp',
                               dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
        try:
            dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            dfd = None
        if dfd is not None:
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
