"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const app = fs.readFileSync("app/web/app.js","utf8");
global.deskCheckedItem = vm.runInNewContext(app.slice(app.indexOf("function datedBookingItem"), app.indexOf("function savedRoomIdentities")) + "\ndeskCheckedItem;", {URL});
Object.assign(global, require("../app/web/desk-metrics.js"));
const {render, selectedChecks, observation} = require("../app/web/desk-editor.js");

const day = "2026-12-06";
const available = {room:"A", matched:true, identity_item_key:"product:/booking/3/bizes/123/items/456",
  source_url:"https://m.booking.naver.com/booking/3/bizes/123/items/456?startDate=2026-12-06&endDate=2026-12-07", availability_state:"available", observed_price_amount:134000,
  price_amount:110000, price_source:"manual"};
const entry = {company_id:"123", key:"123-a", major:"업체", sheet_title:"객실분류", rooms:["A", "B"],
  unit_prices:{A:110000}, price:"", result:{date:day, room_checks:[available]}};

test("업체 원본의 선택일 표시가와 사용자 입력 단가를 구별한다", () => {
  const html = render(entry, null, {day});
  assert.match(html, /134,000원/);
  assert.match(html, /data-desk-room-price[^>]+value="110000"/);
  assert.match(html, /표시가 134,000원/);
  assert.doesNotMatch(html, /110,000원/);
  assert.match(html, /checkin=20261206&amp;checkout=20261207/);
  assert.equal((html.match(/data-desk-room-name /g) || []).length, 2);
  assert.match(render({...entry, archived:true}, null, {day}), /<fieldset[^>]+disabled/);
});

test("과거·미수집·기존 자료는 당일 방별 예약값 또는 가격으로 표시하지 않는다", () => {
  for (const changed of [{result:{...entry.result,room_checks:[{...available,source_url:available.source_url.replace("2026-12-06","2026-12-08")}] }},
      {result:{...entry.result,room_checks:[{...available,identity_item_key:null}]}}, {changed:true}, {pending_collection:true}, {review_recollection_pending:true},
      {result:{...entry.result, date:"2026-12-05"}}, {result:{...entry.result, stale:true}}, {result:{...entry.result, superseded:true}}]) {
    const html = render({...entry, ...changed}, null, {day});
    assert.doesNotMatch(html, /134,000원|desk-room-available/);
    assert.match(html, /표시가 미확인/);
  }
  assert.equal(selectedChecks({...entry, result:{date:day,room_checks:[available, available]}}, day).get("A"), null);
});

test("확인된 예약마감은 예약 완료로 표시하고 제한·충돌은 구별한다", () => {
  const closed = {matched:true, availability_state:"closed"};
  assert.equal(observation(closed).label, "마감 · 사유 미확인");
  assert.equal(observation({...closed, sale_confirmed:true}).label, "예약 완료");
  assert.equal(observation({...closed, sale_confirmed:true, detail_availability:"conflict"}).label, "표시 충돌");
  assert.equal(observation({...closed, sale_confirmed:true, matched:false}).label, "미확인");
  assert.equal(observation({price_amount:20000,price_source:"manual"}).amount, null);
});

test("재접속한 로컬 편집의 객실·단가·확인과 소스 텍스트를 보존한다", () => {
  const html = render({...entry, sheet_title:'분류 "<확인>"', result:{...entry.result, status:'<script>bad()</script>'}},
    {rooms:'다른 객실\nB', price:"155000", unit_prices:{"다른 객실":"234000"}, removed_confirmed:true}, {day});
  assert.match(html, /data-desk-removal checked/);
  assert.match(html, /value="155000"/);
  assert.match(html, /value="234000"/);
  assert.match(html, /&lt;script&gt;bad\(\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /등록 객실과 수집 근거/);
});

test("빈 객실이나 중복 이름이 있는 초안은 한눈에 보인다", () => {
  const html = render(entry, {rooms:"A\n A ", price:"", unit_prices:{}}, {day});
  assert.match(html, /같은 객실명이 두 번 입력됐습니다/);
  assert.match(render(entry, {rooms:"A\n", price:"", unit_prices:{}}, {day}), /빈 줄을 삭제/);
});

test("구역별 개별 객실은 펼치기를 선택하기 전까지 원장 이름 그대로 보인다", () => {
  const html = render({...entry, room_inventory:[{room:"A", units:["A1","A2"]}]}, null, {day});
  assert.match(html, /A1, A2/);
  assert.match(html, /data-desk-expand-ranges/);
  assert.doesNotMatch(html, /data-desk-room-name[^>]*value="A1"/);
});

test("room names link to their verified item for the chosen night; unverified rooms offer only the operator", () => {
  const next = "2026-12-07", catalog = {rooms:{A:{item_key:available.identity_item_key,checkin:day,source_checked_at:day+"T13:00:00"},
    B:{item_key:"product:/booking/3/bizes/123/items/987",checkin:day,source_checked_at:null}}};
  const html = render({...entry, catalog_match:catalog}, null, {day:next});
  assert.equal((html.match(/data-desk-room-link /g)||[]).length,1);
  assert.match(html,/data-desk-room-link href="https:\/\/m.booking.naver.com\/booking\/3\/bizes\/123\/items\/456\?startDate=2026-12-07&amp;endDate=2026-12-08" target="_blank" rel="noopener noreferrer"/);
  assert.match(html,/data-desk-facility-link .*업체 예약 원본/);
  assert.doesNotMatch(html,/items\/987/);
  assert.equal((html.match(/data-desk-rename /g)||[]).length,2);
  const conflict = render({...entry, catalog_match:{rooms:{A:{...catalog.rooms.A,item_key:"product:/booking/3/bizes/123/items/988"}}}},null,{day});
  assert.doesNotMatch(conflict,/data-desk-room-link /);
  assert.match(render({...entry, company_id:"x", catalog_match:{}},null,{day:next}),/data-desk-read-name[^>]*><span>A<\/span><\/span>/);
});

test("검증된 구역은 각 사이트에만 날짜별 상품을 연결하며 범위를 임의 상품과 연결하지 않는다", () => {
  const names = ["A1", "A2"], item = id => "product:/booking/3/bizes/123/items/" + id;
  const group = {room:"A", checked_at:day + "T11:23:00", checkin:day,
    units:[{unit:"A1",item_key:item(23)},{unit:"A2",item_key:item(24)}]};
  const ranged = {...entry, room_inventory:[{room:"A",units:names}], catalog_group_match:{
    status:"partial", source_checked_at:group.checked_at, groups:[group]}};
  const html = render(ranged, null, {day:"2026-12-31"});
  for (const [index,name] of names.entries()) {
    assert.ok(html.includes('data-desk-unit-link href="https://m.booking.naver.com/booking/3/bizes/123/items/' +
      (23 + index) + '?startDate=2026-12-31&amp;endDate=2027-01-01" target="_blank" rel="noopener noreferrer" aria-label="'+name+' 개별 예약상품 열기">'+name+'</a>'));
  }
  assert.doesNotMatch(html,/data-desk-room-link /);
  assert.match(render(ranged, {rooms:names.join("\n")}, {day}), /data-desk-room-link [^>]+>A1<\/a>/);
  for (const changed of [{status:"unverified"}, {source_checked_at:null}, {groups:[{...group,checkin:"2026-02-30"}]},
      {groups:[{...group,units:[group.units[0],group.units[0]]}]}]) {
    const invalid = {...ranged,catalog_group_match:{...ranged.catalog_group_match,...changed}};
    assert.doesNotMatch(render(invalid,null,{day}),/data-desk-unit-link /);
  }
});

test("날짜 미지정 원장 상품과 최고단가를 선택일 표시가·직접 입력 단가와 구별한다", () => {
  const item=available.identity_item_key, source="https://m.booking.naver.com/booking/3/bizes/123";
  const stored={basis:"catalog_high",min_amount:60000,max_amount:95000,amount:95000,title:"A",source_url:source,checked_at:"2026-12-03T01:23:00Z"};
  const row={room_name:"A",title:"예약상품 A",item_key:item,min_price:60000,max_price:95000,price_evidence:"1박 60,000~95,000원"};
  const review={verified:true,source_url:source,checked_at:stored.checked_at,source_count:2,
    registered_count:2,matched_count:1,priced_count:1,rooms:[row,{room_name:"",title:"다른 상품",item_key:"product:/booking/3/bizes/123/items/89"}]};
  const e={...entry,catalog_review:review,catalog_prices:{[item]:stored}};
  const html=render(e,null,{day});
  assert.match(html,/판매상품 2개 · 등록 객실 2개 · 상품 연결 1개 · 가격 확인 1개/);
  assert.match(html,/AI 기준가 95,000원/); assert.match(html,/60,000–95,000원 · 2026-12-03 10:23/);
  assert.match(html,/원본 표시 · 1박 60,000~95,000원/);
  assert.match(html,/원장 연결 미확인 · 가격 미확인/);
  assert.match(html,/134,000원/);assert.match(html,/data-desk-room-price[^>]+value="110000"/);
  assert.doesNotMatch(html,/체크인 2026-12-03/);
  const grouped=render({...e,catalog_review:{...review,source_inventory_complete:false,unresolved_count:2}},null,{day});
  assert.match(grouped,/실물 수량 미확인 상품 2개/);
  const untrusted=render({...e,catalog_prices:{[item]:{...stored,source_url:source+"4"}}},null,{day});
  assert.doesNotMatch(untrusted,/AI 기준가 95,000원/);
  assert.match(untrusted,/AI 기준가 미확인/);
  const older={...available,price_source:"catalog_high",price_amount:95000,catalog_price:{...stored,item_key:item}};
  const cleared=render({...e,catalog_prices:{},result:{...e.result,room_checks:[older]}},null,{day});
  assert.match(cleared,/선택일 적용 95,000원 · 원장 최고단가/);
  assert.match(cleared,/AI 기준가 미확인/); assert.doesNotMatch(cleared,/<strong>AI 기준가 95,000원/);
  const failed=render({...entry, catalog_review:{...review,verified:false,reason:"상품 목록 미확인",needs_review:true}},null,{day});
  assert.match(failed,/판매상품 원본 미확인/); assert.doesNotMatch(failed,/판매상품 2개|AI 기준가 95,000원/);
});
