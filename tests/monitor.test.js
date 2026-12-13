import test from 'node:test';
import assert from 'node:assert/strict';
import {resourceView,MonitorHistory,summarizeResources,hostView} from '../web/monitor.js';
const resource=(at=1000,status='online')=>({id:'instance',status,telemetry:{at,host:'gpu-host',gpus:[{name:'H100',index:0,utilization:80,used_mb:1024,total_mb:81920,temperature_c:60}]}});
test('only live samples expose metrics; future, stale, closed and unknown fail closed',()=>{
 assert.equal(resourceView(resource(),1001).gpus[0].temperature,60);
 for(const value of [resource(819),resource(1100),resource(1000,'closed'),resource(1000,'unknown')]){
  const view=resourceView(value,1000);assert.equal(view.fresh,false);assert.equal(view.gpus[0].utilization,null);
 }
 assert.equal(resourceView(resource(),1001,false).gpus[0].temperature,null);
});
test('default window keeps poll samples live through 180 seconds',()=>{
 const value=resource();
 assert.equal(resourceView(value,1135).gpus[0].temperature,60);
 assert.equal(resourceView(value,1180).fresh,true);
 const expired=resourceView(value,1181);
 assert.equal(expired.at,1000);
 assert.equal(expired.fresh,false);
 assert.deepEqual(expired.gpus[0],{
  name:'H100',index:0,utilization:null,used:null,total:null,temperature:null,
 });
});
test('finite positive TTLs override the default within the freshness bounds',()=>{
 for(const [ttl,maxAge] of [[60,60],[240,240],[1,20],[600,300]]){
  const value={...resource(),fresh_ttl_s:ttl};
  assert.equal(resourceView(value,1000+maxAge).fresh,true);
  assert.equal(resourceView(value,1001+maxAge).gpus[0].used,null);
 }
 for(const ttl of [null,0,-1,'60',true,NaN,Infinity]){
  const value={...resource(),fresh_ttl_s:ttl};
  assert.equal(resourceView(value,1180).fresh,true);
  assert.equal(resourceView(value,1181).fresh,false);
 }
});
test('missing and invalid metric values remain unavailable, never become zero',()=>{
 const value=resource();Object.assign(value.telemetry.gpus[0],{temperature_c:null,utilization:NaN,used_mb:-1});
 const gpu=resourceView(value,1001).gpus[0];assert.equal(gpu.temperature,null);assert.equal(gpu.utilization,null);assert.equal(gpu.used,null);
});
test('polling the same sample does not fabricate trend points',()=>{
 const history=new MonitorHistory();history.update([resource()],1001);history.update([resource()],1002);
 assert.equal(history.samples.get('instance').length,1);
 history.update([resource(1030)],1031);assert.equal(history.samples.get('instance').length,2);
 history.update([resource(1030,'closed')],1040);assert.equal(history.samples.get('instance').length,2);
 history.update([resource(1030,'closed')],3000);assert.deepEqual(history.samples.get('instance'),[]);
 history.update([],3001);assert.equal(history.samples.size,0);
});
test('clock rollback removes history that would be ahead of the chart',()=>{
 const history=new MonitorHistory();
 history.update([resource(1110)],1110);
 history.update([resource(1000)],1000);
 assert.deepEqual(history.samples.get('instance'),[{at:1000,value:80}]);
});
test('release intent remains distinct from closed lifecycle',()=>{
 const value=resource();value.ownership='queue';
 value.release={state:'pending_interface',reason:'等待平台回收回执'};
 const pending=resourceView(value,1001);
 assert.equal(pending.releasePending,true);assert.equal(pending.status,'online');
 assert.equal(pending.ownership,'任务台申请');assert.equal(pending.release,'等待平台回收回执');
 value.release={state:'confirmed',reason:'平台已确认回收该实例'};value.status='closed';
 const closed=resourceView(value,1001);
 assert.equal(closed.releasePending,false);assert.equal(closed.status,'closed');
 assert.equal(closed.release,'平台已确认回收该实例');
 assert.equal(resourceView(resource(),1001).ownership,'归属待核查');
});

test('unknown values never turn into a zero or a partial fleet average',()=>{
 const valid=resource();
 const incomplete=resource();
 incomplete.telemetry.gpus[0].utilization=null;
 const summary=()=>summarizeResources([valid,incomplete],1001);
 assert.deepEqual(summary(),{count:2,utilization:null,used:2048,total:163840});
 incomplete.telemetry.gpus[0].utilization=0;
 incomplete.telemetry.gpus[0].used_mb=0;
 assert.deepEqual(summary(),{count:2,utilization:40,used:1024,total:163840});
 incomplete.telemetry.gpus[0].used_mb=null;
 assert.deepEqual(summary(),{count:2,utilization:40,used:null,total:null});
 const single=incomplete.telemetry.gpus[0];
 single.used_mb=0;
 assert.deepEqual(summarizeResources([incomplete],1001),{count:1,utilization:0,used:0,total:81920});
 for(const values of [{total_mb:0},{total_mb:-1},{used_mb:100000},{used_mb:'0'},{used_mb:NaN}]){
  const next=resource();
  Object.assign(next.telemetry.gpus[0],values);
  assert.equal(summarizeResources([next],1001).used,null);
 }
 assert.deepEqual(summarizeResources([valid,resource(700)],1001),{count:1,utilization:80,used:1024,total:81920});
 assert.equal(summarizeResources([valid],1001,false).count,0);
});

test('a disconnected poll or an incomplete sample cannot extend the trend',()=>{
 const history=new MonitorHistory();
 const value=resource();
 history.update([value],1000,false);
 assert.deepEqual(history.samples.get(value.id),[]);
 value.telemetry.gpus.push({index:1,utilization:null});
 history.update([value],1000);
 assert.deepEqual(history.samples.get(value.id),[]);
 value.telemetry.gpus[1].utilization=0;
 history.update([value],1000);
 assert.deepEqual(history.samples.get(value.id),[{at:1000,value:40}]);
 value.telemetry.gpus[0].utilization=101;
 assert.equal(resourceView(value,1001).gpus[0].utilization,null);
 assert.equal(summarizeResources([value],1001).utilization,null);
});

test('host samples are current only while connected and within the sampling window',()=>{
 const host={available:true,at:1000,text:'42 threads\nprevious reading'};
 for(const now of [995,1000,1015]){
  assert.deepEqual(hostView(host,now),{summary:'42 threads',text:host.text});
 }
 for(const stale of [
  hostView(host,1016),hostView(host,994),hostView(host,1000,false),
  hostView({...host,at:null},1000),hostView({...host,at:'1000'},1000),
  hostView({available:false,text:'Unavailable',last_success:host},1000),
 ]){
  assert.doesNotMatch(stale.summary,/42 threads/);
  assert.match(stale.summary,/非实时/);
  assert.match(stale.text,/非实时.*\n42 threads\nprevious reading/s);
 }
 assert.doesNotMatch(hostView({available:true,at:1000,text:null},1000).text,/null|undefined/);
});
