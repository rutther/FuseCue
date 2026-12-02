import assert from 'node:assert/strict';
import test from 'node:test';
import {routingGraph} from '../src/routing-graph.mjs';
import {snapCard} from '../src/routing-snap.mjs';

const base = {
  forms:[{id:1, name:'询盘', code:'contact', url:'/admin/forms/1/'}],
  pages:['/home/', '/contact/', '/shared/'].map(path => ({path, title:path, formCodes:['contact']})),
};
const route = {
  key:'one', name:'第一条闭环', platform:'meta', status:'已应用', url:'/admin/flow/1/',
  landing:['/home/'], lead:['/contact/'], form:'1',
  target:{id:1, name:'数据集一', platform:'meta', url:'/admin/integrations/1/'},
};
const data = {...base, routes:[route,{...route, key:'two', target:{...route.target,id:2}}]};

test('共享表单只创建一张卡，每个闭环保留自己的 CRM 分支与回传目标',()=>{
  const {nodes, edges} = routingGraph(data, '', '', false);
  assert.equal(nodes.filter(n=>n.data.kind==='form').length, 1);
  assert.equal(nodes.filter(n=>n.data.kind==='crm').length, 2);
  assert.ok(edges.some(e=>e.source==='crm:one' && e.target==='target:1'));
  assert.ok(!edges.some(e=>e.source==='crm:one' && e.target==='target:2'));
  assert.ok(!edges.some(e=>e.source==='page:/home/' && e.target==='form:1'));
  assert.deepEqual(edges.filter(e=>e.target==='page:/contact/').map(e=>e.source).sort(), ['loop:one','loop:two']);
});

test('查询、闭环筛选、实际共用页面和无配置的表单各自保持正确范围',()=>{
  assert.equal(routingGraph(data,'','不存在',false).nodes.length, 0);
  const shared = routingGraph(data,'one','contact',true);
  assert.ok(shared.nodes.some(n=>n.id==='page:/shared/'));
  assert.ok(!shared.nodes.some(n=>n.id==='target:2'));
  assert.equal(routingGraph({...base,routes:[]},'','',false).nodes[0].data.status,'未使用');
});

test('跨列按连接点中线吸附，缩放后仍以屏幕像素判断；不修改参照节点',()=>{
  const {nodes} = routingGraph(data,'one','',false);
  const page = nodes.find(n=>n.id==='page:/contact/');
  const form = nodes.find(n=>n.id==='form:1');
  const initial = {...form.position};
  const near = {x:page.position.x+20, y:form.position.y+5};
  assert.equal(snapCard(page, near, [page,form], 1).position.y, form.position.y);
  assert.equal(snapCard(page, near, [page,form], 2).position.y, near.y);
  assert.deepEqual(form.position, initial);
});
