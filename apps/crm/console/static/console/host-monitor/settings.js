const byId = id => document.getElementById(id);
const form = byId("sampling-form");
const message = byId("manage-status");
const url = byId("host-monitor").dataset.settings;
const save = form.querySelector("[type=submit]");
const toggles = [...document.querySelectorAll(".manage-tools [aria-controls]")];
const fmt = ts => new Date(ts*1000).toLocaleString("zh-CN",{timeZone:"Asia/Hong_Kong",hour12:false});
let original, reading=0, writing=false;

async function load(options={}) {
  const res = await fetch(url,{cache:"no-store",...options});
  if (res.redirected) throw Error("登录已过期，请重新登录后台。");
  const data = await res.json();
  if (!res.ok) throw Object.assign(Error(data.error || "无法读取主机设置。"),{code:res.status});
  return data;
}
function changed() {
  return original && (Number(form.elements.interval.value)!==original.interval ||
    Number(form.elements.hours.value)!==original.hours);
}
function reflect(settings) {
  original=settings;
  form.elements.interval.value=String(settings.interval);
  form.elements.hours.value=String(settings.hours);
  form.elements.interval.disabled=form.elements.hours.disabled=false;
  save.disabled=true;
}
function showAudit(records) {
  const box=byId("monitor-audit");
  box.replaceChildren();
  if(!records.length) {box.textContent="尚无采集设置变更。";return;}
  for(const item of records) {
    const p=document.createElement("p");
    p.textContent=fmt(item.ts)+" · 用户 #"+item.actor+" · "+item.description;
    box.append(p);
  }
}
for(const toggle of toggles) toggle.addEventListener("click",async()=>{
  if(writing) return;
  const panel=byId(toggle.getAttribute("aria-controls")), show=panel.hidden;
  const version=++reading;
  for(const button of toggles) {
    const active=button===toggle && show;
    button.setAttribute("aria-expanded",String(active));
    byId(button.getAttribute("aria-controls")).hidden=!active;
  }
  message.textContent="";
  if(!show) return;
  if(panel===form && changed()) {message.textContent="保留了尚未保存的修改。";return;}
  if(panel===form) {
    form.elements.interval.disabled=form.elements.hours.disabled=save.disabled=true;
    original=null;
  }
  message.textContent="正在读取…";
  try {
    const data=await load();
    if(version!==reading) return;
    if(panel===form) reflect(data.settings); else showAudit(data.records);
    message.textContent="";
  } catch(error) {if(version===reading) message.textContent=error.message;}
});
form.addEventListener("change",()=>{save.disabled=!changed() || writing;});
form.addEventListener("submit",async event=>{
  event.preventDefault();
  if(!changed() || writing) return;
  if(Number(form.elements.hours.value)<original.hours && !window.confirm("缩短保留时间会清理超期的资源样本，确认保存？")) return;
  const payload={revision:original.revision, interval:Number(form.elements.interval.value), hours:Number(form.elements.hours.value)};
  writing=true;
  save.disabled=form.elements.hours.disabled=form.elements.interval.disabled=true;
  try {
    const data=await load({method:"POST",headers:{"Content-Type":"application/json","X-CSRFToken":form.elements.csrfmiddlewaretoken.value},
      body:JSON.stringify(payload)});
    reflect(data.settings);
    message.textContent="采集设置已保存。";
    window.dispatchEvent(new CustomEvent("sampling-saved",{detail:data.settings}));
  } catch(error) {
    if(error.code===409) original=null;
    message.textContent=error.message;
  } finally {
    writing=false;
    form.elements.hours.disabled=form.elements.interval.disabled=!original;
    save.disabled=!changed();
  }
});
const issueNames={root_space:"系统盘剩余空间不足",data_space:"数据盘剩余空间不足",storage_mapping:"数据盘挂载异常",
  root_inodes:"系统盘可用文件节点不足",data_inodes:"数据盘可用文件节点不足",
  backup_stale:"主库备份逾期",backup_failed:"主库备份失败",backup_invalid:"主库归档格式异常",
  conversation_backup_stale:"会话备份逾期",conversation_backup_missing:"缺少会话备份"};
window.addEventListener("monitor-sample",event=>{
  const {latest,policy,now}=event.detail;
  const report=latest?.health;
  byId("source-node").textContent=latest?.node||"等待主机";
  byId("source-if").textContent=latest?.interface||"—";
  byId("source-interval").textContent=latest?latest.interval+" 秒":"—";
  byId("source-hours").textContent=policy.hours+" 小时";
  byId("health-clock").textContent=report?fmt(report.ts):"无最新回执";
  byId("health-state").textContent=!report?"暂无巡检回执":now-report.ts>900?"巡检回执已过期":
    report.issues.length?report.issues.length+" 项需关注":"最近巡检正常";
  const issues=byId("health-issues");
  issues.replaceChildren();
  for(const code of report?.issues||[]) {
    const item=document.createElement("li");item.textContent=issueNames[code] || code;issues.append(item);
  }
  issues.hidden=!issues.childElementCount;
  byId("backup-main").textContent=report?.main_backup?fmt(report.main_backup)+" · "+
    (report.main_format?"归档格式已核对":"归档格式待核对"):"暂无归档回执";
  byId("backup-chat").textContent=report?.chat_backup?fmt(report.chat_backup)+" · "+
    (report.chat_state==="present"?"已发现归档":"归档待核对"):"暂无归档回执";
});
