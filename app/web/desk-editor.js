/* Inline editor. The parent owns draft storage and the single explicit submission. */
"use strict";
var BookingDeskEditor = (() => {
  const escape = value => String(value ?? "").replace(/[&<>"']/g, ch =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[ch]);
  const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj || {}, key);
  const normalize = name => name.trim().normalize("NFC").replace(/[\s\u200b]/g, "").toLowerCase();
  const fieldLabels = {major:"업체명 · 대분류", sheet_title:"객실 분류명", region:"지역"};

  function currentForm(entry, draft) {
    const initial = typeof BookingDeskDrafts !== "undefined" ? BookingDeskDrafts.initial(entry)
      : {rooms:(entry.rooms || []).join("\n"), price:entry.price_policy?.mode === "auto_max" ? "" :
          (entry.price_amount || entry.price || ""), unit_prices:entry.unit_prices || {}};
    return {...initial, ...draft};
  }
  function roomLines(form) {
    const text = String(form.rooms ?? "");
    if (Array.isArray(form.room_rows) && form.room_rows.every(row =>
        row && typeof row.name === "string" && typeof row.price === "string") &&
        form.room_rows.map(row => row.name).join("\n") === text) return form.room_rows;
    return text.split(/\r?\n/).map(name => ({
      name, price:own(form.unit_prices, name.trim()) ? String(form.unit_prices[name.trim()]) : ""
    }));
  }
  function sameDate(entry, day) {
    const r = entry.result;
    if (!r || r.date !== day || r.superseded || r.legacy || entry.archived) return false;
    // The server marks a retry only when the saved revision, room rules, parser
    // and pending edit token all match. Its group can still await review.
    if (entry.review_recollection_pending && entry.review_recollection_attempted === true && r.checked_at) return true;
    const restored = r?.parser_stale_only && r.booking_labels_revalidated === true && r.reservation_fact;
    return (!r.stale || restored) && !entry.changed && !entry.pending_collection && !entry.review_recollection_pending;
  }
  function selectedChecks(entry, day) {
    if (!sameDate(entry, day)) return new Map();
    const checks = new Map();
    const date = new Date(day + "T00:00:00Z");
    if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0,10) !== day) return checks;
    date.setUTCDate(date.getUTCDate() + 1);
    const next = date.toISOString().slice(0,10);
    const names = new Set(entry.rooms || []), assigned = new Map();
    const r = entry.result;
    const groupChecks = (r.group_offer_checks || []).filter(c => own(r.group_offer_reviews,c?.room) || own(r.excluded_group_offers,c?.room));
    for (const c of [...(r.room_checks || []), ...groupChecks]) {
      if (!names.has(c?.room)) continue;
      const sameProduct = deskCheckedItem(entry, c, day, next);
      const observation = sameProduct && c.matched === true ? c : null;
      const previous = observation && assigned.get(sameProduct);
      if (previous) checks.set(previous, null);
      checks.set(c.room, previous || checks.has(c.room) ? null : observation);
      if (observation) assigned.set(sameProduct,c.room);
    }
    return checks;
  }
  function shownChecks(entry, day, category) {
    const checks = selectedChecks(entry,day);
    const rows = category?.confirmedRooms ?? (typeof deskSelectedRooms === "function" ? deskSelectedRooms(entry,day) : null);
    if (rows) {
      for (const row of rows) {
        if (row.availability_state !== "unknown") checks.set(row.room, {...row, matched:true, identity_item_key:row.item_key});
        else if (!checks.get(row.room)) checks.set(row.room,null);
      }
    }
    return checks;
  }
  function observation(check) {
    if (!check) return {label:"미확인", tone:"unknown", note:""};
    let label = "미확인", tone = "unknown";
    if (check.matched === true && check.detail_availability === "conflict") { label = "표시 충돌"; tone = "conflict"; }
    else if (check.matched === true && (check.detail_availability === "restricted" || check.availability_state === "unavailable")) { label = "운영 제한"; tone = "held"; }
    else if (check.matched === true && check.availability_state === "available") {
      if (check.sale_confirmed === true) { label = "표시 충돌"; tone = "conflict"; }
      else { label = "예약 가능"; tone = "available"; }
    }
    else if (check.matched === true && check.availability_state === "closed") {
      if (check.sale_confirmed === true) { label = "예약 완료"; tone = "confirmed"; }
      else { label = "마감 · 사유 미확인"; tone = "review"; }
    }
    return {label, tone, note:check.status_basis === "no_closure" ? "선택일 원본에 예약마감 표시 없음" : check.issue || ""};
  }
  function roomBadge(status, label = status.label) {
    return `<span class="desk-status desk-room-${status.tone}" data-state="${status.tone}" title="${escape(status.note || label)}"><span class="desk-status-mark" aria-hidden="true"></span>${escape(label)}</span>`;
  }
  function sourceUrl(entry, day) {
    if (!/^\d+$/.test(entry.company_id)) return "";
    const url = new URL("https:\x2f\x2fm.place.naver.com/accommodation/" + entry.company_id + "/room");
    if (/^\d{4}-\d\d-\d\d$/.test(day)) {
      const next = new Date(day + "T00:00:00Z");
      if (Number.isFinite(next.getTime())) {
        next.setUTCDate(next.getUTCDate() + 1);
        url.search = new URLSearchParams({entry:"pll", businessCategory:"camping", level:"top", guest:"2",
          checkin:day.replaceAll("-", ""), checkout:next.toISOString().slice(0, 10).replaceAll("-", "")});
      }
    }
    return url.href;
  }
  function nextNight(day) {
    const date = new Date(day + "T00:00:00Z");
    if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0,10) !== day) return "";
    date.setUTCDate(date.getUTCDate() + 1);
    return date.toISOString().slice(0,10);
  }
  function productUrl(item, day, next) {
    const product = /^product:(\/booking\/\d+\/bizes\/\d+\/items\/\d+)$/.exec(item || "");
    if (!product || !next) return "";
    const url = new URL("https://m.booking.naver.com" + product[1]);
    url.search = new URLSearchParams({startDate:day, endDate:next});
    return url.href;
  }
  function rangeProducts(entry, ranges) {
    const catalog = entry.catalog_group_match;
    const byName = new Map();
    if (!catalog?.source_checked_at || !["matched","partial"].includes(catalog.status)) return byName;
    for (const group of catalog.groups || []) {
      const names = ranges.get(group.room);
      const units = group.units;
      if (!entry.rooms?.includes(group.room) || !names || !group.checked_at || !nextNight(group.checkin)
          || !Array.isArray(units) || units.length !== names.length
          || new Set(units.map(u => u?.item_key)).size !== units.length
          || !names.every(name => units.filter(u => u?.unit === name).length === 1)) continue;
      for (const unit of units) {
        byName.set(unit.unit, byName.has(unit.unit) ? null : unit.item_key);
      }
    }
    return byName;
  }
  function productAnchor(name, url, attribute) {
    return `<a ${attribute} href="${escape(url)}" target="_blank" rel="noopener noreferrer" aria-label="${escape(name)} 개별 예약상품 열기">${escape(name)}</a>`;
  }
  function catalogRoom(entry, name) {
    const review = entry.catalog_review;
    if (!name || review?.verified !== true || !Array.isArray(review.rooms)) return null;
    const rows = review.rooms.filter(row => row?.room_name === name);
    return rows.length === 1 ? rows[0] : null;
  }
  function safeCatalogUrl(value, item) {
    try {
      const url = new URL(value);
      if (url.protocol !== "https:" || url.username || url.password || url.port
          || !["booking.naver.com","m.booking.naver.com","m.place.naver.com"].includes(url.hostname)) return "";
      if (item) {
        const product = String(item).replace(/^product:/, "");
        if (!["booking.naver.com","m.booking.naver.com"].includes(url.hostname) ||
            ![product, product.replace(/\/items\/\d+$/, ""), product.replace(/\/\d+$/, "")].includes(url.pathname.replace(/\/$/,""))) return "";
      }
      return url.href;
    } catch {return "";}
  }
  function catalogStamp(value) {
    if (typeof value !== "string") return "";
    const simple = /^(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)(?::\d\d(?:\.\d+)?)?$/.exec(value);
    if (simple) return simple[1] + " " + simple[2];
    const time = new Date(value);
    if (!Number.isFinite(time.getTime()) || !/(Z|[+-]\d\d:\d\d)$/.test(value)) return "";
    return new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Seoul",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"}).format(time);
  }
  // Older saved snapshots contain the source retry flag only. Match the owner's
  // state projection in booking_catalog_review.py until the snapshot is refreshed.
  const catalogRetryReasons = new Set([
    "달력 또는 예약 날짜 입력에 실제 선택 날짜가 표시됨", "예약 사이트가 날짜가 지정된 주소로 이동함",
    "공식 예약 목록에서 상품 번호가 연결된 카드를 찾지 못함", "상품 번호가 연결된 객실 카드를 찾지 못함",
    "예약 상품 목록의 날짜·재고 필터 미확인", "기본 목록에 선택 날짜·예약 재고 또는 객실 필터가 적용됨",
    "예약 화면에 체크인·체크아웃 기간이 선택됨", "선택 날짜의 운영·예약 접수 안내가 표시됨",
    "전체 상품 이외의 분류 필터가 선택됨", "상품 카드에 예약 가능·마감·잔여 수량이 표시됨",
    "날짜를 바꾸자 업체 소개의 상품 목록이 달라짐", "표시된 공식 예약 상품 링크가 없음",
    "상품 목록의 로딩 또는 펼치기가 끝나지 않음", "스크롤 후 상품 목록의 끝을 확인하지 못함",
    "목록을 스크롤하는 중 이전 상품이 사라져 전체 상품 번호 대조 불가", "스크롤 조회 한도 내에 상품 목록의 끝이 안정되지 않음",
    "전체 객실 페이지 끝을 확인할 수 없음", "전체 객실 목록 또는 다음 페이지 확인 필요",
    "소개 상품 확인 시간 한도에 도달함", "다른 날짜의 소개 상품을 대조할 시간 한도에 도달함",
    "업체 소개의 독립된 상품 목록과 조회 주소를 확인하지 못함", "상품 카드가 전체 숙박 상품 목록인지 확인할 수 없음",
    "화면에 나온 상품이 업체의 전체 객실 목록인지 확인 필요", "네이버 접근 제한: 기본 목록 확인을 중단합니다."
  ]);
  const rosterProduct = /^product:(\/booking\/\d+\/bizes\/\d+)\/items\/\d+$/;
  const nonempty = value => typeof value === "object" && value !== null ? Object.keys(value).length > 0 : !!value;
  function catalogRoomIds(entry, review, rooms, grouped) {
    const ids = new Map(rooms.map(name => [name,new Set()])), witnessed = new Map();
    const remember = (name,id) => {
      if (ids.has(name)) {ids.get(name).add(id); witnessed.set(name,id);}
    };
    for (const [name,id] of grouped || []) remember(name,id);
    for (const [name,row] of Object.entries(entry.catalog_match?.rooms || {})) {
      if (typeof row?.source_checked_at === "string" && row.source_checked_at.includes("T") && Number.isFinite(Date.parse(row.source_checked_at)))
        remember(name,row.item_key);
    }
    if (review.verified === true && Array.isArray(review.rooms)) {
      for (const row of review.rooms) if (row) remember(row.room_name,row.item_key);
    }
    for (const row of entry.result?.room_checks || []) {
      const found = ids.get(row?.room);
      for (const key of [row?.identity_item_key, row?.catalog_price?.item_key]) if (key != null) found?.add(key);
    }
    const all = [...ids.values()], keys = all.flatMap(values => [...values]);
    if (all.some(values => values.size > 1) || new Set(keys).size !== keys.length || !keys.every(id => rosterProduct.test(id))
        || new Set(keys.map(id => rosterProduct.exec(id)[1])).size > 1) return null;
    return witnessed;
  }
  function catalogMerchant(source) {
    try {
      const url = new URL(source);
      if (!["https://booking.naver.com", "https://m.booking.naver.com"].includes(url.origin) || url.username || url.password || url.hash) return "";
      const options = {lang:["ko","en"], theme:["place"], area:["pll"], tab:["items","rooms","details"]};
      for (const [key,val] of url.searchParams) {
        if (url.searchParams.getAll(key).length !== 1 || !(key === "page" ? /^[1-9]\d{0,4}$/.test(val) : own(options,key) && options[key].includes(val))) return "";
      }
      return /^(\/booking\/\d+\/bizes\/\d+)(?:\/items)?\/?$/.exec(url.pathname)?.[1] || "";
    } catch { return ""; }
  }
  function verifiedCatalogAmount(record, id, today) {
    const merchant = rosterProduct.exec(id)?.[1];
    if (!merchant || !record || record.basis !== "catalog_high" || !Number.isSafeInteger(record.min_amount) || record.min_amount <= 0
        || !Number.isSafeInteger(record.amount) || record.amount !== record.max_amount || record.min_amount > record.amount || record.amount > 100000000
        || typeof record.title !== "string" || !record.title.trim() || catalogMerchant(record.source_url) !== merchant
        || (own(record,"merchant_path") && record.merchant_path !== merchant)
        || !/(?:Z|[+-]\d\d:\d\d)$/.test(record.checked_at || "") || !Number.isFinite(Date.parse(record.checked_at))) return false;
    const kstDay = ms => new Date(ms+9*60*60*1000).toISOString().slice(0,10);
    return kstDay(Date.parse(record.checked_at)) <= (today || kstDay(Date.now()));
  }
  function missingRates(entry, rooms, ids) {
    const common = entry.price_policy?.mode === "manual" ? entry.price_amount : null;
    return rooms.filter(name => {
      const amount = own(entry.unit_prices, name) ? entry.unit_prices[name] : common;
      if (Number.isSafeInteger(amount) && amount > 0 && amount <= 100000000) return false;
      const key = ids?.get(name);
      return !verifiedCatalogAmount(entry.catalog_prices?.[key],key,typeof data !== "undefined" ? data?.today : null);
    });
  }
  function retryOnlyCatalog(review, rooms) {
    if (review.verified === false) return catalogRetryReasons.has(review.reason)
      && review.source_count == null && review.unresolved_count == null && review.matched_count === 0
      && review.priced_count === 0 && Array.isArray(review.rooms) && !review.rooms.length;
    const n = rooms.length;
    if (review.verified !== true || review.inventory_verified !== true || review.source_inventory_complete !== true
        || review.unresolved_count !== 0 || review.matched_count !== n || !Number.isSafeInteger(review.priced_count)
        || review.priced_count < 0 || review.priced_count >= n || review.reason !== `이번 원본 표시 단가 미확인 ${n-review.priced_count}개`
        || !Array.isArray(review.rooms) || review.rooms.length !== n) return false;
    const merchant = catalogMerchant(review.source_url);
    const products = review.rooms;
    return !!merchant && products.every(p => rooms.includes(p?.room_name) && rosterProduct.exec(p.item_key)?.[1] === merchant)
      && new Set(products.map(p => p.room_name)).size === n && new Set(products.map(p => p.item_key)).size === n;
  }
  function reviewNote(entry, category, day) {
    const r = entry.result || {};
    if (!sameDate(entry,day)) return null;
    if (r.status?.startsWith("오류") || entry.proposal?.error)
      return {label:"접속 실패", detail:"예약 페이지를 열지 못했습니다. 다음 수집 때 다시 확인합니다."};
    if (category?.unknown > 0 || category?.partial)
      return {label:"목록 누락", detail:"당일 예약 목록에서 확인한 객실만 집계했습니다."};
    const groups = (entry.room_inventory || []).filter(g => g?.units?.length > 1);
    const grouped = r.grouped_sale_products || [];
    const overlap = grouped.find(offer => offer.overlaps_registered?.length);
    if (overlap) {
      const separate = overlap.overlaps_registered.join(", ");
      return {label:"묶음 판매", detail:separate + "은 단독으로도 판매합니다. 묶음 상품만으로 나머지 객실의 예약 여부를 알 수 없습니다.", neutral:true};
    }
    if (groups.length) {
      const name = groups[0].room;
      return {label:"묶음 판매", detail:name + " 상품을 객실별로 따로 예약할 수 있는지 확인해 주세요."};
    }
    if (grouped.length) return {label:"묶음 판매", detail:"함께 판매하는 상품은 따로 표시하고 개별 객실 집계에서 제외했습니다.", informational:true};
    if (r.exclusive_offers?.length || Object.keys(r.group_offer_reviews || {}).length)
      return {label:"통대관", detail:"한 팀이 구역 전체를 써요. 따로 수정할 필요가 없습니다.", informational:true};
    if (r.status !== "정상" && (r.missing || r.collection_review)) {
      return {label:"목록 누락", detail:"당일 예약 목록에서 확인한 객실만 집계했습니다."};
    }
    return null;
  }
  function groupedCatalogIds(entry, rooms) {
    const groups = entry.room_inventory || [], ids = new Map();
    if (!groups.length) return ids;
    const r = entry.result || {}, day = r.date, next = nextNight(day), source = r.selected_day_sales?.listing_source;
    if (!next || !sameDate(entry,day) || !catalogStamp(r.checked_at) || !deskListingEvidence(source,entry,day,next)) return null;
    for (const group of groups) {
      if (!group || !rooms.includes(group.room) || ids.has(group.room) || !Array.isArray(group.units) ||
          group.units.length < 2 || !group.units.every(name => typeof name === "string" && normalize(name))) return null;
      const offers = (r.grouped_sale_products || []).filter(offer => offer?.room === group.room);
      const offer = offers[0];
      if (offers.length !== 1 || offer.date !== day || offer.checked_at !== r.checked_at || offer.listing_url !== source.url ||
          !offer.item_key || rosterProduct.exec(offer.item_key)?.[1] !== source.merchant_path ||
          datedBookingItem(offer.source_url,day,next) !== offer.item_key || offer.structure !== "one_sale_product" ||
          offer.product_count !== 1 || offer.physical_count !== null || offer.counted !== false) return null;
      const members = new Set(group.units.map(normalize));
      const overlap = rooms.filter(name => members.has(normalize(name)));
      if (!Array.isArray(offer.overlaps_registered) || offer.overlaps_registered.length !== overlap.length ||
          !overlap.every((name,index) => name === offer.overlaps_registered[index])) return null;
      ids.set(group.room,offer.item_key);
    }
    return ids;
  }
  function catalogAction(entry) {
    const review = entry.catalog_review;
    if (!review || (review.user_action_required ?? review.needs_review) !== true) return null;
    const rooms = Array.isArray(entry.rooms) ? entry.rooms : [], result = entry.result || {}, proposal = entry.proposal || {};
    const validNames = rooms.length > 0 && rooms.every(name => typeof name === "string" && normalize(name))
      && new Set(rooms.map(normalize)).size === rooms.length;
    const pending = (entry.changed || entry.review_recollection_pending || entry.pending_collection)
      && !(entry.review_recollection_attempted || entry.review_identity_attempted);
    const changed = ["changed","added","removed","review","manual_new","manual_new_review","verified_change"].some(key => nonempty(proposal[key]));
    const grouped = groupedCatalogIds(entry,rooms);
    const units = grouped === null || nonempty(result.group_offer_reviews) || result.occupancy_scope === "room_type";
    const duplicate = /중복/.test(result.status || "") || /중복/.test(result.source_status || "");
    const ids = catalogRoomIds(entry,review,rooms,grouped), match = entry.catalog_match;
    const complete = (match?.status === "matched" && match.expected === rooms.length && match.matched === rooms.length)
      || (review.verified === true && review.inventory_verified === true);
    const approved = validNames && ids && (entry.room_authority === "manual" || (complete && ids.size === rooms.length));
    const retry = retryOnlyCatalog(review,rooms), missing = missingRates(entry,rooms,ids);
    if (review.user_action_required !== true && retry && approved && !missing.length && !entry.archived && !entry.held
        && review.registered_count === rooms.length && !pending && !result.superseded && !changed && !units && !duplicate) return null;
    if (pending || result.superseded) return {label:"저장한 객실 재수집", detail:"저장한 캠핑장을 일괄 재수집해 변경된 객실을 확인하세요."};
    if (retry && validNames && !changed && !duplicate) {
      if (!ids) return {label:"객실 상품 연결 확인", detail:"같은 객실에 서로 다른 예약 상품이 연결됐습니다. 상품 연결을 확인해 주세요."};
      if (missing.length) return {label:`객실 단가 ${missing.length}개 확인`, detail:"객실별 단가를 확인해 입력하거나 같은 단가를 쓰는 객실에는 공통 단가를 입력하세요."};
      if (entry.room_inventory?.length || result.grouped_sale_products?.length) {
        return {label:"묶음 판매", detail:reviewNote(entry,null,result.date)?.detail || "함께 판매하는 상품입니다."};
      }
      if (result.exclusive_offers?.length || Object.keys(result.group_offer_reviews || {}).length)
        return {label:"통대관", detail:"한 팀이 구역 전체를 써요. 따로 수정할 필요가 없습니다."};
    }
    if (!validNames || changed || duplicate || units || review.registered_count !== rooms.length || (!retry && !/단가/.test(review.reason || ""))) {
      const instruction = "등록할 객실이 바뀌었는지 확인해 주세요.";
      return {label:"객실 목록 확인", detail:instruction};
    }
    if (!approved) return {label:"객실 상품 연결 확인", detail:"등록 객실과 예약 사이트의 상품을 대조한 뒤 ‘상품 포함·제외 편집’에서 연결을 확인하세요."};
    if (missing.length) return {label:`객실 단가 ${missing.length}개 확인`, detail:"객실별 단가를 확인해 입력하거나 같은 단가를 쓰는 객실에는 공통 단가를 입력하세요."};
    return {label:"객실 목록 확인", detail:review.reason || "등록 객실과 판매상품을 대조하세요."};
  }
  function catalogSummary(entry) {
    const review = entry.catalog_review;
    if (!review || typeof review !== "object") return "";
    const action = catalogAction(entry);
    if (!action && review.verified === false) return "";
    const metrics = [];
    for (const [key,label] of [["source_count","판매상품"],["registered_count","등록 객실"],["matched_count","상품 연결"],["priced_count","가격 확인"]]) {
      if (key !== "registered_count" && review.verified !== true) continue;
      if (Number.isSafeInteger(review[key]) && review[key] >= 0) metrics.push(label + " " + review[key] + "개");
    }
    if (review.verified === true && review.source_inventory_complete === false)
      metrics.push(Number.isSafeInteger(review.unresolved_count) && review.unresolved_count > 0
        ? "실물 수량 미확인 상품 " + review.unresolved_count + "개" : "실물 객실 수 미확인");
    const link = safeCatalogUrl(review.source_url), stamp = catalogStamp(review.checked_at);
    const rooms = review.verified === true && Array.isArray(review.rooms) ? review.rooms.filter(r => r && typeof r.title === "string") : [];
    const list = rooms.length ? `<details data-desk-catalog-products><summary>원본 판매상품 ${rooms.length}개 보기</summary><ul>${rooms.map(row => {
      const identity = /^product:(\/booking\/\d+\/bizes\/\d+\/items\/\d+)$/.exec(row.item_key);
      const url = identity && safeCatalogUrl(link, row.item_key) ? "https://m.booking.naver.com" + identity[1] : "";
      const price = Number.isSafeInteger(row.max_price) && row.max_price > 0 && row.price_evidence
        ? "최고가 " + row.max_price.toLocaleString("ko-KR") + "원" : "가격 미확인";
      const mapped = row.room_name ? "연결 " + row.room_name : "원장 연결 미확인";
      return `<li>${url ? `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(row.title)}</a>` : escape(row.title)} · ${escape(mapped)} · ${escape(price)}${typeof row.price_evidence === "string" && row.price_evidence ? `<small>원본 표시 · ${escape(row.price_evidence)}</small>` : ""}</li>`;
    }).join("")}</ul></details>` : "";
    return `<div class="desk-catalog-summary" data-desk-catalog-summary><strong>AI 객실·기준가 원장</strong> ${escape(metrics.join(" · "))}${stamp ? " · 확인 " + escape(stamp) : ""}${link ? ` · <a href="${escape(link)}" target="_blank" rel="noopener noreferrer">판매상품 목록</a>` : ""}${action ? `<small>${escape(action.label)} · ${escape(action.detail)}</small>` : ""}${list}</div>`;
  }
  function catalogRate(entry, name, check) {
    if (!name || !entry.rooms?.includes(name)) return "";
    const row = catalogRoom(entry, name), bound = entry.catalog_match?.rooms?.[name];
    const proof = check?.catalog_price;
    const ids = new Set([row?.item_key, bound?.source_checked_at && bound.item_key, check?.identity_item_key,
      proof?.item_key].filter(Boolean));
    if (ids.size !== 1) return "";
    const [item] = ids;
    if (!/^product:\/booking\/\d+\/bizes\/\d+\/items\/\d+$/.test(item)) return "";
    const hasLatest = own(entry, "catalog_prices");
    const stored = hasLatest ? entry.catalog_prices?.[item] : proof;
    const isAmount = n => Number.isSafeInteger(n) && n > 0;
    const source = safeCatalogUrl(stored?.source_url,item);
    if (!source || !stored || stored.basis !== "catalog_high" || !isAmount(stored.amount) || stored.amount !== stored.max_amount
        || !isAmount(stored.min_amount) || stored.min_amount > stored.amount || !catalogStamp(stored.checked_at)) {
      return row ? "<small>AI 기준가 미확인</small>" : "";
    }
    const amount = stored.amount.toLocaleString("ko-KR");
    const range = stored.min_amount < stored.amount ? stored.min_amount.toLocaleString("ko-KR") + "–" + amount + "원" : "";
    const listing = safeCatalogUrl(stored.listing_url,item) || source;
    return `<strong>${hasLatest ? "AI 기준가" : "집계 당시 AI 기준가"} ${amount}원</strong><small>원본 최고가${range ? " · " + range : ""} · ${escape(catalogStamp(stored.checked_at))} · <a href="${escape(listing)}" target="_blank" rel="noopener noreferrer">가격 근거</a></small>`;
  }
  function roomNameLinks(entry, name, check, day) {
    const next = nextNight(day), ranges = groupRanges(entry);
    let exact = "";
    if (entry.rooms?.includes(name) && !ranges.has(name)) {
      const current = check && deskCheckedItem(entry, check, day, next);
      const catalogue = entry.catalog_match?.rooms?.[name];
      const verified = catalogue?.source_checked_at && nextNight(catalogue.checkin) ? catalogue.item_key : "";
      const ids = new Set([current,verified,catalogRoom(entry,name)?.item_key].filter(Boolean));
      if (ids.size === 1) exact = productUrl([...ids][0], day, next);
    } else if (!ranges.has(name)) {
      exact = productUrl(rangeProducts(entry, ranges).get(name), day, next);
    }
    if (exact) return productAnchor(name, exact, "data-desk-room-link");
    const shop = typeof deskVenueUrl === "function" ? deskVenueUrl([entry], day) : sourceUrl(entry, day);
    return `<span>${escape(name)}</span>` + (shop ? `<a data-desk-facility-link href="${escape(shop)}" target="_blank" rel="noopener noreferrer" aria-label="${escape(name)} · 업체 예약 원본 열기">업체 예약 원본</a>` : "");
  }
  function validation(entry, form) {
    const lines = roomLines(form);
    const names = lines.map(row => normalize(row.name));
    if (names.some(name => !name)) return "객실명을 입력하거나 빈 줄을 삭제해 주세요.";
    if (new Set(names).size !== names.length) return "같은 객실명이 두 번 입력됐습니다.";
    if (lines.some(row => [...row.name.trim()].length > 180)) return "객실명은 180자 이내로 입력해 주세요.";
    return typeof BookingDeskDrafts !== "undefined" ? BookingDeskDrafts.validate(entry, form) : "";
  }
  function invalidPrice(value) {
    if (!String(value ?? "").trim()) return false;
    const text = String(value).trim().replace(/원$/, "").trim();
    if (!/^(?:\d+|\d{1,3}(?:,\d{3})+)$/.test(text)) return true;
    const n = Number(text.replace(/,/g, ""));
    return !Number.isSafeInteger(n) || n < 1 || n > 100000000;
  }
  function invalidMetadata(key, value) {
    const text = String(value ?? "").trim();
    return key === "sheet_title" ? !text || text.length > 31 || /[\\/*?:\[\]]/.test(text)
      : text.length > (key === "major" ? 120 : 150);
  }
  function evidenceCell(check, entry, name, day) {
    const offer = name && datedOffers(entry,day).find(row => row.room === name && !row.legacy);
    if (offer) {
      const tone = offer.label === "예약마감" ? "confirmed" : offer.label === "예약 가능" ? "available" : offer.label === "마감 표시 없음" ? "listed" : "unknown";
      const price = offer.price === null ? "" : " · 원장 단가 " + offer.price.toLocaleString("ko-KR") + "원";
      return roomBadge({tone, label:offer.label}) + `<small>${offer.state ? "통대관" : "묶음 판매"}${price}${offer.stamp ? " · 조회 " + escape(offer.stamp) : ""}</small>`;
    }
    const o = observation(check);
    const group = name && sameDate(entry,day) && (own(entry.result.group_offer_reviews,name) || own(entry.result.excluded_group_offers,name));
    const label = group ? (check ? "대관 상품 " + o.label : "대관 상품 · 판매 상태 미확인") : (o.label === "미확인" ? "예약 상태 미확인" : o.label);
    const groupNote = group ? `<small>${own(entry.result.group_offer_reviews,name) ? "통대관 · 한 팀이 구역 전체를 써요. 따로 수정할 필요가 없습니다." : "선택일 개별 객실 집계 제외"}</small>` : "";
    const amount = ledgerUnitPrice(check);
    const applied = check?.price_source === "manual" ? "직접 입력" : "AI 원장 최고가";
    return roomBadge(o,label) + (check?.status_basis === "no_closure" ? "<small>마감 표시 없음</small>" : "") +
      (amount !== null ? `<small>수집 시 원장 단가 ${amount.toLocaleString("ko-KR")}원 · ${applied}</small>` : "") + groupNote;
  }
  function confirmedRooms(entry, day, checks, category) {
    if (entry.held || entry.archived || category?.off) return [];
    const r = entry.result;
    const projected = category?.confirmedRooms ?? (typeof deskSelectedRooms === "function" ? deskSelectedRooms(entry,day) : null);
    if (projected != null) {
      return projected.map(row => ({...row, matched:true, identity_item_key:row.item_key}));
    }
    if (!sameDate(entry,day) || r.selected_day_sales != null || r.occupancy_scope === "room_type"
        || (r.status === "휴장 확인" && r.occupancy_evidence === "closed")
        || category?.reason === "동일 객실·판매상품의 분류 배정 확인") return [];
    const ranges = groupRanges(entry), rooms = [];
    for (const [name, check] of checks) {
      const state = observation(check).tone;
      if (state !== "available" && state !== "confirmed") continue;
      if (own(r.group_offer_reviews,name) || own(r.excluded_group_offers,name) || own(r.duplicate_rate_plans,name) || ranges.has(name)) continue;
      const id = deskCheckedItem(entry,check,day,nextNight(day));
      const current = entry.catalog_match?.rooms?.[name];
      if (current?.source_checked_at && current.item_key && current.item_key !== id) continue;
      rooms.push({...check, item_key:id, registered:true});
    }
    return rooms;
  }
  function datedOffers(entry, day) {
    if (!sameDate(entry,day)) return [];
    const r = entry.result, next = nextNight(day);
    const exclusive = r.exclusive_offers || (r.group_offer_checks || []).filter(c => own(r.group_offer_reviews,c.room)).map(c => ({
      room:c.room, item_key:c.identity_item_key, source_url:c.source_url, date:r.date, checked_at:r.checked_at,
      state:"listed", rate_amount:ledgerUnitPrice(c), rate_source:c.price_source, counted:false, legacy:true
    }));
    const offers = [...exclusive, ...(r.grouped_sale_products || [])];
    return offers.filter(offer => offer?.date === day && entry.rooms?.includes(offer.room) && offer.item_key &&
      datedBookingItem(offer.source_url,day,next) === offer.item_key).map(offer => {
      const state = offer.state || offer.availability_state;
      const label = state === "closed" ? "예약마감" : state === "available" ? "예약 가능" :
        state === "listed" || state === "no_closure" ? "마감 표시 없음" : "예약 상태 미확인";
      const price = offer.state ? ledgerUnitPrice({price_amount:offer.rate_amount,price_source:offer.rate_source}) : ledgerUnitPrice(offer);
      return {...offer, label, price, stamp:catalogStamp(offer.checked_at || r.checked_at)};
    });
  }
  function otherOffers(entry, day, countedRows) {
    const rows = [];
    for (const offer of datedOffers(entry,day)) {
      if (countedRows.some(row => row.item_key === offer.item_key)) continue;
      const scope = (offer.scope_members || []).map(m => m.count > 1 ? m.label + " " + m.count + "실" : m.label).filter(Boolean).join(" · ");
      const saleNote = offer.state === "listed" ? "당일 판매 여부 미확인 · " : "";
      const counts = offer.counted ? "판매 단위 집계 확인 중" : "개별 객실 집계에서 제외";
      rows.push(`<li>${productAnchor(offer.room,productUrl(offer.item_key,day,nextNight(day)),"data-desk-offer-link")}
        · ${escape(offer.label)} · ${offer.price === null ? "원장 단가 미확인" : "원장 단가 " + offer.price.toLocaleString("ko-KR") + "원"}
        ${offer.stamp ? ` · 조회 ${escape(offer.stamp)}` : ""}<small>${scope ? "포함 " + escape(scope) + " · " : ""}${saleNote}${counts}</small></li>`);
    }
    return rows.length ? '<div class="desk-offers"><strong>별도 판매 상품</strong><ul>' + rows.join("") + '</ul></div>' : "";
  }
  function salesTable(rooms, day, category, entry) {
    if (!rooms.length) {
      const empty = category?.off ? "휴장일입니다." : category?.entry.held ? "수집 보류 중입니다." : "선택일 예약 상태를 확인할 수 없습니다.";
      return `<p class="desk-sales-empty">${empty}</p>`;
    }
    const next = nextNight(day);
    const available = rooms.filter(row => row.availability_state === "available").length;
    const reserved = rooms.filter(row => row.sale_confirmed === true).length;
    const unknown = rooms.length - available - reserved;
    const rate = (100 * reserved / rooms.length).toLocaleString("ko-KR",{maximumFractionDigits:1});
    const checked = catalogStamp(entry.result?.checked_at);
    const subtotal = unknown && Number.isFinite(category?.knownRevenue) ? " · 확인분 예상 매출 " + category.knownRevenue.toLocaleString("ko-KR") + "원" : "";
    const counts = `<p class="desk-category-figures">예약 완료 <b>${reserved}개</b> / 등록 사이트 <b>${rooms.length}개</b> · ${category?.physicalScopeUnknown ? "판매 단위 예약률" : unknown ? "확인된 예약 비율" : "가동률"} <b>${rate}%</b> · 예약 가능 <b>${available}개</b>${unknown ? " · 일부 조회 · 상태 미확인 " + unknown + "개" : ""}${subtotal}${category?.physicalScopeUnknown ? " · 통대관에 포함된 실물 객실 수 미확인" : ""}${checked ? ` <small>조회 ${escape(checked)}</small>` : ""}</p>`;
    const rows = rooms.map(row => {
      const o = observation(row), price = ledgerUnitPrice(row);
      const amount = price !== null ? price.toLocaleString("ko-KR") + "원" : "";
      const source = row.price_source === "manual" ? "직접 입력" : "AI 원장 최고가";
      const basis = amount ? amount + "<small>" + source + "</small>" : "단가 미확인";
      const estimate = o.tone === "confirmed" ? amount || "단가 미확인" : "—";
      const url = productUrl(row.item_key,day,next);
      const name = url ? productAnchor(row.room,url,"data-desk-live-room")
        : row.status_basis === "no_closure" && row.source_url ? `<a href="${escape(row.source_url)}" target="_blank" rel="noopener noreferrer" aria-label="${escape(row.room)} 당일 예약 목록 열기">${escape(row.room)}</a>`
        : escape(row.room);
      return `<tr><td>${name}${row.sale_unit === "exclusive_group" ? "<small>통대관 · 한 팀 예약</small>" : ""}</td>
        <td>${roomBadge(o)}${row.status_basis === "no_closure" ? "<small>마감 표시 없음</small>" : ""}</td><td>${basis}</td><td>${estimate}</td></tr>`;
    }).join("");
    return counts + `<table class="desk-sales-table"><caption class="desk-sr">${escape(day)} 개별 자리 예약 현황</caption>
      <thead><tr><th scope="col">판매 자리</th><th scope="col">예약 상태</th><th scope="col">수집 시 원장 단가</th><th scope="col">예약 건 추정 매출</th></tr></thead><tbody>${rows}</tbody></table>`;
  }
  function nameCounts(rows) {
    const counts = new Map();
    for (const row of rows) {
      const name = normalize(row.name);
      counts.set(name, (counts.get(name) || 0) + 1);
    }
    return counts;
  }
  function invalidName(name, counts) {
    return !normalize(name) || counts.get(normalize(name)) > 1 || [...name.trim()].length > 180;
  }
  function line(row, check, i, counts, entry, day) {
    const name = escape(row.name), index = i + 1;
    const sourceName = invalidName(row.name, counts) ? "" : row.name.trim();
    const editing = !sourceName;
    return `<div class="desk-room-line">
      <div class="desk-room-name-cell">
      <span data-desk-read-name ${editing ? "hidden" : ""}>${sourceName ? roomNameLinks(entry, sourceName, check, day) : ""}</span>
      <input data-desk-room-name ${editing ? "" : "hidden"} aria-label="${index}번째 객실명" aria-invalid="${invalidName(row.name, counts)}" type="text" value="${name}" maxlength="180" placeholder="객실명" autocomplete="off">
      <button type="button" data-desk-rename aria-label="${escape(row.name || index + "번째")} 객실명 수정" aria-expanded="${editing}" title="객실명 수정"><i data-lucide="pencil" aria-hidden="true"></i></button>
      </div>
      <div class="desk-room-source" data-desk-room-observation="${escape(sourceName)}">${evidenceCell(sourceName ? check : null,entry,sourceName,day)}</div>
      <div class="desk-unit-rate"><input data-desk-room-price aria-label="${index}번째 객실 직접 단가 (원)" aria-invalid="${invalidPrice(row.price)}" type="text" inputmode="numeric" value="${escape(row.price)}" placeholder="미입력" autocomplete="off"><span data-desk-catalog-rate>${catalogRate(entry, sourceName, check)}</span></div>
      <button data-desk-remove type="button" class="desk-room-remove" aria-label="${index}번째 객실 목록에서 빼기" title="객실 목록에서 빼기">×</button>
    </div>`;
  }
  function removal(entry, lines, confirmed) {
    const names = new Set(lines.map(row => row.name.trim()).filter(Boolean));
    const removed = (entry.rooms || []).filter(name => !names.has(name));
    if (!removed.length) return "";
    return `<label class="desk-remove-confirm"><input type="checkbox" data-desk-removal ${confirmed ? "checked" : ""}>
      <span>기존 이름 ${removed.length}개가 목록에서 빠지는 것을 확인했습니다. <small>${escape(removed.join(", "))}</small></span></label>`;
  }
  function groupRanges(entry) {
    return new Map((entry.room_inventory || []).filter(group =>
      typeof group?.room === "string" && Array.isArray(group.units) && group.units.length > 1 &&
      group.units.every(unit => typeof unit === "string" && unit.trim())).map(group => [group.room, group.units]));
  }
  function render(entry, draft, {day = "", locked = false, category} = {}) {
    const form = currentForm(entry, draft), rows = roomLines(form), checks = shownChecks(entry,day,category);
    const counts = nameCounts(rows), confirmed = confirmedRooms(entry,day,checks,category);
    const result = entry.result || {}, proposal = entry.proposal || {};
    const ranges = groupRanges(entry);
    const rangeLinks = rangeProducts(entry, ranges), next = nextNight(day);
    const link = typeof deskVenueUrl === "function" ? deskVenueUrl([entry],day) : sourceUrl(entry,day);
    const catalogLink = typeof deskVenueUrl === "function" ? deskVenueUrl([entry],day,true) : "";
    const note = reviewNote(entry, category, day);
    const sourceItems = Object.values(entry.item_groups || {}).some(items => Array.isArray(items) && items.length);
    const proposalReadyNow = typeof proposalReady === "function" && proposalReady(entry);
    const err = draft ? validation(entry, form) : "";
    const slug = "desk-edit-" + encodeURIComponent(entry.key);
    const invalidMeta = Object.keys(fieldLabels).some(key => invalidMetadata(key, form[key] ?? entry[key]));
    const invalidBase = invalidPrice(form.price) && String(form.price) !== String(currentForm(entry).price);
    const html = `<section class="desk-editor" data-desk-editor="${escape(entry.key)}" aria-labelledby="${slug}">
      <header class="desk-edit-header"><h3 id="${slug}">${escape(entry.sheet_title)} <span>${escape(day)} 예약 현황</span></h3>
        <div class="desk-source-links">
          ${catalogLink ? `<a href="${escape(catalogLink)}" target="_blank" rel="noopener noreferrer">상품 소개 최고가 ↗</a>` : ""}
          ${link ? `<a href="${escape(link)}" target="_blank" rel="noopener noreferrer">${catalogLink ? "당일 예약 목록" : "등록 플레이스 예약 페이지"} ↗</a>` : ""}</div></header>
      ${note ? `<div class="desk-edit-issue${note.informational || note.neutral ? " desk-edit-info" : ""}"><strong>${escape(note.label)}</strong><span>${escape(note.detail)}</span></div>` : ""}
      ${salesTable(confirmed,day,category,entry)}
      ${otherOffers(entry,day,confirmed)}
      <details class="desk-registered-editor" ${draft ? "open" : ""}><summary>등록 객실 편집 · ${(entry.rooms || []).length}개</summary>
      ${catalogSummary(entry)}
      <fieldset class="desk-edit-fields" aria-describedby="${slug}-error" ${locked || entry.archived ? "disabled" : ""}>
        <legend class="desk-sr">${escape(entry.sheet_title)} 수정 내용</legend>
        <div class="desk-edit-controls"><label class="desk-base-line"><span>공통 단가 <small>원 / 1박</small></span><input data-desk-base type="text" inputmode="numeric" aria-invalid="${invalidBase}" value="${escape(form.price)}" placeholder="자동 수집" aria-label="공통 단가 (원)"></label>
          <details class="desk-meta" ${draft && invalidMeta ? "open" : ""}><summary>업체·분류 정보</summary><div>${Object.entries(fieldLabels).map(([key,label]) =>
              `<label>${label}<input data-desk-field="${key}" maxlength="${key === "major" ? 120 : key === "region" ? 150 : 31}" aria-invalid="${invalidMetadata(key, form[key] ?? entry[key])}" value="${escape(form[key] ?? entry[key])}"></label>`).join("")}</div></details></div>
        <div class="desk-room-grid"><div class="desk-room-head" aria-hidden="true"><span>등록 객실명</span><span>선택일 예약 상태</span><span>직접 단가 (원)</span><span></span></div>
          <div data-desk-lines>${rows.map((row, i) => line(row, checks.get(row.name.trim()), i, counts, entry, day)).join("")}</div></div>
        <div class="desk-edit-actions"><button type="button" data-desk-add>＋ 객실 추가</button><button type="button" data-desk-toggle-text aria-expanded="false">여러 이름 붙여넣기</button>
          ${proposalReadyNow ? '<button type="button" data-desk-proposal>검증된 객실 목록 가져오기</button>' : ""}
          ${sourceItems ? '<button type="button" data-desk-advanced>상품 포함·제외 편집</button>' : ""}</div>
        <div class="desk-edit-paste" hidden><label>객실명 한 줄에 하나<textarea rows="5" data-desk-names></textarea></label><button type="button" data-desk-paste>편집 목록에 적용</button></div>
        ${ranges.size ? `<details class="desk-group-ranges" ${rangeLinks.size ? "open" : ""}><summary>등록 구역의 개별 객실 후보</summary><ul>${[...ranges].map(([room,units]) =>
            `<li><strong>${escape(room)}</strong> · ${units.map(unit => {
              const target = productUrl(rangeLinks.get(unit), day, next);
              return target ? productAnchor(unit, target, "data-desk-unit-link") : escape(unit);
            }).join(", ")}</li>`).join("")}</ul><button type="button" data-desk-expand-ranges>확인한 구역을 개별 객실명으로 펼치기</button></details>` : ""}
        <div data-desk-removed>${removal(entry, rows, form.removed_confirmed)}</div>
        <p data-desk-validation id="${slug}-error" aria-live="polite" ${err ? "" : "hidden"}>${escape(err)}</p>
      </fieldset>
      <details class="desk-evidence"><summary>등록 객실과 수집 근거</summary><div data-desk-evidence></div></details>
      </details>
    </section>`;
    return html;
  }

  function bind(container, {getEntry, getDraft, onDraft, day, onAdvanced}) {
    const selectedDay = () => typeof day === "function" ? day() : day;
    function find(event) {
      const editor = event.target.closest("[data-desk-editor]");
      if (!editor || !container.contains(editor)) return {};
      return {editor, entry:getEntry(editor.dataset.deskEditor)};
    }
    function inputs(editor) {
      return [...editor.querySelectorAll(".desk-room-line")].map(row => ({
        name:row.querySelector("[data-desk-room-name]").value,
        price:row.querySelector("[data-desk-room-price]").value
      }));
    }
    function capture(editor, entry, confirmReset) {
      const previous = currentForm(entry, getDraft(entry.key)), rows = inputs(editor);
      const prices = Object.fromEntries(rows.filter(row => row.name.trim() && row.price.trim()).map(row => [row.name.trim(), row.price]));
      const draft = {...previous, rooms:rows.map(row => row.name).join("\n"), unit_prices:prices,
        price:editor.querySelector("[data-desk-base]").value,
        removed_confirmed:!confirmReset && !!editor.querySelector("[data-desk-removal]")?.checked};
      const counts = nameCounts(rows);
      if (rows.some(row => invalidName(row.name, counts))) draft.room_rows = rows;
      else delete draft.room_rows;
      for (const field of editor.querySelectorAll("[data-desk-field]")) {
        draft[field.dataset.deskField] = field.value;
        field.setAttribute("aria-invalid", String(invalidMetadata(field.dataset.deskField, field.value)));
      }
      if (confirmReset) editor.querySelector("[data-desk-removed]").innerHTML = removal(entry, rows, false);
      const message = validation(entry, draft);
      const note = editor.querySelector("[data-desk-validation]");
      note.hidden = !message; note.textContent = message;
      const checks = confirmReset ? shownChecks(entry, selectedDay()) : null;
      [...editor.querySelectorAll("[data-desk-room-name]")].forEach((input, i) => {
        const invalid = invalidName(rows[i].name, counts);
        input.setAttribute("aria-invalid", String(invalid));
        if (checks) {
          const source = input.closest(".desk-room-line").querySelector("[data-desk-room-observation]");
          const name = invalid ? "" : rows[i].name.trim();
          if (source.dataset.deskRoomObservation !== name) {
            source.dataset.deskRoomObservation = name;
            source.innerHTML = evidenceCell(checks.get(name),entry,name,selectedDay());
            input.closest(".desk-room-line").querySelector("[data-desk-catalog-rate]").innerHTML = catalogRate(entry,name,checks.get(name));
          }
        }
      });
      for (const field of editor.querySelectorAll("[data-desk-room-price]")) field.setAttribute("aria-invalid", String(invalidPrice(field.value)));
      const base = editor.querySelector("[data-desk-base]");
      base.setAttribute("aria-invalid", String(invalidPrice(base.value) && base.value !== String(currentForm(entry).price)));
      onDraft(entry, draft);
    }
    function replaceRows(editor, entry, rows) {
      const checks = shownChecks(entry, selectedDay()), counts = nameCounts(rows);
      editor.querySelector("[data-desk-lines]").innerHTML = rows.map((r,i) => line(r, checks.get(r.name.trim()), i, counts, entry, selectedDay())).join("");
      capture(editor, entry, true);
    }
    function onInput(event) {
      const input = event.target, {editor, entry} = find(event);
      if (!entry || !input.matches("[data-desk-room-name],[data-desk-room-price],[data-desk-base],[data-desk-field]")) return;
      capture(editor, entry, input.hasAttribute("data-desk-room-name"));
    }
    function onChange(event) {
      const {editor, entry} = find(event);
      if (entry && event.target.matches("[data-desk-removal]")) capture(editor, entry, false);
    }
    function toggleName(cell, entry) {
      const input = cell.querySelector("[data-desk-room-name]");
      const button = cell.querySelector("[data-desk-rename]");
      const read = cell.querySelector("[data-desk-read-name]");
      const opening = input.hidden;
      if (!opening && input.getAttribute("aria-invalid") === "true") {input.focus(); return;}
      if (opening) {
        input.dataset.beforeRename = input.value;
      } else {
        const name = input.value.trim(), day = selectedDay(), check = selectedChecks(entry, day).get(name);
        read.innerHTML = roomNameLinks(entry, name, check, day);
      }
      input.hidden = !opening; read.hidden = opening;
      button.setAttribute("aria-expanded", String(opening));
      button.setAttribute("aria-label", (input.value || "객실") + (opening ? " 이름 입력 마침" : " 객실명 수정"));
      if (opening) {input.focus(); input.select();} else button.focus();
    }
    function onKeyDown(event) {
      if (!event.target.matches("[data-desk-room-name]") || !["Enter","Escape"].includes(event.key) || event.isComposing) return;
      const {editor, entry} = find(event);
      if (!entry) return;
      event.preventDefault();
      const cell = event.target.closest(".desk-room-name-cell");
      if (event.key === "Escape" && event.target.dataset.beforeRename !== undefined && event.target.value !== event.target.dataset.beforeRename) {
        event.target.value = event.target.dataset.beforeRename;
        capture(editor, entry, true);
      }
      toggleName(cell, entry);
    }
    function onClick(event) {
      const {editor, entry} = find(event), action = event.target.closest("button");
      if (!entry || !action || !editor.contains(action) || action.matches(":disabled")) return;
      if (action.hasAttribute("data-desk-rename")) { toggleName(action.closest(".desk-room-name-cell"), entry); return; }
      if (action.hasAttribute("data-desk-advanced")) { onAdvanced?.(entry); return; }
      const rows = inputs(editor);
      if (action.hasAttribute("data-desk-add")) {
        replaceRows(editor, entry, [...rows, {name:"", price:""}]);
        editor.querySelector(".desk-room-line:last-child [data-desk-room-name]")?.focus();
      } else if (action.hasAttribute("data-desk-remove")) {
        const index = [...editor.querySelectorAll(".desk-room-line")].indexOf(action.closest(".desk-room-line"));
        rows.splice(index, 1);
        replaceRows(editor, entry, rows.length ? rows : [{name:"",price:""}]);
        const next = editor.querySelectorAll(".desk-room-name-cell")[Math.min(index, Math.max(0, rows.length - 1))];
        next?.querySelector("[data-desk-room-name]:not([hidden]), [data-desk-rename]")?.focus();
      } else if (action.hasAttribute("data-desk-expand-ranges")) {
        const ranges = groupRanges(entry);
        const next = rows.flatMap(row => ranges.has(row.name.trim())
          ? ranges.get(row.name.trim()).map(name => ({name, price:""})) : [row]);
        if (next.length !== rows.length) replaceRows(editor, entry, next);
      } else if (action.hasAttribute("data-desk-toggle-text")) {
        const block = editor.querySelector(".desk-edit-paste"); block.hidden = !block.hidden;
        action.setAttribute("aria-expanded", String(!block.hidden));
        if (!block.hidden) { const names = block.querySelector("textarea"); names.value = rows.map(row => row.name).join("\n"); names.focus(); }
      } else if (action.hasAttribute("data-desk-paste") || action.hasAttribute("data-desk-proposal")) {
        const names = action.hasAttribute("data-desk-paste") ? editor.querySelector("[data-desk-names]").value.split(/\r?\n/)
          : (typeof proposalReady === "function" && proposalReady(entry) ? entry.proposal.proposed : null);
        if (!names) return;
        const prices = new Map(rows.map(row => [row.name.trim(), row.price]));
        const next = names.map(name => name.trim()).filter(Boolean).map(name => ({name, price:prices.get(name) || ""}));
        replaceRows(editor, entry, next.length ? next : [{name:"",price:""}]);
        editor.querySelector(".desk-edit-paste").hidden = true;
        editor.querySelector("[data-desk-toggle-text]").setAttribute("aria-expanded", "false");
      }
    }
    function onToggle(event) {
      if (!event.target.matches(".desk-evidence") || !event.target.open) return;
      const {editor, entry} = find(event);
      if (!entry) return;
      const target = editor.querySelector("[data-desk-evidence]");
      if (typeof reviewComparison === "function") target.innerHTML = reviewComparison(entry);
      else target.textContent = entry.items_checked_at ? "상품 목록 확인 " + entry.items_checked_at : "저장된 상품 근거가 없습니다.";
    }
    container.addEventListener("input", onInput);
    container.addEventListener("change", onChange);
    container.addEventListener("click", onClick);
    container.addEventListener("keydown", onKeyDown);
    container.addEventListener("toggle", onToggle, true);
    return () => {
      container.removeEventListener("input", onInput);
      container.removeEventListener("change", onChange);
      container.removeEventListener("click", onClick);
      container.removeEventListener("keydown", onKeyDown);
      container.removeEventListener("toggle", onToggle, true);
    };
  }
  return {render, bind, selectedChecks, observation, catalogAction, reviewNote};
})();
if (typeof module !== "undefined" && module.exports) module.exports = BookingDeskEditor;
