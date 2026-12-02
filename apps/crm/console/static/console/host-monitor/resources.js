"use strict";
const metrics = {
  cpu: {title:"CPU 使用率", lines:[["cpu","CPU"]]},
  memory: {title:"内存使用率", lines:[["memory","内存"]]},
  disk: {title:"磁盘吞吐", lines:[["read","读取"],["write","写入"]]},
  network: {title:"网络吞吐", lines:[["receive","接收"],["send","发送"]]}
};
const el = id => document.getElementById(id);
const formatTime = ts => new Date(ts*1000).toLocaleTimeString("zh-CN",{hour12:false});
const valueOf = n => Number.isFinite(n) ? n : null;
function size(n,rate=false) {
  if(!Number.isFinite(n)) return ["—",""];
  const units=["B","KiB","MiB","GiB","TiB"];
  let i=0;
  while(n>=1024 && i<units.length-1){n/=1024;i++;}
  return [n.toFixed(i && n<100 ? 1 : 0),units[i]+(rate?"/s":"")];
}
const unitText=(n,rate=false)=>size(n,rate).join(" ").trim();
const pct=n=>Number.isFinite(n)?n.toFixed(1)+"%":"—";
const sum=(x,y)=>Number.isFinite(x)&&Number.isFinite(y)?x+y:null;
let model=null, selected="cpu", range=5, sequence=0, focusTime=null;
let savedPolicy=null;
const tiles=el("tiles");
const styles=getComputedStyle(el("trend-detail"));
const chartColors = Object.fromEntries(["signal", "return", "grid", "axis"].map(
  role => [role, styles.getPropertyValue("--chart-" + role).trim()]
));
for(const [key,m] of Object.entries(metrics)){
  const btn=document.createElement("button");
  btn.type="button";btn.className="metric";btn.dataset.key=key;btn.setAttribute("aria-label",m.title+"，查看趋势");
  btn.setAttribute("aria-controls","trend-detail");
  btn.innerHTML='<span class="tile-label">'+m.title+'</span>'+
    '<span class="tile-value"><strong>—</strong><small></small></span><span class="tile-sub">等待采样</span>';
  btn.addEventListener("click",()=>{
    selected=key;focusTime=null;render();
  });
  tiles.append(btn);
}
function status(text,state){
  if(el("live").textContent!==text) el("live").textContent=text;
  el("live").dataset.state=state;
}
function drawVolumes(rows){
  const container=el("volumes"),frag=document.createDocumentFragment();
  el("volume-count").textContent=rows.length+" 个卷";
  if(!rows.length){
    emptyVolumes("尚无可读取的本地磁盘。");
    return;
  }
  for(const row of rows){
    const block=document.createElement("tr");
    block.innerHTML='<th scope="row"><strong></strong><small></small></th><td><div class="usage"><progress max="100"></progress><span class="disk-percent"></span></div></td><td class="free"></td><td class="total"></td>';
    block.querySelector("strong").textContent=row.label+" · "+row.mount;
    block.querySelector("small").textContent=row.available_mount?row.device+" · "+row.fs:"未检测到预期挂载";
    if (!row.available_mount) {
      block.querySelector(".usage").textContent="不可用";
      block.querySelector(".free").textContent=block.querySelector(".total").textContent="—";
      frag.append(block);
      continue;
    }
    block.querySelector(".disk-percent").textContent=pct(row.percent);
    const progress=block.querySelector("progress");
    progress.value=row.percent;progress.className=row.percent>=90?"high":"";
    if (row.percent >= 90) block.querySelector(".disk-percent").textContent += " · 高占用";
    progress.setAttribute("aria-label",row.mount+" 已用空间");
    block.querySelector(".free").textContent=unitText(row.free);
    block.querySelector(".total").textContent=unitText(row.total);
    frag.append(block);
  }
  container.replaceChildren(frag);
}
function emptyVolumes(message){
  const row=document.createElement("tr"),cell=document.createElement("td");
  cell.colSpan=4;cell.textContent=message;row.append(cell);el("volumes").replaceChildren(row);
}
function render(){
  const latest=model?.latest;
  const superseded=savedPolicy && (!model || savedPolicy.sampling_revision>model.sampling_revision);
  const requested=superseded?savedPolicy.interval:model?.requested_interval;
  const actual=el("sampling-actual");
  if(!latest) actual.textContent=requested?"已设 "+requested+" 秒 · 等待首次采样":"等待首次采样";
  else if(model.status==="stale") actual.textContent="样本过期 · 上次 "+formatTime(latest.ts)+" · "+model.interval+" 秒";
  else if(superseded || !model.applied) actual.textContent="已设 "+requested+" 秒 · 等候采集器回报（上次 "+model.interval+" 秒）";
  else actual.textContent="采集器已回报 · "+model.interval+" 秒 · "+formatTime(latest.ts);
  const info=latest?{
    cpu:[latest.cpu,"%","逻辑处理器 "+latest.cores+" 核"],
    memory:[latest.memory,"%","可用 "+unitText(latest.available)+" / "+unitText(latest.total)],
    disk:[...size(sum(latest.read,latest.write),true),"读 "+unitText(latest.read,true)+" · 写 "+unitText(latest.write,true)],
    network:[...size(sum(latest.receive,latest.send),true),"收 "+unitText(latest.receive,true)+" · 发 "+unitText(latest.send,true)]
  }:{};
  for(const b of tiles.children) {
    const key=b.dataset.key,val=info[key]||[null,"","等待采样"];
    b.setAttribute("aria-pressed",String(selected===key));
    b.querySelector("strong").textContent=typeof val[0]==="number"?val[0].toFixed(1):val[0]??"—";
    b.querySelector(".tile-value small").textContent=val[0]==null?"":val[1];
    const sub=b.querySelector(".tile-sub");
    if(latest && metrics[key].lines.length===2){
      if(sub.children.length!==2)sub.replaceChildren(document.createElement("span"),document.createElement("span"));
      metrics[key].lines.forEach(([field,label],index)=>{sub.children[index].textContent=label+" "+unitText(latest[field],true);});
    }else sub.textContent=val[2];
  }
  if(latest){
    el("host").textContent=latest.node+" · "+latest.os;
    el("spec").textContent=latest.cores+" 个逻辑处理器 / "+unitText(latest.total)+" 内存";
    const hours=Math.max(0,Math.floor((latest.ts-latest.boot)/3600));
    el("uptime").textContent="在线 "+Math.floor(hours/24)+" 天 "+hours%24+" 小时";
    el("updated").textContent="最近采样 "+formatTime(latest.ts);
    drawVolumes(latest.volumes);
  } else {
    el("volume-count").textContent="";
    emptyVolumes("等待采集磁盘容量");
  }
  el("trend-title").textContent=metrics[selected].title+"趋势";
  const lines=metrics[selected].lines;
  el("legend").innerHTML=lines.map(([key,name])=>'<span><i class="'+key+'"></i>'+name+'</span>').join("");
  const peaks=lines.map(([key,label])=>{
    const values=(model?.points||[]).map(point=>point[key]).filter(Number.isFinite);
    if(!values.length) return null;
    const value=Math.max(...values);
    return (lines.length>1?label+" ":"")+(lines.length===1?pct(value):unitText(value,true));
  });
  el("peak").textContent=peaks.some(Boolean)?"峰值 "+peaks.filter(Boolean).join(" / "):"";
  for (const b of document.querySelectorAll("[data-range]")) b.setAttribute("aria-pressed",String(+b.dataset.range===range));
  draw();
}

function draw(){
  const canvas=el("graph"),metric=selected;
  const context=canvas.getContext("2d"),dpr=window.devicePixelRatio||1;
  const w=canvas.clientWidth,h=canvas.clientHeight;
  if(!w||!h) return;
  canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);context.scale(dpr,dpr);
  const series=model?.points||[],lines=metrics[metric].lines,percent=lines.length===1;
  const visible=series.filter(p=>lines.some(([key])=>Number.isFinite(p[key])));
  el("chart-empty").hidden=visible.length>0;
  el("chart-empty").textContent=series.length?"此指标暂无可用样本":"此时段暂无实测样本";
  el("coverage").textContent=visible.length+" 个有效样本";
  const left=percent?39:65,right=w-9,top=13,bottom=h-27;
  const end=model?.now||Math.floor(Date.now()/1000);
  const start=end-range*60;
  const format=v=>percent?pct(v):unitText(v,true);
  const largest=visible.reduce((max,p)=>Math.max(max,...lines.map(([k])=>p[k]||0)),0);
  const maxY=percent?100:Math.max(1024,2**Math.ceil(Math.log2(largest||1)));
  const x=t=>left+(t-start)/(end-start)*(right-left);
  const y=v=>bottom-v/maxY*(bottom-top);
  context.font='11px "Segoe UI", sans-serif';context.fillStyle=chartColors.axis;context.textAlign="right";
  for(let j=0;j<=4;j++){
    const n=maxY*j/4, height=y(n);
    context.strokeStyle=chartColors.grid;context.lineWidth=1;context.beginPath();context.moveTo(left,height);context.lineTo(right,height);context.stroke();
    context.fillText(percent?Math.round(n)+"%":unitText(n,true),left-6,height+3);
  }
  for(let j=0;j<=3;j++){
    const ts=start+(end-start)*j/3;
    context.textAlign=j===0?"left":j===3?"right":"center";
    context.fillText(formatTime(ts),x(ts),bottom+17);
  }
  for(const [index,[key]] of lines.entries()){
    const ink=index===0 ? chartColors.signal : chartColors.return;
    context.lineWidth=2;context.strokeStyle=ink;context.fillStyle=ink;
    context.setLineDash(index===0 ? [] : [5,3]);
    context.beginPath();let previous=null;
    for(const p of series){
      if(valueOf(p[key])===null){previous=null;continue;}
      if(previous===null||p.ts-previous>(p.interval??5)*2.4) context.moveTo(x(p.ts),y(p[key]));
      else context.lineTo(x(p.ts),y(p[key]));
      previous=p.ts;
    }
    context.stroke();
    context.setLineDash([]);
    const tail=visible.filter(p=>Number.isFinite(p[key])).at(-1);
    if(tail){context.beginPath();context.arc(x(tail.ts),y(tail[key]),2.8,0,2*Math.PI);context.fill();}
  }
  if(!visible.length){el("point-info").textContent="—";return;}
  const picked=focusTime===null?visible.at(-1):visible.reduce((a,b)=>Math.abs(a.ts-focusTime)<=Math.abs(b.ts-focusTime)?a:b);
  if(focusTime!==null){
    context.strokeStyle=chartColors.axis;context.setLineDash([3,3]);context.beginPath();context.moveTo(x(picked.ts),top);context.lineTo(x(picked.ts),bottom);context.stroke();context.setLineDash([]);
  }
  el("point-info").textContent=formatTime(picked.ts)+" · "+lines.map(([k,l])=>l+" "+format(picked[k])).join(" / ");
}
el("plot").addEventListener("pointermove",e=>{
  if(!model?.points.length)return;
  const rect=el("graph").getBoundingClientRect(),left=metrics[selected].lines.length===1?39:65;
  const fraction=Math.min(1,Math.max(0,(e.clientX-rect.left-left)/(rect.width-left-9)));
  focusTime=model.now-(1-fraction)*range*60;draw();
});
el("plot").addEventListener("pointerleave",()=>{focusTime=null;draw();});
el("plot").addEventListener("keydown",e=>{
  if(!["ArrowLeft","ArrowRight"].includes(e.key)||!model?.points.length) return;
  e.preventDefault();
  const points=model.points,index=focusTime===null?points.length-1:points.findIndex(p=>p.ts>=focusTime);
  focusTime=points[Math.max(0,Math.min(points.length-1,index+(e.key==="ArrowRight"?1:-1)))].ts;draw();
});
async function refresh(){
  const id=++sequence;
  try{
    const r=await fetch(el("host-monitor").dataset.resources+"?minutes="+range,{cache:"no-store"});
    if(!r.ok)throw Error("unavailable");
    const result=await r.json();
    if(id!==sequence)return;
    model=result;
    window.dispatchEvent(new CustomEvent("monitor-sample",{detail:result}));
    status(({waiting:"等待首个样本",live:"实时采样",stale:"采样已过期"})[model.status],model.status);
    render();
  }catch{
    if(id===sequence){
      status("连接中断 · 等待重连","stale");
      el("sampling-actual").textContent="连接中断 · 等待采集器回报";
    }
  }
}
window.addEventListener("sampling-saved",event=>{
  savedPolicy=event.detail;
  render();refresh();
});
for(const b of document.querySelectorAll("[data-range]"))b.addEventListener("click",()=>{
  range=Number(b.dataset.range);focusTime=null;refresh();
});
new ResizeObserver(()=>draw()).observe(el("plot"));
render();window.lucide.createIcons();refresh();setInterval(refresh,5000);
