'use strict';
const $=s=>document.querySelector(s),body=$('#body');
const esc=x=>String(x??'—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const json=x=>esc(JSON.stringify(x,null,2)),num=n=>n.toLocaleString('zh-CN');
const stamp=t=>t?new Date(typeof t==='number'?t*1000:t).toLocaleString('zh-CN',{hour12:false}):'—';
const pct=(a,b)=>b?(100*a/b).toFixed(1)+'%':'无分母';
const box=(name,html)=>'<section><h2>'+name+'</h2>'+html+'</section>';
const fold=(name,data)=>'<details><summary>'+esc(name)+'</summary><pre>'+json(data)+'</pre></details>';
const kpis=items=>'<div class="kpis">'+items.map(([title,value,c])=>'<div class="kpi">'+esc(title)+'<b style="--c:'+(c||'#edf5ff')+'">'+esc(value)+'</b></div>').join('')+'</div>';
const table=(cols,rows)=>'<div class="scroll"><table><thead><tr>'+cols.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
const stages={queued:'#b0becf',working:'#5bb7ff',waiting_review:'#f6c463',waiting_answer:'#cb9bff',blocked:'#ff828c',idle:'#64dec2',undelivered:'#ff9976'};
const agents={codex:'#76bbff',pi:'#c59cff',dsh:'#65e3c1',hermes:'#ffb264'};
const color=(map,key)=>map[key]||'#9caec5';
const legend=(counts,map)=>'<div class="legend">'+Object.entries(counts).map(([k,n])=>'<span><i style="--c:'+color(map,k)+'"></i>'+esc(k)+' '+n+'</span>').join('')+'</div>';
let controller,filters={agent:'',stage:'',hours:'',limit:'40'},days=7,scroll=0,view;
async function api(path){
 const r=await fetch('/api/'+path,{signal:controller.signal}),j=await r.json();
 if(!r.ok)throw Error(j.error);return j;
}
function graph(d){
 const select=(key,label,values)=>'<select aria-label="'+label+'" id="'+key+'">'+values.map(([v,t])=>'<option value="'+esc(v)+'" '+(filters[key]===String(v)?'selected':'')+'>'+esc(t)+'</option>').join('')+'</select>';
 const all=(label,o)=>[['',label],...Object.keys(o).map(k=>[k,k])];
 body.innerHTML=kpis([['全部工单',d.tickets.length],['执行中 · working',d.stages.working||0,stages.working],['等待验收 · review',d.stages.waiting_review||0,stages.waiting_review],['阻塞 · blocked',d.stages.blocked||0,stages.blocked]])+
 '<div class="filters">'+select('agent','全部执行者',all('全部执行者',d.agents))+select('stage','全部阶段',all('全部阶段',d.stages))+select('hours','时间范围',[['','全部时间'],[24,'24 小时'],[168,'近 7 天'],[720,'近 30 天']])+select('limit','数量',[[10,'最近 10 张'],[40,'最近 40 张'],[100,'最近 100 张'],['','不限数量']])+'<button id="reset">重置</button></div>'+
 '<section><div class="row"><h2 id="shown"></h2>'+legend(d.agents,agents)+'</div>'+legend({...Object.fromEntries(Object.keys(stages).map(k=>[k,0])),...d.stages},stages)+'<div class="board"></div></section>';
 function paint(){
  const tickets=d.tickets.filter(t=>(!filters.agent||filters.agent===t.agent)&&(!filters.stage||filters.stage===t.stage)&&(!filters.hours||d.at-t.created_at<=filters.hours*3600)).slice(0,+filters.limit||Infinity);
  const lanes=new Map();
  for(const t of tickets){const k=t.thread||t.id;if(!lanes.has(k))lanes.set(k,[]);lanes.get(k).unshift(t)}
  $('#shown').textContent='派单路径　'+tickets.length+' 票 / '+lanes.size+' 泳道';
  $('.board').innerHTML=[...lanes].map(([thread,ts],i)=>'<div class="lane"><div class="origin" title="'+esc(thread)+'">'+(i?'↳ ':'<div class="source">◆ Hermes</div>')+esc(thread.slice(-8))+'</div>'+ts.map(t=>
   '<a class="node" style="--agent:'+color(agents,t.agent)+'" href="#ticket/'+encodeURIComponent(t.id)+'"><span class="agent">'+esc(t.agent)+'<span class="id">#'+esc(t.id.slice(0,8))+'</span></span><span class="copy"><span class="title">'+esc(t.title.replace(/^#+\s*/,'' )||t.id)+'</span><span class="id">'+esc((t.workspace||'').replaceAll('\\','/').split('/').pop())+'　·　AIO '+esc(t.profile)+'</span></span><span class="pill" style="--c:'+color(stages,t.stage)+'"><i></i>'+esc(t.stage)+'</span><time>'+stamp(t.created_at)+'</time></a>').join('')+'</div>').join('')||'没有匹配的工单';
 }
 document.querySelectorAll('select').forEach(s=>s.onchange=()=>{filters[s.id]=s.value;paint()});
 $('#reset').onclick=()=>{filters={agent:'',stage:'',hours:'',limit:'40'};graph(d)};paint();
}
function message(m){
 const parts=Array.isArray(m.parts)?m.parts:[m.parts];
 return '<div class="msg '+(m.role==='user'?'user':'')+'"><div class="row"><b>'+esc(m.role)+'</b><time>'+stamp(m.ts)+' · '+esc(m.taskId)+'</time></div>'+parts.map(p=>p?.kind==='text'?String(p.text).split('```').map((s,i)=>i%2?'<pre>'+esc(s)+'</pre>':'<div class="text">'+esc(s)+'</div>').join(''):fold(p?.kind||'原始数据',p)).join('')+'</div>';
}
function eventCard(e,created){
 const c=({outcome:'#64dec2',workflow_attempt:'#74bdff',blocked_report:'#ff9381',executor_error:'#ff9381',no_progress:'#ffd16d',stall:'#ffd16d',cancel:'#ff9381'})[e.kind]||'#9eafc6';
 const p=e.payload;
 return '<details class="event" style="--c:'+c+'"><summary><b>'+esc(e.kind)+'</b>　#'+e.seq+' <time>+'+Math.round(e.at-created)+' s · '+stamp(e.at)+'</time><p>'+esc(String(p.summary||p.report_status||p.attempt_id||p.reason||JSON.stringify(p)).slice(0,110))+'</p></summary><pre>'+json(p)+'</pre></details>';
}
async function detail(id){
 const key='?id='+id;
 const [d,m]=await Promise.all([api('ticket'+key),api('messages'+key)]);
 const t=d.ticket;
 const fields=['profile_digest','expected_binding_id','observed_binding_id','generation','native_session_id','catalog_digest','node_id','attempt_no','run_id','workflow_id'];
 const bindings=d.attempts.map(a=>'<h3>尝试 '+esc(a.attempt_no)+' · '+esc(a.observed_binding_id||'未绑定')+'</h3>'+table(['字段','值'],fields.map(k=>[k,a[k]===''||a[k]==null?'未绑定':a[k]]))).join('')||'未绑定 · 无 workflow_attempt';
 const tasks=d.tasks.map(a=>'<h3>'+esc(a.taskId)+' · '+esc(a.state)+'</h3><p>'+stamp(a.createdAt)+' → '+stamp(a.updatedAt)+'</p><p>深度 '+esc(a.delegationDepth)+' · '+json(a.visitedAgents)+'</p>'+(a.error?'<pre>'+json(a.error)+'</pre>':'')).join('')||'没有关联任务';
 const artifacts=d.tasks.flatMap(a=>Array.isArray(a.artifacts)?a.artifacts:[]).map(a=>fold(a.path||a.uri||a.parts?.find(p=>p.path||p.uri)?.path||a.parts?.find(p=>p.uri)?.uri||((a.name||a.artifactId)+' · 未提供路径'),a)).join('')||'无产物记录';
 body.innerHTML='<a href="#graph">← 返回派单图</a>'+box(esc(t.agent)+'　#'+esc(t.id)+'　·　'+esc(t.stage),'<div class="stack"><p>'+esc((t.work_summary||'').slice(0,320))+'</p><p class="good">'+esc((t.last_report?.summary||'').slice(0,440))+'</p><p>'+esc(t.workspace)+'　·　'+esc(t.thread)+'　·　rounds '+esc(t.rounds)+'　·　done '+esc(t.done)+'</p><p class="bad">阻塞原因 '+esc(t.blocked_reason||'无')+'　待答 '+esc(t.pending_question||'无')+'</p>'+fold('Mandate · 执行权限',t.mandate)+fold('完整工单',t)+'</div>')+
 '<div class="split"><div>'+box('执行回放','<div class="chat"><button id="older">加载更早消息 ↑</button><div id="stream"></div></div>')+box('Contactor 任务',tasks)+box('产物',artifacts)+'</div><div>'+box('账本时间线 · 相对建票','<div id="events"></div><button id="more">加载更早事件</button>')+box('AIO 身份 / 绑定',bindings)+'</div></div>';
 const chat=$('.chat'),older=$('#older'),more=$('#more');
 let first,last;
 function append(data){
  first=data.messages[0];older.hidden=!data.more;
  $('#stream').insertAdjacentHTML('afterbegin',data.messages.map(message).join('')||'暂无消息');
 }
 function timeline(data){
  last=data.events.at(-1);more.hidden=!data.more;
  $('#events').insertAdjacentHTML('beforeend',data.events.map(e=>eventCard(e,t.created_at)).join('')||'暂无事件');
 }
 append(m);timeline(d);chat.scrollTop=chat.scrollHeight;
 older.onclick=async()=>{
  if(older.disabled||older.hidden)return;older.disabled=true;
  try{const data=await api('messages'+key+'&ts='+first.ts+'&cursor='+encodeURIComponent(first.messageId));
   const h=chat.scrollHeight;append(data);chat.scrollTop+=chat.scrollHeight-h;
  }catch(e){older.textContent=e.message}finally{older.disabled=false}
 };
 chat.onscroll=()=>{if(chat.scrollTop<24)older.click()};
 more.onclick=async()=>{more.disabled=true;try{timeline(await api('ticket'+key+'&before='+last.seq))}catch(e){more.textContent=e.message}finally{more.disabled=false}};
}
function chart(d,k,c){
 const dates=Object.keys(d.trend),vals=dates.map(day=>d.trend[day][k]||0),max=Math.max(1,...vals);
 return '<svg class="chart" viewBox="0 0 600 90" preserveAspectRatio="none" role="img" aria-label="'+k+' 每日趋势">'+vals.map((n,i)=>{
  const w=600/dates.length,h=80*n/max;
  return '<rect x="'+(w*i+2)+'" y="'+(86-h)+'" width="'+(w-4)+'" height="'+(h+2)+'" rx="2" fill="'+c+'" opacity="'+(n?1:.18)+'"><title>'+dates[i]+' · '+n+'</title></rect>'
 }).join('')+'</svg><div class="row muted"><span>'+dates[0]+'</span><span>'+dates.at(-1)+'</span></div>';
}
function bars(o){
 const total=Object.values(o).reduce((a,b)=>a+b,0);
 return Object.entries(o).map(([k,n])=>'<div class="row">'+esc(k)+'<b>'+num(n)+' · '+pct(n,total)+'</b></div><div class="bar"><div style="width:'+100*n/total+'%"></div></div>').join('');
}
function ops(d){
 const series=[['session','会话','#69e1bd'],['message','消息','#77b5ff'],['tool_call','工具调用','#c6a0fd']];
 body.innerHTML='<div class="row"><p>本机日期 · 最近 '+days+' 天（含今日）</p><div><button id="week">7 天</button> <button id="month">30 天</button></div></div><br>'+
 kpis([...series.map(([k,label,c])=>[label,num(Object.values(d.trend).reduce((s,r)=>s+(r[k]||0),0)),c]),['全库投递成功率',pct(d.delivery.sent||0,d.counts.delivery)]])+
 '<div class="columns"><div>'+box('每日趋势',series.map(([k,label,c])=>'<h3>'+label+' <time>最新记录 '+stamp(d.latest[k])+'</time></h3>'+chart(d,k,c)).join('')+'<p class="muted">浅色基线表示无记录，可能尚未同步。</p>')+'</div><div>'+box('派单状态 · Dispatch',bars(d.dispatch))+box('投递状态 · Delivery',bars(d.delivery))+box('全库行数',legend(d.counts,{}))+'</div></div>'+
 box('最近产物',table(['时间','工单','路径','字节'],d.artifacts.map(a=>[stamp(a.event_ts),a.ticket_id,a.path,a.bytes])))+
 box('最近 CU 运行',table(['ID','仓库','开始','退出码','秒','测试摘要'],d.runs.map(a=>[a.cu_id,a.repo,stamp(a.started_at),a.exit_code,a.ended_at?Math.round(a.ended_at-a.started_at):null,a.test_summary])));
 $(days===7?'#week':'#month').className='on';
 $('#week').onclick=()=>{days=7;load()};$('#month').onclick=()=>{days=30;load()};
}
function evaluation(d){
 let html='';
 if(d.runs){
  const states=d.runs.map(r=>r.execution_status),count=k=>states.filter(s=>s===k).length;
  const ok=count('success')+count('succeeded')+count('ok')+count('passed'),fail=count('failed')+count('fail');
  html=kpis([['执行通过率 · 排除 blocked',pct(ok,ok+fail)],['阻塞占比',pct(count('blocked'),states.length)],['有效评分',d.grades.filter(g=>g.grade_status==='valid').length+' / '+d.grades.length],['资产索引库',num(d.size)+' B']])+
   box('近期运行 · 最多 100 条','<p class="muted">执行状态与评分分开统计。'+esc(JSON.stringify(d.counts))+'</p>'+d.runs.map(r=>fold(r.started_at+' · '+r.execution_status+' · '+r.run_id,{...r,assets:d.links.filter(l=>l.run_id===r.run_id)})).join(''))+
   box('评分证据',table(['运行','状态','得分','评分器摘要','原因'],d.grades.map(g=>[g.run_id,g.grade_status,g.score,g.grader_digest,g.reason])))+
   box('资产索引',table(['时间','类型','URI','字节'],d.assets.map(a=>[a.created_at,a.kind,a.uri,a.bytes])));
 }
 body.innerHTML=box('数据接入','<div class="stack"><p>'+esc(d.evidence_error||'asset_index.db · 真实执行证据')+'</p><p>月花费 / cost_per_ok：未接入 · 缺完整计费记录（run.cost.usd）。</p><p>题目集、保留与配额：未接入 · 缺题库清单及 retention 策略源。</p>'+esc(d.sample_error||'')+(d.samples||[]).map(s=>fold('样例快照 · 不计入真实评测',s)).join('')+'</div>')+html;
}
async function load(){
 const [route,id]=location.hash.slice(1).split('/');
 const names={graph:['派单图','DISPATCH'],ticket:['节点详情','EXECUTION'],ops:['数据中台','OPERATIONS'],evaluation:['评测中台','EVALUATION'],profiles:['AIO 身份','CAPABILITIES']};
 const key=Object.hasOwn(names,route)?route:'graph';
 if(view==='graph')scroll=window.scrollY;
 controller?.abort();controller=new AbortController();view=key;
 document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('current',a.hash==='#'+(key==='ticket'?'graph':key)));
 $('h1').textContent=names[key][0];$('#tag').textContent=names[key][1];$('#sync').textContent='读取中…';body.textContent='正在读取本地数据库…';
 try{
  if(key==='ticket')await detail(id);
  else if(key==='graph')graph(await api('graph'));
  else if(key==='ops')ops(await api('ops?days='+days));
  else if(key==='evaluation')evaluation(await api('evaluation'));
  else body.innerHTML=box('能力模板 · 不代表工单已绑定',(await api('profiles')).profiles.map(p=>fold(p.profile_id+' · r'+p.revision+'　'+p.purpose,p)).join(''));
  $('#sync').textContent='读取于 '+new Date().toLocaleTimeString();
  window.scrollTo(0,key==='graph'?scroll:0);
 }catch(e){if(e.name!=='AbortError'){body.textContent='读取失败 · '+e.message;$('#sync').textContent='未接入'}}
}
$('#refresh').onclick=load;window.onhashchange=load;load();

