const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/web/app.js', 'utf8');
function section(start, end) {return source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));}
const ctx = vm.createContext({URL, $: () => ({value:'2026-09-27'})});
vm.runInContext(section('function normal(', 'function badge('), ctx);
vm.runInContext(section('function money(', 'function showView('), ctx);
vm.runInContext(section('function occupancyEvidence(', 'function renderSummary('), ctx);
vm.runInContext(section('function parsePlaceId(', 'function openAddCamp('), ctx);
vm.runInContext(section('const historyDay =', 'async function openTrend('), ctx);
const entry = {rooms:['A','B'], price_amount:50000, result:{counting_eligible:true,pricing_verified:true,status:'정상', date:'2026-09-27', total:2, reserved:1, price_basis:'ledger',revenue:50000}};
assert.equal(ctx.businessValue(entry).rate, .5);
assert.equal(ctx.businessValue(entry).revenue, 50000);
for (const changed of [
  {...entry, archived:true}, {...entry, changed:true}, {...entry,review_recollection_pending:true},
  {...entry,result:{...entry.result,counting_eligible:false}},
  {...entry,result:{...entry.result,pricing_verified:false,price_basis:undefined}},
  {...entry,result:{...entry.result,counting_eligible:undefined}},
  {...entry, proposal:{changed:true}},
  {...entry, result:{...entry.result, stale:true}},
  {...entry, result:{...entry.result, date:'2026-09-26'}},
  {...entry, result:{...entry.result, status:'객실 확인 필요'}},
  {...entry, result:{...entry.result, total:1}},
  {...entry, result:{...entry.result, reserved:3}},
]) assert.equal(ctx.businessValue(changed).revenue, null);
assert.equal(ctx.businessValue({...entry, result:{...entry.result,price_basis:undefined}}).revenue, null);
const tariff = {...entry, rooms:[...entry.rooms,"[연박특가] A"], result:{...entry.result,
  physical_room_count:entry.rooms.length, duplicate_rate_plans:{"[연박특가] A":entry.rooms[0]}}};
assert.equal(ctx.businessValue(tariff).valid, true);
assert.equal(ctx.status({...entry, changed:true, result:{...entry.result, missing:1, status:'일부 매칭 실패'}})[0], '객실 1개 미확인');
assert.equal(ctx.status({...entry, changed:true, result:{...entry.result, status:'오류: timeout'}})[0], '수집 접속 오류');
assert.equal(ctx.status({...entry, changed:true, result:{...entry.result, superseded:true}})[0], '저장 완료 · 재수집 대기');
for (const link of ['123456789','https://m.place.naver.com/accommodation/123456789/room','https://map.naver.com/p/entry/place/123456789?x=y']) assert.equal(ctx.parsePlaceId(link),'123456789');
for (const link of ['https://evil.example/place/123456789','https://m.place.naver.com.evil.example/place/123456789','javascript:123456789','https://booking.naver.com/booking/3/bizes/12345']) assert.equal(ctx.parsePlaceId(link),'');
console.log('PASS financial validity, unknown exclusion, price missing, saved versus collected status, place links');
const records=ctx.cleanHistory([
  {date:'2026-09-01', reserved:1, total:2, revenue:50000},
  {date:'2026-09-01', reserved:2, total:2, revenue:100000,price_basis:'ledger'},
  {date:'2026-09-02', reserved:1, total:2, revenue:null},
  {date:'2026-09-03', reserved:3, total:2, revenue:150000},
  {date:'2026-02-30', reserved:1, total:2, revenue:50000},
]);
assert.equal(records.length,3);
assert.equal(records[0].rate,1);
assert.equal(records[0].revenue,100000);
assert.equal(records[1].revenue,null);
assert.equal(records[2].occupancy_evidence,'unknown');
assert.equal(records[2].rate,null);
console.log('PASS same-date history deduplication, invalid dates excluded, invalid dated counts and missing revenue unavailable');
const full = {...entry, result:{...entry.result,reserved:2,revenue:100000}, business_adjustment:{policy_version:'weekday-off-v2',
  date:'2026-09-27', assumed_closed:true, day_type:'weekday', reason:'weekday_average_full',
  sufficient:true, weekday_rate:1, weekend_rate:.8}};
assert.equal(ctx.businessValue(full).revenue,0);
assert.equal(ctx.businessValue(full).total,0);
assert.equal(ctx.businessValue(full).rate,null);
assert.equal(ctx.businessValue(full,'raw').revenue,100000);
assert.equal(ctx.businessValue({...full,result:{...full.result,stale:true}}).revenue,null);
assert.equal(ctx.businessValue({...full,business_adjustment:{...full.business_adjustment,date:'2026-09-26'}}).revenue,100000);
assert.equal(ctx.businessValue({...full,business_adjustment:{...full.business_adjustment,day_type:'weekend'}}).revenue,100000);
for (const change of [{policy_version:'weekday-off-v1'},{reason:'weekday_full'},{reason:'weekday_above_weekend'},
  {weekday_rate:.99999},{weekend_rate:1},{weekend_rate:null},{sufficient:false}])
  assert.equal(ctx.businessValue({...full,business_adjustment:{...full.business_adjustment,...change}}).revenue,100000);
console.log('PASS adjusted/raw comparison, strict full-weekday pattern, legacy/day-only/rounded/insufficient exclusion');
const es = [{...entry,key:'a',company_id:'1'}, {...entry,key:'b',company_id:'1'}, {...entry,key:'c',company_id:'2'}, {...entry,key:'z',company_id:'1',archived:true}];
assert.deepEqual(Array.from(ctx.companies(es).values(), g=>g.length), [2,1]);
const inputs = [[{date:'2026-09-01',reserved:1,total:1,revenue:480000,price_basis:'ledger'}],
  [{date:'2026-09-01',reserved:0,total:2,revenue:0},{date:'2026-09-02',reserved:1,total:2,revenue:null}]].map(ctx.cleanHistory);
const g = ctx.groupHistory(inputs,'raw');
assert.equal(g[0].rate,1/3);
assert.equal(g[0].revenue,480000);
assert.equal(g[1].observed,1);
assert.equal(g[1].expected,2);
assert.equal(g[1].revenue,null);
assert.equal(ctx.rollup([]).rate,null);
console.log('PASS company identity, weighted occupancy, partial coverage and historical rates');

vm.runInContext(section('function reviewPriceInput(', 'function reviewEdit('),ctx);
const newVenue = {company_id:'874923611',major:'신규 캠핑장',sheet_title:'',price:'',rooms:''};
assert.deepEqual(JSON.parse(JSON.stringify(ctx.newCompanyEdit(newVenue,[]))),{...newVenue,sheet_title:newVenue.major,rooms:[],room_authority:'auto'});
const withRooms=ctx.newCompanyEdit({...newVenue,rooms:'A 1\nB 2',price:'80,000원'},[]);
assert.equal(withRooms.room_authority,'manual');assert.deepEqual([...withRooms.rooms],['A 1','B 2']);assert.equal(withRooms.price,'80000원');
for (const extra of [{archived:true},{held:true},{}]) {
  assert.throws(()=>ctx.newCompanyEdit(newVenue,[{...newVenue,...extra}]),/업체/);
}
assert.throws(()=>ctx.newCompanyEdit({...newVenue,rooms:'A 1\nA1'},[]),/중복/);
assert.throws(()=>ctx.newCompanyEdit(newVenue,[{sheet_title:'신규 캠핑장'}]),/분류명/);
assert.throws(()=>ctx.newCompanyEdit({...newVenue,sheet_title:'A/B'},[]),/분류명/);
const individual = {...entry,result:{...entry.result,revenue:65000,room_checks:[{room:'A',price_amount:65000,price_source:'selected_date',matched:true,sale_confirmed:true},{room:'B',price_amount:85000,price_source:'selected_date',reserved:false}]}};
assert.equal(ctx.businessValue(individual).revenue,null);
individual.result.room_checks[0].price_source="manual"; assert.equal(ctx.businessValue(individual).revenue,65000);
const good = ctx.businessValue(individual), bad = ctx.businessValue({...entry,review_recollection_pending:true});
assert.equal(ctx.rollup([good,bad]).valid,false);
assert.equal(ctx.rollup([good,bad]).rate,null);
assert.equal(ctx.rollup([good,bad]).revenue,null);
assert.equal(ctx.rollup([good,{valid:false,confirmedClosed:true}]).revenue,65000);
assert.equal(ctx.rollup([good,{...good,revenue:null}]).valid,true);
assert.equal(ctx.rollup([good,{...good,revenue:null}]).revenue,null);
console.log('PASS per-room revenue and complete campground exclusion while pending or partially unpriced');
