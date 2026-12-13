// Read-only monitoring built on Inspire Queue telemetry; no ServerBox client required.
export function resourceView(resource, now=Date.now()/1000, connected=true){
 const telemetry=resource.telemetry||{}, at=Number(telemetry.at);
 const ttl=resource.fresh_ttl_s;
 const maxAge=Number.isFinite(ttl)&&ttl>0?Math.min(300,Math.max(20,ttl)):180;
 const age=now-at;
 const fresh=connected&&resource.status==='online'&&Number.isFinite(at)&&at>0&&age>=-5&&age<=maxAge;
 const number=value=>typeof value==='number'&&Number.isFinite(value)&&value>=0?value:null;
 return {id:resource.id, status:resource.status, host:telemetry.host||'', at, fresh,
  ownership:({queue:'任务台申请',member:'成员已有申请',unknown:'归属待核查'})[resource.ownership]||'归属待核查',
  releasePending:resource.release?.state==='pending_interface',
  release:resource.release?.reason||'',
  gpus:(Array.isArray(telemetry.gpus)?telemetry.gpus:[]).map(gpu=>{
   const utilization=fresh?number(gpu?.utilization):null;
   const used=fresh?number(gpu?.used_mb):null;
   const total=fresh?number(gpu?.total_mb):null;
   return {name:gpu?.name,index:gpu?.index,
    utilization:utilization!==null&&utilization<=100?utilization:null,
    used:total>0&&used!==null&&used<=total?used:null,total:total>0?total:null,
    temperature:fresh?number(gpu?.temperature_c):null};
  })};
}

function averageUsage(gpus){
 if(!gpus.length||gpus.some(gpu=>gpu.utilization===null))return null;
 return gpus.reduce((sum,gpu)=>sum+gpu.utilization,0)/gpus.length;
}

// The count and each displayed metric must refer to the same cards. Do not
// average only the reporting cards or treat an unknown reading as idle.
export function summarizeResources(resources,now=Date.now()/1000,connected=true){
 const gpus=resources.map(resource=>resourceView(resource,now,connected))
  .filter(view=>view.fresh).flatMap(view=>view.gpus);
 const memory=gpus.length>0&&gpus.every(gpu=>gpu.used!==null&&gpu.total!==null);
 return {
  count:gpus.length,utilization:averageUsage(gpus),
  used:memory?gpus.reduce((sum,gpu)=>sum+gpu.used,0):null,
  total:memory?gpus.reduce((sum,gpu)=>sum+gpu.total,0):null,
 };
}

export function hostView(host,now=Date.now()/1000,connected=true){
 const sample=host?.available===true?host:host?.last_success;
 const reading=typeof sample?.text==='string'?sample.text.trim():'';
 const age=now-sample?.at;
 // The account sampler caches for five seconds. Allow three polling intervals.
 if(connected&&host?.available===true&&reading&&Number.isFinite(sample.at)&&
    sample.at>0&&age>=-5&&age<=15){
  return {summary:reading.split(/\r?\n/)[0],text:reading};
 }
 const summary=!connected?'连接异常':!host?'等待采样':host.available&&reading?'等待更新':'采集暂不可用';
 const reason=connected&&host?.available===false&&typeof host.text==='string'
  ? host.text:'账号线程采集暂不可用，等待下次连接恢复。';
 return {
  summary:reading||!connected?summary+' · 上次读数非实时':summary,
  text:reading?reason+'\n\n上次成功（非实时）：\n'+reading:reason,
 };
}

export class MonitorHistory{
 constructor(){this.samples=new Map();}
 update(resources, now=Date.now()/1000, connected=true){
  const active=new Set();
  for(const resource of resources){
   const view=resourceView(resource,now,connected);active.add(view.id);
   const samples=(this.samples.get(view.id)||[]).filter(sample=>now-sample.at>=-5&&now-sample.at<1800);
   if(view.fresh&&!samples.some(sample=>sample.at===view.at)){
    const value=averageUsage(view.gpus);
    if(value!==null)samples.push({at:view.at,value});
   }
   samples.sort((a,b)=>a.at-b.at);
   this.samples.set(view.id,samples.slice(-120));
  }
  for(const id of this.samples.keys())if(!active.has(id))this.samples.delete(id);
 }
}
