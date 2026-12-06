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
      availability_state:state === 'sold' ? 'closed' : state, sale_confirmed:state === 'sold'};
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

test('held category masks only the incomplete company, price does not erase a distinct reservation proof', () => {
  const a = make('71',['sold','available']), b = make('71',['available']), c = make('82',['available']);
  b.result.status = '금액 미확인'; b.result.counting_eligible = b.result.pricing_verified = false;
  let result = metrics([a,b,c]);
  assert.equal(result.groups[0].reservationRate,1/3);
  assert.equal(result.groups[0].occupancyRate,null);
  assert.equal(result.groups[0].revenue,null);
  assert.equal(result.totals.occupancyRate,0); assert.equal(result.totals.occupancyCompanies,1);
  b.result.room_checks[0].availability_state = 'unknown';
  result = metrics([a,b,c]);
  assert.equal(result.groups[0].reservationRate,null);
  assert.equal(result.totals.reservationCompanies,1);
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
  assert.equal(result.groups[0].occupancyCapacity,1);
  assert.equal(result.groups[0].revenue,150000);
  assert.equal(metrics([c]).totals.occupancyRate,null);
  assert.equal(metrics([c]).totals.revenue,0);
  assert.equal(metrics([c],day,{mode:'raw'}).totals.revenue,150000);
});

test('selected-night history uses the latest saved outcome; no fallback over a failed fresh observation or a legacy count', () => {
  const a = make('71',['available']), prior='2026-12-03';
  const good = {date:prior, reserved:1, total:3, revenue:175000, occupancy_evidence:'verified'};
  let result = metrics([a], prior, {historyByKey:{[a.key]:[good]}});
  assert.equal(result.totals.occupancyRate,1/3);
  assert.equal(result.totals.revenue,175000);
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
