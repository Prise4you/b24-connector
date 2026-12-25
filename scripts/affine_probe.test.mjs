import test from 'node:test';
import assert from 'node:assert/strict';
import {inspect,childEnv} from './affine_probe.mjs';

const env={PATH:'bin',RUNNER_TEMP:'tmp',AFFINE_BASE_URL:'https://example.test',
 AFFINE_API_TOKEN:'sample',AFFINE_EMAIL:'example',AFFINE_SERVICE_PASSWORD:'example',
 CONNECTOR_TOKEN:'excluded'};
test('isolate auth routes',()=>{
  const service=childEnv(env,'service','w'), delivery=childEnv(env,'delivery','w');
  assert.equal(service.AFFINE_API_TOKEN,undefined);
  assert.equal(service.CONNECTOR_TOKEN,undefined);
  assert.equal(delivery.AFFINE_PASSWORD,undefined);
  assert.equal(service.AFFINE_PASSWORD,'example');
  assert.equal(service.AFFINE_LOGIN_AT_START,'sync');
});
const root={type:'folder',data:'root',parentId:null,id:'folder'};
function probe(changes={}) {
  const values={current_user:{email:'example',id:'u',disabled:false},list_workspaces:[{id:'w'}],
    get_workspace:{id:'w',permissions:{Workspace_Read:true,Workspace_CreateDoc:false}},
    list_organize_nodes:{workspaceId:'w',nodes:[root]},...changes};
  return inspect(async(name,args)=>{
    assert.ok(Object.hasOwn(values,name));
    if(name==='list_organize_nodes') assert.deepEqual(args,{workspaceId:'w'});
    return values[name];
  },'example','w','root');
}
test('read does not imply write',async()=>{
  assert.deepEqual(await probe(),{member:true,read:true,create:false,rootMatches:1});
  assert.deepEqual(await probe({list_workspaces:[]}),{member:false});
});
test('wrong actor, permission or tree',async()=>{
  for(const change of [{current_user:null},{current_user:{id:'x',email:'other',disabled:false}},
      {get_workspace:{id:'w',permissions:{Workspace_Read:false}}},
      {list_organize_nodes:{workspaceId:'other',nodes:[root]}}])
    await assert.rejects(probe(change));
});
test('missing and ambiguous root',async()=>{
  for(const nodes of [[],[root,{...root,id:'other'}]])
    assert.equal((await probe({list_organize_nodes:{workspaceId:'w',nodes}})).rootMatches,nodes.length);
});

import {checkRoute} from './affine_probe.mjs';
test('same month in another project is not the selected document', async()=>{
  const route={kind:'client', title:'Synthetic',period:'Январь 2026'};
  const folder=(id,parentId,data)=>({type:'folder',id,parentId,data});
  const nodes=[folder('c','r','Клиентские проекты'),folder('p','c',route.title),
    folder('j','p','Журнал'),{type:'doc',data:'a',parentId:'p'},{type:'doc',data:'b',parentId:'other'}];
  const call=async(name,{title})=>{
    assert.equal(name,'find_doc_by_title');
    return {truncated:false,query:title,workspaceDocCount:2,
      matches:[{title,id:title==='Обзор'?'a':'b',inTrash:false}]};
  };
  const run=()=>checkRoute(call,'w',nodes,'r',route);
  assert.deepEqual(await run(),{overview:'linked',monthly:'no_link_found'});
  nodes[4].parentId='j';
  assert.equal((await run()).monthly,'linked');
  nodes.push({...nodes[4]});
  assert.equal((await run()).monthly,'review');
  nodes.splice(4);
  assert.equal((await run()).monthly,'review');
  nodes.push(folder('x','c',route.title));
  await assert.rejects(run());
});
test('incomplete search cannot prove absence',async()=>{
  const nodes=['Клиентские проекты','demo','Журнал'].map((data,i)=>({type:'folder',data,id:String(i+1),parentId:String(i)}));
  await assert.rejects(checkRoute(async()=>({truncated:true,matches:[]}),'w',nodes,'0',{title:'demo',kind:'client'}));
});
