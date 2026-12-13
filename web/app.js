import {retiredDraft,stepState} from './model.js';
import {detailModal} from './detail-modal.js';
import {hostView,resourceView,summarizeResources,MonitorHistory} from './monitor.js';
const monitorHistory=new MonitorHistory();
let hostSnapshot=null,hostRequest=null;
const $=s=>document.querySelector(s),$$=s=>[...document.querySelectorAll(s)];
let state={tasks:[],selected:new URL(location.href).searchParams.get('task')},revision=0,heartbeat=null,filter='all',query='',detailTab='overview',selectedStep=null,dragId=null,touchDrag=false,busy=false,timer,stopTarget=null;
let serviceConnected=false,taskDeleteSupported=false,historyActionPending=false;
let composingSearch=false;
let openChecksTask=null,versionTarget=null,versionPending=false;
const narrowDetail=matchMedia('(max-width:800px)');
let detailReturn=null;
let renderedTask=null,renderedStep=null,renderedAttempt=null;
let rowSnapshots=new Map();
function taskSnapshot(task){
 return task?JSON.stringify([task.id,task.digest??null,task.version??null]):null;
}
const modal=detailModal($('#detail'),{onClose:closeDetail,returnFocus:()=>{
 if(!detailReturn)return;
 const row=document.querySelector('[data-id="'+CSS.escape(detailReturn.task)+'"]');
 (row||$('#refresh')).focus({preventScroll:true});
 window.scrollTo(...detailReturn.scroll);
 detailReturn=null;
}});
function closeDetail(){document.body.classList.remove('detail-open');modal.sync(false);}
narrowDetail.addEventListener('change',()=>{if(!narrowDetail.matches)closeDetail();});
let interactionMode='edit';
try{if(localStorage.getItem('gpuq.interactionMode')==='auto')interactionMode='auto';}catch{}
const entryMode=new URL(location.href).searchParams.get('mode');
if(['edit','auto'].includes(entryMode)){
 interactionMode=entryMode;
 try{localStorage.setItem('gpuq.interactionMode',interactionMode);}catch{}
 const cleanURL=new URL(location.href);cleanURL.searchParams.delete('mode');
 try{history.replaceState(null,'',cleanURL.href);}catch{}
}
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const queued=t=>['queued','waiting_gpu','checking_resources','dispatching'].includes(t.state);
const reorderable=t=>queued(t)&&!t.claimed_at&&t.state!=='dispatching';
const group=t=>t.review_closed===true?'stopped':queued(t)?'queued':['starting','running','stopping'].includes(t.state)?'running':(['stopped','cancelled'].includes(t.state)||retiredDraft(t))?'stopped':['failed','interrupted','blocked','execution_unknown'].includes(t.state)?'failed':t.state;
const labels={stopping:'已请求停止',stopped:'已证实终止',cancelled:'已取消',superseded:'已被替代',withdrawn:'已撤回',ready:'等待点击开始',queued:'等待执行',waiting_gpu:'等待 GPU',checking_resources:'核查资源',dispatching:'正在投放',starting:'启动中',running:'运行中',failed:'步骤失败',completed:'已完成',interrupted:'运行中断',blocked:'需要核查',execution_unknown:'执行状态待核查'};
function taskTime(value) {
 if(typeof value==='number')return value>0&&Number.isFinite(value)?value*1000:NaN;
 return typeof value==='string'&&/(Z|[+-]\d{2}:?\d{2})$/i.test(value)?Date.parse(value):NaN;
}
const detailClock=new Intl.DateTimeFormat('zh-CN',{
 timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23',
});
function detailTime(at) {
 if(!Number.isFinite(at)||Math.abs(at)>8640000000000000)return '';
 const parts=Object.fromEntries(detailClock.formatToParts(at).map(({type,value})=>[type,value]));
 return `${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
}
const date=value=>detailTime(taskTime(value))||'—';
function toast(text){$('#toast').textContent=text;$('#toast').classList.add('show');clearTimeout(timer);timer=setTimeout(()=>$('#toast').classList.remove('show'),4000);}
async function api(path,data,signal){const response=await fetch(path,{method:data?'POST':'GET',credentials:'same-origin',headers:data?{'content-type':'application/json','x-gpuq-action':'1'}:{},body:data?JSON.stringify(data):undefined,cache:'no-store',signal});const body=await response.json();if(!response.ok)throw Object.assign(new Error(body.error||'连接任务台失败'),{status:response.status});return body;}
function apply(data){
 serviceConnected=true;
 state.tasks=data.tasks;
 taskDeleteSupported=data.capabilities?.task_delete===true;
 revision=data.revision;
 heartbeat=data.heartbeat;
 const missing=!state.tasks.some(t=>t.id===state.selected);
 if(missing)state.selected=state.tasks[0]?.id;
 render();
 // A removed record must not leave a replacement or an empty dialog in place.
 if(missing&&modal.opened)closeDetail();
}
// Only the two read-only polls get a deadline. Never cancel or replay a write.
async function readSnapshot(path,controller=new AbortController()){
 let deadline;
 const timeout=new Promise((_,reject)=>{
  deadline=setTimeout(()=>{
   reject(new Error('读取状态超时'));
   controller.abort();
  },15000);
 });
 try{return await Promise.race([api(path,undefined,controller.signal),timeout]);}
 finally{clearTimeout(deadline);}
}

function ageReadings(){
 if(!serviceConnected)return;
 renderResource();
 renderMonitor();
 renderHostMonitor();
}

async function load(){
 if(busy||dragId||touchDrag||versionPending){ageReadings();return;}
 busy=true;
 const initialRevision=revision;
 try{
  const data=await readSnapshot('/api/state');
  if(!versionPending&&revision===initialRevision)apply(data);
  // A slow account sampler must not block task and GPU refreshes.
  if(serviceConnected)void loadHostMonitor();
 }catch(error){
  if(versionPending||revision!==initialRevision)return;
  serviceConnected=false;
  hostRequest?.abort();
  hostRequest=null;
  markHostUnavailable();
  renderResource();
  renderMonitor();
  $('#connection-note').innerHTML='<span>!</span><span>'+esc(error.message)+'。刷新可重试；已运行任务由服务器继续执行。</span>';
  $('.prototype-tag').textContent='连接异常';
 }finally{busy=false;}
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)ageReadings();});
const queueLabels = {
 feishu_auth: '等待飞书本人授权', predecessor: '等待前序任务',
 checking_resources: '资源状态核查中', request_unknown: '申请回执待核查',
 request_submitted: '资源申请已提交，等待平台', resource_ready: '资源就绪，等待投放',
 probing: '正在探测已有 GPU', probe_timeout: '旧 GPU 探测超时',
 replacement_submitting: '正在提交补申请',
 replacement_submitted: '已补申请，等待平台',
 compute_receipt: '等待计算投放回执', waiting_claim: '等待 GPU 执行入口领取',
};
const taskLabel = t => t.review_closed===true ? '已异常结案' : queueLabels[t.queue_stage] || labels[t.state] || t.state;
function statusTime(value) {
 return detailTime(taskTime(value))||'时间暂无记录';
}
function phaseText(task) {
 return `${task.phase || taskLabel(task)} · ${statusTime(task.phase_updated_at)}`;
}
function progressText(task) {
 const progress=task.progress;
 if (!progress?.source) return '';
 const stamp=statusTime(progress.updated_at);
 if (['training_log','archived_training_log'].includes(progress.source)) {
  const counts=[['epoch','Epoch','total_epochs'],['step','Step','total_steps']]
   .filter(([key])=>Number.isFinite(progress[key]))
   .map(([key,label,total])=>`${label} ${progress[key]}${progress[total] ? '/'+progress[total] : ''}`);
  const archived=progress.source==='archived_training_log';
  const source=archived ? '存档训练日志' : '训练日志';
  const name=task.steps[progress.step_index];
  return [...counts, name ? `${source}（${name}）` : source,
   `${archived ? '步骤' : '日志'}更新时间 ${stamp}`].join(' · ');
 }
 const source={step_log:'步骤日志', runner_status:'执行器状态', queue_state:'队列状态'}[progress.source];
 return source ? `暂无结构化训练进度 · ${source} · 最近更新 ${stamp}` : '';
}
function trainingBar(task) {
 const {step,total_steps:total}=task.progress || {};
 if (task.state!=='running' || !Number.isFinite(step) || !Number.isFinite(total) || total<=0) return '';
 return `<div class="row-progress" aria-hidden="true"><i style="width:${Math.min(100,Math.max(0,step/total*100))}%"></i></div>`;
}
function taskEvidence(task) {
 const progress=progressText(task);
 return [
  task.state==='ready' ? '' : `<div class="task-subtitle">${esc(phaseText(task))}</div>`,
  progress ? `<div class="task-subtitle">${esc(progress)}</div>` : '',
 ].join('');
}
function renderFeishuAuth(){
 const auth=heartbeat?.feishu_auth;
 const panel=$('#feishu-auth');
 panel.hidden=auth?.state!=='blocked';
 if(!panel.hidden){
  $('#feishu-auth-reason').textContent=`${auth.message}。最近核查 ${date(auth.checked_at)}，最近核验成功 ${date(auth.last_success_at)}。`;
 }
}
$('#copy-feishu-auth').addEventListener('click',()=>copy('gpuq auth'));
function queueDetails(task){
 const resource=(heartbeat?.resources||[]).find(r=>r.id===task.request_uuid);
 const recorded=resource?.recorded_phase;
 const request=recorded==='submitted'?'已提交':(['submitting','submission_unknown'].includes(recorded)?'回执待核查':task.request_uuid?'已有申请记录':'未申请');
 const compute=task.job_uuid?'已投放':task.claimed_at?'投放回执待核查':'尚未投放计算';
 return [phaseText(task), `最近队列核查 ${date(heartbeat?.checked_at)} · 最近成功 ${date(heartbeat?.last_success_at)}`,
         `资源申请 ${request}${task.request_uuid?' · '+task.request_uuid:''} · ${compute}`].join('\n');
}
function detailEvidence(task) {
 const phase=queued(task) ? queueDetails(task) : phaseText(task);
 const progress=progressText(task);
 if (task.state==='ready') return '';
 return `<div class="notice">${esc([phase,progress].filter(Boolean).join('\n')).replaceAll('\n','<br>')}</div>`;
}
function badge(t){return `<span class="badge ${group(t)}">${t.state==='running'?'● ':''}${esc(taskLabel(t))}</span>`;}
function detailFocusTarget(){
 if(modal.opened)return $('#back-to-tasks')||$('#detail');
 if(narrowDetail.matches)return $('#refresh');
 return $('#detail h2')||$('#refresh');
}

function logViewport(){
 const log=$('#step-log');
 if(!log?.firstChild||!log.clientHeight||(narrowDetail.matches&&!modal.opened))return null;
 const selection=document.getSelection();
 // A selection of the entire region may use the pre itself as an endpoint.
 const offset=(node,index)=>node===log.firstChild?index:node===log?(index?log.textContent.length:0):null;
 let range=null;
 if(selection&&!selection.isCollapsed){
  const anchor=offset(selection.anchorNode,selection.anchorOffset);
  const focus=offset(selection.focusNode,selection.focusOffset);
  if(anchor!==null&&focus!==null)range=[anchor,focus];
 }
 return {
  attempt:renderedAttempt,source:log.dataset.source,text:log.textContent,top:log.scrollTop,
  reading:log.scrollHeight-log.clientHeight-log.scrollTop>1||range!==null||log.dataset.held==='true',
  range,
 };
}

function restoreLog(view){
 const log=$('#step-log');
 if(!log?.firstChild)return;
 const note=$('#log-note'),label=note.textContent,latest=log.textContent;
 const jump=()=>{
  if(log.dataset.held){
   log.textContent=latest;
   delete log.dataset.held;
   note.textContent=label;
  }
  log.scrollTop=log.scrollHeight;
 };
 $('#log-latest').onclick=()=>{
  log.focus();
  const selection=document.getSelection();
  if(selection&&(selection.anchorNode===log.firstChild||selection.anchorNode===log))selection.removeAllRanges();
  jump();
 };
 if(!view?.reading||view.attempt!==renderedAttempt||view.source!==log.dataset.source){
  jump();
  return;
 }
 // A rolling tail can replace lines above the viewport. Never apply the
 // reader's offsets to different text, or to another task, step or source.
 if(!latest.startsWith(view.text)){
  log.textContent=view.text;
  log.dataset.held='true';
  note.textContent=label+' · 旧片段';
 }
 if(view.range){
  const [anchor,focus]=view.range;
  document.getSelection().setBaseAndExtent(log.firstChild,anchor,log.firstChild,focus);
 }
 log.scrollTop=view.top;
}

function preserveContext(update){
 const active=document.activeElement;
 const row=active?.closest('[data-id]');
 const task=row?.dataset.id;
 const previousRow=rowSnapshots.get(task);
 const previousTask=renderedTask,previousStep=renderedStep;
 const inDetail=active?.closest('#detail');
 const selector=active?.matches('.task-row')?'.task-row':active?.matches('.grip')?'.grip':active?.dataset.move?'[data-move="'+active.dataset.move+'"]':active?.dataset.start?'[data-start]':null;
 const detailKey=active?.dataset.step!==undefined?'[data-step="'+active.dataset.step+'"]':active?.dataset.detailTab?'[data-detail-tab="'+active.dataset.detailTab+'"]':active?.dataset.detailStart?'[data-detail-start]':active?.hasAttribute('data-detail-version')?'[data-detail-version]':active?.dataset.detailStop?'[data-detail-stop]':active?.dataset.detailDelete?'[data-detail-delete]':active?.dataset.versionTask?'[data-version-task="'+CSS.escape(active.dataset.versionTask)+'"]':active?.id?'#'+CSS.escape(active.id):null;
 const oldScroll=[scrollX,scrollY],detailScroll=$('#detail').scrollTop;
 const view=logViewport();
 update();
 const sameTask=previousTask===renderedTask;
 if(active&&!active.isConnected){
  let target;
  if(task&&selector){
   const nextRow=document.querySelector('[data-id="'+CSS.escape(task)+'"]');
   target=nextRow&&selector!=='.task-row'&&previousRow===rowSnapshots.get(task)
    ?nextRow.querySelector(selector):nextRow;
   target??=nextRow||$('#refresh');
  }else if(inDetail&&!sameTask){
   // Do not transfer keyboard focus from one task's action to another's.
   target=detailFocusTarget();
  }else if(detailKey){
   target=document.querySelector(detailKey);
   if(!target&&active.closest('.log-reader'))target=$('[data-detail-tab="logs"]');
  }
  target?.focus({preventScroll:true});
 }
 restoreLog(sameTask&&previousStep===renderedStep?view:null);
 $('#detail').scrollTop=sameTask?detailScroll:0;
 window.scrollTo(...oldScroll);
 modal.ensureFocus();
}
function render(){preserveContext(()=>{renderStats();renderResource();renderFeishuAuth();renderMonitor();renderHostMonitor();renderList();renderDetail();renderMode();});}
function renderStats(){const count=fn=>state.tasks.filter(fn).length;$('#stats').innerHTML=[['待你启动',count(t=>t.state==='ready'),'Agent 已准备好，等待你的决定','◷',''],['执行队列',count(queued),'已批准，可拖动调整顺序','☷',''],['正在运行',count(t=>group(t)==='running'),'顺序执行，空闲时增加并行','▷','running'],['需要处理',count(t=>group(t)==='failed'),'查看原因，已有产物保留','!','attention']].map(([name,value,desc,icon,cls])=>`<div class="stat ${cls}"><div class="stat-top">${name}<span class="stat-icon">${icon}</span></div><div class="stat-value">${String(value).padStart(2,'0')}</div><div class="stat-desc">${desc}</div></div>`).join('');$('#nav-count').textContent=state.tasks.length;}
function renderResource(){
 const resources=heartbeat?.resources||[], releaseNote=$('#resource-policy');
 const releases=resources.map(r=>r.release);
 const release=['pending_interface','armed','confirmed'].map(state=>releases.find(r=>r?.state===state)).find(Boolean);
 releaseNote.hidden=!heartbeat?.resource_policy?.release_when_queue_idle;
 releaseNote.textContent=release?.reason||'已保存空闲时释放的偏好。成员端无主动释放入口。';
 const now=Date.now()/1000;
 const {count,used,total,utilization}=summarizeResources(resources,now,serviceConnected);
 const elapsed=Date.now()-Date.parse(heartbeat?.at);
 const online=serviceConnected&&elapsed>=-5000&&elapsed<120000;
 $('.prototype-tag').textContent=online?'服务器已连接':'等待服务器';
 $('#gpu-value').innerHTML=utilization===null?'—':Math.round(utilization)+'<small>%</small>';
 $('#gpu-bar').style.width=(utilization===null?0:Math.round(utilization))+'%';
 $('#memory-value').innerHTML=used===null?'— <small>GiB</small>':(used/1024).toFixed(1)+' <small>/ '+Math.round(total/1024)+' GiB</small>';
 $('#memory-bar').style.width=(total?used/total*100:0)+'%';
 const pending=resources.filter(r=>r.status==='pending').length;
 const waiting=resources.some(r=>r.status==='online'||r.status==='ready');
 let label='开始任务后核查并复用资源';
 if(!serviceConnected)label='连接异常 · 上次采样非实时';
 else if(count)label=count+' 张 GPU 已采样'+(used===null||utilization===null?' · 指标不完整':'');
 else if(waiting)label='等待有效 GPU 采样';
 else if(pending)label=pending+' 份已有申请等待就绪';
 $('.resource-title div>span').innerHTML=(count?'<i class="green-dot"></i> ':'')+label;
 $('#schedule-label').textContent=state.tasks.filter(t=>group(t)==='running').length>1?'● 复用资源 · 并行中':'● 按顺序执行';$('#schedule-hint').textContent='设备互不重叠且满足显存与负载条件时，最多并行 2 个 GPU 任务';$('#connection-note').innerHTML=`<span>${online?'◈':'◷'}</span><span>${heartbeat?.error&&heartbeat.feishu_auth?.state!=='blocked'?esc(heartbeat.error):online?'服务器已连接。提交只进入待启动列表；点击开始后才会复用或申请 GPU。':'等待服务器同步。启动指令会持久保存，服务连接后再处理。'}${heartbeat?' · 最近同步 '+date(heartbeat.at):''}</span>`;}
function matches(t,status,term){
 if(filter==='queue'&&!['queued','running'].includes(status))return false;
 if(filter==='ready'&&t.state!=='ready')return false;
 if(filter==='history'&&!['failed','completed','stopped'].includes(status))return false;
 return !term||[t.name,t.project,t.agent,t.id].join(' ').toLowerCase().includes(term);
}
function renderList(){
 const positions=new Map(),groups=new Map(),term=query.toLowerCase();
 rowSnapshots=new Map();
 for(const task of state.tasks){
  rowSnapshots.set(task.id,taskSnapshot(task));
  // Ranks and move boundaries belong to the full queue, even during a search.
  if(reorderable(task))positions.set(task.id,positions.size+1);
  const status=group(task);
  if(!matches(task,status,term))continue;
  if(!groups.has(status))groups.set(status,[]);
  groups.get(status).push(task);
 }
 renderHistoryButton();
 let html='';
 for(const [status,title,caption] of [['running','正在运行','流程成功后自动衔接'],['queued','执行队列','仅已批准的任务会运行'],['ready','待你启动','准备完成后，由你决定'],['failed','需要处理','已有产物保留，不自动重跑'],['stopped','已归档','已有快照和产物保留'],['completed','已完成','结果已保存']]){
  const tasks=groups.get(status);
  if(!tasks)continue;
  html+=`<div class="section-label"><span>${title}<span class="count">${tasks.length}</span></span><span class="caption">${caption}</span></div>`;
  for(const t of tasks){
   const pos=positions.get(t.id);
   html+=`<article class="task-row ${t.id===state.selected?'selected':''}" data-id="${t.id}" tabindex="0" aria-label="${esc(t.name)}，${esc(taskLabel(t))}">${reorderable(t)?'<button class="grip" draggable="true" aria-label="拖动排序，或使用上下方向键">⠿</button>':`<span class="task-mark ${group(t)}">${group(t)==='running'?'◉':group(t)==='failed'?'!':t.state==='completed'?'✓':'◇'}</span>`}<div class="task-copy"><div class="task-heading"><span class="task-title">${esc(t.name)}</span><span class="agent ${esc(t.agent.toLowerCase())}">${esc(t.agent)}</span></div><div class="task-subtitle">${esc(t.project)} · ${t.id.slice(0,11)}</div>${taskEvidence(t)}<div class="mini-steps">${t.steps.map((s,i)=>`${i?'<span class="arrow">→</span>':''}<span class="mini-step ${stepState(t,i)}">${stepState(t,i)==='done'?'✓ ':''}${esc(s)}</span>`).join('')}</div>${trainingBar(t)}</div><div class="task-right">${badge(t)}${t.state==='ready'?`<button class="small-start" data-start="${t.id}">开始 →</button>`:reorderable(t)?`<span class="queue-position">队列第 ${pos} 位</span><div class="reorder-buttons"><button data-move="up" aria-label="向前移动" ${pos===1?'disabled':''}>↑</button><button data-move="down" aria-label="向后移动" ${pos===positions.size?'disabled':''}>↓</button></div>`:`<span class="queue-position">${esc(t.elapsed)}</span>`}</div></article>`;
  }
 }
 $('#task-list').innerHTML=html||`<div class="empty">${state.tasks.length?'没有符合条件的任务。':'任务队列为空。'}<br>${state.tasks.length?'试试其他筛选条件。':'让 Codex 或 Claude 准备任务并通过 gpuq submit 提交。'}</div>`;
 bindRows();
 renderMode();
}
function versionDetails(task){
 if(!task.latest_task_id)return '';
 const link=(label,id)=>state.tasks.some(t=>t.id===id)&&id!==task.id
  ?`<button class="button secondary" data-version-task="${esc(id)}">${label} · ${esc(id)}</button>`
  :`<span>${label} · ${esc(id)}</span>`;
 const previous=task.previous_task_id
  ?link(task.version_relation==='retry'?'原失败任务':'上一版本',task.previous_task_id)
  :'';
 const latest=link(task.latest_ready_id?'最新可启动版本':'最新版本',task.latest_task_id);
 return `<div class="detail-meta">${previous}${latest}</div>`;
}
function pipelineStep(task,index,selected){
 const status=stepState(task,index);
 const [label,hint]={
  done:['已完成','成功条件检查通过，产物已保存'],
  failed:['执行失败',task.failureReason||'当前步骤失败'],
  interrupted:['已中断',task.failureReason||'任务已中断，请核对执行记录'],
  unknown:['状态待核查','缺少可确认此步骤结果的回执'],
  stopping:['等待停止确认','已发出停止请求，仍需核实进程是否退出'],
  current:['正在执行','点击查看这个步骤的运行日志'],
  stopped:['已停止','任务已停止，已有产物保留'],
  skipped:['未执行',retiredDraft(task)?'草稿未启动':'流程已停止，后续步骤未执行'],
  pending:['等待执行',index===0?'等待任务开始':'前一步成功后自动开始'],
 }[status];
 const icon={done:'✓',failed:'!',interrupted:'!',unknown:'?',current:''}[status]??index+1;
 return `<button class="pipeline-step ${status} ${index===selected?'active':''}" data-step="${index}">
  <span class="step-circle">${icon}</span>
  <span class="step-top"><b>${esc(task.steps[index])}</b><span>${label}</span></span>
  <div class="step-detail">${esc(hint)}</div>
 </button>`;
}
function renderDetail(){
 const t=state.tasks.find(t=>t.id===state.selected);
 const snapshot=taskSnapshot(t);
 if(snapshot!==renderedTask){
  selectedStep=null;
  detailTab='overview';
  openChecksTask=null;
 }else{
  const oldChecks=$('#detail [data-preflight]');
  if(oldChecks)openChecksTask=oldChecks.open?oldChecks.dataset.preflight:null;
 }
 renderedTask=snapshot;
 renderedAttempt=null;
 if(!t){
  renderedStep=null;
  $('#detail').innerHTML='<div class="empty">选择一个任务<br>查看准备情况和执行步骤</div>';
  return;
 }
 if(!Number.isInteger(selectedStep)||selectedStep<0||selectedStep>=t.steps.length)selectedStep=null;
 const current=Number.isInteger(t.stage)&&t.stage>=0?t.stage:0;
 const index=selectedStep??Math.min(current,t.steps.length-1);
 renderedStep=index;
 if(detailTab==='logs'){
  renderedAttempt=JSON.stringify([t.job_uuid,t.claimed_at,t.steps[index],t.step_records?.[index]?.started_at]);
 }
 const completed=t.steps.filter((_,i)=>stepState(t,i)==='done').length;
 $('#detail').innerHTML=`<div class="detail-header"><button class="button secondary back-to-tasks" id="back-to-tasks">← 返回任务</button><div class="detail-kicker"><span>任务详情 · ${t.id.slice(0,11)}</span>${badge(t)}</div><h2 tabindex="-1">${esc(t.name)}</h2><p class="detail-description">${esc(t.description)}</p><div class="detail-meta"><span class="agent ${esc(t.agent.toLowerCase())}">${esc(t.agent)}</span><span>${date(t.created_at)} 提交 · 北京时间</span></div>${versionDetails(t)}${t.state==='ready'?`<button class="button primary" data-detail-start="${t.id}">▷ 开始这一版任务</button>`:group(t)==='failed'?'<button class="button secondary" id="diagnostic">复制诊断材料</button>':t.review_closed===true||['completed','stopped','cancelled'].includes(t.state)?'<button class="button secondary" id="view-results">查看已保存产物 ↓</button>':''}${versionButton(t)}${controlButtons(t)}${t.gpu_handoff==='awaiting_receipt'&&!queued(t)?'<div class="notice">等待执行器确认归还 GPU 设备</div>':''}${detailEvidence(t)}</div><dl class="detail-summary"><div><dt>资源需求 · Agent 判断</dt><dd>${t.resources.gpus} 卡${t.memory?' · 每卡 '+t.memory+' GB':''}</dd></div><div><dt>运行时长</dt><dd>${esc(t.elapsed)}</dd></div><div><dt>固定版本</dt><dd>${esc(t.version)}</dd></div><div><dt>启动授权</dt><dd>${t.approved_at?date(t.approved_at):t.state==='ready'?'等待你点击开始':'未授权'}</dd></div></dl><div class="detail-body"><div class="detail-section-title"><span>执行步骤</span><span>${completed} / ${t.steps.length} 已完成</span></div><div class="pipeline">${t.steps.map((_,i)=>pipelineStep(t,i,index)).join('')}</div><div class="detail-tabs">${[['overview','准备检查'],['logs','步骤日志'],['results','结果文件'],['events','生命周期']].map(([id,label])=>`<button data-detail-tab="${id}" class="${detailTab===id?'active':''}">${label}</button>`).join('')}</div><div>${detailContent(t,index)}</div></div>`;$('#back-to-tasks')?.addEventListener('click',closeDetail);$('#detail [data-detail-start]')?.addEventListener('click',()=>start(t.id));$('#detail [data-detail-version]')?.addEventListener('click',()=>editVersion(t));$('#detail [data-detail-stop]')?.addEventListener('click',()=>requestStop(t.id));$('#detail [data-detail-delete]')?.addEventListener('click',()=>deleteRecord(t));$$('[data-version-task]').forEach(b=>b.addEventListener('click',()=>select(b.dataset.versionTask)));$('#diagnostic')?.addEventListener('click',()=>copy(`任务：${t.id}\n版本：${t.version}\n状态：${labels[t.state]}\n原因：${t.failureReason||'待核查'}\n申请：${t.request_uuid||'未申请'}\n任务回执：${t.job_uuid||'未提交'}\n${t.step_records.map(s=>s.name+'\n'+(s.log||'')).join('\n')}`));$('#view-results')?.addEventListener('click',()=>{detailTab='results';preserveContext(renderDetail);});$$('[data-step]').forEach(b=>b.addEventListener('click',()=>{selectedStep=Number(b.dataset.step);detailTab='logs';preserveContext(renderDetail);}));$$('[data-detail-tab]').forEach(b=>b.addEventListener('click',()=>{detailTab=b.dataset.detailTab;preserveContext(renderDetail);}));$$('[data-output]').forEach(b=>b.addEventListener('click',()=>copy(b.dataset.output)));renderMode();}
function detailContent(t,index){
 if(detailTab==='logs'){
  const step=t.step_records?.[index]?.log;
  const text=[
   step||(t.entry_log?'此步骤暂无单独日志。任务入口日志：\n'+t.entry_log:''),
   t.stop_log?'停止操作日志：\n'+t.stop_log:'',
  ].filter(Boolean).join('\n\n');
  if(text){
   const source=[step?'步骤日志':t.entry_log?'入口日志':'',t.stop_log?'停止日志':''].filter(Boolean).join('、');
   return `<div class="log-reader">
    <div class="log-toolbar"><span id="log-note">${source}</span>
     <button type="button" id="log-latest" aria-controls="step-log">查看最新</button></div>
    <pre id="step-log" role="region" tabindex="0" aria-labelledby="log-note" data-source="${source}" class="log-box">
${esc(text)}</pre>
   </div>`;
  }
  if(queued(t))return '<pre class="log-box">'+esc(queueDetails(t))+'</pre>';
  return '<div class="notice">这个步骤尚无日志。运行后会自动同步最近的输出。</div>';
 }
 if(detailTab==='results'){const outputs=t.step_records.flatMap(s=>s.outputs||[]);return outputs.length?outputs.map(f=>`<div class="result-file"><span>▧</span><div>${esc(f.name)}<small>${Math.round(f.size/1024)} KB · 保存在本人服务器</small></div><button data-output="${esc(f.path)}">复制路径</button></div>`).join(''):'<div class="notice">步骤成功后，已验证的产物会出现在这里。检查点保存在服务器，不上传大文件。</div>';}if(detailTab==='events')return lifecycle(t);return preflight(t)+`<div class="notice ${group(t)==='failed'?'failure':''}">${esc(t.failureReason||'代码与配置已固定版本。流程按顺序执行，失败即停，不因预计时长到了而停止。')}</div>`;}
async function start(id){if(interactionMode==='auto'){toast('切换到 Edit mode 后可手动启动任务');return;}const t=state.tasks.find(t=>t.id===id);if(!t||t.state!=='ready')return;try{state.selected=id;apply(await api('/api/tasks/'+id+'/start',{digest:t.digest}));toast('已保存启动授权。服务器会先核查并复用资源，必要时申请 GPU。');}catch(error){toast(error.message);await load();}}
const controlActions={
 withdraw:{label:'撤单',description:'任务将移出执行队列。已提交的 GPU 申请仍按平台状态处理。'},
 stop:{label:'停止任务',description:'服务器将请求停止这一执行尝试并核查退出。已写入的日志和产物保留。'},
 close:{label:'异常结案',description:'填写核查依据后，任务将归档。日志与产物保留，GPU 是否归还以执行器或平台回执为准。'},
};
const controlOutcomes={withdrawn:'撤单已确认',stop_requested:'已记录停止请求',review_closed:'已异常结案'};
function controlCopy(snapshot){
 if(snapshot?.action==='withdraw'&&snapshot.state==='ready'){
  return {label:'撤回草稿',description:'草稿将移入历史，原快照保留。'};
 }
 return controlActions[snapshot?.action];
}
function controlButtons(task){
 const action=controlCopy(task.control_action);
 if(action)return `<button class="button danger" data-detail-stop="${esc(task.id)}">${action.label}</button>`;
 if(task.review_closed===true){
  const remove=taskDeleteSupported ? `<button class="button secondary" data-detail-delete="${esc(task.id)}" ${historyActionPending?'disabled':''}>删除任务记录</button>` : '';
  return '<p class="notice">异常已结案 · 核查依据见生命周期时间线</p>'+remove;
 }
 return '';
}
const versionActions={
 revise:{label:'编辑草稿',submit:'保存为新草稿',done:'已保存新版草稿，等待启动'},
 retry:{label:'基于此版重试',submit:'生成重试草稿',done:'已生成重试草稿，等待启动'},
};
function versionButton(task){
 const action=versionActions[task.version_action];
 return interactionMode==='edit'&&action
  ? `<button class="button secondary" data-detail-version>${action.label}</button>` : '';
}
function editVersion(task){
 const action=versionActions[task.version_action];
 if(interactionMode!=='edit'||!action||versionPending)return;
 versionTarget=task;
 const fields=$('#version-form').elements;
 const {gpus,memory_gb,estimated_hours,type}=task.resources;
 const values={title:task.name,description:task.description,gpus,memory_gb,estimated_hours,type,
  runtime_limit_seconds:task.runtime_limit_seconds};
 for(const [name,value] of Object.entries(values)){
  const field=fields.namedItem(name);
  if(field)field.value=value??'';
 }
 $('#version-runtime').hidden=!task.runtime_limit_editable;
 $('#version-title').textContent=action.label;
 $('#version-context').textContent=task.name+' · '+task.version;
 $('#version-error').hidden=true;
 $('#save-version').textContent=action.submit;
 $('#version-dialog').showModal();
}
$('#cancel-version').addEventListener('click',()=>$('#version-dialog').close());
$('#version-dialog').addEventListener('cancel',event=>{if(versionPending)event.preventDefault();});
$('#version-dialog').addEventListener('close',()=>{
 const sameTask=versionTarget&&taskSnapshot(versionTarget)===renderedTask;
 versionTarget=null;
 const edit=sameTask&&$('#detail [data-detail-version]:not(:disabled)');
 (edit||detailFocusTarget())?.focus({preventScroll:true});
});
$('#version-form').addEventListener('submit',async event=>{
 event.preventDefault();
 if(versionPending||!versionTarget||interactionMode!=='edit')return;
 const task=versionTarget, action=task.version_action;
 const fields=event.currentTarget.elements;
 const number=name=>fields.namedItem(name).value===''?null:fields.namedItem(name).valueAsNumber;
 const limit=number('runtime_limit_seconds');
 const body={digest:task.digest,title:fields.title.value,description:fields.description.value,
  resources:{gpus:number('gpus'),memory_gb:number('memory_gb'),
   estimated_hours:number('estimated_hours'),type:fields.type.value}};
 if(task.runtime_limit_editable&&limit!==(task.runtime_limit_seconds??null))body.runtime_limit_seconds=limit;
 const errorMessage=$('#version-error');
 versionPending=true;
 $('#version-fields').disabled=$('#cancel-version').disabled=$('#save-version').disabled=true;
 errorMessage.hidden=true;
 try{
  const data=await api('/api/tasks/'+task.id+'/'+action,body);
  state.selected=data.created_task_id;
  selectedStep=null;
  detailTab='overview';
  if(!['ready','all'].includes(filter))setFilter('all');
  if(detailReturn)detailReturn.task=state.selected;
  apply(data);
  $('#version-dialog').close();
  toast(versionActions[action].done);
 }catch(error){
  errorMessage.textContent=error.message;
  errorMessage.hidden=false;
 }finally{
  versionPending=false;
  $('#version-fields').disabled=$('#cancel-version').disabled=$('#save-version').disabled=false;
 }
});
function preflight(task) {
 const checks=(task.checks||[]).filter(check=>typeof check==='string');
 if(!checks.length)return '';
 return `<details class="preflight" data-preflight="${esc(task.id)}" ${openChecksTask===task.id?'open':''}>
  <summary id="task-preflight-summary">✓ 启动前检查已通过（${checks.length} 项）</summary>
  <ul>${checks.map(check=>`<li>${esc(check)}</li>`).join('')}</ul>
 </details>`;
}
function lifecycle(task) {
 const state=task.state,events=(task.events||[]).filter(event=>typeof event==='string');
 const stepTimes=field=>task.step_records.map(step=>taskTime(step[field])).filter(Number.isFinite).sort((a,b)=>a-b);
 const receipts=task.control_receipts||[];
 const hasReceipt=outcome=>receipts.some(receipt=>receipt.outcome===outcome);
 const entry=(label,at,detail)=>({label,at,detail});
 const saved='代码和配置已固定版本';
 const preparation=['CPU 准备检查通过，等待你在网页点击开始','CPU 准备检查通过，等待本人启动授权',
  'CPU 准备检查已通过','准备检查已通过，等待点击开始'];
 const webApproval='你在网页点击了开始，授权执行这一版完整流程';
 const chatApproval='你在飞书对话确认了这一版任务的启动授权';
 const dispatched='复用可用 GPU，完整流程已提交；每一步成功后才进入下一步';
 const stopRequest='你在网页请求停止任务；已有产物保留，后续步骤不再执行';
 const stopped='已确认任务停止；不会自动重跑；停止任务不等于释放 GPU';
 const withdrawn='草稿已撤回，原快照已保留';
 const finished=['全部步骤成功完成','当前步骤失败，后续步骤停止；已有产物保留',
  '任务达到运行硬时限；进程已退出，已有产物和日志保留'];
 const handled=new Set([saved,...preparation,webApproval,chatApproval,dispatched,stopRequest,stopped,withdrawn,...finished]);
 const finishEvent=events.filter(event=>finished.includes(event)).at(-1);
 const phaseEnd=task.review_closed===true||hasReceipt('review_closed')?NaN:taskTime(task.phase_updated_at);
 const ended=Number.isFinite(phaseEnd)?phaseEnd:stepTimes('finished_at').at(-1);
 const outcomes=[];
 if(finishEvent||['completed','failed'].includes(state)){
  outcomes.push(entry(finishEvent||labels[state],['completed','failed'].includes(state)?ended:undefined));
 }
 if(!hasReceipt('stop_requested')&&!hasReceipt('withdrawn')&&state!=='cancelled'&&
    (task.stop_requested_at||events.includes(stopRequest))){
  outcomes.push(entry('已记录停止请求',taskTime(task.stop_requested_at)));
 }
 if(!hasReceipt('withdrawn')&&(['withdrawn','cancelled'].includes(state)||events.includes(withdrawn))){
  const label=state==='cancelled'?'已移出队列':'已手动撤回，未占用 GPU';
  outcomes.push(entry(label,taskTime(task.withdrawn_at??task.stop_requested_at)));
 }
 if(state==='stopped'||events.includes(stopped)){
  outcomes.push(entry(events.includes(stopped)?stopped:'已证实终止',taskTime(task.stopped_at)));
 }
 if(task.review_closed===true&&!hasReceipt('review_closed')){
  outcomes.push(entry('已异常结案',taskTime(task.review_closed_at)));
 }
 for(const receipt of receipts){
  if(!Object.hasOwn(controlOutcomes,receipt.outcome))continue;
  const detail=[receipt.attempt?.job,receipt.evidence].filter(Boolean).join(' · ');
  outcomes.push(entry(controlOutcomes[receipt.outcome],taskTime(receipt.at),detail));
 }
 const sortTime=at=>Number.isFinite(at)?at:Infinity;
 outcomes.sort((a,b)=>sortTime(a.at)-sortTime(b.at));

 const rows=[];
 if(task.created_at)rows.push(entry('已提交任务',taskTime(task.created_at)));
 if(events.includes(saved))rows.push(entry('代码和配置已保存'));
 if(events.some(event=>preparation.includes(event))){
  rows.push(entry(state==='ready'?'准备检查已通过，等待点击开始':'CPU 准备检查已通过'));
 }
 if(task.approved_at||events.includes(webApproval)||events.includes(chatApproval)){
  const label=task.approval_receipt_id||events.includes(chatApproval)?'已通过飞书确认启动授权':'已确认启动授权';
  rows.push(entry(label,taskTime(task.approved_at)));
 }
 if(task.claimed_at||state==='dispatching')rows.push(entry('正在派发任务',taskTime(task.claimed_at)));
 if(events.includes(dispatched))rows.push(entry(dispatched));
 const started=stepTimes('started_at')[0];
 if(started!==undefined||['starting','running'].includes(state)){
  rows.push(entry(state==='starting'?'执行入口正在核验环境':'任务已开始运行',started));
 }
 for(const event of events){
  if(event.trim()&&!handled.has(event))rows.push(entry(event));
 }
 rows.push(...outcomes);
 return rows.length?`<h3 class="lifecycle-title">生命周期时间线</h3><ol class="lifecycle">${rows.map(row=>
  `<li>${esc([row.label,detailTime(row.at),row.detail].filter(Boolean).join(' · '))}</li>`).join('')}</ol>`:
  '<p class="notice">暂无生命周期记录</p>';
}
const canCleanup=task=>task.review_closed===true||['completed','cancelled'].includes(task.state);
// Cleanup always covers the full history. Never offer it on a partial list.
function searching(){
 return Boolean(composingSearch||query||$('#search').value);
}
function renderHistoryButton(){
 const button=$('#cleanup-history'),count=state.tasks.filter(canCleanup).length;
 button.hidden=filter!=='history'||!taskDeleteSupported||!count;
 const filtered=searching();
 button.disabled=historyActionPending||filtered;
 button.textContent=filtered?'清空搜索后可批量清理':`清理历史（${count}）`;
}
async function updateHistory(action){
 historyActionPending=true;
 renderHistoryButton();
 const remove=$('[data-detail-delete]');
 if(remove)remove.disabled=true;
 try{
  await action();
 }catch(error){
  toast(error.message);
  await load();
 }finally{
  historyActionPending=false;
  preserveContext(()=>{renderHistoryButton();renderDetail();});
 }
}
async function deleteRecord(task){
 if(historyActionPending||!window.confirm(`删除「${task.name}」的任务记录？日志与产物保留。`))return;
 await updateHistory(async()=>{
  apply(await api('/api/tasks/'+task.id+'/delete',{digest:task.digest}));
  toast('已删除任务记录');
 });
}
$('#cleanup-history').addEventListener('click',async()=>{
 if(!taskDeleteSupported||filter!=='history'||historyActionPending||searching())return;
 const ids=state.tasks.filter(canCleanup).map(task=>task.id);
 if(!ids.length||!window.confirm(`清理 ${ids.length} 条已完成、已取消或已异常结案的任务记录？日志与产物保留。`))return;
 let expectedRevision=revision;
 await updateHistory(async()=>{
  for(let offset=0;offset<ids.length;offset+=250){
   const data=await api('/api/tasks/cleanup',{ids:ids.slice(offset,offset+250),revision:expectedRevision});
   expectedRevision=data.revision;
   apply(data);
  }
  toast('已清理历史任务记录');
 });
});
function requestStop(id){
 const task=state.tasks.find(task=>task.id===id), target=task?.control_action;
 const action=controlCopy(target);
 if(!action)return;
 stopTarget=target;
 $('#stop-title').textContent=action.label+'？';
 $('#stop-task-name').textContent=task.name;
 const attempt=target.attempt.job||target.attempt.request||target.attempt.claimed_at||'尚未领取';
 $('#stop-context').textContent=[id,'版本 '+target.digest.slice(0,12),labels[target.state],
  '执行 '+attempt,'确认账号 '+target.actor.account].join(' · ');
 $('#stop-description').textContent=action.description;
 $('#stop-evidence-label').hidden=target.action!=='close';
 $('#stop-evidence').value='';
 $('#stop-error').hidden=true;
 $('#confirm-stop').textContent='确认'+action.label;
 $('#confirm-stop').disabled=false;
 $('#stop-dialog').showModal();
}
async function confirmStop(){
 if(!stopTarget||$('#confirm-stop').disabled)return;
 const target=stopTarget, button=$('#confirm-stop'), cancel=$('#cancel-stop');
 const evidence=$('#stop-evidence'), errorMessage=$('#stop-error');
 const body={digest:target.digest,confirmation:target.token};
 if(target.action==='close'){
  body.evidence=evidence.value.trim();
  if(!body.evidence){
   errorMessage.textContent='请填写核查依据。';
   errorMessage.hidden=false;
   evidence.focus();
   return;
  }
 }
 errorMessage.hidden=true;
 button.disabled=cancel.disabled=evidence.disabled=true;
 try{
  const data=await api('/api/tasks/'+target.task+'/'+target.action,body);
  apply(data);
  $('#stop-dialog').close();
  stopTarget=null;
  toast(controlOutcomes[data.receipt.outcome]);
 }catch(error){
  errorMessage.textContent=error.message;
  errorMessage.hidden=false;
  if(error.status===404||error.status===409){
   stopTarget=null;
   await load();
  }
 }finally{
  button.disabled=!stopTarget;
  cancel.disabled=evidence.disabled=false;
 }
}
async function requestReorder(id,target){if(interactionMode==='auto')return;const ids=state.tasks.filter(reorderable).map(t=>t.id),from=ids.indexOf(id),to=ids.indexOf(target);if(from<0||to<0||from===to)return;ids.splice(to,0,ids.splice(from,1)[0]);try{apply(await api('/api/queue/reorder',{ids,revision}));toast('队列顺序已保存');$(`[data-id="${id}"] .grip`)?.focus();}catch(error){toast(error.message);await load();}}
function move(id,direction){const queue=state.tasks.filter(reorderable),pos=queue.findIndex(t=>t.id===id),target=queue[pos+(direction==='up'?-1:1)];if(target)requestReorder(id,target.id);}
function select(id){
 detailReturn={task:id,scroll:[scrollX,scrollY]};
 // Make the narrow reader measurable before restoring its scroll position.
 if(narrowDetail.matches)document.body.classList.add('detail-open');
 state.selected=id;selectedStep=null;render();
 if(narrowDetail.matches)modal.sync(true);
 else detailReturn=null;
}
function bindRows(){$$('.task-row').forEach(row=>{const id=row.dataset.id;row.addEventListener('click',event=>{if(!event.target.closest('button'))select(id);});row.addEventListener('keydown',event=>{if(event.target===row&&['Enter',' '].includes(event.key)){event.preventDefault();select(id);}});row.querySelector('[data-start]')?.addEventListener('click',()=>start(id));row.querySelectorAll('[data-move]').forEach(button=>button.addEventListener('click',()=>move(id,button.dataset.move)));const grip=row.querySelector('.grip');if(!grip)return;grip.addEventListener('keydown',event=>{if(['ArrowUp','ArrowDown'].includes(event.key)){event.preventDefault();move(id,event.key==='ArrowUp'?'up':'down');}});grip.addEventListener('dragstart',event=>{dragId=id;event.dataTransfer.effectAllowed='move';event.dataTransfer.setData('text/plain',id);row.classList.add('dragging');});grip.addEventListener('dragend',()=>{dragId=null;$$('.drop-target,.dragging').forEach(el=>el.classList.remove('drop-target','dragging'));});row.addEventListener('dragover',event=>{if(!dragId||dragId===id)return;event.preventDefault();row.classList.add('drop-target');});row.addEventListener('dragleave',()=>row.classList.remove('drop-target'));row.addEventListener('drop',event=>{event.preventDefault();const source=dragId;dragId=null;requestReorder(source,id);});let touch=null;grip.addEventListener('pointerdown',event=>{if(interactionMode==='auto'||event.pointerType==='mouse')return;touchDrag=true;touch={y:event.clientY,moved:false,target:null};grip.setPointerCapture(event.pointerId);});grip.addEventListener('pointermove',event=>{if(!touch)return;if(Math.abs(event.clientY-touch.y)>7)touch.moved=true;if(!touch.moved)return;event.preventDefault();$$('.drop-target').forEach(el=>el.classList.remove('drop-target'));const over=document.elementFromPoint(event.clientX,event.clientY)?.closest('.task-row');touch.target=over?.querySelector('.grip')&&over.dataset.id!==id?over.dataset.id:null;if(touch.target)over.classList.add('drop-target');});grip.addEventListener('pointerup',()=>{const target=touch?.moved&&touch.target;touch=null;touchDrag=false;$$('.drop-target').forEach(el=>el.classList.remove('drop-target'));if(target)requestReorder(id,target);});grip.addEventListener('pointercancel',()=>{touch=null;touchDrag=false;});});}
async function copy(text){try{await navigator.clipboard.writeText(text);toast('已复制');}catch{toast('当前浏览器不支持复制');}}
function setFilter(next){filter=next;$$('[data-filter]').forEach(b=>b.classList.toggle('active',b.dataset.filter===filter));$$('[data-nav]').forEach(b=>b.classList.toggle('active',b.dataset.nav===(['queue','history'].includes(filter)?filter:'all')));renderList();}
$$('[data-filter]').forEach(b=>b.addEventListener('click',()=>setFilter(b.dataset.filter)));$$('[data-nav]').forEach(b=>b.addEventListener('click',()=>setFilter(b.dataset.nav)));$('.brand').addEventListener('click',e=>{e.preventDefault();setFilter('all');});
const search=$('#search'),searchWrap=$('#search-wrap'),searchToggle=$('#search-toggle');
function commitSearch(event){
 // A late IME event after closing the field must not reinstate a filter.
 if(searchWrap.hidden){search.value='';return;}
 if(event.type==='compositionend')composingSearch=false;
 if(composingSearch)return;
 if(event.isComposing||query===search.value){renderHistoryButton();return;}
 query=search.value;
 renderList();
}
searchToggle.addEventListener('click',()=>{
 searchWrap.hidden=!searchWrap.hidden;
 searchToggle.setAttribute('aria-expanded',String(!searchWrap.hidden));
 if(!searchWrap.hidden){search.focus();return;}
 composingSearch=false;
 query=search.value='';
 renderList();
});
search.addEventListener('compositionstart',()=>{
 if(searchWrap.hidden)return;
 composingSearch=true;
 renderHistoryButton();
});
search.addEventListener('compositionend',commitSearch);
search.addEventListener('input',commitSearch);
for(const id of ['refresh','refresh-icon'])$('#'+id).addEventListener('click',load);$('#integration').addEventListener('click',()=>$('#integration-dialog').showModal());for(const id of ['close-dialog','close-dialog-bottom'])$('#'+id).addEventListener('click',()=>$('#integration-dialog').close());
$('#confirm-stop').addEventListener('click',confirmStop);$('#cancel-stop').addEventListener('click',()=>{$('#stop-dialog').close();stopTarget=null;});
$('#stop-dialog').addEventListener('cancel',event=>{if($('#cancel-stop').disabled)event.preventDefault();else stopTarget=null;});
function renderMode(){
 const auto=interactionMode==='auto';
 document.body.dataset.mode=interactionMode;
 $('#mode-label').textContent=auto?'Auto mode':'Edit mode';
 $('#interaction-mode').setAttribute('aria-pressed',String(auto));
 $('#mode-hint').textContent=auto?'监看已授权队列自动执行；新任务仍需切回 Edit 后点击开始。':'编辑队列，手动启动准备好的任务。';
 $$('[data-start],[data-detail-start],[data-move],.grip').forEach(button=>{
  if(auto){if(!button.disabled)button.dataset.modeDisabled='true';button.disabled=true;}
  else if(button.dataset.modeDisabled){button.disabled=false;delete button.dataset.modeDisabled;}
  if(button.classList.contains('grip'))button.draggable=!auto;
 });
 $('.list-footer span:first-child').textContent=auto?'Auto mode · 自动同步运行进度':'⠿ 拖动队列左侧手柄调整顺序';
}
function toggleMode(){
 if(dragId||touchDrag)return;
 interactionMode=interactionMode==='edit'?'auto':'edit';
 try{localStorage.setItem('gpuq.interactionMode',interactionMode);}catch{}
 render();
}
$('#interaction-mode').addEventListener('click',toggleMode);
document.addEventListener('keydown',event=>{
 if(event.key!=='Tab'||!event.shiftKey||event.ctrlKey||event.altKey||event.metaKey||event.repeat||event.isComposing)return;
 if(modal.opened||event.target.closest('input,textarea,select,[contenteditable],dialog[open],.log-reader'))return;
 event.preventDefault();toggleMode();
});


function renderMonitor(){
 const resources=heartbeat?.resources||[],now=Date.now()/1000;
 monitorHistory.update(resources,now,serviceConnected);
 const statuses={online:'在线',pending:'申请等待中',ready:'等待采样',unknown:'状态待核查',closed:'已关闭'};
 const metric=(value,suffix='')=>value===null?'—':`${esc(value)}${suffix}`;
 $('#server-resources').innerHTML=resources.map(resource=>{
  const view=resourceView(resource,now,serviceConnected),samples=monitorHistory.samples.get(view.id)||[];
  const points=samples.map(sample=>`${((sample.at-(now-1800))/1800*300).toFixed(1)},${(58-Math.min(100,sample.value)/100*54).toFixed(1)}`).join(' ');
  const age=Number.isFinite(view.at)&&view.at>0?Math.max(0,Math.floor(now-view.at)):null;
  return `<article class="server-card"><div class="server-card-heading"><div><h3>${esc(view.host||'GPU 实例')}</h3><code>${esc(view.id)}</code></div><span class="monitor-status ${view.fresh?'fresh':''}">${!serviceConnected?'连接异常 · 上次采样非实时':esc(statuses[view.status]||view.status||'未知')+(view.status==='online'&&!view.fresh?' · 采样更新等待中':'')}</span></div>
  <p class="muted">${esc(view.ownership)}</p>
  ${view.release?`<p class="notice">${esc(view.release)}</p>`:''}
  <div class="gpu-grid">${view.gpus.map(gpu=>`<div class="gpu-tile"><strong>GPU ${esc(gpu.index)} · ${esc(gpu.name)}</strong><dl><div><dt>利用率</dt><dd>${metric(gpu.utilization,'%')}</dd></div><div><dt>显存</dt><dd>${gpu.used===null||gpu.total===null?'—':`${(gpu.used/1024).toFixed(1)} / ${(gpu.total/1024).toFixed(1)} GiB`}</dd></div><div><dt>温度</dt><dd>${metric(gpu.temperature,' °C')}</dd></div></dl></div>`).join('')||'<p class="muted">尚无 GPU 采样，等待已有资源探测。</p>'}</div>
  <div class="monitor-trend"><span>GPU 平均利用率 · 已累计 ${samples.length?Math.max(0,Math.round(samples.at(-1).at-samples[0].at)):0} 秒 / 最长 30 分钟</span>${samples.length>1?`<svg viewBox="0 0 300 64" role="img" aria-label="GPU 利用率历史曲线，范围 0 到 100%"><line x1="0" y1="58" x2="300" y2="58"/><polyline points="${points}"/>${samples.map(sample=>`<circle cx="${((sample.at-(now-1800))/1800*300).toFixed(1)}" cy="${(58-Math.min(100,sample.value)/100*54).toFixed(1)}" r="2.5"/>`).join('')}<text x="0" y="9">100%</text><text x="0" y="56">0%</text></svg><small>30 分钟前 ← 真实时间比例 → 现在</small>`:'<p class="muted">等待两个不同时间的有效采样。</p>'}</div>
  <small>${age===null?'尚未采样':`最近采样：${age} 秒前`}${!view.fresh?' · 当前实时指标不可用':''}</small></article>`;
 }).join('')||'<div class="empty">尚无已发现的 GPU 实例。<br>准备任务后，点击开始才会进入资源流程。</div>';
 $('#export-monitor').disabled=!heartbeat;
}
$('#export-monitor').addEventListener('click',()=>{
 const now=Date.now()/1000;
 const current=heartbeat?.resources||[];
 monitorHistory.update(current,now,serviceConnected);
 const resources=current.map(resource=>({
  ...resourceView(resource,now,serviceConnected),history:monitorHistory.samples.get(resource.id)||[],
 }));
 const blob=new Blob([JSON.stringify({schema:1,exportedAt:new Date().toISOString(),historyScope:'current-page-last-30-minutes',resources},null,2)],{type:'application/json'});
 const url=URL.createObjectURL(blob),link=document.createElement('a');
 link.href=url;link.download='gpu-queue-monitor.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
});

render();load();setInterval(load,5000);

function renderHostMonitor(){
 if(!hostSnapshot)return;
 const view=hostView(hostSnapshot,Date.now()/1000,serviceConnected);
 $('#account-summary').textContent=view.summary;
 $('#account-threads').textContent=view.text;
}

function markHostUnavailable(){
 const previous=hostSnapshot?.available?hostSnapshot:hostSnapshot?.last_success;
 hostSnapshot={available:false,text:'账号线程采集暂不可用，等待下次连接恢复。',last_success:previous};
 renderHostMonitor();
}

async function loadHostMonitor(){
 if(hostRequest)return;
 const request=new AbortController();
 hostRequest=request;
 try{
  const host=await readSnapshot('/api/host',request);
  if(hostRequest!==request||!serviceConnected)return;
  if(!host||typeof host.available!=='boolean'||typeof host.text!=='string'){
   markHostUnavailable();
   return;
  }
  hostSnapshot=host;
  renderHostMonitor();
 }catch{
  if(hostRequest===request)markHostUnavailable();
 }finally{
  if(hostRequest===request)hostRequest=null;
 }
}
