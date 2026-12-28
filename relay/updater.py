"""Private host timer. No account, task content or model endpoint is used here."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
from . import release

CONF=Path('/etc/codex-relay')
ROOT=release.DEFAULT_ROOT.parent
DEPLOY=Path(__file__).resolve().parents[1]/'deploy'
COSIGN='/opt/codex-relay/tools/cosign'
OFFICIAL='https://api.github.com/repos/openai/codex/releases/latest'
NPM='https://registry.npmjs.org/@openai%2fcodex/latest'

def load(path):
    return json.loads(path.read_text()) if path.exists() else {}

def save(path,data):
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as f:
        json.dump(data,f,sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,path)

class OfficialRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        to=urlsplit(newurl)
        if to.scheme!='https' or to.netloc not in ('github.com','release-assets.githubusercontent.com',
                                                  'objects.githubusercontent.com'):
            raise release.VerificationError('redirect refused')
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def fetch(url,limit):
    with urllib.request.build_opener(OfficialRedirects()).open(url,timeout=120) as fp:
        data=fp.read(limit+1)
    if len(data)>limit:
        raise release.VerificationError('size limit')
    return data

def verify(candidate,archive,bundle,*,offline=False):
    release.validate_candidate(candidate)
    if candidate.attestation_url!=candidate.url+'.sigstore':
        raise release.VerificationError('missing official bundle')
    if archive.stat().st_size!=candidate.size or release.sha256_file(archive)!=candidate.sha256:
        raise release.VerificationError('digest mismatch')
    identity='https://github.com/openai/codex/.github/workflows/rust-release.yml@refs/tags/'+candidate.tag
    subprocess.run([COSIGN,'verify-blob',*(['--offline'] if offline else []),'--bundle',str(bundle),'--certificate-identity',identity,
                    '--certificate-oidc-issuer','https://token.actions.githubusercontent.com',str(archive)],
                    check=True,timeout=180,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)

def compatibility(package,version,image):
    # Only an explicitly enabled installation runs a candidate, in a clean
    # networkless container with neither the model bridge nor project mounts.
    cmd=['docker','run','--rm','--pull=never','--network=none','--read-only',
         '--cap-drop=ALL','--security-opt=no-new-privileges','--user=65532:65532',
         '--memory=1g','--pids-limit=128','--tmpfs=/tmp:rw,nosuid,nodev,size=128m',
         '--mount',f'type=bind,src={package},dst=/opt/codex,readonly',
         '--entrypoint=/bin/sh',image,'-ec',
         'mkdir -p /tmp/home/.codex /tmp/schema; /opt/codex/bin/codex --version; '
         '/opt/codex/bin/codex app-server generate-json-schema --out /tmp/schema; '
         'cat /tmp/schema/*.json']
    result=subprocess.run(cmd,check=True,timeout=90,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    first,_,schema=result.stdout.partition(b'\n')
    if first.strip()!=('codex-cli '+version).encode() or not all(
        x in schema for x in [b'thread/start',b'turn/start',b'turn/steer',b'item/completed',
                              b'turn/completed',b'mcpToolCall',b'fileChange',b'agentMessage']):
        raise release.VerificationError('schema mismatch')
    return dict(ok=True,version=version,checks=['layout','version','app-server schema'])

def apply(store,candidate,image):
    if not release._IMAGE_RE.fullmatch(image):
        raise ValueError('runtime')
    with tempfile.TemporaryDirectory(dir=store.root/'staging') as td:
        archive=Path(td)/candidate.asset
        bundle=Path(td)/'official.sigstore'
        if candidate.attestation_url!=candidate.url+'.sigstore':
            raise release.VerificationError('bundle')
        archive.write_bytes(fetch(candidate.url,candidate.size))
        bundle.write_bytes(fetch(candidate.attestation_url,1024*1024))
        verify(candidate,archive,bundle)
        # Verification is against these exact bytes. Re-extract on every attempt.
        name=candidate.version+'-'+candidate.sha256[:12]
        package=release._extract_archive(archive,Path(td)/'package')
        for path in [package,*package.rglob('*')]:
            path.chmod(0o555 if path.is_dir() or path.stat().st_mode&0o111 else 0o444)
        files=release._package_files(package)
        result=compatibility(package,candidate.version,image)
        dest=store.root/'packages'/name
        if dest.exists():
            if release._package_files(dest)!=files:
                raise release.VerificationError('existing package differs')
        else:
            os.replace(package,dest)
        artifact=store.root/'artifacts'/(candidate.sha256+'.tar.gz')
        os.replace(archive,artifact)
        os.replace(bundle,store.root/'artifacts'/(candidate.sha256+'.sigstore'))
        bridge=store.install_bridge(DEPLOY/'bridge.py')
        shim=store.install_bridge(DEPLOY/'vision_mcp.py')
        record=dict(version=candidate.version,tag=candidate.tag,asset=candidate.asset,
                    sha256=candidate.sha256,size=candidate.size,artifact=str(artifact.relative_to(store.root)),
                    package='packages/'+name,package_files=files,compatibility=result,
                    runtime_image=image,bridge_sha256=bridge,bridge='bridge/'+bridge+'.py',
                    vision_sha256=shim,config_version=release.CONFIG_VERSION,
                    verified_at=release._now(),source='official-sigstore')
        prepared=dict(prepared_id=name,release=record,verification=result)
        save(store.root/'prepared'/(name+'.json'),prepared)
        store.promote(prepared)

def tick(root=ROOT,conf=CONF):
    path=root/'update-status.json'
    status=load(path)
    from .webextras import read_updates
    document=read_updates(conf)
    cfg=document['settings']
    consumed=status.get('consumed',{})
    pending=next((a for a in document['actions'] if a['action_id'] not in consumed),{})
    action=pending.get('action')
    due=cfg.get('automatic') is True and time.time()-status.get('checked_at',0)>=3600*max(1,int(cfg.get('interval_hours',24)))
    if not action and not due:
        return
    store=release.ReleaseStore(root/'releases')
    if action:
        consumed[pending['action_id']]='running'
    status.update(error='',consumed=consumed)
    save(path,status)
    try:
        if action=='rollback':
            active=store.summary()['current']
            store.rollback()
            store.pause(active,'manual rollback')
        elif due or action=='check':
            status['checked_at']=int(time.time())
            candidate=release.select_candidate(json.loads(fetch(OFFICIAL,8*1024*1024)))
            if not candidate or json.loads(fetch(NPM,1024*1024))['version']!=candidate.version:
                raise ValueError('sources')
            if candidate.version!=status.get('latest'):
                status['signature_verified']=False
            status['latest']=candidate.version
            active=store.summary()['current']
            if cfg.get('auto_apply') is True and (not active or release.parse_version(candidate.version)>release.parse_version(active)):
                if candidate.version in store.summary()['paused']:
                    raise ValueError('paused')
                apply(store,candidate,(conf/'runtime-image').read_text().strip())
                status['signature_verified']=True
    except Exception as exc:
        status['error']=type(exc).__name__+' · 版本检查、签名或兼容性未通过，保留原版本'
    if action:
        consumed[pending['action_id']]='failed' if status['error'] else 'done'
    status['consumed']={a['action_id']:consumed[a['action_id']] for a in document['actions'] if a['action_id'] in consumed}
    status.update(store.summary(),usage=store.usage(),verified=True if store.summary()['current'] else None)
    save(path,status)

if __name__=='__main__':
    tick()
