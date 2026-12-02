const columns = ['loop', 'page', 'form', 'crm', 'target'];
export const columnLabels = ['获客闭环', '落地页 / 提交页', '获客表单', '客户管理', '回传目标'];
const platformColors = {meta:'#2365cb', google:'#187649', tiktok:'#8044ae', microsoft:'#b75a14'};

export function routeEdge(source, target, platform) {
  const stroke = platformColors[platform];
  return {id:JSON.stringify([source, target]), source, target, selectable:false,
    ...(stroke ? {style:{stroke, strokeWidth:1.8}} : {})};
}

export function routingGraph(data, routeKey, query, shared) {
  const nodes = new Map(), edges = new Map(), counts = new Map();
  const pages = new Map(data.pages.map(page => [page.path, page]));
  const forms = new Map(data.forms.map(form => [String(form.id), form]));
  const term = query.trim().toLowerCase();
  const routes = data.routes.filter(route => !routeKey || route.key === routeKey);
  const rank = ['', '未使用', '草稿', '已暂停', '已应用', '运行中'];
  function add(kind, key, title, subtitle, href, status = '未使用', platform = '') {
    const id = kind + ':' + key;
    if (!nodes.has(id)) {
      const row = counts.get(kind) || 0;
      counts.set(kind, row + 1);
      const position = {x: columns.indexOf(kind) * 252, y: row * 104};
      nodes.set(id, {id, type:'routingNode', position, data: {
        kind, title, subtitle, href, status, platform, width:190, height:66,
      }});
    } else if (rank.indexOf(status) > rank.indexOf(nodes.get(id).data.status)) nodes.get(id).data.status = status;
    return id;
  }
  function link(source, target) {
    const edge = routeEdge(source, target, nodes.get(source).data.platform || nodes.get(target).data.platform);
    edges.set(edge.id, edge);
  }
  for (const r of routes) {
    const f = forms.get(r.form);
    if (term && (!f || !(f.name + ' ' + f.code).toLowerCase().includes(term))) continue;
    const platform = r.platform || '';
    const loop = add('loop', r.key, r.name, r.status, r.url, r.status, platform);
    const pageNode = path => add('page', path, pages.get(path)?.title || path, path,
      pages.has(path) ? path : null, [...r.landing, ...r.lead].includes(path) ? r.status : '未使用');
    // The first column owns a page scope. A submit-only page also belongs to
    // its loop, even when visitors first arrive on a different landing page.
    for (const path of new Set([...r.landing, ...r.lead])) link(loop, pageNode(path));
    if (!f) continue;
    const form = add('form', f.id, f.name, f.code, f.url, r.status);
    for (const path of r.lead) link(pageNode(path), form);
    if (shared) {
      for (const page of data.pages) {
        if (page.formCodes.includes(f.code)) link(pageNode(page.path), form);
      }
    }
    // Each CRM card represents this loop's branch. A shared form does not imply
    // a submission matched every loop or reached every destination.
    const crm = add('crm', r.key, '销售线索', r.name, '/admin/sales/leads/', r.status);
    link(form, crm);
    if (r.target) link(crm, add('target', r.target.id, r.target.name, r.target.platform, r.target.url, r.status, r.target.platform));
  }
  if (!routeKey) {
    for (const f of data.forms) {
      if (!term || (f.name + ' ' + f.code).toLowerCase().includes(term))
        add('form', f.id, f.name, f.code, f.url);
    }
  }
  return {nodes:[...nodes.values()], edges:[...edges.values()]};
}
