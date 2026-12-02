import React, {useMemo, useState} from 'react';
import {Graph} from './RoutingDiagram.jsx';
import {collectionGraph, pageTargets} from './collection-graph.mjs';
import {routingGraph} from './routing-graph.mjs';

function sharedGraph(data, loops) {
  const routes = loops.map(loop => {
    const scope = data.scopes[loop.id];
    return {landing:[], lead:[], ...scope, key:loop.id, platform:loop.provider, name:loop.name,
      status:scope?.effective?'运行中':loop.runtime?.state==='paused'?'已暂停':scope?.revision?'未生效':'草稿',
      url:'#/flow/'+loop.id+'?view=design'};
  });
  const graph = routingGraph({...data,routes}, '', '', false);
  const usedForms = new Set(routes.map(r=>'form:'+r.form));
  graph.nodes = graph.nodes.filter(n=>n.data.kind!=='form'||usedForms.has(n.id));
  for (const node of graph.nodes) {
    if (node.data.kind === 'page') {
      const path = node.data.subtitle;
      const locale = data.pages.find(p=>p.path===path)?.locale;
      node.data.title = (locale ? locale.toUpperCase()+' · ' : '') + node.data.title;
      node.data.pagePath = path;
    }
  }
  return graph;
}

function PageRules({data,path,api,onSaved,canManage,loops}) {
  const page = data.pages.find(p=>p.path===path);
  const scopes = Object.entries(data.scopes).filter(([,s])=>s.effective && s.target);
  const forms = data.forms.filter(f=>page?.formCodes.includes(f.code)||scopes.some(([,s])=>s.lead.includes(path)&&s.form===String(f.id)));
  const [edit,setEdit] = useState(null), [busy,setBusy]=useState(false), [error,setError]=useState('');
  async function apply() {
    if (busy||!edit) return;
    setBusy(true);setError('');
    const {scope,id,included}=edit;
    try {
      await api.runtimeCommand(id,{action:'set_submission_page',expectedVersion:scope.version,
        expectedFlowVersion:scope.flowVersion,expectedRevision:scope.revision,formId:Number(scope.form),path,included});
      setEdit(null);
      onSaved();
    } catch (err) {setError(err.message);}
    finally {setBusy(false);}
  }
  return <section className="route-inspector" aria-label="页面回传规则">
    <header><strong>{page?.locale?.toUpperCase()} · {path}</strong><span>提交成功并获得营销同意时</span></header>
    {!forms.length && <p>当前页面没有已识别的询盘表单。</p>}
    {forms.map(f=>{
      const rules=scopes.filter(([id,s])=>s.form===String(f.id) && loops.some(loop=>loop.id===id));
      const targets=pageTargets(f,Object.values(data.scopes),data.siteTargets,path);
      return <div key={f.id}><strong>{f.name}</strong><p>实际配置的回传目标　{targets.map(t=>t.name+' · '+t.pixel).join('、') || '无'}</p>
        {canManage && f.capi_enabled && rules.length>0 && <details><summary>编辑回传规则</summary>
        {rules.map(([id,scope])=>{
          const included=scope.lead.includes(path);
          return <div className="route-rule" key={id}><span>{scope.name} · {scope.target.pixel}</span><button className="button small"
            disabled={busy||(!included&&!page?.formCodes.includes(f.code))||(included&&scope.lead.length===1)}
            onClick={()=>{setError('');setEdit({id,scope,included:!included});}}>
            {included?'移除此页':'加入此页'}</button></div>;
        })}</details>}</div>;
    })}
    {edit && <div className="route-rule-confirm"><p>{path} · {data.forms.find(f=>String(f.id)===edit.scope.form)?.name} 将{edit.included?'加入':'移出'}「{edit.scope.name}」的提交范围。其他页面沿用现有规则。</p>
      <button className="button primary small" disabled={busy} onClick={apply}>{busy?'正在应用…':'确认应用'}</button>
      <button className="button small" disabled={busy} onClick={()=>{setEdit(null);setError('');}}>取消</button></div>}
    {error && <p role="alert">{error}</p>}
  </section>;
}

export default function CollectionGraph({data,loops,environment,api,canManage,onSaved}) {
  const [shared,setShared]=useState(false),[focus,setFocus]=useState(''),[path,setPath]=useState('');
  const focused=loops.find(l=>l.id===focus);
  const graph=useMemo(()=>focused?collectionGraph(data,[focused],shared):sharedGraph(data,loops),[data,loops,focused,shared]);
  const currentPath=!focused && graph.nodes.some(n=>n.data.pagePath===path)?path:'';
  const highlighted=new Set();
  if(currentPath){
    const key='page:'+currentPath;
    for(const loop of loops){
      const s=data.scopes[loop.id];
      if(!s?.effective || !s.lead.includes(currentPath) || !data.forms.find(f=>String(f.id)===s.form)?.capi_enabled) continue;
      for(const [a,b] of [[key,'form:'+s.form],['form:'+s.form,'crm:'+loop.id],['crm:'+loop.id,'target:'+s.target.id],['loop:'+loop.id,key]]) highlighted.add(JSON.stringify([a,b]));
    }
  }
  const layoutKey='vorntek.shared-routes.v1.'+JSON.stringify([data.site,loops.map(l=>l.id),focused?.id,shared]);
  return <section className="guide-relations" aria-label="闭环配置关系图">
    <div className="relation-tools"><div className="relation-choices" role="group" aria-label="查看闭环">
      <button aria-pressed={!focused} onClick={()=>{setFocus('');setPath('');}}>本页全部</button>
      {loops.map(l=><button key={l.id} aria-pressed={focus===l.id} onClick={()=>{setFocus(l.id);setPath('');}}>{l.name}</button>)}</div>
      {focused && <label><input type="checkbox" checked={shared} onChange={e=>setShared(e.target.checked)}/> 显示其他挂载页（虚线）</label>}</div>
    {data.siteTargets.length>0 && (environment==='all'||environment===data.environment) && <aside className="relation-global"><strong>全站回传目标</strong>{data.siteTargets.map(t=><a key={t.url} href={t.url}>{t.name} · {t.pixel}</a>)}</aside>}
    {!data.catalogAvailable && <p role="status">网站页面目录暂不可用，当前显示已保存的配置范围。</p>}
    {!focused && !currentPath && <p className="route-hint">点选页面，查看这张页面上的表单及其回传目标。</p>}
    {currentPath && <PageRules key={currentPath} data={data} path={currentPath} api={api} canManage={canManage} onSaved={onSaved} loops={loops}/>}
    <Graph key={JSON.stringify(graph)} graph={graph} storageKey={layoutKey} pagePath={currentPath} highlighted={highlighted} onPage={setPath} onExpandPages={setFocus}/>
  </section>;
}
