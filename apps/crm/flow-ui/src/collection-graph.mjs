import {routeEdge, routingGraph} from './routing-graph.mjs';

const statusText = {applied:'运行中', inactive:'未生效', paused:'已暂停', unavailable:'运行未开启', not_applied:'草稿'};

// Multiple loops can share a Pixel, and different Pixels can share a display name.
export function pageTargets(form, scopes, siteTargets, path) {
  if (!form.capi_enabled) return [];
  const targets = new Map();
  for (const scope of scopes) {
    if (scope.effective && scope.target && scope.form === String(form.id) && scope.lead.includes(path)) {
      targets.set(scope.target.pixel, scope.target);
    }
  }
  for (const target of siteTargets) targets.set(target.pixel, target);
  return [...targets.values()];
}

export function collectionGraph(data, loops, shared, compact = false) {
  const graph = {nodes:[], edges:[]};
  let top = 0;
  for (const loop of loops) {
    const scope = data.scopes[loop.id] || {landing:[], lead:[], form:'', target:null};
    const status = loop.archived ? '已归档' : statusText[loop.runtime?.state] || '状态待核对';
    const route = {...scope, key:loop.id, platform:loop.provider, name:loop.name, status,
      url:'#/flow/' + loop.id + (loop.archived ? '?view=verification' : '?view=design')};
    const branch = routingGraph({...data, routes:[route]}, loop.id, '', shared);
    if (compact) summarizePages(branch, scope, loop.id);
    else {
      for (const node of branch.nodes.filter(n=>n.data.kind==='page')) {
        const path = node.data.subtitle;
        const locale = data.pages.find(p=>p.path===path)?.locale;
        const role = scope.lead.includes(path) ? '提交页' : scope.landing.includes(path) ? '仅浏览' : '仅挂载';
        node.data.fullTitle = node.data.title;
        node.data.title = [locale,role].filter(Boolean).join(' · ');
      }
    }
    const id = key => JSON.stringify([loop.id, key]);
    const maxY = Math.max(0,...branch.nodes.map(node=>node.position.y));
    for (const node of branch.nodes) {
      const form = node.data.kind === 'form' && data.forms.find(f=>String(f.id)===scope.form);
      const subtitle = node.data.kind === 'target' ? scope.target.pixel : node.data.subtitle;
      const cardStatus = form && form.capi_enabled === false ? '回传已关闭' : node.data.status;
      graph.nodes.push({...node, id:id(node.id), data:{...node.data,subtitle,status:cardStatus},
        position:{x:node.position.x, y:top + (node.data.kind==='page' ? node.position.y : maxY/2)}});
    }
    for (const edge of branch.edges) {
      const source=id(edge.source), target=id(edge.target);
      const embedOnly = edge.source.startsWith('page:') && edge.target.startsWith('form:') &&
        !scope.lead.includes(edge.source.slice(5));
      graph.edges.push({...edge, id:JSON.stringify([source,target]), source, target,
        ...(embedOnly ? {className:'embed-only',ariaLabel:'仅挂载表单',style:{strokeDasharray:'5 5',stroke:'#8492a5'}} : {})});
    }
    top += maxY + (compact ? 100 : 134);
  }
  return graph;
}


function summarizePages(branch, scope, loopId) {
  const pages = branch.nodes.filter(node=>node.data.kind==='page');
  if (!pages.length) return;
  const leadCount = new Set(scope.lead).size;
  const browseOnly = new Set(scope.landing.filter(path=>!scope.lead.includes(path))).size;
  const summary = {...pages[0],id:'page-group',position:{...pages[0].position,y:0},
    data:{...pages[0].data,title:leadCount + ' 个提交页',subtitle:browseOnly + ' 个仅浏览页',href:null,summaryLoop:loopId}};
  branch.nodes = [...branch.nodes.filter(n=>n.data.kind!=='page'),summary];
  branch.edges = branch.edges.filter(e=>!e.source.startsWith('page:')&&!e.target.startsWith('page:'));
  const loop = branch.nodes.find(n=>n.data.kind==='loop');
  branch.edges.push(routeEdge(loop.id, summary.id, loop.data.platform));
  const form = branch.nodes.find(n=>n.data.kind==='form');
  if (leadCount && form) branch.edges.push(routeEdge(summary.id, form.id));
}
