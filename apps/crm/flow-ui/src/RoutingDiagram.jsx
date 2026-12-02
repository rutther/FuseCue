import React, {useCallback, useEffect, useId, useLayoutEffect, useRef, useState} from 'react';
import IconX from '@tabler/icons-react/dist/esm/icons/IconX.mjs';
import IconArrowRight from '@tabler/icons-react/dist/esm/icons/IconArrowRight.mjs';
import IconBrandMeta from '@tabler/icons-react/dist/esm/icons/IconBrandMeta.mjs';
import IconRoute from '@tabler/icons-react/dist/esm/icons/IconRoute.mjs';
import IconBrowser from '@tabler/icons-react/dist/esm/icons/IconBrowser.mjs';
import IconForms from '@tabler/icons-react/dist/esm/icons/IconForms.mjs';
import IconInbox from '@tabler/icons-react/dist/esm/icons/IconInbox.mjs';
import IconTarget from '@tabler/icons-react/dist/esm/icons/IconTarget.mjs';
import {ReactFlow, Background, Controls, Handle, Position, ViewportPortal, applyNodeChanges} from '@xyflow/react';
import {columnLabels} from './routing-graph.mjs';
import {snapCard} from './routing-snap.mjs';
import {observeCanvasSize} from './canvasResize.mjs';

function Card({data}) {
  const Glyph = data.platform === 'meta' ? IconBrandMeta :
    ({loop:IconRoute,page:IconBrowser,form:IconForms,crm:IconInbox,target:IconTarget})[data.kind];
  return <div className="route-card">
    {data.kind !== 'loop' && <Handle type="target" position={Position.Left}/>}
    <span className="route-glyph" data-platform={data.platform}><Glyph size={19}/></span>
    <strong title={data.fullTitle || data.title}>{data.pagePath ? <button type="button" className="nodrag route-page-pick"
      aria-label={'查看页面规则 '+data.pagePath} onClick={()=>data.pickPage(data.pagePath)}>{data.title}</button>
      : data.href ? <a className="nodrag" href={data.href}>{data.title}</a> : data.title}</strong><small title={data.subtitle}>{data.subtitle}</small>
    {data.status && <i title={data.status} aria-label={data.status} data-status={data.status}/>}
    {data.kind !== 'target' && <Handle type="source" position={Position.Right}/>}
  </div>;
}
const nodeTypes = {routingNode:Card};
const fitOptions = {padding:0.12,minZoom:0.2,maxZoom:1};

const actionLabels = {loop:'查看闭环配置',page:'打开网站页面',form:'查看表单配置',crm:'进入销售线索',target:'查看平台接入'};

function CardActions({menu, dismiss, onExpandPages}) {
  const panel = useRef(null);
  const titleId = useId();
  const {data} = menu.n;
  useLayoutEffect(()=>{
    const el = panel.current;
    const gap = 8;
    el.style.left = Math.max(gap,Math.min(menu.x,document.documentElement.clientWidth-el.offsetWidth-gap))+'px';
    el.style.top = Math.max(gap,Math.min(menu.y,window.innerHeight-el.offsetHeight-gap))+'px';
    (el.querySelector('.route-menu-action') || el.querySelector('button')).focus({preventScroll:true});
  },[menu]);
  useEffect(()=>{
    function outside(event) {
      if (!panel.current?.contains(event.target)) dismiss();
    }
    document.addEventListener('pointerdown',outside,true);
    document.addEventListener('focusin',outside);
    window.addEventListener('resize',dismiss);
    return ()=>{
      document.removeEventListener('pointerdown',outside,true);
      document.removeEventListener('focusin',outside);
      window.removeEventListener('resize',dismiss);
    };
  },[dismiss]);
  function close() {
    dismiss();
    menu.trigger?.focus({preventScroll:true});
  }
  return <div className="route-menu" role="dialog" aria-labelledby={titleId} ref={panel}
    onKeyDown={event=>{if(event.key==='Escape'){event.stopPropagation();close();}}}>
    <div className="route-menu-head"><strong id={titleId}>{data.title}</strong>
      <button className="route-menu-close" type="button" title="关闭此菜单" aria-label="关闭此菜单" onClick={close}><IconX size={14}/></button>
    </div>
    {data.href && <a className="route-menu-action" href={data.href} onClick={dismiss}>{actionLabels[data.kind]}<IconArrowRight size={16}/></a>}
    {data.summaryLoop && <button className="route-menu-action" type="button" onClick={()=>{dismiss();onExpandPages(data.summaryLoop);}}>展开页面明细<IconArrowRight size={16}/></button>}
    {!data.href && !data.summaryLoop && <small>暂无可打开的页面</small>}
  </div>;
}

export function Graph({graph, storageKey, onExpandPages, onPage, pagePath, highlighted}) {
  const saved = useRef({});
  const [nodes, setNodes] = useState(() => {
    try { saved.current = JSON.parse(localStorage.getItem(storageKey)) || {}; } catch {}
    return graph.nodes.map(n => {
      const p = saved.current[n.id];
      return Number.isFinite(p?.x) && Number.isFinite(p?.y) ? {...n, position:p} : n;
    });
  });
  const positions = useRef(nodes), last = useRef({}), api = useRef(null);
  const paper = useRef(null);
  useEffect(()=>observeCanvasSize(paper.current,()=>api.current?.fitView(fitOptions)),[]);
  const [guide, setGuide] = useState(null), [menu, setMenu] = useState(null);
  const dismiss = useCallback(()=>setMenu(null),[]);
  const change = useCallback(changes => {
    let line = null;
    const next = changes.map(c => {
      if (c.type !== 'position' || !c.position) return c;
      const n = positions.current.find(item => item.id === c.id);
      if (!n) return c;
      const snap = snapCard(n, c.position, positions.current, api.current?.getZoom() || 1, last.current);
      last.current = c.dragging ? snap.matches : {};
      if (c.dragging && snap.matches.y) line = {x:Math.min(snap.center.x,snap.matches.y.point.x),
        y:snap.center.y, width:Math.abs(snap.center.x-snap.matches.y.point.x)};
      if (c.dragging === false) {
        saved.current[n.id] = snap.position;
        try { localStorage.setItem(storageKey, JSON.stringify(saved.current)); } catch {}
      }
      return {...c, position:snap.position};
    });
    if (changes.some(c => c.type === 'position')) setGuide(line);
    positions.current = applyNodeChanges(next, positions.current);
    setNodes(positions.current);
  }, [storageKey]);
  if (!nodes.length) return <p className="route-empty">没有匹配的配置或表单。</p>;
  return <div ref={paper} className="route-paper" onKeyDown={e=>{if(e.key==='Escape') setMenu(null);}}>
    <ReactFlow nodes={nodes.map(n=>n.data.pagePath?{...n,data:{...n.data,pickPage:onPage}}:n)}
      edges={pagePath?graph.edges.map(e=>({...e,style:{...e.style,...(highlighted.has(e.id)?{stroke:e.style?.stroke||'#42678c',strokeWidth:3}:{opacity:.18})}})):graph.edges}
      nodeTypes={nodeTypes} onInit={instance=>{api.current=instance;}}
      onNodesChange={change} fitView fitViewOptions={fitOptions}
      minZoom={0.2} nodesConnectable={false} deleteKeyCode={null} multiSelectionKeyCode={null}
      onPaneClick={()=>setMenu(null)} onMoveStart={()=>setMenu(null)}
      onNodeDragStart={()=>{last.current={};setMenu(null);}} onNodeDragStop={()=>setGuide(null)}
      onNodeClick={(_,n)=>{if(n.data.pagePath) onPage(n.data.pagePath);}}
      onNodeDoubleClick={(_,n)=>{if(n.data.href&&!n.data.pagePath) window.location.assign(n.data.href);}}
      onNodeContextMenu={(e,n)=>{e.preventDefault();setMenu({n,x:e.clientX,y:e.clientY,trigger:e.target.closest('.react-flow__node')});}}>
      <Background gap={22}/><Controls showInteractive={false}/>
      <ViewportPortal>{columnLabels.map((label,i)=><strong key={label} className="route-lane" style={{left:i*252}}>{label}</strong>)}
      {guide && <div className="route-guide" style={{left:guide.x,top:guide.y,width:guide.width}}/>}</ViewportPortal>
    </ReactFlow>
    {menu && <CardActions menu={menu} dismiss={dismiss} onExpandPages={onExpandPages}/>}
  </div>;
}
