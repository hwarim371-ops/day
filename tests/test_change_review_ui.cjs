const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync('app/web/app.js','utf8');
const ctx = vm.createContext({$: () => ({value:'2026-12-02'}), data:{revision:'rev',parser_version:'verified'},
  kinds:{collect:'예약현황 수집'},reviewDrafts:new Map()});
for (const [start,end] of [['function normal(', 'function badge('], ['function reviewEntries(', 'function visibleReviews('],
    ['function jobTitle(', 'function renderJobs(']]) {
  vm.runInContext(app.slice(app.indexOf(start),app.indexOf(end,app.indexOf(start))),ctx);
}
const completed = {state:'issues',kind:'collect',scheduled_date:'2026-12-02',retry_count:1,
  change_review:{pending:7,auto_handled:3,needs_action:2,collection_failed:2,new:1}};
assert.equal(ctx.jobTitle(completed),'22시 예약 수집 · 시작 재시도');
assert.equal(ctx.jobTitle({kind:'collect'}),'예약현황 수집');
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
assert.equal(ctx.needsAttention(outdated),false);
assert.equal(ctx.needsAttention({result:{status:'정상',stale:true}}),true);
assert.equal(ctx.needsAttention({...outdated,proposal:{changed:true}}),true);
assert.equal(ctx.needsAttention({...outdated,result:{...outdated.result,status:'오류: timeout'}}),true);
assert.equal(ctx.normal(outdated),false);
ctx.data.entries=[...Array.from({length:53},(_,i)=>({...outdated,key:String(i)})),
  ...Array.from({length:7},(_,i)=>({key:'review-'+i,changed:true}))];
assert.equal(ctx.reviewEntries().length,7);
const weak = {result:{status:'예약마감 관측 · 실제 매진 미확인',occupancy_evidence:'unknown',
  raw_observation:{closed:3,total:3},missing:0,matched:3,date:'2026-12-02'}};
assert.equal(ctx.needsAttention(weak),false); assert.equal(ctx.status(weak)[0], weak.result.status);
for (const changed of [{...weak,changed:true}, {...weak,proposal:{changed:true}},
    {...weak,result:{...weak.result,stale:true}}, {...weak,result:{...weak.result,missing:1}},
    {...weak,result:{...weak.result,raw_observation:null}}]) assert.equal(ctx.needsAttention(changed),true);
const proposal = {changed:true,safe:true,proposed:['A'],revision:'rev',parser_version:'verified'};
assert.equal(ctx.proposalReady({proposal}),false);
assert.equal(ctx.proposalReady({proposal:{...proposal,verified_change:true}}),true);
assert.equal(ctx.proposalReady({proposal:{...proposal,verified_change:true,error:'오류'}}),false);
console.log('PASS published review counts, scheduled recovery label, unknown results, confirmed closures and guarded candidate approval');

const item = (key, extra) => ({key,major:'캠핑장',sheet_title:key,company_id:'1',rooms:['A'],...extra});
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
assert.equal(ctx.needsAttention(typeOnly),false);
assert.equal(ctx.needsAttention({...typeOnly,result:{...typeOnly.result,missing:1}}),true);
assert.equal(ctx.status(typeOnly)[0],'객실 유형 기준 · 실별 예약 미확인');

const pendingStart = app.indexOf('function pendingReviewKeys(');
const pendingEnd = app.indexOf('\nfunction ',pendingStart+1);
assert.ok(pendingStart >= 0 && pendingEnd > pendingStart);
vm.runInContext(app.slice(pendingStart,pendingEnd),ctx);

(async ()=>{
  const nodes=new Map(), calls=[];
  const node = key => {if (!nodes.has(key)) nodes.set(key,{value:'',checked:false,focus(){}});return nodes.get(key);};
  Object.assign(ctx,{$:node, $$:()=>[], reviewItems:()=>[], reviewSelected:new Set(),
    reviewFilter:'all',guarded:fn=>fn,start:async (...args)=>calls.push(JSON.parse(JSON.stringify(args)))});
  ctx.data.entries=[inventory,source,{...inventory,key:'cleared',review_kind:null}];
  vm.runInContext(app.slice(app.indexOf('function visibleReviews('),app.indexOf('async function applyChanges(')),ctx);
  vm.runInContext(app.slice(app.indexOf('async function applyChanges('),app.indexOf('function renderDiscoveries(')),ctx);
  for(const id of ['recollectVisible','reviewCollect','reviewSelectAll','applyChanges','applyAndCollect']) {
    const start=app.indexOf('$("#'+id+'").on');
    assert.notEqual(start,-1);
    const tail=app.slice(start),end=tail.search(/\n\$\(/);
    vm.runInContext(tail.slice(0,end),ctx);
  }
  ctx.reviewFilter='inventory';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['new_room']);
  node('#reviewSelectAll').onchange({target:{checked:true}});
  ctx.reviewFilter='source';
  assert.deepEqual(Array.from(ctx.visibleReviews(),e=>e.key),['read_again']);
  ctx.updateReviewControls();
  assert.equal(node('#reviewCollect').disabled,true);
  await node('#reviewCollect').onclick();
  assert.equal(calls.length,0);
  node('#reviewSelectAll').onchange({target:{checked:true}});
  node('#reviewManual').checked=true;
  assert.equal(ctx.reviewCanSave(source),false);
  await node('#reviewCollect').onclick();
  assert.deepEqual(calls.pop(),['collect',['read_again'],false,{change_review:true}]);
  await node('#recollectVisible').onclick();
  assert.deepEqual(calls.pop(),['collect',['read_again'],false,{change_review:true}]);
  ctx.reviewFilter='all';
  await node('#reviewCollect').onclick();
  assert.deepEqual(calls.pop(),['collect',['new_room','read_again'],false,{change_review:true}]);
  ctx.data.busy=true;
  await node('#recollectVisible').onclick();
  assert.equal(calls.length,0);
  console.log('PASS actionable inventory vs source, old snapshots, selection scope and one review-enabled collection per click');

  ctx.data.busy=false;
  ctx.data.entries=[{...inventory, review_recollection_pending:true},{...source, review_recollection_pending:true},
    item('ordinary-edit',{changed:true,pending_collection:true}), item('deleted',{archived:true,review_recollection_pending:true}),
    item('old-snapshot',{changed:true}), item('wrong-type',{review_recollection_pending:'true'})];
  ctx.reviewFilter='source';
  node('#reviewSearch').value='no matching result';
  ctx.reviewSelected.clear();
  assert.deepEqual(Array.from(ctx.pendingReviewKeys()),['new_room','read_again']);
  assert.equal(ctx.visibleReviews().length,0);

  ctx.updateReviewControls();
  assert.equal(node('#batchCollectLabel').textContent,'일괄 재수집 (2)');
  assert.equal(node('#applyAndCollect').disabled,false);
  const unrelatedDraft = {rooms:'C1\nC2',revision:'rev'};
  ctx.reviewDrafts.set('ordinary-edit',unrelatedDraft);
  ctx.updateReviewControls();
  assert.equal(node('#applyAndCollect').disabled,false);
  let finishRequest;
  ctx.start = (...args) => {
    calls.push(JSON.parse(JSON.stringify(args)));
    return new Promise(resolve=>{finishRequest=resolve;});
  };
  const inFlight = node('#applyAndCollect').onclick();
  assert.equal(node('#applyAndCollect').disabled,true);
  await node('#applyAndCollect').onclick();
  assert.deepEqual(calls.splice(0),[['collect',['new_room','read_again'],false,{change_review:true,review_batch:true}]]);
  finishRequest();
  await inFlight;
  assert.equal(node('#applyAndCollect').disabled,false);
  assert.equal(ctx.reviewDrafts.get('ordinary-edit'),unrelatedDraft);
  ctx.reviewDrafts.clear();

  Object.assign(ctx,{pendingReview:null,view:'changes',toast:()=>{},refresh:async()=>{},
    api:async (path, body)=>{calls.push(JSON.parse(JSON.stringify([path,body])));return {keys:['read_again']};}});
  node('#reviewSearch').value='';
  ctx.reviewSelected.add('read_again');
  ctx.reviewDrafts.set('read_again',{rooms:'B1\nB2',revision:'rev'});
  await node('#applyChanges').onclick();
  assert.deepEqual(calls.splice(0),[['/api/apply',{revision:'rev',edits:[{
    ...source,review_recollection_pending:true,rooms:'B1\nB2',rooms_only:true,room_authority:'manual',from_proposal:false,
  }],force_manual:true,review_edit:true,collect_after:false}]]);
  assert.equal(ctx.reviewDrafts.has('read_again'),false);
  console.log('PASS save-only manual payload, durable batch counts and one collection request independent of filters');
})().catch(error=>{console.error(error);process.exitCode=1;});
