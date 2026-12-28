"""Shared configuration contract for the broker and scheduler."""
import contextlib
import fcntl
import os
import re
import stat
from .endpoint import normalize_base_url, DEFAULT_BASE_URL as DEFAULT_BASE, LEGACY_BASE_URL
from . import gateway

EFFORTS = ('auto','none','minimal','low','medium','high','xhigh','max')
DEFAULTS = dict(api_base_url=DEFAULT_BASE, max_output_tokens=0, reasoning_effort='auto',
                api_timeout=180, cpu_limit=1.5, memory_mb=1024, tmp_mb=384,
                pids_limit=256, verify_seconds=300, cooldown_seconds=300,
                account_interval=60, degraded_reasoning_effort='max',
                follow_platform=False, auto_start=False, ability_check=False,
                interruption_retries=3)
FIELDS = ('enabled', 'public_repositories', 'local_limit', 'session_seconds',
          'model', 'handoff_at', 'stop_at', 'warn_tokens', 'stop_tokens', *DEFAULTS)
# 已废弃字段：旧配置读取时忽略，写回时删除。
DEPRECATED_FIELDS = ('max_sessions',)
RANGES = {
    'local_limit': (1, 32), 'interruption_retries': (0, 20), 'session_seconds': (60, 7200),
    'handoff_at': (1, 79), 'stop_at': (2, 80), 'warn_tokens': (1, 199999),
    'stop_tokens': (2, 200000), 'max_output_tokens': (0, 128000),
    # The installed container bridge has a 300 second idle timeout.
    'api_timeout': (10, 290), 'memory_mb': (512, 8192), 'tmp_mb': (64, 4096),
    'pids_limit': (64, 1024), 'verify_seconds': (10, 1800),
    'cooldown_seconds': (60, 3600), 'account_interval': (60, 110)
}

def extract(data):
    # Pre-address configurations and one-line credentials were both for the legacy host.
    merged = {**DEFAULTS, 'api_base_url': LEGACY_BASE_URL, **data}
    if not all(name in merged for name in FIELDS):
        raise ValueError('配置字段缺失')
    return {name: merged[name] for name in FIELDS}

def check_integer(field, value):
    low, high = RANGES[field]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{field} 必须是 {low} 到 {high} 的整数')
    return value

RESOURCE_DEFAULTS = {k: DEFAULTS[k] for k in ('cpu_limit','memory_mb','pids_limit','tmp_mb','verify_seconds')}

def resource_limits(cfg=None):
    values = {k: (cfg or {}).get(k, v) for k, v in RESOURCE_DEFAULTS.items()}
    for field in RESOURCE_DEFAULTS:
        if field != 'cpu_limit':
            check_integer(field, values[field])
    cpu = values['cpu_limit']
    if type(cpu) not in (int, float) or not 0.25 <= cpu <= 8 or cpu * 4 % 1:
        raise ValueError('CPU 核数应在 0.25 到 8 之间，按 0.25 递增')
    if values['tmp_mb'] >= values['memory_mb']:
        raise ValueError('临时盘容量须小于内存上限')
    return values

def validate(values):
    if not isinstance(values, dict) or set(values) != set(FIELDS):
        raise ValueError('配置字段不完整或包含不允许修改的字段')
    if type(values['enabled']) is not bool:
        raise ValueError('派工开关必须为布尔值')
    for field in ('follow_platform', 'auto_start', 'ability_check'):
        if type(values[field]) is not bool:
            raise ValueError(f'{field} 必须为布尔值')
    resource_limits(values)
    for field in RANGES.keys() - RESOURCE_DEFAULTS.keys():
        check_integer(field, values[field])
    if values['handoff_at'] >= values['stop_at'] or values['warn_tokens'] >= values['stop_tokens']:
        raise ValueError('交接预警必须早于停止阈值')
    if values['reasoning_effort'] not in EFFORTS:
        raise ValueError('推理力度无效')
    if values['degraded_reasoning_effort'] not in EFFORTS:
        raise ValueError('未答对档推理力度无效')
    model = values['model']
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,255}', model):
        raise ValueError('模型 ID 格式无效')
    repos = values['public_repositories']
    if type(repos) is not list or not all(isinstance(p, str) for p in repos):
        raise ValueError('公开项目必须为路径列表')
    if len(set(repos)) != len(repos):
        raise ValueError('仓库白名单不能重复')
    url = normalize_base_url(values['api_base_url'])
    try:
        gateway.check_text(model)
        gateway.check_text(url)
    except gateway.Blocked:
        raise ValueError('模型或地址中包含疑似敏感信息') from None
    return {**values, 'api_base_url': url}


@contextlib.contextmanager
def config_lock(directory, write=False):
    # Lock the stable directory, not a file replaced by the writer.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


KEY_NAME = 'upstream.key'

def validate_key(secret):
    if not isinstance(secret, str) or not re.fullmatch(r'[!-~]{1,4096}', secret):
        raise ValueError('API Key 只能包含可见 ASCII 字符，不能带空格或换行')
    return secret

def key_bytes(directory):
    path = directory / KEY_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError('密钥文件不可用') from None
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077
                or st.st_nlink != 1 or st.st_size > 8192):
            raise ValueError('密钥文件权限或格式异常')
        return f.read(8193)

def bound_key(raw, url):
    if raw is None:
        raise ValueError('尚未设置密钥')
    try:
        lines = raw.decode('ascii').splitlines()
    except UnicodeError:
        raise ValueError('密钥编码无效') from None
    # A legacy one-line key is valid only for the original Pirten endpoint.
    if len(lines) == 1 and url == LEGACY_BASE_URL:
        return validate_key(lines[0])
    if len(lines) == 2 and lines[0] == url:
        return validate_key(lines[1])
    raise ValueError('密钥与上游地址不匹配，请重新设置')
