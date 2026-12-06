const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync('app/web/app.js', 'utf8');
const desk = fs.readFileSync('app/web/desk.js', 'utf8');
const ctx = vm.createContext({URL, URLSearchParams});
vm.runInContext(app.slice(app.indexOf('function historyStamp('),app.indexOf('function cleanHistory(')),ctx);
vm.runInContext(app.slice(app.indexOf('function reviewSourceUrl('),app.indexOf('function renderChanges(')),ctx);
vm.runInContext(desk.slice(0,desk.indexOf('const CampingDesk = ')),ctx);

vm.runInContext(app.slice(app.indexOf('function datedBookingItem('),app.indexOf('function deskCheckedItem(')),ctx);

const proof = merchant => ({item_key:'product:/booking/3/bizes/'+merchant+'/items/73',source_checked_at:'2026-11-20T12:00:00',checkin:'2026-11-20'});
const entry = p => ({company_id:'321',catalog_match:{rooms:{A:p}}});
test('업체명은 선택한 날짜의 검증된 판매처로 직접 연결된다', () => {
  const target = new URL(ctx.deskVenueUrl([entry(proof(123))], '2026-12-31'));
  assert.equal(target.origin, 'https://m.booking.naver.com');
  assert.equal(target.pathname,'/booking/3/bizes/123/items');
  assert.equal(target.searchParams.get('startDate'),'2026-12-31');
  assert.equal(target.searchParams.get('endDate'),'2027-01-01');
  assert.equal(target.searchParams.get('guests'),'2');
  const catalog = new URL(ctx.deskVenueUrl([entry(proof(123))], '2026-12-31',true));
  assert.equal(catalog.pathname,'/booking/3/bizes/123');
  assert.equal(catalog.searchParams.get('startDate'),'2026-12-31');
  assert.equal(catalog.searchParams.get('endDate'),'2027-01-01');
  assert.equal(catalog.searchParams.has('guests'),false);
});
test('상품 증거가 없거나 판매처가 여러 곳이면 해당 업체의 날짜별 목록을 연다', () => {
  for (const items of [[entry({})],[entry(proof(123)),entry(proof(345))]]) {
    const u=new URL(ctx.deskVenueUrl(items,'2026-12-06'));
    assert.equal(u.hostname,'m.place.naver.com');
    assert.equal(u.pathname,'/accommodation/321/room');
    assert.equal(u.searchParams.get('checkout'),'20261207');
    assert.equal(u.searchParams.get('guest'),'2');
  }
  assert.equal(ctx.deskVenueUrl([{company_id:'invalid'}], '2026-12-06'),'');
});

test('첫 AI 원장 검증으로 가야지의 소개 화면과 선택 날짜 예약 목록을 각각 연다', () => {
  const review = {verified:true,source_url:'https://m.booking.naver.com/booking/3/bizes/821297?startDate=2026-12-06&endDate=2026-12-07'};
  const e = {company_id:'1586828588',catalog_review:review};
  assert.equal(ctx.deskVenueUrl([e], '2026-12-06', true),review.source_url);
  const booking = new URL(ctx.deskVenueUrl([e], '2026-12-06'));
  assert.equal(booking.pathname,'/booking/3/bizes/821297/items');
  assert.deepEqual(Object.fromEntries(booking.searchParams),{startDate:'2026-12-06',endDate:'2026-12-07',guests:'2'});
  assert.equal(ctx.deskVenueUrl([{...e,catalog_match:entry(proof(999)).catalog_match}], '2026-12-06', true),'');
});

test('다른 플레이스가 같은 판매처를 가리키거나 분류끼리 충돌하면 단일 상세 원장에서도 업체를 임의로 정하지 않는다', () => {
  const first=entry(proof(123));
  for (const second of [{...entry(proof(123)),company_id:'322'},entry(proof(999))]) {
    ctx.data={entries:[first,second]};
    assert.equal(ctx.deskVenueUrl([first], '2026-12-06', true),'');
    assert.equal(new URL(ctx.deskVenueUrl([first], '2026-12-06')).pathname,'/accommodation/321/room');
  }
  delete ctx.data;
});
test('AI 확인 실패 뒤에도 날짜·상품번호가 일치하는 저장된 개별 관측으로 다른 선택일의 동일 판매처를 연다', () => {
  const card=proof(456), key=card.item_key;
  const e={company_id:'367',catalog_review:{verified:false},result:{date:'2026-11-20',checked_at:card.source_checked_at,
    selected_day_sales:{date:'2026-11-20',rooms:[{item_key:key,source_url:'https://m.booking.naver.com'+key.slice(8)+'?startDate=2026-11-20&endDate=2026-11-21'}]}}};
  const booked=new URL(ctx.deskVenueUrl([e],'2026-12-31'));
  assert.equal(booked.pathname,'/booking/3/bizes/456/items');
  assert.equal(booked.searchParams.get('endDate'),'2027-01-01');
  e.result.selected_day_sales.rooms[0].item_key=proof(123).item_key;
  assert.equal(ctx.deskVenueUrl([e],'2026-12-31',true),'');
});
