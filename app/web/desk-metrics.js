/* Daily rates count confirmed reservations against the registered sites for that collection. */
function deskMetrics(entries, day, {historyByKey = {}, mode = "adjusted", parserVersion, currentDay} = {}) {
  const groups = [], identities = new Map(), portfolioSites = new Set();
  const current = currentDay ? day === currentDay : entries.some(entry => entry.result?.date === day);
  const start = historyStamp(day);
  const next = start == null ? null : new Date(start + 86400000).toISOString().slice(0,10);
  const remember = identity => identities.set(identity, (identities.get(identity) || 0) + 1);
  const unit = (id, name) => JSON.stringify(["unit", id, name.replace(/[\s\u200b]/g, "").toLowerCase()]);
  for (const [id, members] of companies(entries)) {
    const categories = members.map(entry => deskCategory(entry, day, historyByKey, mode, parserVersion));
    for (const c of categories) {
      if (c.entry.held || (!c.confirmedRooms && c.capacity == null)) continue;
      for (const name of c.unitNames) remember(unit(id, name));
      for (const item of c.itemIds) if (item) remember(item);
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
        if (rooms.some(row => row.availability_state !== "unknown")) deskSumRooms(c, rooms);
        else Object.assign(c,deskUnknownFigures(),{unknown:rooms.length,inferred:0});
      } else if (c.unitNames.some(name => identities.get(unit(group.id, name)) > 1) ||
                 c.itemIds.some(item => identities.get(item) > 1)) {
        Object.assign(c, deskUnknownFigures(), {off:false, reason:"동일 객실·판매상품의 분류 배정 확인"});
      }
    }
    Object.assign(group, deskCombine(group.categories));
    const operating = group.categories.filter(c => !c.off && !c.entry.held);
    if (current) {
      const approved = new Map();
      for (const c of operating) {
        const e = c.entry;
        const dated = new Map();
        if (e.result?.date === day && next && !e.result.superseded && !e.changed && !e.pending_collection) {
          for (const check of e.result.room_checks || []) {
            if (typeof check?.room !== "string") continue;
            const key = deskCheckedItem(e,check,day,next);
            if (key) dated.set(check.room,key);
          }
        }
        const names = c.capacity > 0 && c.confirmedRooms && c.reason !== "동일 객실·판매상품의 분류 배정 확인"
          ? c.confirmedRooms.map(room => room.room) : deskRosterNames(e);
        for (const room of c.confirmedRooms || []) if (room.item_key) dated.set(room.room,room.item_key);
        for (const name of names) {
          const local = unit(group.id,name);
          const pin = e.catalog_match?.rooms?.[name];
          const item = dated.get(name) || (pin?.source_checked_at && /^product:\/booking\/\d+\/bizes\/\d+\/items\/\d+$/.test(pin.item_key) ? pin.item_key : null);
          if (!approved.has(local)) approved.set(local,new Set());
          if (item) approved.get(local).add(item);
        }
      }
      const sites = new Set();
      for (const [name,ids] of approved) {
        const key = ids.size === 1 ? [...ids][0] : name;
        sites.add(key);
        portfolioSites.add(key);
      }
      group.registered = sites.size;
      if (group.capacity > 0 && group.registered > group.capacity) {
        group.unknown += group.registered - group.capacity;
        group.capacity = group.occupancyCapacity = group.registered;
        group.reservationRate = group.occupancyRate = group.reserved / group.registered;
        group.partial = true;
        group.revenue = null;
      }
    } else if (operating.some(c => !(c.capacity > 0))) {
      Object.assign(group,deskUnknownFigures(),{partial:true});
    }
  }
  const active = groups.filter(g => !g.entries.every(e => e.held));
  const totals = deskCombine(active, true);
  totals.companies = active.length;
  totals.currentRoster = current;
  if (current) {
    totals.registered = portfolioSites.size;
    if (totals.capacity > 0 && totals.registered >= totals.reserved) {
      totals.unknown += Math.max(0,totals.registered - totals.capacity);
      totals.capacity = totals.occupancyCapacity = totals.registered;
      totals.reservationRate = totals.occupancyRate = totals.reserved / totals.registered;
    }
  }
  totals.reservationCompanies = active.filter(g => g.reservationRate !== null).length;
  totals.revenueCompanies = active.filter(g => g.revenue !== null).length;
  for (const figures of [...groups, totals]) {
    if (figures.physicalScopeUnknown) {
      figures.occupancyCapacity = figures.occupancyReserved = figures.occupancyRate = null;
    }
  }
  totals.occupancyCompanies = active.filter(g => g.occupancyRate !== null).length;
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
  const eligible = operating.filter(row => deskQuantity(row.capacity, row.reserved));
  if (eligible.length) {
    out.reserved = out.occupancyReserved = eligible.reduce((sum, row) => sum + row.reserved, 0);
    out.capacity = out.occupancyCapacity = eligible.reduce((sum, row) => sum + row.capacity, 0);
    out.reservationRate = out.occupancyRate = out.reserved / out.capacity;
  }
  out.physicalScopeUnknown = operating.some(row => row.physicalScopeUnknown);
  out.inferred = eligible.reduce((sum, row) => sum + (row.inferred || 0), 0);
  out.unknown = eligible.reduce((sum, row) => sum + (row.unknown || 0), 0);
  const measured = operating.filter(row => row.capacity > 0 || row.occupancyCapacity > 0 || row.operatingOff);
  const priced = measured.filter(row => Number.isFinite(row.revenue) && row.revenue >= 0);
  if (priced.length && (portfolio || priced.length === measured.length)) {
    out.revenue = priced.reduce((sum, row) => sum + row.revenue, 0);
  }
  const known = measured.map(row => row.knownRevenue ?? row.revenue).filter(Number.isFinite);
  out.knownRevenue = known.length ? known.reduce((sum, amount) => sum + amount, 0) : null;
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
  if (r?.date === day && category?.capacity > 0 && !category.partial && category.confirmedRooms?.length === category.capacity &&
      !r.superseded && !r.status?.startsWith("오류") && !p?.error && !p?.changed && !p?.review?.length && !p?.added?.length &&
      !p?.manual_new_review && !Object.keys(r.group_offer_reviews || {}).length && !entry.room_inventory?.length &&
      !["동일 객실·판매상품의 분류 배정 확인","객실별 판매 근거와 집계 수량 대조 필요"].includes(category.reason)) return true;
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

function deskListingEvidence(source, entry, day, next) {
  if (!source || !/^\d+$/.test(source.company_id) || source.company_id !== entry.company_id || source.date !== day ||
      !/^\/booking\/\d+\/bizes\/\d+$/.test(source.merchant_path)) return false;
  try {
    if (!/^https:\/\/(?:m\.)?(?:place|booking)\.naver\.com\//.test(source.url)) return false;
    const url = new URL(source.url), q = url.searchParams;
    if (url.hash || url.protocol !== "https:" || url.username || url.password || url.port) return false;
    const path = url.pathname.replace(/\/$/,"");
    const only = keys => [...q.keys()].every(key => keys.includes(key));
    const is = (key,value) => q.getAll(key).length === 1 && q.get(key) === value;
    if (["m.booking.naver.com","booking.naver.com"].includes(url.hostname)) {
      return path === source.merchant_path + "/items" && is("startDate",day) && is("endDate",next) && is("guests","2") &&
        only(["startDate","endDate","guests","area","lang","theme","entry"]);
    }
    const match = /^\/(?:accommodation|place|camping)\/(\d+)\/(?:room|booking)$/.exec(path);
    return ["m.place.naver.com","place.naver.com"].includes(url.hostname) && match?.[1] === source.company_id &&
      is("checkin",day.replaceAll("-","")) && is("checkout",next.replaceAll("-","")) &&
      (!q.has("guest") || is("guest","2")) && (!q.has("level") || is("level","top")) &&
      only(["guest","businessCategory","checkin","checkout","entry","lang","theme","from","entryDate","level"]);
  } catch { return false; }
}

function deskRosterNames(entry) {
  const r = entry.result || {};
  const exempt = new Set([...Object.keys(r.duplicate_rate_plans || {}), ...Object.keys(r.excluded_group_offers || {}),
    ...Object.keys(r.group_offer_reviews || {}), ...(entry.room_inventory || []).map(item => item.room)]);
  return (entry.rooms || []).filter(name => typeof name === "string" && name.trim() && !exempt.has(name));
}

function deskInferredItem(item, source, day, next) {
  if (typeof item?.item_key !== "string" || !source || !item.item_key.startsWith("product:" + source.merchant_path + "/items/") ||
      datedBookingItem(item.source_url,day,next) !== item.item_key) return false;
  const url = new URL(item.source_url);
  return !url.hash && ["guest","guests"].every(field => !url.searchParams.has(field) ||
    url.searchParams.getAll(field).length === 1 && url.searchParams.get(field) === "2");
}

function deskSelectedRooms(entry, day) {
  const r = entry.result, sales = r?.selected_day_sales;
  if (!r || !Object.hasOwn(r, "selected_day_sales")) return null;
  const start = historyStamp(day), afterSave = entry.review_recollection_pending && entry.review_recollection_attempted;
  if (!sales || r.date !== day || sales.date !== day || start == null || !r.checked_at || entry.held || entry.archived ||
      r.legacy || r.superseded || r.parser_stale_only || confirmedClosure(entry) || r.occupancy_evidence === "closed" ||
      r.status?.startsWith("오류") || (!afterSave && (entry.pending_collection || entry.review_recollection_pending || entry.changed || r.stale)) ||
      !Array.isArray(sales.rooms) || !Array.isArray(entry.rooms)) return [];
  const next = new Date(start + 86400000).toISOString().slice(0,10);
  const current = sales.count_basis === "registered_closure" || sales.count_basis === "registered_partial";
  let signedNames = null;
  if (current && (sales.unknown === 0 || Array.isArray(sales.unknown_rooms))) {
    const missing = sales.unknown_rooms || [];
    if (missing.length !== sales.unknown) return [];
    signedNames = [...sales.rooms.map(room => room?.room), ...missing];
  }
  if (signedNames && signedNames.some(name => !entry.rooms.includes(name))) return [];
  const roster = signedNames || deskRosterNames(entry);
  if (!roster.length || roster.some(name => typeof name !== "string" || !name.trim()) ||
      new Set(roster).size !== roster.length) return [];
  const listing = current && deskListingEvidence(sales.listing_source,entry,day,next);
  if (current && (sales.registered !== roster.length || sales.total !== roster.length ||
      (sales.count_basis === "registered_closure" && !listing))) return [];
  const directList = listing && /^https:\/\/(?:m\.)?booking\.naver\.com\//.test(sales.listing_source.url);
  const unlisted = new Set();
  const byName = new Map(), official = new Map(), existingIds = new Set(), merchants = new Set();
  for (const candidate of sales.rooms) {
    if (candidate?.registered !== true || !roster.includes(candidate.room)) continue;
    const key = datedBookingItem(candidate.source_url,day,next), id = candidate.item_key;
    const inferred = candidate.status_basis === "no_closure";
    const valid = inferred && !id ? listing && candidate.source_url === sales.listing_source.url : key && key === id;
    if (!valid || (inferred && (!listing || candidate.availability_state !== "available" || candidate.sale_confirmed !== false)) ||
        !(candidate.availability_state === "available" && candidate.sale_confirmed === false ||
          candidate.availability_state === "closed" && candidate.sale_confirmed === true)) continue;
    if (key) {
      const path = key.slice(8).split("/items/")[0];
      if (listing && path !== sales.listing_source.merchant_path || existingIds.has(key)) return [];
      merchants.add(path); existingIds.add(key);
    }
    if (byName.has(candidate.room)) return [];
    if (inferred && ((!id && !directList) || sales.count_basis === "registered_partial" &&
        !deskInferredItem(candidate,sales.listing_source,day,next))) unlisted.add(candidate.room);
    byName.set(candidate.room, candidate);
  }
  if (merchants.size > 1) return [];
  if (current) {
    const booked = [...byName.values()].filter(row => row.sale_confirmed).length;
    const inferred = [...byName.values()].filter(row => row.status_basis === "no_closure").length;
    if (!byName.size || (sales.count_basis === "registered_partial" && inferred && !listing) ||
        booked !== sales.reserved || byName.size - booked !== sales.available ||
        roster.length - byName.size !== sales.unknown || inferred !== sales.inferred_available) return [];
  }
  // Older snapshots keep dated identities for cards whose booking control could not be matched.
  // Recover an unmarked card only when every registered identity is accounted for at one merchant.
  for (const check of r.room_checks || []) {
    if (!check || !roster.includes(check.room)) continue;
    const key = deskCheckedItem(entry,check,day,next);
    if (!key) continue;
    if (official.has(check.room)) return [];
    official.set(check.room,{...check,item_key:key,registered:true});
    merchants.add(key.slice(8).split("/items/")[0]);
  }
  if (merchants.size > 1 || new Set([...official.values()].map(row => row.item_key)).size !== official.size) return [];
  const verifiedRoster = !current && (r.identity_inventory_verified || r.inventory_verified) &&
    official.size === roster.length && byName.size > 0;
  if (!byName.size) return [];
  const resolved = [];
  for (const name of roster) {
    const found = unlisted.has(name) ? null : byName.get(name), check = official.get(name);
    if (found && check && found.item_key !== check.item_key) return [];
    if (found) { resolved.push(found); continue; }
    const open = check?.matched && check.availability_state === "available" && check.sale_confirmed !== true;
    const booked = check?.matched && check.availability_state === "closed" && check.sale_confirmed === true;
    const unmarked = check?.availability_state === "unknown" && check.sale_confirmed === false &&
      ![...(check.source_status_labels || []), ...(check.detail_status_labels || [])].length;
    const blocked = check && ["conflict","restricted"].includes(check.detail_availability);
    if (!current && verifiedRoster && !blocked && (open || booked || unmarked)) {
      resolved.push({...check, sale_confirmed:Boolean(booked), availability_state:booked ? "closed" : "available",
        status_basis:unmarked ? "no_closure" : "observed"});
    } else {
      resolved.push({room:name,item_key:check?.item_key || null,source_url:check?.source_url || null,
        registered:true,availability_state:"unknown",sale_confirmed:false,status_basis:"unobserved"});
    }
  }
  return resolved;
}

function deskSumRooms(category, rooms) {
  const booked = rooms.filter(room => room.sale_confirmed);
  const priced = booked.filter(room => ledgerUnitPrice(room) !== null);
  category.capacity = category.occupancyCapacity = rooms.length;
  category.reserved = category.occupancyReserved = booked.length;
  category.reservationRate = category.occupancyRate = booked.length / rooms.length;
  category.inferred = rooms.filter(room => room.status_basis === "no_closure").length;
  category.unknown = rooms.filter(room => room.availability_state === "unknown").length;
  category.partial ||= category.unknown > 0;
  category.missingPrices = booked.length - priced.length;
  category.knownRevenue = priced.length || (!booked.length && !category.unknown) ? priced.reduce((sum,room) => sum + room.price_amount,0) : null;
  category.revenue = category.unknown || category.missingPrices ? null : category.knownRevenue;
  if (category.physicalScopeUnknown) category.occupancyCapacity = category.occupancyReserved = category.occupancyRate = null;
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
    category.physicalScopeUnknown = r.selected_day_sales?.physical_scope_unknown === true;
    category.confirmedRooms = projectedRooms;
    category.unitNames = projectedRooms.map(room => room.room);
    category.itemIds = projectedRooms.map(room => room.item_key);
    category.partial = projectedRooms.some(room => room.availability_state === "unknown");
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
  const bookedChecks = r.room_checks.filter(c => booked.includes(c.room));
  category.missingPrices = bookedChecks.filter(c => ledgerUnitPrice(c) === null).length;
  const revenue = category.missingPrices ? null : bookedChecks.reduce((sum,c) => sum + c.price_amount, 0);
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
    if (!sales || sales.date !== row.date || !deskQuantity(sales.total,sales.reserved) ||
        !deskQuantity(sales.registered,sales.reserved) || sales.added !== 0 ||
        !Number.isSafeInteger(sales.priced_reserved) || sales.priced_reserved < 0 ||
        sales.priced_reserved > sales.reserved || !Number.isSafeInteger(sales.available) || sales.available < 0) return category;
    const roster = ["registered_closure","registered_partial"].includes(sales.count_basis);
    if (sales.listing_source) {
      const start = historyStamp(row.date), next = start === null ? null : new Date(start + 86400000).toISOString().slice(0,10);
      if (!next || !deskListingEvidence(sales.listing_source,category.entry,row.date,next)) return category;
      if (sales.count_basis === "registered_partial" && sales.inferred_available > 0) {
        const items = sales.inferred_items;
        if (!Array.isArray(items) || items.length !== sales.inferred_available ||
            !items.every(item => deskInferredItem(item,sales.listing_source,row.date,next)) ||
            new Set(items.map(item => item.item_key)).size !== items.length) return category;
      }
    }
    if (roster && (!Number.isSafeInteger(sales.inferred_available) || sales.inferred_available < 0 ||
        sales.inferred_available > sales.available || sales.inferred_available > 0 && !sales.listing_source)) return category;
    const unknown = roster ? sales.unknown : sales.registered - sales.total;
    if (!Number.isSafeInteger(unknown) || unknown < 0 || sales.available + sales.reserved + unknown !== sales.registered ||
        (roster && sales.total !== sales.registered) || !sales.available && !sales.reserved) return category;
    category.physicalScopeUnknown = sales.physical_scope_unknown === true;
    category.capacity = sales.registered;
    category.reserved = sales.reserved;
    category.reservationRate = sales.reserved / sales.registered;
    category.unknown = unknown;
    category.inferred = Number.isSafeInteger(sales.inferred_available) ? sales.inferred_available : 0;
    category.partial = unknown > 0;
    category.missingPrices = sales.reserved - (sales.price_basis === "ledger" ? sales.priced_reserved : 0);
    if (!category.missingPrices && sales.price_basis === "ledger" && sales.reserved > 0 &&
        Number.isSafeInteger(sales.known_revenue) && sales.known_revenue > 0 && sales.known_revenue <= sales.reserved * 100000000)
      category.knownRevenue = sales.known_revenue;
    const revenue = !category.missingPrices && !unknown ? ledgerSummaryRevenue(sales) : null;
    return deskApplyOperation(category,{revenue});
  }
  if (row.review_recollection_pending) return category;
  const fact = row.reservation_fact;
  if (fact && deskQuantity(fact.total, fact.reserved) &&
      (fact.revenue === null || Number.isSafeInteger(fact.revenue) && fact.revenue >= 0)) {
    category.capacity = fact.total;
    category.reserved = fact.reserved;
    category.reservationRate = fact.reserved / fact.total;
    return deskApplyOperation(category, {...fact, revenue:ledgerSummaryRevenue(fact), date:row.date}, row.business_adjustment, mode);
  }
  if (row.occupancy_evidence !== "verified" || row.counting_eligible === false || (row.pricing_verified === false && row.price_basis !== "ledger")
      || !deskQuantity(row.total, row.reserved)) return category;
  // Most historical rows only contain an occupancy estimate. Keep the
  // reservation rate empty unless the same stored observation confirms every sale.
  const proof = row.raw_observation;
  if (proof?.total === row.total && proof.closed === row.reserved && proof.confirmed_sold === row.reserved) {
    category.reserved = row.reserved;
    category.capacity = row.total;
    category.reservationRate = row.reserved / row.total;
  }
  return deskApplyOperation(category, {...row, revenue:ledgerSummaryRevenue(row)}, row.business_adjustment, mode);
}

function deskApplyOperation(category, result, adjustment, mode) {
  category.occupancyReserved = category.reserved;
  category.occupancyCapacity = category.capacity;
  category.occupancyRate = category.reservationRate;
  category.revenue = category.capacity > 0 && Number.isFinite(result.revenue) && result.revenue >= 0 ? result.revenue : null;
  if (category.physicalScopeUnknown) category.occupancyCapacity = category.occupancyReserved = category.occupancyRate = null;
  return category;
}

if (typeof module === "object" && module.exports) module.exports = {deskReservationClearsReview};
