const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const app = fs.readFileSync("app/web/app.js","utf8");
const section = (start,end) => app.slice(app.indexOf(start),app.indexOf(end,app.indexOf(start)));
function ui() {
  const clock = new Date("2026-12-08T15:10:00Z"), input = {value:"2026-12-03"}, calls = [];
  class SimulatedDate extends Date {constructor(...args) {super(...(args.length?args:[clock.getTime()]));}}
  const ctx = vm.createContext({Date:SimulatedDate,data:{today:"2026-12-01",revision:"r1",supports_catalog_booking_chain:true},drawerDirty:false,aiDispatching:false,
    $:k=>k==="#checkin"?input:{disabled:false}, CampingDesk:{refreshActions(){}},renderAiMonitor(){},render(){},
    api:async(path,request)=>{calls.push(JSON.parse(JSON.stringify(request)));return ctx.response;},
    refresh:async()=>true,toast(){},kinds:{collect:"예약현황 수집"},tableSignature:"",response:{}});
  vm.runInContext(section("function historyStamp(", "function cleanHistory("),ctx);
  vm.runInContext(section("function koreaToday(","function openDialog("),ctx);
  return {ctx,input,calls};
}
test("상단 전체 수집은 화면에 보던 과거 날짜를 한국시간 오늘로 바꾸고 자정 경계의 서버 수집일을 표시한다", async () => {
  const {ctx,input,calls}=ui();
  assert.equal(ctx.koreaToday(new Date("2026-12-08T14:59:59Z")),"2026-12-08");
  assert.equal(ctx.koreaToday(new Date("2026-12-08T15:00:00Z")),"2026-12-09");
  ctx.response={date:"2026-12-10"};
  await ctx.startTopCollection(false);
  assert.deepEqual(calls,[{kind:"collect",date:"2026-12-09",revision:"r1",keys:null,all:true,today_only:true}]);
  assert.equal(input.value,"2026-12-10");
});
test("AI는 날짜 없는 가격표 확인과 오늘 예약을 한 번에 요청하고 선택 재수집은 화면의 날짜를 사용한다", async () => {
  const {ctx,input,calls}=ui();
  await ctx.startTopCollection(true);
  assert.deepEqual(calls.shift(),{kind:"catalog",all:true,ai_monitor:true,collect_today_after_catalog:true,revision:"r1"});
  assert.equal(input.value,"2026-12-09");
  input.value="2026-12-03";
  await ctx.start("collect",["원장"],false,{company_scope:true});
  assert.deepEqual(calls.shift(),{kind:"collect",date:input.value,revision:"r1",keys:["원장"],all:false,company_scope:true});
  ctx.aiDispatching=true;
  await ctx.startTopCollection(true); await ctx.startTopCollection(false); assert.equal(calls.length,0);
});
test("AI 연결은 서버가 접수한 한국 날짜를 열고 구버전 서버에는 불완전한 작업을 제출하지 않는다", async () => {
  const {ctx,input,calls}=ui();
  ctx.response={booking_date:"2026-12-10"};
  await ctx.startTopCollection(true);
  assert.equal(input.value,"2026-12-10");
  ctx.data.supports_catalog_booking_chain=false;
  await assert.rejects(ctx.startTopCollection(true), /Code.gs/);
  assert.equal(calls.length,1);
});
test("날짜 없는 원장 작업과 기존 AI 예약 작업의 기록을 구별하고 미집계값을 0으로 표시하지 않는다", () => {
  const ctx=vm.createContext({kinds:{}});
  vm.runInContext(section("function jobTitle(","function renderJobs("),ctx);
  const job={kind:"catalog",state:"completed",ai_monitor_requested:true,catalog_review:{total:3,processed:3,prices_saved:2}};
  assert.equal(ctx.jobTitle(job),"AI 상품·기준가 수집");
  assert.match(ctx.changeReviewText(job),/상품 기준가 저장 2개/);
  assert.doesNotMatch(ctx.changeReviewText(job),/확인 필요 0|체크인/);
  assert.equal(ctx.changeReviewText({...job,state:"failed"}),"원장 저장 완료 미확인");
  assert.equal(ctx.jobTitle({kind:"collect",ai_monitor_requested:true}),"예약현황 수집 · AI 검토");
  assert.equal(ctx.jobTitle({kind:"collect",source_job_id:"catalog-source"}),"AI 자동 수집 · 오늘 예약");
});
