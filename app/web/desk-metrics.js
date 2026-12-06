/* Selected-night operating figures use only identifiable sites observed for that night. */
function deskMetrics(entries, day, {historyByKey = {}, mode = "adjusted", parserVersion} = {}) {
  const groups = [], identities = new Map();
  const remember = identity => identities.set(identity, (identities.get(identity) || 0) + 1);
  const unit = (id, name) => JSON.stringify(["unit", id, name.replace(/[\s\u200b]/g, "").toLowerCase()]);
  for (const [id, members] of companies(entries)) {
    const categories = members.map(entry => deskCategory(entry, day, historyByKey, mode, parserVersion));
    for (const c of categories) {
      if (c.entry.held || (!c.confirmedRooms && c.capacity == null)) continue;
      for (const name of c.unitNames) remember(unit(id, name));
      for (const item of c.itemIds) remember(item);
    }
    groups.push({id, label:companyLabel(members), entries:members, categories});
  }
  for (const group of groups) {
    for (const c of group.categories) {
      const duplicate = (name, item) => identities.get(unit(group.id, name)) > 1 || identities.get(item) > 1;
      if (c.confirmedRooms) {
        const rooms = c.confirmedRooms.filter(r => !duplicate(r.room, r.item_key));
        if (rooms.length < c.confirmedRooms.length) {
          c.partial = true;
          c.reason = "동일 객실·판매상품의 분류 배정 확인";
        }
        c.confirmedRooms = rooms;
        if (rooms.length) deskSumRooms(c, rooms, day);
      } else if (c.unitNames.some(name => identities.get(unit(group.id, name)) > 1) ||
                 c.itemIds.some(item => identities.get(item) > 1)) {
        Object.assign(c, deskUnknownFigures(), {off:false, reason:"동일 객실·판매상품의 분류 배정 확인"});
      }
    }
    Object.assign(group, deskCombine(group.categories));
  }
  const active = groups.filter(g => !g.entries.every(e => e.held));
  const totals = deskCombine(active, true);
  totals.companies = active.length;
  totals.reservationCompanies = active.filter(g => g.reservationRate !== null).length;
  totals.occupancyCompanies = active.filter(g => g.occupancyRate !== null).length;
  totals.revenueCompanies = active.filter(g => g.revenue !== null).length;
  return {groups, totals};
}

function deskUnknownFigures() {
  return {reserved:null, capacity:null, reservationRate:null, occupancyReserved:null,
    occupancyCapacity:null, occupancyRate:null, revenue:null};
}

function deskQuantity(total, count) {
  return Number.isSafeInteger(total) && total > 0 && Number.isSafeInteger(count) && count >= 0 && count <= total;
}

function deskCombine(rows, portfolio = false) {
  const out = deskUnknownFigures();
  const operating = rows.filter(r => !r.off);
  // Each rate is weighted by the sites with evidence for that metric.
  for (const [rate, numerator, denominator] of [
    ["reservationRate", "reserved", "capacity"], ["occupancyRate", "occupancyReserved", "occupancyCapacity"]
  ]) {
    const applicable = rate === "occupancyRate" ? operating.filter(row => !row.operatingOff) : operating;
    const eligible = applicable.filter(row => deskQuantity(row[denominator], row[numerator]));
    if (eligible.length) {
      out[numerator] = eligible.reduce((sum, row) => sum + row[numerator], 0);
      out[denominator] = eligible.reduce((sum, row) => sum + row[denominator], 0);
      out[rate] = out[numerator] / out[denominator];
    }
  }
  const measured = operating.filter(row => row.capacity > 0 || row.occupancyCapacity > 0 || row.operatingOff);
  const priced = measured.filter(row => Number.isFinite(row.revenue) && row.revenue >= 0);
  if (priced.length && (portfolio || priced.length === measured.length)) {
    out.revenue = priced.reduce((sum, row) => sum + row.revenue, 0);
  }
  out.partial = operating.some(row => row.partial || !(row.capacity > 0));
  const missingPrices = measured.filter(row => row.revenue === null);
  if (missingPrices.length && missingPrices.every(row => Number.isInteger(row.missingPrices))) {
    out.missingPrices = missingPrices.reduce((sum, row) => sum + row.missingPrices, 0);
  }
  out.off = rows.length > 0 && operating.length === 0;
  out.operatingOff = operating.length > 0 && operating.every(row => row.operatingOff);
  return out;
}

function deskReservationClearsReview(entry, category, day) {
  const r = entry.result, p = entry.proposal;
  // The collector also flags a complete sale observation when only the rates are pending.
  const fact = r?.reservation_fact;
  const priceHold = entry.review_reason_type === "pricing" && r?.pricing_verified === false
    && fact && fact.total === category?.capacity && fact.reserved === category?.reserved && p?.review_reason === r.status;
  return r?.date === day && !category?.partial && category?.capacity > 0 && category.reservationRate != null
    && category.occupancyRate != null && ["availability", "pricing"].includes(entry.review_reason_type)
    && !r.superseded && !r.missing && !r.status?.startsWith("오류")
    && (!(r.collection_review || p?.collection_review) || priceHold === true)
    && !p?.error && !p?.changed && !p?.added?.length && !p?.review?.length && !p?.manual_missing?.length
    && !p?.manual_new_review && !entry.room_inventory?.length && r.occupancy_scope !== "room_type"
    && entry.room_match?.status !== "quantity";
}

// A projected room has already passed physical-unit and merchant checks in the collector.
function deskSelectedRooms(entry, day) {
  const r = entry.result, sales = r?.selected_day_sales;
  if (!r || !Object.hasOwn(r, "selected_day_sales")) return null;
  if (!sales) return [];
  const start = historyStamp(day);
  const afterSave = entry.review_recollection_pending === true && entry.review_recollection_attempted === true;
  if (start == null || r.date !== day || sales.date !== day || !r.checked_at || entry.held || entry.archived ||
      r.legacy || r.superseded || r.parser_stale_only || confirmedClosure(entry) ||
      (!afterSave && (entry.pending_collection || entry.review_recollection_pending || entry.changed || r.stale)) ||
      !Array.isArray(sales.rooms)) return [];
  const next = new Date(start + 86400000).toISOString().slice(0, 10);
  return sales.rooms.filter(room => room && typeof room.room === "string" && room.room.trim() &&
    typeof room.registered === "boolean" && typeof room.item_key === "string" &&
    datedBookingItem(room.source_url, day, next) === room.item_key &&
    (room.availability_state === "available" && room.sale_confirmed === false ||
     room.availability_state === "closed" && room.sale_confirmed === true));
}

function deskSumRooms(category, rooms, day) {
  const booked = rooms.filter(room => room.sale_confirmed);
  const priced = booked.filter(room => Number.isSafeInteger(room.price_amount) && room.price_amount > 0);
  category.capacity = rooms.length;
  category.reserved = booked.length;
  category.reservationRate = booked.length / rooms.length;
  category.missingPrices = booked.length - priced.length;
  const revenue = category.missingPrices ? null : priced.reduce((sum, room) => sum + room.price_amount, 0);
  return deskApplyOperation(category, {date:day, total:rooms.length, reserved:booked.length, revenue},
    null, "raw");
}

function deskCategory(entry, day, historyByKey, mode, parserVersion) {
  const r = entry.result;
  const category = {entry, key:entry.key, ...deskUnknownFigures(), off:false, unitNames:[], itemIds:[],
    reason:"선택일 수집 기록 없음"};
  if (historyStamp(day) === null || entry.held) return category;
  if (r?.date !== day) {
    const history = historyByKey instanceof Map ? historyByKey.get(entry.key) : historyByKey?.[entry.key];
    const row = Array.isArray(history) ? history.findLast(h => h?.date === day) : history;
    if (row?.date !== day) return category;
    return deskHistoryCategory(category, row, mode);
  }

  category.reason = r.status || "해당 날짜의 예약 원본 미확인";
  const projectedRooms = deskSelectedRooms(entry, day);
  if (projectedRooms !== null) {
    category.confirmedRooms = projectedRooms;
    category.unitNames = projectedRooms.map(room => room.room);
    category.itemIds = projectedRooms.map(room => room.item_key);
    category.partial = projectedRooms.filter(room => room.registered).length < (entry.rooms || []).length ||
      r.inventory_verified !== true || !!r.missing || entry.review_recollection_pending === true;
    category.off = confirmedClosure(entry) && !r.stale && !entry.pending_collection && !entry.changed;
    return category;
  }
  const rechecked = r.booking_labels_revalidated === true && !!r.reservation_fact;
  const parserChanged = r.parser_stale_only || (parserVersion && r.parser_version && r.parser_version !== parserVersion);
  if (entry.changed || entry.pending_collection || entry.review_recollection_pending || r.superseded || entry.proposal?.changed
      || r.legacy || (r.stale && !r.parser_stale_only) || (parserChanged && !rechecked)) return category;
  if (confirmedClosure(entry)) {
    category.off = true;
    return category;
  }
  const rooms = entry.rooms || [];
  const ratePlans = r.duplicate_rate_plans || {};
  const excluded = new Set([...Object.keys(ratePlans), ...Object.keys(r.excluded_group_offers || {})]);
  const included = rooms.filter(name => !excluded.has(name));
  category.unitNames = included.map(name => name.replace(/[\s\u200b]/g, "").toLowerCase());
  const next = new Date(historyStamp(day) + 86400000).toISOString().slice(0, 10);
  const checks = new Map();
  for (const c of r.room_checks || []) {
    if (!c || excluded.has(c.room) || !included.includes(c.room)) continue;
    const id = deskCheckedItem(entry, c, day, next), proven = !!id;
    if (proven) category.itemIds.push(id);
    if (!proven || !c.matched || checks.has(c.room) || ["restricted", "conflict"].includes(c.detail_availability)) {
      checks.set(c.room, null);
    } else if (c.availability_state === "available" && c.sale_confirmed !== true) {
      checks.set(c.room, 0);
    } else {
      checks.set(c.room, c.availability_state === "closed" && c.sale_confirmed === true ? 1 : null);
    }
  }
  if (!included.length || r.inventory_verified !== true || r.occupancy_scope === "room_type"
      || entry.room_inventory?.length || Object.keys(r.group_offer_reviews || {}).length
      || [...excluded].some(name => !rooms.includes(name)) || Object.values(ratePlans).some(base => !included.includes(base))
      || (r.physical_room_count != null && r.physical_room_count !== included.length)) return category;

  if (!r.checked_at || !included.every(name => Number.isInteger(checks.get(name)))) return category;
  const booked = included.filter(name => checks.get(name) === 1);
  category.reserved = booked.length;
  category.capacity = included.length;
  category.reservationRate = booked.length / included.length;
  if (r.status === "정상" && (r.reserved !== booked.length || r.total !== included.length)) {
    category.reason = "객실별 판매 근거와 집계 수량 대조 필요";
    return category;
  }
  // Prices remain the collector's stored estimates; availability has its own evidence.
  const fact = r.reservation_fact;
  const sameFact = fact?.total === included.length && fact.reserved === booked.length;
  const estimate = sameFact ? fact.revenue : r.status === "정상" && r.pricing_verified === true && r.counting_eligible === true ? r.revenue : null;
  const revenue = Number.isSafeInteger(estimate) && estimate >= 0 ? estimate : null;
  if (revenue === null) category.reason = "예약 완료 객실의 단가 확인";
  return deskApplyOperation(category, {date:day, reserved:booked.length, total:included.length, revenue},
    entry.business_adjustment, mode);

}

function deskHistoryCategory(category, row, mode) {
  category.reason = row.observation_reason || "날짜별 요약만 저장";
  if (row.occupancy_evidence === "closed" && !row.review_recollection_pending) {
    category.off = true;
    return category;
  }
  if (row.occupancy_evidence === "closed") return category;
  const sales = row.selected_day_sales;
  if (Object.hasOwn(row, "selected_day_sales")) {
    if (!sales || sales.date !== row.date || !deskQuantity(sales.total, sales.reserved) ||
        !Number.isSafeInteger(sales.registered) || sales.registered < 0 ||
        !Number.isSafeInteger(sales.added) || sales.added < 0 || sales.added > sales.total ||
        sales.available !== sales.total - sales.reserved || !Number.isSafeInteger(sales.priced_reserved) ||
        sales.priced_reserved < 0 || sales.priced_reserved > sales.reserved) return category;
    category.reserved = sales.reserved;
    category.capacity = sales.total;
    category.reservationRate = sales.reserved / sales.total;
    category.missingPrices = sales.reserved - sales.priced_reserved;
    const revenue = !category.missingPrices && Number.isSafeInteger(sales.revenue) && sales.revenue >= 0 ? sales.revenue : null;
    category.partial = sales.total - sales.added < sales.registered;
    return deskApplyOperation(category, {...sales, revenue, date:row.date}, null, "raw");
  }
  if (row.review_recollection_pending) return category;
  const fact = row.reservation_fact;
  if (fact && deskQuantity(fact.total, fact.reserved) &&
      (fact.revenue === null || Number.isSafeInteger(fact.revenue) && fact.revenue >= 0)) {
    category.capacity = fact.total;
    category.reserved = fact.reserved;
    category.reservationRate = fact.reserved / fact.total;
    return deskApplyOperation(category, {...fact, date:row.date}, row.business_adjustment, mode);
  }
  if (row.occupancy_evidence !== "verified" || row.counting_eligible === false || row.pricing_verified === false
      || !deskQuantity(row.total, row.reserved)) return category;
  // Most historical rows only contain an occupancy estimate. Keep the
  // reservation rate empty unless the same stored observation confirms every sale.
  const proof = row.raw_observation;
  if (proof?.total === row.total && proof.closed === row.reserved && proof.confirmed_sold === row.reserved) {
    category.reserved = row.reserved;
    category.capacity = row.total;
    category.reservationRate = row.reserved / row.total;
  }
  return deskApplyOperation(category, row, row.business_adjustment, mode);
}

function deskApplyOperation(category, result, adjustment, mode) {
  const value = operatingValue({
    valid:true, evidence:"verified", reserved:result.reserved, total:result.total,
    rate:result.reserved / result.total,
    revenue:Number.isFinite(result.revenue) && result.revenue >= 0 ? result.revenue : null
  }, adjustment, result.date, mode);
  if (value.closed) {
    // A modelled weekday closure only affects the operating estimate.
    category.revenue = 0;
    category.reason = "평일 미영업 추정";
  } else {
    category.occupancyReserved = value.reserved;
    category.occupancyCapacity = value.total;
    category.occupancyRate = value.rate;
    category.revenue = value.revenue;
  }
  category.operatingOff = value.closed;
  return category;
}

if (typeof module === "object" && module.exports) module.exports = {deskReservationClearsReview};
