/* Selected-night figures for the operations desk. Amounts are estimates in won.
 * A null metric means that the whole company could not be verified for that metric. */
function deskMetrics(entries, day, {historyByKey = {}, mode = "adjusted", parserVersion} = {}) {
  const groups = [];
  const conflicts = new Set(), owners = new Map();
  const remember = (identity, key) => {
    const other = owners.get(identity);
    if (other !== undefined) {
      conflicts.add(other);
      conflicts.add(key);
    } else {
      owners.set(identity, key);
    }
  };

  for (const [id, members] of companies(entries)) {
    const categories = members.map(entry => {
      const category = deskCategory(entry, day, historyByKey, mode, parserVersion);
      for (const name of category.unitNames) remember(JSON.stringify(["unit", id, name]), entry.key);
      for (const item of category.itemIds) remember("item|" + item, entry.key);
      return category;
    });
    groups.push({id, label:companyLabel(members), entries:members, categories});
  }

  for (const group of groups) {
    for (const c of group.categories) {
      if (conflicts.has(c.key)) {
        Object.assign(c, deskUnknownFigures(), {off:false, reason:"동일 객실·판매상품의 분류 배정 확인"});
      }
    }
    Object.assign(group, deskCombine(group.categories));
  }
  const totals = deskCombine(groups, true);
  totals.companies = groups.length;
  totals.reservationCompanies = groups.filter(g => g.reservationRate !== null).length;
  totals.occupancyCompanies = groups.filter(g => g.occupancyRate !== null).length;
  totals.revenueCompanies = groups.filter(g => g.revenue !== null).length;
  return {groups, totals};
}

function deskUnknownFigures() {
  return {reserved:null, capacity:null, reservationRate:null, occupancyReserved:null,
    occupancyCapacity:null, occupancyRate:null, revenue:null};
}

function deskQuantity(total, count) {
  return Number.isSafeInteger(total) && total > 0 && Number.isSafeInteger(count) && count >= 0 && count <= total;
}

function deskCombine(rows, partial = false) {
  const out = deskUnknownFigures();
  const operating = rows.filter(r => !r.off);
  // Explicitly closed categories have no rooms for sale. Unobserved categories
  // leave the entire company unmeasured; portfolio summaries disclose coverage.
  for (const [rate, numerator, denominator] of [
    ["reservationRate", "reserved", "capacity"], ["occupancyRate", "occupancyReserved", "occupancyCapacity"]
  ]) {
    const applicable = rate === "occupancyRate" ? operating.filter(row => !row.operatingOff) : operating;
    const eligible = applicable.filter(row => deskQuantity(row[denominator], row[numerator]));
    if (eligible.length && (partial || eligible.length === applicable.length)) {
      out[numerator] = eligible.reduce((sum, row) => sum + row[numerator], 0);
      out[denominator] = eligible.reduce((sum, row) => sum + row[denominator], 0);
      out[rate] = out[numerator] / out[denominator];
    }
  }
  const priced = operating.filter(row => Number.isFinite(row.revenue) && row.revenue >= 0);
  if (priced.length && (partial || priced.length === operating.length)) {
    out.revenue = priced.reduce((sum, row) => sum + row.revenue, 0);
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
  return r?.date === day && category?.capacity > 0 && category.reservationRate != null
    && category.occupancyRate != null && ["availability", "pricing"].includes(entry.review_reason_type)
    && !r.superseded && !r.missing && !r.status?.startsWith("오류")
    && (!(r.collection_review || p?.collection_review) || priceHold === true)
    && !p?.error && !p?.changed && !p?.added?.length && !p?.review?.length && !p?.manual_missing?.length
    && !p?.manual_new_review && !entry.room_inventory?.length && r.occupancy_scope !== "room_type"
    && entry.room_match?.status !== "quantity";
}

function deskCategory(entry, day, historyByKey, mode, parserVersion) {
  const r = entry.result;
  const category = {entry, key:entry.key, ...deskUnknownFigures(), off:false, unitNames:[], itemIds:[],
    reason:"선택일 수집 기록 없음"};
  if (historyStamp(day) === null) return category;
  if (r?.date !== day) {
    const history = historyByKey instanceof Map ? historyByKey.get(entry.key) : historyByKey?.[entry.key];
    const row = Array.isArray(history) ? history.findLast(h => h?.date === day) : history;
    if (row?.date !== day) return category;
    return deskHistoryCategory(category, row, mode);
  }

  category.reason = r.status || "해당 날짜의 예약 원본 미확인";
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
  if (row.review_recollection_pending || row.occupancy_evidence === "closed") return category;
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
