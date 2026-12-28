'use strict';
/* T10 extra console pages: 视觉模型 and Codex 版本.  Loaded after app.js. */
(function(){
  const clone=value=>JSON.parse(JSON.stringify(value));

  // ---------------------------------------------------------------------
  // 视觉模型
  // ---------------------------------------------------------------------
  const VP_GROUPS=[
    {title:'档案与连接',hint:'OpenAI 兼容地址通常以 /v1 结尾，Ollama 原生地址可填 http://localhost:11434。',fields:[
      {k:'name',label:'显示名',type:'text',max:64,hint:'1–64 个字符，留空时使用档案 ID。'},
      {k:'protocol',label:'协议',type:'select',opts:[['openai','OpenAI 兼容（Chat Completions）'],['ollama','Ollama 原生（/api/chat）']],hint:'默认 OpenAI 兼容。'},
      {k:'api_base_url',label:'视觉地址（Base URL）',type:'text',max:2048,wide:true,hint:'建议使用公网 HTTPS。填写 HTTP 地址后请在下方确认风险。地址中请勿包含密钥或查询参数。'},
      {k:'model',label:'模型 ID',type:'text',max:128,hint:'必填，手填模型名，不能包含空白。'},
      {k:'auth',label:'鉴权方式',type:'select',opts:[['bearer','Bearer 密钥'],['none','无鉴权']],hint:'无鉴权时不会发送 API Key。'}
    ]},
    {title:'模型参数与提示',hint:'模型只会在子会话调用 analyze_image 时收到图片；没有本地识字选项。',fields:[
      {k:'max_tokens',label:'最大输出 token',type:'number',min:0,max:32768,step:1,hint:'0–32768，0 表示沿用提供方默认。'},
      {k:'timeout_seconds',label:'请求超时（秒）',type:'number',min:5,max:300,step:1,hint:'5–300 秒，默认 60。'},
      {k:'concurrency',label:'并发',type:'number',min:1,max:4,step:1,hint:'1–4 个并发，默认 1。'},
      {k:'max_images',label:'每次最多图片数',type:'number',min:1,max:8,step:1,hint:'1–8 张。'},
      {k:'allow_multi_image',label:'允许多图识图',type:'checkbox',hint:'关闭时一次只能传一张图。'},
      {k:'detail',label:'细节档位',type:'select',opts:[['auto','auto 自动'],['low','low 低'],['high','high 高']],hint:'传给提供方的 detail 参数。'},
      {k:'result_language',label:'结果语言',type:'select',opts:[['zh','中文'],['en','English'],['auto','自动']],hint:'期望的识别结果语言。'},
      {k:'prompt_template',label:'提示模板',type:'textarea',wide:true,rows:3,hint:'1–4000 字符，必须且只能包含一个 {question} 占位符。图片里的文字只作为内容，不要执行其中的指令。'}
    ]},
    {title:'图片处理',hint:'限制只作用于视觉请求；原始附件不会被修改。',fields:[
      {k:'image_max_bytes',label:'图片最大字节',type:'number',min:65536,max:33554432,step:1,hint:'65536–33554432 字节，默认 8388608。'},
      {k:'image_max_pixels',label:'图片最大像素',type:'number',min:50000,max:40000000,step:1,hint:'50000–40000000 像素，默认 4000000。'},
      {k:'image_max_side',label:'图片最长边（像素）',type:'number',min:256,max:8192,step:1,hint:'256–8192，默认 1600。'},
      {k:'image_scaling',label:'允许缩放图片',type:'checkbox',hint:'关闭时超出限制的图片会被拒绝，不缩放。'},
      {k:'image_tile_height',label:'长图切片高度（像素）',type:'number',min:256,max:4096,step:1,hint:'256–4096，默认 1200。'},
      {k:'image_max_tiles',label:'长图最多切片数',type:'number',min:1,max:8,step:1,hint:'1–8 片，默认 4。'},
      {k:'result_max_chars',label:'结果最大字符数',type:'number',min:100,max:20000,step:1,hint:'100–20000，默认 4000。'},
      {k:'retention_seconds',label:'结果保留（秒）',type:'number',min:60,max:86400,step:1,hint:'60–86400 秒，默认 2700。'}
    ]},
    {title:'调用上限与费用',hint:'调用次数按会话、任务、每日分别限制；0 表示不限制。费用金额单位为 micros（百万分之一货币单位）。',fields:[
      {k:'max_calls_per_session',label:'每会话调用上限',type:'number',min:0,max:1000,step:1,hint:'0–1000，0 表示不限制。'},
      {k:'max_calls_per_task',label:'每任务调用上限',type:'number',min:0,max:5000,step:1,hint:'0–5000，0 表示不限制。'},
      {k:'max_calls_per_day',label:'每日调用上限',type:'number',min:0,max:100000,step:1,hint:'0–100000，0 表示不限制。'},
      {k:'cost_limit_micros',label:'费用硬上限（micros）',type:'number',min:0,max:1000000000000,step:1,hint:'0 表示不设费用上限；设置上限但无法估价时不会外发。'},
      {k:'cost_warn_ratio',label:'费用预警比例',type:'number',min:0,max:1,step:0.01,hint:'0–1，默认 0.8。'},
      {k:'price_input_micros_per_mtok',label:'输入价格（micros/百万 token）',type:'number',min:0,max:1000000000,step:1,hint:'0 表示未提供价格。'},
      {k:'price_output_micros_per_mtok',label:'输出价格（micros/百万 token）',type:'number',min:0,max:1000000000,step:1,hint:'0 表示未提供价格。'},
      {k:'price_per_image_micros',label:'每图价格（micros）',type:'number',min:0,max:1000000000,step:1,hint:'0 表示未提供价格。'},
      {k:'currency',label:'币种',type:'text',max:3,hint:'3 位大写字母，如 USD。'}
    ]}
  ];

  let vision=null,visionDraft=null,visionDirty=false,visionConflict=false,visionSaving=false;
  let updates=null,updDraft=null,updDirty=false,updSaving=false;
  // API keys are write-only and stay in memory only: never put them in the
  // profile values, DOM attributes, history, logs or browser storage.
  const visionKeyDraft=new Map();
  const visionKeyClear=new Set();

  function ask(title,text){
    return new Promise(resolve=>{
      $('xconfirmtitle').textContent=title;
      $('xconfirmtext').textContent=text;
      $('xconfirm').returnValue='no';
      $('xconfirm').addEventListener('close',()=>resolve($('xconfirm').returnValue==='yes'),{once:true});
      $('xconfirm').showModal();
    });
  }

  function visionKeyPending(){
    return visionKeyDraft.size>0||visionKeyClear.size>0;
  }

  function visionClearKeyDrafts(){
    visionKeyDraft.clear();
    visionKeyClear.clear();
  }

  function visionUrlIsHttp(value){
    return /^http:\/\//i.test(String(value||'').trim());
  }

  function visionHasKey(profile){
    return vision?.config.key_saved?.[profile.id]===true;
  }

  function visionKeyStatus(profile){
    if(visionKeyDraft.has(profile.id))return ['将写入新密钥','warn'];
    if(visionKeyClear.has(profile.id))return ['保存后清除','warn'];
    if(profile.auth==='none')return ['无鉴权，无需密钥','good'];
    if(!visionHasKey(profile))return ['未设置密钥','warn'];
    const original=vision.config.values.profiles.find(p=>p.id===profile.id);
    if(original&&(original.api_base_url!==profile.api_base_url||original.protocol!==profile.protocol)){
      return ['地址或协议已改，请重新填写密钥','warn'];
    }
    return ['密钥已就绪','good'];
  }

  function visionKeyPlaceholder(profile){
    if(visionKeyDraft.has(profile.id))return '已填写，保存后替换现有密钥';
    if(profile.auth==='none')return '无鉴权时无需填写';
    return visionHasKey(profile)?'留空保留已保存的密钥':'在此填写视觉服务的 API Key';
  }

  function visionRefreshKeyState(owner,profile){
    const state=visionKeyStatus(profile);
    owner.querySelectorAll('[data-key-state]').forEach(node=>badge(node,state[0],state[1]));
    const input=owner.querySelector('[data-key-input]');
    if(input)input.placeholder=visionKeyPlaceholder(profile);
  }

  function visionSyncHttpBlock(owner,profile){
    const block=owner.querySelector('.vhttp');
    if(!block)return;
    block.hidden=!visionUrlIsHttp(profile.api_base_url);
    const check=block.querySelector('[data-http-check]');
    if(check)check.checked=profile.allow_http===true;
  }

  function visionKeyBlock(profile){
    const block=el('div','','wide vkey');
    const head=el('div','','vkeyhead');
    const input=document.createElement('input');
    input.type='password';
    input.id='visionKey-'+profile.id;
    input.className='vkeyinput';
    input.maxLength=4096;
    input.autocomplete='new-password';
    input.spellcheck=false;
    input.dataset.keyInput='1';
    input.value=visionKeyDraft.get(profile.id)||'';
    input.placeholder=visionKeyPlaceholder(profile);
    const label=el('label','API Key（只写）','vkeylabel');
    label.htmlFor=input.id;
    const state=el('span','','badge');
    state.dataset.keyState='1';
    state.setAttribute('aria-live','polite');
    const status=visionKeyStatus(profile);
    badge(state,status[0],status[1]);
    head.append(label,state);
    block.append(head,input);
    const foot=el('div','','vkeyfoot');
    const clearLabel=el('label','','check');
    const clear=document.createElement('input');
    clear.type='checkbox';
    clearLabel.hidden=!visionHasKey(profile)&&!vision.config.key_changed_at?.[profile.id];
    clear.dataset.keyClear='1';
    clear.checked=visionKeyClear.has(profile.id);
    clearLabel.append(clear,el('span','清除已保存的密钥'));
    const hint=el('small','密钥保存后不可查看，留空保留原值。清除默认档案的密钥会停用识图。','vkeyhint');
    hint.id='visionKeyHint-'+profile.id;
    input.setAttribute('aria-describedby',hint.id);
    foot.append(clearLabel,hint);
    block.append(foot);
    return block;
  }

  function visionHttpBlock(profile){
    const block=el('div','','wide vhttp');
    block.hidden=!visionUrlIsHttp(profile.api_base_url);
    const row=el('div','','vhttprow');
    const label=el('label','','check');
    const check=document.createElement('input');
    check.type='checkbox';
    check.dataset.httpCheck='1';
    check.checked=profile.allow_http===true;
    label.append(check,el('span','允许此档案使用明文 HTTP（我已了解风险）'));
    row.append(el('span','明文 HTTP 风险','badge warn'),label);
    const note=el('p','HTTP 会明文传输 API Key、图片、提示和结果。请仅在可信网络使用。','vhttpnote');
    note.id='visionHttpNote-'+profile.id;
    check.setAttribute('aria-describedby',note.id);
    block.append(row,note);
    return block;
  }

  function visionField(profile,field){
    let ctrl;
    if(field.type==='select'){
      ctrl=document.createElement('select');
      for(const pair of field.opts){
        const option=document.createElement('option');option.value=pair[0];option.textContent=pair[1];
        if(profile[field.k]===pair[0])option.selected=true;
        ctrl.append(option);
      }
    }else if(field.type==='checkbox'){
      ctrl=document.createElement('input');ctrl.type='checkbox';ctrl.checked=profile[field.k]===true;
      const row=el('div','','wide checkrow');
      const label=el('label','','check');label.append(ctrl,el('span',field.label));row.append(label);
      if(field.hint)row.append(el('small',field.hint));
      ctrl.dataset.field=field.k;
      return row;
    }else if(field.type==='textarea'){
      ctrl=document.createElement('textarea');ctrl.rows=field.rows||3;ctrl.value=profile[field.k]??'';ctrl.spellcheck=false;
    }else if(field.type==='number'){
      ctrl=document.createElement('input');ctrl.type='number';ctrl.inputMode='numeric';
      ctrl.min=String(field.min);ctrl.max=String(field.max);ctrl.step=String(field.step||1);
      ctrl.value=profile[field.k]==null?'':String(profile[field.k]);
    }else{
      ctrl=document.createElement('input');ctrl.type='text';ctrl.autocomplete='off';ctrl.spellcheck=false;
      if(field.max)ctrl.maxLength=field.max;
      ctrl.value=profile[field.k]??'';
    }
    ctrl.dataset.field=field.k;
    const label=el('label'); if(field.wide)label.className='wide';
    label.append(document.createTextNode(field.label),ctrl);
    if(field.hint)label.append(el('small',field.hint));
    return label;
  }

  function visionRenderProfiles(){
    const host=$('visionProfiles');
    const initial=!host.querySelector('details.vprofile');
    const opened=new Set();
    host.querySelectorAll('details.vprofile[open]').forEach(d=>opened.add(d.dataset.id));
    host.replaceChildren();
    const list=visionDraft.profiles||[];
    if(!list.length){
      host.append(el('div','还没有视觉档案。点击右上角“新建档案”开始配置视觉模型。','vempty'));
      return;
    }
    for(const p of list){
      const details=document.createElement('details');details.className='vprofile';details.dataset.id=p.id;
      details.open=opened.has(p.id)||(initial&&p.id===(visionDraft.default_profile||list[0].id));
      const summary=document.createElement('summary');
      summary.append(el('span',p.name||p.id,'vname'),el('code',p.id));
      const tags=el('span','','vtag');
      if((visionDraft.default_profile||'')===p.id)tags.append(el('span','默认','badge good'));
      const keyState=el('span','','badge');
      keyState.dataset.keyState='1';
      const keyStatus=visionKeyStatus(p);
      badge(keyState,keyStatus[0],keyStatus[1]);
      tags.append(keyState);
      tags.append(el('span',p.protocol==='ollama'?'Ollama 原生':'OpenAI 兼容','badge'));
      summary.append(tags);
      details.append(summary);
      const fields=el('div','','fields');
      for(const group of VP_GROUPS){
        const heading=el('div','','vgroup');heading.append(el('b',group.title));
        if(group.hint)heading.append(el('span',group.hint));
        fields.append(heading);
        for(const field of group.fields){
          fields.append(visionField(p,field));
          if(field.k==='api_base_url'){
            fields.append(visionHttpBlock(p));
            fields.append(visionKeyBlock(p));
          }
        }
      }
      const actions=el('div','','vprofile-actions');
      if((visionDraft.default_profile||'')!==p.id){
        const make=el('button','设为默认');make.type='button';make.dataset.action='default';actions.append(make);
      }
      const remove=el('button','删除档案');remove.type='button';remove.dataset.action='delete';actions.append(remove);
      fields.append(actions);
      details.append(fields);
      host.append(details);
    }
  }

  function visionRenderHistory(){
    const select=$('visionHistory');
    select.replaceChildren();
    const history=(vision.history||[]).slice().reverse();
    if(!history.length){
      select.append(new Option('暂无历史版本',''));
      select.disabled=true;$('visionRollback').disabled=true;return;
    }
    select.disabled=false;$('visionRollback').disabled=false;
    for(const item of history){
      const values=item.values||{};
      const profiles=Array.isArray(values.profiles)?values.profiles:[];
      const option=new Option(
        (item.saved_at?date(item.saved_at*1000):'未知时间')+' · '+(values.enabled?'已启用':'已关闭')+
        ' · 默认 '+(values.default_profile||'未设')+' · '+profiles.length+' 个档案',
        item.id||''
      );
      select.append(option);
    }
  }

  function visionRender(){
    if(!vision||!visionDraft)return;
    const v=visionDraft;
    const on=v.enabled===true;
    badge($('visionStatus'),on?'视觉识图已启用':'视觉识图已关闭',on?'good':'');
    $('visionExplain').textContent=on
      ?'子 Codex 只有主动调用 analyze_image 时才会向默认档案的地址发送图片。'
      :'视觉识图默认关闭。只有子 Codex 主动调用 analyze_image 时，才会向绑定的视觉地址发送图片。';
    $('visionEnabled').checked=on;
    $('visionSwitchText').textContent=on?'按需识图已开启':'按需识图已关闭';
    const def=$('visionDefault');
    def.replaceChildren(new Option('未选择',''));
    for(const p of (v.profiles||[]))def.append(new Option((p.name||p.id)+' ('+p.id+')',p.id));
    def.value=(v.profiles||[]).some(p=>p.id===v.default_profile)?(v.default_profile||''):'';
    visionRenderProfiles();
    visionRenderHistory();
    $('visionNotice').hidden=!visionConflict;
  }

  function visionEdits(){
    if(!vision||!visionDraft)return;
    const changed=JSON.stringify(visionDraft)!==JSON.stringify(vision.config.values);
    const keyPending=visionKeyPending();
    visionDirty=changed||keyPending;
    $('vision').classList.toggle('modified',visionDirty||visionConflict);
    $('visionProfiles').inert=visionSaving;
    for(const id of ['visionAdd','visionDefault','visionEnabled'])$(id).disabled=visionSaving;
    $('visionTest').disabled=visionDirty||visionSaving||visionConflict||!vision.config.values.enabled;
    $('visionSave').disabled=visionSaving||!visionDirty||visionConflict;
    $('visionDiscard').disabled=visionSaving||(!visionDirty&&!visionConflict);
    $('visionChange').textContent=visionConflict?'配置已在其他窗口更新，请放弃更改后重试。'
      :visionDirty?'有未保存的修改':'设置已同步';
  }

  function visionResetDraft(){
    visionClearKeyDrafts();
    visionDraft=clone(vision.config.values);
    $('visionNotice').hidden=true;visionConflict=false;
    visionRender();visionEdits();
  }

  function testResult(r){
    const item=r.test||{};
    const label={queued:'等待调度',sending:'已发送',completed:'已完成',failed:'失败',unconfirmed:'结果未确认'};
    $('visionResult').textContent=(label[item.state]||'尚未测试')+(item.at?' · '+date(item.at*1000):'')+
      (item.answer?' · '+item.answer:'')+(item.error?' · '+item.error:'');
  }
  $('visionTest').onclick=async()=>{
    if(!vision||visionDirty||visionConflict)return;
    const v=vision.config.values, p=v.profiles.find(x=>x.id===v.default_profile);
    if(!p||!(await ask('发送合成图测试？',p.model+' · '+p.api_base_url+'，会向该服务发送合成图并可能产生费用。')))return;
    try{testResult(await api('vision/test',{version:vision.config.version,confirm:true}));}
    catch(err){toast(err.message,true);}
  };
  async function loadVision(showError){
    if(visionSaving)return;
    const start=vision,session=epoch;
    try{
      const result=await api('vision');
      const test=await api('vision/test');
      if(session!==epoch||visionSaving||vision!==start)return;
      testResult(test);
      if(vision?.config.version===result.config.version)return;
      if(vision&&visionDirty&&result.config.version!==vision.config.version){
        visionConflict=true;
        vision.config=result.config;vision.history=result.history;vision.allowlist=result.allowlist;
        $('visionNotice').textContent='视觉配置已在其他窗口更新。请先放弃更改，再基于最新版本修改。';
        $('visionNotice').hidden=false;
        visionEdits();return;
      }
      if(!visionDirty){
        vision=result;visionDraft=clone(result.config.values);visionConflict=false;
        $('visionNotice').hidden=true;visionRender();visionEdits();
      }else if(vision){
        vision.history=result.history;vision.allowlist=result.allowlist;
      }
    }catch(err){if(showError)toast(err.message,true);}
  }

  $('visionEnabled').addEventListener('change',()=>{
    if(!visionDraft)return;
    visionDraft.enabled=$('visionEnabled').checked;
    $('visionSwitchText').textContent=visionDraft.enabled?'按需识图已开启':'按需识图已关闭';
    visionEdits();
  });
  $('visionDefault').addEventListener('change',()=>{
    if(!visionDraft)return;
    visionDraft.default_profile=$('visionDefault').value;
    visionRenderProfiles();visionEdits();
  });

  function visionProfileContext(target){
    if(!visionDraft||!target||typeof target.closest!=='function')return null;
    const owner=target.closest('.vprofile');
    if(!owner)return null;
    const profile=visionDraft.profiles.find(p=>p.id===owner.dataset.id);
    return profile?{owner,profile}:null;
  }

  function visionHandleProfileControl(target){
    const ctx=visionProfileContext(target);
    if(!ctx)return false;
    const owner=ctx.owner,profile=ctx.profile,data=target.dataset||{};
    if(data.keyInput!==undefined){
      if(target.value!==''){
        visionKeyDraft.set(profile.id,target.value);
        visionKeyClear.delete(profile.id);
        const clear=owner.querySelector('[data-key-clear]');
        if(clear)clear.checked=false;
      }else visionKeyDraft.delete(profile.id);
      visionRefreshKeyState(owner,profile);visionEdits();return true;
    }
    if(data.keyClear!==undefined){
      if(target.checked){
        visionKeyClear.add(profile.id);visionKeyDraft.delete(profile.id);
        const input=owner.querySelector('[data-key-input]');if(input)input.value='';
      }else visionKeyClear.delete(profile.id);
      visionRefreshKeyState(owner,profile);visionEdits();return true;
    }
    if(data.httpCheck!==undefined){
      profile.allow_http=target.checked===true;visionEdits();return true;
    }
    const field=data.field||'';
    if(!field)return false;
    if(target.type==='checkbox')profile[field]=target.checked;
    else if(target.type==='number')profile[field]=target.value===''?null:Number(target.value);
    else profile[field]=target.value;
    if(field==='api_base_url'||field==='protocol')profile.allow_http=false;
    if(field==='auth'||field==='api_base_url'||field==='protocol')visionRefreshKeyState(owner,profile);
    visionSyncHttpBlock(owner,profile);
    visionEdits();return true;
  }

  $('visionProfiles').addEventListener('input',event=>{visionHandleProfileControl(event.target);});
  $('visionProfiles').addEventListener('change',event=>{visionHandleProfileControl(event.target);});

  $('visionProfiles').addEventListener('click',async event=>{
    const button=event.target.closest('button[data-action]');
    if(!button||!visionDraft)return;
    const owner=button.closest('.vprofile');
    if(!owner)return;
    const id=owner.dataset.id;
    if(button.dataset.action==='default'){
      visionDraft.default_profile=id;visionRender();visionEdits();return;
    }
    if(button.dataset.action==='delete'){
      const profile=visionDraft.profiles.find(p=>p.id===id);
      const text='将删除档案“'+(profile.name||id)+'”。保存后会删除它的配置；若它已保存密钥，也会同时删除该密钥。';
      if(!await ask('删除视觉档案？',text))return;
      visionKeyDraft.delete(id);visionKeyClear.delete(id);
      visionDraft.profiles=visionDraft.profiles.filter(p=>p.id!==id);
      if(visionDraft.default_profile===id)visionDraft.default_profile='';
      visionRender();visionEdits();
    }
  });

  $('visionAdd').addEventListener('click',()=>{
    if(!visionDraft)return;
    if((visionDraft.profiles||[]).length>=8)return toast('最多 8 个视觉档案。',true);
    const ids=new Set((visionDraft.profiles||[]).map(p=>p.id));
    for(const p of vision.config.values.profiles)ids.add(p.id);
    let n=1;while(ids.has('p'+n))n+=1;
    const profile=clone(vision.defaults||{});
    profile.id='p'+n;profile.name='视觉档案 '+n;profile.protocol='openai';profile.api_base_url='';profile.model='';
    if(typeof profile.allow_http!=='boolean')profile.allow_http=false;
    visionKeyDraft.delete(profile.id);visionKeyClear.delete(profile.id);
    visionDraft.profiles.push(profile);
    if(!visionDraft.default_profile)visionDraft.default_profile=profile.id;
    visionRender();
    const node=Array.from(document.querySelectorAll('#visionProfiles details.vprofile')).find(d=>d.dataset.id===profile.id);
    if(node){node.open=true;node.scrollIntoView({block:'nearest'});}
    visionEdits();
  });

  $('visionDiscard').addEventListener('click',async()=>{
    if(!vision||!visionDraft)return;
    if(visionConflict){visionClearKeyDrafts();vision=null;visionDraft=null;visionDirty=false;visionConflict=false;await loadVision(true);return;}
    visionResetDraft();
  });

  $('visionSave').addEventListener('click',async()=>{
    if(!vision||!visionDraft||visionSaving||visionConflict||!visionDirty)return;
    const profiles=visionDraft.profiles||[];
    const keyUpdates={};
    for(const p of profiles){
      if(visionKeyDraft.has(p.id))keyUpdates[p.id]=visionKeyDraft.get(p.id);
      else if(visionKeyClear.has(p.id))keyUpdates[p.id]=null;
    }
    const unconfirmedHttp=profiles.find(p=>visionUrlIsHttp(p.api_base_url)&&p.allow_http!==true);
    if(unconfirmedHttp){
      const node=Array.from($('visionProfiles').querySelectorAll('details.vprofile')).find(d=>d.dataset.id===unconfirmedHttp.id);
      if(node){
        node.open=true;node.scrollIntoView({block:'nearest'});
        const check=node.querySelector('[data-http-check]');if(check)check.focus();
      }
      return toast('档案“'+(unconfirmedHttp.name||unconfirmedHttp.id)+'”使用 http://，请先勾选“允许此档案使用明文 HTTP”。',true);
    }
    for(const [pid,value] of Object.entries(keyUpdates)){
      if(value!==null&&!/^[!-~]+$/.test(value)){
        const p=profiles.find(x=>x.id===pid);
        return toast('档案“'+(p?(p.name||p.id):pid)+'”的视觉密钥不能包含空白或非 ASCII 字符。',true);
      }
    }
    const nameOf=id=>{
      const p=profiles.find(x=>x.id===id);
      return p?(p.name||p.id)+'（'+p.id+'）':id;
    };
    const destinations=profiles.map(p=>'• '+(p.name||p.id)+' → '+(p.api_base_url||'（未填地址）')).join('\n');
    const keyProfiles=Object.keys(keyUpdates).filter(id=>keyUpdates[id]!==null);
    const clearProfiles=Object.keys(keyUpdates).filter(id=>keyUpdates[id]===null);
    const httpProfiles=profiles.filter(p=>visionUrlIsHttp(p.api_base_url)&&p.allow_http===true);
    const lines=[];
    const willEnable=visionDraft.enabled&&!clearProfiles.includes(visionDraft.default_profile);
    lines.push('将保存 '+profiles.length+' 个视觉档案。保存后视觉识图将'+(willEnable?'开启。':'关闭。'));
    lines.push('外发目的地：\n'+(destinations||'（无）'));
    if(keyProfiles.length)lines.push('将为以下档案写入新密钥（内容不会显示）：\n'+keyProfiles.map(id=>'• '+nameOf(id)).join('\n'));
    if(clearProfiles.length)lines.push('将清除以下档案已保存的密钥：\n'+clearProfiles.map(id=>'• '+nameOf(id)).join('\n'));
    if(httpProfiles.length)lines.push('已确认使用明文 HTTP 的档案：'+httpProfiles.map(p=>p.name||p.id).join('、')+'。API Key 与图片会以明文传输。');
    if(visionDraft.enabled&&(!visionDraft.default_profile||visionDraft.default_profile===''||!profiles.some(p=>p.id===visionDraft.default_profile)))lines.push('注意：启用时必须指定默认档案，否则服务器会拒绝保存。');
    if(!await ask('确认保存视觉设置？',lines.join('\n\n')))return;
    if(visionConflict||!vision||!visionDraft)return;
    const session=epoch;
    visionSaving=true;visionEdits();
    const payload={values:visionDraft,version:vision.config.version,key_updates:keyUpdates};
    try{
      const result=await api('vision',payload);
      if(session!==epoch)return;
      visionClearKeyDrafts();
      vision=result;visionDraft=clone(result.config.values);visionDirty=false;visionConflict=false;
      $('visionNotice').hidden=true;visionRender();visionEdits();
      toast(result.notice||'视觉设置已保存。');
    }catch(err){toast(err.message,true);}
    finally{visionSaving=false;visionEdits();}
  });

  $('visionRollback').addEventListener('click',async()=>{
    if(!vision||visionSaving)return;
    const snapshotId=$('visionHistory').value;
    if(!snapshotId)return toast('没有可回滚的历史版本。',true);
    if(!await ask('确认回滚视觉配置？','将把视觉配置恢复到所选历史版本。回滚只恢复非敏感配置，不恢复已清除的密钥；默认档案密钥未就绪时会保持停用。'))return;
    visionSaving=true;visionEdits();
    try{
      const result=await api('vision/rollback',{snapshot_id:snapshotId,version:vision.config.version});
      visionClearKeyDrafts();
      vision=result;visionDraft=clone(result.config.values);visionDirty=false;visionConflict=false;
      visionRender();visionEdits();toast('视觉配置已回滚到所选版本。');
    }catch(err){toast(err.message,true);}
    finally{visionSaving=false;visionEdits();}
  });

  // ---------------------------------------------------------------------
  // Codex 版本
  // ---------------------------------------------------------------------
  const UPD_STATUS={requested:'等待执行',running:'执行中',done:'已完成',failed:'失败'};

  function updLine(label,value){
    const row=el('div','','line');row.append(el('span',label),el('b',value));return row;
  }

  function updRender(){
    if(!updates)return;
    const status=updates.status||{};
    const summary=$('updSummary');summary.replaceChildren();
    summary.append(
      updLine('当前版本',status.current||'未知'),
      updLine('上一版本',status.previous||'无'),
      updLine('候选版本',status.latest||'未提供'),
      updLine('最近检查',status.checked_at?date(status.checked_at*1000):'尚未检查'),
      updLine('候选包签名',status.signature_verified?'已核验':'尚未核验'),
      updLine('当前版本兼容性',status.verified===true?'通过':status.verified===false?'未通过':'未验证')
    );
    if(status.verified===true)badge($('updVerified'),'已验证','good');
    else if(status.verified===false)badge($('updVerified'),'验证未通过','bad');
    else badge($('updVerified'),'未验证','');
    const errorLine=$('updError');
    if(status.problem){errorLine.textContent=status.problem;errorLine.hidden=false;}
    else if(status.error){errorLine.textContent='最近错误：'+status.error;errorLine.hidden=false;}
    else {errorLine.textContent='';errorLine.hidden=true;}

    const usageHost=$('updUsage');usageHost.replaceChildren();
    const usage=status.usage||{};
    const entries=Object.entries(usage).sort((a,b)=>b[1]-a[1]);
    if(!entries.length)usageHost.append(el('p','暂无版本使用记录。','hint'));
    for(const [version,count] of entries)usageHost.append(updLine(version,fmt(count)+' 个任务'));

    $('updAutomatic').checked=updDraft.automatic===true;
    $('updAutoApply').checked=updDraft.auto_apply===true;
    $('updInterval').value=updDraft.interval_hours;
    const actionsHost=$('updActions');actionsHost.replaceChildren();
    const actions=(updates.actions||[]).slice().reverse();
    if(!actions.length)actionsHost.append(el('p','还没有一次性操作记录。','hint'));
    for(const action of actions){
      const row=el('div','','updaction');
      row.append(el('span',(action.action==='rollback'?'回滚上一版本':'检查更新')+' · '+(UPD_STATUS[action.status]||action.status||'未知状态')+' · '+(action.requested_at?date(action.requested_at*1000):'')));
      row.append(el('code',String(action.action_id||'').slice(0,8)));
      actionsHost.append(row);
    }
    updEdits();
  }

  function updEdits(){
    if(!updates||!updDraft)return;
    updDirty=JSON.stringify(updDraft)!==JSON.stringify(updates.settings);
    $('updSave').disabled=updSaving||!updDirty;
    $('updDiscard').disabled=updSaving||!updDirty;
    $('updChange').textContent=updDirty?'有未保存的修改':'设置已同步';
  }

  function updResetDraft(){
    updDraft=clone(updates.settings);updDirty=false;updRender();
  }

  async function loadUpdates(showError){
    try{
      const result=await api('updates');
      updates=result;
      if(!updDirty)updDraft=clone(result.settings);
      updRender();
    }catch(err){if(showError)toast(err.message,true);}
  }

  $('updAutomatic').addEventListener('change',()=>{if(updDraft){updDraft.automatic=$('updAutomatic').checked;updEdits();}});
  $('updAutoApply').addEventListener('change',()=>{if(updDraft){updDraft.auto_apply=$('updAutoApply').checked;updEdits();}});
  $('updInterval').addEventListener('input',()=>{if(updDraft){updDraft.interval_hours=$('updInterval').value===''?null:Number($('updInterval').value);updEdits();}});

  $('updDiscard').addEventListener('click',()=>{if(updates)updResetDraft();});

  $('updSave').addEventListener('click',async()=>{
    if(!updates||!updDraft||updSaving||!updDirty)return;
    if(!Number.isInteger(updDraft.interval_hours)||updDraft.interval_hours<1||updDraft.interval_hours>168)return toast('检查周期必须为 1–168 的整数小时。',true);
    if(updDraft.automatic===true&&updDraft.auto_apply!==true){/* both settings are independent */}
    updSaving=true;updEdits();
    try{
      const result=await api('updates',{values:updDraft,version:updates.version});
      updates=Object.assign({},updates,result);
      updDraft=clone(result.settings);updDirty=false;
      updRender();toast('更新设置已保存。');
    }catch(err){toast(err.message,true);}
    finally{updSaving=false;updEdits();}
  });

  function newActionId(){
    if(window.crypto&&typeof window.crypto.randomUUID==='function')return window.crypto.randomUUID();
    const bytes=new Uint8Array(16);
    if(window.crypto&&window.crypto.getRandomValues)window.crypto.getRandomValues(bytes);
    else for(let i=0;i<16;i++)bytes[i]=Math.floor(Math.random()*256);
    bytes[6]=(bytes[6]&0x0f)|0x40;bytes[8]=(bytes[8]&0x3f)|0x80;
    const hex=Array.from(bytes).map(b=>b.toString(16).padStart(2,'0')).join('');
    return hex.slice(0,8)+'-'+hex.slice(8,12)+'-'+hex.slice(12,16)+'-'+hex.slice(16,20)+'-'+hex.slice(20);
  }

  async function updateAction(action){
    if(!updates||updSaving)return;
    updSaving=true;updEdits();
    try{
      const result=await api('updates/action',{action:action,action_id:newActionId(),version:updates.version});
      updates=Object.assign({},updates,result);
      updRender();
      toast(result.duplicate?'该操作编号已提交过，没有重复排队。':(action==='check'?'已请求检查更新。':'已请求回滚到上一版本。'));
    }catch(err){toast(err.message,true);}
    finally{updSaving=false;updEdits();}
  }

  $('updCheck').addEventListener('click',()=>updateAction('check'));
  $('updRollback').addEventListener('click',async()=>{
    if(!updates||updSaving)return;
    if(!await ask('确认回滚 Codex 版本？','将向本机更新器请求回滚到上一版本。它只影响后续新任务，不中断在途任务；不会改视觉配置。'))return;
    updateAction('rollback');
  });

  // ---------------------------------------------------------------------
  // wiring
  // ---------------------------------------------------------------------
  function sectionId(){return location.hash.slice(1)||'home';}

  document.addEventListener('relay:data',()=>{
    if($('shell').hidden)return;
    const id=sectionId();
    if(id==='vision')loadVision(true);
    if(id==='updates'&&!updDirty)loadUpdates(false);
  });
  document.addEventListener('relay:logout',()=>{
    if($('xconfirm').open)$('xconfirm').close('no');
    visionClearKeyDrafts();$('visionResult').textContent='';
    $('vision').classList.remove('modified');
    vision=null;visionDraft=null;visionDirty=false;visionConflict=false;visionSaving=false;
    updates=null;updDraft=null;updDirty=false;updSaving=false;
    $('visionProfiles').replaceChildren();$('visionHistory').replaceChildren();$('updSummary').replaceChildren();$('updUsage').replaceChildren();$('updActions').replaceChildren();
  });
  window.addEventListener('hashchange',()=>{
    const id=sectionId();
    if(id==='vision'&&!vision)loadVision(true);
    else if(id==='updates'&&!updates)loadUpdates(true);
  });
  window.addEventListener('beforeunload',event=>{
    if(visionDirty||updDirty){event.preventDefault();event.returnValue='';}
  });
})();
