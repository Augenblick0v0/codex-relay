'use strict';
/* 管理台五页：概览 / 额度与升档 / 会话与统计 / 异常与待办 / 设置
   只用已登录的 /api/dashboard/*；不改任何配置，所有写操作走既有认证。 */
(() => {
  const PAGE_IDS = ['dash', 'quota', 'analytics', 'todos', 'policy'];
  const byid = (id) => document.getElementById(id);
  const st = { q: '', day: '', page: 1, size: 20, detailId: null };
  let policyData = null;

  function E(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }
  function clear(n) { if (n) n.replaceChildren(); }
  function txt(v) {
    if (v === null || v === undefined || v === '') return '—';
    if (typeof v === 'object') return JSON.stringify(v);
    return String(v);
  }
  function nfmt(v) { return (v === null || v === undefined || v === '') ? '未知' : Number(v).toLocaleString('zh-CN'); }
  function usd(m) {
    if (m === null || m === undefined || m === '') return '未知';
    const n = Number(m);
    return Number.isFinite(n) ? '$' + (n / 1e6).toFixed(4) : '未知';
  }
  function ts(v) {
    if (v === null || v === undefined || v === '') return '—';
    if (typeof v === 'number') return date(v >= 1e17 ? v/1e6 : v >= 1e14 ? v/1e3 : v < 1e12 ? v * 1000 : v);
    const d = new Date(String(v));
    return isNaN(d.getTime()) ? String(v) : date(d.getTime());
  }
  function tagNode(text, cls) { return E('span', ('dtag ' + (cls || '')).trim(), text); }
  function notice(node, text, kind) {
    node.hidden = !text;
    node.className = 'dnotice' + (kind ? ' ' + kind : '');
    node.textContent = text || '';
  }
  function kvList(pairs) {
    const dl = E('dl', 'dkv');
    for (const [k, v] of pairs) {
      dl.append(E('dt', '', k));
      const dd = E('dd');
      dd.textContent = txt(v);
      dl.append(dd);
    }
    return dl;
  }
  function table(cols, rows) {
    const wrap = E('div', 'dscroll');
    const t = document.createElement('table'); t.className = 'dtbl';
    const hr = document.createElement('tr');
    for (const c of cols) { const th = document.createElement('th'); th.textContent = c; hr.append(th); }
    t.append(hr);
    for (const r of rows) {
      const tr = document.createElement('tr');
      for (const cell of r) {
        const td = document.createElement('td');
        if (cell instanceof Node) td.append(cell);
        else if (cell === null || cell === undefined || cell === '') td.textContent = '—';
        else if (typeof cell === 'object') td.textContent = JSON.stringify(cell).slice(0, 400);
        else td.textContent = String(cell);
        tr.append(td);
      }
      t.append(tr);
    }
    wrap.append(t);
    return wrap;
  }
  function autoTable(list, max) {
    if (!Array.isArray(list) || !list.length) return E('p', 'dempty', '无记录');
    const data = list.slice(0, max || 40);
    const set = new Set();
    data.forEach((o) => { if (o && typeof o === 'object') Object.keys(o).forEach((k) => set.add(k)); });
    const cols = Array.from(set);
    if (!cols.length) return E('pre', 'djson', JSON.stringify(data, null, 1));
    return table(cols, data.map((o) => cols.map((k) => (o && typeof o === 'object' ? o[k] : ''))));
  }
  function jblock(value) {
    const pre = E('pre', 'djson');
    pre.textContent = JSON.stringify(value, null, 1);
    return pre;
  }
  function card(title, body) {
    const art = E('article');
    const h = E('div', 'sectiontitle');
    h.append(E('h2', '', title));
    art.append(h, body);
    return art;
  }

  // ------------------------------------------------------------------ 概览
  async function loadDash() {
    const d = await api('dashboard/overview');
    const sv = d.service || {};
    badge(byid('dashService'), sv.state === 'active' ? '调度器运行中' : sv.state === 'inactive' ? '调度器已停止' : '调度器状态异常',
      sv.state === 'active' ? 'good' : 'bad');
    const dis = d.dispatch || {};
    badge(byid('dashFresh'),d.freshness.label,d.freshness.state==='fresh'?'good':'warn');
    const blocked=dis.hold||!dis.endpoint_supported||!dis.client_ready;
    const missing=[];
    if(!dis.key_ready)missing.push('上游密钥未就绪');
    if(!dis.endpoint_supported)missing.push('请使用支持的 Pirten 上游地址');
    if(!dis.client_ready)missing.push('官方客户端未就绪');
    if(dis.hold)missing.push('上游暂停');
    byid('dashHeadline').textContent = sv.state !== 'active' ? '调度器不可用' :
      !dis.enabled ? '真实派工已关闭' : !dis.key_ready ? '派工开关已开启 · 上游密钥未就绪' :
      blocked ? '派工开关已开启 · 尚不可派工' : dis.auto_start ? '派工开关已开启 · 自动启动已开启' : '派工开关已开启 · 派工条件已就绪（仍需逐次确认）';
    byid('dashExplain').textContent = sv.state !== 'active' ? '请检查本机调度服务。' :
      !dis.enabled ? '已停止派工和后续模型请求。' :
      (missing.length ? missing.join('、') + '。' : '请按任务核对文件和目的地。') +
      (dis.auto_start ? '仅在你明确选择 Relay 后，通过校验的公开计划可由主控直接启动，其它派工仍需逐次确认。' : '仅在你明确指定 Relay 并批准本次材料后才派工。');

    const m = byid('dashMetrics'); clear(m);
    const con = d.concurrency || {};
    const mk = (label, value, sub, warn) => {
      const box = E('div', 'metric');
      const dot = E('span', 'dot', label);
      const strong = E('strong', '', value);
      box.append(dot,strong);
      if (sub) box.append(E('small', '', sub));
      if (warn) strong.classList.add('dwarn');
      m.append(box);
    };
    mk('可用并发', con.available === null || con.available === undefined ? '未知' : nfmt(con.available),
      '本机 ' + (con.local_limit === null || con.local_limit === undefined ? '等待读取' : nfmt(con.local_limit)) + ' · 执行 ' + nfmt(con.running) + ' · 排队 ' + nfmt(con.queued));
    const tu = (d.today || {}).usage || {};
    mk('今日已知 Token', tu.requests&&!tu.with_usage?'未知':nfmt(tu.total_tokens), '覆盖 ' + (tu.coverage || '0/0'));
    const tc = (d.today || {}).cost || {};
    mk('今日确认实耗', usd(tc.charged_micros), '未知 ' + nfmt((d.today || {}).unknown_count) + ' 笔');
    mk('待办', nfmt(d.counts && d.counts.main_review) + ' / ' + nfmt(d.counts && d.counts.human_decision),
      '主控复核 / 本人决定');

    const dd = byid('dashDispatch'); clear(dd);
    dd.append(kvList([
      ['派工开关', dis.enabled ? '已开启' : '已关闭'],
      ['上游密钥', dis.key_ready ? '已就绪' : '未就绪'],
      ['上游地址', dis.endpoint_supported?'已支持':'不支持此地址'],
      ['官方客户端', dis.client_ready?'已验证':'等待兼容性验证'],
      ['上游暂停', dis.hold?dis.hold.code:'无'],
      ['本机并发上限', dis.local_limit === null || dis.local_limit === undefined ? '等待读取' : (dis.follow_platform ? '按当前授权 ' + nfmt(dis.local_limit) : nfmt(dis.local_limit))],
      ['自动跟随平台授权', dis.follow_platform ? '已开启' : '已关闭'],
      ['计划自动启动', dis.auto_start ? '已开启' : '已关闭'],
      ['新线程能力检查', dis.ability_check ? '已开启（每线程 1 次真实调用）' : '已关闭'],
      ['平台授权并发', con.authorized_limit === null ? '未知' : nfmt(con.authorized_limit)],
      ['平台进行中', con.in_progress === null ? '未知' : nfmt(con.in_progress)],
      ['本机执行 / 排队', nfmt(con.running) + ' / ' + nfmt(con.queued)],
      ['账户快照', (d.freshness || {}).label || '未知'],
      ['默认执行器', (d.default_executor || {}).label || '沿用主控默认设置'],
    ]));
    const note = E('p', 'dsub', (d.default_executor || {}).note || '');
    dd.append(note);
    if(dis.hold){
      const btn=E('button','','已核对原因，解除暂停');
      btn.disabled=dis.hold.review_after>d.generated_at;
      btn.onclick=async()=>{
        if (!confirm('确认已处理该故障并恢复排队任务？不会重放失败的请求。'))return;
        try{await api('dashboard/resume',{error_id:dis.hold.error_id});await loadDash();}
        catch(err){toast(err.message,true);}
      };
      dd.append(E('p','dsub','最早可解除时间 '+ts(dis.hold.review_after)+' · '+dis.hold.error_id),btn);
    }

    const control = d.controller || {};
    const sample = control.monitor;
    const failures = control.http_503 || {};
    const stats = byid('controllerStats'); clear(stats);
    byid('controllerSource').textContent = sample ? '最近导入 · ' + sample.run + ' · ' + ts(sample.recorded) : '用量未导入';
    const number = x => Number.isSafeInteger(x) ? nfmt(x) : '未知';
    const rows = [
      ['最近上游请求', (control.last_http ? 'HTTP ' + control.last_http : '状态未知') + (control.last_at ? ' · ' + ts(control.last_at) : '')],
      ['历史 503 请求 / 执行段 / 任务', [failures.requests, failures.sessions, failures.tasks].map(number).join(' / ')],
      ['当前 503 重试已用 / 上限', number(failures.used) + ' / ' + number(failures.budget)],
      ['已答复核 / 最长响应时间', number(control.reviews) + ' / ' + (control.longest_seconds == null ? '未知' : number(control.longest_seconds) + ' 秒')],
    ];
    if (sample) rows.push(
      ['监控请求 / 输出 Token', number(sample.requests) + ' / ' + number(sample.output_tokens)],
      ['输入 / 未命中 Token', number(sample.input_tokens) + ' / ' + number(sample.input_tokens - sample.cached_input_tokens)],
      ['缓存读取 / 写入 Token', number(sample.cached_input_tokens) + ' / ' + number(sample.cache_write_input_tokens)],
    );
    stats.append(kvList(rows));
    const dt = byid('dashToday'); clear(dt);
    const today = d.today || {};
    dt.append(kvList([
      ['日期', today.date || '—'],
      ['请求数', nfmt(today.requests)],
      ['用量覆盖', (tu.coverage || '0/0')],
      ['输入 / 输出 Token', tu.requests&&!tu.with_usage?'未知':nfmt(tu.input_tokens) + ' / ' + nfmt(tu.output_tokens)],
      ['缓存输入 Token', tu.cached_input_tokens === null ? '未知' : nfmt(tu.cached_input_tokens)],
      ['估算 / 实耗', usd(tc.estimated_micros) + ' / ' + usd(tc.charged_micros)],
      ['未知费用笔数', nfmt(tc.unknown_count)],
      ['待主控复核', nfmt(d.counts && d.counts.main_review)],
      ['需本人决定', nfmt(d.counts && d.counts.human_decision)],
      ['待授权', nfmt(d.counts && d.counts.pending_consent)],
      ['安全拦截', nfmt(d.counts && d.counts.safety_blocked)],
      ['故障', nfmt(d.counts && d.counts.open_errors)],
    ]));

    const ds = byid('dashScope'); clear(ds);
    const scope = (d.default_executor || {}).selected_scope;
    if (!scope) ds.append(E('p', 'dsub', '当前没有生效或待批的授权范围。'));
    else ds.append(kvList([
      ['授权', scope.consent_id],
      ['状态', scope.status],
      ['仓库', scope.repo],
      ['路径', Array.isArray(scope.paths) ? scope.paths.join('、') : txt(scope.paths)],
      ['任务', Array.isArray(scope.tasks) ? scope.tasks.map(t=>t.name||t).join('、') : txt(scope.tasks)],
      ['目的地', [scope.destination?.api_base_url,scope.destination?.model].filter(Boolean).join(' · ')],
      ['含视觉外发', scope.vision ? '是（需逐项确认）' : '否'],
    ]));

    const da = byid('dashAnomalies'); clear(da);
    const anomalies = d.recent_anomalies || [];
    if (!anomalies.length) da.append(E('p', 'dempty', '暂无未解决异常。'));
    else da.append(autoTable(anomalies, 5));
  }

  // ------------------------------------------------------------------ 平台账号
  const ACCOUNT_ERRORS = {
    needs_interactive_login: '登录已失效，自动获取已暂停。请在专用浏览器重新登录，再点「立即获取」恢复。',
    page_not_verified: '账号页未通过验证，请稍后重试。',
    timeout: '获取超时，请稍后重试。',
    unavailable: '专用浏览器暂时无法使用。',
    interrupted: '上次获取被中断，请重试。',
    invalid_snapshot: '账号数据无效，请重试。',
    failed: '获取失败，请稍后重试。',
  };
  const ACCOUNT_MINUTES = [0, 1, 5, 15, 30, 60];
  let accountSync = null;
  let accountLoading = false;
  let accountActing = false;
  let accountDirty = false;
  let accountPoll = 0;
  let accountEpoch = 0;

  function accountActive(d) { return !!d && (d.state === 'queued' || d.state === 'running'); }
  function accountStopPoll() { if (accountPoll) { clearTimeout(accountPoll); accountPoll = 0; } }
  function accountStartPoll() {
    if (accountPoll) return;
    accountPoll = setTimeout(async () => {
      accountPoll = 0;
      if (pageOf() !== 'dash' || byid('shell').hidden) return;
      if (accountLoading || accountActing) { accountStartPoll(); return; }
      await loadAccount();
      if (accountActive(accountSync)) accountStartPoll();
    }, 1500);
  }
  function accountControls() {
    const busy = accountLoading || accountActing;
    byid('accountRefresh').disabled = busy || accountActive(accountSync);
    byid('accountSave').disabled = busy || !accountSync || !accountDirty;
    byid('accountAuto').disabled = accountActing || !accountSync;
    byid('judgmentAuto').disabled = accountActing || !accountSync;
  }
  function accountSetAuto(v) {
    const s = String(v);
    if (ACCOUNT_MINUTES.some((n) => String(n) === s)) byid('accountAuto').value = s;
  }
  function accountJudgmentValue(d) {
    const v = d && d.judgment_minutes;
    return (Number.isInteger(v) && ACCOUNT_MINUTES.includes(v)) ? v : 5;
  }
  function accountSetJudgment(v) {
    const s = String(v);
    if (ACCOUNT_MINUTES.some((n) => String(n) === s)) byid('judgmentAuto').value = s;
  }
  function accountDirtyNow() {
    if (!accountSync) return false;
    return Number(byid('accountAuto').value) !== Number(accountSync.auto_minutes) ||
      Number(byid('judgmentAuto').value) !== Number(accountJudgmentValue(accountSync));
  }
  function accountCell(label, value, sub) {
    const box = E('div');
    box.append(E('small', '', label), E('b', '', value));
    if (sub) box.append(E('small', '', sub));
    return box;
  }
  function renderAccount() {
    const d = accountSync || {};
    const last = d.last_success && typeof d.last_success === 'object' ? d.last_success : null;
    let bt = '未获取', bc = '';
    if (d.state === 'queued') { bt = '已排队'; bc = 'warn'; }
    else if (d.state === 'running') { bt = '获取中'; bc = 'warn'; }
    else if (d.state === 'failed') { bt = '获取失败'; bc = 'bad'; }
    else if (last) { bt = d.fresh ? '数据有效' : '数据已过期'; bc = d.fresh ? 'good' : 'warn'; }
    badge(byid('accountBadge'), bt, bc);

    const box = byid('accountStats'); clear(box);
    if (last) {
      box.append(
        accountCell('授权并发 / 最高档', nfmt(last.limit) + ' / ' + nfmt(last.max_limit), d.fresh ? '平台当前允许 ' + nfmt(last.limit) + ' 并发' : '历史样本，暂停依赖此数据的派工'),
        accountCell('进行中', nfmt(last.in_progress), '按平台会话数统计'),
        accountCell('通过率', last.pass_rate === null || last.pass_rate === undefined || last.pass_rate === '' ? '统计中' : String(last.pass_rate),
          last.threshold_percent === null || last.threshold_percent === undefined ? '' : '门槛 ' + txt(last.threshold_percent) + '%'),
        accountCell('已判会话', nfmt(last.judged), '合格 ' + nfmt(last.passed) + ' · 未通过 ' + nfmt(last.failed)),
      );
    } else {
      for (const label of ['授权并发 / 最高档', '进行中', '通过率', '已判会话']) box.append(accountCell(label, '—', ''));
    }

    const bits = [];
    if (last && last.observed_at) bits.push('采集于 ' + ts(last.observed_at));
    if (last && last.next_review !== null && last.next_review !== undefined) bits.push('距评估 ' + nfmt(last.next_review) + ' 条');
    if (last?.effective_tier) bits.push(last.inherited ? '首检前继承权益' : '平台档位 ' + last.effective_tier);
    if (d.failure_stage) bits.push('读取阶段 ' + d.failure_stage);
    if (last && !d.fresh) bits.push('历史数据，不用于调度');
    if (d.last_attempt && d.state==='failed') bits.push('上次尝试 ' + ts(d.last_attempt));
    if (d.next_at) bits.push('下次定时 ' + ts(d.next_at));
    if (d.retry_at) bits.push('可再次获取时间 ' + ts(d.retry_at));
    byid('accountMeta').textContent = bits.length ? bits.join(' · ') : '尚未获取账号数据。';

    const jv = judgmentAccountView(accountSync);
    const jm = byid('judgmentMeta'), jn = byid('judgmentNotice');
    if (jv) {
      jm.textContent = jv.text;
      notice(jn, jv.errorText, 'bad');
    } else {
      jm.textContent = '尚未读取判卷设置。';
      notice(jn, '', '');
    }

    const an = byid('accountNotice');
    if (d.state === 'queued') notice(an, '已提交获取，等待专用浏览器处理。', '');
    else if (d.state === 'running') notice(an, '正在通过专用浏览器获取，请稍候。', '');
    else if (d.error_code) notice(an, ACCOUNT_ERRORS[d.error_code] || ACCOUNT_ERRORS.failed, 'bad');
    else if (d.state === 'failed') notice(an, ACCOUNT_ERRORS.failed, 'bad');
    else if (last && !d.fresh) notice(an, '账号快照已过期，请重新获取。', '');
    else notice(an, '', '');
    accountControls();
  }
  function accountRefreshOverview() {
    if (pageOf() !== 'dash' || byid('shell').hidden) return;
    refresh();
  }
  async function loadAccount() {
    if (accountLoading || accountActing) return;
    const ep = accountEpoch;
    const wasActive = accountActive(accountSync);
    accountLoading = true; accountControls();
    try {
      const r = await api('account-sync');
      if (ep !== accountEpoch) return;
      if (accountDirty && accountSync && accountSync.version !== r.version) {
        accountDirty = false;
        toast('其他窗口已更改获取频率，已重新加载。', true);
      }
      accountSync = r;
      if (!accountDirty) {
        accountSetAuto(r.auto_minutes);
        accountSetJudgment(accountJudgmentValue(r));
      }
      renderAccount();
      if (accountActive(r)) accountStartPoll();
      else if (wasActive) accountRefreshOverview();
    } catch (e) {
      if (ep === accountEpoch) notice(byid('accountNotice'), '平台账号状态暂时无法读取：' + (e.message || e), 'bad');
    } finally {
      accountLoading = false;
      if (ep === accountEpoch) accountControls();
    }
  }
  async function accountRefreshNow() {
    if (accountLoading || accountActing) return;
    const ep = accountEpoch;
    accountActing = true; accountControls();
    try {
      const r = await api('account-sync/refresh', {});
      if (ep !== accountEpoch) return;
      if (accountDirty && accountSync && accountSync.version !== r.version) {
        accountDirty = false;
        toast('其他窗口已更改获取频率，已重新加载。', true);
      }
      accountSync = r;
      if (!accountDirty) {
        accountSetAuto(r.auto_minutes);
        accountSetJudgment(accountJudgmentValue(r));
      }
      renderAccount();
      if (accountActive(r)) accountStartPoll();
      else accountRefreshOverview();
      toast(accountActive(r) ? '已提交账号获取' : '60 秒内使用上次结果，请稍后再试。');
    } catch (e) { if (ep === accountEpoch) toast(e.message || '获取失败', true); }
    finally { accountActing = false; if (ep === accountEpoch) accountControls(); }
  }
  async function accountSaveNow() {
    if (accountLoading || accountActing || !accountSync) return;
    const minutes = Number(byid('accountAuto').value);
    const judgment = Number(byid('judgmentAuto').value);
    if (!ACCOUNT_MINUTES.includes(minutes)) { toast('定时频率无效', true); return; }
    if (!ACCOUNT_MINUTES.includes(judgment)) { toast('判卷回查频率无效', true); return; }
    const ep = accountEpoch;
    accountActing = true; accountControls();
    try {
      const r = await api('account-sync/settings', { auto_minutes: minutes, judgment_minutes: judgment, version: accountSync.version });
      if (ep !== accountEpoch) return;
      accountSync = r;
      accountDirty = false;
      accountSetAuto(r.auto_minutes);
      accountSetJudgment(accountJudgmentValue(r));
      renderAccount();
      if (accountActive(r) || [r.next_at, r.judgment_next_at].some(t => t && t <= Date.now()/1000)) accountStartPoll();
      toast('定时获取与判卷回查频率已保存');
    } catch (e) { if (ep === accountEpoch) toast(e.message || '保存失败', true); }
    finally { accountActing = false; if (ep === accountEpoch) accountControls(); }
  }

  // ------------------------------------------------------------------ 额度
  async function loadQuota() {
    const q = await api('dashboard/quota');
    const v = q.view || {};
    badge(byid('quotaBadge'), '仅统计 · 不授予授权', '');
    badge(byid('quotaLocalBadge'), q.local ? '本机估算' : '未知', q.local ? '' : 'warn');
    const active = q.freshness?.state === 'fresh' && q.observed?.authorization_status === 'active';
    badge(byid('quotaAccountBadge'), active ? '生效中' : '当前授权待核实', active ? 'good' : 'warn');

    const ql = byid('quotaLocal'); clear(ql);
    const lu = (q.local && q.local.usage) || {};
    ql.append(kvList([
      ['今日请求', nfmt(q.local && q.local.requests)],
      ['用量覆盖', lu.coverage || '0/0'],
      ['输入 / 输出 Token', nfmt(lu.input_tokens) + ' / ' + nfmt(lu.output_tokens)],
      ['缓存输入 Token', lu.cached_input_tokens === null ? '未知' : nfmt(lu.cached_input_tokens)],
      ['估算费用', usd(q.local && q.local.estimated_micros)],
      ['已确认实耗', usd(q.local && q.local.charged_micros)],
      ['未知费用笔数', nfmt(q.local && q.local.unknown_count)],
      ['单价配置', q.view && q.view.advisory ? '仅本机估算，可能未配置' : '—'],
    ]));
    ql.append(E('p', 'dsub', '本机估算不是平台授权，也不会抬升平台额度。'));

    const qa = byid('quotaAccount'); clear(qa);
    const observed = q.observed || {};
    const cents = n => Number.isSafeInteger(n) ? '$' + (n / 100).toFixed(2) : '未知';
    const tier = observed.inherited ? '首检前继承' : observed.effective_tier === 'new' ? '首检前' : observed.effective_tier || '未知';
    qa.append(kvList([
      ['采样时间', ts(observed.observed_at)],
      ['生效授权', active ? tier : '待核实'],
      ['在途 / 并发上限', nfmt(observed.in_progress) + ' / ' + nfmt(observed.limit)],
      ['近 50 条合格 / 已判', nfmt(observed.window_passed) + ' / ' + nfmt(observed.window_judged)],
      ['累计通过率', observed.pass_rate || '未知'],
      ['当期额度', cents(observed.amount_cents)],
      ['账户累计费用', usd(observed.lifetime_cost_micros)],
      [observed.inherited ? '本地估算剩余上界（预占前）' : '当期余额', cents(observed.current_period_balance_cents)],
      ['在途预占', cents(q.admission?.reserved_cents)],
      ['待结算', cents(q.admission?.pending_cents)],
      ['本地可用估算', cents(q.admission?.available_cents)],
      ['准入检查', q.admission?.usable ? (q.admission.available_cents > 0 ? '余额已核实' : '余额不足') : (q.admission?.reason || '未知')],
      ['手动对账时间', ts(v.statement_observed_at)],
    ]));
    if (q.admission?.pre_review?.due) qa.append(E('p','dnotice warn','本地预审提醒已达 80%，平台复核状态以账户为准。'));
    if (!active || !q.admission?.usable || observed.current_period_balance_cents == null) {
      qa.append(E('p','dnotice warn','授权、余额或时间未核实，保留历史统计，等待新样本。'));
    } else if (observed.inherited) {
      qa.append(E('p','dsub','按首检前继承额度减去累计费用估算。派工还会核对在途预占与待结算金额。'));
    }
    const qu = byid('quotaUpgrade'); clear(qu);
    const rules = q.rules || {};
    const state = {verified:'已核对', changed:'规则变更，待复核', unknown_layout:'新版布局待适配', unavailable:'暂时不可读'};
    qu.append(E('p','dsub','官方文档 · ' + (state[rules.state] || '尚未采样') + ' · ' + ts(rules.checked_at)));
    if (rules.changes?.length) qu.append(table(['变化字段','原值','观测值'],rules.changes.map(r=>[r.path,r.before,r.after])));
    qu.append(table(['档位','评估条件','参考并发','额度与复核'],[
      ['首检前','前四次合格逐级上调，10 判且 ≥80% 解锁末阶','起步 2，≥95% 时 5 / 10 判为 4 / 8，低于 60% 为 1','$25 → 45 → 70 → 95 → 120 → 200'],
      ['S','≥95% · 复杂工程','32','每 $600'],['A','≥90% · 功能、修复与运维','16，≥95% 为 32','每 $500'],
      ['B','轻量开发','≥80% 为 8，≥60% 为 4，其余 2','首次 $600，每 $300'],
      ['C','受限或普通质量未达标','通常 1，符合条件的基础池最高 8','仅明确获准的基础池不限额'],
    ]));
    qu.append(E('p','dsub','近 50 条有效会话按任务去重，平台同时考虑工程质量。跨日累计，80% 预审。滚动缓冲上限 $80，未获准时按零计算。复核期间暂停交付。'));
    const inp = byid('quotaInput');
    if(!byid('quotaChange').textContent.includes('未导入'))inp.value=q.statement?.current?JSON.stringify(q.statement.current,null,1):'';

    const qr = byid('quotaReconcile'); clear(qr);
    if (!q.reconciliation) qr.append(E('p', 'dempty', '尚未导入手动统计，暂无对账结果。'));
    else qr.append(jblock(q.reconciliation));

    const qn = byid('quotaNotes'); clear(qn);
    for (const n of (q.notes || [])) qn.append(E('li', '', n));
    qn.append(E('li','','金额以百万分之一美元录入。试用期请填 gross_micros、released_micros、held_micros。正式日额填 quota_type 为 daily，period 为北京时间 YYYY-MM-DD，并填写日额上限、当日实耗与预占。'));
    if(q.statement_schema)qn.append(E('li','','可用字段 '+q.statement_schema.fields.join('、')));
  }

  // ------------------------------------------------------------------ 统计
  async function loadStats() {
    const qs = new URLSearchParams();
    qs.set('q', st.q); qs.set('page', String(st.page)); qs.set('size', String(st.size));
    if (st.day) qs.set('day', st.day);
    const d = await api('dashboard/sessions?' + qs.toString());
    badge(byid('statsCount'), d.total + ' 条 · 第 ' + d.page + ' / ' + d.pages + ' 页', '');
    const days = byid('statsDays'); clear(days);
    if (!d.days || !d.days.length) days.append(E('p', 'dempty', '暂无按日汇总。'));
    else {
      const rows = d.days.map((b) => {
        const bdn = E('button', 'dback', b.day);
        bdn.type = 'button';
        bdn.onclick = () => { st.day = b.day; st.page = 1; byid('statsDay').value = b.day; loadStats(); };
        return [bdn, b.sessions, b.requests, nfmt(b.tokens), b.no_usage, b.unknown, b.errors];
      });
      days.append(table(['日期', '会话', '请求', 'Token', '无用量', '未知', '错误'], rows));
    }
    const list = byid('statsList'); clear(list);
    if (!d.sessions || !d.sessions.length) list.append(E('p', 'dempty', '没有匹配的会话。'));
    else {
      const box = E('div', 'dlist');
      for (const s of d.sessions) {
        const it = E('div', 'ditem');
        const meta = E('div', 'dmeta');
        meta.append(E('code', '', String(s.session_id || '').slice(0, 48)));
        meta.append(tagNode(s.state || '未知', /fail|block/.test(s.state) ? 'bad' : (s.state === 'done' ? 'good' : '')));
        meta.append(E('small', '', (s.run || '') + (s.task ? ' · ' + s.task : '')));
        const btn = E('button', 'dback', '详情 →');
        btn.type = 'button';
        btn.onclick = () => { st.detailId = s.session_id; loadDetail(s.session_id); };
        meta.append(btn);
        it.append(meta);
        const usage = s.usage || {};
        it.append(E('p', '', '开始 ' + ts(s.started_at || s.recorded_at) + ' · 请求 ' + (s.requests || 0) +
          ' · token ' + nfmt(usage.total_tokens) + ' · 错误 ' + (s.errors || 0) +
          ' · 本地主控 ' + ((s.auto || {}).delivered || 0) + '/' + ((s.auto || {}).expected || 2) +
          ' · 真人回复 ' + (s.human_replies || 0)));
        const jv = judgmentSyncView(s.judgment_sync);
        if (jv) {
          const line = E('p', 'djudge');
          line.append(tagNode('平台判卷 · ' + jv.stateLabel, jv.tone));
          line.append(E('span', '', ' ' + judgmentListText(jv)));
          it.append(line);
        } else if (s.judgment) {
          it.append(E('p', '', '历史判定 ' + [s.judgment.result, s.judgment.reason].filter(Boolean).join(' · ')));
        }
        const rv = reasoningIntegrityView(s.reasoning_integrity);
        const rline = E('p', 'djudge');
        rline.append(tagNode('推理引用 · ' + rv.stateLabel, rv.tone));
        rline.append(E('span', '', ' ' + reasoningIntegrityCountsText(rv)));
        it.append(rline);
        const av = assessmentView(s.assessment);
        if (av) {
          const line = E('p', 'djudge');
          line.append(tagNode('能力检查 · ' + av.gradeLabel, av.gradeTone));
          line.append(E('span', '', ' ' + assessmentListText(av)));
          it.append(line);
        }
        box.append(it);
      }
      list.append(box);
      const opened = d.sessions.find(row => row.session_id === st.detailId);
      if (opened && !byid('statsDetail').hidden &&
          JSON.stringify([opened.judgment_sync || null, opened.assessment || null,
            opened.reasoning_integrity || null]) !== st.detailVerdict) {
        await loadDetail(st.detailId, false);
      }
    }
    const pg = byid('statsPager'); clear(pg);
    const prev = E('button', '', '上一页'); prev.type = 'button'; prev.disabled = d.page <= 1;
    prev.onclick = () => { st.page = Math.max(1, d.page - 1); loadStats(); };
    const next = E('button', '', '下一页'); next.type = 'button'; next.disabled = d.page >= d.pages;
    next.onclick = () => { st.page = Math.min(d.pages, d.page + 1); loadStats(); };
    pg.append(prev, E('span', '', '第 ' + d.page + ' / ' + d.pages + ' 页 · 共 ' + d.total + ' 条'), next);
  }

  // ---- redaction-helpers:start ----
  // meta.redactions 只用于展示计数：方向与规则类别都走固定白名单，
  // 不遍历未知 key，也不回显任何原文或附加字段。
  const REDACTION_DIRECTIONS = Object.freeze([
    ['request', '发送前过滤'],
    ['response', '回复处理'],
  ]);
  const REDACTION_RULES = Object.freeze([
    ['pii_phone', '电话号码'],
    ['pii_email', '邮箱'],
    ['pii_national_id', '证件号'],
    ['credential', '凭据'],
    ['bearer_token', 'Bearer 令牌'],
    ['signed_url', '签名链接'],
    ['secret_token', '密钥令牌'],
    ['private_key', '私钥'],
    ['private_label', '保密标记'],
  ]);

  function readMeta(raw) {
    if (typeof raw === 'string') {
      try { raw = JSON.parse(raw); } catch (_) { return null; }
    }
    return raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : null;
  }

  function redactionSummary(requests) {
    if (!Array.isArray(requests)) return null;
    const sums = new Map();
    let hitRequests = 0;
    for (const req of requests) {
      const red = readMeta(readMeta(req?.meta)?.redactions);
      if (!red) continue;
      let hit = false;
      for (const [dir] of REDACTION_DIRECTIONS) {
        const bucket = readMeta(red[dir]);
        if (!bucket) continue;
        for (const [rule] of REDACTION_RULES) {
          const count = bucket[rule];
          if (!Number.isSafeInteger(count) || count <= 0) continue;
          const key = dir + '|' + rule;
          const total = (sums.get(key) || 0) + count;
          if (!Number.isSafeInteger(total)) continue;
          sums.set(key, total);
          hit = true;
        }
      }
      if (hit) hitRequests++;
    }
    if (!hitRequests) return null;
    const rows = [];
    for (const [dir, dirLabel] of REDACTION_DIRECTIONS) {
      for (const [rule, label] of REDACTION_RULES) {
        const count = sums.get(dir + '|' + rule);
        if (count) rows.push({dir, dirLabel, label, count});
      }
    }
    return {rows, hitRequests, shown: requests.length};
  }

  function redactionSummaryText(summary) {
    if (!summary) return '';
    return '本页 ' + summary.shown + ' 条请求中有 ' + summary.hitRequests +
      ' 条触发脱敏。同一内容多次处理会分别计数。';
  }

  function redactionSafeRequests(requests) {
    // 原始统计不进通用表格。无法解析的元数据也不直接显示。
    return requests.map(req => {
      if (!req || typeof req !== 'object' || Array.isArray(req)) return {};
      if (req.meta == null) return req;
      const value = readMeta(req.meta);
      if (!value) return {...req, meta: null};
      if (!Object.hasOwn(value, 'redactions')) return req;
      const {redactions, ...rest} = value;
      return {...req, meta: typeof req.meta === 'string' ? JSON.stringify(rest) : rest};
    });
  }

  function redactionSection(requests) {
    const summary = redactionSummary(requests);
    if (!summary) return null;
    const box = E('div', 'ditem');
    box.append(E('h3', '', '脱敏统计'));
    box.append(E('p', 'dsub', redactionSummaryText(summary)));
    box.append(table(['方向', '类别', '次数'], summary.rows.map((r) => [r.dirLabel, r.label, nfmt(r.count)])));
    return box;
  }
  // ---- redaction-helpers:end ----

  // ---- retention-helpers:start ----
  // 24 小时冷静期只读展示：只认约定三字段，未知值不显示原文。
  const RETENTION_STATES = ['active', 'retained', 'expired', 'cleanup_pending', 'unavailable'];
  const RETENTION_LABELS = {
    active: {state: '进行中 · 尚未起算', note: '会话结束后开始计算 24 小时。'},
    retained: {state: '保留中', note: '容器已停止，不会自动续跑或重发请求。'},
    expired: {state: '已过期', note: '临时资源已清理，工作文件和用量记录仍保留。'},
    cleanup_pending: {state: '待清理', note: '已停止读取原线程，等待回收临时资源。'},
    unavailable: {state: '暂不可用', note: '暂时无法确认原线程记录是否可用。'},
  };

  function retentionView(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const state = RETENTION_STATES.includes(raw.state) ? raw.state : 'unavailable';
    const stamp = raw.expires_at;
    const expiresAt = (Number.isInteger(stamp) && stamp >= 0 && stamp <= 253402300799) ? stamp : null;
    const hasHistory = state === 'retained' && raw.has_history === true;
    const label = RETENTION_LABELS[state];
    let expiresText = '—';
    if (state === 'active') expiresText = '尚未起算';
    else if (state !== 'unavailable' && expiresAt !== null) expiresText = ts(expiresAt);
    const historyText = state === 'active' ? '待封存' : state === 'unavailable' ? '未知' :
      state === 'cleanup_pending' ? '已停止读取' : (hasHistory ? '已保留' : '未保留');
    return {state, stateLabel: label.state, expiresAt, expiresText, hasHistory, historyText, note: label.note};
  }

  function retentionSection(raw) {
    const view = retentionView(raw);
    if (!view) return null;
    const box = E('div', 'ditem');
    box.append(E('h3', '', '24 小时冷静期'));
    box.append(kvList([
      ['状态', view.stateLabel],
      ['到期时刻', view.expiresText],
      ['原线程记录', view.historyText],
    ]));
    if (view.note) box.append(E('p', 'dsub', view.note));
    return box;
  }
  // ---- retention-helpers:end ----

  // ---- judgment-helpers:start ----
  // 只读取约定的判卷字段，平台处理阶段独立于本机容器的冷静期。
  const JUDGMENT_STATE_LABELS = Object.freeze({
    pending: ['待判', 'warn'],
    unmatched: ['暂未找到', 'warn'],
    ambiguous: ['待核对', 'warn'],
    error: ['查询失败', 'bad'],
    expired: ['超过回查期', ''],
    passed: ['合格', 'good'],
    failed: ['未通过', 'bad'],
    excluded: ['不计入', ''],
  });
  const JUDGMENT_ERRORS = Object.freeze({
    detail_unavailable: '本次未能核实平台判卷明细，已保留原有结果。',
    needs_interactive_login: '登录已失效，判卷回查已暂停。请在专用浏览器重新登录，再点「立即获取」恢复。',
    failed: '判卷查询失败，已保留原有结果。',
  });
  const JUDGMENT_PHASES = Object.freeze({
    check: '请检查', cooling: '冷静期内', confirmation: '待确认', unused: '不予采用',
    delivered: '已交付', confirmed: '已确认',
  });
  const JUDGMENT_REASON_ADVICE = Object.freeze({
    '思考设置或回复信息不完整': '处理建议　先核对思考设置和原始历史。引用损坏时不要续接该线程。',
  });

  function judgmentReasonAdvice(reason) {
    if (typeof reason !== 'string') return '';
    const key = reason.trim();
    return Object.hasOwn(JUDGMENT_REASON_ADVICE, key) ? JUDGMENT_REASON_ADVICE[key] : '';
  }

  function judgmentSyncView(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    if (typeof raw.state !== 'string' || !Object.hasOwn(JUDGMENT_STATE_LABELS, raw.state)) return null;
    const meta = JUDGMENT_STATE_LABELS[raw.state];
    const intOrNull = (v) => (Number.isInteger(v) && v >= 0) ? v : null;
    return {
      state: raw.state,
      stateLabel: meta[0],
      tone: meta[1],
      checked_at: intOrNull(raw.checked_at),
      recorded_at: intOrNull(raw.recorded_at),
      settled_at: intOrNull(raw.settled_at),
      phase: typeof raw.phase === 'string' && Object.hasOwn(JUDGMENT_PHASES, raw.phase)
        ? JUDGMENT_PHASES[raw.phase] : '',
      user_turns: intOrNull(raw.user_turns),
      assistant_turns: intOrNull(raw.assistant_turns),
      match: ['minute_turns', 'settlement_turns'].includes(raw.match) ? raw.match : null,
      reason: typeof raw.reason === 'string' ? raw.reason.slice(0, 200) : '',
    };
  }

  function judgmentCountsText(v) {
    return '平台用户轮数 ' + (v.user_turns === null ? '未知' : v.user_turns) +
      ' · 平台助手轮数 ' + (v.assistant_turns === null ? '未知' : v.assistant_turns);
  }

  function judgmentMatchText(v) {
    if (v.match === 'settlement_turns') return '按录制与结算分钟、用户和助手轮数唯一匹配';
    return v.match === 'minute_turns' ? '按录制分钟与轮数唯一匹配' : '尚未匹配到唯一记录';
  }

  function judgmentListText(v) {
    const bits = [];
    if (v.phase) bits.push(v.phase);
    if (v.match) bits.push(judgmentCountsText(v));
    if (v.state === 'ambiguous') bits.push('录制时间和轮数有重复');
    if (v.checked_at !== null) bits.push('查询 ' + ts(v.checked_at));
    if (v.reason) bits.push(v.reason);
    const advice = judgmentReasonAdvice(v.reason);
    if (advice) bits.push(advice);
    return bits.join(' · ');
  }

  function judgmentSection(raw, interventions) {
    const v = judgmentSyncView(raw);
    if (!v) return null;
    const itv = (interventions && typeof interventions === 'object' && !Array.isArray(interventions))
      ? interventions : {};
    const count = (x) => (Number.isInteger(x) && x >= 0) ? x : null;
    const delivered = count(itv.auto_delivered), expected = count(itv.auto_expected);
    const human = count(itv.human_replies);
    const box = E('div', 'ditem');
    box.append(E('h3', '', '平台判卷回查'));
    box.append(tagNode(v.stateLabel, v.tone));
    box.append(kvList([
      ['平台处理阶段', v.phase || '—'],
      ['平台用户轮数', v.user_turns === null ? '未知' : v.user_turns],
      ['平台助手轮数', v.assistant_turns === null ? '未知' : v.assistant_turns],
      ['匹配方式', judgmentMatchText(v)],
      ['平台录制时间', ts(v.recorded_at)],
      ['平台结算时间', ts(v.settled_at)],
      ['查询时间', ts(v.checked_at)],
      ['原因', v.reason || '—'],
      ['本地主控', (delivered === null || expected === null) ? '未知' : delivered + '/' + expected],
      ['真人回复', human === null ? '未知' : human],
    ]));
    const advice = judgmentReasonAdvice(v.reason);
    if (advice) box.append(E('p', 'dnotice', advice));
    const hint = raw.candidate;
    if (v.state === 'unmatched' && hint && [hint.recorded_at, hint.replies, hint.expected].every(Number.isSafeInteger)) {
      box.append(E('p', 'dnotice', '候选记录 ' + ts(hint.recorded_at) + ' · 助手 ' + hint.replies +
        ' 轮，本地预期 ' + hint.expected + ' 轮。录制时间早一分钟，末次推理和工具交付仅作线索，尚未确认判卷。'));
    }
    box.append(E('p', 'dsub', '平台明细未显示线程 ID。平台用户轮数与本地主控、真人回复分开统计。查询时间表示本机读取明细的时刻。'));
    return box;
  }

  function judgmentErrorText(code) {
    if (!code) return '';
    return Object.hasOwn(JUDGMENT_ERRORS, code) ? JUDGMENT_ERRORS[code] : '判卷查询异常。';
  }

  function judgmentAccountView(d) {
    if (!d || typeof d !== 'object') return null;
    const pending = (Number.isInteger(d.judgment_pending) && d.judgment_pending >= 0)
      ? d.judgment_pending : null;
    const minutes = (Number.isInteger(d.judgment_minutes) && d.judgment_minutes >= 0)
      ? d.judgment_minutes : null;
    let text = '暂时无法获取待查数量';
    if (pending === 0) text = '判卷待查 0 条 · 无任务';
    else if (pending !== null) {
      text = '判卷待查 ' + pending + ' 条';
      if (d.state === 'running' || d.state === 'queued') text += ' · 正在查询';
      else if (d.judgment_error === 'needs_interactive_login') text += ' · 登录后继续';
      else if (Number.isInteger(d.judgment_next_at) && d.judgment_next_at > 0)
        text += ' · 下一次 ' + ts(d.judgment_next_at);
      else if (minutes === 0) text += ' · 定时已关闭';
      else text += ' · 暂无下次查询时间';
    }
    const error = typeof d.judgment_error === 'string' ? d.judgment_error : '';
    return {pending, minutes, error, text, errorText: judgmentErrorText(error)};
  }
  // ---- judgment-helpers:end ----

  // ---- reasoning-helpers:start ----
  // 当前执行段推理引用的本机核对结果：只认四个约定状态和非负整数计数。
  // 这是本机核对，不是平台判卷，也不回显未知值或推理原文。
  const REASONING_INTEGRITY_STATES = Object.freeze({
    verified: ['已核对', 'good'],
    damaged: ['有损坏', 'bad'],
    unknown: ['未知', ''],
    none: ['无引用', ''],
  });

  function reasoningIntegrityView(raw) {
    const value = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
    const state = typeof value.state === 'string' &&
      Object.hasOwn(REASONING_INTEGRITY_STATES, value.state) ? value.state : 'unknown';
    const count = (v) => (Number.isSafeInteger(v) && v >= 0) ? v : null;
    const meta = REASONING_INTEGRITY_STATES[state];
    return {state: state, stateLabel: meta[0], tone: meta[1],
      items: count(value.items), invalid: count(value.invalid)};
  }

  function reasoningIntegrityCountsText(v) {
    return '引用 ' + (v.items === null ? '未知' : v.items) +
      ' 项 · 无效 ' + (v.invalid === null ? '未知' : v.invalid) + ' 项';
  }

  function reasoningIntegrityText(v) {
    return v.stateLabel + ' · ' + reasoningIntegrityCountsText(v);
  }

  function reasoningIntegritySection(raw) {
    const v = reasoningIntegrityView(raw);
    const box = E('div', 'ditem');
    box.append(E('h3', '', '推理引用本机核对'));
    box.append(tagNode(v.stateLabel, v.tone));
    box.append(kvList([
      ['状态', v.stateLabel],
      ['引用项数', v.items === null ? '未知' : v.items],
      ['无效引用', v.invalid === null ? '未知' : v.invalid],
    ]));
    const scope = raw?.scope === 'archive' ? '本机留存历史，含已续接的前段' : '当前执行段';
    box.append(E('p', 'dsub', '核对范围为' + scope + '。此处显示本机检查结果，平台判卷请看下方明细。'));
    if (v.state === 'damaged') {
      box.append(E('p', 'dnotice bad', '引用损坏，无法自动补全。请不要续接此线程，先核对原始历史。'));
    }
    return box;
  }
  // ---- reasoning-helpers:end ----

  // ---- assessment-helpers:start ----
  // 新线程首题能力检查：只接受固定枚举和非负整数，未知字段不回显。
  const ASSESSMENT_GRADES = Object.freeze({correct:['答对','good'], incorrect:['答错','warn'], invalid:['无效','']});
  const ASSESSMENT_EFFORTS = Object.freeze({auto:'自动',none:'无',minimal:'极低',low:'低',medium:'中',high:'高',xhigh:'极高',max:'最高'});
  const ASSESSMENT_PRIORITIES = Object.freeze({important:'重要',normal:'普通',simple:'简单'});
  function effortCountsText(counts) {
    if (!counts || typeof counts !== 'object' || Array.isArray(counts)) return '';
    return Object.keys(ASSESSMENT_EFFORTS)
      .filter(k => k !== 'auto' && Number.isSafeInteger(counts[k]) && counts[k] > 0)
      .map(k => k + ' × ' + counts[k]).join('、');
  }
  function assessmentView(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const grade = typeof raw.grade === 'string' && Object.prototype.hasOwnProperty.call(ASSESSMENT_GRADES, raw.grade) ? raw.grade : null;
    const effort = typeof raw.effort === 'string' && Object.prototype.hasOwnProperty.call(ASSESSMENT_EFFORTS, raw.effort) ? raw.effort : null;
    const priority = typeof raw.priority === 'string' && Object.prototype.hasOwnProperty.call(ASSESSMENT_PRIORITIES, raw.priority) ? raw.priority : null;
    const programming = Number.isSafeInteger(raw.programming_calls) && raw.programming_calls >= 0 ? raw.programming_calls : null;
    if (!grade && !effort && !priority && programming === null) return null;
    return {
      grade: grade || null,
      gradeLabel: grade ? ASSESSMENT_GRADES[grade][0] : '未记录',
      gradeTone: grade ? ASSESSMENT_GRADES[grade][1] : '',
      effort: effort || null,
      effortLabel: effort ? ASSESSMENT_EFFORTS[effort] : '未记录',
      checkWire: effortCountsText(raw.effort_counts?.assessment?.wire_effort),
      checkReported: effortCountsText(raw.effort_counts?.assessment?.reported_effort),
      workWire: effortCountsText(raw.effort_counts?.programming?.wire_effort),
      workReported: effortCountsText(raw.effort_counts?.programming?.reported_effort),
      priority: priority || null,
      priorityLabel: priority ? ASSESSMENT_PRIORITIES[priority] : '未记录',
      programming_calls: programming,
    };
  }
  function assessmentListText(v) {
    const n = v && v.programming_calls;
    return '请求档位 ' + (v?.effortLabel || '未记录') + (v?.effort ? '（' + v.effort + '）' : '') +
      (v?.workReported ? ' · 上游回报 ' + v.workReported : '') + ' · 优先级 ' + (v?.priorityLabel || '未记录') +
      ' · 开发请求 ' + (v?.programming_calls === null || v?.programming_calls === undefined ? '未记录' : n + ' 次');
  }
  function assessmentSection(raw) {
    const v = assessmentView(raw);
    if (!v) return null;
    const box = E('div', 'ditem');
    box.append(E('h3', '', '新线程首题能力检查'));
    box.append(kvList([
      ['检查结果', v.gradeLabel],
      ['编程配置', v.effort ? v.effortLabel + '（' + v.effort + '）' : '未记录'],
      ['首题发出', v.checkWire || '未记录'],
      ['首题回报', v.checkReported || '未回报'],
      ['编程发出', v.workWire || '未记录'],
      ['编程回报', v.workReported || '未回报'],
      ['优先级', v.priorityLabel],
      ['开发请求数', v.programming_calls === null ? '未记录' : String(v.programming_calls)],
    ]));
    box.append(E('p', 'dsub', '首题禁用工具。结果仅用于本线程的推理强度和分工。编程目标至少 16 轮，检测另计。'));
    box.append(E('p', 'dsub', '发出和回报按本段请求分别统计。上游可能调整档位或不回报。开发请求数跨同线程续做累计。'));
    return box;
  }
  // ---- assessment-helpers:end ----

  function detailSection(title, value, limit = 100) {
    const box = E('div', 'ditem');
    box.append(E('h3', '', title));
    if (Array.isArray(value)) box.append(autoTable(value, limit));
    else if (typeof value === 'string') box.append(E('p', '', value));
    else box.append(jblock(value));
    return box;
  }

  async function loadDetail(id, scroll = true) {
    const d = await api('dashboard/session?id=' + encodeURIComponent(id) + '&limit=200');
    if (id !== st.detailId) return;
    st.detailVerdict = JSON.stringify([d?.judgment_sync || null, d?.assessment || null,
      d?.reasoning_integrity || null]);
    const art = byid('statsDetail'); art.hidden = false;
    const body = byid('statsDetailBody'); clear(body);
    if (!d || d.found === false) {
      body.append(E('p', 'dempty', '未找到该会话。'));
      if (scroll) art.scrollIntoView({ block: 'start' });
      return;
    }
    const s = d.session || {};
    const requests = Array.isArray(d.requests) ? d.requests.slice(0, 200) : [];
    const wrap = E('div', 'dlist');
    const top = E('div', 'ditem');
    top.append(E('h3', '', '会话 ' + (s.session_id || id)));
    top.append(kvList([
      ['run / task', (s.run || '—') + ' / ' + (s.task || '—')],
      ['序号', s.ordinal === undefined || s.ordinal === null ? '—' : s.ordinal],
      ['状态', txt(s.state) + (s.reason ? ' · ' + s.reason : '')],
      ['本地 / 平台状态', txt(s.local_status) + ' / ' + (judgmentSyncView(d.judgment_sync)?.stateLabel || txt(s.platform_status))],
      ['开始 / 结束', ts(s.started_at || s.recorded_at) + ' → ' + ts(s.ended_at)],
      ...(s.judged_at ? [['判定时间', ts(s.judged_at)]] : []),
      ['模型', [...new Set(requests.map(x=>x?.model).filter(Boolean))].join('、') || '—'],
      ['执行版本',s.meta],
      ['上下文', JSON.stringify(d.context || {})],
    ]));
    const h = d.handoff || {};
    if (Object.keys(h).length) {
      const labels = {calls:'调用预警', urgent:'加强提醒', assistants:'历史轮数预警', input:'输入预警',
        warn:'平台提醒收尾', rotate_required:'平台要求交接', unknown:'平台信号未知'};
      const signals = [...new Set([...(h.handoff_reasons || []), h.handoff_status].filter(x => labels[x]))];
      top.append(E('h4','','最近一次请求与交接'),kvList([
        ['调用序号（含本次）',h.thread_calls ?? '—'], ['历史助手消息（估算）',h.history_assistants ?? '—'],
        ['输入词元（估算）',h.estimated_input ?? '—'], ['待返回工具',h.pending_tools ?? '—'],
        ['交接信号',signals.map(x=>labels[x]).join('、') || '未记录'],
      ]));
    }
    wrap.append(top);
    const retentionBox = retentionSection(d.retention);
    if (retentionBox) wrap.append(retentionBox);
    wrap.append(reasoningIntegritySection(d.reasoning_integrity));
    const judgmentBox = judgmentSection(d.judgment_sync, d.interventions);
    if (judgmentBox) wrap.append(judgmentBox);
    if (d.notices?.length) wrap.append(E('h3','','主控通知'), noticeTable(d.notices));
    const assessmentBox = assessmentSection(d.assessment);
    if (assessmentBox) wrap.append(assessmentBox);
    wrap.append(detailSection('用量', d.usage || {}));
    wrap.append(detailSection('费用', d.cost || {}));
    const redactionBox = redactionSection(requests);
    if (redactionBox) wrap.append(redactionBox);
    wrap.append(detailSection('请求', redactionSafeRequests(requests), requests.length));
    wrap.append(detailSection('时间线', d.timeline || []));
    wrap.append(detailSection('错误', d.errors || []));
    wrap.append(detailSection('费用记录', d.charges || []));
    wrap.append(detailSection('判定', d.judgments || []));
    wrap.append(detailSection('阶段与复核材料', d.stages || []));
    wrap.append(detailSection('消息', d.messages || []));
    wrap.append(detailSection('附件', d.attachments || []));
    wrap.append(detailSection('视觉调用', d.vision_calls || []));
    wrap.append(detailSection('视觉统计', d.vision_stats || {}));
    wrap.append(detailSection('提供方拆分', d.providers || []));
    wrap.append(detailSection('主控介入 / 本人回复', d.interventions || {}));
    if (d.judgment && !d.judgment_sync) wrap.append(detailSection('当前判定', d.judgment));
    body.append(wrap);
    if (scroll) art.scrollIntoView({ block: 'start' });
  }

  function downloadJson(name, data) {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }
  async function exportStats() {
    let path = 'dashboard/export';
    if (st.detailId) path += '?session_id=' + encodeURIComponent(st.detailId);
    else if(st.q) return toast('请打开指定会话详情后导出，或清空关键词按日期导出。',true);
    else if (st.day) path += '?day=' + encodeURIComponent(st.day);
    const d = await api(path);
    downloadJson('codex-relay-export-' + new Date().toISOString().slice(0, 10) + '.json', d);
    toast('已生成脱敏导出（只下载到本浏览器）');
  }

  // ------------------------------------------------------------------ 待办
  function imageEditor(c) {
    const box = E('details', 'editor');
    box.append(E('summary', '', '添加图片或遮盖敏感区域'));
    box.append(E('p', 'dsub', '选图后在预览上拖动，黑块会永久覆盖选区。重新选图可撤销。只把处理后的 JPEG 登记到本机，子会话调用识图工具时才发往已批准的视觉服务。'));
    const target = E('select');
    target.setAttribute('aria-label','图片所属任务');
    for (const t of c.tasks) target.append(new Option(t.name,t.name));
    const file = E('input'); file.type='file'; file.accept='image/jpeg,image/png,image/webp';
    file.setAttribute('aria-label','选择本机图片');
    const canvas = E('canvas'); canvas.hidden=true;
    const ctx = canvas.getContext('2d',{alpha:false});
    const send=E('button','','登记处理后的图片'); send.type='button'; send.disabled=true;
    let start = null;
    file.onchange = async () => {
      canvas.hidden=true; send.disabled=true; start=null;
      if (!file.files[0]) return;
      try {
        if (file.files[0].size>16*1024**2) throw Error('图片超过 16 MB，请先缩小文件。');
        const bmp=await createImageBitmap(file.files[0]);
        try {
          if (bmp.width*bmp.height>32000000) throw Error('图片尺寸过大，请先裁剪。');
          canvas.width=bmp.width; canvas.height=bmp.height;
          ctx.fillStyle='#fff';ctx.fillRect(0,0,canvas.width,canvas.height);
          ctx.drawImage(bmp,0,0);
        } finally { bmp.close(); }
        canvas.hidden=false;send.disabled=false;
      } catch(err) { toast(err.message,true); }
      finally { file.value=''; }
    };
    function point(ev){
      const r=canvas.getBoundingClientRect();
      return [(ev.clientX-r.left)*canvas.width/r.width,(ev.clientY-r.top)*canvas.height/r.height];
    }
    canvas.onpointerdown = ev => {
      if (start) return;
      canvas.setPointerCapture(ev.pointerId); start=point(ev);send.disabled=true;
    };
    canvas.onpointerup = ev => {
      if(!start)return;
      const [x,y]=point(ev);
      ctx.fillStyle='#000';
      ctx.fillRect(Math.floor(Math.min(x,start[0])),Math.floor(Math.min(y,start[1])),
        Math.ceil(Math.abs(x-start[0]))+1, Math.ceil(Math.abs(y-start[1]))+1);
      start=null; send.disabled=false;
    };
    canvas.onpointercancel = () => {start=null;send.disabled=false;};
    send.onclick = async () => {
      send.disabled=true;
      try {
        const image=canvas.toDataURL('image/jpeg',0.93).split(',')[1];
        if(!image || image.length>8*1024**2)throw Error('处理后的图片超过 6 MB，请先缩小。');
        await api('vision/attachment',{consent:c.consent_id,task:target.value,image});
        toast('图片已登记到本机，请核对清单后授权。');
        await loadTodos();
      } catch(err){ toast(err.message,true);send.disabled=false; }
    };
    box.append(target,file,canvas,send);return box;
  }

  function consentCard(c) {
    const item = E('div', 'ditem');
    const meta = E('div', 'dmeta');
    meta.append(E('code', '', c.consent_id));
    meta.append(tagNode(c.status === 'pending' ? '待批准' : c.status === 'approved' ? '已批准' : c.status === 'revoked' ? '已撤销' : txt(c.status),
      c.status === 'pending' ? 'warn' : c.status === 'approved' ? 'good' : 'bad'));
    item.append(meta);
    const plan = c.plan || {};
    const src = c.source || {};
    const mat = c.material || {};
    const staged = c.baseline?.source === 'bundle';
    item.append(kvList([
      ['申请时间', ts(c.created_at)],
      ['计划', (plan.id || '—') + ' v' + (plan.version === undefined ? '—' : plan.version)],
      ['来源', (src.name || '—') + ' · ' + (src.id || '—')],
      ['材料来源', staged ? '主控提交的公开文件' : c.repo],
      ['范围（paths）', Array.isArray(c.paths) ? c.paths.join('、') : c.paths],
      ['任务', Array.isArray(c.tasks) ? c.tasks.map(t=>t.name||t).join('、') : c.tasks],
      ['目的地', c.destination],
      ['材料', '数量 ' + txt(mat.count) + ' · 字节 ' + txt(mat.bytes) + ' · 摘要 ' + txt(mat.digest)],
      staged ? ['本次文件', (c.baseline.files || []).join('、')] : ['基线', c.baseline],
    ]));
    for(const task of c.tasks||[]){
      item.append(kvList([[task.name,task.goal],['允许写入',(task.write||[]).join('、')],['验证命令',task.verify],['交接方式',task.handoff_mode==='manual'?'生成交接文件后等待续接':'自动续接'],['前置任务',(task.deps||[]).join('、')]]));
    }
    const untracked=(c.baseline||{}).untracked||[];
    if (c.vision) {
      const v = c.vision;
      const vn = E('div', 'dnotice');
      vn.textContent = (v.notice || '图片外发与文字转交需确认。') + ' 目的地：' + JSON.stringify(v.destination || {});
      item.append(vn);
      for(const [task,items] of Object.entries(c.attachments||{})){
        item.append(E('p','dsub',task+' · '+items.length+' 张 · '+items.map(i=>i.slice(0,12)).join('、')));
      }
      item.append(E('p', 'dsub', '确认标签：' + ((c.confirmation_labels || ['图片外发', '文字转交']).join(' / '))));
    }
    if (c.status === 'pending') {
      if (untracked.length){
        const label=E('label','dcheck'), check=E('input','confirmUntracked');
        check.type='checkbox';label.append(check,E('span','','确认外发未跟踪文件 '+untracked.join('、')));item.append(label);
      }
      if (c.vision) {
        item.append(imageEditor(c));
        const chk = E('label', 'dcheck');
        const box = document.createElement('input'); box.type = 'checkbox'; box.className = 'consentVision';
        chk.append(box, E('span', '', '已确认：图片外发 + 文字转交（两项都确认才能批准）'));
        item.append(chk);
      }
      const acts = E('div', 'dacts');
      const ok = E('button', 'primary', c.vision ? '确认并批准授权' : '批准授权'); ok.type = 'button';
      ok.onclick = async () => {
        const chk = item.querySelector('.consentVision');
        const confirmUntracked=!!item.querySelector('.confirmUntracked:checked');
        if(untracked.length&&!confirmUntracked)return toast('请确认未跟踪文件。',true);
        const confirmVision = !!(chk && chk.checked);
        if (c.vision && !confirmVision) { toast('请先勾选确认图片外发与文字转交。', true); return; }
        try { const r = await api('dashboard/consent/approve', { consent_id: c.consent_id, confirm_vision: confirmVision,confirm_untracked:confirmUntracked,attachments:c.attachments }); toast(r.message || '已批准'); loadTodos(); }
        catch (e) { toast(e.message, true); }
      };
      acts.append(ok);
      const rv = E('button', 'ddanger', '撤销'); rv.type = 'button';
      rv.onclick = async () => {
        if (!window.confirm('撤销后，后续派工将立即被拒绝。确定撤销该授权？')) return;
        try { const r = await api('dashboard/consent/revoke', { consent_id: c.consent_id }); toast(r.message || '已撤销'); loadTodos(); }
        catch (e) { toast(e.message, true); }
      };
      acts.append(rv);
      item.append(acts);
    } else if (c.status === 'approved'||c.status==='used') {
      const acts = E('div', 'dacts');
      const rv = E('button', 'ddanger', '撤销授权'); rv.type = 'button';
      rv.onclick = async () => {
        if (!window.confirm('撤销后，后续派工将立即被拒绝。确定撤销该授权？')) return;
        try { const r = await api('dashboard/consent/revoke', { consent_id: c.consent_id }); toast(r.message || '已撤销'); loadTodos(); }
        catch (e) { toast(e.message, true); }
      };
      acts.append(rv);
      item.append(acts);
    }
    return item;
  }

  function humanCard(h) {
    const item = E('div', 'ditem');
    const meta = E('div', 'dmeta');
    meta.append(E('code', '', h.run + ' / ' + h.name), tagNode('待答复 · 版本 ' + txt(h.version), 'warn'));
    item.append(meta);
    item.append(kvList([
      ['会话', h.session], ['调用 / token', (h.calls || 0) + ' / ' + nfmt(h.tokens)],
      ['工具', h.tools || 0], ['已有人工回复', h.humans === undefined ? '0' : h.humans],
      ['状态', h.state], ['原因', h.reason],
    ]));
    const q = E('pre', 'djson', h.question || '（无问题文本）');
    item.append(q);
    const btn = E('button', 'primary', '写本人答复'); btn.type = 'button';
    btn.onclick = () => openAnswer(h);
    item.append(btn);
    return item;
  }

  let answerTarget = null;
  function openAnswer(h) {
    answerTarget = h;
    byid('answerMeta').textContent = h.run + ' / ' + h.name + ' · 问题版本 ' + h.version + ' · 会话 ' + (h.session || '—');
    byid('answerQuestion').textContent = h.question || '';
    byid('answerText').value = '';
    const dlg = byid('answerDialog');
    if (dlg.showModal) dlg.showModal(); else dlg.setAttribute('open', '');
    byid('answerText').focus();
  }

  async function loadTodos() {
    const seq = ++todosSeq;
    let t;
    try { t = await api('dashboard/todos'); } catch (e) { if (seq === todosSeq) throw e; return; }
    if (seq !== todosSeq) return;
    const c = t.counts || {};
    badge(byid('todosBadge'), '待办合计 ' + Object.values(c).reduce((a, b) => a + (Number(b) || 0), 0) + ' 项',
      Object.values(c).some((x) => x > 0) ? 'warn' : 'good');
    const mm = byid('todosMetrics'); clear(mm);
    const sel = [
      ['待主控复核', c.main_review, '只交主控 Codex'],
      ['需本人决定', c.human_decision, '回答绑定版本'],
      ['待授权', c.pending_consent, '外发前核对材料'],
      ['未知用量', c.unknown_usage, '等待对账'],
    ];
    for (const [label, n, sub] of sel) {
      const box = E('div', 'metric');
      box.append(E('span', 'dot', label), E('strong', '', String(n === undefined ? 0 : n)), E('small','',sub));
      mm.append(box);
    }

    const feed = byid('noticeFeed');
    clear(feed);
    feed.append(noticeTable(t.notices));
    const ints = Array.isArray(t.interruptions) ? t.interruptions : [];
    const retryingCount = ints.filter((x) => x && x.state === 'retrying').length;
    const pausedCount = ints.filter((x) => x && x.state === 'paused').length;
    badge(byid('todosInterruptionsBadge'), '重试 ' + retryingCount + ' · 暂停 ' + pausedCount,
      retryingCount ? 'warn' : pausedCount ? 'bad' : 'good');
    const il = byid('todosInterruptions'); clear(il);
    if (!ints.length) il.append(E('p', 'dempty', '没有正在重试或暂停的任务。'));
    else {
      const list = E('div', 'dlist');
      for (const it of ints) list.append(interruptCard(it));
      il.append(list);
    }

    const tq = byid('todosQuality'); clear(tq);
    const cd = t.cooldown || {};
    tq.append(kvList([
      ['冷静期', cd.active ? '进行中 · 剩余 ' + nfmt(cd.seconds_remaining) + ' 秒' : '未触发'],
      ['质量：已判 / 通过', nfmt((t.quality || {}).judged) + ' / ' + nfmt((t.quality || {}).passed)],
      ['质量：通过率', (t.quality || {}).pass_rate === undefined ? '—' : txt((t.quality || {}).pass_rate)],
      ['自动复核', t.policy && t.policy.auto_review ? '已开启' : '关闭'],
      ['复核时限', (t.policy || {}).review_timeout + ' 秒'],
      ['单任务费用上限', (t.policy || {}).task_cost_limit_micros],
    ]));
    tq.append(E('p', 'dsub', '质量页与复核材料只读展示；冷静期内不自动外发。'));

    const cats = byid('todosCats'); clear(cats);
    for (const cat of (t.categories || [])) {
      const det = document.createElement('details'); det.className = 'dcat';
      if (cat.count > 0) det.open = true;
      const sum = document.createElement('summary');
      sum.append(tagNode(String(cat.count), cat.count ? 'warn' : ''), E('h3', '', cat.title), E('small', '', cat.hint || ''));
      det.append(sum);
      const bd = E('div', 'dcatbody');
      if (!cat.items || !cat.items.length) bd.append(E('p', 'dempty', '暂无。'));
      else {
        for (const it of cat.items) {
          if (cat.key === 'human_decision') continue; // 在下方“真实本人答复”区域操作
          const box = E('div', 'ditem');
          box.append(jblock(it));
          bd.append(box);
        }
        if (cat.key === 'human_decision') bd.append(E('p', 'dsub', '见下方“真实本人答复”区域。'));
      }
      det.append(bd);
      cats.append(det);
    }

    const cl = byid('consentList'); clear(cl);
    let consents = null;
    try { consents = await api('dashboard/consents'); } catch (e) { /* keep todos usable */ }
    if (seq !== todosSeq) return;
    if (!consents) cl.append(E('p', 'dempty', '授权列表暂时无法读取。'));
    else if (!consents.items || !consents.items.length) cl.append(E('p', 'dempty', '没有授权记录。'));
    else {
      const box = E('div', 'dlist');
      for (const ci of consents.items) box.append(consentCard(ci));
      cl.append(box);
    }

    const hl = byid('humanList'); clear(hl);
    const hcat = (t.categories || []).find((x) => x.key === 'human_decision');
    if (!hcat || !hcat.items || !hcat.items.length) hl.append(E('p', 'dempty', '没有等待本人答复的问题。'));
    else {
      const box = E('div', 'dlist');
      for (const h of hcat.items) box.append(humanCard(h));
      hl.append(box);
    }
  }

  // ---- 中断重试与暂停任务
  let todosSeq = 0;
  const retryBusy = new Set();
  const retryKey = (it) => [it && it.run, it && it.name, it && it.version].join('\u0000');

  function noticeTable(items) {
    if (!Array.isArray(items) || !items.length) return E('p', 'dempty', '暂无主控通知。');
    const delivery = {not_sent:'未发送', rejected:'上游拒绝', delivered:'已交付', unknown:'送达待核对'};
    return table(['最近更新','任务与原因','传输状态','处理建议','主控确认'], items.map(item => {
      const request = item.request || {};
      const status = [request.upstream_status && 'HTTP ' + request.upstream_status, delivery[request.delivery]].filter(Boolean);
      return [ts(item.last_at), item.summary + (item.count > 1 ? ' ×' + item.count : ''), status.join(' · '),
        item.action || (item.state === 'recovered' ? '已恢复' : ''), item.ack_at ? '已确认' : '待确认'];
    }));
  }

  function interruptCard(it) {
    const box = E('div', 'ditem');
    const meta = E('div', 'dmeta');
    meta.append(E('code', '', txt(it.run) + ' / ' + txt(it.name)));
    const paused = it.state === 'paused';
    meta.append(tagNode(paused ? '已暂停' : '重试中', paused ? 'bad' : 'warn'));
    meta.append(tagNode('版本 ' + txt(it.version), ''));
    box.append(meta);
    const retryText = (it.retries === null || it.retries === undefined ? '—' : txt(it.retries)) +
      ' / ' + (it.limit === null || it.limit === undefined ? '—' : txt(it.limit)) + ' 次';
    const nextText = it.state === 'retrying'
      ? (it.next_at === null || it.next_at === undefined ? '等待调度' : ts(it.next_at)) : '—';
    box.append(kvList([
      ['原因', it.reason], ['说明', it.message],
      ['重试序号 / 上限', retryText], ['下次重试', nextText],
    ]));
    const busy = retryBusy.has(retryKey(it));
    if (paused && it.resumable === true) {
      const btn = E('button', 'primary', busy ? '正在继续…' : '继续任务');
      btn.type = 'button';
      btn.disabled = busy;
      btn.onclick = () => retryTask(it, btn);
      const acts = E('div', 'dacts');
      acts.append(btn);
      box.append(acts);
    } else if (paused) {
      box.append(E('p', 'dsub', '此暂停任务当前不可恢复。'));
    } else if (it.state === 'retrying') {
      box.append(E('p', 'dsub', '将自动重试，无需操作。'));
    }
    return box;
  }

  async function retryTask(it, button) {
    const key = retryKey(it);
    if (retryBusy.has(key)) return;
    retryBusy.add(key);
    button.disabled = true;
    button.textContent = '正在继续…';
    const note = byid('todosInterruptNotice');
    if (note) notice(note, '', '');
    try {
      const result = await api('dashboard/retry-task', { run: it.run, name: it.name, version: it.version });
      const message = result && result.message ? result.message : '已提交继续任务。';
      toast(message);
      if (note) notice(note, message, 'ok');
    } catch (e) {
      if (note) notice(note, '继续任务失败：' + (e.message || e), 'bad');
      toast(e.message || '继续任务失败', true);
    } finally {
      retryBusy.delete(key);
      await loadTodos().catch(() => {
        if (button.isConnected) { button.disabled = false; button.textContent = '继续任务'; }
      });
    }
  }

  // ------------------------------------------------------------------ 设置
  function policyFieldValue(field) {
    const v = policyData && policyData.values ? policyData.values[field.key] : field.default;
    if (field.type === 'boolean') return v === true;
    return v === undefined || v === null ? '' : String(v);
  }
  function buildPolicyForm() {
    const box = byid('policyFields'); clear(box);
    if (!policyData) return;
    for (const f of (policyData.fields || [])) {
      const lab = document.createElement('label');
      const b = E('b', '', f.label || f.key);
      lab.append(b);
      let inp;
      if (f.type === 'boolean') {
        inp = document.createElement('input'); inp.type = 'checkbox'; inp.id = 'pf_' + f.key;
        inp.checked = policyFieldValue(f) === true;
      } else {
        inp = document.createElement('input'); inp.id = 'pf_' + f.key;
        inp.type = f.type === 'integer' ? 'number' : 'number';
        if (f.type === 'integer') inp.step = '1'; else inp.step = 'any';
        if (f.min !== undefined) inp.min = String(f.min);
        if (f.max !== undefined) inp.max = String(f.max);
        inp.value = policyFieldValue(f);
      }
      inp.name = f.key;
      lab.append(inp);
      const small = E('small', '', (f.description || '') + (f.unit ? ' · 单位：' + f.unit : '') +
        ' · 范围 ' + txt(f.min) + '–' + txt(f.max) + ' · 默认 ' + txt(f.default));
      lab.append(small);
      lab.className = 'dwide';
      lab.addEventListener('input', () => { byid('policyChange').textContent = '有未保存的修改'; });
      lab.addEventListener('change', () => { byid('policyChange').textContent = '有未保存的修改'; });
      box.append(lab);
    }
    byid('policyChange').textContent = '';
    byid('policyState').textContent = policyData.exists ? (policyData.valid ? '已保存' : '文件无效') : '使用默认值';
    byid('policyState').className = 'badge ' + (policyData.exists ? (policyData.valid ? 'good' : 'bad') : '');
    const perr = byid('policyError');
    if (policyData.error) { perr.hidden = false; perr.textContent = policyData.error; perr.className = 'dnotice bad'; }
    else { perr.hidden = true; perr.textContent = ''; }
    const ps = byid('policySchema');
    ps.textContent = JSON.stringify(policyData.field_schema || { fields: policyData.fields }, null, 2);
  }
  function collectPolicy() {
    const out = {};
    for (const f of (policyData.fields || [])) {
      const inp = byid('pf_' + f.key);
      if (!inp) continue;
      if (f.type === 'boolean') out[f.key] = inp.checked;
      else if (f.type === 'integer') out[f.key] = Number(inp.value);
      else out[f.key] = inp.value;
    }
    return out;
  }
  async function loadPolicy() {
    policyData = await api('dashboard/policy');
    buildPolicyForm();
  }

  // ------------------------------------------------------------------ 事件与路由
  function pageOf() { const p = location.hash.slice(1)||'dash'; return PAGE_IDS.includes(p) ? p : ''; }
  async function loadPage(p) {
    if (p === 'dash') await Promise.all([loadDash(), loadAccount()]);
    else if (p === 'quota') await loadQuota();
    else if (p === 'analytics') await loadStats();
    else if (p === 'todos') await loadTodos();
    else if (p === 'policy') await loadPolicy();
  }
  function noticeIdFor(p) {
    if (p === 'dash') return 'dashNotice';
    if (p === 'quota') return 'quotaNotice';
    if (p === 'analytics') return 'statsNotice';
    if (p === 'todos') return 'todosNotice';
    if (p === 'policy') return 'settingsNotice';
    return '';
  }
  // loadPage 的 notice id 映射（避免上面兜底找不到）
  async function loadPageSafe(p) {
    const nid = noticeIdFor(p);
    const n = nid && byid(nid); if (n) notice(n, '', '');
    try { await loadPage(p); } catch (e) {
      if (n) notice(n, '加载失败：' + (e.message || e), 'bad');
    }
  }

  function init() {
    byid('statsSearch').addEventListener('submit', (ev) => {
      ev.preventDefault();
      st.q = byid('statsQ').value.trim(); st.day = byid('statsDay').value || ''; st.page = 1;
      st.detailId = null; byid('statsDetail').hidden = true; loadPageSafe('analytics');
    });
    byid('statsReset').addEventListener('click', () => {
      byid('statsQ').value = ''; byid('statsDay').value = '';
      st.q = ''; st.day = ''; st.page = 1; st.detailId = null;
      byid('statsDetail').hidden = true; loadPageSafe('analytics');
    });
    byid('statsExport').addEventListener('click', () => { exportStats().catch((e) => toast(e.message || '导出失败', true)); });
    byid('statsBack').addEventListener('click', () => {
      st.detailId = null; byid('statsDetail').hidden = true; loadPageSafe('analytics');
    });

    byid('quotaSave').addEventListener('click', async () => {
      const raw = byid('quotaInput').value.trim();
      if (!raw) { toast('请粘贴统计 JSON。', true); return; }
      let payload;
      try { payload = JSON.parse(raw); } catch (e) { toast('JSON 格式不正确：' + e.message, true); return; }
      try {
        const r = await api('dashboard/statement', { payload });
        const pre = byid('quotaResult'); pre.hidden = false;
        pre.textContent = JSON.stringify(r, null, 1);
        byid('quotaChange').textContent = '已导入手动统计（不改变授权）';
        toast('已校验并导入手动统计');
        loadPageSafe('quota');
      } catch (e) { toast(e.message, true); }
    });
    byid('quotaClear').addEventListener('click', async () => {
      if (!window.confirm('清除已导入的手动统计文件？不影响平台授权。')) return;
      try { await api('dashboard/statement', { clear: true }); byid('quotaChange').textContent='';toast('已清除当前统计，保留导入历史'); loadPageSafe('quota'); }
      catch (e) { toast(e.message, true); }
    });
    byid('quotaInput').addEventListener('input', () => { byid('quotaChange').textContent = '有未导入的修改'; });

    byid('answerSubmit').addEventListener('click', async (ev) => {
      ev.preventDefault();
      if (!answerTarget) return;
      const text = byid('answerText').value.trim();
      if (!text) { toast('请填写答复内容。', true); return; }
      try {
        await api('dashboard/answer', { run: answerTarget.run, name: answerTarget.name, version: answerTarget.version, text });
        const dlg = byid('answerDialog'); if (dlg.close) dlg.close(); else dlg.removeAttribute('open');
        toast('已记录为本人直接回复（human=1）');
        answerTarget = null;
        loadTodos();
      } catch (e) { toast(e.message, true); }
    });

    byid('policySave').addEventListener('click', async () => {
      if (!policyData) return;
      try {
        const r = await api('dashboard/policy', { values: collectPolicy(),version:policyData.version });
        policyData = r; buildPolicyForm(); toast('规则已保存');
      } catch (e) { toast(e.message, true); }
    });
    byid('policyDiscard').addEventListener('click', () => { loadPolicy().catch((e) => toast(e.message, true)); });
    byid('accountAuto').addEventListener('change', () => {
      accountDirty = accountDirtyNow();
      accountControls();
    });
    byid('judgmentAuto').addEventListener('change', () => {
      accountDirty = accountDirtyNow();
      accountControls();
    });
    byid('accountSave').addEventListener('click', () => { accountSaveNow(); });
    byid('accountRefresh').addEventListener('click', () => { accountRefreshNow(); });

    document.addEventListener('relay:logout',()=>{
      byid('answerDialog').close();answerTarget=null;policyData=null;
      for(const id of ['quotaInput','answerText','statsQ','statsDay'])byid(id).value='';
      for(const id of ['consentList','humanList','quotaResult','statsDetailBody','statsList','policyFields','policyChange','quotaChange','todosInterruptions','noticeFeed','quotaUpgrade','quotaAccount'])clear(byid(id));
      Object.assign(st,{day:'',q:'',page:1,detailId:null});
      todosSeq++; retryBusy.clear();
      accountEpoch++; accountStopPoll(); accountSync=null; accountLoading=false; accountActing=false; accountDirty=false;
      renderAccount();
    });
    document.addEventListener('relay:data', () => {
      const p = pageOf();
      if((p==='policy'&&byid('policyChange').textContent)||(p==='todos'&&document.querySelector('#todos .editor[open], #todos input:checked')))return;
      if (p) loadPageSafe(p);
    });
    window.addEventListener('hashchange', () => {
      const p = pageOf();
      if (p && !byid('shell').hidden && !(p==='policy'&&byid('policyChange').textContent)) loadPageSafe(p);
    });
    renderAccount();
    const p = pageOf(); if (p&&!byid('shell').hidden) loadPageSafe(p);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
