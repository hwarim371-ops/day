const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync('app/web/app.js','utf8');
const ctx = vm.createContext({URL,$: () => ({value:'2026-12-02'}), data:{revision:'rev',parser_version:'verified'},
  pendingReview:null,kinds:{collect:'예약현황 수집'},reviewDrafts:new Map()});
for (const [start,end] of [['function normal(', 'function badge('], ['function ledgerUnitPrice(', 'function ledgerSummaryRevenue('], ['function reviewEntries(', 'function visibleReviews('],
    ['function jobTitle(', 'function renderJobs('], ['function reviewInventory(', 'function openReviewEditor(']]) {
  vm.runInContext(app.slice(app.indexOf(start),app.indexOf(end,app.indexOf(start))),ctx);
}
const observed = {key:'matched', rooms:['A1','A2'], result:{date:'2026-12-02',status:'예약마감 관측 · 실제 매진 미확인',
  pricing_verified:false,counting_eligible:false}, room_match:{date:'2026-12-02',status:'matched',matched:2,expected:2}};
assert.equal(ctx.selectedRoomMatch(observed).status,'matched');
assert.equal(ctx.normal(observed),false);
assert.match(ctx.roomMatchText(observed),/목록 일치 2\/2/);
assert.match(ctx.roomMatchText({...observed,room_match:{...observed.room_match,status:'quantity'}}),/상품 매칭 2\/2.*실물 수량/);
assert.match(ctx.roomMatchText({...observed,room_match:null}),/미확인/);
for(const change of [{changed:true},{review_recollection_pending:true},{result:{...observed.result,stale:true}},
  {result:{...observed.result,superseded:true}},{room_match:{...observed.room_match,date:'2026-12-01'}}]) {
  assert.equal(ctx.selectedRoomMatch({...observed,...change}),null);
}
{
  const identity='product:/booking/3/bizes/9000/items/1';
  const link='https://m.booking.naver.com/booking/3/bizes/9000/items/1?startDate=2026-12-02&endDate=2026-12-03';
  const legacy=()=>({rooms:['A 1'],result:{date:'2026-12-02',checked_at:'2026-12-02T22:01:00',inventory_verified:true,
    diagnosis:{bindings:{a1:identity}},room_checks:[{room:'A 1',matched:true,source_url:link}]}});
  const run=e=>{ctx.hydrateSavedRoomMatches([e]);return e.room_match;};
  assert.equal(run(legacy()).status,'matched');
  for(const url of [link.replace('m.booking.naver.com','wrong.example'),link.replace('items/1','items/10'),link.replace('12-03','12-04'),
    link+'&startDate=2026-12-01',link.replace('items/1','items/1/../1'),link.replace('https:','http:')]) {
    const e=legacy();e.result.room_checks[0].source_url=url;assert.equal(run(e).status,'unverified');
  }
  const catalog=legacy();delete catalog.result.diagnosis;
  catalog.item_groups={room:[{title:'A 1',itemKey:identity}]};catalog.items_checked_at=catalog.result.checked_at;
  assert.equal(run(catalog).status,'matched');
  delete catalog.room_match;catalog.items_checked_at='2026-11-01T22:00:00';
  assert.equal(run(catalog).status,'unverified');
  delete catalog.room_match;catalog.item_groups.room[0].itemUrl=link;
  assert.equal(run(catalog).status,'matched');
  const a=legacy(),b=legacy();ctx.hydrateSavedRoomMatches([a,b]);assert.equal(a.room_match.matched,0);
  const fresh={...legacy(),room_match:{status:'partial',matched:1,expected:2}};
  const mixed=legacy();ctx.hydrateSavedRoomMatches([mixed,fresh]);assert.equal(mixed.room_match.matched,0);
  assert.equal(fresh.room_match.status,'partial');
  const type=legacy();type.result.occupancy_scope='room_type';assert.equal(run(type).status,'quantity');
  const stale=legacy();stale.result.stale=true;assert.equal(run(stale).status,'unverified');
  const saved=legacy();saved.review_recollection_pending=true;saved.review_recollection_attempted=true;saved.result.stale=true;
  assert.equal(run(saved).status,'matched');assert.equal(ctx.selectedRoomMatch(saved).status,'matched');
  const old=legacy();old.rooms.push('연박특가 A');old.result.duplicate_rate_plans={'연박특가 A':'A 1'};
  old.result.physical_room_count=1;assert.equal(run(old).status,'partial');assert.equal(old.room_match.expected,2);
}
const completed = {state:'issues',kind:'collect',scheduled_date:'2026-12-02',retry_count:1,
  change_review:{pending:7,auto_handled:3,needs_action:2,collection_failed:2,new:1}};
assert.equal(ctx.jobTitle(completed),'22시 예약 수집 · 시작 재시도');
assert.match(ctx.changeReviewText({...completed,change_review_requested:false,change_review:null}),/등록 사이트의 당일 예약 상태 수집/);
assert.equal(ctx.jobTitle({kind:'collect'}),'예약현황 수집');
const publishedAi = {...completed, ai_review: {total:3, processed:2, normal:1, needs_review:1,
  unprocessed:1, changed_entries:2, verified_after_fix:1}};
assert.match(ctx.changeReviewText(publishedAi), /원장 수정 2개 · 수정 후 검증 완료 1개 · 확인 필요 1개 · 미처리 1개/);
assert.doesNotMatch(ctx.changeReviewText({...publishedAi,state:"failed"}), /원장 수정/);
const summary = ctx.changeReviewText(completed);
for (const text of ['시작 시 점검 대상 7개','자동 처리 3개','사용자 확인 2개','수집 실패·미완료 2개','새로 발견 1개']) assert.ok(summary.includes(text));
assert.equal(ctx.changeReviewText({...completed,state:'running'}),'수집 중 · 변경 점검 결과 저장 전');
assert.equal(ctx.changeReviewText({...completed,change_review:null}),'저장된 변경 점검 집계 없음');
assert.equal(ctx.changeReviewText({...completed,change_review:{...completed.change_review,pending:8}}),'저장된 변경 점검 집계 없음');
assert.equal(ctx.changeReviewText({kind:'scan',state:'completed'}),'');
assert.equal(ctx.changeReviewText({state:'failed',unpublished_review:{pending:5,collection_failed:1}}),
  '점검 결과 미저장 · 시작 시 점검 대상 5개 분류 · 수집 실패·미완료 1개');
const closed = {result:{status:'휴장 확인',occupancy_evidence:'closed',date:'2026-12-02',missing:1}};
assert.equal(ctx.needsAttention(closed),false); assert.equal(ctx.status(closed)[0],'휴장 확인');
assert.equal(ctx.needsAttention({...closed,result:{...closed.result,stale:true}}),true);
assert.equal(ctx.needsAttention({...closed,proposal:{changed:true}}),true);
assert.equal(ctx.needsAttention({...closed,result:{...closed.result,occupancy_evidence:'unknown'}}),true);
const outdated = {result:{status:'정상',date:'2026-12-01',stale:true,parser_stale_only:true}};
assert.equal(ctx.status(outdated)[0],'판독 기준 갱신 · 재수집 예정');
assert.equal(ctx.needsAttention(outdated),true);
assert.equal(ctx.needsAttention({result:{status:'정상',stale:true}}),true);
assert.equal(ctx.needsAttention({...outdated,proposal:{changed:true}}),true);
assert.equal(ctx.needsAttention({...outdated,result:{...outdated.result,status:'오류: timeout'}}),true);
assert.equal(ctx.normal(outdated),false);
ctx.data.entries=[...Array.from({length:53},(_,i)=>({...outdated,key:String(i)})),
  ...Array.from({length:7},(_,i)=>({key:'review-'+i,changed:true}))];
assert.equal(ctx.reviewEntries().length,60);
const weak = {result:{status:'예약마감 관측 · 실제 매진 미확인',occupancy_evidence:'unknown',
  raw_observation:{closed:3,total:3},missing:0,matched:3,date:'2026-12-02'}};
assert.equal(ctx.needsAttention(weak),true); assert.equal(ctx.status(weak)[0], weak.result.status);
for (const changed of [{...weak,changed:true}, {...weak,proposal:{changed:true}},
    {...weak,result:{...weak.result,stale:true}}, {...weak,result:{...weak.result,missing:1}},
    {...weak,result:{...weak.result,raw_observation:null}}]) assert.equal(ctx.needsAttention(changed),true);
const proposal = {changed:true,safe:true,proposed:['A'],revision:'rev',parser_version:'verified'};
assert.equal(ctx.proposalReady({proposal}),false);
assert.equal(ctx.proposalReady({proposal:{...proposal,verified_change:true}}),true);
assert.equal(ctx.proposalReady({proposal:{...proposal,verified_change:true,error:'오류'}}),false);
console.log('PASS published review counts, scheduled recovery label, unknown results, confirmed closures and guarded candidate approval');

const item = (key, extra) => ({key,major:'캠핑장',sheet_title:key,company_id:'1',rooms:['A'],...extra,...(extra?.result ? {result:{counting_eligible:true,pricing_verified:true,...extra.result}} : {})});
const inventory = item('new_room',{review_kind:'inventory',proposal:{...proposal,verified_change:true},result:{status:'신규 객실 2개 확인 필요'}});
const source = item('read_again',{review_kind:'source',proposal:{...proposal,verified_change:true},result:{status:'조회 날짜 미확인'}});
assert.equal(ctx.proposalReady(inventory),true);
assert.equal(ctx.proposalReady(source),false);
assert.equal(ctx.reviewKind({...inventory,archived:true}),null);
assert.equal(ctx.needsAttention({...inventory,review_kind:null}),false);
assert.equal(ctx.reviewKind(item('manual',{room_authority:'manual',proposal:{changed:true,removed:['A'],added:['X']}})),'source');
assert.equal(ctx.reviewKind(item('missing',{proposal:{changed:true,removed:['A']},result:{status:'일부 매칭 실패',missing:1}})),'source');
assert.equal(ctx.reviewKind(item('pending',{proposal:{changed:false,collection_review:true,manual_missing:['A']}})),'source');
assert.equal(ctx.reviewKind(item('candidate',{proposal:{changed:true,added:['A']}})),'inventory');
assert.equal(ctx.reviewKind(item('nonroom',{proposal:{changed:true,added:['쿠폰']},item_groups:{excluded:[{title:'쿠폰'}]}})),'source');
assert.equal(ctx.reviewKind(item('unknown_shop',{proposal:{changed:true,review:[{title:'unknown'}]},result:{status:'객실명 매칭 실패',matched:0}})),'source');
assert.equal(ctx.reviewKind(item('duplicate',{result:{status:'객실 배정 중복'}})),'inventory');
const typeOnly = item('type',{result:{status:'실별 수량 미확인',occupancy_evidence:'unknown',occupancy_scope:'room_type',inventory_verified:true,missing:0}});
assert.equal(ctx.needsAttention(typeOnly),true);
assert.equal(ctx.needsAttention({...typeOnly,result:{...typeOnly.result,missing:1}}),true);
assert.equal(ctx.status(typeOnly)[0],'객실 유형 기준 · 실별 예약 미확인');

(async ()=>{
  const nodes=new Map(), calls=[];
  const node = key => {
    if (!nodes.has(key)) nodes.set(key,{value:'',checked:false,focus(){},classList:{toggle(){}}});
    return nodes.get(key);
  };
  Object.assign(ctx,{$:node, $$:()=>[], reviewItems:()=>[], reviewComparison:()=>'', reviewSelected:new Set(),
    esc:String,money:value=>String(value),icon:()=>'',URLSearchParams,
    empty:message=>message, proposalSignature:'', reviewFilter:'all',guarded:fn=>fn,
    start:async (...args)=>calls.push(JSON.parse(JSON.stringify(args)))});
  ctx.data.entries=[inventory,source,{...inventory,key:'cleared',review_kind:null}];
  vm.runInContext(app.slice(app.indexOf('function reviewStage('),app.indexOf('function reviewEntries(')),ctx);
  node('#checkin').value='2026-12-02';
  vm.runInContext(app.slice(app.indexOf('function visibleReviews('),app.indexOf('async function applyChanges(')),ctx);
  vm.runInContext(app.slice(app.indexOf('async function applyChanges('),app.indexOf('function renderDiscoveries(')),ctx);
  const priced = {...observed,key:'price',review_kind:'source',review_reason_type:'pricing'};
  const missing = {key:'missing',rooms:['X'],review_kind:'source',review_reason_type:'source'};
  ctx.data.entries=[priced,{...observed,key:'sold',review_kind:'source',review_reason_type:'availability'},missing];
  node('#reviewMatchFilter').value='matched';
  for(const [reason, keys] of [['all',['price','sold']],['pricing',['price']],['availability',['sold']],['source',[]]]) {
    ctx.reviewFilter=reason;
    assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),keys);
  }
  node('#reviewMatchFilter').value='unverified';
  ctx.reviewFilter='all';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['missing']);
  const decision = {...inventory, key:'bundle', room_match:{...observed.room_match,status:'quantity'},
    result:{...observed.result},review_reason_type:'inventory',
    proposal:{...proposal,changed:true,review:[{title:'묶음 객실'}],revision:'rev',parser_version:'verified'},
    item_groups:{review:[{itemKey:'product:one',title:'묶음 객실'}]}};
  const staleProposal = {...decision,key:'old-proposal',proposal:{...decision.proposal,revision:'old'}};
  const unavailable = {...missing,result:{date:'2026-12-02'},room_match:{...observed.room_match,status:'unverified',matched:0}};
  ctx.data.entries=[priced,decision,staleProposal,unavailable,missing];
  const triage = ctx.reviewTriage(ctx.reviewEntries());
  assert.deepEqual([triage.matched,triage.check,triage.unknown],[1,4,1]);
  node('#reviewMatchFilter').value='check';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['bundle','old-proposal','missing','missing']);
  node('#reviewMatchFilter').value='decision';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['bundle']);
  assert.deepEqual(Array.from(triage.decisions,e=>e.key),['bundle']);
  assert.deepEqual(Array.from(ctx.roomDecisionItems({...decision,proposal:{...decision.proposal,review:[]}})),[]);
  assert.deepEqual(Array.from(ctx.roomDecisionItems({...decision,review_recollection_pending:true})),[]);
  node('#checkin').value='2026-12-03';
  assert.equal(ctx.selectedRoomMatch(priced),null);
  assert.equal(ctx.needsRoomReview(priced),false);
  assert.equal(ctx.normal(priced),false);
  assert.equal(ctx.needsRoomReview(decision),true);
  const stable={...missing,catalog_match:{status:'matched',matched:1,expected:1}};
  assert.equal(ctx.needsRoomReview(stable),false);
  assert.equal(ctx.needsRoomReview({...stable,catalog_match:{status:'registered',matched:0,expected:1,registered_only:1}}),true);
  const proof={item_key:'product:/booking/3/bizes/12/items/7',checkin:'2026-11-30',source_checked_at:'2026-11-30T22:10:00'};
  const linked={...stable,catalog_match:{...stable.catalog_match,rooms:{X:proof}}};
  assert.match(ctx.catalogRoomText(linked,'X'),/startDate=2026-11-30.*endDate=2026-12-01/);
  assert.match(ctx.catalogRoomText(linked,'다른 방'),/근거 미확인/);
  assert.doesNotMatch(ctx.catalogLink({...proof,item_key:'product://untrusted.invalid/123'},'원본'),/href/);
  const tentative={...stable,catalog_match:{status:'registered',rooms:{X:{...proof,checkin:null,source_checked_at:null}}}};
  assert.match(ctx.catalogRoomText(tentative,'X'),/등록 링크 · 원본 확인 전/);
  assert.doesNotMatch(ctx.catalogRoomText(tentative,'X'),/startDate/);
  const historicalGroup={...tentative,catalog_group_match:{groups:[{room:'X',checkin:'2026-11-30',units:[{unit:'A-01',item_key:proof.item_key}]}]}};
  assert.match(ctx.catalogRoomText(historicalGroup,'X'),/묶음 원본 2026-11-30.*A-01/);
  assert.equal(ctx.needsRoomReview(historicalGroup),true);
  node('#checkin').value='2026-12-02';
  node('#reviewMatchFilter').value='all';
  ctx.data.entries=[inventory,source,{...inventory,key:'cleared',review_kind:null}];
  for(const id of ['reviewSelectAll','applyChanges','applyAndCollect']) {
    const start=app.indexOf('$("#'+id+'").on');
    assert.notEqual(start,-1);
    const tail=app.slice(start),end=tail.search(/\n\$\(/);
    vm.runInContext(tail.slice(0,end),ctx);
  }
  const scope = node('#batchCollectScope');
  scope.value='selected';
  ctx.reviewFilter='inventory';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['new_room']);
  node('#reviewSelectAll').onchange({target:{checked:true}});
  ctx.reviewFilter='source';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['read_again']);
  ctx.updateReviewControls();
  assert.equal(node('#applyAndCollect').disabled,true);
  await node('#applyAndCollect').onclick();
  assert.equal(calls.length,0);
  node('#reviewSelectAll').onchange({target:{checked:true}});
  node('#reviewManual').checked=true;
  assert.equal(ctx.reviewCanSave(source),false);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.pop(),['collect',['read_again'],false,{change_review:true}]);
  ctx.reviewFilter='all';
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.pop(),['collect',['new_room','read_again'],false,{change_review:true}]);
  ctx.data.busy=true;
  await node('#applyAndCollect').onclick();
  assert.equal(calls.length,0);
  console.log('PASS actionable inventory vs source, old snapshots, selection scope and one review-enabled collection per click');

  ctx.data.busy=false;
  scope.value='saved';
  ctx.updateReviewControls();
  assert.equal(node('#applyAndCollect').disabled,true);
  scope.value='all';
  ctx.updateReviewControls();
  assert.equal(node('#batchCollectLabel').textContent,'일괄 재집계 (2)');
  assert.equal(node('#applyAndCollect').disabled,false);

  const saved = item('saved-only',{review_kind:null,review_recollection_pending:true});
  const inventoryAndSaved = {...inventory,review_recollection_pending:true};
  const archived = item('deleted',{archived:true,review_kind:'inventory',review_recollection_pending:true});
  const ordinaryEdit = item('ordinary-edit',{review_kind:null,changed:true,pending_collection:true});
  const draftOnly = item('normal-draft',{review_kind:null,result:{status:'정상',date:'2026-12-02'}});
  ctx.data.entries=[saved,inventoryAndSaved,source,item('old-snapshot',{changed:true}),archived,
    ordinaryEdit,draftOnly,item('wrong-type',{review_recollection_pending:'true'})];
  const keys = ['saved-only','new_room','read_again','old-snapshot'];
  assert.deepEqual(Array.from(ctx.reviewEntries(),e=>e.key),keys);
  ctx.reviewFilter='saved';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),keys.slice(0,2));
  ctx.renderChanges();
  assert.match(node('#changeList').innerHTML,/data-proposal="saved-only"/);
  assert.match(node('#changeList').innerHTML,/재집계 대기/);
  assert.doesNotMatch(node('#changeList').innerHTML,/data-proposal="deleted"/);
  node('#checkin').value='2026-12-31';
  const originUrl=new URL(ctx.reviewSourceUrl(saved));
  assert.equal(originUrl.searchParams.get('checkin'),'20261231');
  assert.equal(originUrl.searchParams.get('checkout'),'20270101');
  node('#checkin').value='';
  assert.equal(ctx.reviewSourceUrl(saved),originUrl.origin+originUrl.pathname);
  node('#checkin').value='2026-12-02';
  ctx.reviewFilter='inventory';
  assert.ok(!ctx.visibleReviews().some(e=>e.key===inventoryAndSaved.key));
  ctx.reviewFilter='source';
  ctx.reviewSelected=new Set([source.key,saved.key,archived.key]);
  scope.value='selected';
  assert.deepEqual(Array.from(ctx.reviewBatchKeys('selected')),[source.key]);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.splice(0),[['collect',[source.key],false,{change_review:true}]]);
  ctx.reviewFilter='all';
  node('#reviewSearch').value='saved-only';
  assert.deepEqual(Array.from(ctx.reviewBatchKeys('selected')),[saved.key]);
  ctx.reviewFilter='source';
  node('#reviewSearch').value='no matching result';
  assert.deepEqual(Array.from(ctx.reviewBatchKeys('selected')),[]);
  ctx.updateReviewControls();
  assert.equal(node('#applyAndCollect').disabled,true);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.splice(0),[]);
  assert.deepEqual(Array.from(ctx.reviewBatchKeys('all')),keys);
  assert.deepEqual(Array.from(ctx.reviewBatchKeys('saved')),keys.slice(0,2));
  ctx.renderChanges();
  const noMatches = node('#changeList').innerHTML;
  assert.match(noMatches,/검색|필터/);
  const allEntries = ctx.data.entries;
  ctx.data.entries = [];
  // A background refresh can clear the last review while the filter and search stay the same.
  ctx.renderChanges();
  assert.ok(node('#changeList').innerHTML);
  assert.notEqual(node('#changeList').innerHTML,noMatches);
  ctx.data.entries=allEntries;
  ctx.renderChanges();
  assert.equal(node('#changeList').innerHTML,noMatches);
  ctx.reviewSelected.clear();

  scope.value='saved';
  ctx.updateReviewControls();
  assert.equal(node('#batchCollectLabel').textContent,'일괄 재집계 (2)');
  assert.equal(node('#applyAndCollect').disabled,false);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.splice(0),[['collect',keys.slice(0,2),false,{change_review:true,review_batch:true}]]);

  scope.value='all';
  ctx.updateReviewControls();
  assert.equal(node('#batchCollectLabel').textContent,'일괄 재집계 (4)');
  assert.equal(node('#applyAndCollect').disabled,false);
  const draft = {rooms:'C1\nC2',revision:'rev'};
  ctx.reviewDrafts.set(draftOnly.key,draft);
  ctx.reviewFilter='inventory';
  node('#reviewSearch').value='';
  assert.ok(ctx.visibleReviews().some(e=>e.key===draftOnly.key));
  ctx.reviewFilter='source';
  ctx.reviewSelected.add(source.key);
  for (const [batchScope,insideKey] of [['selected',source.key],['saved',saved.key],['all',source.key]]) {
    scope.value=batchScope;
    const expectedKeys=Array.from(ctx.reviewBatchKeys());
    assert.ok(expectedKeys.includes(insideKey));
    ctx.updateReviewControls();
    assert.equal(node('#applyAndCollect').disabled,false);
    assert.match(node('#reviewBatchHint').textContent,/보관/);
    await node('#applyAndCollect').onclick();
    const options={change_review:true};
    if(batchScope==='saved') options.review_batch=true;
    if(batchScope==='all') options.review_all=true;
    assert.deepEqual(calls.splice(0),[['collect',expectedKeys,false,options]]);
    assert.equal(ctx.reviewDrafts.get(draftOnly.key),draft);
    const insideDraft={rooms:'A\nB',revision:'rev'};
    ctx.reviewDrafts.set(insideKey,insideDraft);
    ctx.updateReviewControls();
    assert.equal(node('#applyAndCollect').disabled,true);
    assert.match(node('#reviewBatchHint').textContent,/저장/);
    await assert.rejects(node('#applyAndCollect').onclick(),/저장/);
    assert.equal(calls.length,0);
    assert.equal(ctx.reviewDrafts.get(draftOnly.key),draft);
    assert.equal(ctx.reviewDrafts.get(insideKey),insideDraft);
    ctx.reviewDrafts.delete(insideKey);
  }
  ctx.reviewDrafts.clear();
  let finishRequest;
  ctx.start = (...args) => {
    calls.push(JSON.parse(JSON.stringify(args)));
    return new Promise(resolve=>{finishRequest=resolve;});
  };
  const inFlight = node('#applyAndCollect').onclick();
  assert.equal(node('#applyAndCollect').disabled,true);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.splice(0),[['collect',keys,false,{change_review:true,review_all:true}]]);
  finishRequest();
  await inFlight;
  assert.equal(node('#applyAndCollect').disabled,false);

  ctx.start = async () => {throw new Error('재수집 대기 상태가 변경됨');};
  ctx.refresh = async force => {
    assert.equal(force,true);
    ctx.data.entries[0].review_recollection_pending = false;
  };
  await assert.rejects(node('#applyAndCollect').onclick(), /재수집 대기 상태가 변경됨/);
  assert.equal(node('#batchCollectLabel').textContent,'일괄 재집계 (3)');

  let savedNotice;
  Object.assign(ctx,{pendingReview:null,view:'changes',toast:message=>{savedNotice=message;},refresh:async()=>{},
    api:async (path, body)=>{calls.push(JSON.parse(JSON.stringify([path,body])));return {keys:['read_again']};}});
  node('#reviewSearch').value='';
  node('#reviewManual').checked=false;
  ctx.reviewSelected.add('read_again');
  ctx.reviewDrafts.set('read_again',{rooms:'A\nB1\nB2',revision:'rev'});
  await node('#applyChanges').onclick();
  assert.deepEqual(calls.splice(0),[['/api/apply',{revision:'rev',edits:[{
    ...source,rooms:['A','B1','B2'],price:'',price_mode:'auto',unit_prices:{},room_authority:'manual',from_proposal:false,
  }],force_manual:false,review_edit:true,collect_after:false}]]);
  assert.equal(ctx.reviewDrafts.has('read_again'),false);
  assert.equal(scope.value,'saved');
  assert.match(savedNotice,/재집계 대상 1개 분류/);
  console.log('PASS saved queue visibility, filtered selection, empty states, draft guard, manual save and single batch dispatch');

  const dbRooms = Array.from({length:34},(_,i)=>'객실 '+(i+1));
  const offered = dbRooms.slice(0,18).concat('미등록 데크');
  const partial = {...source,rooms:dbRooms,result:{matched:18,missing:16,checked_at:'2026-12-03 07:00:00'},
    items_checked_at:'2026-12-03 07:00:00',
    item_groups:{room:offered.map(title=>({title,decision:'room'})),excluded:[],review:[]}};
  ctx.data.entries=[partial];
  vm.runInContext(app.slice(app.indexOf('function openReviewEditor('),app.indexOf('function editModal(')),ctx);
  vm.runInContext(app.slice(app.indexOf('function diffNotes('),app.indexOf('function reviewStage(')),ctx);
  let dialog;
  ctx.openDialog=(title,body,actions)=>{
    dialog={title,body,actions};
    node('#reviewRoomNames').value=body.match(/<textarea[^>]*id="reviewRoomNames"[^>]*>([^<]*)<\/textarea>/)?.[1] ?? '';
    node('#reviewBasePrice').value=body.match(/id="reviewBasePrice"[^>]*value="([^"]*)"/)?.[1] ?? '';
    node('#reviewRemovalConfirmed').checked=false;
  };
  const partialDecisions=partial.item_groups.room.map(row=>({...row,mode:'include'}));
  ctx.reviewSelected.add(partial.key);
  for (const open of [()=>ctx.openItemRules(partial.key),
    ()=>ctx.openReviewApproval(partial,partialDecisions,'rev','rules-rev')]) {
    open();
    assert.deepEqual(node('#reviewRoomNames').value.split('\n'),dbRooms);
    assert.ok(!node('#reviewRoomNames').value.includes('미등록 데크'));
    assert.equal(ctx.reviewSelected.has(partial.key),true);
    assert.equal(ctx.reviewDrafts.size,0);
    assert.equal(calls.length,0);
  }
  for(const selectedBefore of [false,true]) {
    if(selectedBefore) ctx.reviewSelected.add(partial.key);
    else ctx.reviewSelected.delete(partial.key);
    ctx.openReviewEditor(partial);
    node('#reviewRoomNames').value=offered.join('\n');
    node('#reviewRoomNames').oninput();
    assert.equal(ctx.reviewSelected.has(partial.key),true);
    node('#reviewRoomNames').value=dbRooms.join('\n');
    node('#reviewRoomNames').oninput();
    assert.equal(ctx.reviewDrafts.has(partial.key),false);
    assert.equal(ctx.reviewSelected.has(partial.key),selectedBefore);
  }
  ctx.reviewDrafts.set(partial.key,{rooms:offered.join('\n'),revision:'rev'});
  ctx.openReviewEditor(partial);
  assert.equal(node('#reviewRoomNames').value,offered.join('\n'));
  node('#reviewRoomNames').value=dbRooms.join('\n');
  node('#reviewRoomNames').oninput();
  assert.equal(ctx.reviewDrafts.has(partial.key),false);
  node('#reviewRoomNames').value=offered.join('\n');
  node('#reviewRoomNames').oninput();
  const saveDialog=dialog.actions.find(([label])=>label.includes('저장'))[1];
  await assert.rejects(saveDialog(),/객실.*확인/);
  assert.equal(calls.length,0);
  ctx.icons=()=>{};
  node('#dialog').close=()=>{};
  await dialog.actions.find(([label])=>label==='닫기')[1]();
  const closedDialog=dialog;
  await node('#applyChanges').onclick();
  assert.notEqual(dialog,closedDialog);
  assert.equal(calls.length,0);
  const confirmSave=dialog.actions.find(([label])=>label.includes('저장'))[1];
  await assert.rejects(confirmSave(),/객실.*확인/);
  node('#reviewRemovalConfirmed').checked=true;
  await confirmSave();
  assert.deepEqual(calls.splice(0),[['/api/apply',{revision:'rev',review_edit:true,
    edits:[{...partial,rooms:offered,price:'',price_mode:'auto',unit_prices:{},room_authority:'manual',from_proposal:false}],collect_after:false}]]);
  assert.equal(ctx.reviewDrafts.size,0);
  console.log('PASS partial source catalogs open the full DB, and saving a closed draft still requires explicit removal confirmation');

  const rangedRooms = ['A 사이트 (A1-A6)','B 사이트 (B1-B2)','C 사이트 (C1-C4)','D 사이트 (D1-D7)','E 사이트 (E1-E2)'];
  const grouped = {...source,rooms:rangedRooms,price:'100000',price_policy:{mode:'auto_max'},unit_prices:{},
    review_recollection_pending:true,review_recollection_attempted:true,result:{status:'예약 원본 확인 실패',date:'2026-12-02'},
    room_inventory:rangedRooms.map((room,i)=>({room,count:[6,2,4,7,2][i],units:Array.from({length:[6,2,4,7,2][i]},(_,n)=>'ABCDE'[i]+(n+1))}))};
  ctx.data.entries=[grouped];
  assert.equal(ctx.reviewInventory(grouped).count,21);
  assert.match(ctx.reviewAction(grouped).title,/재집계 확인 실패/);
  assert.match(ctx.reviewAction(grouped).action,/예약 원본 확인 실패/);
  ctx.openReviewEditor(grouped);
  assert.equal(node('#reviewBasePrice').value,'');
  assert.match(node('#reviewInventoryHint').innerHTML,/21개 후보/);
  node('#expandReviewRooms').onclick();
  assert.equal(node('#reviewRoomNames').value.split('\n').length,21);
  assert.equal(node('#reviewRemovalConfirmed').checked,false);
  assert.equal(calls.length,0);
  node('#reviewBasePrice').value='50000';
  node('#reviewBasePrice').oninput();
  node('#reviewRoomPrices').oninput({target:{dataset:{reviewRoom:'A1'},value:'65,000'}});
  assert.equal(ctx.reviewDrafts.get(grouped.key).unit_prices.A1,'65,000');
  node('#reviewRemovalConfirmed').checked=true;
  const saveGrouped=dialog.actions.find(([label])=>label==='DB 수정 저장')[1];
  ctx.api=async()=>{throw new Error('저장 실패');};
  await assert.rejects(saveGrouped(),/저장 실패/);
  assert.equal(ctx.reviewDrafts.get(grouped.key).rooms.split('\n').length,21);
  assert.equal(ctx.reviewDrafts.get(grouped.key).unit_prices.A1,'65,000');
  ctx.api=async(path,body)=>{calls.push(JSON.parse(JSON.stringify([path,body])));return {keys:[grouped.key]};};
  await saveGrouped();
  const savedEdit=calls.pop()[1];
  assert.equal(savedEdit.collect_after,false);
  assert.equal(savedEdit.review_edit,true);
  assert.equal(savedEdit.edits[0].rooms.length,21);
  assert.equal(savedEdit.edits[0].price_mode,'manual');
  assert.equal(savedEdit.edits[0].price,'50000');
  assert.deepEqual(savedEdit.edits[0].unit_prices,{A1:65000});
  assert.equal(ctx.reviewDrafts.size,0);
  assert.throws(()=>ctx.reviewEdit(grouped,{rooms:'A1',price:'',unit_prices:{A1:'-5'}}),/원 단위/);
  const automatic=ctx.reviewEdit(grouped,{rooms:'A1',price:'',unit_prices:{}});
  assert.equal(automatic.price_mode,'auto');
  assert.equal(automatic.price,'');
  console.log('PASS grouped inventory expands only on request, price edits persist on failure, save never recollects, and auto prices are not silently confirmed');
  assert.equal(ctx.reviewDefaultPrice({...grouped,price:'5만원',price_amount:50000,price_policy:{mode:'manual'}}),'50000');
  for(const invalid of ['0','100000001','-1']) assert.throws(()=>ctx.reviewPriceInput(invalid),/원 단위/);
  assert.equal(ctx.reviewPriceInput('100000000'),100000000);
  const originalData=ctx.data;
  ctx.data=null;
  assert.doesNotThrow(()=>ctx.renderChanges());
  assert.doesNotThrow(()=>ctx.updateReviewControls());
  assert.equal(ctx.reviewEntries().length,0);
  vm.runInContext(app.slice(app.indexOf('function renderSummary('),app.indexOf('const historyDay =')),ctx);
  assert.doesNotThrow(()=>ctx.renderSummary());
  vm.runInContext(app.slice(app.indexOf('function setInitialLoading('),app.indexOf('function showView(')),ctx);
  const enabled={disabled:false},disabled={disabled:true};
  ctx.$$=()=>[enabled,disabled];
  ctx.initialControls=null;
  node('main').setAttribute=()=>{};
  ctx.setInitialLoading(true);
  assert.equal(enabled.disabled,true);assert.equal(disabled.disabled,true);
  ctx.setInitialLoading(true);
  ctx.setInitialLoading(false);
  assert.equal(enabled.disabled,false);assert.equal(disabled.disabled,true);
  ctx.data=originalData;
  ctx.$$=()=>[];
  console.log('PASS first-load navigation and direct filter renders stay safe, action states restore, legacy prices normalize, and input bounds match the server');


})().catch(error=>{console.error(error);process.exitCode=1;});
