const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const clock = require('node:crypto');
const store = () => { const values=new Map(); return {
  getItem:key=>values.get(key) || null, setItem:(key,v)=>values.set(key,v), removeItem:key=>values.delete(key)
}; };
const ctx=vm.createContext({window:{},crypto:clock.webcrypto});
vm.runInContext(fs.readFileSync('app/web/desk-drafts.js','utf8'),ctx);
const api=ctx.window.BookingDeskDrafts;
const rec = (key,extras={})=>({key,company_id:key,major:'업체 '+key,sheet_title:'분류 '+key,rooms:[key+'1',key+'2'],
  region:'원주',price:'5만원',price_amount:50000,room_authority:'auto',unit_prices:{},...extras});
function setup() {
  const records=[rec('A'),rec('B')], state={folder:'this-db',revision:'r1',entries:records}, storage=store();
  return {state,storage,d:api.create(state,storage),a:records[0],b:records[1]};
}
const edit=(d,e,patch)=>d.set(e,{...api.initial(e),...patch});
const ack=p=>({keys:p.edits.map(e=>e.key),saved_keys:p.edits.map(e=>e.key),revision:'r2'});

test('multiple local writes survive reload; one compact save without collection, selection or date filters',async()=>{
  const {state,storage,d,a,b}=setup();
  edit(d,a,{rooms:'A1\n반려견 A2',removed_confirmed:true});
  edit(d,b,{price:'60,000원',unit_prices:{B2:'81,000'}});
  const next=api.create(state,storage);
  assert.equal(next.size,2);
  let count=0;
  const send=async(path,p)=>{
    count++;
    assert.equal(path,'/api/apply'); assert.equal(p.review_edit,true); assert.equal(p.collect_after,false);
    assert.equal(p.desk_batch,true); assert.equal(p.force_manual,undefined); assert.match(p.desk_request_id,/^[0-9a-f-]{36}$/);
    assert.equal(p.edits[0].room_authority,'manual'); assert.equal(p.edits[0].price,'5만원');
    assert.equal(p.edits[1].unit_prices.B2,81000); assert.equal(p.edits[1].price,'60000'); assert.equal(p.edits[1].room_authority,undefined);
    assert.equal(p.edits[1].result,undefined);return ack(p); };
  await Promise.all([next.submit(state,send),next.submit(state,send)]);
  assert.equal(count,1);assert.equal(api.create(state,storage).size,0);
});

test('unrelated revision can advance; metadata drift, invalid/missing/archived rows reject the whole batch locally',async()=>{
  const {state,d,a,b}=setup();let writes=0;
  edit(d,a,{price:'7,500'}); edit(d,b,{rooms:'B2',removed_confirmed:false});
  const send=async(_path,p)=>{writes++;return ack(p);};
  await assert.rejects(d.submit(state,send),/기존 객실/); assert.equal(writes,0); assert.equal(d.size,2);
  edit(d,b,{rooms:'B2',removed_confirmed:true});
  b.unit_prices={B2:42000};
  await assert.rejects(d.submit(state,send),/원장 내용/);assert.equal(writes,0);
  d.rebase(b); state.revision='r2';b.archived=true;
  await assert.rejects(d.submit(state,send),/보관/);assert.equal(writes,0);
  b.archived=false;await d.submit(state,send);assert.equal(writes,1);
});

test('partial acknowledgement or unsaved edit is retained; network error resumes same cloud request',async()=>{
  const {state,storage,d,a,b}=setup();state.cloud=true;
  edit(d,a,{price:'3000'});edit(d,b,{price:'4000'});
  let submitted,requests=0;
  await assert.rejects(d.submit(state,async(path,p)=>{requests++;submitted=p;throw Error('network');}),/network/);
  const restored=api.create(state,storage);
  await assert.rejects(restored.reconcile(state,async()=>({state:'completed',response:{saved_keys:['A']}})),/모든 항목/);
  assert.equal(restored.size,2);
  edit(restored,a,{price:'5000'});
  const complete=await restored.submit(state,async(path,p)=>{
    if(path==='/api/job'){assert.equal(p.id,submitted.desk_request_id);return {state:'completed',response:ack(submitted)};}
    requests++;throw Error('unexpected redispatch');});
  assert.equal(requests,1);assert.equal(complete.keys.length,2);assert.equal(restored.size,1);
  assert.equal(restored.get('A').price,'5000');assert.equal(restored.pending,false);
});

test('blank names, duplicate names and malformed amounts fail while ranges already present in DB survive metadata edits',async()=>{
  const {state,d,a}=setup();
  assert.match(api.validate(a,{rooms:'A1\nA1'}),/중복/);
  assert.match(api.validate(a,{rooms:'A1\nA2\n'}),/빈 줄/);
  assert.match(api.validate(a,{price:'1,00,000'}),/금액/);
  a.price='5~7만원';a.price_amount=null;
  edit(d,a,{region:'서울'});
  await d.submit(state,async(_path,p)=>{assert.equal(p.edits[0].price,'5~7만원');return ack(p);});
});

test('confirmed source decisions join ordinary typed prices and other companies in the same request',async()=>{
  const {state,d,a,b}=setup();
  const peer=rec('C',{company_id:'A'});state.entries.push(peer);
  for(const e of [a,peer])Object.assign(e,{rules_revision:'rr',items_checked_at:'2026-12-05'});
  edit(d,peer,{price:'100000'});edit(d,b,{price:'60000'});
  const payload={key:'A',revision:'r1',rules_revision:'rr',items_checked_at:'2026-12-05',archive_empty_keys:['C'],
    decisions:[{itemKey:'101',mode:'include',target_key:'A',room_name:'A1'},{itemKey:'102',mode:'exclude'}]};
  d.stageApproval(a,payload,state);
  assert.equal(d.size,3);assert.equal(d.get('A').assigned_source,true);assert.equal(d.get('C').archive_planned,true);
  assert.equal(d.get('C').price,'100000');assert.equal(d.get('A').rooms,'A1');
  state.revision='unrelated-update';
  await d.submit(state,async(path,p)=>{
    assert.equal(p.source_approvals.length,1);assert.equal(p.source_approvals[0].revision,state.revision);
    assert.equal(p.edits.length,3);return ack(p);});
  assert.equal(d.size,0);
});

test('absent request is not run by recovery; an explicit retry reuses the same ID, transient reads preserve it',async()=>{
  const {state,storage,d,a}=setup();state.cloud=true;edit(d,a,{price:'25000'});
  let sentId,requests=0;
  await assert.rejects(d.submit(state,async(_p,body)=>{requests++;sentId=body.desk_request_id;throw Error('before dispatch');}),/dispatch/);
  const next=api.create(state,storage);
  await next.reconcile(state,async(path)=>{assert.equal(path,'/api/job');return {state:'idle'};});
  assert.equal(requests,1);
  await assert.rejects(next.submit(state,async(path)=>{assert.equal(path,'/api/job');throw Error('temporary read');}),/temporary/);
  assert.equal(next.pending,true);
  await next.submit(state,async(path,args)=>{
    if(path==='/api/job') {assert.equal(args.id,sentId);return {state:'idle'};}
    requests++;assert.equal(args.desk_request_id,sentId);return ack(args);});
  assert.equal(requests,2);assert.equal(next.size,0);
});

test('unrelated edits made in separate tabs survive another tab clearing its acknowledged rows',async()=>{
  const {state,storage,d,a,b}=setup(),tab=api.create(state,storage);
  edit(d,a,{price:'5000'});edit(tab,b,{price:'6000'});
  assert.equal(api.create(state,storage).size,2);
  await d.submit(state,async(_p,body)=>ack(body));
  const reload=api.create(state,storage);assert.equal(reload.size,1);assert.equal(reload.get('B').price,'6000');
});

test('rebase preserves new unedited fields and overrides with independently edited per-room amounts',()=>{
  const {d,a}=setup();
  a.unit_prices={A1:66000,A2:77000};
  edit(d,a,{region:'서울',unit_prices:{A1:'70000',A2:'77000'}});
  a.unit_prices={A1:66000,A2:84000};a.price='8만원';a.price_amount=80000;
  assert.equal(d.conflict(a),true);
  d.rebase(a);
  assert.equal(d.conflict(a),false);
  assert.equal(d.get(a.key).unit_prices.A2,84000);assert.equal(d.get(a.key).unit_prices.A1,'70000');
  assert.equal(d.get(a.key).price,'80000');assert.equal(d.get(a.key).region,'서울');
});

test('restaging products with same displayed rooms but different decisions during save preserves the newer draft',async()=>{
  const {state,d,a}=setup();
  a.rules_revision='rr';a.items_checked_at='day';
  const payload={key:a.key,revision:state.revision,rules_revision:'rr',items_checked_at:'day',archive_empty_keys:[],
    decisions:[{itemKey:'111',mode:'include',target_key:a.key,room_name:'A1'},{itemKey:'112',mode:'exclude'}]};
  d.stageApproval(a,payload,state);
  let sent,done;
  const promise=d.submit(state,async(_p,args)=>{sent=args;return new Promise(resolve=>done=resolve);});
  const fresh={...payload,decisions:[{itemKey:'111',mode:'exclude'},{itemKey:'112',mode:'include',target_key:a.key,room_name:'A1'}]};
  d.stageApproval(a,fresh,state);done(ack(sent));await promise;
  assert.equal(d.has('A'),true);assert.equal(d.get('A').assigned_source,true);
  assert.equal(d.approvalFor('A').decisions[1].mode,'include');
});

test('canceling a staged assignment group retains sibling price edits from before and after staging',()=>{
  const {state,d,a,b}=setup();b.company_id=a.company_id;
  for(const e of [a,b]){e.rules_revision='rr';e.items_checked_at='day';}
  edit(d,b,{region:'속초'});
  const payload={key:a.key,revision:state.revision,rules_revision:'rr',items_checked_at:'day',archive_empty_keys:[],
    decisions:[{itemKey:'111',mode:'include',target_key:a.key,room_name:'A1'},{itemKey:'112',mode:'include',target_key:b.key,room_name:'B1'}]};
  d.stageApproval(a,payload,state);
  d.set(b,{...d.get(b.key),price:'88777'});d.remove(a.key);
  assert.equal(d.size,1);assert.equal(d.get('B').rooms,b.rooms.join('\n'));assert.equal(d.get('B').region,'속초');
  assert.equal(d.get('B').price,'88777');assert.equal(d.get('B').assigned_source,false);
});
