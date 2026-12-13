const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
function setup(saved,entry){
 const elements=new Map(),handlers=new Map(),storage=new Map(saved?[['gpuq.interactionMode',saved]]:[]);
 const element=key=>{if(!elements.has(key))elements.set(key,{dataset:{},disabled:false,draggable:true,classList:{contains:()=>key==='grip',add(){},remove(){}},setAttribute(name,value){this[name]=value;},addEventListener(type,fn){handlers.set(key+':'+type,fn);}});return elements.get(key);};
 const start=element('start'),grip=element('grip'),boundary=element('boundary');boundary.disabled=true;
 const context={matchMedia:()=>({matches:false,addEventListener(){}}),URL,location:{href:'http://localhost:8790/'+(entry||'')},document:{body:element('body'),querySelector:element,querySelectorAll:s=>s==='[data-start],[data-detail-start],[data-move],.grip'?[start,grip,boundary]:[],addEventListener:(type,fn)=>handlers.set(type,fn)},localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},setTimeout:()=>0,clearTimeout(){},fetch(){throw Error('Unexpected network mutation');}};
 const source=fs.readFileSync('web/app.js','utf8').replace(/^import .*;\n/gm,'').replace('render();load();setInterval(load,5000);','render=()=>renderMode();renderMode();');
 vm.createContext(context);vm.runInContext(fs.readFileSync('web/model.js','utf8').replace(/^export /gm,''),context);vm.runInContext(fs.readFileSync('web/monitor.js','utf8').replace(/^export /gm,''),context);vm.runInContext(fs.readFileSync('web/detail-modal.js','utf8').replace(/^export /gm,''),context);vm.runInContext(source,context);
 return {context,element,start,grip,boundary,storage,handlers,key:(target={closest:()=>null})=>{let prevented=false;handlers.get('keydown')({key:'Tab',shiftKey:true,target,preventDefault(){prevented=true;}});return prevented;}};
}
test('Shift+Tab switches persistent modes without task mutations and restores queue boundaries',async()=>{
 const s=setup();assert.equal(s.element('#mode-label').textContent,'Edit mode');
 assert.equal(s.key(),true);assert.equal(s.element('#mode-label').textContent,'Auto mode');
 assert.equal(s.start.disabled,true);assert.equal(s.grip.draggable,false);
 await vm.runInContext("start('task');requestReorder('a','b')",s.context);
 assert.equal(s.storage.get('gpuq.interactionMode'),'auto');
 s.key();assert.equal(s.start.disabled,false);assert.equal(s.grip.draggable,true);assert.equal(s.boundary.disabled,true);
});
test('saved Auto mode survives initialization; form fields and dialogs retain Shift+Tab navigation',()=>{
 const s=setup('auto');assert.equal(s.start.disabled,true);
 assert.equal(s.key({closest:()=>({})}),false);assert.equal(s.element('#mode-label').textContent,'Auto mode');
});

test('widget mode deep links override saved browser mode; invalid modes are ignored',()=>{
 const edit=setup('auto','?mode=edit');assert.equal(edit.start.disabled,false);assert.equal(edit.storage.get('gpuq.interactionMode'),'edit');
 const auto=setup(null,'?mode=auto');assert.equal(auto.start.disabled,true);assert.equal(auto.storage.get('gpuq.interactionMode'),'auto');
 const invalid=setup(null,'?mode=start');assert.equal(invalid.start.disabled,false);
});

test('blocked detail confirms the displayed attempt and keeps the pending reason',async()=>{
 const s=setup(),calls=[];
 const task={id:'GQ-0000000000000001',digest:'1'.repeat(64),name:'fixture',state:'blocked',stage:0,steps:['first'],step_records:[],events:[],checks:[],resources:{gpus:1},agent:'Codex',failureReason:'原计算回执待核查'};
 task.control_action={task:task.id,digest:task.digest,state:task.state,action:'stop',token:'a'.repeat(64),
  attempt:{job:'synthetic-job'},actor:{account:'test-owner'}};
 s.context.fixture=task;
 vm.runInContext('state.tasks=[fixture];state.selected=fixture.id;renderDetail()',s.context);
 assert.match(s.element('#detail').innerHTML,/data-detail-stop=/);
 assert.match(s.element('#detail').innerHTML,/停止任务/);
 s.element('#stop-dialog').showModal=()=>calls.push('dialog');
 s.element('#stop-dialog').close=()=>calls.push('close');
 s.context.fetch=async(path,options)=>{calls.push({path,...options});return {ok:true,json:async()=>({
  revision:1,receipt:{outcome:'stop_requested'},
  tasks:[{...task,control_action:null,state:'stopping',phase:'停止状态待核查：原计算回执缺失'}]
 })};};
 await vm.runInContext('requestStop(fixture.id);confirmStop()',s.context);
 assert.equal(calls[0],'dialog');
 assert.equal(calls[1].path,'/api/tasks/'+task.id+'/stop');
 assert.equal(calls[1].method,'POST');
 assert.deepEqual(JSON.parse(calls[1].body),{digest:task.digest,confirmation:task.control_action.token});
 for(const tab of ['overview','logs','results','events']){
  vm.runInContext(`detailTab='${tab}';renderDetail()`,s.context);
  assert.match(s.element('#detail').innerHTML,/已请求停止/);
  assert.match(s.element('#detail').innerHTML,/停止状态待核查：原计算回执缺失/);
  assert.doesNotMatch(s.element('#detail').innerHTML,/data-detail-stop=/);
 }
});

test('missing receipts cannot manufacture a success, failure or skipped step',()=>{
 const s=setup();
 const task={id:'fixture',stage:1,steps:['prepare','work','report'],step_records:[]};
 s.context.task=task;
 const states=()=>Array.from(vm.runInContext('task.steps.map((_,i)=>stepState(task,i))',s.context));
 for(const state of ['blocked','execution_unknown']){
  Object.assign(task,{state,step_records:[]});
  assert.deepEqual(states(),['unknown','unknown','unknown']);
  task.step_records=[{state:'completed'},{state:'running'}];
  assert.deepEqual(states(),['done','unknown','unknown']);
 }
 task.state='stopping';
 assert.deepEqual(states(),['done','stopping','unknown']);
 task.state='stopped';
 assert.deepEqual(states(),['done','stopped','skipped']);
 task.state='interrupted';
 assert.deepEqual(states(),['done','interrupted','skipped']);
 task.state='failed';
 assert.deepEqual(states(),['done','failed','skipped']);
 task.state='cancelled';
 task.step_records=[];
 assert.deepEqual(states(),['skipped','skipped','skipped']);
 task.state='completed';
 assert.deepEqual(states(),['done','done','done']);
});

test('detail reconciles stale running records and counts only confirmed steps without sending actions',()=>{
 const s=setup();
 const task={id:'fixture',name:'Synthetic',agent:'Codex',resources:{gpus:1},events:[],checks:[],
  state:'execution_unknown',stage:1,steps:['first','second','third'],
  step_records:[{state:'completed'},{state:'running',log:'partial output'}],failureReason:'<missing>'};
 s.context.task=task;
 const detail=()=>{
  vm.runInContext('state.tasks=[task];state.selected=task.id;renderDetail()',s.context);
  return s.element('#detail').innerHTML;
 };
 let html=detail();
 assert.match(html,/1 \/ 3 已完成/);
 assert.match(html,/状态待核查/);
 assert.doesNotMatch(html,/执行失败|正在执行|未执行|data-detail-start|<missing>/);
 task.state='stopping';
 html=detail();
 assert.match(html,/等待停止确认/);
 assert.doesNotMatch(html,/已停止|正在执行|执行失败/);
 task.state='interrupted';
 html=detail();
 assert.match(html,/已中断/);
 assert.match(html,/&lt;missing&gt;/);
 assert.doesNotMatch(html,/执行失败|<missing>/);
 task.state='completed';
 task.step_records=[];
 assert.match(detail(),/3 \/ 3 已完成/);
});

function pollFixture(){
 const s=setup();
 const pending=[],alarms=new Map();
 const run=program=>vm.runInContext(program,s.context);
 for(const bar of ['#memory-bar','#gpu-bar'])s.element(bar).style={};
 Object.assign(s.context,{
  AbortController,
  setTimeout(callback,delay){alarms.set(callback,delay);return callback;},
  clearTimeout(key){alarms.delete(key);},
  fetch(path,options){
   return new Promise((resolve,reject)=>{
    pending.push({path,options,reject,reply:body=>resolve({ok:true,json:async()=>body})});
   });
  },
 });
 const take=path=>{
  const next=pending.shift();
  assert.equal(next?.path,path);
  assert.equal(next.options.method,'GET');
  return next;
 };
 const state=revision=>({revision,tasks:[],heartbeat:{at:new Date().toISOString(),resources:[]}});
 const tick=()=>run('load()');
 async function loadState(revision){
  const loading=tick();
  take('/api/state').reply(state(revision));
  await loading;
 }
 const expire=()=>{
  assert.equal(alarms.size,1);
  const [[callback,delay]]=alarms;
  assert.equal(delay,15000);
  callback();
 };
 return {...s,pending,alarms,run,tick,take,state,loadState,expire};
}

const flushPolls=()=>new Promise(resolve=>setImmediate(resolve));
const hostReading=text=>({available:true,at:Date.now()/1000,text});

test('slow host sampling never blocks task refresh or schedules overlapping host reads',async()=>{
 const s=pollFixture();
 await s.loadState(1);
 const first=s.take('/api/host');
 await s.loadState(2);
 assert.equal(s.run('revision'),2);
 assert.equal(s.pending.length,0);
 first.reply(hostReading('current sample'));
 await flushPolls();
 assert.equal(s.element('#account-summary').textContent,'current sample');
 assert.equal(s.alarms.size,0);
});

test('disconnect invalidates a late host response even after the next poll reconnects',async()=>{
 const s=pollFixture();
 await s.loadState(1);
 s.take('/api/host').reply(hostReading('first sample'));
 await flushPolls();
 await s.loadState(2);
 const old=s.take('/api/host');
 const offline=s.tick();
 s.take('/api/state').reject(new Error('offline'));
 await offline;
 assert.ok(old.options.signal.aborted);
 assert.match(s.element('#account-threads').textContent,/非实时.*\nfirst sample/s);
 await s.loadState(3);
 s.take('/api/host').reply(hostReading('new sample'));
 await flushPolls();
 old.reply(hostReading('obsolete sample'));
 await flushPolls();
 assert.equal(s.element('#account-summary').textContent,'new sample');
 assert.equal(s.element('#account-threads').textContent,'new sample');
 assert.equal(s.alarms.size,0);
});

test('read deadlines clear pending polls without replaying or accepting late data',async()=>{
 const s=pollFixture();
 const stalled=s.tick();
 const old=s.take('/api/state');
 s.expire();
 await stalled;
 assert.ok(old.options.signal.aborted);
 assert.equal(s.run('busy'),false);
 assert.equal(s.pending.length,0);
 await s.loadState(5);
 const host=s.take('/api/host');
 s.expire();
 await flushPolls();
 assert.ok(host.options.signal.aborted);
 assert.equal(s.run('serviceConnected'),true);
 await s.loadState(6);
 s.take('/api/host').reply(hostReading('latest'));
 old.reply(s.state(1));
 host.reply(hostReading('older'));
 await flushPolls();
 assert.equal(s.run('revision'),6);
 assert.equal(s.element('#account-summary').textContent,'latest');
 assert.equal(s.alarms.size,0);
});

test('a failed older state read cannot mark a newer snapshot as disconnected',async()=>{
 const s=pollFixture();
 const previous=s.tick();
 const request=s.take('/api/state');
 s.context.snapshot=s.state(7);
 s.run('apply(snapshot)');
 request.reject(new Error('older failure'));
 await previous;
 assert.equal(s.run('revision'),7);
 assert.equal(s.run('serviceConnected'),true);
});

test('history cleanup requires a clear search and a fresh explicit confirmation',async()=>{
 const s=setup(),prompts=[];
 const run=program=>vm.runInContext(program,s.context);
 s.context.window={confirm:message=>{prompts.push(message);return false;}};
 s.context.tasks=[{id:'a',state:'completed'},{id:'b',state:'cancelled'},{id:'c',state:'failed'}];
 run('state.tasks=tasks;taskDeleteSupported=true;filter="history";query="one";renderHistoryButton()');
 const button=s.element('#cleanup-history');
 assert.equal(button.disabled,true);
 await s.handlers.get('#cleanup-history:click')();
 assert.equal(prompts.length,0);
 run('query="";renderHistoryButton()');
 assert.equal(button.disabled,false);
 run('query="new search"');
 await s.handlers.get('#cleanup-history:click')();
 assert.equal(prompts.length,0);
 run('query=""');
 s.element('#search').value='text awaiting an input event';
 await s.handlers.get('#cleanup-history:click')();
 assert.equal(prompts.length,0);
 s.element('#search').value='';
 run('historyActionPending=true');
 await s.handlers.get('#cleanup-history:click')();
 assert.equal(prompts.length,0);
 run('historyActionPending=false');
 await s.handlers.get('#cleanup-history:click')();
 assert.equal(prompts.length,1);
 assert.match(prompts[0],/2 条/);
});

test('filtering preserves absolute queue ranks and avoids per-row scans',()=>{
 const s=setup(),run=program=>vm.runInContext(program,s.context);
 let reads=0;
 const tasks=Array.from({length:240},(_,i)=>({
  id:'id-'+i,name:'fixture '+i,get state(){reads++;return i%2?'completed':'queued';},
  agent:'Codex',project:'demo',steps:['first'],step_records:[],events:[],resources:{gpus:1},
 }));
 s.context.fixture=tasks;
 run('state.tasks=fixture;renderList()');
 const list=s.element('#task-list');
 // Count state reads instead of measuring wall time on shared CI runners.
 assert.ok(reads<100*tasks.length,'bounded state reads per row');
 assert.match(list.innerHTML,/队列第 120 位/);
 run('query="fixture 120";renderList()');
 assert.equal(list.innerHTML.match(/class="task-row/g).length,1);
 assert.match(list.innerHTML,/队列第 61 位/);
 assert.doesNotMatch(list.innerHTML,/data-move="(?:up|down)"[^>]*disabled/);
 run('query="fixture 238";renderList()');
 assert.match(list.innerHTML,/data-move="down"[^>]*disabled/);
});

test('the inspected step follows only the same task snapshot and valid step range',()=>{
 const s=setup();
 const run=program=>vm.runInContext(program,s.context);
 const task={id:'first',digest:'a'.repeat(64),version:'one',name:'Test',state:'running',stage:0,
  steps:['prepare','compute','report'],step_records:[{log:'one'},{log:'two'},{log:'three'}],
  events:[],checks:[],resources:{gpus:1},agent:'Codex'};
 s.context.task=task;
 run('state.tasks=[task];state.selected=task.id;renderDetail();selectedStep=2;detailTab="logs";renderDetail()');
 const panel=s.element('#detail');
 assert.match(panel.innerHTML,/class="log-box">\s*three/);
 task.stage=1;
 run('renderDetail()');
 assert.equal(run('selectedStep'),2);
 task.steps=['prepare','compute'];
 run('renderDetail()');
 assert.equal(run('selectedStep'),null);
 assert.match(panel.innerHTML,/class="log-box">\s*two/);
 for(const key of ['id','digest','version']){
  run('selectedStep=0;detailTab="logs";renderDetail()');
  task[key]+='b';
  run('state.selected=task.id;renderDetail()');
  assert.equal(run('detailTab'),'overview');
  assert.equal(run('selectedStep'),null);
  assert.equal(run('renderedStep'),1);
 }
});

test('the log fallback labels task-level output and keeps it separate from step output',()=>{
 const s=setup();
 const task={state:'failed',step_records:[{log:'specific'}],entry_log:'<entry>',stop_log:'stopped'};
 s.context.task=task;
 const logs=index=>vm.runInContext('detailTab="logs";detailContent(task,'+index+')',s.context);
 assert.match(logs(0),/specific/);
 assert.doesNotMatch(logs(0),/entry/);
 assert.match(logs(1),/任务入口日志：\n&lt;entry&gt;\n\n停止操作日志：\nstopped/);
 assert.doesNotMatch(logs(1),/specific|<entry>/);
});

test('the log follows new output at the end but holds replaced text for a reader',()=>{
 const s=setup();
 const log=s.element('#step-log'),note=s.element('#log-note');
 const run=program=>vm.runInContext(program,s.context);
 s.context.document.getSelection=()=>null;
 const paint=(text,source='step')=>{
  Object.assign(log,{firstChild:{},textContent:text,scrollTop:0,scrollHeight:300,clientHeight:100,dataset:{source}});
  note.textContent=source;
  run('restoreLog(view)');
 };
 s.context.view=null;
 paint('one');
 assert.equal(log.scrollTop,300);
 log.scrollTop=199.5;
 run('view=logViewport()');
 paint('one two');
 assert.equal(log.scrollTop,300);
 log.scrollTop=50;
 run('view=logViewport()');
 paint('one two three');
 assert.equal(log.scrollTop,50);
 assert.equal(log.textContent,'one two three');
 paint('new tail');
 assert.equal(log.textContent,'one two');
 assert.match(note.textContent,/旧片段/);
 let focused=false;
 log.focus=()=>{focused=true;};
 s.element('#log-latest').onclick();
 assert.ok(focused);
 assert.equal(log.textContent,'new tail');
 assert.equal(log.scrollTop,300);
 assert.doesNotMatch(note.textContent,/旧片段/);
 paint('entry only','entry');
 assert.equal(log.textContent,'entry only');
 run('renderedAttempt="new"');
 paint('different attempt');
 assert.equal(log.textContent,'different attempt');
});

test('a refreshed detail action can regain focus only on the same snapshot',()=>{
 const s=setup(),focus=[];
 const run=program=>vm.runInContext(program,s.context);
 const task={id:'first',digest:'a'.repeat(64),name:'One',state:'ready',stage:0,steps:['step'],
  step_records:[],events:[],checks:[],resources:{gpus:1},agent:'Codex'};
 Object.assign(s.context,{task,scrollX:0,scrollY:0,window:{scrollTo(){}}});
 s.context.document.activeElement={
  dataset:{detailStart:task.id},isConnected:false,
  closest:key=>key==='#detail'?s.element('#detail'):null,
  matches:()=>false,hasAttribute:()=>false,
 };
 for(const selector of ['[data-detail-start]','#detail h2','#refresh']){
  s.element(selector).focus=()=>focus.push(selector);
 }
 run('state.tasks=[task];state.selected=task.id;renderDetail();preserveContext(renderDetail)');
 assert.deepEqual(focus,['[data-detail-start]']);
 task.digest='b'.repeat(64);
 run('preserveContext(renderDetail)');
 assert.equal(focus.at(-1),'#detail h2');
 task.id='second';
 run('state.selected=task.id;preserveContext(renderDetail)');
 assert.deepEqual(focus,['[data-detail-start]','#detail h2','#detail h2']);
});
