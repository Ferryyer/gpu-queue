export function retiredDraft(task){return ['superseded','withdrawn'].includes(task.state);}

export function stepState(task,index){
 const record=task.step_records?.[index];
 if(record?.state==='completed'||task.state==='completed')return 'done';
 if(retiredDraft(task))return 'skipped';
 if(['cancelled','stopped'].includes(task.state))return index===task.stage&&record?'stopped':'skipped';
 if(record?.state==='stopped')return 'stopped';
 if(record?.state==='failed')return 'failed';
 if(record?.state==='interrupted')return 'interrupted';
 // A missing receipt cannot prove success, failure, a skipped step or process exit.
 if(['blocked','execution_unknown','stopping'].includes(task.state)){
  if(task.state==='stopping'&&index===task.stage)return 'stopping';
  return 'unknown';
 }
 if(['failed','interrupted'].includes(task.state)){
  if(index===task.stage)return task.state;
  return index>task.stage?'skipped':'unknown';
 }
 if(task.state==='running'&&task.stage===index)return 'current';
 return 'pending';
}
