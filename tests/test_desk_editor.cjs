"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {render, selectedChecks, observation} = require("../app/web/desk-editor.js");

const day = "2026-12-06";
const available = {room:"A", matched:true, availability_state:"available", observed_price_amount:134000,
  price_amount:110000, price_source:"manual"};
const entry = {company_id:"123", key:"123-a", major:"업체", sheet_title:"객실분류", rooms:["A", "B"],
  unit_prices:{A:110000}, price:"", result:{date:day, room_checks:[available]}};

test("업체 원본의 선택일 표시가와 사용자 입력 단가를 구별한다", () => {
  const html = render(entry, null, {day});
  assert.match(html, /134,000원/);
  assert.match(html, /data-desk-room-price[^>]+value="110000"/);
  assert.doesNotMatch(html, /110,000원/);
  assert.match(html, /checkin=20261206&amp;checkout=20261207/);
  assert.equal((html.match(/data-desk-room-name /g) || []).length, 2);
  assert.match(render({...entry, archived:true}, null, {day}), /<fieldset[^>]+disabled/);
});

test("과거·미수집·기존 자료는 당일 방별 예약값 또는 가격으로 표시하지 않는다", () => {
  for (const changed of [{changed:true}, {pending_collection:true}, {review_recollection_pending:true},
      {result:{...entry.result, date:"2026-12-05"}}, {result:{...entry.result, stale:true}}, {result:{...entry.result, superseded:true}}]) {
    const html = render({...entry, ...changed}, null, {day});
    assert.doesNotMatch(html, /134,000원|desk-room-available/);
    assert.match(html, /금액 미확인/);
  }
  assert.equal(selectedChecks({...entry, result:{date:day,room_checks:[available, available]}}, day).get("A"), null);
});

test("매진 근거가 있는 경우만 실제 매진 표기를 사용한다", () => {
  const closed = {matched:true, availability_state:"closed"};
  assert.equal(observation(closed).label, "마감 · 사유 미확인");
  assert.equal(observation({...closed, sale_confirmed:true}).label, "매진 확인");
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
