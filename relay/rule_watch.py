"""Read-only comparison of two fixed public documents, never a policy update."""
import re
import time
from . import endpoint, notices, public_rules
from .account_sync import _get, _put
from .rule_baseline import APPROVED

HOST = 'free.pirten.com'
PAGES = ('/handoff?lang=zh', '/handoff/AGENTS.md?lang=zh')
MAX_BYTES = 512 * 1024


def fetch(path):
    if path not in PAGES:
        raise ValueError('unknown_source')
    conn = endpoint.PinnedHTTPSConnection(HOST,443,endpoint.resolve_public(HOST,443),12)
    from .transport import proxy_address
    conn.proxy_address = proxy_address()
    try:
        conn.request('GET',path,headers={'Accept-Encoding':'identity','Accept-Language':'zh-CN'})
        response=conn.getresponse()
        if response.status != 200:
            raise ValueError('unavailable')
        data=response.read(MAX_BYTES+1)
        if len(data)>MAX_BYTES:
            raise ValueError('oversize')
        return data.decode('utf-8')
    finally:
        conn.close()


def normalize(page,template):
    rules=public_rules.parse_rules(page)
    guide=public_rules.parse_template(template)
    if not rules or not guide:
        raise ValueError('layout')
    body=public_rules._plain_text(public_rules._need_section(page))
    # Detect scope, exceptions, inclusive endpoints and effective dates even
    # when all numeric values remain the same. Do not store arbitrary copy.
    clauses=('跨日累计','计入在途、待结算和本次预估','待复核本身不降低并发','复核期间暂停交付',
             '单纯断流计入近期通过率','不限额度','仅限已启用路由','已核验','无风控限制','确认严重违规后停用账号',
             '按历史任务去重','每期申请一次重审','单次尚未复核的拦截不会直接永久定为 C 档')
    rules['exceptions']=[key in body for key in clauses]
    rules['valid_dates']=sorted(set(re.findall(r'20[0-9]{2}[-年/][0-9]{1,2}[-月/][0-9]{1,2}',body)))[:20]
    rules['inclusive']=body.count('≥')
    rules['template']=guide
    return rules


def sample(loader=fetch):
    try:
        page,template=(loader(path) for path in PAGES)
    except Exception:
        return dict(state='unavailable')
    try:
        current=normalize(page,template)
        changes=public_rules.compare(APPROVED,current)
        # Paths are defined by the parser. Strings supplied by the page are never shown.
        safe=[]
        for change in changes[:40]:
            item={k:change[k] for k in ('path','kind')}
            for key in ('before','after'):
                if type(change[key]) in (int,bool):
                    item[key]=change[key]
            safe.append(item)
        return dict(state='changed' if changes else 'verified',
                    version=public_rules.fingerprint(current),changes=safe)
    except Exception:
        return dict(state='unknown_layout')


def refresh(db,loader=fetch,now=None):
    now=int(time.time() if now is None else now)
    data=sample(loader)
    with db.tx() as sql:
        prior=_get(sql,'public_rules') or {}
        state=data['state']
        if state != 'verified' and (state,data.get('version')) != (prior.get('state'),prior.get('version')):
            notices.sampling(sql,stage='rules',code='rules_'+state,
                message='官方规则有变更，待人工核对' if state=='changed' else '公开规则读取失败',
                action='保留已审核规则，检查字段差异及样例',needs_human=True)
        if state=='verified' and prior.get('state')!='verified':
            notices.recover(sql,stage='rules',reason='规则已重新核实')
        data.update(checked_at=now, approved=public_rules.fingerprint(APPROVED),
                    last_verified=now if state=='verified' else prior.get('last_verified'),
                    next_at=now+(86400 if state in ('verified','changed') else 3600))
        _put(sql,'public_rules',data)
    return data
