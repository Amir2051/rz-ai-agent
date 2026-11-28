const fs=require('node:fs'),path=require('node:path'),{execFileSync}=require('node:child_process'),{telemetry}=require('./telemetry.cjs');
function activity(){
 const t=telemetry(),alerts=[],services=[];
 const warn=(type,message)=>alerts.push({type,message});
 if(Number(t.freeGiB)/Number(t.totalGiB)<0.15)warn('warning','Available memory below 15%');
 if(t.disk.availableGiB/t.disk.totalGiB<0.15)warn('warning','Available disk below 15%');
 if(t.load[0]>t.cpus)warn('warning','One-minute load exceeds CPU thread count');
 for(const name of ['safenestt-commander-ui.service','safenestt-commander-tunnel.service']){
 let status='unknown';try{status=execFileSync('/usr/bin/systemctl',['--user','is-active',name],{encoding:'utf8',timeout:1500}).trim()}catch(e){status=String(e.stdout||'unknown').trim()}
 services.push({name,status});if(status!=='active')warn('warning',name+' is '+status);
 }
 let events=[];try{events=fs.readFileSync(path.join(__dirname,'usage-audit.jsonl'),'utf8').trim().split('\n').slice(-50).flatMap(l=>{try{const e=JSON.parse(l);return [{time:e.time,event:e.event}]}catch{return []}}).reverse()}catch{warn('warning','Activity log unavailable')}
 return {observedAt:t.observedAt,alerts,services,events,scope:'Dashboard startup events and current resource checks only; no background notifications or MCP audit coverage'};
}
module.exports={activity};
