"""Administrator-approved attachments. Only the scheduler may contact a provider."""
import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import time
from urllib.parse import urlsplit
from . import attachments, route, vision, vision_config
from .store import Store, CONF, DONE

def _profile(conf,version):
    view=vision_config.read_config(conf)
    if view['version']!=version or not view['values']['enabled']:
        raise ValueError('视觉配置未启用或版本已变化')
    profile=next(p for p in view['values']['profiles'] if p['id']==view['values']['default_profile'])
    if not view['key_ready'][profile['id']]:
        raise ValueError('视觉密钥未就绪')
    return profile

def upload(root,conf,data):
    db=Store(root)
    consent=data.get('consent')
    row=route.lookup(db,consent)
    task=data.get('task')
    if (not row or row['consent_id']!=consent or row['status']!='pending' or not row['vision']
            or task not in [t['name'] for t in row['tasks']]):
        raise ValueError('请选择待授权的视觉任务')
    profile=_profile(conf,row['vision_version'])
    try:
        raw=base64.b64decode(data['image'],validate=True)
        if len(raw)>min(profile['image_max_bytes'],6*1024**2):
            raise ValueError()
        image=attachments.AttachmentStore.prepare(raw,max_bytes=profile['image_max_bytes'],
            max_side=profile['image_max_side'],max_pixels=profile['image_max_pixels'])['jpeg']
    except (attachments.AttachmentError,ValueError,KeyError,TypeError):
        raise ValueError('图片无法解析或超出限制') from None
    digest=hashlib.sha256(image).hexdigest()
    directory=root/'media'/consent/task
    with db.tx() as sql:
        if sql.execute('SELECT status FROM route_consents WHERE consent_id=?',(consent,)).fetchone()[0]!='pending':
            raise ValueError('申请已变更')
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        if len(list(directory.glob('*.jpg')))>=8:
            raise ValueError('每项任务最多 8 张图片')
        dest=directory/(digest+'.jpg')
        dest.write_bytes(image)
        route._event(sql,consent,'image_registered','admin',dict(task=task,digest=digest))
    return dict(id=digest,bytes=len(image))

def images(root,consent,task):
    if not re.fullmatch(r'cns-[0-9a-f]{20}',consent) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,31}',task):
        raise ValueError('未知任务')
    files=sorted((root/'media'/consent/task).glob('*.jpg'))
    for p in files:
        if p.is_symlink() or hashlib.sha256(p.read_bytes()).hexdigest()!=p.stem:
            raise ValueError('附件已变化')
    return files

def inventory(root,row):
    return {t['name']: [p.stem for p in items] for t in row['tasks']
            if (items:=images(root,row['consent_id'],t['name']))}

def expire(db,conf):
    root=db.root/'media'
    if not root.exists():
        return
    view=vision_config.read_config(conf)['values']
    ttl=next((p['retention_seconds'] for p in view['profiles'] if p['id']==view['default_profile']),2700)
    for path in root.glob('cns-*/*/*.jpg'):
        row=route.lookup(db,path.parent.parent.name)
        if not row:
            continue
        job=db.get((row['used_run'],path.parent.name)) if row.get('used_run') else None
        finished=job and job['state'] in DONE
        if finished or row.get('revoked_at') or time.time()-path.stat().st_mtime>=ttl:
            with db.tx():
                path.unlink(missing_ok=True)

def synthetic(root,conf,data):
    db=Store(root)
    item=db.meta('synthetic') or {}
    if not data:
        return item
    profile=_profile(conf,data.get('version'))
    if (data.get('confirm') is not True or urlsplit(profile['api_base_url']).hostname.endswith('pirten.com')):
        raise ValueError('仅允许确认后测试独立的视觉服务')
    if item.get('state') in ('queued','sending') or time.time()-item.get('at',0)<30:
        raise ValueError('已有测试或操作过于频繁')
    return db.meta('synthetic',dict(state='queued',at=time.time(),version=data['version'],id=secrets.token_hex(10)))

def process(db,conf=CONF):
    item=db.meta('synthetic')
    if not item or item.get('state')!='queued':
        return
    item['state']='sending'
    db.meta('synthetic',item)
    try:
        from PIL import Image,ImageDraw
        if time.time()-item['at']>120:
            raise ValueError()
        _profile(conf,item['version'])
        svc=vision.VisionService(db.root/'vision-tests',config_dir=conf,
            is_authorized=lambda *_:bool(_profile(conf,item['version'])))
        with tempfile.TemporaryDirectory() as tmp:
            ctx=vision.SessionContext('test-'+item['id'],Path(tmp),'synthetic',item['id'])
            im=Image.new('RGB',(300,120),'white')
            ImageDraw.Draw(im).rectangle((35,20,115,100),fill='blue')
            im.save(Path(tmp)/'sample.png')
            aid=svc.register_image(ctx,'sample.png')['attachment_id']
            try:
                result=svc.analyze(ctx,[aid],'描述图形的颜色与位置。',call_id=item['id'])
                item.update(state='completed',usage=result['usage'],answer=result['answer'][:200])
            finally:
                svc._delete_attachment(ctx.session_id,aid)
    except Exception as exc:
        item.update(state='failed',error=exc.code if isinstance(exc,vision.VisionError) else 'test_unavailable')
    db.meta('synthetic',item)
