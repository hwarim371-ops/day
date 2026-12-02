'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const { test } = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync('app/web/app.js', 'utf8');
function section(first, next) {
  const start = source.indexOf(first);
  return source.slice(start, source.indexOf(next, start));
}
const ctx = vm.createContext({$:() => ({value:'2026-12-01'}), window:{devicePixelRatio:1}});
for (const [first,next] of [
  ['function normal(', 'function status('],
  ['function money(', 'function showView('],
  ['function occupancyEvidence(', 'function renderSummary('],
  ['const historyDay =', 'function editUnitPrice('],
  ['function trendPointKind(', 'function renderCatalog('],
]) vm.runInContext(section(first, next), ctx);

function point(date, changes = {}) {
  return {date, reserved:1, total:2, revenue:50000, occupancy_evidence:'verified', ...changes};
}
function dates(stamps) {
  return Array.from(stamps, stamp => new Date(stamp).toISOString().slice(0, 10));
}
function range(records, days, end) {
  const history = ctx.cleanHistory(records).map(row => ctx.historyValue(row, 'raw'));
  return ctx.historyWindow(history, days, end);
}
function iso(date) {
  return ctx.historyStamp(date);
}

test('calendar window uses selected check-in and keeps leading, interior and trailing dates empty', () => {
  const requested = range([point('2026-11-25'), point('2026-11-29'), point('2026-12-02')],7,'2026-12-01');
  assert.equal(ctx.historyPeriod(requested), '2026-11-25 ~ 2026-12-01');
  assert.deepEqual(Array.from(requested.points, row => row.date), ['2026-11-25','2026-11-29']);
  assert.deepEqual(Array.from(ctx.trendSeries(requested,'rate').gaps, dates), [
    ['2026-11-26','2026-11-28'], ['2026-11-30','2026-12-01'],
  ]);
  const empty = range([point('2026-12-02')],7,'2026-12-01');
  assert.equal(empty.points.length,0);
  assert.deepEqual(Array.from(ctx.trendSeries(empty,'rate').gaps, dates), [['2026-11-25','2026-12-01']]);
  assert.equal(ctx.historyPeriod(range([point('2026-01-01')],3,'2026-01-01')), '2025-12-30 ~ 2026-01-01');
  assert.equal(ctx.historyPeriod(range([point('2024-02-29')],2,'2024-03-01')), '2024-02-29 ~ 2024-03-01');
});

test('only exact and verified full availability displays as one hundred percent', () => {
  assert.equal(ctx.formatOccupancy(199/200), '99.5%');
  assert.equal(ctx.formatOccupancy(2000/2001), '100% 미만');
  assert.equal(ctx.formatOccupancy(1), '100.0%');
  assert.equal(ctx.formatOccupancy(0), '0.0%');
  assert.equal(ctx.formatOccupancy(1/100000), '0.1% 미만');
  assert.equal(ctx.formatOccupancy(null), '-');
  assert.match(ctx.occupancyText(1, 'legacy'), /전체 마감 표시.*예약 근거 미확인/);
  assert.doesNotMatch(ctx.occupancyText(1,'legacy'), /100%/);
  const unknown = ctx.businessValue({rooms:['합성 동'],price_amount:50000,result:{
    status:'확인 필요',date:'2026-12-01',occupancy_evidence:'unknown',
    raw_observation:{closed:1,total:1,confirmed_sold:0}
  }});
  assert.equal(unknown.rate,null);
  assert.equal(unknown.revenue,null);
  assert.equal(ctx.occupancyValueText(unknown),'마감 관측 1/1 · 실제 매진 미확인');
});

test('zero is a chart point, unpriced or invalid dates are gaps, and isolated values are not connected', () => {
  const requested = range([
    point('2026-11-25',{reserved:0,revenue:0}),
    point('2026-11-26',{revenue:null}),
    point('2026-11-27',{revenue:45000}),
    point('2026-11-29',{revenue:35000}),
  ], 7, '2026-12-01');
  const rate = ctx.trendSeries(requested,'rate');
  const revenue = ctx.trendSeries(requested,'revenue');
  assert.equal(rate.values[0].point.rate,0);
  assert.equal(revenue.values[0].point.revenue,0);
  assert.equal(rate.segments.length,2);
  assert.equal(revenue.segments.length,0);
  assert.equal(revenue.gaps.length,3);
  assert.match(ctx.trendPointLabel(requested.points[0],iso('2026-11-25'),'revenue'), /0원/);
  assert.match(ctx.trendPointLabel(requested.points[1],iso('2026-11-26'),'revenue'), /확인값 없음/);
  assert.match(ctx.trendPointLabel(undefined,iso('2026-11-28'),'rate'), /2026-11-28.*정상 수집 기록 없음/);
});

test('unknown and closed are unplotted, legacy full remains separate, and a later unknown cannot replace a verified record', () => {
  const requested = range([
    point('2026-11-25',{reserved:2,total:2,occupancy_evidence:undefined}),
    point('2026-11-26',{occupancy_evidence:'closed'}),
    point('2026-11-27',{occupancy_evidence:'unknown',observation_reason:'선택 날짜의 매진 근거 부족',raw_observation:{closed:2,total:2}}),
    point('2026-11-28'),
    point('2026-11-28',{occupancy_evidence:'unknown'}),
  ],7,'2026-12-01');
  assert.deepEqual(Array.from(ctx.trendSeries(requested,'rate').values, sample => sample.kind), ['legacy','verified']);
  assert.equal(ctx.trendSeries(requested,'rate').segments.length,0);
  assert.match(ctx.trendPointLabel(requested.points[1],iso('2026-11-26'),'rate'), /영업 제외 확인/);
  assert.match(ctx.trendPointLabel(requested.points[2],iso('2026-11-27'),'rate'), /마감 관측 2\/2 · 실제 매진 미확인 · 선택 날짜의 매진 근거 부족/);
  assert.match(ctx.trendPointLabel(requested.points[0],iso('2026-11-25'),'rate'), /전체 마감 표시/);
});

test('company chart breaks lines across partial coverage and shows metric-specific denominators', () => {
  const records = [
    [point('2026-11-27',{reserved:0,total:2,revenue:0}),point('2026-11-28',{revenue:null}),point('2026-11-29')],
    [point('2026-11-28'),point('2026-11-29')],
  ].map(ctx.cleanHistory);
  const group = ctx.groupHistory(records,'raw');
  const requested = ctx.historyWindow(group,7,'2026-12-01');
  assert.deepEqual(Array.from(ctx.trendSeries(requested,'rate').values, sample => sample.kind), ['partial','verified','verified']);
  assert.deepEqual(Array.from(ctx.trendSeries(requested,'revenue').values, sample => sample.kind), ['partial','partial','verified']);
  assert.equal(ctx.trendSeries(requested,'rate').segments.length,1);
  assert.equal(ctx.trendSeries(requested,'revenue').segments.length,0);
  assert.match(ctx.trendPointLabel(group[0],group[0].stamp,'rate'), /마감 0\/2객실.*부분 집계 1\/2분류/);
  assert.match(ctx.trendPointLabel(group[1],group[1].stamp,'revenue'), /부분 집계 1\/2분류/);
});

test('comparable legacy observations have measured segments and a separate missing-day guide', () => {
  const legacy = (date, changes = {}) => point(date,{occupancy_evidence:undefined,...changes});
  const requested = range([
    legacy('2026-11-14'), legacy('2026-11-15'),
    legacy('2026-11-17'), legacy('2026-11-18'),
  ],5,'2026-11-18');
  const model = ctx.trendSeries(requested,'rate');
  assert.deepEqual(Array.from(model.segments, ([a,b,style]) => [a.date,b.date,style]), [
    ['2026-11-14','2026-11-15','legacy'], ['2026-11-17','2026-11-18','legacy'],
  ]);
  assert.deepEqual(Array.from(model.guides, ([a,b]) => [a.date,b.date]), [['2026-11-15','2026-11-17']]);
  assert.deepEqual(Array.from(model.gaps, dates), [['2026-11-16','2026-11-16']]);
  assert.equal(model.values.length,4);
  assert.equal(ctx.trendPointLabel(undefined,iso('2026-11-16'),'rate'),'2026-11-16 · 정상 수집 기록 없음');
});

test('known closure, unknown record, missing metric, or changing capacity blocks a guide', () => {
  const before = point('2026-11-14'), after = point('2026-11-19');
  for (const evidence of ['closed','unknown']) {
    const barrier = point('2026-11-16',{occupancy_evidence:evidence});
    const requested = range([before,barrier,after],6,'2026-11-19');
    assert.equal(ctx.trendSeries(requested,'rate').guides.length,0);
    assert.equal(ctx.trendSeries(requested,'revenue').guides.length,0);
  }
  const unpriced = range([before,point('2026-11-16',{revenue:null}),after],6,'2026-11-19');
  assert.equal(ctx.trendSeries(unpriced,'revenue').guides.length,0);
  const invalid = range([before,point('2026-11-16',{reserved:3,total:2}),after],6,'2026-11-19');
  assert.equal(ctx.trendSeries(invalid,'rate').guides.length,0);
  const changedBasis = range([before,{...after,total:3}],6,'2026-11-19');
  assert.equal(ctx.trendSeries(changedBasis,'rate').guides.length,0);
});

test('company chart only joins consecutive partial observations with the same actual cohort', () => {
  const histories = [
    [point('2026-11-14'),point('2026-11-15'),point('2026-11-19')],
    [point('2026-11-16'),point('2026-11-17')],
  ].map(ctx.cleanHistory);
  const model = ctx.trendSeries(ctx.historyWindow(ctx.groupHistory(histories,'raw'),6,'2026-11-19'),'rate');
  assert.deepEqual(Array.from(model.segments, ([a,b,style]) => [a.date,b.date,style]), [
    ['2026-11-14','2026-11-15','partial'], ['2026-11-16','2026-11-17','partial'],
  ]);
  assert.equal(model.guides.length,0);
});

test('company history retains an attempted unknown category and its reason on a partial day', () => {
  const histories = [
    [point('2026-11-16')],
    [point('2026-11-16',{occupancy_evidence:'unknown',observation_reason:'선택 날짜 확인 실패'})],
  ].map(ctx.cleanHistory);
  const [day] = ctx.groupHistory(histories,'raw');
  assert.equal(day.observed,1);
  assert.equal(day.unknownCount,1);
  assert.match(ctx.trendPointLabel(day,day.stamp,'rate'), /부분 집계 1\/2분류.*수집했으나 미확인 1분류 · 선택 날짜 확인 실패/);
});

test('compact canvas paints an isolated zero and selects the actual missing date under the pointer', () => {
  const calls = [];
  const painter = Object.fromEntries(['scale','fillRect','beginPath','moveTo','lineTo','arc','closePath','fill','stroke','fillText','setLineDash']
    .map(name => [name, (...args) => calls.push([name,...args])]));
  const canvas = {clientWidth:360,getContext() {return painter;},getBoundingClientRect() {return {left:10};}};
  const output = {textContent:''};
  const requested = range([point('2026-11-28',{reserved:0})],7,'2026-12-01');
  ctx.drawTrendChart(canvas,output,requested,'rate','#13734d',true);
  assert.equal(calls.filter(([name]) => name === 'arc').length,1);
  assert.equal(calls.filter(([name]) => name === 'fillRect').length,2);
  assert.match(output.textContent, /2026-11-28.*0\.0%/);
  canvas.onpointermove({clientX:10 + 42 + (348 - 42)*2/6});
  assert.equal(output.textContent, '2026-11-27 · 정상 수집 기록 없음');
  canvas.onkeydown({key:'ArrowRight',preventDefault(){}});
  assert.match(output.textContent, /2026-11-28.*0\.0%/);
  canvas.onkeydown({key:'End',preventDefault(){}});
  assert.equal(output.textContent, '2026-12-01 · 정상 수집 기록 없음');
  canvas.onpointerleave();
  assert.match(output.textContent, /2026-11-28.*0\.0%/);
});
