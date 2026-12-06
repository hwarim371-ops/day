"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const app = fs.readFileSync("app/web/app.js","utf8");
const helpers = app.slice(app.indexOf("function ledgerUnitPrice"),app.indexOf("function ledgerSummaryRevenue")) + app.slice(app.indexOf("function datedBookingItem"), app.indexOf("function savedRoomIdentities"))
  + app.slice(app.indexOf("function confirmedClosure"), app.indexOf("function rawAvailabilityOnly"))
  + app.slice(app.indexOf("function historyStamp"), app.indexOf("function cleanHistory"));
const metrics = fs.readFileSync("app/web/desk-metrics.js","utf8");
Object.assign(global,vm.runInNewContext(helpers + metrics + "\n({ledgerUnitPrice,deskCheckedItem,deskReservationClearsReview,deskSelectedRooms,datedBookingItem,deskListingEvidence})", {URL}));
const {render, selectedChecks, observation, catalogAction} = require("../app/web/desk-editor.js");

const day = "2026-12-06";
const available = {room:"A", matched:true, identity_item_key:"product:/booking/3/bizes/123/items/456",
  source_url:"https://m.booking.naver.com/booking/3/bizes/123/items/456?startDate=2026-12-06&endDate=2026-12-07", availability_state:"available", observed_price_amount:134000,
  price_amount:110000, price_source:"manual"};
const entry = {company_id:"123", key:"123-a", major:"업체", sheet_title:"객실분류", rooms:["A", "B"],
  unit_prices:{A:110000}, price:"", result:{date:day, room_checks:[available]}};

test("당일 예약 상태와 원장 단가를 표시하고 예약 원본의 가격은 사용하지 않는다", () => {
  const html = render(entry, null, {day});
  assert.doesNotMatch(html, /134,000원/);
  assert.match(html, /data-desk-room-price[^>]+value="110000"/);
  assert.match(html, /수집 시 원장 단가 110,000원/);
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
    assert.match(html, /예약 상태 미확인/);
  }
  assert.equal(selectedChecks({...entry, result:{date:day,room_checks:[available, available]}}, day).get("A"), null);
});

test("확인된 예약마감은 예약 완료로 표시하고 제한·충돌은 구별한다", () => {
  const closed = {matched:true, availability_state:"closed"};
  assert.equal(observation(closed).label, "마감 · 사유 미확인");
  assert.equal(observation({...closed, sale_confirmed:true}).label, "예약 완료");
  assert.equal(observation({...closed, sale_confirmed:true, detail_availability:"conflict"}).label, "표시 충돌");
  assert.equal(observation({...closed, sale_confirmed:true, matched:false}).label, "미확인");
  assert.equal(observation({price_amount:20000,price_source:"manual"}).label, "미확인");
});

test("재접속한 로컬 편집의 객실·단가·확인과 소스 텍스트를 보존한다", () => {
  const html = render({...entry, sheet_title:'분류 "<확인>"', result:{...entry.result, status:'<script>bad()</script>'}},
    {rooms:'다른 객실\nB', price:"155000", unit_prices:{"다른 객실":"234000"}, removed_confirmed:true}, {day});
  assert.match(html, /data-desk-removal checked/);
  assert.match(html, /value="155000"/);
  assert.match(html, /value="234000"/);
  assert.match(html, /분류 &quot;&lt;확인&gt;&quot;/);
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
  assert.doesNotMatch(html,/134,000원/);assert.match(html,/data-desk-room-price[^>]+value="110000"/);
  assert.doesNotMatch(html,/체크인 2026-12-03/);
  const grouped=render({...e,catalog_review:{...review,source_inventory_complete:false,unresolved_count:2}},null,{day});
  assert.match(grouped,/실물 수량 미확인 상품 2개/);
  const untrusted=render({...e,catalog_prices:{[item]:{...stored,source_url:source+"4"}}},null,{day});
  assert.doesNotMatch(untrusted,/AI 기준가 95,000원/);
  assert.match(untrusted,/AI 기준가 미확인/);
  const older={...available,price_source:"catalog_high",price_amount:95000,catalog_price:{...stored,item_key:item}};
  const cleared=render({...e,catalog_prices:{},result:{...e.result,room_checks:[older]}},null,{day});
  assert.match(cleared,/수집 시 원장 단가 95,000원 · AI 원장 최고가/);
  assert.match(cleared,/AI 기준가 미확인/); assert.doesNotMatch(cleared,/<strong>AI 기준가 95,000원/);
  const failed=render({...entry, catalog_review:{...review,verified:false,reason:"상품 목록 미확인",needs_review:true}},null,{day});
  assert.match(failed,/등록할 객실이 바뀌었는지/); assert.doesNotMatch(failed,/판매상품 2개|AI 기준가 95,000원/);
});

const reviewRetry = {verified:false,source_count:null,unresolved_count:null,matched_count:0,priced_count:0,rooms:[],
  registered_count:2,reason:"예약 사이트가 날짜가 지정된 주소로 이동함",needs_review:true};
const matchedCatalog = {status:"matched",matched:2,expected:2,rooms:Object.fromEntries(["A","B"].map((name,i) => [name,{
  item_key:"product:/booking/3/bizes/123/items/" + (456+i), source_checked_at:day+"T03:25:00Z"
}]))};
const manualRoster = {...entry, catalog_review:reviewRetry,catalog_match:matchedCatalog,unit_prices:{A:250000,B:250000}};

test("입력 완료된 객실별·공통 단가는 AI 재시도만으로 사용자 점검에 올리지 않는다", () => {
  for (const sample of [manualRoster, {...manualRoster,unit_prices:{},price_policy:{mode:"manual"},price_amount:120000},
      {...manualRoster,room_authority:"manual",catalog_match:{}},
      {...manualRoster,review_recollection_pending:true,review_recollection_attempted:true}]) {
    assert.equal(catalogAction(sample),null);
    assert.doesNotMatch(render(sample,null,{day}), /data-desk-catalog-summary|판매상품 원본 미확인|원장 점검 사유/);
  }
  assert.equal(catalogAction({...entry,catalog_review:{...reviewRetry,user_action_required:false}}),null);
  assert.ok(catalogAction({...manualRoster,catalog_review:{...reviewRetry,user_action_required:true}}));
});

test("실제 객실 변경과 비어 있는 단가는 원장 편집에서 조치를 안내한다", () => {
  const shared={...manualRoster,price_policy:{mode:"auto_max"},price_amount:250000,unit_prices:{A:250000}};
  assert.equal(catalogAction(shared).label,"객실 단가 1개 확인");
  assert.match(render(shared,null,{day}),/객실별 단가를 확인해 입력/);
  assert.ok(catalogAction({...manualRoster,catalog_review:{...reviewRetry,reason:"판매 업체 번호 충돌"}}));
  assert.ok(catalogAction({...manualRoster,proposal:{added:["C"]}}));
  assert.ok(catalogAction({...manualRoster,room_inventory:[{room:"A",units:["A1"]}]}));
  assert.equal(catalogAction({...manualRoster,result:{...entry.result,group_offer_reviews:{A:"수량 미확인"}}}).label,"통대관");
  assert.ok(catalogAction({...manualRoster,catalog_match:{...matchedCatalog,rooms:{A:matchedCatalog.rooms.A,B:matchedCatalog.rooms.A}}}));
  assert.equal(catalogAction({...manualRoster,review_recollection_pending:true}).label,"저장한 객실 재수집");
});
test("같은 업체의 현재 전 객실을 확인하고 원본 가격만 미표시인 경우에는 직접 단가를 쓴다", () => {
  const products=["A","B"].map(name=>({title:name,room_name:name,item_key:matchedCatalog.rooms[name].item_key}));
  const review={...reviewRetry,verified:true,source_count:2,source_inventory_complete:true,inventory_verified:true,
    source_url:"https://m.booking.naver.com/booking/3/bizes/123",unresolved_count:0,matched_count:2,reason:"이번 원본 표시 단가 미확인 2개",rooms:products};
  assert.equal(catalogAction({...manualRoster,catalog_review:review}),null);
  for (const changes of [{source_url:review.source_url+"4"}, {source_url:review.source_url+"?startDate=2026-12-06"},
      {rooms:[products[0],products[0]]},{unresolved_count:1},{reason:"새 상품 1개"}]) {
    assert.ok(catalogAction({...manualRoster,catalog_review:{...review,...changes}}));
  }
});

test("이름과 상품 ID가 일치할 때만 저장된 공식 최고 단가를 적용하고 식별 충돌은 수동 원장에도 알린다", () => {
  const a=matchedCatalog.rooms.A.item_key, b=matchedCatalog.rooms.B.item_key, merchant="/booking/3/bizes/123";
  const price={basis:"catalog_high",amount:95000,min_amount:85000,max_amount:95000,
    title:"B",source_url:"https://booking.naver.com"+merchant,merchant_path:merchant,checked_at:"2020-11-01T23:00:00+09:00"};
  const sample={...manualRoster,unit_prices:{A:110000},catalog_prices:{[b]:price}};
  assert.equal(catalogAction(sample),null);
  for (const changes of [{amount:60000}, {source_url:price.source_url+"9"}, {source_url:price.source_url+"?startDate=2026-12-06"},
      {merchant_path:merchant+"9"}, {checked_at:"2090-01-01T00:00:00+09:00"}, {checked_at:"2020-11-01T23:00:00"}, {basis:"selected_date"}]) {
    assert.equal(catalogAction({...sample,catalog_prices:{[b]:{...price,...changes}}}).label,"객실 단가 1개 확인");
  }
  const collision={...manualRoster,room_authority:"manual",result:{room_checks:[{room:"B",identity_item_key:a}]}};
  assert.equal(catalogAction(collision).label,"객실 상품 연결 확인");
  assert.ok(catalogAction({...sample,catalog_match:null,room_authority:"manual",
    result:{room_checks:[{room:"B",identity_item_key:b}]}}));
});

test("수정 후 같은 원장을 재수집한 날에는 확인된 개별 자리만 먼저 보이고 편집에는 모든 객실이 남는다", () => {
  const room = (name, id, changes={}) => ({...available, room:name, identity_item_key:available.identity_item_key.replace("456",id),
    source_url:available.source_url.replace("456",id), sale_confirmed:false, ...changes});
  const sample = {...entry, rooms:["B5","품은 C","통대관 A","재고 미확인"], pending_collection:true,
    changed:true, review_recollection_pending:true, review_recollection_attempted:true,
    result:{...entry.result, checked_at:day + "T11:20:00", stale:true, inventory_verified:false,
      group_offer_reviews:{"통대관 A":"실물 수량 미확인"},
      room_checks:[room("B5","10"),room("품은 C","20",{availability_state:"closed",sale_confirmed:true,
        price_amount:50000, observed_price_amount:null,observed_price_issue:"closed_hidden"}),
        room("재고 미확인","40",{availability_state:"unavailable"})],
      group_offer_checks:[room("통대관 A","30")]}};
  const [live,ledger] = render(sample,null,{day}).split('<details class="desk-registered-editor"');
  assert.equal((live.match(/data-desk-live-room /g) || []).length,2);
  assert.match(live,/예약 완료 <b>1개<\/b> \/ 등록 사이트 <b>2개<\/b> · 가동률 <b>50%<\/b> · 예약 가능 <b>1개/);
  assert.match(live,/50,000원<small>직접 입력<\/small><\/td><td>50,000원/);
  assert.match(live,/통대관 A/); assert.doesNotMatch(live,/재고 미확인|data-desk-room-name|data-desk-remove/);
  assert.equal((ledger.match(/data-desk-room-name /g) || []).length,4);
  assert.match(ledger,/대관 상품 예약 가능/); assert.match(ledger,/한 팀이 구역 전체를 써요/);
  assert.doesNotMatch(ledger,/^ open/);
  assert.match(render(sample,{rooms:sample.rooms.join("\n")},{day}),/class="desk-registered-editor" open>/);
  const notYet = render({...sample, review_recollection_attempted:false},null,{day}).split('<details class="desk-registered-editor"')[0];
  assert.doesNotMatch(notYet,/data-desk-live-room/);
});

test("미등록 상품은 등록 사이트 예약률과 편집 목록에 포함하지 않는다", () => {
  const added={room:"새 자리",item_key:available.identity_item_key.replace("456","900"),source_url:available.source_url.replace("456","900"),
    availability_state:"available",sale_confirmed:false,registered:false,price_source:"selected_date",price_amount:40000};
  const saved={...entry,result:{...entry.result,checked_at:day+"T12:00:00",
    selected_day_sales:{date:day,total:1,available:1,reserved:0,added:1,registered:0,revenue:0,priced_reserved:0,rooms:[added]}}};
  const [live,ledger]=render(saved,null,{day}).split('<details class="desk-registered-editor"');
  assert.doesNotMatch(live,/새 자리<\/a>|원장 미등록/); assert.doesNotMatch(live,/40,000원/);
  assert.doesNotMatch(live,/data-desk-room-name|>A<\/a>/);
  assert.doesNotMatch(ledger,/새 자리|기존 이름 \d개가 목록에서 빠지는/);
  assert.equal((ledger.match(/data-desk-room-name /g)||[]).length,2);
  const wrongDay={...saved,result:{...saved.result,selected_day_sales:{...saved.result.selected_day_sales,date:"2026-12-04"}}};
  assert.doesNotMatch(render(wrongDay,null,{day}).split('<details class="desk-registered-editor"')[0],/새 자리/);
});

test("canonical ledger warning stays actionable on mixed rooms and an exclusive offer", () => {
  const review={...reviewRetry,user_action_required:true}, sample={...manualRoster,catalog_review:review,
    result:{...manualRoster.result,group_offer_reviews:{A:"통대관"}}};
  assert.equal(catalogAction(sample).label,"통대관");
  assert.match(catalogAction({...sample,unit_prices:{A:250000}}).label,/단가/);
  assert.match(catalogAction({...sample,changed:true}).label,/재수집/);
  assert.ok(catalogAction({...sample,result:{...sample.result,status:"상품 중복"}}));
  assert.equal(catalogAction({...sample,catalog_review:{...review,user_action_required:false}}),null);
});

test("원장 점검의 묶음상품 예외는 업체·날짜·상품 목록·원장 단가를 모두 확인했을 때만 적용한다", () => {
  const source={company_id:"123",date:day,merchant_path:"/booking/3/bizes/123",
    url:"https://m.place.naver.com/accommodation/123/room?checkin=20261206&checkout=20261207"};
  const offer={room:"A",item_key:available.identity_item_key,date:day,source_url:available.source_url,
    checked_at:day+"T13:10:00",listing_url:source.url,price_amount:250000,price_source:"manual",
    structure:"one_sale_product",product_count:1,physical_count:null,counted:false,overlaps_registered:[],availability_state:"no_closure"};
  const e={...manualRoster,room_inventory:[{room:"A",units:["A-1","A-2"]}],
    result:{...entry.result,checked_at:offer.checked_at,selected_day_sales:{listing_source:source},grouped_sale_products:[offer]}};
  assert.equal(catalogAction(e),null);
  assert.match(render(e,null,{day}),/묶음 판매 · 원장 단가 250,000원 · 조회 2026-12-06 13:10/);
  for (const fields of [{item_key:offer.item_key+"0"},{source_url:offer.source_url.replace("2026-12-06","2026-12-05")},
      {listing_url:source.url+"#other"},{checked_at:day+"T11:00:00"},{overlaps_registered:["B"]},{physical_count:2},{product_count:2}]) {
    assert.ok(catalogAction({...e,result:{...e.result,grouped_sale_products:[{...offer,...fields}]}}));
  }
  assert.match(catalogAction({...e,unit_prices:{A:250000}}).label,/단가/);
  assert.ok(catalogAction({...e,catalog_review:{...reviewRetry,user_action_required:true}}));
});

test("판매 목록과 원장에 있는 통대관 예약 1건은 판매 표에서 한 번 집계된다", () => {
  const key=available.identity_item_key, booked={...available,item_key:key,registered:true,
    sale_confirmed:true,availability_state:"closed",sale_unit:"exclusive_group"};
  const offer={room:"A",item_key:key,date:day,checked_at:day+"T17:10:00",source_url:available.source_url,state:"closed",
    sale_confirmed:true,counted:true,rate_source:"manual",rate_amount:110000};
  const e={...entry,rooms:["A"],result:{...entry.result,checked_at:offer.checked_at,exclusive_offers:[offer],
    selected_day_sales:{date:day,total:1,registered:1,reserved:1,available:0,unknown:0,added:0,rooms:[booked]}}};
  const [live,ledger]=render(e,null,{day}).split('<details class="desk-registered-editor"');
  assert.equal((live.match(/data-desk-live-room /g)||[]).length,1);
  assert.match(live,/통대관 · 한 팀 예약/); assert.doesNotMatch(live,/별도 판매 상품/);
  assert.match(live,/예약 완료 <b>1개/);
  assert.match(ledger,/예약마감/); assert.match(ledger,/통대관 · 원장 단가 110,000원/);
});
