const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

const src = readFileSync(join(__dirname, '../cloud/apps_script/Code.gs'), 'utf8');
const day = '2026-12-06', next = '2026-12-07', stamp = day + 'T12:05:00';
function collect() {
  return {id:'worker-1', kind:'collect', state:'issues', date:day, started_at:day+'T12:00:00',
    finished_at:day+'T12:10:00', total:1, completed:1, result_saved:true};
}
function fixture() {
  const job = collect();
  const card = (n,title,availability,amount) => {
    const path = '/booking/3/bizes/11/items/' + n;
    return {title, itemKey:'product:'+path, itemUrl:'https://m.booking.naver.com'+path+'?startDate='+day+'&endDate='+next,
      schemaVersion:3, unitEvidence:true, overnightEvidence:true, text:title+'\n캠핑사이트, 기준 2인\n'+(amount ? amount+'원' : ''),
      availabilityEvidence:availability==='available', availabilityState:availability,
      saleConfirmed:availability==='closed', statusLabels:availability==='closed'?['예약마감']:[], priceAmount:amount};
  };
  const cards = [card(1,'사이트 1','closed',null),card(2,'사이트 2','available',70000),
    card(3,'A [평일 구역 통대관]','available',170000),card(4,'사이트 4','available',60000)];
  const checks = cards.slice(0,2).map((c,i) => ({room:c.title, matched:true, identity_item_key:c.itemKey, source_url:c.itemUrl,
    availability_state:c.availabilityState, sale_confirmed:c.saleConfirmed, source_status_labels:c.statusLabels, price_amount:i?70000:50000,
    price_source:i?'selected_date':'manual', observed_price_amount:c.priceAmount, observed_price_issue:i?null:'closed_hidden',
    observed_price_origin:i?'listing':null, reserved:c.saleConfirmed}));
  const raw = {fingerprint:'db-fingerprint', checked_at:stamp, rules_revision:'rules', room_checks:checks, date:day,
    group_offer_reviews:{[cards[2].title]:'구역 전체 대관'}, status:'구역 상품 확인 필요'};
  const entry = {key:'category',company_id:'11',rooms:cards.slice(0,3).map(c=>c.title),items_checked_at:stamp, rules_revision:'rules',
    room_authority:'auto', proposal:{checked_at:stamp,added:[cards[3].title],manual:false,verified_change:true},
    catalog_match:{rooms:Object.fromEntries(checks.map(c=>[c.room,{item_key:c.identity_item_key,source_checked_at:stamp,checkin:day}]))},
    item_groups:{room:cards.map(c=>({title:c.title, itemKey:c.itemKey, mode:'include'}))}, result:structuredClone(raw)};
  const workspace = {jobs:[structuredClone(job)], results:{category:raw}, room_bindings:{category:Object.fromEntries(cards.map(c=>[c.title.replace(/\s/g,'').toLowerCase(),c.itemKey]))},
    catalogs:{'11':{checked_at:stamp,snapshot:{listingStable:true,strictRoomCards:true,checkin_date:day,occupancy_evidence:'verified',roomCards:cards}}}};
  return {state:{job, jobs:[structuredClone(job)],entries:[entry]},entry,raw,cards,checks,workspace,outcome:structuredClone(job)};
}
function project(f) {
  const context = vm.createContext({});
  vm.runInContext(src,context);
  let reads=0;
  context.json_ = id => { assert.equal(id,'immutable workspace'); reads++; return f.workspace; };
  context.restoreLegacyBookingLabels_(f.state,'immutable workspace',f.outcome);
  assert.ok(reads <= 1);
  return f.entry.result.selected_day_sales;
}
test('restores verified individual products, manual price and newly discovered pitch; the group has only a product receipt', () => {
  const f=fixture(), before=JSON.stringify(f.workspace), result=project(f);
  assert.deepEqual([result.reserved,result.total,result.added,result.revenue],[1,3,1,50000]);
  assert.equal(result.rooms.find(r=>!r.registered).price_amount,null);
  assert.deepEqual([f.entry.result.group_offer_checks[0].availability_state,f.entry.result.group_offer_checks[0].observed_price_amount],['available',170000]);
  assert.equal(JSON.stringify(f.workspace),before);
  const partial=fixture(); Object.assign(partial.checks[0],{price_amount:null,price_source:null});
  assert.equal(project(partial).revenue,null);
});
test('uses exact date, identity, owner assignment and explicit physical sellable states', () => {
  for (const change of [
    f=>{f.cards[0].statusLabels=['예약접수마감'];},
    f=>{f.cards[0].text+='\n기상 악화로 임시 휴장';},
    f=>{f.cards[0].statusLabels=['예약마감','우천 휴장'];},
    f=>{f.cards[0].statusLabels=[];},
    f=>{f.cards[0].availabilityEvidence=true;},
    f=>{f.cards[0].itemUrl+='&startDate='+day;},
    f=>{f.checks[0].identity_item_key=f.cards[1].itemKey;},
    f=>{f.cards[0].text+='\n현장 배정';},
    f=>{f.entry.item_groups.room[0].target_key='some-other-section';},
    f=>{f.cards.push({...f.cards[0]});},
    f=>{f.cards[0].stayEvidence=true;},
    f=>{f.cards[0].ratePlanEvidence=true;},
    f=>{f.cards[0].text+='\n최소 2박';},
    f=>{f.cards[0].itemUrl=f.cards[0].itemUrl.replace('/bizes/11/','/bizes/12/');}
  ]) {
    const f=fixture();change(f);
    assert.ok(!(project(f)?.rooms || []).some(r=>r.room==='사이트 1'));
  }
  const f=fixture();
  f.cards[3].itemKey=f.cards[3].itemKey.replace('/bizes/11/','/bizes/12/');
  f.cards[3].itemUrl=f.cards[3].itemUrl.replace('/bizes/11/','/bizes/12/');
  f.entry.item_groups.room[3].itemKey=f.cards[3].itemKey;
  assert.equal(project(f).added,0);
});
test('retains an unchanged receipt through partial collection, next date, catalog and edit, but not a stale owner edit or mismatched head', () => {
  for (const change of [
    f=>{const later={...collect(),id:'worker-2',started_at:day+'T13:00:00',finished_at:day+'T13:05:00'};f.state.job=later;f.outcome={...later};},
    f=>{const later={...collect(),id:'worker-3',date:next,started_at:next+'T12:00:00',finished_at:next+'T12:10:00'};f.state.job=later;f.outcome={...later};},
    f=>{const catalog={...collect(),kind:'catalog',date:null,id:'catalog'};delete catalog.result_saved;f.state.job=catalog;f.outcome={...catalog};},
    f=>{f.state.job={state:'idle'};f.outcome={state:'completed',completed:1,total:1};}
  ]) {
    const f=fixture();change(f);assert.equal(project(f).reserved,1);
  }
  for (const change of [
    f=>{f.entry.result.fingerprint='old';}, f=>{f.entry.pending_collection=true;},
    f=>{f.entry.rules_revision='new';}, f=>{f.outcome.state='stopped';},
    f=>{f.outcome.id='other-worker';}, f=>{f.entry.held=true;},f=>{f.entry.result.superseded=true;},
    f=>{f.workspace.catalogs['11'].snapshot.occupancy_evidence='unknown';},
    f=>{f.entry.result.parser_stale_only=true;}
  ]) {
    const f=fixture();change(f);assert.equal(project(f),null);
  }
  const reviewed=fixture();
  Object.assign(reviewed.entry,{changed:true,review_identity_attempted:true,review_recollection_attempted:true,review_recollection_pending:true});
  reviewed.entry.result.review_recollection_token=reviewed.raw.review_recollection_token='save-7';
  assert.equal(project(reviewed).reserved,1);
});
test('an earlier split category uses its own room/date receipts and cannot borrow a later sibling price or status', () => {
  const f=fixture(), later=day+'T12:05:30';
  f.entry.rooms=f.entry.rooms.slice(0,2);f.entry.items_checked_at=f.workspace.catalogs['11'].checked_at=later;
  f.state.entries.push({key:'second',company_id:'11',rooms:['사이트 7'],result:{date:day,checked_at:later}});
  Object.assign(f.raw,{inventory_verified:true,reservation_fact:{reserved:1,total:2,revenue:50000}});
  Object.assign(f.cards[0],{availabilityState:'available',saleConfirmed:false,statusLabels:[],priceAmount:123456});
  const result=project(f);
  assert.deepEqual([result.reserved,result.total,result.added,result.revenue],[1,2,0,50000]);
  const wrong=fixture();
  wrong.entry.items_checked_at=wrong.workspace.catalogs['11'].checked_at=later;
  assert.equal(project(wrong),null);
});

test('grouped sale evidence is separate from physical counts, uses the exact dated owner and ledger rate', () => {
  const f = fixture(), name = '108,109 패밀리 글램핑', card = f.cards[0], raw = f.raw;
  card.title = name;
  card.text = name + '\n글램핑, 기준 4인\n최소 1박';
  const check = {...f.checks[0], room:name};
  raw.room_checks = [check];
  raw.selected_day_sales = {total:0, reserved:0, available:0, registered:0, revenue:0};
  Object.assign(f.entry,{rooms:[name],rules_revision:raw.rules_revision,result:structuredClone(raw)});
  f.workspace.room_bindings.category = {[name.replace(/\s/g,'')]:card.itemKey};
  const listing = 'https://m.booking.naver.com/booking/3/bizes/11/items?startDate=' + day + '&endDate=' + next + '&guests=2';
  const source = {company_id:f.entry.company_id, date:day, merchant_path:'/booking/3/bizes/11',url:listing};
  const snap = {...f.workspace.catalogs['11'].snapshot,selectedSaleSource:source,roomCards:[card]};
  f.workspace.dated_sources = {[f.entry.company_id]:{checked_at:stamp,snapshot:snap}};
  project(f);
  const [product] = f.entry.result.grouped_sale_products;
  assert.deepEqual([product.room,product.availability_state,product.price_amount,product.product_count,product.counted,product.physical_count],
    [name,'closed',50000,1,false,null]);
  assert.deepEqual(f.entry.result.selected_day_sales,raw.selected_day_sales);
  delete f.entry.result.grouped_sale_products;
  snap.selectedSaleSource = {...source, company_id:'1234'};
  project(f);
  assert.equal(f.entry.result.grouped_sale_products,undefined);
});
