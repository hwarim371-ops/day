const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync('app/web/app.js', 'utf8');
const ctx = vm.createContext({URL});
function section(start, end) {return app.slice(app.indexOf(start), app.indexOf(end, app.indexOf(start)));}
vm.runInContext(section('function normal(', 'function badge('), ctx);
vm.runInContext(section('function occupancyEvidence(', 'function renderSummary('), ctx);
vm.runInContext(section('function historyStamp(', 'function cleanHistory('), ctx);
vm.runInContext(fs.readFileSync('app/web/desk-metrics.js', 'utf8'), ctx);

const day = '2026-12-05';
let seq = 1;
function make(company, states) {
  const key = 'c' + seq++;
  const checks = states.map((state, i) => {
    const path = '/booking/3/bizes/' + company + '/items/' + (seq * 100 + i);
    return {room:key + '-' + i, matched:true, source_url:'https://m.booking.naver.com' + path +
      '?startDate=2026-12-05&endDate=2026-12-06', identity_item_key:'product:' + path,
      availability_state:state === 'sold' ? 'closed' : state, sale_confirmed:state === 'sold',
      price_source:'manual',price_amount:150000};
  });
  const sold = states.filter(s => s === 'sold').length;
  return {key, company_id:company, major:'지역', sheet_title:'캠핑 ' + key, rooms:checks.map(c => c.room),
    result:{date:day, status:'정상', checked_at:day + 'T11:00:00', inventory_verified:true,
      counting_eligible:true, pricing_verified:true, occupancy_evidence:'verified', parser_version:'test',
      total:states.length, reserved:sold, revenue:150000*sold, room_checks:checks}};
}
function metrics(es, date = day, options) {return ctx.deskMetrics(es, date, options);}

test('portfolio weights physical units, groups entries by operator and preserves observed zero', () => {
  const a = make('71',['sold','available']), b = make('71',['sold']), c = make('82',['available']);
  const {groups,totals} = metrics([a,b,c,{...a,archived:true}]);
  assert.equal(groups.length,2);
  assert.equal(groups[0].entries[0],a);
  assert.equal(groups[0].reservationRate,2/3);
  assert.equal(groups[0].revenue,300000);
  assert.equal(groups[1].revenue,0);
  assert.equal(totals.reservationRate, .5);
  assert.equal(totals.occupancyRate, .5);
  assert.equal(totals.companies,2);
  assert.equal(totals.revenueCompanies,2);
});

test('missing coverage keeps all registered sites in the company denominator and flags the result as partial', () => {
  const a = make('71',['sold','available']), b = make('71',['available']), c = make('82',['available']);
  b.result.status = '금액 미확인'; b.result.counting_eligible = b.result.pricing_verified = false;
  let result = metrics([a,b,c]);
  assert.equal(result.groups[0].reservationRate,1/3);
  assert.equal(result.groups[0].occupancyRate,1/3);
  assert.equal(result.groups[0].revenue,150000);
  assert.equal(result.totals.occupancyRate,.25); assert.equal(result.totals.occupancyCompanies,2);
  b.result.room_checks[0].availability_state = 'unknown';
  result = metrics([a,b,c]);
  assert.equal(result.groups[0].reservationRate,1/3);
  assert.equal(result.groups[0].capacity,3);
  assert.equal(result.groups[0].partial,true);
  assert.equal(result.totals.reservationCompanies,2);
});

test('no sales or financial estimates from ambiguous close, inventory mix, stale, conflicts, untrusted identity, or another night', () => {
  for (const edit of [
    r => {r.result.room_checks[0].sale_confirmed = false;},
    r => {r.result.room_checks[0].source_url = r.result.room_checks[0].source_url.replace('startDate=2026-12-05', 'startDate=2026-12-04');},
    r => {r.result.room_checks[0].identity_item_key = null;},
    r => {r.result.room_checks[0].detail_availability = 'conflict';},
    r => {r.result.occupancy_scope = 'room_type';}, r => {r.result.inventory_verified=false;},
    r => {r.result.stale = true;}, r => {r.review_recollection_pending=true;},
    r => {r.result.date = '2026-12-04';}, r => {r.result.physical_room_count = 5;},
    r => {r.result.parser_version = 'old';},
  ]) {
    const row = make('37',['sold']); edit(row);
    const result = metrics([row],day,{parserVersion:'test'});
    for (const key of ['reservationRate','occupancyRate','revenue']) assert.equal(result.totals[key],null);
    assert.equal(result.totals.revenueCompanies,0);
  }
  assert.equal(metrics([]).totals.revenue,null);
});

test('duplicate products across companies and overlapping physical units across categories remain incomplete', () => {
  const a = make('71',['available']), b = make('82',['sold']);
  Object.assign(b.result.room_checks[0], {source_url:a.result.room_checks[0].source_url,
    identity_item_key:a.result.room_checks[0].identity_item_key});
  assert.equal(metrics([a,b]).totals.reservationCompanies,0);
  const c = make('71',['sold']), d = make('71',['sold']);
  d.rooms = c.rooms; d.result.room_checks[0].room = c.rooms[0];
  assert.equal(metrics([c,d]).totals.occupancyCompanies,0);
  const item = a.result.room_checks[0], plan = '연박 상품';
  a.rooms.push(plan); a.result.room_checks.push({...item,room:plan});
  a.result.duplicate_rate_plans = {[plan]:item.room}; a.result.physical_room_count = 1;
  assert.equal(metrics([a]).totals.capacity,1);
});

test('confirmed closure is outside the operating denominator; weekday model does not overwrite explicit sale rate', () => {
  const a = make('71',['sold']), b = make('71',['available']), c = make('71',['sold']);
  b.result.occupancy_evidence='closed'; b.result.status='휴장 확인';
  c.business_adjustment={date:day, policy_version:'weekday-off-v2', assumed_closed:true,
    day_type:'weekday',reason:'weekday_average_full',sufficient:true,weekday_rate:1,weekend_rate:.5};
  const result=metrics([a,b,c]);
  assert.equal(result.groups[0].reservationRate,1);
  assert.equal(result.groups[0].occupancyCapacity,2);
  assert.equal(result.groups[0].revenue,300000);
  assert.equal(metrics([c]).totals.occupancyRate,1);
  assert.equal(metrics([c]).totals.revenue,150000);
  assert.equal(metrics([c],day,{mode:'raw'}).totals.revenue,150000);
});

test('selected-night history uses the latest saved outcome; no fallback over a failed fresh observation or a legacy count', () => {
  const a = make('71',['available']), prior='2026-12-03';
  const good = {date:prior, reserved:1, total:3, revenue:175000, occupancy_evidence:'verified'};
  let result = metrics([a], prior, {historyByKey:{[a.key]:[good]}});
  assert.equal(result.totals.occupancyRate,null);
  assert.equal(result.totals.revenue,null);
  assert.equal(result.totals.reservationRate,null);
  const proven = {...good,raw_observation:{total:3,closed:1,confirmed_sold:1}};
  assert.equal(metrics([a],prior,{historyByKey:{[a.key]:[proven]}}).totals.reservationRate,1/3);
  result = metrics([a], prior, {historyByKey:{[a.key]:[good,{...good,occupancy_evidence:'unknown'}]}});
  assert.equal(result.totals.revenue,null);
  assert.equal(metrics([a], prior, {historyByKey:{[a.key]:[{...good,occupancy_evidence:undefined}]}}).totals.occupancyRate,null);
  a.result.date=prior; a.result.stale=true;
  assert.equal(metrics([a], prior, {historyByKey:{[a.key]:[good]}}).totals.occupancyRate,null);
  assert.equal(metrics([a], '2026-02-30').totals.revenue,null);
});

test("complete dated booking counts do not depend on the rate or origin of an estimated sale", () => {
  const e = make("75", ["sold", "available","sold","sold","sold","sold","sold","sold"]);
  Object.assign(e.result,{status:"객실별 금액 검증 필요",revenue:null,pricing_verified:false,counting_eligible:false});
  e.result.room_checks[0].price_source="selected_date";
  const totals = metrics([e]).totals;
  assert.equal(totals.reservationRate,.875);
  assert.equal(totals.occupancyRate,.875);
  assert.equal(totals.revenue,null);
  e.result.room_checks[0].detail_availability = "restricted";
  assert.equal(metrics([e]).totals.reservationRate,null);
});
test("historical sales evidence survives missing rates without carrying prices from another day", () => {
  const e = make("75", ["available"]), prior="2026-12-04";
  const row={date:prior, occupancy_evidence:"unknown", pricing_verified:false,
    reservation_fact:{total:8,reserved:7,revenue:null}};
  const get = () => metrics([e],prior,{historyByKey:{[e.key]:[row]}}).totals;
  assert.equal(get().reservationRate,.875); assert.equal(get().occupancyRate,.875);
  assert.equal(get().revenue,null);
  row.reservation_fact.revenue=136000; assert.equal(get().revenue,null);
  row.reservation_fact.price_basis="ledger"; assert.equal(get().revenue,136000);
  row.review_recollection_pending=true; assert.equal(get().reservationRate,null);
  delete row.review_recollection_pending;
  row.reservation_fact.reserved=9; assert.equal(get().reservationRate,null);
});

test("a complete category clears a price-only hold while partial inventory, a competing source or pending changes still need review", () => {
  const e = make("31",["sold","available"]);
  e.review_reason_type="pricing"; e.result.pricing_verified=false; e.result.counting_eligible=false;
  e.result.room_checks[0].price_amount=null;
  const c=metrics([e]).groups[0].categories[0];
  assert.equal(c.revenue,null); assert.equal(ctx.deskReservationClearsReview(e,c,day),true);
  for (const entry of [{...e,review_reason_type:"inventory"}, {...e,proposal:{changed:true}},
    {...e,proposal:{review:[{room:"old"}]}}, {...e,room_match:{status:"quantity"}},
    {...e,result:{...e.result,missing:1}}, {...e,proposal:{error:"원본 접근 실패"}}]) {
    assert.equal(ctx.deskReservationClearsReview(entry,c,day),false);
  }
  assert.equal(ctx.deskReservationClearsReview(e,{...c,capacity:null,reservationRate:null},day),false);
  const result={...e.result, status:"객실 금액 미확인 1개 · DB 금액 확인 필요", collection_review:true,
    reservation_fact:{reserved:1,total:2,revenue:null}};
  const proposal={collection_review:true,review_reason:result.status};
  assert.equal(ctx.deskReservationClearsReview({...e,result,proposal},c,day),true);
  assert.equal(ctx.deskReservationClearsReview({...e,result,proposal:{...proposal,review_reason:"예약 원본 오류"}},c,day),false);
});

test("업체 예약 확인은 전 분류의 예약 근거가 있을 때만 완료하며 충돌·저장 대기는 우선한다", () => {
  const desk = fs.readFileSync("app/web/desk.js","utf8");
  const env = vm.createContext({day:() => day, drafts:{conflict:e=>!!e.conflict, has:()=>false},
    dirty:() => false, pending:g => g.entries.some(e=>e.review_recollection_pending), reasons:g=>g.issues || []});
  vm.runInContext(desk.slice(desk.indexOf("  function stateOf("),desk.indexOf("  function showKpis(")),env);
  const e = make("31",["available","sold"]), other = make("31",["sold"]);
  other.result.pricing_verified = false; other.result.room_checks[0].price_source = "selected_date";
  const complete = metrics([e,other]).groups[0];
  assert.equal(complete.revenue,null);
  assert.equal(env.stateOf(complete)[1],"예약 확인 완료");
  other.result.room_checks[0].sale_confirmed=false;
  const partial = metrics([e,other]).groups[0];
  assert.notEqual(env.stateOf(partial)[1],"예약 확인 완료");
  assert.equal(env.stateOf({...complete,issues:["객실 중복 확인"]})[1],"객실 중복 확인");
  e.review_recollection_pending = true;
  assert.equal(env.stateOf(complete)[1],"저장됨 · 재수집 대기");
  e.conflict = true;
  assert.equal(env.stateOf(complete)[1],"원장 변경 · 비교 필요");
});

function project(entry) {
  const rooms = entry.result.room_checks.map(c => ({room:c.room, item_key:c.identity_item_key, source_url:c.source_url,
    availability_state:c.availability_state, sale_confirmed:c.sale_confirmed, registered:true,
    price_amount:c.sale_confirmed ? 50000 : null, price_source:c.sale_confirmed ? "manual" : null}));
  const reserved = rooms.filter(room => room.sale_confirmed).length;
  entry.result.selected_day_sales = {date:day, total:rooms.length, reserved, available:rooms.length-reserved,
    revenue:50000*reserved, priced_reserved:reserved, registered:rooms.length, added:0, rooms};
  return rooms;
}

test("선택일에 확인된 여섯 자리만 집계하고 미노출 통대관과 평일 휴장 추정은 반영하지 않는다", () => {
  const e = make("83", ["available","available","available","available","available","sold"]);
  project(e);
  e.rooms.push("우리끼리 A 평일 통대관");
  e.result.excluded_group_offers = {"우리끼리 A 평일 통대관":"개별 사이트와 중복"};
  Object.assign(e,{pending_collection:true, review_recollection_pending:true, review_recollection_attempted:true,
    business_adjustment:{date:day, policy_version:"weekday-off-v2",assumed_closed:true,day_type:"weekday",
      reason:"weekday_average_full",sufficient:true,weekday_rate:1,weekend_rate:.5}});
  Object.assign(e.result,{inventory_verified:false, stale:true});
  const g = metrics([e]).groups[0];
  assert.equal(g.capacity,6); assert.equal(g.reserved,1); assert.equal(g.reservationRate,1/6);
  assert.equal(g.occupancyRate,1/6); assert.equal(g.revenue,50000); assert.equal(g.partial,false);
  e.review_recollection_attempted = false;
  assert.equal(metrics([e]).totals.capacity,null);
});

test("미등록 상품은 원장 합계에서 빼고 동일 상품을 두 업체에서 중복 계산하지 않는다", () => {
  const a = make("85",["sold","available"]), b = make("86",["available","available"]);
  const left = project(a), right = project(b);
  right[0].item_key = left[1].item_key; right[0].source_url = left[1].source_url;
  Object.assign(b.result.room_checks[0],{source_url:right[0].source_url,identity_item_key:right[0].item_key});
  left[0].price_amount = null;
  right[1].registered = false; b.rooms.pop();
  const {groups,totals} = metrics([a,b]);
  assert.equal(groups[0].reserved,1); assert.equal(groups[0].capacity,2);
  assert.equal(groups[0].missingPrices,1); assert.equal(groups[0].revenue,null);
  assert.equal(groups[1].capacity,null); assert.equal(groups[1].categories[0].confirmedRooms.length,0);
  assert.equal(totals.capacity,2); assert.equal(totals.reservationRate,.5);
  right[1].source_url = right[1].source_url.replace(day,"2026-12-02");
  assert.equal(metrics([a,b]).groups[1].capacity,null);
});

test("선택일 요약은 날짜·분모·단가 확인 수를 검증하고 저장한 매출만 복원한다", () => {
  const e = make("84",["sold","available"]); project(e);
  const {rooms,...sales} = e.result.selected_day_sales;
  const selected = "2026-12-03", row = {date:selected,selected_day_sales:{...sales,date:selected}};
  const read = () => metrics([e],selected,{historyByKey:{[e.key]:[row]}}).groups[0];
  assert.equal(read().capacity,2); assert.equal(read().revenue,null);
  row.selected_day_sales.price_basis="ledger"; assert.equal(read().revenue,50000);
  row.selected_day_sales.priced_reserved=0;
  assert.equal(read().revenue,null); assert.equal(read().missingPrices,1); assert.equal(read().reservationRate,.5);
  row.selected_day_sales.date=day; assert.equal(read().capacity,null);
});

test("개별 자리를 검증했으나 근거가 없는 최신 결과는 이전의 업체 합계로 복구하지 않는다", () => {
  const e = make("85",["sold"]);
  e.result.selected_day_sales=null;
  assert.equal(metrics([e]).groups[0].capacity,null);
});


test("당일 표시가가 있더라도 원장 단가만 매출에 넣고 객실 예약 완료는 보존한다", () => {
  const e=make("87",["sold","sold","available"]), rooms=project(e);
  Object.assign(rooms[0],{price_source:"catalog_high",price_amount:80000,observed_price_amount:53000});
  Object.assign(rooms[1],{price_source:"selected_date",price_amount:75000});
  const read=()=>metrics([e]).groups[0];
  assert.equal(read().capacity,3);assert.equal(read().reserved,2);assert.equal(read().revenue,null);
  rooms[1].price_source="manual";assert.equal(read().revenue,155000);
});

test("저장된 2개 예약마감과 같은 날 같은 업체에서 확인한 미표시 상품 3개를 등록 원장 5개로 집계한다", () => {
  const e = make("1187356",["available","available","sold","available","sold"]);
  const rooms = project(e), sales = e.result.selected_day_sales;
  Object.assign(sales,{rooms:rooms.filter(row => row.sale_confirmed),total:2,available:0});
  for (const check of e.result.room_checks.filter(check => !check.sale_confirmed)) {
    Object.assign(check,{matched:false,availability_state:"unknown",source_status_labels:[],detail_status_labels:[]});
  }
  const group = () => metrics([e]).groups[0];
  assert.equal(group().capacity,5); assert.equal(group().reserved,2); assert.equal(group().reservationRate,.4);
  assert.equal(group().occupancyRate,.4); assert.equal(group().inferred,3); assert.equal(group().unknown,0);
  e.result.room_checks[0].source_url = "";
  assert.equal(group().reservationRate,.4); assert.equal(group().unknown,3); assert.equal(group().partial,true);
  e.result.superseded = true;
  assert.equal(group().reservationRate,null);
});

test("전체 원장 계산은 해당 업체의 당일 2인 전체 목록만 허용하고 필터·잘못된 날짜와 누락된 수를 거부한다", () => {
  const e = make("123",["sold","available"]);
  const observed = project(e)[0], sales = e.result.selected_day_sales;
  const source = {company_id:"123",date:day,merchant_path:"/booking/3/bizes/123",url:""};
  const missing = {room:e.rooms[1], item_key:null,registered:true,status_basis:"no_closure",availability_state:"available",sale_confirmed:false};
  Object.assign(sales,{count_basis:"registered_closure",inferred_available:1,unknown:0,listing_source:source,rooms:[observed,missing]});
  e.result.room_checks = [e.result.room_checks[0]];
  function read(url) {
    source.url = missing.source_url = url;
    return metrics([e]).groups[0];
  }
  const booking = 'https://m.booking.naver.com/booking/3/bizes/123/items?startDate=2026-12-05&endDate=2026-12-06&guests=2';
  const place = 'https://m.place.naver.com/accommodation/123/room?entry=pll&level=top&guest=2&checkin=20261205&checkout=20261206';
  for (const url of [booking,place]) {
    assert.equal(read(url).reservationRate,.5);
    assert.equal(read(url).inferred,url === booking ? 1 : 0);
    assert.equal(read(url).unknown,url === booking ? 0 : 1);
    for (const bad of [url+'#room',url+'&filter=available',url.replace('123','999'),url.replace('06','08')]) {
      assert.equal(read(bad).reservationRate,null);
    }
  }
  for (const bad of [place+'&level=top',place.replace('top','sub'),booking+'&guests=2']) assert.equal(read(bad).reservationRate,null);
  sales.unknown=1;
  assert.equal(read(place).reservationRate,null);
});

test("부분 영수증은 당시 집계 대상 객실명을 사용하며 미확인 객실을 예약 가능으로 바꾸지 않는다", () => {
  const e = make("126",["sold","available","available"]);
  const [sold] = project(e), s=e.result.selected_day_sales;
  Object.assign(s,{count_basis:"registered_partial",total:2,registered:2,available:0,unknown:1,inferred_available:0,
    rooms:[sold],unknown_rooms:[e.rooms[1]],revenue:null});
  const g=metrics([e]).groups[0];
  assert.equal(g.capacity,2); assert.equal(g.reserved,1); assert.equal(g.reservationRate,.5); assert.equal(g.partial,true);
  assert.equal(g.unknown,1); assert.equal(g.revenue,null);
  assert.equal(g.categories[0].confirmedRooms.find(r=>r.room===e.rooms[1]).availability_state,"unknown");
  s.unknown_rooms=[e.rooms[0]];
  assert.equal(metrics([e]).groups[0].capacity,null);
});

test("오늘 전체 가동률 분모는 미조회 업체까지 포함하고 휴장·보류·보관과 중복 등록은 제외한다", () => {
  const a=make("201",["sold","available"]), b=make("202",["available","available","available"]),
    closed=make("203",["available"]),held=make("204",["available"]),archived=make("205",["available"]);
  const sibling=make("202",["available"]);
  sibling.rooms = [b.rooms[0]]; sibling.result=null;
  b.result=null; held.held=true;archived.archived=true;
  Object.assign(closed.result,{status:"휴장 확인",occupancy_evidence:"closed"});
  const dates=[a,b,sibling,closed,held,archived];
  const d=metrics(dates,day,{currentDay:day});
  assert.equal(d.groups.find(g=>g.id==="202").reservationRate,null);
  assert.equal(d.totals.capacity,5);assert.equal(d.totals.reserved,1);assert.equal(d.totals.occupancyRate,1/5);
  assert.equal(d.totals.reservationCompanies,1);assert.equal(d.totals.partial,true);
  const history=metrics(dates,day,{currentDay:"2026-12-06"}).totals;
  assert.equal(history.capacity,2); assert.equal(history.currentRoster,false);
  a.result=null;
  const missing=metrics(dates,day,{currentDay:day}).totals;
  assert.equal(missing.registered,5); assert.equal(missing.capacity,null); assert.equal(missing.reservationRate,null);
});

test("동일 예약 상품을 중복 등록한 두 업체는 확인된 예약 수에서 제외하고 전체 등록 분모에는 한 번만 포함한다", () => {
  const a=make("307",["sold"]),b=make("308",["sold"]),c=make("309",["sold"]);
  const k=a.result.room_checks[0];
  Object.assign(b.result.room_checks[0],{source_url:k.source_url,identity_item_key:k.identity_item_key});
  for(const e of [a,b,c]) project(e);
  const d=metrics([a,b,c],day,{currentDay:day});
  assert.deepEqual(d.groups.map(g=>g.reserved).join(","),",,1");
  assert.equal(d.totals.reserved,1);assert.equal(d.totals.capacity,2);assert.equal(d.totals.reservationRate,.5);
});

test("저장한 원장과 같은 날짜·규칙으로 조회가 완료된 예약 0건만 재집계 대기를 해제한다", () => {
  const e=make("740",["available","available"]), rooms=project(e), r=e.result, sales=r.selected_day_sales;
  Object.assign(e,{rules_revision:"r3",review_recollection_pending:true,review_recollection_attempted:true,changed:true,pending_collection:true});
  Object.assign(r,{stale:true,rules_revision:"r3",fingerprint:"saved-roster",review_recollection_token:"owner-save"});
  Object.assign(sales,{count_basis:"registered_closure",unknown:0,inferred_available:2,
    listing_source:{company_id:e.company_id,date:day,merchant_path:"/booking/3/bizes/740",
      url:"https://m.booking.naver.com/booking/3/bizes/740/items?startDate=2026-12-05&endDate=2026-12-06&guests=2"}});
  for (const room of rooms) room.status_basis="no_closure";
  assert.equal(ctx.savedRecollectionDue(e,day),false);
  const group=metrics([e]).groups[0];
  assert.equal(group.reserved,0);assert.equal(group.capacity,2);assert.equal(group.reservationRate,0);assert.equal(group.revenue,0);
  assert.equal(ctx.savedRecollectionDue(e,"2026-12-04"),true);
  for (const changed of [{review_recollection_attempted:false},{rules_revision:"new"},
    {result:{...r,review_recollection_token:""}},{result:{...r,superseded:true}},
    {result:{...r,selected_day_sales:null}},{result:{...r,status:"오류: 연결 실패"}},
    {result:{...r,selected_day_sales:{...sales,count_basis:"registered_partial"}}}]) {
    assert.equal(ctx.savedRecollectionDue({...e,...changed},day),true);
  }
});

test("selected-place partials keep only dated products open and show the priced booking subtotal", () => {
  const e = make("810",["sold","available","available"]), [sold,open]=project(e), s=e.result.selected_day_sales;
  open.status_basis="no_closure";
  Object.assign(s,{count_basis:"registered_partial",unknown:1,inferred_available:1,available:1,rooms:[sold,open],
    unknown_rooms:[e.rooms[2]],listing_source:{company_id:"810",date:day,merchant_path:"/booking/3/bizes/810",
      url:"https://m.place.naver.com/accommodation/810/room?guest=2&checkin=20261205&checkout=20261206"}});
  const g=metrics([e]).groups[0];
  assert.equal(g.unknown,1); assert.equal(g.reserved,1); assert.equal(g.inferred,1);
  assert.equal(g.revenue,null); assert.equal(g.knownRevenue,50000);
  open.item_key=null;open.source_url=s.listing_source.url;
  const weaker=metrics([e]).groups[0];assert.equal(weaker.unknown,2);assert.equal(weaker.inferred,0);
});

test("a booked whole-area offer contributes one sale and one rate while unresolved physical scope keeps occupancy empty", () => {
  const e=make("811",["sold","available"]), [group]=project(e);
  group.sale_unit="exclusive_group";
  const sale=e.result.selected_day_sales;
  sale.physical_scope_unknown=true; sale.scope_hold_rooms=["연결 대기"];
  for(const price of [50000,null]) {
    group.price_amount=price;
    const d=metrics([e]);
    for(const item of [d.groups[0],d.totals]) {
      assert.equal(item.reserved,1);assert.equal(item.capacity,2);assert.equal(item.reservationRate,.5);
      assert.equal(item.occupancyRate,null);assert.equal(item.occupancyCapacity,null);assert.equal(item.revenue,price);
    }
  }
});

test("이력의 부분 추정 객실은 당일 상품 링크를 검증하고 확정된 예약의 단가 소계만 복원한다", () => {
  const prior="2026-12-03",next="2026-12-04",e=make("814",["sold"]);
  const source={company_id:e.company_id,date:prior,merchant_path:"/booking/3/bizes/814",
    url:"https://m.place.naver.com/accommodation/814/room?checkin=20261203&checkout=20261204"};
  const item={item_key:"product:/booking/3/bizes/814/items/500",source_url:"https://m.booking.naver.com/booking/3/bizes/814/items/500?startDate="+prior+"&endDate="+next};
  const s={date:prior,total:3,registered:3,reserved:1,available:1,unknown:1,added:0,inferred_available:1,inferred_items:[item],
    listing_source:source,count_basis:"registered_partial",revenue:null,known_revenue:70000,price_basis:"ledger",priced_reserved:1};
  const read=(update={})=>metrics([e],prior,{historyByKey:{[e.key]:[{date:prior,selected_day_sales:{...s,...update}}]}}).groups[0];
  assert.equal(read().knownRevenue,70000); assert.equal(read().revenue,null);
  for(const change of [{inferred_items:[]},{inferred_items:[{...item,source_url:item.source_url+"&guests=5"}]},
    {inferred_items:[{...item,item_key:"product:/booking/3/bizes/9/items/500"}]}]) assert.equal(read(change).capacity,null);
  for(const x of [{price_basis:"observed"},{priced_reserved:0},{known_revenue:-1}]) assert.equal(read(x).knownRevenue,null);
});
