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

const proof = merchant => ({item_key:'product:/booking/3/bizes/'+merchant+'/items/73',source_checked_at:'2026-11-20T12:00:00',checkin:'2026-11-20'});
const entry = p => ({company_id:'321',catalog_match:{rooms:{A:p}}});
test('업체명은 선택한 날짜의 검증된 판매처로 직접 연결된다', () => {
  const target = new URL(ctx.deskVenueUrl([entry(proof(123))], '2026-12-31'));
  assert.equal(target.origin, 'https://m.booking.naver.com');
  assert.equal(target.pathname,'/booking/3/bizes/123');
  assert.equal(target.searchParams.get('startDate'),'2026-12-31');
  assert.equal(target.searchParams.get('endDate'),'2027-01-01');
});
test('상품 증거가 없거나 판매처가 여러 곳이면 해당 업체의 날짜별 목록을 연다', () => {
  for (const items of [[entry({})],[entry(proof(123)),entry(proof(345))]]) {
    const u=new URL(ctx.deskVenueUrl(items,'2026-12-06'));
    assert.equal(u.hostname,'m.place.naver.com');
    assert.equal(u.pathname,'/accommodation/321/room');
    assert.equal(u.searchParams.get('checkout'),'20261207');
  }
  assert.equal(ctx.deskVenueUrl([{company_id:'invalid'}], '2026-12-06'),'');
});
