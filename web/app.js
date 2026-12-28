'use strict';
const $=id=>document.getElementById(id);
$('relayHost').textContent=location.host;
const names={home:'调度状态',runs:'任务记录',config:'派工与材料',vision:'视觉模型',updates:'Codex 版本',dash:'概览',quota:'额度与升档',analytics:'会话与统计',todos:'异常与待办',policy:'设置'};
const states={paused:'已暂停',queued:'排队中',running:'执行中',waiting:'待回复',done:'已完成',failed:'失败',blocked:'已阻断',cancelled:'已取消',stopped:'已达调用上限',handoff_ready:'已交接，待续接'};
const numberFields=['local_limit','session_seconds','interruption_retries','handoff_at','stop_at','warn_tokens','stop_tokens','max_output_tokens','api_timeout','cpu_limit','memory_mb','pids_limit','tmp_mb','verify_seconds','account_interval','cooldown_seconds'];
const effortNames={auto:'自动',none:'无',minimal:'极低',low:'低',medium:'中',high:'高',xhigh:'极高',max:'最高'};
const fmt=n=>n==null?'—':Number(n).toLocaleString('zh-CN');
const date=n=>new Date(n).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'});
let snapshot=null,base=null,dirty=false,conflict=false,busy=false,saving=false,epoch=0,toastTimer;
function el(tag,text,cls){
  const node=document.createElement(tag);
  if(text!==undefined)node.textContent=text;
  if(cls)node.className=cls;
  return node;
}
function badge(node,text,type=''){
  node.className=('badge '+type).trim();node.textContent=text;
}
function toast(text,error=false){
  clearTimeout(toastTimer);$('toast').textContent=text;$('toast').className=error?'error':'';$('toast').hidden=false;
  toastTimer=setTimeout(()=>$('toast').hidden=true,error?6000:3000);
}
function privateHost(host){
  host=String(host).toLowerCase().replace(/^\[|\]$/g,'').replace(/\.$/,'');
  if(host==='localhost'||host.endsWith('.localhost')||host.endsWith('.local')||host.endsWith('.internal'))return true;
  if(host.includes(':'))return host==='::1'||host==='::'||host.startsWith('fe80:')||host.startsWith('fc')||host.startsWith('fd')||host.startsWith('::ffff:')||host.startsWith('ff');
  const p=host.split('.');
  if(p.length===4&&p.every(x=>/^\d{1,3}$/.test(x))){
    const a=Number(p[0]),b=Number(p[1]);
    return a===0||a===10||a===127||a>=224||(a===100&&b>=64&&b<=127)||(a===169&&b===254)||(a===172&&b>=16&&b<=31)||(a===192&&b===168);
  }
  return false;
}
function baseUrlProblem(value){
  let url;
  try{url=new URL(value)}catch{return '上游地址格式不正确。'}
  if(url.protocol!=='https:')return '上游地址必须使用 HTTPS。';
  if(!url.hostname)return '上游地址缺少主机名。';
  if(url.username||url.password)return '上游地址不能包含用户名或密码。';
  if(/[?#]/.test(value)||url.search||url.hash)return '上游地址不能包含查询参数或片段。';
  if(privateHost(url.hostname))return '上游地址必须是公网地址。';
  return '';
}
function normalizeBaseUrl(raw){
  let text=String(raw||'').trim();
  if(!text)return '';
  let url;
  try{url=new URL(text)}catch{return text}
  if(url.protocol!=='https:')return text;
  let path=url.pathname.replace(/\/+$/,'');
  if(/\/responses$/i.test(path))path=path.replace(/\/responses$/i,'');
  if(!path)path='/v1';
  return url.origin+path;
}
function logout(){
  // An initial 401 may arrive after the browser has autofilled the login form.
  if(snapshot)$('password').value='';
  epoch++;snapshot=base=null;dirty=conflict=false;
  $('login').hidden=false;$('shell').hidden=true;
  $('configform').reset();$('autherror').textContent='';syncFollow();
  $('api_key').value='';$('clear_key').checked=false;
  if($('confirm').open)$('confirm').close('no');
  for(const key of ['summary','latest','stats','runlist','scope','sample'])$(key).replaceChildren();
  $('toast').hidden=true;
  $('password').focus();
  document.dispatchEvent(new Event('relay:logout'));
}
async function api(path,body){
  const res=await fetch('/api/'+path,{cache:'no-store',method:body?'POST':'GET',
    headers:{'Content-Type':'application/json','X-Relay-UI':'1'},body:body?JSON.stringify(body):undefined});
  if(res.status===401&&path!=='login'){logout();throw Error('请重新登录')}
  const result=await res.json();
  if(!res.ok)throw Error(result.error||'管理服务暂时不可用');
  return result;
}
function route(){
  const id=Object.hasOwn(names,location.hash.slice(1))?location.hash.slice(1):'dash';
  for(const key of Object.keys(names))$(key).hidden=key!==id;
  $('title').textContent=names[id];document.title=names[id]+' · Codex Relay';
  document.querySelectorAll('nav a').forEach(a=>{
    a.classList.toggle('selected',a.hash==='#'+id);
    if(a.hash==='#'+id)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');
  });
  window.scrollTo(0,0);requestAnimationFrame(()=>window.scrollTo(0,0));showSection();
}
function line(label,value){
  const l=el('div',undefined,'line');l.append(el('span',label),el('b',value));return l;
}
function empty(title,subtitle){
  const node=el('div',undefined,'empty');
  const icon=document.createElementNS('http://www.w3.org/2000/svg','svg');
  const use=document.createElementNS(icon.namespaceURI,'use');use.setAttribute('href','#empty');icon.append(use);
  node.append(icon,el('strong',title),el('span',subtitle));return node;
}
function showRuns(target,limit,filter){
  const open=new Set(Array.from(target.querySelectorAll('details[open]'),n=>n.dataset.id));
  target.replaceChildren();
  if(snapshot.state.database!=='ok'){
    target.append(empty('暂时无法读取任务记录','请检查调度器与本机数据库。'));return;
  }
  const runs=snapshot.state.runs.filter(r=>!filter||r.jobs.some(j=>j.state===filter)).slice(0,limit);
  if(!runs.length){target.append(empty(filter?'没有匹配的任务':'暂无任务记录',filter?'可以切换筛选条件。':'从主 Codex 提交任务后，可在这里查看进度。'));return}
  for(const r of runs){
    const details=el('details'),sum=el('summary');
    details.open=open.has(r.id);details.dataset.id=r.id;
    const status=['waiting','paused','running','failed','blocked','queued','cancelled','stopped','handoff_ready'].find(k=>r.jobs.some(j=>j.state===k))||'done';
    const tag=el('span');
    badge(tag,r.integration==='verified'?'已验证':r.integration==='blocked'?'集成阻断':states[status]||'未知',
      r.integration==='blocked'||['failed','blocked','paused'].includes(status)?'bad':status==='waiting'?'warn':['running','done'].includes(status)?'good':'');
    sum.append(el('code',r.id.slice(0,8)),el('span',r.jobs.length+' 项任务'),el('small',date(r.created*1000)),tag);
    details.append(sum,el('code',r.id));
    for(const j of r.jobs){
      const job=el('div',undefined,'job');
      job.append(line(j.name,states[j.state]||'未知'),el('p','会话 '+j.session+'　调用 '+j.calls+'　上下文 '+fmt(j.tokens)+'　工具 '+j.tools+'　真人回复 '+j.humans));
      if(j.reason)job.append(el('p','记录 · '+j.reason));
      details.append(job);
    }
    target.append(details);
  }
}
function render(){
  const {state:s,config:c,now}=snapshot,v=c.values,a=s.account;
  const active=s.service==='active',available=s.database==='ok';
  $('stamp').textContent='更新于 '+date(now*1000).split(' ').pop();
  badge($('key'),c.key_ready?'密钥已保存':'密钥未就绪',c.key_ready?'good':'warn');
  $('api_key').placeholder=c.key_ready?'密钥已保存，留空保留原值':'请填写 API Key';
  badge($('service'),active?'调度器运行中':s.service==='inactive'?'调度器已停止':'调度器状态异常',active?'good':'bad');
  $('mode').textContent=!active?'调度器不可用':!v.enabled?'真实派工已关闭':!c.key_ready?'派工开关已开启 · 上游密钥未就绪':'派工开关已开启';
  $('explain').textContent=!active?'请检查本机调度服务。':!v.enabled?
    '已停止派工和后续模型请求。':!c.key_ready?
    '已开启派工，但上游密钥未就绪，请填写并保存 API Key。':
    (v.auto_start?'可在概览查看上游地址和官方客户端状态。自动启动已开启：明确选择 Relay 且通过校验的公开计划由主控直接启动，其它派工仍需逐次批准。':'可在概览查看上游地址和官方客户端状态。每次派工需单独批准。');
  const sample=a?.ok!==false&&a?.observed_at?Date.parse(a.observed_at):NaN;
  const has=Number.isFinite(sample),stale=has&&(now*1000-sample>120000||sample>now*1000+1000);
  const m=$('metrics');m.replaceChildren();
  const capacity=v.follow_platform?snapshot.effective_limit:v.local_limit;
  for(const [title,n,total] of [['执行中',s.counts.running,capacity],['排队中',s.counts.queued],['待回复',s.counts.waiting],['异常任务',s.counts.failed+s.counts.blocked+(s.counts.paused||0)]]){
    const box=el('div',undefined,'metric'),strong=el('strong',available?fmt(n):'—');
    if(total!==null&&total!==undefined)strong.append(el('small','/ '+total));
    box.append(el('span',title,'dot'),strong);m.append(box);
  }
  badge($('fresh'),!has?(a?.error?'采集异常':'暂无快照'):stale?'快照过期':'缓存有效',!has?a?.error?'warn':'':stale?'warn':'good');
  $('stats').replaceChildren();
  const vals=[['平台并发上限',has?a.limit+' / '+a.max_limit:'—'],['平台进行中',has?a.in_progress:'—'],['通过率',has?a.pass_rate??'统计中':'—'],['合格 / 已判',has?a.passed+' / '+a.judged:'—']];
  for(const [key,val] of vals){const box=el('div');box.append(el('small',key),el('b',val));$('stats').append(box)}
  const review=has&&a.next_review!==null&&a.next_review!==undefined?' · 距评估 '+a.next_review+' 条':'';
  $('sample').textContent=has?date(sample)+review+(stale?' · 仅作历史参考':''):
    a?.error==='needs_interactive_login'?'登录已失效，请在专用浏览器重新登录，再到概览「平台账号」点「立即获取」。':a?.error?'账户状态读取失败，暂停新增派工。可到概览「平台账号」查看。':'尚无账号快照。可到概览「平台账号」立即获取或设置定时获取。刷新此页不会启动浏览器。';
  $('summary').replaceChildren(line('上游地址',v.api_base_url||'未设置'),line('执行模型',v.model),
    line('单次最大输出',Number(v.max_output_tokens)>0?fmt(v.max_output_tokens)+' tokens':'沿用默认'),
    line('推理档位 / 超时',effortNames[v.reasoning_effort]+' → '+effortNames[v.degraded_reasoning_effort]+' · '+v.api_timeout+' 秒'),
    line('执行资源',v.cpu_limit+' 核 · '+fmt(v.memory_mb)+' MB'),
    line('交接 / 停止',v.handoff_at+' / '+v.stop_at+' 次'),
    line('中断重试',v.interruption_retries===0?'0 次 · 中断即暂停':v.interruption_retries+' 次'),
    line('上下文上限',fmt(v.stop_tokens)+' tokens'),line('公开材料','按任务提交至隔离目录'),
    line('Git 直读',v.public_repositories.length?v.public_repositories.length+' 个项目':'关闭'),
    line('上游密钥',c.key_ready?'已配置':'未就绪'),
    line('自动跟随平台并发',v.follow_platform?(capacity==null?'等待读取':'按当前授权 '+capacity):'关闭'),
    line('计划自动启动',v.auto_start?'已开启':'关闭'),
    line('新线程能力检查',v.ability_check?'已开启（每线程 1 次真实调用）':'关闭'));
  showRuns($('latest'),3,'');showRuns($('runlist'),30,$('filter').value);
  $('notice').hidden=available&&!conflict;
  $('notice').textContent=conflict?'配置已在其他窗口更新。请先放弃更改，再基于最新版本修改。':'数据库暂不可读，任务数量未知。';
}
function draft(){
  const v={enabled:$('enabled').checked,model:$('model').value.trim(),public_repositories:$('public_repositories').value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean),api_base_url:normalizeBaseUrl($('api_base_url').value),reasoning_effort:$('reasoning_effort').value,degraded_reasoning_effort:$('degraded_reasoning_effort').value,follow_platform:$('follow_platform').checked,auto_start:$('auto_start').checked,ability_check:$('ability_check').checked};
  for(const field of numberFields)v[field]=$(field).valueAsNumber;
  if(v.follow_platform&&!Number.isInteger(v.local_limit))v.local_limit=base.values.local_limit;
  return v;
}
function syncFollow(){
  const on=$('follow_platform').checked;
  $('local_limit').disabled=on;
  $('local_limit_note').textContent=on?
    '手动值已保留，关闭跟随后生效。当前授权并发见概览。':
    '1–32 个，同时受平台授权限制。';
}
function edits(){
  syncFollow();
  const v=draft();
  dirty=Object.keys(v).some(key=>JSON.stringify(v[key])!==JSON.stringify(base.values[key]))||$('api_key').value!==''||$('clear_key').checked;
  $('switchtext').textContent=v.enabled?'允许派工':'关闭派工';
  $('change').textContent=conflict?'已有新版本':dirty?'有未保存的修改':'当前设置已同步';
  $('save').disabled=saving||!dirty||conflict;
  $('configform').classList.toggle('modified',dirty||conflict||saving);
  $('discard').disabled=saving||(!dirty&&!conflict);
}
function fill(){
  base=snapshot.config;conflict=false;
  for(const key of numberFields)$(key).value=base.values[key];
  $('model').value=base.values.model;
  $('api_base_url').value=base.values.api_base_url;
  $('reasoning_effort').value=base.values.reasoning_effort;
  $('degraded_reasoning_effort').value=base.values.degraded_reasoning_effort;
  $('enabled').checked=base.values.enabled;
  $('follow_platform').checked=base.values.follow_platform;
  $('auto_start').checked=base.values.auto_start;
  $('ability_check').checked=base.values.ability_check;
  $('public_repositories').value=base.values.public_repositories.join('\n');
  $('api_key').value='';$('clear_key').checked=false;
  edits();
}
async function refresh(){
  if(busy||saving)return;
  const stamp=epoch;busy=true;$('refresh').disabled=true;
  try{
    const r=await api('overview');
    if(saving||stamp!==epoch)return;
    snapshot=r;
    $('login').hidden=true;$('shell').hidden=false;showSection();
    if(!base||!dirty)fill();
    else{conflict=base.version!==r.config.version;edits()}
    render();
    document.dispatchEvent(new Event('relay:data'));
  }catch(err){
    $('notice').hidden=false;$('notice').textContent='刷新失败，当前展示的是上次结果。'+err.message;
    if(!snapshot){logout();$('autherror').textContent=err.message==='请重新登录'?'':err.message}
  }finally{busy=false;$('refresh').disabled=false}
}
$('loginform').onsubmit=async e=>{
  e.preventDefault();const button=e.currentTarget.querySelector('button');button.disabled=true;
  try{
    await api('login',{password:$('password').value});
    $('login').hidden=true;
    await refresh();
    $('password').value='';
    route();
  }
  catch(err){$('autherror').textContent=err.message}
  finally{button.disabled=false}
};
$('logout').onclick=async()=>{try{await api('logout',{});logout()}catch(err){toast(err.message,true)}};
$('refresh').onclick=refresh;
$('filter').onchange=()=>showRuns($('runlist'),30,$('filter').value);
$('discard').onclick=()=>{fill();render()};
$('configform').oninput=edits;
const links=Array.from($('sections').querySelectorAll('button'));
for(const button of links)button.onclick=()=>{
  const article=$(button.dataset.target);
  article.scrollIntoView({block:'start'});
  article.querySelector('input,textarea').focus({preventScroll:true});
};
function showSection(){
  if($('config').hidden||$('shell').hidden)return;
  const current=links.filter(b=>$(b.dataset.target).getBoundingClientRect().top<innerHeight*0.35).pop()||links[0];
  for(const b of links)b.classList.toggle('on',b===current);
}
window.addEventListener('scroll',showSection,{passive:true});
showSection();
$('configform').onsubmit=async e=>{
  e.preventDefault();
  if(!dirty||conflict||saving)return;
  const v=draft();
  if(!Number.isInteger(v.local_limit)||v.local_limit<1||v.local_limit>32)return toast('手动并发上限必须是 1 到 32 的整数。',true);
  if(!Number.isInteger(v.interruption_retries)||v.interruption_retries<0||v.interruption_retries>20)return toast('中断重试次数必须是 0 到 20 的整数（0 表示中断即暂停）。',true);
  if(v.handoff_at>=v.stop_at||v.warn_tokens>=v.stop_tokens)return toast('交接预警必须小于对应硬上限。',true);
  if(v.tmp_mb>=v.memory_mb)return toast('临时空间必须小于内存上限。',true);
  const urlProblem=baseUrlProblem($('api_base_url').value.trim());
  if(urlProblem)return toast(urlProblem,true);
  const rawKey=$('api_key').value,apiKey=rawKey.trim()?rawKey:'',clearKey=$('clear_key').checked;
  if(rawKey&&!/^[!-~]+$/.test(rawKey))return toast('API Key 不能包含空白或非 ASCII 字符。',true);
  if(apiKey&&clearKey)return toast('不能同时填写新密钥和勾选清除。',true);
  if(clearKey&&v.enabled)return toast('清除上游密钥前需要先关闭派工。',true);
  const addressChanged=v.api_base_url!==base.values.api_base_url;
  if(addressChanged&&base.key_ready&&!apiKey&&!clearKey)return toast('变更上游地址时需输入新密钥，或勾选清除已有密钥。',true);
  const keyAfter=apiKey?true:clearKey?false:snapshot.config.key_ready;
  if(v.enabled&&!keyAfter)return toast('启用派工需要已保存或新填的上游密钥。',true);
  const added=v.public_repositories.filter(p=>!base.values.public_repositories.includes(p));
  const gated=(v.enabled&&!base.values.enabled)||(base.values.enabled&&v.enabled&&added.length>0);
  const keyChanged=Boolean(apiKey)||clearKey;
  const policy=[];
  if(v.follow_platform!==base.values.follow_platform)policy.push(v.follow_platform?'开启自动跟随平台授权并发':'关闭自动跟随平台授权并发');
  if(v.auto_start!==base.values.auto_start)policy.push(v.auto_start?'开启主控直接启动通过校验的公开计划':'关闭主控直接启动通过校验的公开计划');
  if(v.ability_check!==base.values.ability_check)policy.push(v.ability_check?'开启新线程首题能力检查（每线程 1 次真实调用）':'关闭新线程首题能力检查');
  const confirm=keyChanged||addressChanged||gated||policy.length>0;
  if(confirm){
    const changes=[...policy];
    if(addressChanged)changes.push('更换上游地址');
    if(apiKey)changes.push('更新上游密钥');
    if(clearKey)changes.push('清除已保存的上游密钥');
    if(v.enabled&&!base.values.enabled)changes.push('开启真实派工');
    if(base.values.enabled&&v.enabled&&added.length)changes.push('新增可读取的 Git 项目');
    $('confirmtitle').textContent=gated?(v.enabled&&!base.values.enabled?'确认开启派工并保存？':'确认新增 Git 项目并保存？'):'确认保存这些变更？';
    $('confirmtext').textContent='本次将'+changes.join('、')+'。请核对实际请求地址。'+(v.auto_start?'自动启动开启后，仅明确选择 Relay 且通过校验的公开计划由主控直接启动，其它派工仍需逐次批准。':'每次派工仍需单独批准。');
    $('confirmurl').textContent=v.api_base_url+'/responses';
    $('confirmrange').textContent=v.public_repositories.length?'主控提交或直读 '+v.public_repositories.length+' 个 Git 项目':'主控按任务提交文件';
    $('confirmkey').textContent=apiKey?'将更新为新密钥（不显示内容）':clearKey?'将清除已保存的密钥':snapshot.config.key_ready?'已保存，本次保持不变':'未保存密钥';
    $('scope').textContent=v.public_repositories.length?'允许直接读取的 Git 项目\n'+v.public_repositories.join('\n'):'仅使用本次批准的公开文件。Relay 不直接读取宿主项目。';
    $('confirm').returnValue='no';$('confirm').showModal();
    await new Promise(resolve=>$('confirm').addEventListener('close',resolve,{once:true}));
    if($('confirm').returnValue!=='yes'||conflict||!base)return;
  }
  epoch++;saving=true;edits();$('configform').inert=true;
  try{
    const result=await api('config',{values:v,version:base.version,confirm,api_key:apiKey,clear_key:clearKey});
    if(!snapshot)return;
    snapshot.config=result.config;
    $('api_key').value='';$('clear_key').checked=false;
    fill();render();toast('设置已保存，后续调度使用新配置。');
  }catch(err){toast(err.message,true)}
  finally{saving=false;$('configform').inert=false;if(base)edits();if(snapshot)await refresh()}
};
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue=''}});
window.addEventListener('hashchange',route);route();refresh();
setInterval(()=>{if(snapshot&&!document.hidden)refresh()},15000);
