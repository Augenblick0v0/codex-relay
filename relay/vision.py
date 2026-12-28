"""视觉识图工具链：附件、独立分账、按档案限额的视觉模型调用。

本模块只在宿主侧运行（可以用 Pillow）；容器内只跑 ``deploy/vision_mcp.py``
的纯标准库 stdio MCP 代理，通过会话 Unix socket 把请求送到这里。
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import json
import hashlib
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import ssl
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import attachments, endpoint, gateway, vision_config, vision_http
from .attachments import AttachmentError

DEFAULT_CONFIG_DIR = Path('/etc/codex-relay')

CALL_ID_RE = re.compile(r'[A-Za-z0-9_:.\-]{1,128}\Z')
SESSION_RE = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
DAY_RE = re.compile(r'[0-9]{8}\Z')

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 256 * 1024
MAX_QUESTION = 2000
IMAGE_TOKEN_ESTIMATE = 800       # 估价用的每块图片 token 估计（非计费）
DEFAULT_OUTPUT_ESTIMATE = 512


class VisionError(Exception):
    """稳定的短错误码 + 中文说明；不携带密钥、请求头或图片内容。"""

    def __init__(self, code, message=''):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class VisionRefusal(VisionError):
    """在发出任何外部请求前被拒绝（配额/状态/额度/参数）。"""


def _day(now_ns=None):
    return time.strftime('%Y%m%d', time.gmtime((now_ns or time.time_ns()) / 1e9 + 28800))


@dataclass(frozen=True)
class SessionContext:
    session_id: str
    workdir: Path
    run: str = ''
    task: str = ''
    extra_roots: tuple = ()

    def roots(self):
        return (Path(self.workdir),) + tuple(Path(x) for x in self.extra_roots)


# ---------------------------------------------------------------------------
# 独立分账
# ---------------------------------------------------------------------------
class VisionLedger:
    """``vision.sqlite3``：与主 ledger、上游 token 账本完全分开的视觉调用账。"""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS calls (
      call_id TEXT PRIMARY KEY,
      session_id TEXT NOT NULL,
      run TEXT NOT NULL DEFAULT '',
      task TEXT NOT NULL DEFAULT '',
      profile_id TEXT NOT NULL DEFAULT '',
      model TEXT NOT NULL DEFAULT '',
      at_ns INTEGER NOT NULL,
      day TEXT NOT NULL,
      state TEXT NOT NULL DEFAULT 'pending',
      status TEXT NOT NULL DEFAULT '',
      error_code TEXT NOT NULL DEFAULT '',
      input_tokens INTEGER NOT NULL DEFAULT 0,
      output_tokens INTEGER NOT NULL DEFAULT 0,
      total_tokens INTEGER NOT NULL DEFAULT 0,
      cost_micros INTEGER NOT NULL DEFAULT 0,
      images INTEGER NOT NULL DEFAULT 0,
      tiles INTEGER NOT NULL DEFAULT 0,
      response TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS vision_calls_session ON calls(session_id);
    CREATE INDEX IF NOT EXISTS vision_calls_task ON calls(run, task);
    CREATE INDEX IF NOT EXISTS vision_calls_day ON calls(day);
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = self._connect()
        try:
            db.executescript(self._SCHEMA)
            db.commit()
        finally:
            db.close()

    def _connect(self):
        db = sqlite3.connect(str(self.path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=5000')
        try:
            db.execute('PRAGMA journal_mode=WAL')
        except sqlite3.DatabaseError:
            pass
        return db

    @staticmethod
    def _row(row):
        return dict(row) if row is not None else None

    def find(self, call_id):
        db = self._connect()
        try:
            return self._row(db.execute('SELECT * FROM calls WHERE call_id=?', (call_id,)).fetchone())
        finally:
            db.close()

    def reserve(self, *, call_id, session_id, run, task, profile_id, model, day, now_ns,
                max_session, max_task, max_day, cost_limit, cost_warn_ratio, est_cost, batches=1):
        """Atomically check all limits and record a pending call.

        Returns (kind, row, warning): kind is 'new' or 'duplicate'. Refusals
        raise VisionRefusal and leave no new row. 0 means unlimited.
        """
        db = self._connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM calls WHERE call_id=?', (call_id,)).fetchone()
            if row is not None:
                db.rollback()
                return 'duplicate', self._row(row), None
            def count(sql, args):
                return int(db.execute(sql, args).fetchone()[0])
            if max_session and count('SELECT COALESCE(sum(max(tiles,1)),0) FROM calls WHERE session_id=?', (session_id,))+batches > max_session:
                raise VisionRefusal('quota_session', '本会话的视觉调用已达上限')
            if max_task and count('SELECT COALESCE(sum(max(tiles,1)),0) FROM calls WHERE run=? AND task=?', (run, task))+batches > max_task:
                raise VisionRefusal('quota_task', '本任务的视觉调用已达上限')
            if max_day and count('SELECT COALESCE(sum(max(tiles,1)),0) FROM calls WHERE day=?', (day,))+batches > max_day:
                raise VisionRefusal('quota_day', '今日视觉调用已达上限')
            spent = int(db.execute(
                'SELECT COALESCE(SUM(cost_micros),0) FROM calls WHERE day=?', (day,)).fetchone()[0])
            if cost_limit and spent + int(est_cost) > cost_limit:
                raise VisionRefusal('cost_limit', '视觉费用将达到硬上限，已拒绝本次调用')
            warning = None
            if cost_limit and (spent + int(est_cost)) >= int(cost_limit * cost_warn_ratio):
                warning = 'cost_warning'
            db.execute(
                'INSERT INTO calls(call_id,session_id,run,task,profile_id,model,at_ns,day,state,cost_micros) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (call_id, session_id, run, task, profile_id, model, now_ns, day,
                 'pending', int(est_cost)))
            db.execute('UPDATE calls SET tiles=? WHERE call_id=?',(batches,call_id))
            db.commit()
            return 'new', None, warning
        except BaseException:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            db.close()

    def finish(self, call_id, *, state='done', status='ok', error_code='',
               input_tokens=0, output_tokens=0, total_tokens=None, cost_micros=0,
               images=0, tiles=0, response=None):
        total = int(total_tokens) if total_tokens is not None else int(input_tokens) + int(output_tokens)
        payload = ''
        if response is not None:
            payload = json.dumps(response, ensure_ascii=False, separators=(',', ':'))
        db = self._connect()
        try:
            db.execute(
                'UPDATE calls SET state=?,status=?,error_code=?,input_tokens=?,output_tokens=?,'
                'total_tokens=?,cost_micros=CASE WHEN ? THEN cost_micros ELSE ? END,images=?,tiles=?,response=? WHERE call_id=?',
                (state, status, error_code, int(input_tokens), int(output_tokens), total,
                 int(state!='done' or not total), int(cost_micros), int(images), int(tiles), payload, call_id))
            db.commit()
        finally:
            db.close()

    def list_calls(self, session_id=None, limit=50):
        """Redacted call metadata for diagnostics: never includes response text."""
        limit = max(1, min(500, int(limit)))
        db = self._connect()
        try:
            sql = ('SELECT call_id,session_id,run,task,profile_id,model,at_ns,day,state,status,'
                   'error_code,input_tokens,output_tokens,total_tokens,cost_micros,images,tiles '
                   'FROM calls')
            args = []
            if session_id:
                sql += ' WHERE session_id=?'
                args.append(session_id)
            sql += ' ORDER BY at_ns DESC LIMIT ?'
            args.append(limit)
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def stats(self, session_id=None):
        db = self._connect()
        try:
            where, args = ('', ())
            if session_id:
                where, args = (' WHERE session_id=?', (session_id,))
            row = db.execute(
                'SELECT COUNT(*) AS calls, COALESCE(SUM(CASE WHEN state=\'done\' THEN 1 ELSE 0 END),0) AS done,'
                ' COALESCE(SUM(input_tokens),0) AS input_tokens, COALESCE(SUM(output_tokens),0) AS output_tokens,'
                ' COALESCE(SUM(total_tokens),0) AS total_tokens, COALESCE(SUM(cost_micros),0) AS cost_micros'
                ' FROM calls' + where, args).fetchone()
            out = dict(row)
            out['by_state'] = {r['state']: r['n'] for r in db.execute(
                'SELECT state,COUNT(*) AS n FROM calls' + where + ' GROUP BY state', args)}
            return out
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 视觉服务
# ---------------------------------------------------------------------------
class VisionService:
    _sem_lock=threading.Lock()
    _semaphores={}
    def __init__(self, root, *, config_dir=DEFAULT_CONFIG_DIR, store=None,
                 is_session_active=None, is_authorized=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config_dir = Path(config_dir)
        self.attachments = attachments.AttachmentStore(self.root / 'attachments')
        self.calls = VisionLedger(self.root / 'vision.sqlite3')
        self.store = store
        self._is_session_active = is_session_active
        # Optional policy hooks supplied by the integrator (T10):
        #   is_session_active(ctx) -> bool
        #   is_authorized(ctx, attachment_ids) -> bool   (revocation is immediate)
        self._is_authorized = is_authorized


    # ---- config / context helpers ---------------------------------------------
    def config(self):
        return vision_config.read_config(self.config_dir)

    def _load_allowlist(self):
        return vision_config.load_allowlist(self.config_dir)

    def _config_view(self):
        try:
            return vision_config.read_config(self.config_dir)
        except vision_config.VisionConfigError as exc:
            raise VisionError('vision_config_invalid', str(exc)) from None

    @staticmethod
    def _check_ctx(ctx):
        if not isinstance(ctx, SessionContext):
            raise VisionError('invalid_request', '会话上下文无效')
        if not isinstance(ctx.session_id, str) or not SESSION_RE.fullmatch(ctx.session_id) \
                or ctx.session_id in ('.', '..'):
            raise VisionError('invalid_session', '会话标识无效')

    def _context_active(self, ctx):
        if self._is_session_active is not None:
            try:
                return bool(self._is_session_active(ctx))
            except Exception:
                return False
        if self.store is not None:
            try:
                row = self.store.ledger.session(ctx.session_id)
            except Exception:
                return False
            if not row:
                return False
            try:
                return row['state'] == 'running'
            except Exception:
                return False
        return True

    def _authorized(self, ctx, atts):
        if self._is_authorized is None:
            return True
        try:
            return bool(self._is_authorized(ctx, [a.attachment_id for a in atts]))
        except Exception:
            return False

    def stats(self, session_id=None):
        return self.calls.stats(session_id)

    def diagnostics(self, session_id=None):
        """Secret-free status for the host web/console: config, key presence, quota and calls."""
        try:
            view = self._config_view()
            cfg = {'exists': view['exists'], 'version': view['version'],
                   'enabled': view['values']['enabled'],
                   'default_profile': view['values']['default_profile'],
                   'key_ready': dict(view['key_ready']),
                   'profiles_ready': list(view['profiles_ready']),
                   'profiles': [{'id': p['id'], 'name': p['name'], 'protocol': p['protocol'],
                                 'api_base_url': p['api_base_url'], 'model': p['model'],
                                 'max_images': p['max_images'],
                                 'allow_multi_image': p['allow_multi_image'],
                                 'timeout_seconds': p['timeout_seconds'],
                                 'concurrency': p['concurrency'],
                                 'max_calls_per_session': p['max_calls_per_session'],
                                 'max_calls_per_task': p['max_calls_per_task'],
                                 'max_calls_per_day': p['max_calls_per_day'],
                                 'cost_limit_micros': p['cost_limit_micros']}
                                for p in view['values']['profiles']]}
        except (vision_config.VisionConfigError, VisionError) as exc:
            cfg = {'error': str(exc), 'exists': False}
        return {'config': cfg,
                'ledger': self.calls.stats(session_id),
                'recent_calls': self.calls.list_calls(session_id=session_id, limit=20),
                'attachments': ([a.public() for a in self.attachments.list(session_id)]
                                if session_id else [])}

    def _profile(self, view):
        if not view['values'].get('enabled'):
            raise VisionRefusal('vision_disabled', '视觉识图未启用')
        pid = view['values'].get('default_profile') or ''
        for p in view['values'].get('profiles', []):
            if p['id'] == pid:
                if not view.get('key_ready', {}).get(pid):
                    raise VisionRefusal('vision_key_missing', '视觉密钥尚未就绪')
                return p
        raise VisionRefusal('vision_config_invalid', '默认视觉档案不存在')

    def _semaphore(self, profile):
        key = (profile['id'], profile['concurrency'])
        with self._sem_lock:
            sem = self._semaphores.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(profile['concurrency'])
                self._semaphores[key] = sem
            return sem

    # ---- read-only / attachment operations -----------------------------------
    def list_images(self, ctx):
        self._check_ctx(ctx)
        rows = self.attachments.list(ctx.session_id)
        return {'session_id': ctx.session_id, 'count': len(rows),
                'images': [a.public() for a in rows]}

    def register_image(self, ctx, path):
        self._check_ctx(ctx)
        if isinstance(path,str) and path.startswith('/images/'):
            path=path[8:]
        if not isinstance(path, str) or not path:
            raise VisionError('invalid_request', '需要图片路径')
        try:
            gateway.check_text(path)
        except gateway.Blocked:
            raise VisionRefusal('attachment_name_blocked', '图片路径包含敏感内容，已拒绝') from None
        view = self._config_view()
        profiles = view['values'].get('profiles') or []
        default = next((p for p in profiles if p['id'] == view['values'].get('default_profile')), None)
        limits = default or (profiles[0] if profiles else vision_config.PROFILE_DEFAULTS)
        try:
            att = self.attachments.add(
                ctx.session_id, path, roots=ctx.roots(),
                max_bytes=limits['image_max_bytes'], max_side=limits['image_max_side'],
                max_pixels=limits['image_max_pixels'], retention_seconds=limits['retention_seconds'])
        except AttachmentError as exc:
            raise VisionError(exc.code, exc.message) from None
        try:
            gateway.check_text(att.name)
        except gateway.Blocked:
            # Remove this just-written attachment metadata and file if its name is blocked.
            self._delete_attachment(ctx.session_id, att.attachment_id)
            raise VisionRefusal('attachment_name_blocked', '图片文件名包含敏感内容，已拒绝') from None
        return att.public()

    def _delete_attachment(self, session_id, attachment_id):
        folder = self.attachments.root / session_id
        for suffix in ('.json', '.jpg'):
            try:
                (folder / (attachment_id + suffix)).unlink()
            except OSError:
                pass

    def _get_attachment(self, session_id, attachment_id):
        try:
            return self.attachments.get(session_id, attachment_id)
        except AttachmentError as exc:
            raise VisionError(exc.code, exc.message) from None

    # ---- analyze ---------------------------------------------------------------
    @staticmethod
    def _clean_question(question):
        if not isinstance(question, str):
            raise VisionRefusal('invalid_request', '问题必须为字符串')
        q = question.strip()
        if not (1 <= len(q) <= MAX_QUESTION):
            raise VisionRefusal('invalid_request', '问题长度必须为 1–2000')
        try:
            gateway.check_text(q)
        except gateway.Blocked:
            raise VisionRefusal('content_blocked', '问题包含敏感内容，已拒绝') from None
        return q

    @staticmethod
    def _region_box(region, att):
        """Validate a region against the ORIGINAL pixel size; return processed pixel box."""
        if not isinstance(region, dict) or set(region) - {'x', 'y', 'w', 'h'}:
            raise VisionRefusal('invalid_region', '图片区域格式无效')
        for k in ('x', 'y', 'w', 'h'):
            if type(region.get(k)) is not int:
                raise VisionRefusal('invalid_region', '图片区域必须为整数像素')
        x, y, w, h = region['x'], region['y'], region['w'], region['h']
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > att.width or y + h > att.height:
            raise VisionRefusal('invalid_region', '图片区域超出图片范围')
        sx = att.processed_width / float(att.width)
        sy = att.processed_height / float(att.height)
        px0 = max(0, min(att.processed_width - 1, int(x * sx)))
        py0 = max(0, min(att.processed_height - 1, int(y * sy)))
        px1 = max(px0 + 1, min(att.processed_width, int((x + w) * sx)))
        py1 = max(py0 + 1, min(att.processed_height, int((y + h) * sy)))
        return (px0, py0, px1 - px0, py1 - py0)

    @staticmethod
    def _instructions(profile):
        if profile['result_language'] == 'en':
            return ('\n\nReturn only one JSON object, no Markdown fence. Format: '
                    '{"answer":"...","visible_text":[{"text":"exact visible text","bbox":[x0,y0,x1,y1],"confidence":"high"}],'
                    '"differences":["..."],"uncovered":["..."],"confidence":"high|medium|low"}. '
                    'bbox is a normalized [x0,y0,x1,y1] box (0 to 1) relative to the supplied image block. '
                    'Use an empty array when there is no visible text or no uncertainty.')
        return ('\n\n请只返回一个 JSON 对象，不要 Markdown 代码围栏。格式：'
                '{"answer":"...","visible_text":[{"text":"图中可见文字原文","bbox":[x0,y0,x1,y1],"confidence":"high"}],'
                '"differences":["..."],"uncovered":["..."],"confidence":"high|medium|low"}。'
                'bbox 为相对当前图片块的 0–1 归一化 [x0,y0,x1,y1]；没有可见文字时给空数组。')

    def _build_prompt(self, profile, question, index, total):
        base = profile['prompt_template'].replace('{question}', question)
        if profile['result_language'] == 'en':
            note = f'\n\nImage block {index + 1} of {total}.' if total > 1 else ''
        elif profile['result_language'] == 'auto':
            note = f'\n\n第 {index + 1}/{total} 块。' if total > 1 else ''
        else:
            note = f'\n\n这是第 {index + 1}/{total} 块图片。' if total > 1 else ''
        return base + note + self._instructions(profile)

    @staticmethod
    def _cost(profile, input_tokens, output_tokens, images):
        micros = (int(input_tokens) * int(profile['price_input_micros_per_mtok'])
                  + int(output_tokens) * int(profile['price_output_micros_per_mtok']))
        return micros // 1_000_000 + int(images) * int(profile['price_per_image_micros'])

    def _estimate(self, profile, prompt_chars, ntiles):
        est_in = prompt_chars // 4 + ntiles * IMAGE_TOKEN_ESTIMATE
        est_out = int(profile['max_tokens']) or DEFAULT_OUTPUT_ESTIMATE
        return self._cost(profile, est_in, est_out, ntiles)

    def analyze(self, ctx, attachment_ids, question, *, region=None, call_id=None):
        self._check_ctx(ctx)
        q = self._clean_question(question)
        if call_id is None:
            call_id = 'vc_' + secrets.token_hex(10)
        if not isinstance(call_id, str) or not CALL_ID_RE.fullmatch(call_id):
            raise VisionRefusal('invalid_request', '调用 ID 无效')
        if not isinstance(attachment_ids, list) or not attachment_ids:
            raise VisionRefusal('invalid_request', '至少需要一张已登记图片')
        seen = []
        for i in attachment_ids:
            if isinstance(i, str) and i not in seen:
                seen.append(i)
        if not seen or not all(isinstance(i, str) for i in attachment_ids):
            raise VisionRefusal('invalid_request', '图片附件 ID 无效')
        view = self._config_view()
        profile = self._profile(view)
        if len(seen) > int(profile['max_images']):
            raise VisionRefusal('too_many_images', '本次图片数量超过该档案上限')
        if len(seen) > 1 and not profile['allow_multi_image']:
            raise VisionRefusal('multi_image_disabled', '该档案未允许多图')
        if region is not None and len(seen) != 1:
            raise VisionRefusal('invalid_region', '指定区域时只能查看一张图片')
        atts = [self._get_attachment(ctx.session_id, i) for i in seen]
        if region is not None:
            self._region_box(region, atts[0])
        if not self._authorized(ctx, atts):
            raise VisionRefusal('vision_not_authorized', '当前会话或图片未获视觉外发授权')

        # Duplicate call IDs return the saved result without any new outbound.
        existing = self.calls.find(call_id)
        if existing is not None:
            return self._duplicate(existing, ctx.session_id)

        if not self._context_active(ctx):
            raise VisionRefusal('session_inactive', '会话已取消或结束，视觉识图已停用')

        # Prepare all image blocks locally before touching the ledger/network.
        blocks = []          # [{'attachment_id', 'tile', 'total', 'jpeg', 'width', 'height'}]
        scope = 'whole'
        for att in atts:
            try:
                jpeg = self.attachments.read_jpeg(att)
            except AttachmentError as exc:
                raise VisionError(exc.code, exc.message) from None
            if region is not None:
                box = self._region_box(region, att)
                try:
                    jpeg, _ = attachments.crop_region(jpeg, box)
                except AttachmentError as exc:
                    raise VisionRefusal(exc.code, exc.message) from None
                scope = 'region'
            if profile['image_scaling']:
                try:
                    tiles = attachments.split_tiles(
                        jpeg, tile_height=profile['image_tile_height'],
                        max_tiles=profile['image_max_tiles'])
                except AttachmentError as exc:
                    raise VisionError(exc.code, exc.message) from None
            else:
                try:
                    w, h = attachments.image_size(jpeg)
                except AttachmentError as exc:
                    raise VisionError(exc.code, exc.message) from None
                tiles = [{'index': 0, 'total': 1, 'box': [0, 0, w, h], 'jpeg': jpeg}]
            for t in tiles:
                try:
                    w, h = attachments.image_size(t['jpeg'])
                except AttachmentError as exc:
                    raise VisionError(exc.code, exc.message) from None
                blocks.append({'attachment_id': att.attachment_id, 'tile': t['index'],
                               'total': t['total'], 'jpeg': t['jpeg'], 'width': w, 'height': h})

        block_count=len(blocks)
        if len(atts)>1 and len(atts)==len(blocks):
            blocks=[dict(blocks[0],group=blocks,attachment_id='group')]
            q+='\nCompare these images in order: '+', '.join(seen)
        prompts = [self._build_prompt(profile, q, i, len(blocks)) for i in range(len(blocks))]
        est = self._estimate(profile, sum(len(p) for p in prompts), block_count)
        if profile['cost_limit_micros'] > 0 and not any(
                profile[k] for k in ('price_input_micros_per_mtok',
                                     'price_output_micros_per_mtok', 'price_per_image_micros')):
            raise VisionRefusal('cost_unknown', '已设置费用硬上限，但当前档案没有价格，无法估价，拒绝外发')

        try:
            secret = vision_config.secret_for(self.config_dir, profile)
        except vision_config.VisionConfigError as exc:
            raise VisionRefusal('vision_key_missing', str(exc)) from None

        now_ns = time.time_ns()
        kind, row, warning = self.calls.reserve(
            call_id=call_id, session_id=ctx.session_id, run=ctx.run, task=ctx.task,
            profile_id=profile['id'], model=profile['model'], day=_day(now_ns), now_ns=now_ns,
            max_session=profile['max_calls_per_session'], max_task=profile['max_calls_per_task'],
            max_day=profile['max_calls_per_day'], cost_limit=profile['cost_limit_micros'],
            cost_warn_ratio=profile['cost_warn_ratio'], est_cost=est,batches=len(blocks))
        if kind == 'duplicate':
            return self._duplicate(row, ctx.session_id)

        sem = self._semaphore(profile)
        acquired = False
        usage = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0}
        try:
            acquired = sem.acquire(timeout=min(30, max(1, profile['timeout_seconds'])))
            if not acquired:
                raise VisionRefusal('vision_busy', '该视觉档案并发已满，请稍后重试')
            replies = []
            for i, block in enumerate(blocks):
                if not self._context_active(ctx) or not self._authorized(ctx,atts) or self.config()['version']!=view['version']:
                    raise VisionRefusal('vision_not_authorized','已停止或授权发生变化')
                content, u = self._ask(profile, prompts[i], block, secret)
                replies.append((block, content))
                for k in ('input_tokens', 'output_tokens', 'total_tokens'):
                    usage[k] += int(u.get(k) or 0)
        except VisionError as exc:
            self.calls.finish(call_id, state='error', status='error', error_code=exc.code,
                              input_tokens=usage['input_tokens'], output_tokens=usage['output_tokens'],
                              total_tokens=usage['total_tokens'], cost_micros=0,
                              images=len(atts), tiles=len(blocks))
            raise
        except Exception:
            self.calls.finish(call_id, state='error', status='error', error_code='vision_internal',
                              images=len(atts), tiles=len(blocks))
            raise VisionError('vision_internal', '视觉工具内部错误') from None
        finally:
            if acquired:
                sem.release()

        try:
            result = self._aggregate(profile, atts, blocks, replies, usage, call_id, scope)
        except VisionError as exc:
            self.calls.finish(call_id, state='error', status='error', error_code=exc.code,
                              input_tokens=usage['input_tokens'], output_tokens=usage['output_tokens'],
                              total_tokens=usage['total_tokens'], images=len(atts), tiles=len(blocks))
            raise
        cost = self._cost(profile, usage['input_tokens'], usage['output_tokens'], block_count)
        priced=any(profile[k] for k in ('price_input_micros_per_mtok','price_output_micros_per_mtok','price_per_image_micros'))
        result['coverage']['blocks']=block_count
        result['coverage']['requests']=len(blocks)
        result['cost_micros'] = cost if priced and usage['total_tokens'] else None
        result['usage_verified']=bool(usage['total_tokens'])
        result['question']=q
        result['region']=region
        result['currency'] = profile['currency']
        if warning:
            result['cost_warning'] = warning
        self.calls.finish(call_id, state='done', status='ok', input_tokens=usage['input_tokens'],
                          output_tokens=usage['output_tokens'], total_tokens=usage['total_tokens'],
                          cost_micros=cost, images=len(atts), tiles=len(blocks), response=result)
        return result

    def _duplicate(self, row, session_id):
        if row.get('session_id') != session_id:
            raise VisionRefusal('invalid_request', '调用 ID 已被其他会话使用')
        if row.get('state') == 'done' and row.get('response'):
            try:
                out = json.loads(row['response'])
            except ValueError:
                out = {}
            out['duplicate'] = True
            return out
        if row.get('state') == 'error':
            raise VisionError(row.get('error_code') or 'vision_error', '该调用之前已失败；如需重试请更换调用 ID')
        raise VisionRefusal('vision_in_progress', '相同调用仍在进行中')

    # ---- aggregation ----------------------------------------------------------
    def _aggregate(self, profile, atts, blocks, replies, usage, call_id, scope):
        limit = int(profile['result_max_chars'])
        answers, visible, differences, uncovered = [], [], [], []
        confidences = []
        for block, content in replies:
            parsed = parse_vision_reply(content, max_chars=limit)
            if parsed['answer']:
                answers.append(parsed['answer'])
            confidences.append(parsed['confidence'])
            for item in parsed['visible_text']:
                item = dict(item)
                item['attachment_id'] = block['attachment_id']
                item['tile'] = block['tile']
                visible.append(item)
            differences.extend(parsed['differences'])
            uncovered.extend(parsed['uncovered'])
        answer = '\n'.join(a for a in answers if a)[:limit]
        # All model-produced text is untrusted and gets scanned before return.
        try:
            gateway.check_text(answer)
            for item in visible:
                gateway.check_text(item.get('text', ''))
            for value in differences + uncovered:
                gateway.check_text(value)
            gateway.check_text(profile['name'])
        except gateway.Blocked:
            raise VisionError('vision_output_blocked', '视觉结果包含敏感内容，已拦截') from None
        confidence = _combine_confidence(confidences)
        seen_text = set()
        dedup_visible = []
        for item in visible:
            key = (item.get('text', ''), item.get('tile'), item.get('attachment_id'))
            if key in seen_text:
                continue
            seen_text.add(key)
            dedup_visible.append(item)
        return {
            'ok': True, 'call_id': call_id,
            'attachments': [{'attachment_id': a.attachment_id, 'name': a.name,
                             'width': a.width, 'height': a.height} for a in atts],
            'answer': answer,
            'visible_text': dedup_visible,
            'differences': _dedupe_strings(differences),
            'uncovered': _dedupe_strings(uncovered),
            'confidence': confidence,
            'confidence_note': ('置信度为模型自述，仅供参考；bbox 为相对所在图片块的 0–1 归一化坐标'
                                if confidence != 'unknown' else '模型未返回可验证的置信度，请勿当作确定结论'),
            'coverage': {'scope': scope, 'blocks': len(blocks),
                         'attachments': len(atts)},
            'usage': dict(usage),
            'profile': profile['id'], 'model': profile['model'],
        }

    # ---- provider HTTP ---------------------------------------------------------
    @staticmethod
    def _response_usage(obj):
        usage = obj.get('usage') if isinstance(obj, dict) else None
        if not isinstance(usage, dict):
            usage = {}
        def num(*names):
            for name in names:
                v = usage.get(name)
                if type(v) is int and v >= 0:
                    return v
            return 0
        inp = num('prompt_tokens', 'input_tokens')
        out = num('completion_tokens', 'output_tokens')
        total = num('total_tokens') or (inp + out)
        return {'input_tokens': inp, 'output_tokens': out, 'total_tokens': total}

    def _request_json(self, profile, payload, secret):
        url = vision_config.chat_url(profile)
        parts = urlsplit(url)
        host = parts.hostname or ''
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        path = (parts.path or '/') + (('?' + parts.query) if parts.query else '')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
                   'User-Agent': 'codex-relay-vision/1'}
        if secret:
            headers['Authorization'] = 'Bearer ' + secret
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        timeout = int(profile['timeout_seconds'])
        conn = None
        try:
            if parts.scheme == 'https':
                allow = vision_config.is_allowlisted(
                    profile['protocol'], profile['api_base_url'], self._load_allowlist())
                if allow:
                    conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                                       context=ssl.create_default_context())
                else:
                    try:
                        addrs = endpoint.resolve_public(host, port)
                    except (ValueError, OSError):
                        raise VisionError('vision_unreachable', '视觉服务地址解析失败或不可达') from None
                    conn = endpoint.PinnedHTTPSConnection(host, port, addrs, timeout=timeout)
            elif parts.scheme == 'http':
                if profile.get('allow_http') is not True and not vision_config.is_allowlisted(
                        profile['protocol'], profile['api_base_url'], self._load_allowlist()):
                    raise VisionRefusal('vision_http_not_confirmed', '该视觉档案尚未确认使用 HTTP')
                try:
                    conn = vision_http.VisionHTTPConnection(url, timeout)
                except ValueError:
                    raise VisionRefusal('vision_destination_invalid', '视觉地址解析失败或不在允许的网络范围内') from None
            else:
                raise VisionRefusal('vision_destination_invalid', '视觉服务协议无效')
            conn.request('POST', path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            status = resp.status
        except VisionError:
            raise
        except (socket.timeout, TimeoutError):
            raise VisionError('vision_timeout', '视觉服务超时') from None
        except (OSError, http.client.HTTPException):
            raise VisionError('vision_unreachable', '视觉服务不可达') from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if len(data) > MAX_RESPONSE_BYTES:
            raise VisionError('vision_response_too_large', '视觉服务返回过大')
        if status != 200:
            code = 'vision_http_error'
            if status in (401, 403):
                code = 'vision_unauthorized'
            elif status == 429:
                code = 'vision_rate_limited'
            elif status >= 500:
                code = 'vision_upstream'
            raise VisionError(code, f'视觉服务返回 HTTP {status}')
        try:
            obj = json.loads(data.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise VisionError('vision_invalid_response', '视觉服务返回的不是有效 JSON') from None
        return obj

    def _ask(self, profile, prompt, block, secret):
        """One block, one provider call, without implicit retry."""
        if profile['protocol'] == 'openai':
            content = [{'type': 'text', 'text': prompt}]
            for image in block.get('group',[block]):
                content.append({'type': 'image_url', 'image_url': {
                    'url': 'data:image/jpeg;base64,' + base64.b64encode(image['jpeg']).decode('ascii'),
                    'detail': profile['detail']}})
            payload = {'model': profile['model'], 'messages': [
                {'role': 'system', 'content': '你是可靠的图片阅读助手。只依据图片中实际可见的内容回答，不猜测。'},
                {'role': 'user', 'content': content}], 'stream': False}
            if profile['max_tokens']:
                payload['max_tokens'] = profile['max_tokens']
        else:
            payload = {'model': profile['model'], 'messages': [
                {'role': 'system', 'content': '你是可靠的图片阅读助手。只依据图片中实际可见的内容回答，不猜测。'},
                {'role': 'user', 'content': prompt,
                 'images': [base64.b64encode(image['jpeg']).decode('ascii') for image in block.get('group',[block])]}],
                'stream': False}
            opts = {'temperature': 0}
            if profile['max_tokens']:
                opts['num_predict'] = profile['max_tokens']
            payload['options'] = opts

        obj = self._request_json(profile, payload, secret)
        if profile['protocol'] == 'openai':
            return self._parse_openai(obj)
        return self._parse_ollama(obj)

    @staticmethod
    def _parse_openai(obj):
        if not isinstance(obj, dict):
            raise VisionError('vision_invalid_response', '视觉服务返回格式无效')
        if obj.get('error'):
            raise VisionError('vision_upstream', '视觉服务返回错误')
        choices = obj.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise VisionError('vision_invalid_response', '视觉服务没有返回内容')
        if choices[0].get('finish_reason') not in (None,'stop'):
            raise VisionError('vision_incomplete','视觉模型未完整返回')
        message = choices[0].get('message') or {}
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            text = ''.join(p.get('text', '') for p in content
                           if isinstance(p, dict) and isinstance(p.get('text'), str))
        elif isinstance(content, str):
            text = content
        else:
            text = ''
        if not text.strip():
            raise VisionError('vision_empty_response', '视觉服务返回了空内容')
        return text, VisionService._response_usage(obj)

    @staticmethod
    def _parse_ollama(obj):
        if not isinstance(obj, dict):
            raise VisionError('vision_invalid_response', '视觉服务返回格式无效')
        if obj.get('error'):
            raise VisionError('vision_upstream', '视觉服务返回错误')
        if obj.get('done') is False or obj.get('done_reason') not in (None,'stop'):
            raise VisionError('vision_incomplete','视觉模型未完整返回')
        message = obj.get('message') or {}
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise VisionError('vision_empty_response', '视觉服务返回了空内容')
        u = {'input_tokens': int(obj.get('prompt_eval_count') or 0),
             'output_tokens': int(obj.get('eval_count') or 0)}
        u['total_tokens'] = u['input_tokens'] + u['output_tokens']
        return content, u


# ---------------------------------------------------------------------------
# 模型回复解析
# ---------------------------------------------------------------------------
def _combine_confidence(items):
    order = {'unknown': 0, 'low': 1, 'medium': 2, 'high': 3}
    vals = [i if i in order else 'unknown' for i in items]
    if not vals or any(v == 'unknown' for v in vals):
        return 'unknown'
    return min(vals, key=lambda v: order[v])


def _dedupe_strings(items, limit=20):
    out, seen = [], set()
    for x in items:
        if isinstance(x, str) and x and x not in seen:
            seen.add(x)
            out.append(x[:500])
            if len(out) >= limit:
                break
    return out


def _norm_bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    nums = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if not (0 <= float(v) <= 1):
            return None
        nums.append(round(float(v), 4))
    if nums[0] >= nums[2] or nums[1] >= nums[3]:
        return None
    return nums


def parse_vision_reply(text, max_chars=4000):
    """Best-effort parse of the structured answer; plain text is a fallback."""
    if not isinstance(text, str):
        text = ''
    raw = text.strip()
    candidate = raw
    if candidate.startswith('```'):
        lines = candidate.splitlines()
        if len(lines) >= 2 and lines[0].startswith('```'):
            lines = lines[1:]
            if lines and lines[-1].strip().startswith('```'):
                lines = lines[:-1]
            candidate = '\n'.join(lines).strip()
    obj = None
    if candidate.startswith('{') or '{' in candidate:
        start = candidate.find('{')
        end = candidate.rfind('}')
        if start < 0 or end <= start:
            candidate = '{}'
        try:
            obj = json.loads(candidate[start:end + 1])
        except ValueError:
            obj = None
    if not isinstance(obj, dict):
        return {'structured': False, 'answer': raw[:max_chars], 'visible_text': [],
                'differences': [], 'uncovered': [], 'confidence': 'unknown'}
    ans = obj.get('answer', '')
    if not isinstance(ans, str):
        ans = str(ans) if ans is not None else ''
    blocks = []
    vis = obj.get('visible_text')
    if isinstance(vis, list):
        for item in vis[:50]:
            if isinstance(item, str):
                text_item = item[:1000]
                bbox = None
                conf = 'unknown'
            elif isinstance(item, dict):
                text_item = item.get('text', '')
                if not isinstance(text_item, str):
                    continue
                text_item = text_item[:1000]
                bbox = _norm_bbox(item.get('bbox'))
                conf = item.get('confidence', 'unknown')
                if conf not in ('high', 'medium', 'low'):
                    conf = 'unknown'
            else:
                continue
            if text_item.strip():
                blocks.append({'text': text_item, 'bbox': bbox, 'confidence': conf})
    answers = ans[:max_chars]
    diffs = [x[:500] for x in (obj.get('differences') or []) if isinstance(x, str)][:20]
    unc = [x[:500] for x in (obj.get('uncovered') or []) if isinstance(x, str)][:20]
    conf = obj.get('confidence')
    if conf not in ('high', 'medium', 'low'):
        conf = 'unknown'
    return {'structured': True, 'answer': answers, 'visible_text': blocks,
            'differences': diffs, 'uncovered': unc, 'confidence': conf}


# ---------------------------------------------------------------------------
# 会话 Unix socket
# ---------------------------------------------------------------------------
def _dispatch_socket_request(service, ctx, request):
    try:
        if not isinstance(request, dict):
            raise VisionError('invalid_request', '请求格式无效')
        op = request.get('op')
        args = request.get('args') or {}
        if not isinstance(args, dict):
            raise VisionError('invalid_request', '请求参数无效')
        if op == 'list_images':
            result = service.list_images(ctx)
        elif op == 'register_image':
            result = service.register_image(ctx, args.get('path'))
        elif op == 'analyze':
            ident=args.get('call_id')
            if isinstance(ident,str) and ident.startswith('rpc_'):
                ident='vc_'+hashlib.sha256((ctx.session_id+ident).encode()).hexdigest()[:40]
            result = service.analyze(ctx, args.get('attachment_ids'), args.get('question'),
                                     region=args.get('region'), call_id=ident)
        else:
            raise VisionError('invalid_request', '未知的视觉操作')
        return {'ok': True, 'result': result}
    except VisionError as exc:
        return {'ok': False, 'error': {'code': exc.code, 'message': exc.message}}
    except Exception:
        return {'ok': False, 'error': {'code': 'vision_internal', 'message': '视觉工具内部错误'}}


class _VisionServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class _VisionHandler(socketserver.StreamRequestHandler):
    def handle(self):
        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            self._send({'ok': False, 'error': {'code': 'invalid_request', 'message': '请求过大'}})
            return
        try:
            request = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            self._send({'ok': False, 'error': {'code': 'invalid_request', 'message': '请求不是有效 JSON'}})
            return
        reply = _dispatch_socket_request(self.server.service, self.server.ctx, request)
        self._send(reply)

    def _send(self, reply):
        try:
            self.wfile.write(json.dumps(reply, ensure_ascii=False).encode('utf-8') + b'\n')
            self.wfile.flush()
        except OSError:
            pass


def _prepare_socket_path(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o711)
    try:
        os.chmod(path.parent, 0o711)
    except OSError:
        pass
    if os.path.lexists(path):
        st = os.lstat(path)
        if stat.S_ISSOCK(st.st_mode):
            os.unlink(path)
        else:
            raise RuntimeError('视觉 socket 路径已存在且不是 socket')
    return path


@contextlib.contextmanager
def serve_socket(path, service, ctx):
    """Serve newline-JSON over a session Unix socket for the container MCP proxy."""
    path = _prepare_socket_path(path)
    server = _VisionServer(str(path), _VisionHandler)
    server.service = service
    server.ctx = ctx
    try:
        os.chmod(path, 0o600)
        if os.geteuid() == 0:
            try:
                os.chown(path, 65532, 65532)
            except OSError:
                pass
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={'poll_interval': 0.1}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
    finally:
        try:
            if os.path.lexists(path):
                os.unlink(path)
        except OSError:
            pass


def socket_request(path, request, timeout=30):
    """Tiny client helper (tests, host diagnostics)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(json.dumps(request, ensure_ascii=False).encode('utf-8') + b'\n')
        buf = b''
        while not buf.endswith(b'\n'):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_RESPONSE_BYTES:
                break
    return json.loads(buf.decode('utf-8'))
