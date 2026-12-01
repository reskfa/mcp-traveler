const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let cfg,cat,states,routes,selectedSource=null;const sourceTabs={},loginPollers={};const labels={daily_prices:'日线量价',valuations:'估值指标',financials:'基础财务',technical_indicators:'技术指标',basic_info:'股票基本信息',cb_basic:'可转债档案与合同条款',cb_daily:'可转债日线与估值',cb_clauses:'可转债历史公告事件',etf_basic:'ETF 基本档案与跟踪基准',etf_daily:'ETF 日线与净值份额'};
const providerNames={tushare:'Tushare',akshare:'AKShare',wind:'Wind',ifind:'iFinD',tdx:'通达信',choice:'妙想'};
function providerLabel(name){return cfg?.providers?.[name]?.label||providerNames[name]||name}
function renderProviderOptions(){
 const select=$('#provider'),previous=select.value;
 select.innerHTML='<option value="auto">自动 · 按路由顺序</option>'+Object.keys(cfg.providers||{}).map(n=>`<option value="${esc(n)}">${esc(providerLabel(n))}</option>`).join('');
 if([...select.options].some(o=>o.value===previous))select.value=previous;
 for(const [id,autoLabel] of [['#helper-cal-provider','自动 · 原生交易日历优先'],['#helper-sym-provider','自动 · 全量来源优先'],['#helper-search-provider','自动 · 按能力路由']]){
  const el=$(id);if(!el)continue;const prev=el.value;
  el.innerHTML=`<option value="auto">${autoLabel}</option>`+Object.keys(cfg.providers||{}).map(n=>`<option value="${esc(n)}">${esc(providerLabel(n))}</option>`).join('');
  if([...el.options].some(o=>o.value===prev))el.value=prev;
 }
 const tags=$('#source-tags');if(tags)tags.textContent=Object.keys(cfg.providers||{}).map(n=>providerLabel(n).toUpperCase()).join(' · ')||'尚未配置来源';
}
function toast(text){$('#toast').textContent=text;$('#toast').hidden=false;setTimeout(()=>$('#toast').hidden=true,4500)}
async function api(url,method='GET',body){const r=await fetch(url,{method,headers:{'Content-Type':'application/json'},...(body!==undefined?{body:JSON.stringify(body)}:{})});const d=await r.json();if(!r.ok){let msg=d.error||JSON.stringify(d.detail||d);if(d.attempts)msg+='\n'+d.attempts.map(a=>`${a.provider}: ${a.error||a.status}`).join('\n');throw Error(msg)}return d}
function fields(){
 const ds=$('#dataset').value, group=cat.datasets[ds];if(ds==='technical_indicators')renderTechnical('query');const profile=$('#query-profile').value,visibleFields=Object.entries(group.fields).filter(([k,v])=>ds!=='technical_indicators'||v.profile_id===profile),defaults=new Set(ds==='technical_indicators'?Object.values(technicalProfiles()[profile]?.components||{}).map(c=>c.field):group.default_fields);
 document.querySelectorAll('#query-parameters input').forEach(input=>input.disabled=ds!=='technical_indicators'||input.dataset.fixed==='true');syncTechnicalProvider('query',ds==='technical_indicators');$('#range').hidden=!['daily_prices','technical_indicators','cb_daily','cb_clauses','etf_daily'].includes(ds)||ds==='technical_indicators'&&technicalSnapshot('query');$('#range').querySelectorAll('input').forEach(input=>input.disabled=ds==='technical_indicators'&&technicalSnapshot('query'));$('#query-technical').hidden=ds!=='technical_indicators';$('#single-date').hidden=ds!=='valuations';$('#report').hidden=ds!=='financials';$('#adjust-label').hidden=!['daily_prices','etf_daily'].includes(ds);
 $('#fields').innerHTML=`<input id="field-search" type="search" placeholder="搜索名称或字段代码" aria-label="搜索字段"><div class="field-actions"><button type="button" data-select="common">常用</button><button type="button" data-select="all">全选</button><button type="button" data-select="none">清空</button><span id="field-count"></span></div>${ds.startsWith('cb_')?`<p class="note">${esc(group.date_semantics)}${ds==='cb_clauses'?'；披露事件不代表历史时点状态。查赎回、回售、下修合同原文，请切换“可转债档案与合同条款”。':ds==='cb_basic'?'；当前转股价和余额不能回填历史。':''}</p>`:''}${ds==='basic_info'?`<p class="note">当前档案及来源提供的历史记录，分类体系分别保留。</p><div class="field-actions basic-group-actions">${Object.entries(group.groups).map(([key,label])=>`<button type="button" data-basic-group="${esc(key)}">${esc(label)}</button>`).join('')}</div>`:''}${ds==='cb_basic'?'<button type="button" class="secondary" id="contract-fields">选取赎回、回售、下修合同原文</button>':''}<div class="field-options">${visibleFields.map(([k,v])=>`<label title="${esc(v.description+'；单位：'+v.unit+'；'+(v.unit_note||''))}"><input type="checkbox" value="${esc(k)}" ${defaults.has(k)?'checked':''}><span>${esc(v.label)}<small>${esc(k)} · ${esc(v.unit)}${['unconfirmed','vendor_undisclosed'].includes(v.unit_status)?'（未确认）':''}</small></span></label>`).join('')}</div>`;
 const inputs=[...document.querySelectorAll('#fields input[type=checkbox]')];
 if($('#contract-fields'))$('#contract-fields').onclick=()=>{inputs.forEach(x=>x.checked=['call_clause','put_clause','reset_clause'].includes(x.value));count()};
 const count=()=>$('#field-count').textContent=`已选 ${inputs.filter(x=>x.checked).length} / ${inputs.length}`;
 $('#fields').onchange=count;
 $('#field-search').oninput=e=>{const compact=v=>v.toLowerCase().replace(/[\s_-]/g,''),term=compact(e.target.value);inputs.forEach(x=>x.closest('label').hidden=!compact(x.closest('label').textContent).includes(term))};
 document.querySelectorAll('#fields [data-select]').forEach(b=>b.onclick=()=>{inputs.forEach(x=>{x.checked=b.dataset.select==='all'||(b.dataset.select==='common'&&defaults.has(x.value));x.closest('label').hidden=false});count()});
 document.querySelectorAll('[data-basic-group]').forEach(b=>b.onclick=()=>{inputs.forEach(x=>{x.checked=group.fields[x.value].group===b.dataset.basicGroup;x.closest('label').hidden=!x.checked});$('#field-search').value='';count()});count();
}
document.querySelectorAll('nav button, [data-open-page]').forEach(b=>b.onclick=()=>openPage(b.dataset.page||b.dataset.openPage));
$('#dataset').onchange=fields;
$('#query-form').onsubmit=async e=>{e.preventDefault();const ds=$('#dataset').value;let q={dataset:ds,symbol:$('#symbol').value.trim().toUpperCase(),provider:$('#provider').value,fields:[...document.querySelectorAll('#fields input:checked')].map(x=>x.value)};if(!q.fields.length){toast('至少选择一个字段');return}if(['cb_daily','cb_clauses'].includes(ds))Object.assign(q,{start_date:$('#start').value,end_date:$('#end').value});if(['daily_prices','etf_daily'].includes(ds))Object.assign(q,{start_date:$('#start').value,end_date:$('#end').value,adjust:$('#adjust').value});if(ds==='technical_indicators'){Object.assign(q,{frequency:'daily',adjust:technicalAdjustment('query'),parameters:technicalParameters('query')});if(!technicalSnapshot('query'))Object.assign(q,{start_date:$('#start').value,end_date:$('#end').value})}if(ds==='valuations')q.date=$('#value-date').value||null;if(ds==='financials')q.period=$('#period').value;$('#run').disabled=true;$('#result-meta').textContent='正在连接来源…';$('#result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><p>正在取数。上游响应可能需要一些时间。</p></div>';try{const r=await api('/api/query','POST',q);if(r.status==='unsupported'){$('#result-meta').textContent=`${q.provider.toUpperCase()} / ${labels[q.dataset]} / 尚未接入`;$('#result').innerHTML=`<div class="empty"><h2>此来源尚未接入所选历史公告</h2><p>${r.notes.map(esc).join('<br>')}</p><button type="button" class="secondary" id="show-contract">改查当前合同条款</button></div><details><summary>来源检查</summary><pre>${esc(JSON.stringify(r.attempts,null,2))}</pre></details>`;$('#show-contract').onclick=()=>{$('#dataset').value='cb_basic';$('#provider').value='auto';fields();$('#contract-fields').click()};return}$('#result-meta').textContent=`${(r.providers||[r.provider]).join(' + ').toUpperCase()} / ${r.row_count} 行 / ${r.elapsed_seconds}s / ${r.complete===false?'仍有缺项':'查询完成'}`;const cols=['symbol','date',...Object.keys(r.fields)];$('#result').innerHTML=`<div class="actions"><a href="${esc(r.download_url)}">下载 CSV ↓</a><a href="/api/results/${esc(r.id)}/json">完整 JSON ↓</a><button class="secondary" id="raw-button">查看原始返回</button></div>${r.dataset==='basic_info'?renderBasicInfo(r):r.row_count?`<div class="scroll"><table><thead><tr>${cols.map(c=>`<th>${esc(r.fields[c]?r.fields[c].label+' / '+r.fields[c].unit:c==='symbol'?'证券':'日期')}</th>`).join('')}</tr></thead><tbody>${r.data.map((row,i)=>`<tr>${cols.map(c=>`<td>${esc(typeof row[c]==='object'&&row[c]!==null?JSON.stringify(row[c]):row[c]??'—')}${r.field_sources?.[i]?.[c]?`<small class="cell-source">${esc(r.field_sources[i][c])}</small>`:''}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`:'<div class="empty"><h2>查询成功，暂无数据</h2><p>当前日期可能是非交易日，或来源没有该报告期。</p></div>'}<p class="note">来源：${esc(r.upstream)}<br>${r.notes.map(esc).join('<br>')}<br>${r.row_count>100?'显示前 100 行，下载获取完整数据。':''}</p><details><summary>调用过程</summary><pre>${esc(JSON.stringify(r.attempts,null,2))}</pre></details><pre id="raw-data" hidden></pre>`;$('#raw-button').onclick=async()=>{try{const raw=await api(r.raw_url);$('#raw-data').hidden=false;$('#raw-data').textContent=JSON.stringify(raw,null,2)}catch(e){toast(e.message)}};await loadStatus()}catch(err){$('#result-meta').textContent=`${q.provider.toUpperCase()} / ${labels[q.dataset]} / 查询未完成`; $('#result').innerHTML=`<div class="error">${esc(err.message).replaceAll('\n','<br>')}</div>`}finally{$('#run').disabled=false}};
async function loadStatus(){states=await api('/api/status');renderSources()}
const _numFmt=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:2});
function fmtNum(v){return v==null||Number.isNaN(Number(v))?'—':_numFmt.format(Number(v))}
function relTime(iso){
 if(!iso)return '未同步';
 const t=Date.parse(iso);if(Number.isNaN(t))return String(iso).slice(0,16);
 const diff=Math.max(0,Math.floor((Date.now()-t)/1000));
 if(diff<60)return '刚刚';
 if(diff<3600)return Math.floor(diff/60)+' 分钟前';
 if(diff<86400)return Math.floor(diff/3600)+' 小时前';
 return new Date(t).toLocaleDateString('zh-CN');
}
function sourceOriginLabel(src){
 return {official_web:'官网同步',official_sdk:'SDK 同步',builtin_free:'内置免费',manual:'手动记录',user_provided:'手动记录'}[src]||'未同步';
}
function sessionBadgeInfo(n,s){
 const meta=s.account_meta||{},st=s.session_state||'unbound';
 if(n==='akshare'||meta.account_mode==='free')return {text:'开源免费',cls:'ok'};
 if(s.login_in_progress||loginPollers[n])return {text:'等待登录…',cls:'info'};
 if(st==='active')return {text:'官网已绑定',cls:'ok'};
 if(st==='not_needed'&&s.source==='official_sdk')return {text:'SDK 直连',cls:'ok'};
 if(st==='expired')return {text:'会话过期',cls:'warn'};
 return {text:'未绑定登录',cls:'muted'};
}
function quotaHeroInfo(n,s){
 const meta=s.account_meta||{};
 if(n==='akshare'||meta.account_mode==='free'){
  return {main:'开源免费',unit:'无积分消耗',sub:'本地 Python 库直连，无需账号或额度',pct:null,warn:false};
 }
 if(s.remaining_credits!=null){
  const total=s.total_credits,used=s.used_credits;
  const pct=total&&total>0?Math.max(0,Math.min(100,Math.round((s.remaining_credits/total)*100))):null;
  const subs=[];
  if(total!=null)subs.push(`总额 ${fmtNum(total)} · 已用 ${fmtNum(used??Math.max(0,total-s.remaining_credits))}`);
  if(s.estimated_days_left!=null)subs.push(`预计可用 ${fmtNum(s.estimated_days_left)} 天`);
  if(s.recent_usage_note)subs.push(s.recent_usage_note);
  if(s.expires_at)subs.push(`到期 ${s.expires_at}`);
  if(s.plan_name)subs.push(s.plan_name);
  return {main:fmtNum(s.remaining_credits),unit:meta.unit_label||'积分',sub:subs.join(' · ')||'可用积分余额',pct,warn:(pct!==null&&pct<=15)||s.remaining_credits<=0};
 }
 if(s.remaining_calls!=null){
  const total=s.total_calls,used=s.used_calls;
  const pct=total&&total>0?Math.max(0,Math.min(100,Math.round((s.remaining_calls/total)*100))):null;
  const subs=[];
  if(total!=null)subs.push(`总额 ${fmtNum(total)} 次 · 已用 ${fmtNum(used??Math.max(0,total-s.remaining_calls))} 次`);
  if(s.plan_name)subs.push(s.plan_name);
  if(s.expires_at)subs.push(`到期 ${s.expires_at}`);
  return {main:fmtNum(s.remaining_calls),unit:'剩余次数',sub:subs.join(' · ')||'套餐剩余调用次数',pct,warn:(pct!==null&&pct<=15)||s.remaining_calls<=0};
 }
 if(s.permission_points!=null){
  const subs=[];
  if(s.account_label)subs.push(`账号 ${s.account_label}`);
  if(s.expires_at)subs.push(`到期 ${s.expires_at}`);
  if(s.rate_limit)subs.push(s.rate_limit);
  return {main:fmtNum(s.permission_points),unit:'权限积分',sub:subs.join(' · ')||'按积分阶梯开放接口权限',pct:null,warn:false};
 }
 return {main:'未同步',unit:'',sub:s.session_state==='expired'?'官网登录会话已过期，点击重新登录同步':'点击「登录绑定」或「刷新」获取实时积分',pct:null,warn:s.session_state==='expired'};
}
function stopLoginPoll(n){if(loginPollers[n]){clearInterval(loginPollers[n]);delete loginPollers[n]}}
async function startProviderLogin(n){
 try{
  const r=await api(`/api/accounts/${n}/login`,'POST',{});
  if(r.status==='playwright_missing'||r.status==='not_needed'){toast(r.message);return}
  toast(r.message||'已打开 Chrome 登录窗口');
  stopLoginPoll(n);
  loginPollers[n]=setInterval(async()=>{
   try{
    const st=await api(`/api/accounts/${n}/login`);
    if(['success','failed','cancelled','timeout','idle'].includes(st.status)){
     stopLoginPoll(n);
     if(st.status==='success')toast(`${providerLabel(n)}：${st.message}`);
     else if(st.status==='failed')toast(`${providerLabel(n)} 登录同步未完成：${st.message}`);
     else if(st.status==='cancelled')toast(`${providerLabel(n)} 已取消登录`);
     await loadStatus();
    }
   }catch(e){stopLoginPoll(n);renderSources()}
  },1500);
  await loadStatus();
 }catch(e){toast(e.message)}
}
function renderSourcesSummary(){
 const el=$('#sources-summary');if(!el||!cfg)return;
 const entries=Object.entries(cfg.providers||{}),ps=states?.providers||{};
 const connected=entries.filter(([n,p])=>p.enabled&&ps[n]?.status==='connected').length;
 const synced=entries.filter(([n])=>{const s=ps[n]||{};return ['official_web','official_sdk','builtin_free'].includes(s.source)&&(s.remaining_credits!=null||s.remaining_calls!=null||s.permission_points!=null||n==='akshare')}).length;
 const alerts=[];
 for(const [n,p] of entries){
  if(!p.enabled)continue;
  const s=ps[n]||{},hero=quotaHeroInfo(n,s);
  if(s.session_state==='expired')alerts.push(`${providerLabel(n)} 会话过期`);
  else if(hero.warn&&hero.main!=='未同步')alerts.push(`${providerLabel(n)} 额度偏低`);
  else if(s.status==='error')alerts.push(`${providerLabel(n)} 连接异常`);
 }
 const totalCalls=entries.reduce((acc,[n])=>acc+(ps[n]?.local_calls||0),0);
 const totalOk=entries.reduce((acc,[n])=>acc+(ps[n]?.local_successes||0),0);
 const rate=totalCalls?Math.round((totalOk/totalCalls)*100)+'%':'—';
 el.innerHTML=`<div class="summary-stat"><span>已连接数据源</span><strong>${connected} <small>/ ${entries.length}</small></strong></div><div class="summary-stat"><span>已同步官方额度</span><strong>${synced} <small>/ ${entries.length}</small></strong></div><div class="summary-stat"><span>本机累计取数</span><strong>${fmtNum(totalCalls)} <small>成功率 ${rate}</small></strong></div><div class="summary-stat ${alerts.length?'alert':''}"><span>状态提醒</span><strong>${alerts.length?esc(alerts.join(' · ')):'全部正常'}</strong></div>`;
}
function renderSources(){
 renderSourcesSummary();
 $('#source-list').innerHTML=Object.entries(cfg.providers||{}).map(([n,p])=>{
  const label=providerLabel(n),s=(states.providers||{})[n]||{},meta=s.account_meta||{},server=Object.values(p.mcp_servers||{})[0];
  const open=selectedSource===n,tab=sourceTabs[n]||'account';
  const connText=!p.enabled?'已停用':s.status==='connected'?'已连接':s.status==='error'?'连接异常':p.configured?'待验证':'待配置';
  const connCls=!p.enabled?'muted':s.status==='connected'?'ok':s.status==='error'?'err':'info';
  const sess=sessionBadgeInfo(n,s),hero=quotaHeroInfo(n,s);
  const calls=s.local_calls||0,okCalls=s.local_successes||0,okRate=calls?Math.round((okCalls/calls)*100)+'%':'—';
  const loggingIn=Boolean(s.login_in_progress||loginPollers[n]);
  const canRefresh=n==='tushare'||meta.has_saved_session;
  const needsLogin=meta.supports_web_login&&(!meta.has_saved_session||s.session_state==='expired');
  const syncLine=n==='akshare'?'内置免费 · 无需同步':(!s.source&&!s.account_updated_at)?'尚未同步官方额度':`${sourceOriginLabel(s.source)}${s.account_updated_at?' · '+relTime(s.account_updated_at):''}`;
  const breakdown=Array.isArray(s.breakdown)?s.breakdown:[];
  return `<article class="source-card ${open?'is-open':''} ${!p.enabled?'is-disabled':''}" data-provider="${n}">
   <div class="source-card-top">
    <div class="source-card-head">
     <span class="source-monogram">${esc(label).slice(0,2)}</span>
     <div class="source-title-wrap">
      <div class="source-title-row"><strong>${esc(label)}</strong><span class="pill pill-${connCls}">${esc(connText)}</span><span class="pill pill-${sess.cls}">${esc(sess.text)}</span></div>
      <small class="source-desc">${esc((cat.providers||{})[n]||meta.auth_note||'')}</small>
     </div>
    </div>
    <div class="quota-hero ${hero.warn?'is-warn':''}">
     <div class="quota-main"><strong>${esc(hero.main)}</strong>${hero.unit?`<span>${esc(hero.unit)}</span>`:''}</div>
     ${hero.pct!==null?`<div class="quota-bar"><i style="width:${hero.pct}%"></i></div>`:''}
     <div class="quota-sub">${esc(hero.sub)}</div>
    </div>
    ${loggingIn?`<div class="login-banner"><span><i></i>已打开 Chrome 登录窗口，请在官网完成登录，成功后将自动抓取积分并关闭窗口…</span><div class="login-banner-actions"><button type="button" class="secondary confirm-login">我已登录，立即读取</button><button type="button" class="text-button cancel-login">取消</button></div></div>`:''}
    ${s.last_sync_error&&!loggingIn?`<div class="sync-error-line">${esc(s.last_sync_error)}</div>`:''}
    <div class="source-card-foot">
     <div class="source-meta-line"><span>${esc(syncLine)}</span><span>本机 ${fmtNum(calls)} 次 · 成功率 ${okRate}</span></div>
     <div class="card-quick-actions">
      ${canRefresh?`<button type="button" class="secondary quick-refresh" ${loggingIn?'disabled':''}>${n==='tushare'?'刷新积分':'刷新额度'}</button>`:''}
      ${needsLogin&&meta.supports_session_import?`<button type="button" class="${s.session_state==='expired'||n==='ifind'||n==='choice'?'primary':'secondary'} quick-import">导入官网会话</button>`:''}
      ${needsLogin&&!meta.supports_session_import&&meta.supports_browser_popup?`<button type="button" class="${s.session_state==='expired'?'primary':'secondary'} quick-login" ${loggingIn?'disabled':''}>${s.session_state==='expired'?'重新登录':'登录绑定'}</button>`:''}
      <button type="button" class="secondary toggle-expand">${open?'收起 ▴':'详情与配置 ▾'}</button>
     </div>
    </div>
   </div>
   ${open?`<div class="source-expanded">
    <div class="source-tabs" role="tablist">
     <button type="button" class="${tab==='account'?'active':''}" data-tab="account">账户与额度</button>
     <button type="button" class="${tab==='config'?'active':''}" data-tab="config">连接与密钥</button>
     <a class="tab-official-link" href="${esc(meta.overview_url||p.official_url)}" target="_blank" rel="noopener">打开官网 ↗</a>
    </div>
    <div class="source-tab-panel" ${tab!=='account'?'hidden':''}>
     <div class="account-metrics-grid">
      <div><small>可用额度</small><strong>${s.remaining_credits!=null?fmtNum(s.remaining_credits)+' '+(meta.unit_label||'积分'):s.remaining_calls!=null?fmtNum(s.remaining_calls)+' 次':s.permission_points!=null?fmtNum(s.permission_points)+' 权限积分':n==='akshare'?'开源免费':'未获取'}</strong></div>
      <div><small>账号 / 套餐</small><strong>${esc([s.account_label,s.plan_name].filter(Boolean).join(' · ')||'—')}</strong></div>
      <div><small>到期 / 预计可用</small><strong>${esc([s.expires_at,s.estimated_days_left!=null?`预计 ${fmtNum(s.estimated_days_left)} 天`:null].filter(Boolean).join(' · ')||'—')}</strong></div>
      <div><small>数据来源与更新</small><strong>${esc(sourceOriginLabel(s.source))} · ${esc(relTime(s.account_updated_at))}</strong></div>
     </div>
     ${breakdown.length?`<div class="breakdown-wrap"><div class="breakdown-title">官方额度明细</div><div class="scroll"><table><thead><tr><th>项目 / 套餐</th><th>已用</th><th>总额</th><th>剩余</th><th>有效期 / 周期</th></tr></thead><tbody>${breakdown.map(item=>`<tr><td>${esc(item.name||'—')}</td><td>${item.used!=null?fmtNum(item.used):'—'}</td><td>${item.limit!=null?fmtNum(item.limit):'—'}</td><td>${item.remaining!=null?fmtNum(item.remaining)+' '+esc(item.unit||''):'—'}</td><td>${esc(item.expires_at||item.period||'—')}</td></tr>`).join('')}</tbody></table></div></div>`:''}
     <p class="note">${esc(meta.auth_note||'')}</p>
     <div class="actions">
      <button type="button" class="secondary detail-refresh" ${loggingIn?'disabled':''}>立即刷新额度</button>
      ${meta.supports_browser_popup?`<button type="button" class="secondary detail-login" ${loggingIn?'disabled':''}>${meta.has_saved_session?'浏览器重新登录':'浏览器窗口登录（备选）'}</button>`:''}
      ${meta.has_saved_session?`<button type="button" class="text-button detail-logout">退出并清除本地会话</button>`:''}
     </div>
     ${meta.supports_session_import?`<details class="session-import-box" ${needsLogin||n==='ifind'||n==='choice'?'open':''}><summary>导入官网会话（在你自己的浏览器登录并粘贴 Copy as cURL）· 推荐</summary><p class="note">无需弹窗、零风控拦截，只需粘贴一次即可日常一键刷新：<br>1. 在你日常浏览器打开 <a href="${esc(meta.overview_url||p.official_url)}" target="_blank" rel="noopener">${esc(meta.overview_url||p.official_url)}</a> 并登录账号；<br>2. 按 F12 打开开发者工具 → Network（网络），找到 <strong>${esc(meta.import_target||'余额接口请求')}</strong> → 右键 <strong>Copy as cURL</strong>；<br>3. 粘贴到下方并点击导入，凭证仅加密保存在本机 <code>0600</code> 受限文件中。</p><form class="session-import-form"><textarea name="raw_text" rows="3" placeholder="在此粘贴从浏览器 DevTools 复制的 Copy as cURL 命令${n==='choice'?'':'或 Cookie 字符串'}…" required></textarea><div class="actions"><button type="submit" class="primary">导入并立即刷新 <span>↗</span></button></div></form></details>`:''}
     <details class="manual-fallback"><summary>手动记录账户信息（兜底）</summary><form class="account-form source-form"><label>剩余积分<input name="remaining_credits" type="number" min="0" step="any" value="${esc(s.remaining_credits)}"></label><label>剩余次数<input name="remaining_calls" type="number" min="0" value="${esc(s.remaining_calls)}"></label><label>权限积分<input name="permission_points" type="number" min="0" step="any" value="${esc(s.permission_points)}"></label><label>套餐到期<input name="expires_at" type="date" value="${esc(s.expires_at)}"></label><label class="wide">请求限额说明<input name="rate_limit" value="${esc(s.rate_limit)}"></label><div class="actions wide"><button class="secondary">保存手动记录</button></div></form></details>
    </div>
    <div class="source-tab-panel" ${tab!=='config'?'hidden':''}>
     <form class="source-form">
      <label class="toggle wide"><input name="enabled" type="checkbox" ${p.enabled?'checked':''}>启用此来源</label>
      ${n!=='akshare'?`<label>密钥 <small>${esc(p.key_hint||'尚未配置')}</small><input name="key" type="password" autocomplete="new-password" placeholder="留空保留现有密钥"></label>`:''}
      <label>请求超时 / 秒<input name="timeout_seconds" type="number" min="5" max="180" value="${p.timeout_seconds}"></label>
      ${server?`<label class="wide">MCP 地址<input name="url" value="${esc(server.url)}"></label><label>鉴权请求头<input name="auth_header" value="${esc(server.auth_header)}"></label><label>密钥前缀<input name="auth_prefix" value="${esc(server.auth_prefix)}"><small>Bearer 后需要保留一个空格</small></label>`:''}
      <div class="actions wide"><button class="secondary" type="submit">保存配置</button><button class="secondary test" type="button">测试连接</button></div>
     </form>
     <p class="note">连接状态：${esc(s.connection_note||'尚未测试连接')} · 本机查询 ${fmtNum(calls)} 次（成功 ${fmtNum(okCalls)} 次）</p>
    </div>
   </div>`:''}
  </article>`;
 }).join('');
 document.querySelectorAll('.source-card').forEach(card=>{
  const n=card.dataset.provider;
  const doRefresh=async btn=>{
   const prev=btn.textContent;btn.disabled=true;btn.textContent='刷新中…';
   try{
    const r=await api(`/api/accounts/${n}/refresh`,'POST',{});
    if(r.state)states=r.state;
    renderSources();
    toast(r.message||'已刷新');
   }catch(e){toast(e.message);btn.disabled=false;btn.textContent=prev}
  };
  card.querySelector('.toggle-expand').onclick=()=>{selectedSource=selectedSource===n?null:n;renderSources()};
  const qr=card.querySelector('.quick-refresh');if(qr)qr.onclick=()=>doRefresh(qr);
  const qi=card.querySelector('.quick-import');if(qi)qi.onclick=()=>{selectedSource=n;sourceTabs[n]='account';renderSources()};
  const ql=card.querySelector('.quick-login');if(ql)ql.onclick=()=>startProviderLogin(n);
  const cfl=card.querySelector('.confirm-login');if(cfl)cfl.onclick=async()=>{try{cfl.disabled=true;cfl.textContent='正在读取…';await api(`/api/accounts/${n}/login/confirm`,'POST',{});toast('已触发立即读取，请稍候…')}catch(e){toast(e.message);cfl.disabled=false;cfl.textContent='我已登录，立即读取'}};
  const cl=card.querySelector('.cancel-login');if(cl)cl.onclick=async()=>{try{await api(`/api/accounts/${n}/login/cancel`,'POST',{});stopLoginPoll(n);await loadStatus();toast('已取消登录')}catch(e){toast(e.message)}};
  const impForm=card.querySelector('.session-import-form');
  if(impForm)impForm.onsubmit=async e=>{
   e.preventDefault();
   const btn=impForm.querySelector('button[type="submit"]');const prev=btn.innerHTML;btn.disabled=true;btn.textContent='正在导入并验证…';
   try{
    const raw_text=impForm.elements.raw_text.value;
    const r=await api(`/api/accounts/${n}/session-import`,'POST',{raw_text});
    if(r.state)states=r.state;
    renderSources();
    toast(r.message||'已导入会话并完成刷新');
   }catch(err){toast(err.message);btn.disabled=false;btn.innerHTML=prev}
  };
  card.querySelectorAll('[data-tab]').forEach(tb=>tb.onclick=()=>{sourceTabs[n]=tb.dataset.tab;renderSources()});
  const dr=card.querySelector('.detail-refresh');if(dr)dr.onclick=()=>doRefresh(dr);
  const dl=card.querySelector('.detail-login');if(dl)dl.onclick=()=>startProviderLogin(n);
  const dlo=card.querySelector('.detail-logout');if(dlo)dlo.onclick=async()=>{
   try{states=await api(`/api/accounts/${n}/session`,'DELETE');renderSources();toast(`已清除 ${providerLabel(n)} 本地官网会话`)}catch(e){toast(e.message)}
  };
  const cfgForm=card.querySelector('.source-tab-panel:last-child form.source-form');
  if(cfgForm){
   cfgForm.onsubmit=async e=>{e.preventDefault();const data=Object.fromEntries(new FormData(cfgForm));data.enabled=cfgForm.elements.enabled.checked;try{cfg=await api('/api/providers/'+n,'PATCH',data);renderProviderOptions();renderSources();toast('已保存；下一次查询使用新配置')}catch(e){toast(e.message)}};
   const testBtn=cfgForm.querySelector('.test');
   if(testBtn)testBtn.onclick=async e=>{const b=e.target;b.disabled=true;b.textContent='连接中…';try{const r=await api('/api/providers/'+n+'/test','POST',{});toast(r.ok?'连接成功':r.error);await loadStatus()}catch(e){toast(e.message)}finally{b.disabled=false;b.textContent='测试连接'}};
  }
  const accForm=card.querySelector('.account-form');
  if(accForm)accForm.onsubmit=async e=>{e.preventDefault();const data=Object.fromEntries(new FormData(accForm));for(const k in data)if(!data[k])data[k]=null;try{states=await api('/api/accounts/'+n,'PATCH',data);renderSources();toast('已保存手动记录')}catch(e){toast(e.message)}};
 });
 const exts=Object.entries(cfg.extensions||{});
 if(exts.length){
  const extWrap=document.createElement('div');
  extWrap.className='extensions-section';
  extWrap.innerHTML=`<div class="sources-section-head" style="margin:24px 0 12px;display:flex;align-items:baseline;justify-content:space-between"><div><h3 style="margin:0;font-size:15px">公募与财富管理扩展源</h3><small class="note">独立于六家核心行情源，提供 PCF 申赎清单、ETF 分层资金流、股票反查 ETF、市场温度计、基金/组合诊断与归因、投研观点等深度能力。</small></div></div>`+exts.map(([n,m])=>`
   <article class="source-card" data-extension="${n}">
    <div class="source-card-top">
     <div class="source-card-head">
      <span class="source-monogram">${esc(m.short||n.slice(0,2).toUpperCase())}</span>
      <div class="source-title-wrap">
       <div class="source-title-row"><strong>${esc(m.label)}</strong><span class="pill pill-${m.configured?'ok':'info'}">${m.configured?'密钥已配置':'待配置密钥'}</span>${m.key_hint?`<span class="pill pill-muted">${esc(m.key_hint)}</span>`:''}</div>
       <small class="source-desc">${esc(m.description||'')}</small>
      </div>
     </div>
     <div class="source-card-foot" style="margin-top:10px">
      <div class="source-meta-line"><span>环境变量：<code>${esc(m.env_key)}</code></span><a href="${esc(m.official_url)}" target="_blank" rel="noopener">官网 ↗</a></div>
      <div class="card-quick-actions">
       <form class="ext-key-form" style="display:inline-flex;gap:6px;align-items:center">
        <input name="key" type="password" placeholder="更新 ${esc(m.env_key)}" style="width:165px;padding:5px 8px;font-size:12px">
        <button type="submit" class="secondary">保存密钥</button>
       </form>
       <button type="button" class="secondary ext-test-btn">测试连接</button>
      </div>
     </div>
    </div>
   </article>`).join('');
  $('#source-list').appendChild(extWrap);
  extWrap.querySelectorAll('[data-extension]').forEach(card=>{
   const n=card.dataset.extension;
   const form=card.querySelector('.ext-key-form');
   if(form)form.onsubmit=async e=>{
    e.preventDefault();
    const key=form.elements.key.value.trim();
    if(!key){toast('请输入密钥');return}
    try{cfg=await api(`/api/extensions/${n}`,'PATCH',{key});renderSources();toast('已保存扩展源密钥')}catch(err){toast(err.message)}
   };
   const tb=card.querySelector('.ext-test-btn');
   if(tb)tb.onclick=async()=>{
    tb.disabled=true;const prev=tb.textContent;tb.textContent='测试中…';
    try{const r=await api(`/api/extensions/${n}/test`,'POST',{});toast(r.ok?(r.message||'连接正常'):(r.error||'连接失败'))}catch(err){toast(err.message)}finally{tb.disabled=false;tb.textContent=prev}
   };
  });
 }
}
if($('#refresh-all-accounts'))$('#refresh-all-accounts').onclick=async e=>{
 const b=e.currentTarget;b.disabled=true;const prev=b.innerHTML;b.textContent='正在批量刷新…';
 try{
  const r=await api('/api/accounts/refresh-all','POST',{});
  if(r.status)states=r.status;
  renderSources();
  const exp=r.expired_providers?.length?`；${r.expired_providers.map(providerLabel).join('、')} 会话已过期需重登`:'';
  toast(`已刷新 ${r.refreshed_count||0} 家账户额度${exp}`);
 }catch(err){toast(err.message)}finally{b.disabled=false;b.innerHTML=prev}
};
if($('#test-all-providers'))$('#test-all-providers').onclick=async e=>{
 const b=e.currentTarget;b.disabled=true;const prev=b.textContent;b.textContent='批量测活中…';
 try{
  const names=Object.entries(cfg?.providers||{}).filter(([,p])=>p.enabled&&p.configured).map(([n])=>n);
  const res=await Promise.all(names.map(n=>api('/api/providers/'+n+'/test','POST',{}).then(r=>({n,ok:r.ok})).catch(()=>({n,ok:false}))));
  await loadStatus();
  const ok=res.filter(x=>x.ok).length;
  toast(`连接测试完成：${ok} / ${res.length} 家连通`);
 }catch(err){toast(err.message)}finally{b.disabled=false;b.textContent=prev}
};
function renderRoutes(){
 const tileList=(key,order)=>`<div class="route-tiles" data-order="${key}">${order.map((n,i)=>`<div class="route-tile" draggable="true" data-key="${key}" data-index="${i}"><small>优先 ${i+1} · ⠿</small><strong>${esc(n.toUpperCase())}</strong><div><button data-move="-1" aria-label="前移 ${n}" ${i===0?'disabled':''}>←</button><button data-move="1" aria-label="后移 ${n}" ${i===order.length-1?'disabled':''}>→</button></div></div>`).join('')}</div>`;
 $('#route-list').innerHTML=`<article class="global-order"><h2>整体偏好</h2><p class="note">拖动方格调整优先级，从左到右依次尝试。</p>${tileList('global_route',routes.global_route)}</article><details class="category-orders"><summary>按数据类别单独设置 <small>可选 · 未设置时沿用整体偏好</small></summary>${Object.entries(labels).map(([k,label])=>`<article><label class="toggle"><input type="checkbox" data-override="${k}" ${routes.route_overrides[k]?'checked':''}>${label} · 单独排序</label>${routes.route_overrides[k]?tileList(k,routes.route_overrides[k]):'<p class="note">沿用整体偏好</p>'}</article>`).join('')}</details>`;
 const move=(key,from,to)=>{const a=key==='global_route'?routes.global_route:routes.route_overrides[key];a.splice(to,0,a.splice(from,1)[0]);const opened=$('.category-orders').open;renderRoutes();$('.category-orders').open=opened;};
 document.querySelectorAll('[data-override]').forEach(el=>el.onchange=()=>{if(el.checked)routes.route_overrides[el.dataset.override]=[...routes.global_route];else delete routes.route_overrides[el.dataset.override];renderRoutes();$('.category-orders').open=true});
 document.querySelectorAll('.route-tile').forEach(tile=>{tile.ondragstart=e=>{e.dataTransfer.setData('text/plain',JSON.stringify({key:tile.dataset.key,index:+tile.dataset.index}));e.dataTransfer.effectAllowed='move';tile.classList.add('dragging')};tile.ondragend=()=>tile.classList.remove('dragging');tile.ondragover=e=>{e.preventDefault();e.dataTransfer.dropEffect='move'};tile.ondrop=e=>{e.preventDefault();try{const d=JSON.parse(e.dataTransfer.getData('text/plain'));if(d.key===tile.dataset.key)move(d.key,d.index,+tile.dataset.index)}catch{}};tile.querySelectorAll('button').forEach(b=>b.onclick=()=>move(tile.dataset.key,+tile.dataset.index,+tile.dataset.index+(+b.dataset.move)))});
}
$('#save-routes').onclick=async()=>{try{cfg=await api('/api/routes','PUT',routes);toast('路由已保存')}catch(e){toast(e.message)}};
(async()=>{try{[cfg,cat,states]=await Promise.all([api('/api/config'),api('/api/catalog').catch(e=>{toast(e.message);return {datasets:{},providers:{}}}),api('/api/status')]);routes={global_route:[...(cfg.global_route||[])],route_overrides:structuredClone(cfg.route_overrides||{})};$('#endpoint').textContent=location.origin+'/mcp';try{renderProviderOptions();fields()}catch(e){toast(e.message)}renderSources();renderRoutes()}catch(e){toast(e.message)}})();

// The dictionary uses the same catalog as the query field picker.
let metricSearchVersion=0, lastExploration=null;
function openPage(id){
 const activeNav=id==='dictionary'?'query':id;
 document.querySelectorAll('.page').forEach(p=>p.hidden=p.id!==id);
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',b.dataset.page===activeNav));
 document.querySelectorAll('[data-open-page]').forEach(b=>{const active=b.dataset.openPage===id;b.classList.toggle('active',active);b.setAttribute('aria-selected',String(active))});
 window.scrollTo({top:0,behavior:'auto'});
}
async function refreshCatalog(){const ds=$('#dataset').value,checked=[...document.querySelectorAll('#fields input:checked')].map(x=>x.value);cat=await api('/api/catalog');fields();if($('#dataset').value===ds)document.querySelectorAll('#fields input[type=checkbox]').forEach(x=>x.checked=checked.includes(x.value));$('#fields').dispatchEvent(new Event('change'))}
function useMetric(dataset,field,context=null){const definition=cat?.datasets?.[dataset]?.fields?.[field];if(!definition){toast('字典已更新，请重新搜索该字段');return}$('#dataset').value=dataset;if(dataset==='technical_indicators')renderTechnical('query',definition.profile_id);fields();if(dataset==='technical_indicators')setTechnicalParameters('query',{...definition.parameters,...context?.parameters});if(context){if(context.symbol)$('#symbol').value=context.symbol;if(context.period)$('#period').value=context.period;if(context.date)$('#value-date').value=context.date;if(context.start_date)$('#start').value=context.start_date;if(context.end_date)$('#end').value=context.end_date;}document.querySelectorAll('#fields input[type=checkbox]').forEach(x=>x.checked=x.value===field);$('#fields').dispatchEvent(new Event('change'));openPage('query');$('#symbol').focus();toast(dataset==='basic_info'?'已选择基本信息，可直接试查':dataset==='technical_indicators'&&technicalSnapshot('query')?'已选择最新快照，可直接试查':'已选择指标，补齐日期后即可试查')}

async function searchMetrics(){
 const version=++metricSearchVersion,q=$('#metric-search').value.trim(),ds=$('#metric-dataset').value;
 $('#metric-search-status').textContent='正在搜索…';$('#metric-search-button').disabled=true;
 try{
  const r=await api('/api/metrics/search?'+new URLSearchParams({q,...(ds?{dataset:ds}:{}),limit:30}));if(version!==metricSearchVersion)return;
  const items=r.results||[];$('#metric-search-status').textContent=`${r.total??items.length} 个结果`;
  $('#metric-results').innerHTML=items.map((m,i)=>{const generic=m.query_tool==='query_data'||m.query_id;return `<article class="metric-card"><div><div class="metric-heading"><strong>${esc(m.label||m.field||m.query_id)}</strong><span class="badge">${m.origin==='user'?'个人':'内置'}</span></div><code>${esc(m.field||m.query_id)}</code><p>${generic?'已保存的数据取法':esc(labels[m.dataset]||m.dataset)+' · 单位：'+esc(m.unit||'未注明')}</p>${m.description?`<p class="metric-description">${esc(m.description)}</p>`:''}<small>来源：${esc((m.sources||m.providers||[]).map(s=>typeof s==='string'?s:s.provider||s.name||'').join(' · ')||'按来源支持情况取数')}</small></div><div class="metric-actions"><button class="secondary" data-use-metric="${i}">${generic?'复用取法':'选到试查'} ↗</button>${m.origin==='user'?`<button class="text-button" data-delete-metric="${i}">移除个人定义</button>`:''}</div></article>`}).join('')+`<div class="dictionary-empty"><p>${items.length?'没有符合原意的字段？相近结果不能替代所需数据。':'常用字典暂未收录，不代表供应商没有。'}</p><button class="secondary" id="open-data-explore">让 Agent 继续探索 ↗</button></div>`;
  document.querySelectorAll('[data-use-metric]').forEach(b=>b.onclick=()=>{const m=items[+b.dataset.useMetric];if(m.query_scope==='market'){openPage('agent');toast('全市场取法请由 Agent 用 query_data 复用，无需证券代码');return}if(m.query_tool==='query_data'||m.query_id)selectDataQuery(m.query_id,m.label||m.description||m.query_id);else useMetric(m.dataset,m.field)});
  document.querySelectorAll('[data-delete-metric]').forEach(b=>b.onclick=async()=>{const m=items[+b.dataset.deleteMetric];b.disabled=true;try{await api(`/api/metrics/${encodeURIComponent(m.dataset)}/${encodeURIComponent(m.field)}`,'DELETE');await refreshCatalog();await searchMetrics();toast(m.query_id?'已移除个人取法':'已移除个人定义；同名内置定义仍可使用')}catch(e){toast(e.message);b.disabled=false}});
  $('#open-data-explore').onclick=()=>openPage('agent');
 }catch(e){if(version===metricSearchVersion){$('#metric-search-status').textContent='搜索未完成';$('#metric-results').innerHTML=`<div class="error">${esc(e.message)}</div>`}}finally{if(version===metricSearchVersion)$('#metric-search-button').disabled=false}
}
$('#metric-search-form').onsubmit=e=>{e.preventDefault();searchMetrics()};
function exploreDates(){const ds=$('#explore-dataset').value;$('#explore-report').hidden=ds!=='financials';$('#explore-period').required=ds==='financials';$('#explore-single').hidden=ds!=='valuations';$('#explore-range').hidden=!['daily_prices','technical_indicators'].includes(ds);$('#explore-start').disabled=false;$('#explore-end').disabled=false;$('#explore-start').required=['daily_prices','technical_indicators'].includes(ds);$('#explore-end').required=['daily_prices','technical_indicators'].includes(ds);$('#explore-technical').hidden=ds!=='technical_indicators';document.querySelectorAll('#explore-parameters input').forEach(input=>input.disabled=ds!=='technical_indicators'||input.dataset.fixed==='true');syncTechnicalProvider('explore',ds==='technical_indicators');$('#explore-name').readOnly=ds==='technical_indicators';if(ds==='technical_indicators'){renderTechnical('explore');technicalExploreName()}}
function explorationTable(data){if(!Array.isArray(data)||!data.length)return '<p class="note">本次没有返回数据行。</p>';const rows=data.slice(0,30),cols=[...new Set(rows.flatMap(r=>Object.keys(r)))];return `<div class="scroll exploration-table"><table><thead><tr>${cols.map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${cols.map(c=>`<td>${esc(typeof r[c]==='object'?JSON.stringify(r[c]):r[c]??'—')}</td>`).join('')}</tr>`).join('')}</tbody></table></div>${data.length>30?'<small>预览前 30 行。</small>':''}`}
function renderExploration(r,elapsed){lastExploration=r;const candidate=r.candidate||(r.existing_field?{dataset:$('#explore-dataset').value,field:r.existing_field,definition:cat?.datasets?.[$('#explore-dataset').value]?.fields?.[r.existing_field]}:null),definition=candidate?.definition||{},result=r.query_result||r.result||r,resultData=r.data||result.data||[],success=['success','existing','known'].includes(r.status),titles={success:r.saved?'已自动存入个人字典':'已取到数据，尚未保存',existing:'字典中已有这个指标',known:'字典中已有这个指标',needs_confirmation:'候选定义需要进一步确认',failed:'本次未能找到可用数据',not_found:'本次未能找到可用数据'},sources=result.providers||r.providers||[result.provider||r.provider||r.actual_provider||candidate?.provider].filter(Boolean);$('#explore-result').innerHTML=`<div class="exploration-status ${success?'':'pending'}"><strong>${esc(titles[r.status]||r.status||'探索已返回')}</strong><small>实际来源：${esc(sources.join(' · ')||'见下方尝试记录')} · 耗时 ${esc(r.elapsed_seconds??result.elapsed_seconds??elapsed)} 秒</small></div>${r.message||r.error?`<p class="note">${esc(r.message||r.error)}</p>`:''}<p class="note">${(r.notes||result.notes||[]).map(esc).join('<br>')}${r.save_error?'<br>'+esc(r.save_error):''}</p>${explorationTable(resultData)}${candidate?`<div class="candidate-definition"><div class="panel-title">候选定义 <span>${esc(labels[candidate.dataset]||candidate.dataset)}</span></div><strong>${esc(definition.label||candidate.label||candidate.field)}</strong><p><code>${esc(candidate.field)}</code> · 单位：${esc(definition.unit||candidate.unit||'未注明')}</p><p class="note">${esc(definition.description||candidate.description||'请核对指标含义、单位和返回值。')}</p>${candidate.parameters||definition.parameters?`<p class="note">参数：${esc(JSON.stringify(candidate.parameters||definition.parameters))} · ${esc(candidate.parameter_status||definition.parameter_status||'以来源返回说明为准')}</p>`:''}${r.status==='success'&&r.id&&!r.saved?'<form id="save-metric-form"><label>保存的字段 ID<input id="save-metric-field" required pattern="[a-z][a-z0-9_]{0,79}" value="'+esc(candidate.field)+'"><small>小写字母开头，可用数字和下划线；名称与单位沿用候选定义。</small></label><button class="primary" id="save-metric">保存到我的字典 ↗</button></form>':''}${(r.saved||['existing','known'].includes(r.status))?'<button class="secondary" id="use-existing-metric">选到试查 ↗</button>':''}</div>`:''}${r.status==='needs_confirmation'?'<p class="note">当前结果尚未达到可保存状态。补充更明确的名称、单位或日期后重新探索。</p>':''}<details class="exploration-attempts" open><summary>尝试与失败原因 · ${(r.attempts||[]).length} 条记录</summary>${(r.attempts||[]).map(a=>`<article><strong>${esc(a.provider||a.source||'来源未注明')}</strong> <span class="badge">${esc(a.status||'已尝试')}</span><p>${esc(a.error||a.message||a.reason||(a.reasons?.length?a.reasons.join('；'):null)||a.note||'已完成此次尝试')}</p>${(a.elapsed_seconds??a.seconds)!=null?`<small>${esc(a.elapsed_seconds??a.seconds)} 秒</small>`:''}</article>`).join('')||'<p class="note">服务端未提供尝试记录。</p>'}</details>`;if($('#use-existing-metric'))$('#use-existing-metric').onclick=()=>useMetric(candidate.dataset,candidate.field,r.request||result.query);if($('#save-metric-form'))$('#save-metric-form').onsubmit=async e=>{e.preventDefault();const b=$('#save-metric');b.disabled=true;b.textContent='正在保存…';try{const saved=await api(`/api/explorations/${encodeURIComponent(r.id)}/save`,'POST',{field:$('#save-metric-field').value.trim()});await refreshCatalog();$('#metric-search').value=saved.field||candidate.field;await searchMetrics();$('#save-metric-form').innerHTML='<p class="saved-message">已保存到个人字典，立即可用。</p><button type="button" class="secondary" id="use-saved-metric">选到试查 ↗</button>';$('#use-saved-metric').onclick=()=>useMetric(saved.dataset||candidate.dataset,saved.field||candidate.field,r.request);toast('个人字典已更新，无需重启')}catch(err){toast(err.message);b.disabled=false;b.textContent='保存到我的字典 ↗'}}}
if($('#explore-form'))$('#explore-form').onsubmit=async e=>{e.preventDefault();const ds=$('#explore-dataset').value,body={name:$('#explore-name').value.trim(),dataset:ds,symbol:$('#explore-symbol').value.trim().toUpperCase(),unit:$('#explore-unit').value.trim()||null,aliases:$('#explore-aliases').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean),provider:$('#explore-provider').value,max_attempts:2};if(ds==='financials')body.period=$('#explore-period').value;if(ds==='valuations')body.date=$('#explore-date').value||null;if(ds==='technical_indicators'){body.name=technicalExploreName();body.parameters=technicalParameters('explore');body.frequency='daily';body.adjust=technicalAdjustment('explore')}if(ds==='daily_prices'||ds==='technical_indicators'&&!technicalSnapshot('explore')){body.start_date=$('#explore-start').value;body.end_date=$('#explore-end').value;if(body.start_date>body.end_date){toast('开始日期应早于结束日期');return}}const b=$('#explore-run');if(b.disabled)return;b.disabled=true;b.textContent='正在探索…';$('#explore-result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><h2>正在向来源核实指标</h2><p>最多尝试两次。上游响应可能需要一些时间，<br>请保持页面打开，返回后可查看过程。</p></div>';const start=performance.now();try{const r=await api('/api/explore','POST',body);if(r.saved)await refreshCatalog();renderExploration(r,((performance.now()-start)/1000).toFixed(1))}catch(err){$('#explore-result').innerHTML=`<div class="error"><strong>探索未完成</strong><p>${esc(err.message).replaceAll('\n','<br>')}</p><small>若连接中断，先核查来源状态和额度，再重试。</small></div>`}finally{b.disabled=false;b.textContent='探索指标 ↗'}};

function technicalProfiles(){return cat?.datasets?.technical_indicators?.profiles||{}}
function syncTechnicalProvider(prefix,active=true){const select=$('#'+(prefix==='query'?'provider':'explore-provider')),profile=technicalProfiles()[$('#'+prefix+'-profile').value];for(const option of select.options)option.disabled=active&&!!profile?.provider&&!['auto',profile.provider].includes(option.value);if(select.selectedOptions[0]?.disabled)select.value='auto'}
function technicalSnapshot(prefix){return technicalProfiles()[$('#'+prefix+'-profile').value]?.temporal==='snapshot'}
function technicalAdjustment(prefix){return $('#'+prefix+'-technical-adjust')?.value||'native'}
function renderTechnical(prefix,profileId){
 const select=$('#'+prefix+'-profile'),profiles=technicalProfiles(),previous=select.value,chosen=profileId||previous||Object.keys(profiles)[0];
 select.innerHTML=Object.entries(profiles).map(([id,p])=>`<option value="${esc(id)}">${esc(p.label)}${p.provider?' · '+esc(p.provider):''}</option>`).join('');select.value=profiles[chosen]?chosen:Object.keys(profiles)[0]||'';
 const profile=profiles[select.value];if(!profile)return;const container=$('#'+prefix+'-parameters');
 if(container.dataset.profile!==select.value){
  const inactive=prefix==='explore'&&$('#explore-dataset').value!=='technical_indicators';
  const adjustmentLabels={native:'沿用字段口径',none:'不复权',bfq:'不复权',qfq:'前复权',hfq:'后复权'},adjustments=profile.adjustments||['native'];
  const sourceNote=profile.adjustment&&profile.adjustment!=='native'?`数据口径：${adjustmentLabels[profile.adjustment]||profile.adjustment}`:'数据口径：来源原生，复权方式未披露时不推定';
  container.innerHTML=`<p class="note">${esc(sourceNote)}${profile.temporal==='snapshot'?'；仅最新快照，按来源实际交易日返回，不支持历史日期':''}${profile.fixed?'；采用来源固定参数，选择对应字段。':''}</p>`+Object.entries(profile.parameters||{}).map(([key,p])=>`<label>${esc(p.label)}<input data-parameter="${esc(key)}" data-fixed="${!!(profile.fixed||p.fixed)}" type="number" min="${esc(p.min)}" max="${esc(p.max)}" step="1" value="${esc(p.default)}" ${inactive||profile.fixed||p.fixed?'disabled':''} required></label>`).join('')+`<label>复权请求<select id="${prefix}-technical-adjust" ${adjustments.length===1?'disabled':''}>${adjustments.map(a=>`<option value="${esc(a)}">${esc(adjustmentLabels[a]||a)}</option>`).join('')}</select></label>`;
  container.dataset.profile=select.value;
 }
 syncTechnicalProvider(prefix,prefix==='query'?$('#dataset').value==='technical_indicators':$('#explore-dataset').value==='technical_indicators');
 const snapshot=profile.temporal==='snapshot';const range=$('#'+(prefix==='query'?'range':'explore-range'));range.hidden=snapshot;range.querySelectorAll('input').forEach(input=>{input.disabled=snapshot;if(prefix==='explore')input.required=!snapshot});
 if(prefix==='explore'){const component=$('#explore-component'),selected=component.value;component.innerHTML=Object.entries(profile.components).map(([key,c])=>`<option value="${esc(key)}">${esc(c.label)}${c.fixed_parameters?' · '+esc(typeof c.fixed_parameters==='string'?c.fixed_parameters:JSON.stringify(c.fixed_parameters)):''}</option>`).join('');if(profile.components[selected])component.value=selected;technicalExploreName()}
}
function technicalParameters(prefix){return Object.fromEntries([...document.querySelectorAll('#'+prefix+'-parameters [data-parameter]')].map(input=>[input.dataset.parameter,Number(input.value)]))}
function setTechnicalParameters(prefix,parameters){document.querySelectorAll('#'+prefix+'-parameters [data-parameter]').forEach(input=>{if(parameters[input.dataset.parameter]!=null)input.value=parameters[input.dataset.parameter]})}
function technicalExploreName(){const profile=technicalProfiles()[$('#explore-profile').value],component=profile?.components?.[$('#explore-component').value],name=component?.field||component?.name||component?.label||'';if($('#explore-dataset').value==='technical_indicators')$('#explore-name').value=name;return name}
$('#query-profile').onchange=()=>fields();
if($('#explore-profile'))$('#explore-profile').onchange=()=>renderTechnical('explore');
if($('#explore-component'))$('#explore-component').onchange=technicalExploreName;
const localMcpUrl=location.origin+'/mcp';
$('#agent-url').textContent=localMcpUrl;
$('#agent-prompt').textContent=`请接入我的本地「羊毛伞」A 股与可转债数据网关，并学习它的 Skill：

Skill：${location.origin}/api/agent/skill?download=0
MCP：${localMcpUrl}
传输：Streamable HTTP；名称：ashare-gateway

请先读取 Skill，支持安装 Skill 时将它保存到你的 Skill 目录，否则用于当前对话。检查是否已连接这个 MCP；未连接且支持配置时帮我添加，否则告诉我最少需要手动操作的步骤。连接后发现可用工具，并搜索一次“公司全称”确认可用。
后续查询遵循 Skill 中的取数规则。无需读取或索要我的厂商密钥；若无法访问本机地址，请明确告诉我。`;

$('#endpoint').textContent=localMcpUrl;
$('#agent-config').textContent=JSON.stringify({mcpServers:{'ashare-gateway':{type:'http',url:localMcpUrl}}},null,2);
document.querySelectorAll('[data-copy]').forEach(button=>button.onclick=async()=>{const text=$('#'+button.dataset.copy).textContent;try{await navigator.clipboard.writeText(text);toast('已复制')}catch{const input=document.createElement('textarea');input.value=text;document.body.append(input);input.select();const copied=document.execCommand('copy');input.remove();toast(copied?'已复制':'复制失败，请手动选择上方文本')}});
$('#agent-open-dictionary').onclick=()=>openPage('dictionary');
const agentTools=[['market_temperature','盈米 MCP：市场温度计','盈米/且慢：查询全市场与核心指数估值水温与低估/正常/高估评级。'],['fund_diagnosis','盈米 MCP：基金诊断与归因','盈米/且慢：单只基金一站式诊断，可选附带股票 Brinson 或债券 Campisi 归因。'],['portfolio_diagnosis','盈米 MCP：组合诊断与回测','盈米/且慢：输入持仓基金与金额，做资产配置穿透、回测、评分与相关性分析。'],['fund_research_content','盈米 MCP：资讯与经理观点','盈米/且慢：搜索财经资讯、基金经理观点、实时 AI 解读、市场热点与投顾专栏。'],['etf_search_by_stock','公募 Skill：股票反查 ETF','易方达 Index-Hub v3：按股票代码反查持有该股的 ETF 及持仓占比。'],['etf_screen_advanced','公募 Skill：多因子 ETF 筛选','易方达 Index-Hub v3：按规模、估值分位、资金流、费率、跟踪误差筛选 ETF。'],['etf_detail_and_holdings','公募 Skill：ETF 档案与重仓股','易方达 Index-Hub v3：批量查 ETF 深度档案、近5日净流入与前十大重仓股。'],['etf_pcf_data','公募 Skill：ETF 申赎清单 PCF','华泰柏瑞聚源：查最新一期含权重申赎清单或历史多日原始 PCF 成份股。'],['etf_capital_flow','公募 Skill：ETF 资金流与报表','华泰柏瑞聚源：查单只 ETF 分层资金流、资金报表或全市场 ETF 净流入统计。'],['etf_margin_data','公募 Skill：ETF 融资融券','华泰柏瑞聚源：查单只 ETF 日/周/月/季/年融资融券明细。'],['fund_return_risk','公募 Skill：基金风险收益排名','华泰柏瑞聚源：查夏普、卡玛、信息比率、最大回撤及同类排名。'],['fund_skill_invoke','公募 Skill：通用调用入口','直接调用华泰柏瑞 67 个接口或易方达 40+ 接口（action=catalog 查目录）。'],['query_etf_basic','ETF 基本档案','查询 ETF 简称、跟踪指数、管理人、托管人、管理/托管费率与上市/退市日期。'],['query_etf_daily','ETF 日线与净值份额','查询 ETF 历史日线（支持前/后复权）、复权因子、单位净值、累计净值与场内份额。'],['helper_trade_calendar','辅助：交易日历','拉取指定区间 A 股交易日历；多源自动路由，不锁定 Tushare。'],['helper_market_symbols','辅助：全市场代码','拉取全市场 A 股或可转债代码；大结果返回预览、describe 与本地 csv_path。'],['helper_search_securities','辅助：搜索证券','按名称/简称或代码双向搜索 A 股与可转债，支持精确与模糊匹配。'],['helper_capabilities','辅助：能力矩阵','查看六家数据源在交易日历、全市场代码与搜索证券上的实测能力与限制。'],['explore_field','多源统一探针','并发探查全部六家来源（MCP+SDK），返回预览、describe 与本地 csv_path。'],['save_explored_field','多源确认入库','基于探索证据一次将一家或多家来源的取法写入个人字典并热加载。'],['sync_sdk_catalog','刷新 SDK 目录','同步 Tushare 官方 skills 目录与本地 AKShare 函数索引。'],['query_market_cross_section','多券/全市场截面','指定日期、多券/全市场×多指标；index=codes, columns=fields，附 csv_path 与能力矩阵。'],['query_market_time_series','多券/全市场时序','日期区间（日/周/月频）、多券/全市场×单指标；index=dates, columns=codes。'],['market_panel_capabilities','面板取数能力矩阵','查看六家数据源是一次性全市场、多券批量还是单券轮询。'],['query_market_universe','全市场证券名单','当前或历史时点 A 股／转债目录，保留退市与缺日期证据。'],['query_market_daily','跨券与全市场日线','省略 symbols 查询全部证券；支持显式多代码。'],['query_market_returns','区间收益与排名','同源收盘价收益；近5日跌幅最大用 trading_days=5、order=asc。'],['query_convertible_bond_basic','可转债基本信息','发行条款与当前档案；不冒充历史快照。'],['query_convertible_bond_daily','可转债日线与估值','历史行情及来源实际提供的转股价值、溢价率等。'],['query_convertible_bond_clauses','可转债条款公告','公告日期内的条款事件；不重建历史状态。'],['search_capabilities','发现上游能力','搜索供应商工具，区分尚未适配与没有数据。'],['query_data','复用个人取法','使用 query_id 查询，可更换证券和时间。'],['query_basic_info','股票基本信息','公司档案、名称历史、行业与板块；不同体系分别保留。'],['search_metrics','先搜索指标','查中文名、英文代码和别名，优先使用已有定义。'],['query_daily_prices','日线量价','查询开高低收、成交量等，支持日期区间。'],['query_valuations','每日估值','按交易日查估值、股本与交易状态。'],['query_financials','报告期财务','查询明确报告期的财务指标，区分各类口径。'],['query_technical_indicators','技术指标','按字典查询厂商日频技术指标、分量与参数。'],['data_catalog','查看字段定义','查字段单位、来源映射、取法和接口参数。'],['provider_status','查看来源状态','检查连接、本地调用次数和已记录的账户信息。']];
$('#agent-tool-count').textContent=agentTools.length+' TOOLS';
$('#agent-tool-list').innerHTML=agentTools.map(([name,title,description])=>`<article><code>${name}</code><h3>${title}</h3><p>${description}</p></article>`).join('');

function renderBasicInfo(result){
 const row=result.data[0];if(!row)return '<div class="empty">暂无基本信息</div>';
 const groups=cat.datasets.basic_info.groups;
 const itemLabels={name:'名称',code:'代码',system:'分类体系',type:'来源类别',start_date:'生效 / 纳入日期',end_date:'结束 / 剔除日期',announcement_date:'公告日期',reason:'更名原因',is_new:'当前归属',l1_name:'一级名称',l1_code:'一级代码',l2_name:'二级名称',l2_code:'二级代码',l3_name:'三级名称',l3_code:'三级代码'};
 const entries=Object.entries(result.fields);
 return `<div class="basic-info"><p class="note">${esc(row.symbol)} · 取数时间 ${esc(new Date(result.fetched_at).toLocaleString())}<br>当前可用档案；未提供的日期与字段留空。</p>${Object.entries(groups).map(([group,label])=>{const selected=entries.filter(([f,m])=>m.group===group);if(!selected.length)return '';return `<section class="basic-section"><h2>${esc(label)}</h2>${selected.map(([f,m])=>{const value=row[f],source=result.field_sources?.[0]?.[f];return `<article class="basic-field"><div class="basic-label"><strong>${esc(m.label)}</strong>${source?`<small class="cell-source">${esc(source)}</small>`:''}</div>${Array.isArray(value)?`<details open><summary>${value.length} 条记录</summary><div class="scroll"><table><thead><tr>${Object.keys(value[0]||{}).map(k=>`<th>${esc(itemLabels[k]||k)}</th>`).join('')}</tr></thead><tbody>${value.map(item=>`<tr>${Object.keys(value[0]||{}).map(k=>`<td>${esc(item[k]??'—')}</td>`).join('')}</tr>`).join('')}</tbody></table></div></details>`:`<div class="basic-value ${value==null?'missing':''}">${esc(value??'暂无数据')}${value!=null&&m.data_type==='number'?` <small>${esc(m.unit)}</small>`:''}</div>`}</article>`}).join('')}</section>`}).join('')}</div>`;
}

// Generic discovery deliberately sits outside the five quick-query categories.
let selectedDataQueryId=null;
function selectDataQuery(queryId,label){
 if(!queryId){openPage('agent');return}
 selectedDataQueryId=queryId;openPage('dictionary');const panel=$('#data-explore-panel');panel.hidden=false;panel.open=true;$('#data-request').value=label||'';$('#data-request').readOnly=true;
 $('#data-explore-run').textContent='按已保存取法查询 ↗';
 $('#data-provider').disabled=true;$('#data-auto-save').disabled=true;$('#data-capabilities').hidden=true;
 $('#data-explore-result').innerHTML=`<div class="candidate-definition"><strong>复用个人取法</strong><p><code>${esc(queryId)}</code></p><p class="note">可更换证券和日期后查询；需要新数据时，请交给 Agent 探索。</p></div>`;
 $('#data-request').focus();
}
function dataRequest(){
 const body={symbol:$('#data-symbol').value.trim().toUpperCase(),market_hint:$('#data-market').value||null};
 for(const [id,key] of [['data-period','period'],['data-start','start_date'],['data-end','end_date']])if($('#'+id).value)body[key]=$('#'+id).value;
 if(!!body.start_date!==!!body.end_date)throw Error('时间范围需同时提供起止日期');
 if(body.period&&body.start_date)throw Error('报告期和日期区间二选一');
 if(body.start_date&&body.end_date&&body.start_date>body.end_date)throw Error('开始日期应早于结束日期');
 if(!selectedDataQueryId)throw Error('请先选择一项已保存取法');
 body.query_id=selectedDataQueryId;
 return body;
}
function renderDataResult(r){
 const value=r.result||r,rows=value.data||value.items||[],saved=r.saved||value.saved,queryId=r.saved_query_id||value.saved_query_id||r.query_id||selectedDataQueryId;
 const titles={success:'已复用个人取法',existing:'已复用个人取法',needs_confirmation:rows.length?'已取到数据 · 附待核对事项':'需要明确需求或核对结果',failed:'网关本次未能取得所需数据',not_found:'尚未找到可用取法',unsupported:'上游能力尚未适配',empty:'来源返回空结果'};
 const status=r.status||value.status||'success',ok=['success','existing'].includes(status);
 $('#data-explore-result').innerHTML=`<div class="exploration-status ${ok?'':'pending'}"><strong>${esc(titles[status]||status)}</strong><small>${esc(value.provider||r.provider||'')} ${esc(value.tool||r.tool||'')}${(r.elapsed_seconds??value.elapsed_seconds)!=null?' · '+esc(r.elapsed_seconds??value.elapsed_seconds)+' 秒':''}</small></div>${r.message||r.error?`<p class="note">${esc(r.message||r.error)}</p>`:''}${explorationTable(rows)}${queryId?`<div class="candidate-definition"><strong>${saved?'已保存取法':'个人取法'}</strong><p><code>${esc(queryId)}</code></p><button class="secondary" type="button" id="reuse-data-query">用这份取法再查一次 ↗</button></div>`:''}${r.save_error?`<p class="error">数据已返回，但保存未完成：${esc(r.save_error)}</p>`:''}<p class="note">${(r.notes||value.notes||[]).map(esc).join('<br>')}</p>${value.coverage?`<p class="note">覆盖情况：${esc(value.coverage.note||JSON.stringify(value.coverage))}</p>`:''}${value.download_url?`<div class="actions"><a href="${esc(value.download_url)}">下载 CSV ↓</a><a href="/api/results/${esc(value.id)}/json">完整 JSON ↓</a></div>`:''}${value.raw_path||value.data_path?`<details><summary>本地结果文件</summary><pre>${esc(value.data_path||'')}
${esc(value.raw_path||'')}</pre></details>`:''}<details class="exploration-attempts" open><summary>能力匹配与尝试记录</summary><pre>${esc(JSON.stringify(r.attempts||value.attempts||[],null,2))}</pre></details>`;
 if(queryId)$('#reuse-data-query').onclick=()=>selectDataQuery(queryId,$('#data-request').value);
}
$('#data-capabilities').onclick=async()=>{
 const query=$('#data-request').value.trim();if(!query){toast('先描述想找的数据');return}
 const button=$('#data-capabilities');button.disabled=true;$('#data-explore-result').innerHTML='<p class="note">正在查找匹配的上游能力…</p>';
 try{const r=await api('/api/capabilities?'+new URLSearchParams({query,provider:$('#data-provider').value,limit:8,...($('#data-market').value?{market_hint:$('#data-market').value}:/^(11\d{4}\.SH|12\d{4}\.SZ)$/.test($('#data-symbol').value.trim().toUpperCase())?{market_hint:'convertible_bond'}:{})}));const items=r.results||r.capabilities||[];$('#data-explore-result').innerHTML=`<div class="panel-title">匹配的上游能力 <span>${items.length} 项</span></div>${items.map(item=>`<article class="capability-item"><strong>${esc(item.provider||(item.sources||[]).join(' · '))} / ${esc(item.tool||item.name||item.label||item.field)}</strong><span class="badge">${esc(item.confidence==='low'?'低置信候选 · 可转债支持未验证':({ready:'已有取法',explorable:'可探索 · 权限未验证',not_adapted:'尚未适配'})[item.status]||item.status||'能力声明，取数待验证')}</span><p>${esc(item.description||item.note||'')}</p></article>`).join('')||'<p class="note">缓存能力中暂未找到匹配项；这不等于所有供应商都没有该数据。可继续提交探索查看具体原因。</p>'}`}
 catch(e){$('#data-explore-result').innerHTML=`<div class="error">${esc(e.message)}</div>`}finally{button.disabled=false}
};
$('#data-explore-form').onsubmit=async e=>{
 e.preventDefault();const button=$('#data-explore-run');if(button.disabled)return;let body;try{body=dataRequest()}catch(e){toast(e.message);return}
 button.disabled=true;$('#data-capabilities').disabled=true;button.textContent='正在查询…';$('#data-explore-result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><h2>正在按已保存取法查询</h2><p>复用 Agent 已核实的取法。<br>来源、日期与原始返回会继续保留。</p></div>';
 try{const r=await api('/api/data-query','POST',body);renderDataResult(r);if(r.saved)await refreshCatalog()}
 catch(e){$('#data-explore-result').innerHTML=`<div class="error"><strong>查询未完成</strong><p>${esc(e.message)}</p></div>`}
 finally{button.disabled=false;$('#data-capabilities').disabled=false;button.textContent='按已保存取法查询 ↗'}
};

// Helper functions (辅助函数): trade calendar, full-market symbols & security search.
document.querySelectorAll('[data-helper-tab]').forEach(btn=>btn.onclick=()=>{
 const tab=btn.dataset.helperTab;
 document.querySelectorAll('[data-helper-tab]').forEach(b=>{const on=b.dataset.helperTab===tab;b.classList.toggle('active',on);b.setAttribute('aria-selected',String(on))});
 $('#helper-calendar-form').hidden=tab!=='calendar';
 $('#helper-symbols-form').hidden=tab!=='symbols';
 if($('#helper-search-form'))$('#helper-search-form').hidden=tab!=='search';
});
function renderHelperResult(r,kind){
 const isCal=kind==='calendar',isSearch=kind==='search';
 const flatList=isCal?(r.dates||[]):(r.symbols||[]);
 const modeBadge=isCal?(r.calendar_mode==='native'?'原生交易日历':'指数推导交易日'):isSearch?`匹配 ${r.count??flatList.length} / ${r.total_matches??flatList.length}`:(r.complete?'完整名单':'部分/截断名单');
 $('#helper-result-meta').textContent=`${(r.provider||'—').toUpperCase()} / ${r.count??flatList.length} 条 / ${r.elapsed_seconds??0}s / ${modeBadge}`;
 const rows=(r.data||[]).slice(0,100);
 const cols=Object.keys(r.fields||{});
 const listText=flatList.join('\n');
 $('#helper-result').innerHTML=`<div class="actions"><button type="button" class="secondary" id="helper-copy-list">复制全部${isCal?'日期':'代码'} (${flatList.length})</button><a href="${esc(r.download_url)}">下载 CSV ↓</a><a href="/api/results/${esc(r.id)}/json">完整 JSON ↓</a><button type="button" class="secondary" id="helper-raw-btn">查看原始返回</button></div>${rows.length?`<div class="scroll"><table><thead><tr>${cols.map(c=>`<th>${esc(r.fields[c]?.label||c)}</th>`).join('')}</tr></thead><tbody>${rows.map(row=>`<tr>${cols.map(c=>`<td>${esc(row[c]??'—')}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`:'<div class="empty"><h2>查询成功，暂无匹配结果</h2><p>请更换关键词、代码或调整范围。</p></div>'}<p class="note">来源：${esc(r.upstream||r.provider||'')}${r.row_count>100?`<br>表格预览前 100 行，共 ${r.row_count} 行；点击上方按钮复制全部或下载 CSV/JSON。`:''}${(r.notes||[]).length?'<br>'+r.notes.map(esc).join('<br>'):''}</p><details><summary>调用过程 (${(r.attempts||[]).length})</summary><pre>${esc(JSON.stringify(r.attempts||[],null,2))}</pre></details><pre id="helper-raw-data" hidden></pre>`;
 $('#helper-copy-list').onclick=async()=>{try{await navigator.clipboard.writeText(listText);toast(`已复制 ${flatList.length} 条`)}catch{toast('复制失败，请下载 JSON/CSV')}};
 $('#helper-raw-btn').onclick=async()=>{try{const raw=await api(r.raw_url);$('#helper-raw-data').hidden=false;$('#helper-raw-data').textContent=JSON.stringify(raw,null,2)}catch(e){toast(e.message)}};
}
if($('#helper-calendar-form'))$('#helper-calendar-form').onsubmit=async e=>{
 e.preventDefault();const b=$('#helper-cal-run');b.disabled=true;$('#helper-result-meta').textContent='正在拉取交易日历…';$('#helper-result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><p>正在请求交易日历…</p></div>';
 try{const r=await api('/api/helpers/trade-calendar','POST',{start_date:$('#helper-cal-start').value,end_date:$('#helper-cal-end').value,exchange:$('#helper-cal-exchange').value,provider:$('#helper-cal-provider').value});renderHelperResult(r,'calendar');await loadStatus()}
 catch(err){$('#helper-result-meta').textContent='拉取未完成';$('#helper-result').innerHTML=`<div class="error">${esc(err.message).replaceAll('\n','<br>')}</div>`}
 finally{b.disabled=false}
};
if($('#helper-symbols-form'))$('#helper-symbols-form').onsubmit=async e=>{
 e.preventDefault();const b=$('#helper-sym-run');b.disabled=true;$('#helper-result-meta').textContent='正在拉取全市场代码…';$('#helper-result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><p>正在拉取全市场代码名单，分页来源可能需要数秒…</p></div>';
 try{const body={scope:$('#helper-sym-scope').value,as_of_date:$('#helper-sym-asof').value||null,include_delisted:$('#helper-sym-delisted').checked,provider:$('#helper-sym-provider').value};const r=await api('/api/helpers/market-symbols','POST',body);renderHelperResult(r,'symbols');await loadStatus()}
 catch(err){$('#helper-result-meta').textContent='拉取未完成';$('#helper-result').innerHTML=`<div class="error">${esc(err.message).replaceAll('\n','<br>')}</div>`}
 finally{b.disabled=false}
};
if($('#helper-search-form'))$('#helper-search-form').onsubmit=async e=>{
 e.preventDefault();const b=$('#helper-search-run');b.disabled=true;$('#helper-result-meta').textContent='正在搜索证券…';$('#helper-result').innerHTML='<div class="empty"><div class="empty-mark">↗</div><p>正在检索匹配的 A 股与可转债…</p></div>';
 try{const body={query:$('#helper-search-q').value.trim(),scope:$('#helper-search-scope').value,limit:Number($('#helper-search-limit').value)||20,include_delisted:$('#helper-search-delisted').checked,provider:$('#helper-search-provider').value};const r=await api('/api/helpers/search-securities','POST',body);renderHelperResult(r,'search');await loadStatus()}
 catch(err){$('#helper-result-meta').textContent='搜索未完成';$('#helper-result').innerHTML=`<div class="error">${esc(err.message).replaceAll('\n','<br>')}</div>`}
 finally{b.disabled=false}
};
async function loadHelperCapabilities(){
 const box=$('#helper-capability-matrix');if(!box)return;
 try{
  const res=await api('/api/helpers/capabilities');
  const h=res.helpers||{},cal=h.trade_calendar?.providers||{},stock=h.market_symbols?.scopes?.stock||{},cb=h.market_symbols?.scopes?.convertible_bond||{},srch=h.search_securities?.providers||{};
  const badgeMap={native:'原生完整',index_derived:'指数推导',full_historical:'全量含历史',full_current:'全量当前',screener:'筛选器',stock_only:'仅 A 股',partial:'截断样例',unsupported:'不支持'};
  const cell=info=>info?`<span class="badge">${esc(badgeMap[info.support]||info.support)}</span><br><small>${esc(info.tool||'')}</small><br><small>${esc(info.summary||'')}</small>`:'—';
  box.innerHTML=`<table><thead><tr><th>数据源</th><th>状态</th><th>交易日历</th><th>全市场 A 股代码</th><th>全市场可转债代码</th><th>搜索证券</th></tr></thead><tbody>${Object.keys(res.providers||{}).map(n=>{const st=res.providers[n]||{};return `<tr><td><strong>${esc(providerLabel(n))}</strong></td><td><span class="badge">${st.available?'可用':st.enabled?'未配置':'已停用'}</span></td><td>${cell(cal[n])}</td><td>${cell(stock[n])}</td><td>${cell(cb[n])}</td><td>${cell(srch[n])}</td></tr>`}).join('')}</tbody></table>`;
 }catch(e){box.innerHTML=`<p class="note">${esc(e.message)}</p>`}
}
loadHelperCapabilities();
