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
