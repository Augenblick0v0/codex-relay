"""视觉识图的图片附件层：只在本机处理，不联网。

宿主侧（有 Pillow 时）在这里做格式识别、EXIF 方向纠正、缩到像素/边长
上限、透明底铺白、去元数据（重编码为 JPEG）、长图分块与区域裁切。
容器内只通过 MCP 工具拿附件 ID，不直接读这些文件。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

try:  # 宿主可用 PIL；容器内只用标准库，不导入本模块的图片路径。
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - exercised only in container stdlib environment
    Image = None
    ImageOps = None

FORMATS = ('PNG', 'JPEG', 'WEBP')
MAX_ORIGINAL_FACTOR = 4          # 原图像素最多为处理上限的 4 倍
HARD_MAX_SIDE = 16384
SESSION_RE = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')


class AttachmentError(Exception):
    """短代码 + 中文消息；不携带图片内容或绝对路径。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class AttachmentStore:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    # ---- path / session helpers -------------------------------------------------
    @staticmethod
    def _session_dir(session_id):
        if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
            raise AttachmentError('invalid_session', '会话标识无效')
        if session_id in ('.', '..'):
            raise AttachmentError('invalid_session', '会话标识无效')
        return session_id

    @staticmethod
    def _within(real_path, roots):
        for root in roots:
            try:
                root_real = os.path.realpath(str(root))
            except OSError:
                continue
            if os.path.commonpath([real_path, root_real]) == root_real:
                return True
        return False

    @staticmethod
    def resolve_authorized(path, roots):
        """Resolve a path supplied by the model and enforce workstation roots."""
        if not isinstance(path, str) or not (1 <= len(path) <= 4096) or '\x00' in path:
            raise AttachmentError('image_path_invalid', '图片路径无效')
        if '\n' in path or '\r' in path:
            raise AttachmentError('image_path_invalid', '图片路径无效')
        candidate = Path(path)
        if not candidate.is_absolute():
            if not roots:
                raise AttachmentError('image_path_invalid', '图片路径无效')
            candidate = Path(roots[0]) / candidate
        try:
            literal = os.lstat(candidate)
        except OSError:
            raise AttachmentError('image_not_found', '图片文件不存在') from None
        import stat as _stat
        if _stat.S_ISLNK(literal.st_mode):
            raise AttachmentError('image_path_invalid', '图片路径不能是符号链接')
        try:
            real = os.path.realpath(candidate, strict=True)
        except OSError:
            raise AttachmentError('image_not_found', '图片文件不存在') from None
        if not AttachmentStore._within(real, roots):
            raise AttachmentError('image_path_invalid', '图片必须位于已授权的会话工作区')
        try:
            st = os.stat(real)
        except OSError:
            raise AttachmentError('image_not_found', '图片文件不存在') from None
        if not _stat.S_ISREG(st.st_mode):
            raise AttachmentError('image_path_invalid', '图片必须是普通文件')
        return Path(real), st

    # ---- decode / normalize ----------------------------------------------------
    @staticmethod
    def _jpeg_bytes(img, max_bytes):
        quality = 90
        current = img
        for _ in range(8):
            buf = io.BytesIO()
            current.save(buf, 'JPEG', quality=quality, optimize=True, subsampling=0)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data, current.size
            if quality > 55:
                quality -= 10
            else:
                w, h = current.size
                nw, nh = max(1, int(w * 0.85)), max(1, int(h * 0.85))
                if nw == w and nh == h:
                    break
                current = current.resize((nw, nh), Image.Resampling.LANCZOS)
        raise AttachmentError('image_too_large', '图片处理后仍超过字节上限')

    @classmethod
    def prepare(cls, data, *, max_bytes, max_side, max_pixels):
        """Return normalized JPEG bytes and metadata; raises AttachmentError."""
        if Image is None:
            raise AttachmentError('image_support_unavailable', '宿主未安装图片处理组件 Pillow')
        if not data:
            raise AttachmentError('image_invalid', '图片内容为空')
        try:
            with Image.open(io.BytesIO(data)) as probe:
                fmt = (probe.format or '').upper()
                if fmt not in FORMATS:
                    raise AttachmentError('image_format_unsupported', '只支持 PNG、JPEG 或 WebP 图片')
                n_frames = getattr(probe, 'n_frames', 1)
                if n_frames != 1:
                    raise AttachmentError('image_invalid', '不支持多帧图片')
                w, h = probe.size
                if w < 1 or h < 1:
                    raise AttachmentError('image_invalid', '图片尺寸无效')
                if w * h > max_pixels * MAX_ORIGINAL_FACTOR or max(w, h) > HARD_MAX_SIDE:
                    raise AttachmentError('image_too_large', '图片像素过大，无法安全处理')
                try:
                    probe.load()
                except Exception:
                    raise AttachmentError('image_invalid', '图片无法解码') from None
                try:
                    img = ImageOps.exif_transpose(probe)
                except Exception:
                    img = probe.copy()
                if img is not probe:
                    img.load()
                if img.mode in ('RGBA', 'LA', 'P'):
                    rgba = img.convert('RGBA')
                    bg = Image.new('RGB', rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.getchannel('A'))
                    img = bg
                elif img.mode != 'RGB':
                    img = img.convert('RGB')
                pixel_sha = hashlib.sha256(img.tobytes()).hexdigest()
                ow, oh = img.size
                scale = min(1.0, max_side / float(ow), max_side / float(oh))
                if ow * oh * scale * scale > max_pixels:
                    scale = (max_pixels / float(ow * oh)) ** 0.5
                if scale < 1.0:
                    nw, nh = max(1, int(ow * scale)), max(1, int(oh * scale))
                    img = img.resize((nw, nh), Image.Resampling.LANCZOS)
                jpeg, final_size = cls._jpeg_bytes(img, max_bytes)
                return {
                    'jpeg': jpeg, 'format': fmt, 'width': ow, 'height': oh,
                    'processed_width': final_size[0], 'processed_height': final_size[1],
                    'original_size': len(data), 'pixel_sha256': pixel_sha,
                }
        except AttachmentError:
            raise
        except Exception:
            raise AttachmentError('image_invalid', '图片无法解码') from None

    # ---- persistence ------------------------------------------------------------
    def add(self, session_id, path, *, roots, max_bytes, max_side, max_pixels,
            retention_seconds, now=None):
        session_id = self._session_dir(session_id)
        real, st = self.resolve_authorized(path, roots)
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode):
            raise AttachmentError('image_path_invalid', '图片必须是普通文件')
        if st.st_size > max_bytes:
            raise AttachmentError('image_too_large', '图片文件超过字节上限')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(real, flags | os.O_NONBLOCK)
        except OSError:
            raise AttachmentError('image_not_found', '图片文件不存在') from None
        try:
            try:
                fst = os.fstat(fd)
                if (not _stat.S_ISREG(fst.st_mode) or fst.st_nlink!=1 or
                        (fst.st_ino,fst.st_dev)!=(st.st_ino,st.st_dev) or
                        not self._within(os.path.realpath('/proc/self/fd/'+str(fd)),roots)):
                    raise AttachmentError('image_path_invalid', '图片在读取时发生变化')
                if fst.st_size > max_bytes:
                    raise AttachmentError('image_too_large', '图片文件超过字节上限')
                chunks = []
                remaining = max_bytes + 1
                while remaining > 0:
                    part = os.read(fd, min(65536, remaining))
                    if not part:
                        break
                    chunks.append(part)
                    remaining -= len(part)
                data = b''.join(chunks)
            finally:
                os.close(fd)
        except AttachmentError:
            raise
        except OSError:
            raise AttachmentError('image_not_found', '图片无法读取') from None
        if len(data) > max_bytes:
            raise AttachmentError('image_too_large', '图片文件超过字节上限')
        info = self.prepare(data, max_bytes=max_bytes, max_side=max_side, max_pixels=max_pixels)
        name = Path(str(path)).name or 'image'
        name = ''.join(ch for ch in name if ch >= ' ' and ch != '\x7f')[:120] or 'image'
        now = int(time.time() if now is None else now)
        att_id = 'img_' + secrets.token_hex(8)
        folder = self.root / session_id
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        jpg_name = att_id + '.jpg'
        (folder / jpg_name).write_bytes(info['jpeg'])
        try:
            os.chmod(folder / jpg_name, 0o600)
        except OSError:
            pass
        record = {
            'attachment_id': att_id, 'session_id': session_id, 'name': name,
            'format': info['format'], 'width': info['width'], 'height': info['height'],
            'processed_width': info['processed_width'], 'processed_height': info['processed_height'],
            'original_size': info['original_size'], 'file_size': len(info['jpeg']),
            'sha256': hashlib.sha256(data).hexdigest(), 'pixel_sha256': info['pixel_sha256'],
            'stored_name': jpg_name, 'created_at': now,
            'expires_at': now + int(retention_seconds),
        }
        (folder / (att_id + '.json')).write_text(
            json.dumps(record, ensure_ascii=False), encoding='utf-8')
        try:
            os.chmod(folder / (att_id + '.json'), 0o600)
        except OSError:
            pass
        return Attachment(**record)

    # ---- reads ------------------------------------------------------------------
    @staticmethod
    def _row_to_att(record):
        return Attachment(
            attachment_id=record['attachment_id'], session_id=record.get('session_id', ''),
            name=record.get('name', 'image'), format=record.get('format', ''),
            width=int(record.get('width', 0)), height=int(record.get('height', 0)),
            processed_width=int(record.get('processed_width', record.get('width', 0))),
            processed_height=int(record.get('processed_height', record.get('height', 0))),
            original_size=int(record.get('original_size', 0)),
            file_size=int(record.get('file_size', 0)),
            sha256=record.get('sha256', ''), pixel_sha256=record.get('pixel_sha256', ''),
            stored_name=record.get('stored_name', record['attachment_id'] + '.jpg'),
            created_at=int(record.get('created_at', 0)), expires_at=int(record.get('expires_at', 0)),
        )

    def list(self, session_id, now=None):
        session_id = self._session_dir(session_id)
        now = int(time.time() if now is None else now)
        folder = self.root / session_id
        if not folder.is_dir():
            return []
        found = []
        for path in folder.glob('img_*.json'):
            try:
                record = json.loads(path.read_text('utf-8'))
                att = self._row_to_att(record)
            except Exception:
                continue
            if att.session_id == session_id and att.expires_at > now:
                found.append(att)
        found.sort(key=lambda a: (a.created_at, a.attachment_id))
        return found

    def get(self, session_id, attachment_id, now=None):
        session_id = self._session_dir(session_id)
        if not isinstance(attachment_id, str) or not re.fullmatch(r'img_[0-9a-f]{16}', attachment_id):
            raise AttachmentError('attachment_not_found', '图片附件不存在')
        path = self.root / session_id / (attachment_id + '.json')
        try:
            record = json.loads(path.read_text('utf-8'))
            att = self._row_to_att(record)
        except Exception:
            raise AttachmentError('attachment_not_found', '图片附件不存在') from None
        now = int(time.time() if now is None else now)
        if att.expires_at <= now:
            raise AttachmentError('attachment_expired', '图片附件已过期，请重新登记')
        return att

    def read_jpeg(self, att):
        path = self.root / att.session_id / att.stored_name
        try:
            return path.read_bytes()
        except OSError:
            raise AttachmentError('attachment_not_found', '图片附件文件缺失') from None


@dataclass
class Attachment:
    attachment_id: str
    session_id: str
    name: str
    format: str
    width: int
    height: int
    processed_width: int
    processed_height: int
    original_size: int
    file_size: int
    sha256: str
    pixel_sha256: str
    stored_name: str
    created_at: int
    expires_at: int

    def public(self):
        return {
            'attachment_id': self.attachment_id, 'name': self.name, 'format': self.format,
            'width': self.width, 'height': self.height,
            'processed_width': self.processed_width, 'processed_height': self.processed_height,
            'bytes': self.original_size, 'created_at': self.created_at,
            'expires_at': self.expires_at,
        }


def split_tiles(jpeg_bytes, *, tile_height, max_tiles):
    """Split a tall image into at most max_tiles vertical bands (no overlap)."""
    if Image is None:
        raise AttachmentError('image_support_unavailable', '宿主未安装图片处理组件 Pillow')
    import math
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        w, h = img.size
        if max_tiles <= 1 or h <= tile_height:
            return [{'index': 0, 'total': 1, 'box': [0, 0, w, h], 'jpeg': jpeg_bytes}]
        count = min(max_tiles, int(math.ceil(h / float(tile_height))))
        step = int(math.ceil(h / float(count)))
        out = []
        for i in range(count):
            y0 = i * step
            if y0 >= h:
                break
            y1 = min(h, y0 + step)
            crop = img.crop((0, y0, w, y1))
            buf = io.BytesIO()
            crop.save(buf, 'JPEG', quality=90, subsampling=0)
            out.append({'index': i, 'total': count, 'box': [0, y0, w, y1 - y0],
                        'jpeg': buf.getvalue()})
        return out


def crop_region(jpeg_bytes, box):
    """Crop a processed-image pixel box (x, y, w, h); re-encode as JPEG."""
    if Image is None:
        raise AttachmentError('image_support_unavailable', '宿主未安装图片处理组件 Pillow')
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        x, y, w, h = box
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > img.size[0] or y + h > img.size[1]:
            raise AttachmentError('invalid_region', '图片区域超出图片范围')
        buf = io.BytesIO()
        img.crop((x, y, x + w, y + h)).save(buf, 'JPEG', quality=92, subsampling=0)
        return buf.getvalue(), (w, h)


def image_size(jpeg_bytes):
    """Return (width, height) of a prepared JPEG."""
    if Image is None:
        raise AttachmentError('image_support_unavailable', '宿主未安装图片处理组件 Pillow')
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return img.size
