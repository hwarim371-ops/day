const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const desk = fs.readFileSync("app/web/desk.js","utf8");

function fixture() {
  const group = (id, keys, held=false) => ({id,label:id,capacity:1,entries:keys.map(key=>({key,held,rooms:[key]}))});
  const groups = [group("가",["a1","a2"]),group("나",["b"]),group("다",["c"],true)];
  const elements = new Map(), rowNodes = [], actionNodes = [], calls = [];
  const el = id => {
    if (!elements.has(id)) elements.set(id,{classList:{toggle(){}},close(){},dataset:{}});
    return elements.get(id);
  };
  for (const group of groups) rowNodes.push({dataset:{deskSelectCompany:group.id},closest:()=>el("row")});
  for (const action of ["hold","resume","delete","collect"]) actionNodes.push({dataset:{deskAction:action}});
  const ctx = vm.createContext({$, $$, day:() => ctx.date, date:"2026-12-06", historyStamp:d=>Date.parse(d),
    filterName:"all",query:"", dirty:g=>g.entries.some(e=>e.dirty), pending:()=>false, attention:()=>false,
    selectedCompanies:new Map(), selectionDay:"", selectionAction:"", drafts:{get:()=>null}, isSaving:false, collecting:false,
    data:{busy:false,revision:2}, figures:()=>({groups}), drawRows(){}, refresh:async()=>true,
    setMessage:m=>ctx.message=m, esc:s=>s, api:async(path,payload)=>{calls.push([path,JSON.parse(JSON.stringify(payload))]);},
    openDialog:(title,body,actions)=>{ctx.dialog={title,body,actions};}});
  function $(id){return el(id);}
  function $$(selector){return selector.includes("data-desk-action") ? actionNodes : rowNodes;}
  vm.runInContext(desk.slice(desk.indexOf("  const held ="),desk.indexOf("  function showFilters")),ctx);
  vm.runInContext(desk.slice(desk.indexOf("  const working ="),desk.indexOf("  function displayGroup")),ctx);
  const show = () => ctx.showSelection(groups.filter(ctx.matches));
  const checkAll = () => { const box=el("#deskSelectAll"); box.checked=true; ctx.selectCompanies(box); };
  show();
  return {ctx,groups,el,rowNodes,actionNodes,calls,show,checkAll};
}

test("현재 표시한 업체만 전체 선택하고 날짜·조회 범위·업체 구성이 달라진 경우 오래된 선택을 제외한다", () => {
  const {ctx,groups,el,rowNodes,show,checkAll}=fixture();
  rowNodes[0].checked=true; ctx.selectCompanies(rowNodes[0]);
  assert.equal(el("#deskSelectAll").indeterminate,true);
  checkAll(); assert.deepEqual([...ctx.selectedCompanies.keys()],["가","나"]);
  ctx.query="a1"; show(); assert.deepEqual([...ctx.selectedCompanies.keys()],["가"]);
  ctx.query=""; show(); checkAll();
  groups[0].entries.push({key:"a3",rooms:["a3"]}); show();
  assert.deepEqual([...ctx.selectedCompanies.keys()],["나"]);
  ctx.filterName="held"; show(); assert.equal(ctx.selectedCompanies.size,0);
  checkAll(); assert.deepEqual([...ctx.selectedCompanies.keys()],["다"]);
  ctx.date="2026-12-07"; show(); assert.equal(ctx.selectedCompanies.size,0);
});

test("선택 업체의 보류·해제·재수집은 모든 분류 키를 포함한 단일 요청으로 보낸다", async () => {
  const {ctx,checkAll,show,calls}=fixture();
  checkAll(); await ctx.selectedAction("collect");
  assert.deepEqual(calls.shift(),["/api/start",{kind:"collect",keys:["a1","a2","b"],revision:2,date:ctx.date,all:false,company_scope:true}]);
  checkAll(); await ctx.selectedAction("hold");
  assert.deepEqual(calls.shift(),["/api/hold",{keys:["a1","a2","b"],revision:2,held:true,company_scope:true}]);
  ctx.filterName="held"; show(); checkAll();
  await ctx.selectedAction("collect"); assert.equal(calls.length,0);
  await ctx.selectedAction("resume");
  assert.deepEqual(calls.shift(),["/api/hold",{keys:["c"],revision:2,held:false,company_scope:true}]);
});

test("삭제 확인은 선택 범위를 고정하고, 요청 중 중복 실행과 저장 전 편집·원장 변경을 막는다", async () => {
  const {ctx,groups,calls,checkAll}=fixture();
  checkAll(); ctx.selectedAction("delete"); assert.equal(calls.length,0);
  assert.match(ctx.dialog.title,/2곳/); assert.match(ctx.dialog.body,/3개 분류/);
  ctx.data.revision++; await ctx.dialog.actions[1][1](); assert.equal(calls.length,0);
  groups[1].entries[0].dirty=true; await ctx.selectedAction("hold"); assert.equal(calls.length,0);
  groups[1].entries[0].dirty=false; ctx.selectedAction("delete");
  await ctx.dialog.actions[1][1](); assert.deepEqual(calls.shift(),["/api/archive",{keys:["a1","a2","b"],revision:3,archived:true,company_scope:true}]);
  checkAll(); let release;
  ctx.api=()=>new Promise(resolve=>release=resolve);
  const pending=ctx.selectedAction("hold"); assert.equal(ctx.selectionAction,"hold");
  await ctx.selectedAction("delete"); assert.equal(ctx.selectionAction,"hold");
  release(); await pending; assert.equal(ctx.selectionAction,"");
});

test("기본 운영표는 선택일 확인 자리가 있는 업체만 남기고 원장 전체에서는 모두 편집할 수 있다", () => {
  const {ctx,groups}=fixture();
  groups[0].capacity=null;
  assert.deepEqual(groups.filter(ctx.matches).map(g=>g.id),["나"]);
  ctx.filterName="ledger";
  assert.deepEqual(groups.filter(ctx.matches).map(g=>g.id),["가","나"]);
});
