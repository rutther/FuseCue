import test from 'node:test';
import assert from 'node:assert/strict';
import {collectionGraph, pageTargets} from '../src/collection-graph.mjs';

test('同名的两个 Pixel 都显示，多条闭环指向同一 Pixel 只计一次', () => {
  const form = {id: 7, capi_enabled: true};
  const target = pixel => ({name: '共用名称', pixel});
  const scope = (pixel, paths) => ({effective: true, target: target(pixel), form: '7', lead: paths});
  const scopes = [scope('101', ['/']), scope('202', ['/', '/ar/']), scope('101', ['/'])];
  const ids = path => pageTargets(form, scopes, [], path).map(t => t.pixel);
  assert.deepEqual(ids('/'), ['101', '202']);
  assert.deepEqual(ids('/ar/'), ['202']);
  assert.deepEqual(pageTargets(form, scopes, [target('202')], '/other/'), [target('202')]);
  assert.deepEqual(pageTargets({...form, capi_enabled: false}, scopes, [target('202')], '/'), []);
});

test('同一张表单的分支归属不串线，未绑定草稿保留且没有虚构下游',()=>{
  const loops=['a','b','draft'].map(id=>({id,name:id,provider:'meta',runtime:{state:'applied'}}));
  const forms=[{id:2,code:'same',name:'共用询盘'}];
  const paths=['/de/','/fr/','/both/'];
  const pages=paths.map(path=>({path,title:path,formCodes:['same']}));
  const scopes=Object.fromEntries(loops.slice(0,2).map(({id},i)=>[id,{
    form:'2', landing:[paths[i]], lead:[paths[i],'/both/'],target:{id:i+1,platform:'meta',name:id,pixel:String(i+1)}
  }]));
  for(const shared of [false,true]){
    const {nodes,edges}=collectionGraph({pages,forms,scopes},loops,shared);
    assert.equal(nodes.filter(n=>n.data.kind==='loop').length,3);
    assert.deepEqual(nodes.filter(n=>JSON.parse(n.id)[0]==='draft').map(n=>n.data.kind),['loop']);
    for(const edge of edges) assert.equal(JSON.parse(edge.source)[0],JSON.parse(edge.target)[0]);
    const extras=edges.filter(e=>e.className==='embed-only');
    assert.equal(extras.length,shared?2:0);
    assert.equal(edges.filter(e=>JSON.parse(e.source)[1]==='page:/both/'&&!e.className).length,2);
  }
});

test('总览按提交范围去重计数，同一页兼有浏览和提交时只占一个提交页',()=>{
  const loop={id:'a', name:'A', provider:'meta', runtime:{state:'applied'}};
  const config={forms:[{id:2,code:'f',name:'共用表单'}],pages:[],scopes:{a:{
    landing:['/','/fr/'],lead:['/fr/','/ar/'],form:'2',target:null,
  }}};
  const {nodes,edges}=collectionGraph(config,[loop],false,true);
  const pages=nodes.filter(n=>n.data.kind==='page');
  assert.equal(pages.length,1);
  assert.deepEqual([pages[0].data.title,pages[0].data.subtitle],['2 个提交页','1 个仅浏览页']);
  assert.equal(edges.filter(e=>e.source===pages[0].id).length,1);
  assert.ok(!nodes.some(n=>n.data.kind==='target'));
});

test('汇总和展开使用相同的平台入口色、目标色，站内连线保持中性',()=>{
  const palette={meta:'#2365cb',google:'#187649',tiktok:'#8044ae',microsoft:'#b75a14'};
  for(const [provider,color] of Object.entries(palette)){
    const loop={id:'a',name:'A',provider};
    const data={forms:[{id:2,code:'f',name:'F'}],pages:[],scopes:{a:{
      landing:['/'],lead:['/'],form:'2',target:{id:1,name:'T',platform:provider}
    }}};
    for(const compact of [true,false]){
      const {edges}=collectionGraph(data,[loop],false,compact);
      assert.deepEqual(edges.map(edge=>edge.style?.stroke).sort(),
        [color,color,undefined,undefined].sort());
      for(const edge of edges){
        const isPlatform=JSON.parse(edge.source)[1]==='loop:a'||JSON.parse(edge.target)[1]==='target:1';
        assert.equal(edge.style?.stroke,isPlatform?color:undefined);
      }
    }
  }
});
