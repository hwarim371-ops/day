"use strict";
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const icon = (name) => `<i data-lucide="${name}"></i>`;
const token = $("meta[name=booking-token]").content;
let data = null,
  view = "desk",
  selected = new Set(),
  activeKey = "",
  inspectorTab = "rooms",
  toastTimer,
  drawerDirty = false;
let drawerRevision = "";
const reviewSelected = new Set(), reviewDrafts = new Map();
let reviewFilter = "all", pendingReview = null;
let pendingAdd = null, pendingSave = null, initialControls = null;
let activeTrend = null, aiDispatching = false;
let businessSignature = "";
let businessMode = "adjusted";
let tableSignature = "",
  proposalSignature = "",
  discoverySignature = "",
  jobsSignature = "",
  requesting = false;
const titles = {
  desk: "예약 운영 현황",
  summary: "가동률 · 매출",
  catalog: "통합 관리",
  changes: "변경 점검",
  discovery: "지역 검색",
  history: "수집 기록",
};
const kinds = {
  "business-refresh": "영업 보정 재계산",
  "approve-review": "객실 확인 · DB 저장",
  collect: "예약현황 수집",
  catalog: "AI 상품·기준가 수집",
  scan: "객실명 점검",
  discover: "지역 업체 검색",
  verify: "업체 링크 확인",
  apply: "객실 DB 수정",
  archive: "목록 삭제 / 복원",
  "room-rules": "상품 판별 저장",
};
const states = {
  running: "작업 중",
  queued: "실행 대기",
  completed: "완료",
  issues: "확인 필요",
  failed: "실패",
  stopped: "중지",
  interrupted: "중단",
  idle: "대기",
};
function icons() {
  window.lucide?.createIcons();
}
function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("#toast").textContent = message;
  $("#toast").className = "toast" + (error ? " error" : "");
  toastTimer = setTimeout(
    () => $("#toast").classList.add("hidden"),
    error ? 10000 : 4500,
  );
}
async function api(path, body) {
  if (window.bookingCloudApi) return window.bookingCloudApi(path, body);
  const r = await fetch(
    path,
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Booking-Token": token,
          },
          body: JSON.stringify(body),
        },
  );
  const v = await r.json();
  if (!r.ok) throw new Error(v.error || "요청 실패");
  return v;
}
function guarded(fn) {
  return async (...args) => {
    try {
      await fn(...args);
    } catch (e) {
      toast(e.message, true);
    }
  };
}
function current() {
  return data?.entries.find((e) => e.key === activeKey);
}
function orderedEntries(entries, order = []) {
  const positions = new Map(order.map((key, index) => [key, index]));
  return [...entries].sort((a, b) => {
    const pa = positions.get(a.key), pb = positions.get(b.key);
    if (pa !== undefined || pb !== undefined) return (pa ?? order.length) - (pb ?? order.length);
    return a.excel_row - b.excel_row;
  });
}
function moveOrder(keys, key, destination) {
  const from = keys.indexOf(key);
  if (from < 0 || !Number.isInteger(destination)) return keys;
  const next = [...keys], to = Math.max(0, Math.min(keys.length - 1, destination));
  next.splice(from, 1);
  next.splice(to, 0, key);
  return next;
}
function openOrderEditor() {
  const entries = data.entries.filter(e => !e.archived);
  if (entries.length < 2) return;
  const baseline = entries.map(e => e.key);
  let keys = [...baseline], dragKey = '', saving = false;
  const revision = data.revision, orderRevision = data.order_revision || '';
  openDialog('캠핑장 순서 편집', '<div class="order-toolbar"><span id="orderCount" aria-live="polite"></span><button id="resetOrder">DB 순서로</button></div><ol id="orderList" class="order-list"></ol>', [
    ['취소', () => $("#dialog").close()],
    ['순서 저장', async () => {
      saving = true;
      try {
        const saved = await api('/api/list-order', {keys, revision, order_revision: orderRevision});
        if (requesting) await requesting.catch(() => {});
        Object.assign(data, saved);
        data.entries = orderedEntries(data.entries, data.display_order);
        render();
        $("#dialog").close();
        toast('목록 순서를 저장했습니다.');
      } finally { saving = false; }
    }, true],
  ]);
  const redraw = (key, action) => {
    const byKey = new Map(entries.map(e => [e.key, e]));
    $("#orderCount").textContent = `${keys.length}개 항목 · ${keys.some((k, i) => k !== baseline[i]) ? '저장 전 변경' : '현재 순서'}`;
    $("#orderList").innerHTML = keys.map((k, index) => {
      const entry = byKey.get(k);
      return `<li data-order-key="${k}"><span class="order-number">${index + 1}</span><span class="order-name"><strong>${esc(entry.sheet_title)}</strong><small>${esc(entry.major)} · ${esc(entry.company_id)}</small></span><button class="icon-button order-grip" draggable="true" data-drag-key="${k}" title="드래그하여 이동" aria-label="${esc(entry.sheet_title)} 드래그">${icon('grip-vertical')}</button><div class="order-actions">${[['top','chevrons-up','맨 위'],['up','arrow-up','위로'],['down','arrow-down','아래로'],['bottom','chevrons-down','맨 아래']].map(([name, symbol, label]) => `<button class="icon-button" data-order-action="${name}" data-order-item="${k}" title="${label}" aria-label="${esc(entry.sheet_title)} ${label}" ${(index === 0 && ['top','up'].includes(name)) || (index === keys.length - 1 && ['down','bottom'].includes(name)) ? 'disabled' : ''}>${icon(symbol)}</button>`).join('')}</div></li>`;
    }).join('');
    icons();
    const row = key && $("#orderList").querySelector(`[data-order-key="${key}"]`);
    if (row) {
      const button = row.querySelector(`[data-order-action="${action}"]:not(:disabled)`) || row.querySelector('button:not(:disabled)');
      button?.focus({preventScroll:true});
      row.scrollIntoView({block:'nearest'});
    }
  };
  $("#resetOrder").onclick = () => { keys = orderedEntries(entries).map(e => e.key); redraw(); };
  $("#orderList").onclick = event => {
    const button = event.target.closest('[data-order-action]');
    if (!button || button.disabled || saving) return;
    const key = button.dataset.orderItem, action = button.dataset.orderAction, index = keys.indexOf(key);
    keys = moveOrder(keys, key, {top:0, up:index - 1, down:index + 1, bottom:keys.length - 1}[action]);
    redraw(key, action);
  };
  $("#orderList").ondragstart = event => {
    const handle = event.target.closest('[data-drag-key]');
    if (!handle || saving) { event.preventDefault(); return; }
    dragKey = handle.dataset.dragKey;
    event.dataTransfer.setData('text/plain', dragKey);
    event.dataTransfer.effectAllowed = 'move';
  };
  $("#orderList").ondragover = event => {
    if (!dragKey || saving) return;
    const row = event.target.closest('[data-order-key]');
    if (!row) return;
    event.preventDefault();
    $$('#orderList .drop-target').forEach(el => el.classList.remove('drop-target'));
    row.classList.add('drop-target');
  };
  $("#orderList").ondrop = event => {
    const row = event.target.closest('[data-order-key]');
    if (!row || !dragKey || saving) return;
    event.preventDefault();
    const key = dragKey;
    keys = moveOrder(keys, key, keys.indexOf(row.dataset.orderKey));
    dragKey = '';
    redraw(key, 'up');
  };
  $("#orderList").ondragend = () => { dragKey = ''; $$('#orderList .drop-target').forEach(el => el.classList.remove('drop-target')); };
  redraw();
}
function normal(e) {
  return (
    e.result?.status === "정상" &&
    !e.result.stale &&
    e.result.date === $("#checkin").value &&
    !e.changed && !e.proposal?.changed && !e.review_recollection_pending &&
    e.result.counting_eligible === true && (e.result.price_basis === "ledger" || e.result.pricing_verified === true) && !needsAttention(e)
  );
}
function datedBookingItem(link, day, nextDay) {
  if (typeof link !== "string" || !/^https:\/\/(?:m\.)?booking\.naver\.com\/booking\/\d+\/bizes\/\d+\/items\/\d+\?/.test(link)) return null;
  try {
    const url = new URL(link);
    const starts = url.searchParams.getAll("startDate"), ends = url.searchParams.getAll("endDate");
    if (starts.length === 1 && starts[0] === day && ends.length === 1 && ends[0] === nextDay) {
      return "product:" + url.pathname;
    }
  } catch { /* An unreadable source cannot identify a room. */ }
  return null;
}
function deskCheckedItem(entry, check, day, nextDay) {
  const name = check.room.replace(/[\s\u200b]/g, "").toLowerCase();
  const id = datedBookingItem(check.source_url, day, nextDay);
  const binding = Object.hasOwn(check, "identity_item_key") ? check.identity_item_key : entry.result?.diagnosis?.bindings?.[name];
  return id && binding === id ? id : null;
}
function savedRoomIdentities(e) {
  const r = e.result || {}, day = r.date;
  const reviewedSave = e.review_recollection_pending && e.review_recollection_attempted;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || e.archived || r.superseded ||
      (!reviewedSave && (r.stale || e.changed || e.pending_collection || e.review_recollection_pending)) ||
      !Array.isArray(r.room_checks) || !Array.isArray(e.rooms)) return [];
  const next = new Date(day + "T00:00:00Z");
  if (!Number.isFinite(next.getTime()) || next.toISOString().slice(0,10) !== day) return [];
  next.setUTCDate(next.getUTCDate() + 1);
  const nextDay = next.toISOString().slice(0,10);
  const normalizeName = name => typeof name === "string" ? name.replace(/[\s\u200b]/g, "").toLowerCase() : "";
  const names = new Set(e.rooms), checksPerName = new Map(), catalog = new Map();
  for (const c of r.room_checks) if (c) checksPerName.set(c.room, (checksPerName.get(c.room) || 0) + 1);
  for (const c of e.item_groups?.room || []) {
    if (!c?.itemKey) continue;
    // Old state only publishes the catalog title. It must belong to this read,
    // or have a link that independently identifies the item and requested night.
    const dated = (r.checked_at && e.items_checked_at === r.checked_at) || datedBookingItem(c.itemUrl, day, nextDay) === c.itemKey;
    if (dated) catalog.set(c.itemKey, catalog.has(c.itemKey) ? "" : normalizeName(c.title));
  }
  const ids = [];
  for (const c of r.room_checks) {
    if (!c || !names.has(c.room) || checksPerName.get(c.room) !== 1) continue;
    const identity = datedBookingItem(c.source_url, day, nextDay), name = normalizeName(c.room);
    if (!identity || !name) continue;
    const binding = r.diagnosis?.bindings?.[name];
    const proven = Object.hasOwn(c, "identity_item_key") ? c.identity_item_key === identity :
      c.matched === true && (binding === identity || catalog.get(identity) === name);
    if (proven) ids.push(day + "|" + identity);
  }
  return ids;
}
function hydrateSavedRoomMatches(entries) {
  if (!entries.some(e => !Object.hasOwn(e, "room_match"))) return;
  const idsByEntry = entries.map(savedRoomIdentities), owners = new Map();
  for (const ids of idsByEntry) for (const id of ids) owners.set(id, (owners.get(id) || 0) + 1);
  entries.forEach((e, index) => {
    if (Object.hasOwn(e, "room_match") || !Array.isArray(e.result?.room_checks)) return;
    const r = e.result, expected = e.rooms?.length || 0;
    const matched = idsByEntry[index].filter(id => owners.get(id) === 1).length;
    // Preserve the number of DB rows in this saved observation. New rules for
    // duplicate offers and grouped inventory only apply after a new collection.
    let status = "unverified";
    if (matched) {
      const uncertain = r.inventory_verified !== true || r.occupancy_scope === "room_type" ||
        e.room_inventory?.length || e.proposal?.changed || e.proposal?.review?.length || e.proposal?.added?.length;
      status = matched !== expected ? "partial" : uncertain ? "quantity" : "matched";
    }
    e.room_match = {status, date:r.date, matched, expected, excluded_offers:0};
  });
}
function selectedRoomMatch(e, day = $("#checkin").value) {
  const m = e.room_match;
  const reviewedSave = e.review_recollection_pending && e.review_recollection_attempted;
  if (!m || !day || (m.date || e.result?.date) !== day || e.result?.superseded
      || (!reviewedSave && (e.result?.stale || e.changed || e.review_recollection_pending || e.pending_collection))) return null;
  return ["matched", "partial", "quantity", "unverified"].includes(m.status) ? m : null;
}
function roomMatchText(e, day = $("#checkin").value) {
  const m = selectedRoomMatch(e, day);
  if (!m) {
    const date = e.room_match?.date || e.result?.date;
    return date && date !== day ? "선택일 객실 목록 미확인" : "객실 목록 미확인";
  }
  const count = Number.isInteger(m.matched) && Number.isInteger(m.expected) ? ` ${m.matched}/${m.expected}` : "";
  if (m.status === "quantity") return "상품 매칭" + count + " · 실물 수량 확인 필요";
  if (m.status === "unverified") return "객실 목록 미확인";
  return (m.status === "matched" ? "객실 목록 일치" : "일부 객실 일치") + count;
}
function savedMatch(e) {
  return selectedRoomMatch(e, e.result?.date || e.room_match?.date || "");
}
function catalogMatched(e) {
  if (e.catalog_match) return e.catalog_match.status === "matched";
  const match = savedMatch(e);
  return !!match && ["matched", "quantity"].includes(match.status) && match.expected > 0 && match.matched === match.expected;
}
function needsRoomReview(e) {
  if (!catalogMatched(e) || savedMatch(e)?.status === "quantity" || e.room_inventory?.length ||
      e.result?.occupancy_scope === "room_type" || Object.keys(e.result?.group_offer_reviews || {}).length) return true;
  if (e.review_recollection_pending && !e.review_recollection_attempted) return true;
  const p = e.proposal;
  return reviewKind(e) === "inventory" && !!(p?.added?.length || p?.review?.length || proposalReady(e));
}
function catalogMatchText(e) {
  const match = e.catalog_match;
  if (!match) return roomMatchText(e, e.result?.date || "");
  const registered = match.registered_only ? ` · 등록 링크만 있는 객실 ${match.registered_only}개` : "";
  const sourceDate = match.source_checked_at ? ` · 상품 확인 ${String(match.source_checked_at).slice(0, 10)}` : "";
  const group = e.catalog_group_match;
  const groupText = group?.matched_groups ? ` · 묶음명 ${group.matched_groups}/${group.expected_groups}개에서 개별 상품 ${group.matched_units}개 대조` : "";
  return `객실명·상품 개별 연결 ${match.matched}/${match.expected}${registered}${sourceDate}${groupText}`;
}
function catalogRoomText(entry, room) {
  const catalog = entry.catalog_match;
  const proof = catalog?.rooms && Object.hasOwn(catalog.rooms, room) ? catalog.rooms[room] : null;
  const group = entry.catalog_group_match?.groups?.find(group => group.room === room);
  if (group?.units?.length && !proof?.source_checked_at) {
    const units = group.units.map(unit => catalogLink({...unit, checkin:group.checkin}, unit.unit));
    return `묶음 원본 ${esc(group.checkin)} · ${units.join(" · ")}`;
  }
  if (!proof) {
    const prefix = "product:/accommodation/" + entry.company_id + "/room/";
    const places = reviewItems(entry).filter(item => item.title === room && item.itemKey?.startsWith(prefix)
      && /^\d+$/.test(item.itemKey.slice(prefix.length)));
    if (/^\d+$/.test(entry.company_id) && places.length === 1) {
      const stamp = entry.items_checked_at ? ` · ${String(entry.items_checked_at).slice(0, 10)}` : "";
      return `<a href="https:\x2f\x2fm.place.naver.com/accommodation/${entry.company_id}/room" target="_blank" rel="noopener">장소 소개명 일치${esc(stamp)}</a> · 예약상품 미확인`;
    }
    if (!catalog?.rooms) return "";
    const r = entry.result;
    if (Object.hasOwn(r?.duplicate_rate_plans || {}, room) || Object.hasOwn(r?.excluded_group_offers || {}, room)) {
      return "별도 요금제·묶음 상품";
    }
    return "상품 연결 근거 미확인";
  }
  const label = proof.source_checked_at ? `원본 확인 ${String(proof.source_checked_at).slice(0, 10)}` : "등록 링크 · 원본 확인 전";
  return catalogLink(proof, label);
}
function catalogLink(proof, label) {
  const path = /^product:(\/booking\/\d+\/bizes\/\d+\/items\/\d+)$/.exec(proof.item_key || "");
  if (!path) return esc(label);
  const url = new URL("https:\x2f\x2fbooking.naver.com" + path[1]);
  if (proof.checkin && /^\d{4}-\d{2}-\d{2}$/.test(proof.checkin)) {
    const night = new Date(proof.checkin + "T00:00:00Z");
    if (Number.isFinite(night.getTime()) && night.toISOString().slice(0, 10) === proof.checkin) {
      night.setUTCDate(night.getUTCDate() + 1);
      url.searchParams.set("startDate", proof.checkin);
      url.searchParams.set("endDate", night.toISOString().slice(0, 10));
    }
  }
  return `<a href="${esc(url.href)}" target="_blank" rel="noopener">${esc(label)}</a>`;
}
function confirmedClosure(e) {
  return e.result?.status === "휴장 확인" && e.result.occupancy_evidence === "closed";
}
function rawAvailabilityOnly(e) {
  const r = e.result;
  return r?.occupancy_evidence === "unknown" && r.raw_observation && r.missing === 0
    && r.status === "예약마감 관측 · 실제 매진 미확인";
}
function status(e) {
  if (e.archived) return ["삭제됨", ""];
  if (pendingCollection(e)) return ["저장 완료 · 재수집 대기", "warn"];
  if (completedRosterRead(e) && e.result.date === $("#checkin").value) {
    return [e.result.selected_day_sales.reserved === 0 ? "전체 예약 가능" : "예약 확인 완료","ok"];
  }
  if (e.result?.status.startsWith("오류")) return ["수집 접속 오류", "error"];
  if (e.result?.missing > 0 && !e.result.superseded && !confirmedClosure(e)) return [`객실 ${e.result.missing}개 미확인`, "warn"];
  if (e.proposal?.changed && needsAttention(e))
    return [reviewKind(e) === "source" ? "수집원 확인" : "객실 변경 후보", "warn"];
  if (!e.result) return ["미수집", ""];
  if (e.result.status.startsWith("오류")) return ["접속 오류", "error"];
  if (confirmedClosure(e) && !e.changed && !e.result.stale) {
    return e.result.date === $("#checkin").value ? ["휴장 확인", ""] : ["휴장 확인 · 이전 날짜", ""];
  }
  if (rawAvailabilityOnly(e) && !e.changed && !e.result.stale) return [e.result.status, "warn"];
  if (roomTypeObservation(e.result) && !e.changed && !e.result.stale) return ["객실 유형 기준 · 실별 예약 미확인", ""];
  if (e.result.status !== "정상" && !needsRoomReview(e)) {
    return [e.review_reason_type === "pricing" ? "객실 연결 완료 · 단가 확인" : "객실 연결 완료 · 예약 확인", "warn"];
  }
  if (e.result.status !== "정상") return ["확인 필요", "warn"];
  if (e.result.stale && e.result.parser_stale_only === true) return ["판독 기준 갱신 · 재수집 예정", ""];
  if (e.result.legacy) return ["이전 기록", ""];
  if (e.result.stale) return ["DB 재확인", "warn"];
  if (e.result.date !== $("#checkin").value) return ["이전 날짜", ""];
  return ["정상", "ok"];
}
function completedRosterRead(e) {
  const r = e.result, sales = r?.selected_day_sales;
  if (sales?.count_basis !== "registered_closure" || sales.unknown !== 0 || !sales.registered ||
      sales.registered !== sales.total || typeof deskSelectedRooms !== "function") return false;
  const rows = deskSelectedRooms(e,r.date);
  return rows?.length === sales.registered && rows.every(row => row.availability_state !== "unknown");
}
function savedRecollectionDue(e, selection) {
  if (e.review_recollection_pending !== true) return false;
  const r = e.result;
  // The backend sets attempted only for the currently saved fingerprint, parser, rules and edit token.
  const day = selection || (typeof $ === "function" && $("#checkin")?.value) || r?.date;
  const confirmedAttempt = e.review_recollection_attempted === true && r?.date === day && !r?.superseded &&
    !!r?.review_recollection_token && !!r.fingerprint && !!e.rules_revision && r.rules_revision === e.rules_revision;
  return !(confirmedAttempt && completedRosterRead(e));
}
function pendingCollection(e) {
  if (e.review_recollection_pending === true) return savedRecollectionDue(e);
  return e.pending_collection ?? (!!e.changed && (!e.result || !!e.result.superseded));
}
function roomTypeObservation(r) {
  return r?.occupancy_scope === "room_type" && r.inventory_verified === true && r.occupancy_evidence === "unknown" && r.missing === 0;
}
function reviewKind(e) {
  if (e.archived) return null;
  if (e.result?.selected_day_sales?.reserved === 0 && completedRosterRead(e) && !e.proposal?.changed && !e.proposal?.error &&
      !e.proposal?.added?.length && !e.proposal?.review?.length && !e.proposal?.manual_new_review &&
      !Object.keys(e.result.group_offer_reviews || {}).length) return null;
  if (e.result && !confirmedClosure(e) && (e.result.counting_eligible === undefined || e.result.pricing_verified === undefined)) return "source";
  if (e.review_kind !== undefined) {
    return ["inventory", "source"].includes(e.review_kind) ? e.review_kind : e.result && !confirmedClosure(e) && (e.result.counting_eligible === false || (e.result.price_basis !== "ledger" && e.result.pricing_verified === false)) ? "source" : null;
  }
  const p = e.proposal || {}, r = e.result;
  const issue = r && ((r.status !== "정상" && !confirmedClosure(e))
    || r.counting_eligible === false || (r.price_basis !== "ledger" && r.pricing_verified === false)
    || (r.stale && !r.legacy && r.parser_stale_only !== true));
  if (!(e.changed || p.changed || p.collection_review || r?.collection_review || issue)) return null;
  if (p.error || p.collection_review || p.manual || e.room_authority === "manual") return "source";
  if (p.verified_change === true || (r?.status || "").includes("중복")) return "inventory";
  const excluded = new Set((e.item_groups?.excluded || []).map(item => item.title));
  if (p.added?.some(name => !excluded.has(name)) || (r?.matched > 0 && p.review?.some(item => !excluded.has(item.title)))) return "inventory";
  return "source";
}
function needsAttention(e) {
  return !!reviewKind(e);
}
function badge(e) {
  const [text, cls] = status(e);
  return `<span class="badge ${cls}" title="${esc(e.result?.status || "수집 기록 없음")}">${text}</span>`;
}
function visibleEntries() {
  const query = $("#search").value.trim().toLowerCase(),
    filter = $("#statusFilter").value;
  return data.entries
    .filter((e) => (filter === "archived" ? e.archived : !e.archived))
    .filter((e) =>
      filter === "rooms"
        ? (needsAttention(e) || savedRecollectionDue(e)) && needsRoomReview(e)
        : filter === "issue"
        ? needsAttention(e)
        : filter === "changed"
          ? e.changed
          : filter === "matched"
            ? catalogMatched(e)
          : filter === "normal"
            ? normal(e)
            : true,
    )
    .filter((e) =>
      [e.major, e.sheet_title, e.company_id, e.region, ...e.rooms]
        .join(" ")
        .toLowerCase()
        .includes(query),
    );
}
function empty(title, name = "inbox") {
  return `<div class="empty-state">${icon(name)}<strong>${esc(title)}</strong></div>`;
}
function formatTime(value) {
  return value
    ? value.slice(5, 10).replace("-", ".") + " " + value.slice(11, 16)
    : "-";
}
function money(v) {
  return v === null || v === undefined
    ? "-"
    : Number(v).toLocaleString("ko-KR") + "원";
}
function formatOccupancy(rate) {
  if (!Number.isFinite(rate) || rate < 0 || rate > 1) return "-";
  const percentage = (rate * 100).toFixed(1);
  if (rate < 1 && percentage === "100.0") return "100% 미만";
  if (rate > 0 && percentage === "0.0") return "0.1% 미만";
  return percentage + "%";
}
function occupancyText(rate, evidence) {
  const percentage = formatOccupancy(rate);
  if (percentage === "-" || evidence !== "legacy") return percentage;
  return `${rate === 1 ? "전체 마감 표시" : percentage} · 예약 근거 미확인`;
}
function setInitialLoading(loading) {
  if (loading) {
    if (initialControls) return;
    initialControls = new Map($$(".app-shell button, .app-shell input, .app-shell select, .app-shell textarea, .desk-tools-panel button").map(control => [control, control.disabled]));
    initialControls.forEach((disabled, control) => control.disabled = true);
  } else if (initialControls) {
    initialControls.forEach((disabled, control) => control.disabled = disabled);
    initialControls = null;
  }
  $("main")?.setAttribute("aria-busy", String(loading));
}
function showView(next) {
  if (["catalog", "summary", "changes"].includes(next)) {
    if (next === "changes") CampingDesk.filter("issue");
    next = "desk";
  }
  view = next;
  $("#pageTitle").textContent = titles[next];
  $$("nav button").forEach((b) =>
    b.classList.toggle("active", b.dataset.view === next),
  );
  $$(".view").forEach((el) =>
    el.classList.toggle("hidden", el.id !== next + "View"),
  );
  render();
  if (next === "history" && data?.cloud) {
    api("/api/jobs").then(result => {
      data.jobs = result.jobs;
      renderJobs(); icons();
    }).catch(error => toast(error.message, true));
  }
}
async function refresh(force = false) {
  if (requesting) {
    await requesting.catch(() => {});
    if (!force) return;
  }
  const request = api("/api/state");
  requesting = request;
  try {
    const previousEntry = data ? JSON.stringify(current()) : null;
    data = await request;
    data.entries = orderedEntries(data.entries, data.display_order);
    hydrateSavedRoomMatches(data.entries);
    setInitialLoading(false);
    if (pendingSave && data.job.id === pendingSave.id && !data.busy) {
      const saved = pendingSave;
      pendingSave = null;
      if (["completed", "issues"].includes(data.job.state)) {
        const job = await api('/api/job', {id: saved.id});
        activeKey = job.response?.keys?.[0] || saved.key;
        drawerDirty = false;
        renderInspector();
        toast(data.job.state === "completed" ? "저장 및 수집 완료" : "수정은 저장됐습니다. 수집 확인이 필요한 항목이 있습니다.");
      } else {
        toast("저장 작업이 완료되지 않았습니다. 입력 내용은 유지됩니다. 활동 로그를 확인해 주세요.", true);
      }
    }
    if (pendingAdd && (!data.busy || data.job.id !== pendingAdd.id)) {
      const pending = pendingAdd;
      const currentJob = data.job.id === pending.id;
      const job = currentJob ? data.job : data.cloud ? await api("/api/job", {id:pending.id})
        : data.jobs?.find(item => item.id === pending.id);
      if (!job || ["completed","issues","failed","stopped","interrupted"].includes(job.state)) {
        pendingAdd = null;
        const found = currentJob && ["completed","issues"].includes(job.state)
          ? data.discoveries?.find(d => d.company_id === pending.values.company_id && d.verified) : null;
        const error = found ? "" : ["failed","stopped","interrupted"].includes(job?.state) ? job.message :
          "이 업체의 객실 목록을 확인하지 못했습니다. 객실을 비워 두고 먼저 등록할 수 있습니다.";
        if ($("#dialog").open && $("#addLink")) openAddCamp({...pending.values, found, error});
      }
    }
    let finishedReview = null;
    if (pendingReview && (!data.busy || data.job.id !== pendingReview.id)) {
      const job = data.job.id === pendingReview.id ? data.job : await api("/api/job", {id: pendingReview.id});
      if (["completed", "issues"].includes(job.state)) {
        finishedReview = pendingReview;
        clearSavedReview(finishedReview);
        pendingReview = null;
      } else if (["failed", "interrupted", "stopped"].includes(job.state)) {
        toast("객실 확인 내용을 저장하지 못했습니다. 입력 내용을 확인하고 다시 저장해 주세요.", true);
        pendingReview = null;
      }
    }
    if (!$("#checkin").value) $("#checkin").value = data.today;
    selected = new Set(
      [...selected].filter((k) => data.entries.some((e) => e.key === k)),
    );
    $("#connection").dataset.status = data.preview ? "preview" : "ok";
    $("#connection").textContent = data.preview ? "미리보기 · 연결 전" : data.cloud ? "클라우드 연결됨" : "PC 연결됨";
    $("#version").textContent = "화면 2.23.3" + (data.version && !data.preview ? " · 수집기 " + data.version : "");
    if (data.cloud) {
      for (const link of document.querySelectorAll(".file-links a")) {
        const role = link.dataset.role || link.getAttribute("href").split("/").at(-1);
        link.dataset.role = role;
        link.href = data.downloads?.[role] || data.drive_url;
        link.removeAttribute("download");
        link.target = "_blank";
        link.rel = "noopener";
      }
    }
    render();
    if (finishedReview) notifyReviewSaved(finishedReview.keys);
    if (previousEntry !== null && !drawerDirty && previousEntry !== JSON.stringify(current())) renderInspector();
    return true;
  } catch (e) {
    $("#connection").dataset.status = "error";
    $("#connection").textContent = "연결 끊김";
    CampingDesk.reportError(e.message, !data);
    if (!data)
      $("#catalogRows").innerHTML =
        `<tr><td colspan="5">${empty(e.message, "wifi-off")}</td></tr>`;
    return false;
  } finally {
    if (requesting === request) requesting = null;
  }
}
function unstartedCollectionFailure(job) {
  if (!job || job.kind !== "collect" || !["failed", "interrupted"].includes(job.state)
      || job.worker_started === true || Number(job.completed || 0) > 0) return false;
  const message = String(job.message || "");
  const githubFailure = /\bGITHUB_[A-Z_]+\b/.test(message) || /^GITHUB_[A-Z_]+$/.test(job.startup_failure_code || "");
  const beforeCollection = job.worker_started === false || /(?:객실\s*수집|수집\s*시작)\s*전/.test(message)
    || ["startup", "authenticate", "lock", "load_job", "save_nonce", "save_claim", "read_bundle"].includes(job.stage);
  return githubFailure && beforeCollection;
}
function renderJobAlert() {
  const warning = data?.daily_warning || "";
  $("#dailyWarning").classList.toggle("hidden", !warning);
  $("#dailyWarning").textContent = warning;
  const job = data?.job, failed = ["failed", "interrupted"].includes(job?.state);
  $("#jobAlert").classList.toggle("hidden", !failed);
  $("#jobAlertMessage").textContent = failed ? job.message || "작업을 완료하지 못했습니다." : "";
  $("#jobStartupRecovery").classList.toggle("hidden", !unstartedCollectionFailure(job));
  $("#reviewStartupRetry").disabled = !data || data.busy || !unstartedCollectionFailure(job);
}
function renderAiMonitor() {
  if (!data) return;
  const button = $("#deskAiCollect"), strip = $("#deskAiStatus"), monitor = data.ai_monitor;
  const supported = data.cloud === true && Object.hasOwn(data, "ai_monitor");
  const observation = monitor?.booking_observation;
  const pending = ["collecting", "waiting", "working"].includes(monitor?.state)
    || ["awaiting_catalog", "waiting", "running"].includes(observation?.state);
  const sending = aiDispatching || CampingDesk.working?.();
  $("#collectAll").disabled = sending || data.busy || !data.entries.some(e => !e.archived && !e.held);
  button.hidden = !supported || view !== "desk";
  button.disabled = $("#collectAll").disabled || pending;
  strip.hidden = !supported || !monitor?.message;
  if (!strip.hidden) {
    const catalog = monitor.schema_type === "catalog";
    $("#deskAiTitle").textContent = observation ? "AI 자동 수집" : catalog ? "AI 정보 수집" : "예약 수집 검토";
    const cadence = monitor.state === "waiting" && !monitor.scheduled_date ? "요청 확인은 시간당 1회" : "";
    const bookingStatus = observation ? [observation.date, (observation.message || "예약 수집 대기")
      .replace(/^\d{4}-\d{2}-\d{2}\s+/, "")].filter(Boolean).join(" ") : "";
    $("#deskAiMessage").textContent = [bookingStatus, catalog ? "기준단가 원장" : monitor.date, monitor.message, cadence].filter(Boolean).join(" · ");
    strip.dataset.state = monitor.state || "";
    const id = observation?.manifest || monitor.result_manifest || monitor.base_manifest;
    const receipt = $("#deskAiReceipt");
    receipt.textContent = observation?.manifest ? "당일 예약 저장 기록" : catalog ? "기준단가 저장 기록" : "저장 기록 열기";
    receipt.hidden = !/^[A-Za-z0-9_-]{12,160}$/.test(id || "");
    if (receipt.hidden) receipt.removeAttribute("href");
    else receipt.href = "https:\x2f\x2fdrive.google.com/open?id=" + encodeURIComponent(id);
  }
}
function prepareReviewRetry() {
  if (!data || data.busy || !unstartedCollectionFailure(data.job)) return;
  if (drawerDirty) throw new Error("입력한 내용을 먼저 저장해 주세요.");
  reviewFilter = "all";
  $("#reviewSearch").value = "";
  $("#reviewMatchFilter").value = "all";
  $("#batchCollectScope").value = "all";
  $$("[data-review-filter]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.reviewFilter === "all")));
  proposalSignature = "";
  showView("changes");
  $("#deskSearch").focus();
  toast("점검 대상과 날짜를 확인한 뒤 전체 수집을 다시 요청하세요.");
}
function render() {
  if (!data) return;
  renderJobAlert();
  renderAiMonitor();
  const active = data.entries.filter((e) => !e.archived),
    counted = active.filter(normal);
  const complete = active.filter(catalogMatched);
  const reviewed = active.filter(e => e.catalog_match || savedMatch(e)).length;
  const grouped = active.filter(e => !catalogMatched(e) && e.catalog_group_match?.status === "matched").length;
  $("#metricTotal").textContent = active.length;
  $("#metricRooms").textContent =
    "DB 목록 " + active.reduce((s, e) => s + e.rooms.length, 0).toLocaleString() + "개";
  $("#metricMatch").textContent = reviewed ? complete.length : "—";
  $("#metricMatchRooms").textContent = reviewed
    ? `최근 원본 대조 · 판정 ${reviewed}/${active.length}분류${grouped ? ` · 묶음 원본 확인 ${grouped}분류 별도` : ""}` : "저장된 객실 대조 기록 없음";
  $("#metricNormal").textContent = counted.length;
  $("#metricNormalRooms").textContent = `객실 ${counted.reduce((sum, e) => sum + (e.result.total || 0), 0).toLocaleString()}개 · 선택일 기준`;
  const issues = reviewEntries(), roomReviews = issues.filter(needsRoomReview).length;
  $("#metricIssue").textContent = roomReviews;
  $("#metricIssueDetail").textContent = `객실 연결 후 예약·금액 확인 ${issues.length - roomReviews}개 분류`;
  $("#metricChanged").textContent =
    active.filter(pendingCollection).length + "개 분류 재집계 대기";
  $("#editOrder").disabled = $("#catalogOrder").disabled = active.length < 2;
  $("#collectIssues").disabled = data.busy || !active.some(needsAttention);
  const latest = data.entries
    .map((e) => e.result?.checked_at || "")
    .sort()
    .at(-1);
  $("#metricLast").textContent = latest
    ? latest.slice(5, 10).replace("-", ".")
    : "-";
  $("#metricDate").textContent = latest
    ? latest.slice(11, 16) + " 확인"
    : "수집 기록 없음";
  $("#changeCount").textContent = roomReviews;
  $("#deskOrder").disabled = data.busy || active.length < 2;
  $("#addCamp").disabled = data.busy || CampingDesk.working();
  $("#stop").classList.toggle("hidden", !data.busy);
  $("#jobLabel").textContent = data.busy
    ? jobTitle(data.job)
    : "활동 로그";
  $("#jobMessage").textContent = data.job.message;
  $("#progress").max = Math.max(data.job.total, 1);
  $("#progress").value = data.job.completed;
  $("#selectedCount").textContent = selected.size + "개 선택";
  const inTrash = $("#statusFilter").value === "archived";
  for (const id of ["scanSelected", "collectSelected", "bulkEdit"])
    $("#" + id).disabled = data.busy || !selected.size || inTrash;
  const remove = $("#archive"), actionLabel = inTrash ? "선택 항목 복원" : "선택 항목 삭제";
  remove.disabled = data.busy || !selected.size;
  if (remove.title !== actionLabel) remove.innerHTML = icon(inTrash ? "archive-restore" : "trash-2");
  remove.title = actionLabel;
  remove.setAttribute("aria-label", actionLabel);
  remove.classList.toggle("danger", !inTrash);
  if (view === "desk") CampingDesk.render();
  if (view === "catalog") renderCatalog();
  if (view === "summary") renderSummary();
  if (view === "changes") renderChanges();
  if (view === "discovery") renderDiscoveries();
  if (view === "history") renderJobs();
  icons();
}
function occupancyEvidence(record) {
  if (!record) return "unknown";
  if (record.occupancy_evidence === undefined) return "legacy";
  return ["verified", "closed"].includes(record.occupancy_evidence) ? record.occupancy_evidence : "unknown";
}
function rawObservationText(raw) {
  if (!Number.isInteger(raw?.closed) || !Number.isInteger(raw.total) || raw.total <= 0 || raw.closed < 0 || raw.closed > raw.total) return "";
  return `마감 관측 ${raw.closed}/${raw.total} · 실제 매진 미확인`;
}
function observationReason(record) {
  return typeof record?.observation_reason === "string" ? record.observation_reason.trim() : "";
}
function ledgerUnitPrice(room) {
  return ["manual", "catalog_high"].includes(room?.price_source) &&
    Number.isSafeInteger(room.price_amount) && room.price_amount > 0 && room.price_amount <= 100000000 ? room.price_amount : null;
}
function ledgerSummaryRevenue(record) {
  if (!Number.isInteger(record?.total) || record.total <= 0 ||
      !Number.isInteger(record.reserved) || record.reserved < 0 || record.reserved > record.total) return null;
  if (record.reserved === 0) return 0;
  if (Object.hasOwn(record,"priced_reserved") && record.priced_reserved !== record.reserved) return null;
  return record.price_basis === "ledger" && Number.isSafeInteger(record.revenue) &&
    record.revenue > 0 ? record.revenue : null;
}
function historyLedgerRevenue(row) {
  const sales = row.selected_day_sales;
  if (sales && sales.date === row.date && sales.reserved === row.reserved && sales.total === row.total)
    return ledgerSummaryRevenue(sales);
  return ledgerSummaryRevenue(row);
}
function businessValue(e, mode = "adjusted") {
  const r = e.result;
  const plans = r?.duplicate_rate_plans || {}, groups = r?.excluded_group_offers || {};
  const omitted = new Set([...Object.keys(plans), ...Object.keys(groups)]);
  const expected = e.rooms.length - omitted.size;
  const validInventory = [...omitted].every(name => e.rooms.includes(name))
    && Object.values(plans).every(base => !omitted.has(base) && e.rooms.includes(base))
    && (r?.physical_room_count == null ? omitted.size === 0 : r.physical_room_count === expected);
  const evidence = occupancyEvidence(r);
  const valid = (evidence === "verified" || evidence === "legacy") && normal(e) && !e.archived && Number.isInteger(r.total) && r.total > 0
    && validInventory && r.total === expected && Number.isInteger(r.reserved) && r.reserved >= 0 && r.reserved <= r.total;
  const currentResult = r?.date === $("#checkin").value && !r.stale && !e.archived && !e.changed && !e.proposal?.changed && !e.review_recollection_pending;
  const confirmedClosed = evidence === "closed" && currentResult;
  let revenue = null;
  if (valid) {
    const sales = r.selected_day_sales;
    if (sales && sales.date === r.date && sales.reserved === r.reserved && sales.total === r.total) {
      revenue = ledgerSummaryRevenue(sales);
    } else if (Array.isArray(r.room_checks)) {
      const booked = r.room_checks.filter(c => c?.matched && c.sale_confirmed === true && !omitted.has(c.room));
      if (booked.length === r.reserved && new Set(booked.map(c => c.room)).size === booked.length &&
          booked.every(c => e.rooms.includes(c.room) && ledgerUnitPrice(c) !== null)) {
        revenue = booked.reduce((sum,c) => sum + c.price_amount, 0);
      }
    } else {
      revenue = ledgerSummaryRevenue(r);
    }
  }
  const raw = {valid, evidence, confirmedClosed, rawObservation:currentResult ? r.raw_observation : null,
    observation_reason:currentResult ? observationReason(r) : "",
    reserved: valid ? r.reserved : 0, total: valid ? r.total : 0,
    rate: valid ? r.reserved / r.total : null, revenue};
  return operatingValue(raw, valid ? e.business_adjustment : null, r?.date, mode);
}
function operatingValue(raw, adjustment, date, mode) {
  const a = adjustment?.policy_version === "weekday-off-v2" && adjustment.date === date ? adjustment : null;
  const closed = raw.valid && a?.assumed_closed === true && a.day_type === "weekday"
    && a.reason === "weekday_average_full" && a.sufficient === true
    && a.weekday_rate === 1 && Number.isFinite(a.weekend_rate) && a.weekend_rate >= 0 && a.weekend_rate < 1;
  return {...raw, rawRate: raw.rate, rawRevenue: raw.revenue, assumption: a, closed: mode === "adjusted" && closed,
    ...(mode === "adjusted" && closed ? {reserved:0, total:0, rate:null, revenue:0} : {})};
}
function operatingLabel(value) {
  if (value.confirmedClosed) return "영업 제외 확인";
  if (value.evidence === "unknown") return observationReason(value) || "예약 확인 근거 부족";
  if (!value.valid) return "집계 제외";
  if (!value.assumption) return "보정 자료 갱신 대기";
  return ({weekday_average_full:"평일 미영업 추정",
    insufficient:"평균 비교 자료 부족", weekend:"금·토 주말", unchanged:"보정 없음"})[value.assumption.reason] || "보정 없음";
}
function occupancyValueText(value) {
  if (value.confirmedClosed) return "영업 제외 확인";
  if (value.closed) return "미영업 추정";
  if (value.evidence === "unknown") return rawObservationText(value.rawObservation) || "-";
  return occupancyText(value.rate, value.evidence);
}
function historyValue(h, mode) {
  const evidence = occupancyEvidence(h), valid = evidence === "verified" || evidence === "legacy";
  return {...h, ...operatingValue({valid, evidence, confirmedClosed:evidence === "closed", rawObservation:h.raw_observation, reserved:h.reserved,
    total:h.total, rate:h.rate, revenue:historyLedgerRevenue(h)}, valid ? h.business_adjustment : null, h.date, mode),
    rawReserved:h.reserved, rawTotal:h.total};
}
const expandedCompanies = new Set();
function companies(entries) {
  const groups = new Map();
  for (const e of entries) {
    if (e.archived) continue;
    const id = String(e.company_id || e.key);
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(e);
  }
  return groups;
}
function companyName(group) {
  const e = group[0];
  return e.major && e.major !== e.sheet_title ? e.major + " / " + e.sheet_title : e.sheet_title || e.major;
}
function rollup(values, expected = values.length) {
  const valid = values.filter(v => v.valid), priced = valid.filter(v => v.revenue != null);
  const sum = (rows, field) => rows.reduce((n,v) => n + v[field], 0);
  const closedCount = values.filter(v => v.confirmedClosed).length;
  const complete = values.length === expected && valid.length + closedCount === expected;
  const total = complete ? sum(valid, "total") : 0, reserved = complete ? sum(valid, "reserved") : 0;
  const verified = valid.filter(v => v.evidence === "verified").length;
  return {valid:complete && valid.length > 0, complete, observed:valid.length, priced:priced.length, total, reserved,
    rate:total ? reserved/total : null, revenue:complete && priced.length === valid.length && priced.length ? sum(priced,"revenue") : null,
    evidence:complete && valid.length ? (verified === valid.length ? "verified" : "legacy") : (complete && closedCount ? "closed" : "unknown"),
    verified, closedCount, confirmedClosed:complete && closedCount > 0 && closedCount === expected,
    closed:complete && valid.length > 0 && valid.every(v => v.closed)};
}
function companyLabel(group) {
  if (group.length === 1) return companyName(group);
  const first = group[0], common = group.every(e => e.major === first.major);
  if (common && first.major?.includes(" ")) return first.major;
  const titles = group.map(e => e.sheet_title.split(/[ (]/)[0]);
  const prefix = titles.every(t => t === titles[0]) ? titles[0] : first.sheet_title.split(/[ (]/)[0];
  return [first.major, prefix].filter(Boolean).join(" / ");
}
function unitDetail(e, value) {
  const booked = new Set(e.result?.reserved_rooms || []);
  const checked = value.valid && (e.result.reserved === 0 || e.result.reserved === e.result.total ||
    (Array.isArray(e.result.reserved_rooms) && booked.size === e.result.reserved && [...booked].every(r=>e.rooms.includes(r))));
  return e.rooms.map((room,i) => {
    const groupReason = e.result?.excluded_group_offers?.[room] || e.result?.group_offer_reviews?.[room];
    if (typeof groupReason === "string") return `<tr class="unit-row"><td>　　${esc(room)}</td><td colspan="6">${esc(groupReason)}</td></tr>`;
    const baseRoom = e.result?.duplicate_rate_plans?.[room];
    if (typeof baseRoom === "string") return `<tr class="unit-row"><td>　　${esc(room)}</td><td>연박 요금제 · 객실 수 제외</td><td colspan="5">${esc(baseRoom)}</td></tr>`;
    const sold = checked && (e.result.reserved === e.result.total || booked.has(room));
    const check = (e.result?.room_checks || []).find(item => item.room === room);
    const price = ledgerUnitPrice(check);
    const amount = !checked ? null : value.closed || !sold ? 0 : price;
    const priceLabel = price === null ? "원장 단가 미확인" : check.price_source === "manual" ? "직접 입력" : "AI 원장 최고가";
    return `<tr class="unit-row"><td>　　${esc(room)}</td><td>${value.confirmedClosed ? "영업 제외 확인" : !checked ? "미확인" : value.closed ? "미영업 추정" : sold ? "예약 마감" : "마감 아님"}</td><td></td><td>${money(price)}</td><td>${money(amount)}</td><td>${priceLabel}</td><td><button class="icon-button" data-unit-price="${e.key}" data-unit-index="${i}" title="이 동의 단가 수정" aria-label="${esc(room)} 단가 수정" ${data.busy ? "disabled" : ""}>${icon("pencil")}</button></td></tr>`;
  }).join("");
}
function renderSummary() {
  if (!data) return;
  $("#refreshBusiness").disabled = data.busy;
  const query = $("#summarySearch").value.trim().toLocaleLowerCase();
  const groups = [...companies(data.entries)].filter(([,g]) => g.some(e=>[e.major,e.sheet_title,e.company_id,e.region,...e.rooms].join(" ").toLocaleLowerCase().includes(query)));
  const entries = groups.flatMap(([,g])=>g);
  const signature = JSON.stringify([query, [...expandedCompanies], businessMode, data.busy, $("#checkin").value, entries.map(e => [e.company_id, e.key, e.major, e.sheet_title, e.price, e.price_amount, e.rooms, e.result, e.business_adjustment, e.changed, e.proposal?.changed, e.proposal?.error])]);
  if (signature === businessSignature) return;
  businessSignature = signature;
  const groupStates = groups.map(([,g]) => g.map(e => businessValue(e, businessMode)));
  const eligibleGroups = groupStates.filter(values => rollup(values).complete);
  const values = eligibleGroups.flat(), valid = values.filter(v => v.valid);
  const priced = valid.filter(v => v.revenue !== null), total = valid.reduce((n,v)=>n+v.total,0);
  const reserved = valid.reduce((n,v)=>n+v.reserved,0), revenue = priced.reduce((n,v)=>n+v.revenue,0);
  const rateEvidence = valid.some(v=>v.evidence === "legacy") ? "legacy" : "verified";
  const closed = valid.filter(v=>v.closed).length, rawPriced = valid.filter(v=>v.rawRevenue !== null);
  const rawRevenue = rawPriced.reduce((n,v)=>n+v.rawRevenue,0);
  $("#businessMetrics").innerHTML = `<div><span>${businessMode === "adjusted" ? "보정 가동률 · 영업일 기준" : "원본 가동률 · 마감 기준"}</span><strong>${occupancyText(total ? reserved / total : null, rateEvidence)}</strong><small>집계 ${reserved} / ${total}객실 · 캠핑장 ${eligibleGroups.length}/${groups.length}곳 · 미영업 추정 ${closed}분류 제외</small></div><div><span>${businessMode === "adjusted" ? "보정 예상매출" : "원본 예상매출"}</span><strong>${priced.length ? money(revenue) : "-"}</strong><small>원본 ${rawPriced.length ? money(rawRevenue) : "-"} · 미확인 금액은 합산 제외</small></div><div><span>집계 캠핑장</span><strong>${eligibleGroups.length} / ${groups.length}</strong><small>점검·미확인 캠핑장 ${groups.length - eligibleGroups.length}곳 제외 · 검증된 분류 ${valid.length}개</small></div>`;
  $("#summaryCoverage").textContent = `${$("#checkin").value} · 업체 ${groups.length}곳 · 객실 분류 ${entries.length}개`;
  $("#businessRows").innerHTML = groups.map(([id,g]) => {
    const open = expandedCompanies.has(id), groupValues = g.map(entry => businessValue(entry,businessMode));
    const v = rollup(groupValues);
    const coverage = v.confirmedClosed ? "영업 제외 확인"
      : !v.complete ? "점검 필요 · 캠핑장 전체 제외" : "집계 완료";
    const rate = v.complete ? occupancyValueText(g.length === 1 ? groupValues[0] : v) : "집계 제외";
    const header = `<tr class="company-row"><td><button class="camp-name" data-company-toggle="${esc(id)}" aria-expanded="${open}"><strong>${icon(open ? "chevron-down" : "chevron-right")} ${esc(companyLabel(g))}</strong><small>${esc(id)} · ${g.length}개 분류</small></button></td><td>${v.valid ? v.reserved+" / "+v.total : "-"}</td><td>${rate}${v.rate !== null && v.observed < g.length ? `<small>부분 집계 ${v.observed}/${g.length}분류</small>` : ""}</td><td></td><td>${money(v.revenue)}</td><td>${coverage}<small>수집 ${v.observed}/${g.length} · 금액 ${v.priced}/${g.length}</small></td><td><button class="icon-button" data-company-trend="${esc(id)}" title="업체 전체 추이" aria-label="${esc(companyLabel(g))} 전체 추이">${icon("chart-no-axes-combined")}</button></td></tr>`;
    if (!open) return header;
    return header + g.map((e,i) => {
    const value = groupValues[i];
    return `<tr><td><strong>${esc(e.major)}</strong><small>${esc(e.sheet_title)}</small></td><td>${value.valid ? `${e.result.reserved} / ${e.result.total}` : `- / ${e.result?.physical_room_count ?? e.rooms.length}`}</td><td>${occupancyValueText(value)}</td><td>${money(e.price_amount)}</td><td>${value.revenue === null ? (value.valid ? "금액 미입력" : "집계 제외") : money(value.revenue)}</td><td>${badge(e)}<small class="operating-reason">${esc(operatingLabel(value))}</small></td><td><button class="icon-button" data-summary-edit="${e.key}" title="객실·금액 수정" aria-label="${esc(e.sheet_title)} 수정">${icon("pencil")}</button><button class="icon-button" data-summary-history="${e.key}" title="누적 현황" aria-label="${esc(e.sheet_title)} 누적 현황">${icon("chart-no-axes-combined")}</button><button class="icon-button" data-summary-collect="${e.key}" title="이 항목 재수집" aria-label="${esc(e.sheet_title)} 재수집" ${data.busy ? "disabled" : ""}>${icon("refresh-cw")}</button></td></tr>`;
  }).map((row,i)=>row + (g[i].rooms.length === 1 && g[i].rooms[0] === g[i].sheet_title ? "" : unitDetail(g[i], groupValues[i]))).join("");
  }).join("") || `<tr><td colspan="7">${empty(query ? "검색 결과가 없습니다" : "야영장을 추가해 주세요", "tent-tree")}</td></tr>`;
  $$("[data-summary-edit]").forEach(button => {
    const key = button.dataset.summaryEdit, entry = entries.find(e => e.key === key);
    const name = button.closest("tr").querySelector("td");
    name.innerHTML = `<button class="camp-name" data-summary-history="${key}" aria-label="${esc(entry.sheet_title)} 추이 보기"><strong>${esc(entry.major)}</strong><small>${esc(entry.sheet_title)}</small></button>`;
    button.parentElement.insertAdjacentHTML("beforeend", `<button class="icon-button" data-summary-copy="${key}" title="복사하여 추가" aria-label="${esc(entry.sheet_title)} 복사" ${data.busy ? "disabled" : ""}>${icon("copy-plus")}</button><button class="icon-button danger" data-summary-delete="${key}" title="목록에서 삭제" aria-label="${esc(entry.sheet_title)} 삭제" ${data.busy ? "disabled" : ""}>${icon("trash-2")}</button>`);
  });
}
const historyDay = 86400000;
const chartLegend = '<div class="chart-legend"><p>● 확인값 · △ 기존 마감 기록 · ○ 보정 추정</p><p><span class="chart-line chart-line-legacy"></span>기존 마감 기록 추이 · <span class="chart-line chart-line-gap"></span>미수집 구간 연결선 · 수치 없음</p><p>음영은 기록 또는 확인값 없음</p></div>';
const redrawHistoryChart = new WeakMap();
function historyStamp(date) {
  if (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const stamp = Date.parse(date + "T00:00:00Z");
  return Number.isFinite(stamp) && new Date(stamp).toISOString().slice(0, 10) === date ? stamp : null;
}
function cleanHistory(history) {
  const days = new Map();
  for (const h of history) {
    const date = String(h?.date || "").slice(0, 10), stamp = historyStamp(date);
    if (stamp === null) continue;
    const evidence = occupancyEvidence(h);
    const validCounts = Number.isInteger(h.total) && h.total > 0 && Number.isInteger(h.reserved) && h.reserved >= 0 && h.reserved <= h.total;
    if (evidence === "closed" || evidence === "unknown" || !validCounts) {
      days.set(date, {...h, date, stamp, occupancy_evidence:evidence === "closed" ? "closed" : "unknown",
        total:null, reserved:null, rate:null, revenue:null});
      continue;
    }
    days.set(date, {...h, date, stamp, rate: h.reserved / h.total, revenue: historyLedgerRevenue(h)});
  }
  return [...days.values()].sort((a, b) => a.stamp - b.stamp);
}
function groupHistory(series, mode) {
  const dates = new Map();
  series.forEach((history, index) => {
    for (const h of history) {
      if (!dates.has(h.date)) dates.set(h.date, []);
      dates.get(h.date).push({...historyValue(h, mode), categoryIndex:index});
    }
  });
  return [...dates].sort(([a],[b])=>a.localeCompare(b)).map(([date,rows]) => {
    const cohort = field => JSON.stringify(rows.filter(row => row.valid && Number.isFinite(row[field]))
      .map(row => [row.categoryIndex,row.total,row.evidence]));
    const unknown = rows.filter(row => row.evidence === "unknown");
    return {...rollup(rows, series.length), date, stamp:rows[0].stamp, rawTotal:rows.reduce((n,r)=>n+r.rawTotal,0),
      rawReserved:rows.reduce((n,r)=>n+r.rawReserved,0), expected:series.length,
      estimateApplied:rows.some(row => row.closed), rateCohort:cohort("rate"), revenueCohort:cohort("revenue"),
      unknownCount:unknown.length, observationReasons:[...new Set(unknown.map(observationReason).filter(Boolean))]};
  });
}
function historyWindow(history, days, endDate) {
  const end = historyStamp(endDate) ?? history.at(-1)?.stamp;
  if (end === undefined) return null;
  const records = history.filter(point => point.stamp <= end);
  const start = days ? end - (days - 1) * historyDay : records[0]?.stamp ?? end;
  return {start, end, points:records.filter(point => point.stamp >= start)};
}
function historyPeriod({start, end}) {
  const date = stamp => new Date(stamp).toISOString().slice(0, 10);
  return start === end ? date(end) : `${date(start)} ~ ${date(end)}`;
}
function editUnitPrice(e, i) {
  const room = e.rooms[i], revision = data.revision, split = e.rooms.length > 1;
  const day = $("#checkin").value;
  const source = {company_id:e.company_id, region:e.region, major:e.major, sheet_title:e.sheet_title,
    rooms:e.rooms, price:e.price, room_authority:e.room_authority};
  openDialog(room + " · 1박 단가", `<label>단가 (원)<input type="number" id="unitAmount" min="0" step="1" value="${e.price_amount ?? ""}"></label>
    ${split ? '<p>이 동만 별도 분류로 옮기고 두 분류를 재수집합니다. 나머지 객실 단가와 이전 날짜 기록은 유지합니다.</p>' : ""}`,
    [["취소",()=>$("#dialog").close()], [split ? "분리 저장 후 선택 수집" : "단가 저장", async ()=>{
      const input = $("#unitAmount"), amount = input.valueAsNumber;
      if (!input.value || !Number.isSafeInteger(amount) || amount < 0) throw new Error("0 이상의 원 단위 금액을 입력해 주세요.");
      const price = amount < 1000 ? amount + "원" : String(amount);
      let edits = [{...source,key:e.key,price}];
      if (split) {
        const base = (e.sheet_title+" "+room).replace(/[:\\/?*\[\]]/g," ").trim();
        const used = new Set(data.entries.map(x=>x.sheet_title.toLowerCase()));
        let title = base.slice(0,31);
        for (let n=2; used.has(title.toLowerCase()); n++) title = base.slice(0,30-String(n).length)+" "+n;
        edits = [{...source,key:e.key,rooms:e.rooms.filter((_,j)=>i!==j),room_authority:"manual"},
          {...source,sheet_title:title,rooms:[room],price,room_authority:"manual"}];
      }
      const saved = await api("/api/apply",{revision,edits,...(split && data.cloud ? {collect_after:true,wait_for_completion:true,date:day} : {})});
      $("#dialog").close(); await refresh(true);
      if (split && !data.cloud) await start("collect",saved.keys);
      toast(saved.queued ? "저장 요청을 접수했습니다." : saved.collection_state === "issues" ? "단가 저장 완료 · 수집 확인 필요" : "동별 단가를 저장했습니다.");
    },true]]);
}
async function openTrend(key, group = null) {
  const entry = data.entries.find(e => e.key === key);
  if (!entry) return;
  const request = {key, entry, group, days:90, endDate:$("#checkin").value, history:[], mode:businessMode};
  activeTrend = request;
  openDialog(`${group ? companyLabel(group)+" · 업체 전체" : companyName([entry])} · 누적 추이`, '<div id="trendLoading" role="status">누적 자료 불러오는 중</div>', [["닫기", () => $("#dialog").close()]]);
  try {
    const series = await Promise.all((group || [entry]).map(async e=>cleanHistory((await api("/api/history?key=" + encodeURIComponent(e.key))).history || [])));
    if (activeTrend !== request || !$("#dialog").open || !$("#trendLoading")) return;
    request.series = series;
    request.history = group ? groupHistory(series,request.mode) : series[0];
    if (!request.history.length) {
      $("#dialogBody").innerHTML = empty("저장된 정상 수집 자료가 없습니다", "chart-no-axes-combined"); icons(); return;
    }
    $("#dialogBody").innerHTML = `<div class="trend-toolbar"><div class="review-filters" role="group" aria-label="추이 기간">${[7,30,90,0].map(days=>`<button data-trend-days="${days}" aria-pressed="${days === 90}">${days ? days + "일" : "전체"}</button>`).join("")}</div><span id="trendPeriod" class="muted"></span></div><div id="trendMetrics" class="business-metrics"></div><div class="trend-charts"><section><h3>가동률 추이</h3><canvas id="trendRate" tabindex="0" aria-label="날짜별 가동률 그래프. 방향키로 날짜 선택" aria-describedby="trendRateValue"></canvas><output id="trendRateValue"></output></section><section><h3>예상 매출 추이</h3><canvas id="trendRevenue" tabindex="0" aria-label="날짜별 예상 매출 그래프. 방향키로 날짜 선택" aria-describedby="trendRevenueValue"></canvas><output id="trendRevenueValue"></output></section></div>${chartLegend}<div class="trend-table-scroll"><table class="history-table"><thead><tr><th>체크인 날짜</th><th>마감 / 전체</th><th>가동률</th><th>기준 금액</th><th>예상 매출</th></tr></thead><tbody id="trendRows"></tbody></table></div><p class="history-disclaimer">체크인 날짜별 마지막 정상 수집 기록입니다. 같은 날짜의 재수집은 중복 합산하지 않습니다. 마감 기준 추정치이며 실제 매출과 다를 수 있습니다. 수집하지 않은 날짜와 미입력 금액은 0으로 채우지 않습니다.</p>`;
    $(".trend-toolbar").insertAdjacentHTML("afterbegin", `<div class="review-filters" role="group" aria-label="추이 계산 기준"><button data-trend-mode="adjusted">보정</button><button data-trend-mode="raw">원본</button></div>`);
    $(".trend-table-scroll thead tr").insertAdjacentHTML("beforeend", "<th>영업 보정 사유</th>");
    if (group) $(".trend-table-scroll thead tr").innerHTML = "<th>체크인 날짜</th><th>마감 / 영업 객실</th><th>가동률</th><th>수집 분류</th><th>예상 매출</th><th>금액 확인 분류</th>";
    $("#dialogBody .history-disclaimer").textContent = "일~목 평일, 금·토 주말. 영업 보정은 최근 28일의 평일·주말 마감 패턴을 참고한 추정입니다. 예약 근거가 없는 기존 마감 기록은 별도로 표시합니다. 차트와 표는 체크인 날짜별 마지막 수집 자료를 사용합니다.";
    $$("[data-trend-mode]").forEach(button => button.onclick = () => { request.mode = button.dataset.trendMode; renderTrend(); });
    $$("[data-trend-days]").forEach(button => button.onclick = () => { request.days = Number(button.dataset.trendDays); renderTrend(); });
    renderTrend(); icons();
  } catch (error) {
    if (activeTrend === request && $("#trendLoading")) $("#trendLoading").textContent = error.message;
  }
}
function renderTrend() {
  if (!activeTrend || !$("#trendRows")) return;
  const {days,group,mode,endDate} = activeTrend;
  const history = group ? groupHistory(activeTrend.series,mode) : activeTrend.history;
  const range = historyWindow(history,days,endDate);
  if (!range) return;
  if (!group) range.points = range.points.map(h => historyValue(h,mode));
  const {points,start,end} = range;
  const recorded = points.filter(point => point.valid);
  const total = recorded.reduce((n,h) => n + h.total,0), reserved = recorded.reduce((n,h) => n + h.reserved,0);
  const priced = recorded.filter(h => h.revenue !== null), revenue = priced.reduce((n,h) => n + h.revenue,0);
  const rateEvidence = recorded.some(h => h.evidence === "legacy") ? "legacy" : "verified";
  const partialDays = group ? points.filter(h => !h.complete).length : 0;
  $("#trendPeriod").textContent = `${historyPeriod(range)} · 집계 자료 ${recorded.length}/${(end - start) / historyDay + 1}일`;
  $$("[data-trend-days]").forEach(button => button.setAttribute("aria-pressed", String(Number(button.dataset.trendDays) === days)));
  $$("[data-trend-mode]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.trendMode === mode)));
  const last = points.at(-1), adjustment = last?.assumption;
  const latest = !last ? '<div><span>선택 기간</span><strong>기록 없음</strong></div>'
    : group ? `<div><span>최근일 분류 기록 · ${esc(last.date)}</span><strong>${last.observed} / ${last.expected}</strong><small>현재 관리 분류 기준 · 예약 근거 확인 ${last.verified}/${last.expected} · 영업 제외 확인 ${last.closedCount}분류</small></div>`
    : `<div><span>최근 28일 마감 기록 · ${esc(last.date)}</span><strong>평일 ${occupancyText(adjustment?.weekday_rate,last.evidence)}</strong><small>주말 ${occupancyText(adjustment?.weekend_rate,last.evidence)} · 표본 ${adjustment?.weekday_days ?? 0} / ${adjustment?.weekend_days ?? 0}일</small></div>`;
  $("#trendMetrics").innerHTML =
    `<div><span>${mode === "adjusted" ? "보정 가동률 · 영업일" : "원본 가동률"}</span><strong>${occupancyText(total ? reserved / total : null,rateEvidence)}</strong><small>집계 ${reserved}/${total}객실 · 미영업 추정 ${recorded.filter(h => h.closed).length}일 제외${group ? ` · 검증 미완료 ${partialDays}일 제외` : ""}</small></div>` +
    `<div><span>${mode === "adjusted" ? "보정" : "원본"} 예상매출 합계</span><strong>${priced.length ? money(revenue) : "-"}</strong><small>금액 기록 ${priced.length}/${recorded.length}일${group && priced.some(h => h.priced < h.expected) ? " · 부분 합계 포함" : ""}</small></div>` + latest;
  $("#trendRows").innerHTML = points.slice().reverse().map(h => {
    const rate = occupancyValueText(h);
    if (group) {
      const counts = h.valid ? `${h.reserved} / ${h.total}` : "-";
      const coverage = `${h.observed} / ${h.expected}${h.evidence === "legacy" ? ` · 근거 확인 ${h.verified}` : ""}`;
      const missingReason = h.unknownCount ? `<small class="chart-observation-note">수집했으나 미확인 ${h.unknownCount}분류${h.observationReasons.length ? " · " + esc(h.observationReasons.join(" · ")) : ""}</small>` : "";
      return `<tr><td>${esc(h.date)}</td><td>${counts}</td><td>${rate}</td><td>${coverage}${missingReason}</td><td>${money(h.revenue)}</td><td>${h.priced} / ${h.expected}</td></tr>`;
    }
    const counts = h.valid ? `${h.rawReserved} / ${h.rawTotal}` : "-";
    return `<tr><td>${esc(h.date)}</td><td>${counts}</td><td>${rate}</td><td>${esc(h.price ?? "-")}</td><td>${money(h.revenue)}</td><td>${esc(operatingLabel(h))}</td></tr>`;
  }).join("") || '<tr><td colspan="6">선택 기간에 기록이 없습니다.</td></tr>';
  drawTrendChart($("#trendRate"),$("#trendRateValue"),range,"rate","#13734d");
  drawTrendChart($("#trendRevenue"),$("#trendRevenueValue"),range,"revenue","#2563a6");
}
function trendPointKind(point, field) {
  const value = point[field];
  if (point.confirmedClosed || point.evidence === "unknown" || !Number.isFinite(value) || value < 0 || (field === "rate" && value > 1)) return null;
  if (point.closed || point.estimateApplied) return "estimate";
  const count = field === "rate" ? point.observed : point.priced;
  if (point.expected && count < point.expected) return "partial";
  if (point.evidence === "legacy") return "legacy";
  return "verified";
}
function trendSeries(range, field) {
  const values = [], segments = [], guides = [], gaps = [];
  const cohort = point => point.expected ? point[field + "Cohort"] : point.total;
  let previous = null, nextDay = range.start;
  for (const point of range.points) {
    const kind = trendPointKind(point, field);
    if (!kind) { previous = null; continue; }
    const sample = {point, kind};
    if (point.stamp > nextDay) gaps.push([nextDay, point.stamp - historyDay]);
    const scope = cohort(point);
    if (previous?.kind === kind && kind !== "estimate" && point.evidence === previous.point.evidence &&
        scope !== undefined && scope === cohort(previous.point)) {
      const elapsed = point.stamp - previous.point.stamp;
      const style = point.evidence === "legacy" ? "legacy" : kind;
      if (elapsed === historyDay) segments.push([previous.point, point, style]);
      else if (elapsed > historyDay && kind !== "partial" && !point.unknownCount && !previous.point.unknownCount) {
        guides.push([previous.point, point]);
      }
    }
    values.push(sample);
    previous = sample;
    nextDay = point.stamp + historyDay;
  }
  if (nextDay <= range.end) gaps.push([nextDay, range.end]);
  return {values, segments, guides, gaps};
}
function trendPointLabel(point, stamp, field) {
  const date = new Date(stamp).toISOString().slice(0, 10);
  if (!point) return `${date} · 정상 수집 기록 없음`;
  if (point.confirmedClosed) return `${date} · 영업 제외 확인`;
  const value = trendPointKind(point, field)
    ? (field === "rate" ? occupancyText(point.rate, point.evidence) : money(point.revenue))
    : (field === "rate" ? "가동률 확인값 없음" : "예상 매출 확인값 없음");
  const details = [value];
  if (field === "rate" && point.total > 0) details.push(`마감 ${point.reserved}/${point.total}객실`);
  if (point.expected) {
    const count = field === "rate" ? point.observed : point.priced;
    details.push(point.complete === false ? `캠핑장 집계 제외 · 객실 ${point.observed}/${point.expected}분류 · 금액 ${point.priced}/${point.expected}분류` : `분류 기록 ${count}/${point.expected}분류`);
    if (point.evidence === "legacy") details.push(`예약 근거 확인 ${point.verified}/${point.expected}분류`);
    if (point.closedCount) details.push(`영업 제외 확인 ${point.closedCount}분류`);
    if (point.unknownCount) details.push(`수집했으나 미확인 ${point.unknownCount}분류`, ...point.observationReasons);
  }
  if (field === "revenue" && point.evidence === "legacy" && Number.isFinite(point.revenue)) {
    details.push("기존 마감 근거");
  }
  if (point.closed) details.push("평일 미영업 추정");
  else if (point.estimateApplied) details.push("미영업 추정 포함");
  else if (point.evidence === "unknown" && !point.expected) {
    const counts = rawObservationText(point.rawObservation), reason = observationReason(point);
    details.push(...new Set([counts,reason].filter(Boolean)));
    if (!counts && !reason) details.push("예약 확인 근거 부족");
  }
  return date + " · " + details.join(" · ");
}
function drawTrendChart(canvas, output, range, field, color, compact = false) {
  const {start,end,points} = range;
  const {values,segments,guides,gaps} = trendSeries(range, field);
  const records = new Map(points.map(point => [point.stamp,point]));
  const latest = values.at(-1)?.point || points.at(-1);
  const defaultLabel = latest ? trendPointLabel(latest,latest.stamp,field) : `${historyPeriod(range)} · 정상 수집 기록 없음`;
  let selectedDay = latest?.stamp ?? end;
  const showValue = stamp => {
    selectedDay = Math.min(end,Math.max(start,stamp));
    output.textContent = trendPointLabel(records.get(selectedDay),selectedDay,field);
  };
  const paint = () => {
    const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = compact ? 120 : 190;
    if (!w) return;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const c = canvas.getContext("2d");
    c.scale(dpr,dpr);
    const max = field === "rate" ? 1 : values.reduce((limit,sample) => Math.max(limit,sample.point[field]),4);
    const left = field === "rate" ? 42 : 52, right = Math.max(left + 1,w - 12);
    const top = 14, bottom = h - 29, center = (left + right) / 2;
    const x = stamp => start === end ? center : left + (right - left) * (stamp - start) / (end - start);
    const y = point => bottom - (bottom - top) * point[field] / max;

    c.fillStyle = "#f0f3f1";
    for (const [from,to] of gaps) {
      const edge = start === end ? left : Math.max(left,x(from - historyDay / 2));
      const farEdge = start === end ? right : Math.min(right,x(to + historyDay / 2));
      c.fillRect(edge,top,farEdge - edge,bottom - top);
    }
    c.font = "11px Malgun Gothic";
    c.lineWidth = 1;
    const ticks = compact ? 2 : 4;
    for (let step = 0; step <= ticks; step++) {
      const value = max * step / ticks, py = bottom - (bottom - top) * step / ticks;
      c.strokeStyle = "#dfe6e3";
      c.beginPath();
      c.moveTo(left,py);
      c.lineTo(right,py);
      c.stroke();
      c.fillStyle = "#687472";
      c.textAlign = "right";
      c.fillText(field === "rate" ? Math.round(value * 100) + "%" :
        value >= 10000 ? (value / 10000).toFixed(1) + "만" : Math.round(value).toLocaleString("ko-KR"), left - 6,py + 4);
    }

    const drawConnection = (previous,point) => {
      c.beginPath();
      c.moveTo(x(previous.stamp),y(previous));
      c.lineTo(x(point.stamp),y(point));
      c.stroke();
    };
    c.strokeStyle = "#a2ada8";
    c.lineWidth = 1.25;
    c.setLineDash([2,5]);
    for (const [previous,point] of guides) drawConnection(previous,point);
    c.strokeStyle = color;
    for (const [previous,point,style] of segments) {
      c.lineWidth = style === "verified" ? 2 : 1.5;
      c.setLineDash(style === "legacy" ? [6,3] : style === "partial" ? [3,2] : []);
      drawConnection(previous,point);
    }
    c.setLineDash([]);
    c.lineWidth = 2;
    for (const {point,kind} of values) {
      const px = x(point.stamp), py = y(point), r = kind === "verified" ? 4 : 4.8;
      c.beginPath();
      if (kind === "verified" || kind === "estimate") c.arc(px,py,r,0,Math.PI * 2);
      else {
        c.moveTo(px,py - r);
        c.lineTo(px + r,kind === "partial" ? py : py + r);
        if (kind === "partial") c.lineTo(px,py + r);
        c.lineTo(px - r,kind === "partial" ? py : py + r);
        c.closePath();
      }
      c.fillStyle = kind === "verified" ? color : "#ffffff";
      c.fill();
      if (kind !== "verified") c.stroke();
    }
    c.fillStyle = "#687472";
    const firstDate = new Date(start).toISOString().slice(0,10), lastDate = new Date(end).toISOString().slice(0,10);
    const fullDate = firstDate.slice(0,4) !== lastDate.slice(0,4);
    const dateLabel = value => fullDate ? value : value.slice(5);
    if (start === end) {
      c.textAlign = "center";
      c.fillText(dateLabel(firstDate),center,h - 7);
    } else {
      c.textAlign = "left";
      c.fillText(dateLabel(firstDate),left,h - 7);
      c.textAlign = "right";
      c.fillText(dateLabel(lastDate),right,h - 7);
    }
    if (!values.length) {
      c.textAlign = "center";
      c.fillText(points.length ? "집계 가능한 값 없음" : "정상 수집 기록 없음",center, (top + bottom) / 2);
    }

    const showDate = event => {
      const px = event.clientX - canvas.getBoundingClientRect().left;
      const fraction = Math.min(1,Math.max(0,(px - left) / (right - left)));
      const stamp = start + Math.round(fraction * (end - start) / historyDay) * historyDay;
      showValue(stamp);
    };
    canvas.onpointermove = showDate;
    canvas.onpointerdown = showDate;
    canvas.onpointerleave = () => {output.textContent = defaultLabel;};
  };
  canvas.onkeydown = event => {
    const target = {ArrowLeft:selectedDay-historyDay, ArrowRight:selectedDay+historyDay, Home:start, End:end};
    if (!Object.hasOwn(target,event.key)) return;
    event.preventDefault();
    showValue(target[event.key]);
  };
  output.textContent = defaultLabel;
  redrawHistoryChart.set(canvas,paint);
  paint();
}
function renderCatalog() {
  const entries = visibleEntries();
  if (!drawerDirty && !entries.some(e => e.key === activeKey)) {
    activeKey = entries[0]?.key || "";
    renderInspector();
  }
  const signature = JSON.stringify([
    entries.map((e) => [
      e.key,
      e.major,
      e.sheet_title,
      e.price,
      e.rooms.length,
      e.region,
      e.changed,
      e.result,
      e.archived,
    ]),
    [...selected],
    activeKey,
    $("#checkin").value,
  ]);
  if (signature !== tableSignature) {
    tableSignature = signature;
    $("#catalogRows").innerHTML =
      entries
        .map(
          (e) =>
            `<tr data-key="${e.key}" class="${e.key === activeKey ? "selected-row" : ""}" tabindex="0" aria-label="${esc(e.major + " " + e.sheet_title)}"><td><input type="checkbox" data-select="${e.key}" ${selected.has(e.key) ? "checked" : ""} aria-label="${esc(e.sheet_title)} 선택"></td><td><span class="row-title">${esc(e.sheet_title || e.major)}</span><div class="row-sub"><span class="category">${esc(e.major)}</span><span>${esc(e.company_id)}</span>${e.region ? `<span>${esc(e.region)}</span>` : ""}</div></td><td><div class="counts">${e.result?.reserved ?? "-"} <span>/ ${e.result?.total ?? e.result?.physical_room_count ?? e.rooms.length}</span></div></td><td>${badge(e)}</td><td class="last-check">${formatTime(e.result?.checked_at)}</td></tr>`,
        )
        .join("") ||
      `<tr><td colspan="5">${empty("해당 항목이 없습니다", "search")}</td></tr>`;
    $("#tableCount").textContent = "전체 " + entries.length + "개 항목";
    $("#selectAll").checked =
      entries.length > 0 && entries.every((e) => selected.has(e.key));
    $("#selectAll").indeterminate =
      entries.some((e) => selected.has(e.key)) && !$("#selectAll").checked;
  }
  if (!activeKey && entries.length) {
    activeKey = entries[0].key;
    renderInspector();
  } else if (!$("#inspector").innerHTML) renderInspector();
}
function inspectorForm(e) {
  return `<div class="form-grid"><label>대분류<input id="editMajor" value="${esc(e.major)}"></label><label>중분류 / 시트명<input id="editTitle" value="${esc(e.sheet_title)}" maxlength="31"></label><label>금액<input id="editPrice" value="${esc(e.price)}" placeholder="예: 50,000원"></label><label>지역<input id="editRegion" value="${esc(e.region)}" placeholder="미입력"></label></div>${e.price && e.price_amount === null ? '<div class="price-note">금액 단위 확인 필요 · 추정 매출 계산 제외</div>' : ""}`;
}
function renderInspector() {
  const e = current();
  if (!e) {
    $("#inspector").innerHTML = empty("항목을 선택해 주세요", "panel-right");
    icons();
    return;
  }
  drawerDirty = false;
  drawerRevision = data.revision;
  // Escape protocol slashes to preserve URLs through HtmlService sanitization.
  const roomUrl = "https:\x2f\x2fm.place.naver.com/accommodation/" + encodeURIComponent(e.company_id) + "/room";
  $("#inspector").innerHTML =
    `<div class="inspector-head"><h2>${esc(e.sheet_title || e.major)}</h2>${badge(e)}</div><div class="business-id">업체번호 ${esc(e.company_id)}<a href="${esc(roomUrl)}" target="_blank" rel="noopener" title="네이버 객실 페이지">${icon("external-link")}</a></div>${inspectorForm(e)}<div class="item-toolbar"><button id="classifyItems">${icon("list-filter")}상품 판별</button><small>객실 · 제외 · 확인 필요</small></div><div class="tabs"><button data-tab="rooms" class="${inspectorTab === "rooms" ? "active" : ""}">객실 <span id="roomCount">${e.rooms.length}</span></button><button data-tab="diff" class="${inspectorTab === "diff" ? "active" : ""}">변경 비교</button><button data-tab="history" class="${inspectorTab === "history" ? "active" : ""}">현황</button></div><div id="inspectorContent"></div><div class="inspector-actions"><button id="saveAndCollect" class="primary">${icon("save")}저장 후 선택 수집</button><div><button id="saveEntry">${icon("save")}DB 저장</button><button id="copyEntry">${icon("copy-plus")}복사하여 추가</button></div></div>`;
  $("#inspectorContent").insertAdjacentHTML("beforebegin", `<label class="manual-authority"><input id="editManual" type="checkbox" checked>내 입력 우선 확정 <span class="muted">${e.room_authority === "manual" ? "수동 목록 적용 중" : "자동 판별 적용 중"}</span></label>`);
  renderInspectorTab(e);
  $$("#inspector input,#inspector textarea").forEach((el) =>
    el.addEventListener("input", () => (drawerDirty = true)),
  );
  $("#saveEntry").onclick = guarded(() => saveInspector(false));
  $("#classifyItems").onclick = guarded(() => openItemRules(e.key));
  $("#classifyItems").innerHTML = `${icon("list-checks")}변경 확인`;
  $("#saveAndCollect").onclick = guarded(() => saveInspector(true));
  $("#copyEntry").onclick = () => editModal([e], true);
  if (e.archived) {
    $$("#inspector input,#inspector textarea,#saveEntry,#saveAndCollect,#copyEntry,#classifyItems").forEach(el => el.disabled = true);
  }
  $$("[data-tab]").forEach(
    (b) =>
      (b.onclick = () => {
        if (drawerDirty) {
          toast("입력한 내용을 먼저 저장해 주세요.");
          return;
        }
        inspectorTab = b.dataset.tab;
        renderInspector();
      }),
  );
  icons();
}
function renderInspectorTab(e) {
  if (inspectorTab === "rooms") {
    $("#inspectorContent").innerHTML =
      `<div class="room-heading"><strong>객실명 목록</strong><span class="muted">${e.rooms.length}개</span></div><textarea id="editRooms" class="room-editor" aria-label="객실명 목록">${esc(e.rooms.join("\n"))}</textarea>${e.result && e.result.status !== "정상" ? `<div class="warning-note">${esc(e.result.status)}</div>` : ""}`;
    $("#editRooms").oninput = () => {
      $("#roomCount").textContent = $("#editRooms")
        .value.split("\n")
        .filter((v) => v.trim()).length;
      drawerDirty = true;
    };
  } else if (inspectorTab === "diff") {
    const p = e.proposal, source = reviewKind(e) === "source";
    $("#inspectorContent").innerHTML = p
      ? `<div class="room-diff"><p>${source ? esc(p.review_reason || p.error || "수집원 확인 · 기존 객실 목록 유지") : p.changed ? "객실 변경 후보가 있습니다." : "객실 구성 변경 없음"}</p>${source ? sourceReviewNote(e) : diffNotes(p)}</div><button id="openChanges">${icon("git-compare-arrows")}변경 점검 열기</button>`
      : empty("점검 기록 없음", "scan-line");
    if ($("#openChanges"))
      $("#openChanges").onclick = () => showView("changes");
  } else {
    $("#inspectorContent").innerHTML = empty(
      "현황 불러오는 중",
      "chart-no-axes-combined",
    );
    loadHistory(e.key);
  }
}
async function loadHistory(key) {
  try {
    const { history: rawHistory } = await api(
      "/api/history?key=" + encodeURIComponent(key),
    );
    const history = cleanHistory(rawHistory || []).map(h=>historyValue(h, businessMode));
    if (key !== activeKey || inspectorTab !== "history") return;
    $("#inspectorContent").innerHTML = history.length
      ? `<p id="historyChartPeriod" class="chart-legend"></p><canvas id="historyChart" class="chart" tabindex="0" aria-label="가동률 추이. 방향키로 날짜 선택" aria-describedby="historyChartValue"></canvas><output id="historyChartValue" class="chart-output"></output>${chartLegend}<div class="room-diff"><table class="history-table"><thead><tr><th>체크인</th><th>원본 마감/전체</th><th>${businessMode === "adjusted" ? "보정" : "원본"} 가동률</th><th>예상매출</th></tr></thead><tbody>${history
          .slice()
          .reverse()
          .map(
            (h) =>
              `<tr><td>${esc(h.date)}</td><td>${h.valid ? `${h.rawReserved}/${h.rawTotal}` : "-"}</td><td>${occupancyValueText(h)}${h.evidence === "unknown" ? `<small class="chart-observation-note">${esc(operatingLabel(h))}</small>` : ""}</td><td>${money(h.revenue)}</td></tr>`,
          )
          .join(
            "",
          )}</tbody></table></div><p class="history-disclaimer">마감 표시는 실제 예약과 다를 수 있습니다. 추정 매출은 입력 금액 기준이며 실제 매출이 아닙니다.</p>`
      : empty("저장된 현황 없음", "chart-no-axes-combined");
    if (history.length) {
      const range = historyWindow(history,24,$("#checkin").value);
      $("#historyChartPeriod").textContent = `최근 24일 · ${historyPeriod(range)}`;
      drawTrendChart($("#historyChart"),$("#historyChartValue"),range,"rate","#13734d",true);
      $("#inspectorContent").insertAdjacentHTML("afterbegin", `<button id="openFullTrend">${icon("chart-no-axes-combined")}가동률·예상 매출 추이</button>`);
      $("#openFullTrend").onclick = guarded(() => openTrend(key));
    }
    icons();
  } catch (e) {
    toast(e.message, true);
  }
}
async function saveInspector(collect) {
  const e = current();
  if (!e) return;
  const edit = {
    ...e,
    major: $("#editMajor").value,
    sheet_title: $("#editTitle").value,
    price: $("#editPrice").value,
    region: $("#editRegion").value,
    rooms: $("#editRooms")?.value ?? e.rooms,
    room_authority: $("#editManual").checked ? "manual" : "auto",
  };
  const saved = await api("/api/apply", {
    revision: drawerRevision,
    edits: [edit],
    force_manual: edit.room_authority === "manual",
    ...(collect && data.cloud ? {collect_after: true, date: $("#checkin").value} : {}),
  });
  if (saved.queued) {
    pendingSave = {id: saved.job_id, key: e.key};
    drawerDirty = true;
    await refresh(true);
    toast("DB 저장 후 선택 항목 재수집을 요청했습니다.");
    return;
  }
  drawerDirty = false;
  activeKey = saved.keys[0];
  await refresh(true);
  renderInspector();
  toast("객실 DB 반영 및 원본 백업 완료");
  if (collect) await start("collect", saved.keys);
}
function koreaToday(now = new Date()) {
  return new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Seoul",year:"numeric",month:"2-digit",day:"2-digit"}).format(now);
}
async function startTopCollection(catalog) {
  const button = $(catalog ? "#deskAiCollect" : "#collectAll");
  if (!data || button.disabled || aiDispatching) return;
  if (drawerDirty) throw new Error("입력한 내용을 먼저 저장해 주세요.");
  aiDispatching = true;
  CampingDesk.refreshActions?.();
  renderAiMonitor();
  try {
    if (catalog) {
      await api("/api/start", {kind:"catalog",all:true,ai_monitor:true,revision:data.revision});
      await refresh(true);
      toast("상품 소개에서 사이트명·개수·최고가 수집을 시작했습니다.");
    } else {
      const today = koreaToday(), input = $("#checkin");
      if (input.value !== today) {input.value = today; tableSignature = ""; render();}
      await start("collect", null, true, {today_only:true});
    }
  } finally {
    aiDispatching = false;
    CampingDesk.refreshActions?.();
    renderAiMonitor();
  }
}
async function start(kind, keys, all = false, extra = {}) {
  if (drawerDirty) throw new Error("입력한 내용을 먼저 저장해 주세요.");
  if (!$("#checkin").value) throw new Error("체크인 날짜를 선택해 주세요.");
  const chosen = $("#checkin").value;
  const receipt = await api("/api/start", {
    kind,
    date: chosen,
    revision: data.revision,
    keys,
    all,
    ...extra,
  });
  if (extra.today_only && receipt?.date && historyStamp(receipt.date) !== null && $("#checkin").value === chosen) {
    $("#checkin").value = receipt.date;
    tableSignature = "";
  }
  await refresh(true);
  toast((extra.today_only ? "오늘 예약 전체 수집" : kinds[kind] || "작업") + " 시작");
}
function openDialog(title, body, actions = []) {
  $("#dialogTitle").textContent = title;
  $("#dialogBody").onchange = null;
  $("#dialogBody").innerHTML = body;
  $("#dialogActions").innerHTML = "";
  for (const [text, fn, primary] of actions) {
    const b = document.createElement("button");
    b.textContent = text;
    if (primary) b.className = "primary";
    b.onclick = guarded(async () => {
      const controls = $$("#dialog input,#dialog textarea,#dialog select,#dialog button").map(el => [el, el.disabled]);
      controls.forEach(([el]) => el.disabled = true);
      const cancel = $("#dialog").oncancel;
      $("#dialog").oncancel = event => event.preventDefault();
      try {
        await fn();
      } finally {
        controls.forEach(([el, disabled]) => el.disabled = disabled);
        $("#dialog").oncancel = cancel;
      }
    });
    $("#dialogActions").append(b);
  }
  $("#dialog").showModal();
  icons();
}
function confirmListRemoval(keys, archived = true) {
  if (data.busy) throw new Error("작업이 끝난 뒤 삭제하거나 복원해 주세요.");
  const entries = data.entries.filter(e => keys.includes(e.key) && !!e.archived !== archived);
  if (!entries.length) throw new Error("삭제하거나 복원할 항목을 선택해 주세요.");
  const targetKeys = entries.map(e => e.key), editRevision = data.revision;
  const hasDraft = entries.some(e => reviewDrafts.has(e.key)) || (drawerDirty && targetKeys.includes(activeKey));
  openDialog(
    archived ? `선택한 ${entries.length}개 항목 삭제` : `선택한 ${entries.length}개 항목 복원`,
    `<p>${archived ? "이 항목들을 목록과 수집 대상에서 삭제합니다. 기존 DB와 과거 집계자료는 보존되며, 통합 관리의 휴지통에서 복원할 수 있습니다." : "이 항목들을 목록과 수집 대상으로 복원합니다."}</p><ul class="removal-list">${entries.map(e => `<li><strong>${esc(e.major)} / ${esc(e.sheet_title)}</strong><small>${esc(e.company_id)} · 객실 ${e.rooms.length}개</small></li>`).join("")}</ul>${hasDraft ? '<p class="warning-note">선택한 항목의 저장하지 않은 수정 내용은 취소됩니다. 다른 항목의 수정 내용은 유지됩니다.</p>' : ""}`,
    [
      ["취소", () => $("#dialog").close()],
      [archived ? "삭제" : "복원", async () => {
        await api("/api/archive", {keys: targetKeys, archived, revision: editRevision});
        targetKeys.forEach(key => { selected.delete(key); reviewSelected.delete(key); reviewDrafts.delete(key); });
        if (targetKeys.includes(activeKey)) {
          activeKey = "";
          drawerDirty = false;
          renderInspector();
        }
        proposalSignature = tableSignature = "";
        $("#dialog").close();
        await refresh(true);
        toast(`${entries.length}개 항목 ${archived ? "삭제 완료 · 휴지통에서 복원 가능" : "복원 완료"}`);
      }, true],
    ],
  );
}
function reviewInventory(entry, rooms = entry.rooms) {
  const groups = new Map((entry.room_inventory || []).filter(group => Array.isArray(group.units) && group.units.length > 1).map(group => [group.room, group.units]));
  const grouped = rooms.filter(room => groups.has(room));
  const expanded = rooms.flatMap(room => groups.get(room) || [room]);
  return {grouped, expanded, count: new Set(expanded).size};
}
function reviewDefaultPrice(entry) {
  if (entry.price_policy?.mode === "auto_max") return "";
  return Number.isSafeInteger(entry.price_amount) && entry.price_amount > 0 ? String(entry.price_amount) : entry.price ?? "";
}
function reviewPriceInput(value) {
  if (String(value ?? "").trim() === "") return null;
  const raw = String(value).trim().replace(/,/g, "").replace(/원$/, "").trim();
  if (!/^\d+$/.test(raw) || !Number.isSafeInteger(Number(raw)) || Number(raw) < 1 || Number(raw) > 100000000) throw new Error("직접 입력한 객실 금액은 1원부터 1억 원까지 원 단위 숫자로 입력해 주세요.");
  return Number(raw);
}
function reviewEdit(entry, draft) {
  const rooms = (draft?.rooms ?? entry.rooms.join("\n")).split(/\r?\n/).map(name => name.trim()).filter(Boolean);
  const prices = draft?.unit_prices ?? entry.unit_prices ?? {};
  const unit_prices = {};
  for (const room of rooms) {
    const amount = reviewPriceInput(prices[room]);
    if (amount !== null) unit_prices[room] = amount;
  }
  const price = draft?.price ?? reviewDefaultPrice(entry);
  if (String(price).trim()) reviewPriceInput(price);
  return {...entry, rooms, price, price_mode: String(price).trim() ? "manual" : "auto", unit_prices, room_authority: "manual", from_proposal: false};
}
function openReviewEditor(entry) {
  if (data.busy || reviewSaving || reviewCollectionStarting || pendingReview) throw new Error("진행 중인 저장 또는 수집이 끝나면 수정할 수 있습니다.");
  const original = reviewDrafts.get(entry.key);
  const selectedBefore = reviewSelected.has(entry.key);
  const revision = original?.revision ?? data.revision;
  const initial = original?.rooms ?? entry.rooms.join("\n");
  const initialPrice = original?.price ?? reviewDefaultPrice(entry);
  const unitPrices = {...(original?.unit_prices ?? entry.unit_prices ?? {})};
  const checks = new Map((entry.result?.room_checks || []).map(check => [check.room, check]));
  const currentPrices = entry.result?.date === $("#checkin").value && !entry.result?.stale;
  openDialog(entry.major + " / " + entry.sheet_title + " · DB 수정",
    `<div class="review-editor"><p>예약 사이트와 대조해 개별 객실과 금액을 수정하세요. 저장 후에도 다시 수정할 수 있습니다.</p>
    <label>개별 객실 목록 <small>한 줄에 실제 객실 하나</small><textarea id="reviewRoomNames" rows="8">${esc(initial)}</textarea></label>
    <div id="reviewInventoryHint"></div><div id="reviewRoomDiff" aria-live="polite"></div>
    <label class="review-base-price">공통 기준금액 (원)<input id="reviewBasePrice" inputmode="numeric" value="${esc(initialPrice)}" placeholder="자동 수집하려면 비워 두세요"><small>객실별 직접 금액이 우선 적용됩니다. 수집 가격과 직접 입력을 구분해 저장합니다.</small></label>
    <div class="review-price-wrap"><table class="review-prices"><thead><tr><th>객실</th><th>수집 시 원장 단가</th><th>직접 금액 (원)</th></tr></thead><tbody id="reviewRoomPrices"></tbody></table></div>
    <p class="review-save-help">DB 저장만 진행합니다. 수정한 캠핑장은 모아서 일괄 재집계하고, 객실 수·예약 상태·금액이 확인되면 통계에 다시 포함됩니다.</p></div>`,
    [["닫기", () => { $("#dialog").close(); renderChanges(); icons(); }], ["DB 수정 저장", async () => {
      const draft = {rooms: $("#reviewRoomNames").value, price: $("#reviewBasePrice").value, unit_prices: {...unitPrices}, revision};
      const edit = reviewEdit(entry, draft), rooms = edit.rooms;
      if (!rooms.length) throw new Error("저장할 객실명을 입력해 주세요.");
      if (new Set(rooms.map(name => name.replace(/\s/g, "").toLocaleLowerCase())).size !== rooms.length)
        throw new Error("중복된 객실명을 확인해 주세요.");
      const removed = entry.rooms.filter(name => !rooms.includes(name));
      if (removed.length && !$("#reviewRemovalConfirmed")?.checked) throw new Error("목록에서 빠지는 객실을 확인해 주세요.");
      reviewDrafts.set(entry.key, draft);
      await saveReviewed("/api/apply", {revision, review_edit: true, edits: [edit]}, [entry.key], true);
    }, true]]);
  const remember = () => {
    const draft = {rooms: $("#reviewRoomNames").value, price: $("#reviewBasePrice").value, unit_prices: {...unitPrices}, revision};
    const oldPrices = entry.unit_prices || {};
    const priceNames = new Set([...Object.keys(unitPrices), ...Object.keys(oldPrices)]);
    const pricesEqual = [...priceNames].every(room => String(unitPrices[room] ?? "") === String(oldPrices[room] ?? ""));
    if (draft.rooms === entry.rooms.join("\n") && draft.price === String(reviewDefaultPrice(entry)) && pricesEqual) {
      reviewDrafts.delete(entry.key);
      if (selectedBefore) reviewSelected.add(entry.key);
      else reviewSelected.delete(entry.key);
    } else {
      reviewDrafts.set(entry.key, draft);
      reviewSelected.add(entry.key);
    }
    updateReviewControls();
  };
  const update = () => {
    const rooms = $("#reviewRoomNames").value.split(/\r?\n/).map(name => name.trim()).filter(Boolean);
    const removed = entry.rooms.filter(name => !rooms.includes(name));
    const added = rooms.filter(name => !entry.rooms.includes(name));
    const inventory = reviewInventory(entry, rooms);
    $("#reviewInventoryHint").innerHTML = inventory.grouped.length ? `<div class="review-inventory-hint"><strong>묶음 이름 ${inventory.grouped.length}개 · 개별 객실 ${inventory.count}개 후보</strong><div>예: A1–A6는 1객실이 아닌 6개 후보입니다. 예약 사이트에서 실제 객실을 확인한 뒤 펼치세요. 객실별 금액도 다시 확인합니다.</div><button id="expandReviewRooms" type="button">확인한 범위를 개별 객실로 펼치기</button></div>` : "";
    if (inventory.grouped.length) $("#expandReviewRooms").onclick = () => {
      $("#reviewRoomNames").value = [...new Set(inventory.expanded)].join("\n");
      update();
    };
    $("#reviewRoomDiff").innerHTML = `<p>현재 DB ${entry.rooms.length}개 → 저장할 목록 ${rooms.length}개</p>${diffNotes({added, removed})}${removed.length ? '<label class="manual-authority"><input type="checkbox" id="reviewRemovalConfirmed">이름 변경·삭제로 목록에서 빠지는 객실을 확인했습니다</label>' : ""}`;
    $("#reviewRoomPrices").innerHTML = rooms.map((room, index) => {
      const check = checks.get(room);
      const observedAmount = ledgerUnitPrice(check);
      const observed = currentPrices && Number.isFinite(observedAmount) ? money(observedAmount) : "미확인";
      return `<tr><th scope="row">${esc(room)}</th><td>${esc(observed)}</td><td><input data-review-price="${index}" data-review-room="${esc(room)}" aria-label="${esc(room)} 직접 금액" inputmode="numeric" value="${esc(unitPrices[room] ?? "")}" placeholder="자동 / 공통금액"></td></tr>`;
    }).join("");
    remember();
  };
  $("#reviewRoomNames").oninput = update;
  $("#reviewBasePrice").oninput = remember;
  $("#reviewRoomPrices").oninput = event => {
    const room = event.target.dataset.reviewRoom;
    if (room === undefined) return;
    unitPrices[room] = event.target.value;
    remember();
  };
  update();
}
function editModal(entries, copy = false) {
  const reviewOnly = view === "changes";
  if (reviewOnly && !copy && entries.length === 1) return openReviewEditor(entries[0]);
  if (data.busy) throw new Error("진행 중인 작업이 끝나면 수정할 수 있습니다.");
  const editRevision = data.revision;
  const edits = entries.map((e) => ({
    ...e,
    key: copy ? null : e.key,
    sheet_title: copy ? e.sheet_title.slice(0, 27) + " 복사" : e.sheet_title,
  }));
  async function save(collect) {
    const changed = edits.map((e, i) => {
      const row = $(`[data-edit="${i}"]`);
      const values = Object.fromEntries(["major", "sheet_title", "price", "rooms"].map(field => [field, row.querySelector(`[data-field="${field}"]`).value]));
      return {...e, ...values, company_id: copy ? row.querySelector('[data-field="company_id"]').value : e.company_id, room_authority: "manual"};
    });
    if (reviewOnly) {
      await saveReviewed("/api/apply", {revision: editRevision, edits: changed, force_manual: true, review_edit: true},
        entries.map(e => e.key), true);
      return;
    }
    const saved = await api("/api/apply", {revision: editRevision, edits: changed, force_manual: true,
      ...(collect && data.cloud ? {collect_after: true, wait_for_completion: true, date: $("#checkin").value} : {})});
    $("#dialog").close();
    entries.forEach(e => { reviewDrafts.delete(e.key); reviewSelected.delete(e.key); });
    selected = new Set(saved.keys); activeKey = saved.keys[0];
    await refresh(true); renderInspector();
    toast(`${saved.keys.length}개 항목 저장 완료${saved.collection_state === "issues" ? " · 수집 확인 필요" : saved.collection_state ? " · 수집 완료" : ""}`);
    if (collect && !data.cloud) await start("collect", saved.keys);
  }
  openDialog(
    copy ? "복사하여 추가" : entries.length === 1 ? "객실·금액 수정" : "선택 항목 일괄 편집",
    edits
      .map(
        (e, i) =>
          `<div class="bulk-row" data-edit="${i}"><div class="row-sub">업체번호 ${copy ? `<input data-field="company_id" value="${esc(e.company_id)}" aria-label="복사할 업체번호">` : esc(e.company_id)}</div><div class="form-grid"><label>대분류<input data-field="major" value="${esc(e.major)}"></label><label>중분류 / 시트명<input data-field="sheet_title" maxlength="31" value="${esc(e.sheet_title)}"></label><label>금액<input data-field="price" value="${esc(e.price)}"></label></div><textarea data-field="rooms" aria-label="${esc(e.sheet_title)} 객실명">${esc((reviewOnly && reviewDrafts.has(e.key)) ? reviewDrafts.get(e.key).rooms : e.rooms.join("\n"))}</textarea></div>`,
      )
      .join(""),
    [["취소", () => $("#dialog").close()], ["저장", () => save(false), reviewOnly],
      ...(reviewOnly ? [] : [["저장 후 이 항목 수집", () => save(true), true]])],
  );
}
function parsePlaceId(value) {
  value = value.trim();
  if (/^\d{5,15}$/.test(value)) return value;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || !["m.place.naver.com", "pcmap.place.naver.com", "map.naver.com"].includes(url.hostname)) return "";
    return url.pathname.match(/\/(?:accommodation|place|camping)\/(\d{5,15})(?:\/|$)/)?.[1] || "";
  } catch { return ""; }
}
function newCompanyEdit(input, entries) {
  const company_id = parsePlaceId(input.company_id);
  if (!company_id) throw new Error("네이버 플레이스 주소 또는 숫자 업체번호를 입력해 주세요.");
  const existing = entries.find(e => String(e.company_id) === company_id);
  if (existing) throw new Error(existing.archived ? "보관된 업체입니다. 보관한 항목에서 복원해 주세요." :
    existing.held ? "이미 보류 중인 업체입니다. 보류 목록에서 확인해 주세요." : "이미 등록된 업체입니다. 원장 전체에서 확인해 주세요.");
  if (!input.major) throw new Error("캠핑장 이름을 입력해 주세요.");
  const sheet_title = input.sheet_title || input.major;
  if ([...sheet_title].length > 31 || /[\\/*?:\[\]]/.test(sheet_title)) throw new Error("분류명은 엑셀 시트에 사용할 수 있는 31자 이내의 이름으로 입력해 주세요.");
  if (entries.some(e => e.sheet_title.toLocaleLowerCase() === sheet_title.toLocaleLowerCase()))
    throw new Error("사용 중인 분류명입니다. 다른 분류명을 입력해 주세요.");
  const rooms = input.rooms.split(/\r?\n/).map(r => r.trim()).filter(Boolean);
  if (new Set(rooms.map(r => r.replace(/[\s\u200b]/g,"").toLowerCase())).size !== rooms.length)
    throw new Error("중복된 객실명을 확인해 주세요.");
  const amount = reviewPriceInput(input.price);
  return {company_id, major:input.major, sheet_title, rooms, price:amount !== null ? String(amount) + "원" : "",
    room_authority:rooms.length ? "manual" : "auto"};
}
function openAddCamp(values = {}) {
  if (drawerDirty) throw new Error("입력한 수정 내용을 먼저 저장해 주세요.");
  const found = values.found;
  const name = values.major || found?.name || "";
  const rooms = values.rooms || (found?.rooms || []).join("\n");
  const editRevision = data.revision;
  function readForm() {
    const company_id = parsePlaceId($("#addLink").value);
    if (!company_id) throw new Error("네이버 플레이스 주소 또는 업체번호를 입력해 주세요. 단축 주소 대신 업체 페이지 주소를 사용해 주세요.");
    return {company_id, major: $("#addName").value.trim(), sheet_title: $("#addTitle").value.trim(), price: $("#addPrice").value.trim(), rooms: $("#addRooms").value};
  }
  async function save(collect) {
    if (data.busy) throw new Error("객실 불러오기가 끝난 뒤 저장해 주세요.");
    const edit = newCompanyEdit(readForm(), data.entries);
    if (collect && !edit.rooms.length) throw new Error("객실명 없이 등록하려면 캠핑장 등록을 선택한 뒤 AI 정보 수집을 실행해 주세요.");
    const saved = await api("/api/apply", {revision:editRevision, create_company:true, edits:[edit],
      ...(collect && data.cloud ? {collect_after:true, wait_for_completion:true, date:$("#checkin").value} : {})});
    const key = saved.keys?.[0];
    if (!key) throw new Error("저장 결과를 확인할 수 없습니다. 수집 기록에서 등록 상태를 확인해 주세요.");
    $("#dialog").close(); activeKey = key;
    await refresh(true); showView("desk");
    const entry = data.entries.find(e => e.key === key);
    if (entry) CampingDesk.revealCompany(entry);
    toast(edit.rooms.length ? "캠핑장을 등록했습니다." : "캠핑장을 등록했습니다. AI 정보 수집에서 사이트명과 기준 단가를 가져올 수 있습니다.");
    if (collect && !data.cloud) await start("collect", [key]);
  }
  openDialog("캠핑장 추가", `<div class="add-camp-form"><label>네이버 플레이스 주소 / 업체번호<input id="addLink" value="${esc(values.company_id || "")}" placeholder="네이버 플레이스 주소 또는 숫자 업체번호"></label><button id="loadAddRooms">${icon("download")}객실 후보 불러오기</button><div class="form-grid"><label>캠핑장 이름<input id="addName" maxlength="120" value="${esc(name)}"></label><label>분류명 / 시트명<input id="addTitle" maxlength="31" value="${esc(values.sheet_title || "")}" placeholder="비워두면 캠핑장 이름"></label><label>객실당 기준 금액<input id="addPrice" value="${esc(values.price || "")}" placeholder="예: 50,000원"></label></div><label>객실명 (선택)<textarea id="addRooms" rows="6" placeholder="줄마다 객실명 입력">${esc(rooms)}</textarea><small>비워 두면 등록 후 AI 정보 수집으로 사이트명과 기준 단가를 채울 수 있습니다.</small></label><p id="addFeedback" role="status">${esc(values.error || (found ? (found.rooms.length ? `객실 후보 ${found.rooms.length}개 · 공지·쿠폰이 포함돼 있으면 지운 뒤 저장하세요.` : "불러온 객실이 없습니다. 직접 입력할 수 있습니다.") : ""))}</p></div>`, [["취소", () => { pendingAdd = null; $("#dialog").close(); }], ["등록 후 예약 수집", () => save(true)], ["캠핑장 등록", () => save(false), true]]);
  $("#loadAddRooms").onclick = guarded(async () => {
    if (data.busy) throw new Error("진행 중인 작업이 끝난 뒤 불러와 주세요.");
    const values = readForm();
    const result = await api("/api/start", {kind: "verify", links: values.company_id, revision: data.revision, date: $("#checkin").value});
    pendingAdd = {id: result.job_id, values};
    $("#addFeedback").textContent = "객실 불러오는 중 · 완료되면 이 창에 표시됩니다.";
    $$("#dialog input,#dialog textarea,#loadAddRooms,#dialogActions button").forEach(el => el.disabled = true);
    await refresh(true);
  });
}
function diffNotes(p) {
  return `<div class="diff-notes">${(p.added || []).map((r) => `<span class="added">+ ${esc(r)}</span>`).join("")}${(p.removed || []).map((r) => `<span class="removed">− ${esc(r)}</span>`).join("")}</div>`;
}
function reviewItems(entry) {
  const groups = entry.item_groups || {};
  return [...(groups.review || []), ...(groups.excluded || []), ...(groups.room || [])];
}
function sourceReviewNote(e) {
  if (e.review_recollection_pending && !e.review_recollection_attempted) return '<p class="warning-note">DB 수정 후 재집계 전입니다. 이전 수집 목록은 현재 저장한 객실과 다를 수 있습니다.</p>';
  const p = e.proposal || {};
  const recentMissing = e.result?.missing_rooms?.length ? e.result.missing_rooms : p.manual_missing?.length ? p.manual_missing : p.source_missing?.length ? p.source_missing : p.removed;
  const missing = recentMissing?.filter(room => e.rooms.includes(room));
  if (!missing?.length) return "";
  return `<p class="warning-note">${esc(e.result?.date || "최근 조회")} 예약 원본에서 확인하지 못한 객실 ${missing.length}개 · DB 목록 유지<br>${esc(missing.join(", "))}</p>`;
}
function reviewComparison(entry) {
  const items = reviewItems(entry), p = entry.proposal || {};
  const members = data.entries.filter(e => e.company_id === entry.company_id && !e.archived);
  const normalize = value => value.replace(/[\s\u200b]/g, "");
  const labels = {room: "객실 후보", excluded: "객실 집계 대상 아님", review: "확인 필요"};
  const older = entry.items_checked_at && entry.result?.checked_at && entry.items_checked_at < entry.result.checked_at;
  const list = items.map(item => {
    const owners = members.filter(e => e.rooms.some(room => normalize(room) === normalize(item.title)));
    const group = (entry.room_inventory || []).find(group => group.room === item.title);
    const units = item.inventoryUnitCount || group?.count;
    const disposition = item.decision === "excluded" && item.reason ? item.reason : labels[item.decision] || "확인 필요";
    return `<li><strong>${esc(item.title)}</strong><span>${esc(owners.map(e => e.sheet_title).join(" · "))}${owners.length ? " · " : ""}<b class="${item.decision === "excluded" ? "amber" : ""}">${units ? `묶음 · 개별 객실 ${units}개 후보` : esc(disposition)}</b></span></li>`;
  }).join("");
  const dbItems = entry.rooms.map(room => {
    const proof = catalogRoomText(entry, room);
    return `<li>${esc(room)}${proof ? `<span>${proof}</span>` : ""}</li>`;
  }).join("");
  const missingNote = sourceReviewNote(entry);
  const changes = items.length && proposalReady(entry) ? diffNotes(p) : "";
  return `<div class="change-grid review-comparison"><section><h3>현재 DB · ${entry.rooms.length}개</h3><ul class="review-room-list" aria-label="${esc(entry.sheet_title)} 현재 DB">${dbItems}</ul></section><section><h3>${older ? "이전 상품 목록" : "수집된 상품 목록"} · ${items.length}개${members.length > 1 ? " · 업체 전체" : ""}</h3>${items.length ? `<ul class="review-room-list" aria-label="${esc(entry.sheet_title)} 수집된 상품">${list}</ul>` : `<div class="review-no-data" role="status">객실 정보를 가져오지 못했습니다.<strong>기존 DB ${entry.rooms.length}개 유지</strong></div>`}</section></div>${missingNote}${changes}`;
}
function openItemRules(key) {
  const reviewEntry = data.entries.find(e => e.key === key);
  if (view === "changes" && reviewKind(reviewEntry) === "source") return openReviewEditor(reviewEntry);
  if (drawerDirty) throw new Error("편집한 DB 내용을 먼저 저장해 주세요.");
  const entry = data.entries.find((e) => e.key === key);
  const groups = entry.item_groups || {};
  const items = reviewItems(entry);
  if (!items.length) {
    openDialog("상품 판별", empty("상품 판별 기록 없음", "list-filter"), [
      [
        "이 분류 재수집",
        async () => {
          $("#dialog").close();
          await recollectReviews([key]);
        },
        true,
      ],
    ]);
    return;
  }
  const dbRevision = data.revision,
    rulesRevision = entry.rules_revision;
  const labels = { room: "객실", excluded: "제외", review: "확인 필요" };
  const modes = {
    auto: "자동 판별",
    include: "객실로 포함",
    exclude: "항상 제외",
  };
  const staged = view === "desk" ? CampingDesk.approval(entry.key) : null;
  const stagedItems = new Map((staged?.decisions || []).map(choice => [choice.itemKey, choice]));
  const drafts = items.map(item => stagedItems.get(item.itemKey)?.mode || item.mode);
  const checked = new Set();
  let filter = "all",
    query = "";
  const visibleIndices = () =>
    items.flatMap((item, i) =>
      (filter === "all" || item.decision === filter) &&
      item.title.toLocaleLowerCase().includes(query)
        ? [i]
        : [],
    );
  const changes = () =>
    drafts.flatMap((mode, i) =>
      mode !== items[i].mode ? [{ itemKey: items[i].itemKey, mode }] : [],
    );
  openDialog(
    entry.sheet_title + " · 업체 전체 상품 확인",
    `<div class="item-rule-toolbar"><div class="item-summary"><span>업체 전체 · 객실 ${groups.room.length} · 제외 ${groups.excluded.length} · 확인 필요 ${groups.review.length}</span><span id="itemDraftCount" aria-live="polite"></span></div><div class="item-summary">분류: ${esc(data.entries.filter(e => e.company_id === entry.company_id && !e.archived).map(e => e.sheet_title).join(" · "))}</div><div class="item-rule-filters"><div class="item-filter-options" role="group" aria-label="현재 판별 필터">${Object.entries(
      { all: "전체", review: "확인 필요", room: "객실", excluded: "제외" },
    )
      .map(
        ([value, label]) =>
          `<button data-item-filter="${value}" aria-pressed="${value === "all"}">${label} <span>${value === "all" ? items.length : groups[value].length}</span></button>`,
      )
      .join(
        "",
      )}</div><label class="item-rule-search">${icon("search")}<input id="itemRuleSearch" type="search" aria-label="상품명 검색" placeholder="상품명 검색"></label></div><div class="item-bulk-bar"><div class="item-selection"><label><input id="itemSelectVisible" type="checkbox">현재 목록 전체 선택</label><span id="itemSelectedCount" aria-live="polite">0개 선택</span></div><div class="item-bulk-actions" role="group" aria-label="선택 상품 일괄 변경">${Object.entries(
      modes,
    )
      .map(
        ([mode, label]) =>
          `<button data-item-bulk="${mode}" disabled>${icon(mode === "auto" ? "rotate-ccw" : mode === "include" ? "check" : "ban")}${label}</button>`,
      )
      .join(
        "",
      )}</div></div></div><div class="item-table-scroll"><table class="item-table"><thead><tr><th class="item-select-col" aria-label="일괄 처리 선택"></th><th>실제 상품명 / 현재 판별</th><th class="item-mode-col">처리 기준</th></tr></thead><tbody id="itemRuleRows"></tbody></table></div><p id="itemRuleEmpty" class="item-rule-empty" hidden>검색 조건에 맞는 상품이 없습니다.</p>`,
    [
      ["취소", () => $("#dialog").close()],
      [
        "다음 · 변경 목록 확인",
        async () => {
          const decisions = items.map((item, i) => ({...item, ...stagedItems.get(item.itemKey),
            mode: drafts[i] === "auto" ? (item.decision === "room" ? "include" : item.decision === "excluded" ? "exclude" : "review") : drafts[i]}));
          if (decisions.some(item => item.mode === "review")) throw new Error("확인 필요 상품을 객실로 포함 또는 항상 제외로 선택해 주세요.");
          openReviewApproval(entry, decisions, dbRevision, rulesRevision);
        },
        true,
      ],
    ],
  );
  const updateControls = () => {
    const visible = visibleIndices();
    const count = visible.filter((i) => checked.has(i)).length;
    $("#itemSelectVisible").checked =
      !!visible.length && count === visible.length;
    $("#itemSelectVisible").indeterminate = count > 0 && count < visible.length;
    $("#itemSelectVisible").disabled = !visible.length;
    $("#itemSelectedCount").textContent = `${count}개 선택`;
    $$("[data-item-bulk]").forEach((button) => (button.disabled = !count));
    const changed = changes().length;
    $("#itemDraftCount").textContent = changed
      ? `저장 전 변경 ${changed}개`
      : "";
    $("#dialogActions .primary").disabled = data.busy;
    $$("[data-item-row]").forEach((row) => {
      const i = Number(row.dataset.itemRow);
      row.classList.toggle("item-rule-changed", drafts[i] !== items[i].mode);
      row.classList.toggle("item-rule-selected", checked.has(i));
    });
  };
  const renderItems = () => {
    const visible = visibleIndices();
    $("#itemRuleRows").innerHTML = visible
      .map((i) => {
        const item = items[i];
        return `<tr data-item-row="${i}"><td class="item-select-col"><input type="checkbox" data-item-select="${i}" aria-label="${esc(item.title)} 일괄 처리 선택" ${checked.has(i) ? "checked" : ""}></td><td class="item-name-cell"><strong>${esc(item.title)}</strong><div class="item-current"><span class="badge ${item.decision === "room" ? "ok" : item.decision === "review" ? "warn" : ""}">${labels[item.decision]}</span><small>${esc(item.reason)}</small></div></td><td class="item-mode-cell"><div class="item-rule-options" role="radiogroup" aria-label="${esc(item.title)} 처리 기준">${Object.entries(
          modes,
        )
          .map(
            ([mode, label]) =>
              `<label><input type="radio" name="item-rule-${i}" data-room-rule="${i}" value="${mode}" ${drafts[i] === mode ? "checked" : ""}><span>${label}</span></label>`,
          )
          .join("")}</div></td></tr>`;
      })
      .join("");
    $("#itemRuleEmpty").hidden = !!visible.length;
    updateControls();
  };
  $("#itemRuleRows").onchange = (event) => {
    const input = event.target;
    if (input.matches("[data-item-select]")) {
      const i = Number(input.dataset.itemSelect);
      if (input.checked) checked.add(i);
      else checked.delete(i);
    } else if (input.matches("[data-room-rule]")) {
      drafts[Number(input.dataset.roomRule)] = input.value;
    }
    updateControls();
  };
  $("#itemSelectVisible").onchange = (event) => {
    for (const i of visibleIndices()) {
      if (event.target.checked) checked.add(i);
      else checked.delete(i);
    }
    $$("[data-item-select]").forEach(
      (input) =>
        (input.checked = checked.has(Number(input.dataset.itemSelect))),
    );
    updateControls();
  };
  $$("[data-item-bulk]").forEach(
    (button) =>
      (button.onclick = () => {
        for (const i of checked) drafts[i] = button.dataset.itemBulk;
        $$("[data-room-rule]").forEach(
          (input) =>
            (input.checked =
              drafts[Number(input.dataset.roomRule)] === input.value),
        );
        updateControls();
      }),
  );
  $$("[data-item-filter]").forEach(
    (button) =>
      (button.onclick = () => {
        filter = button.dataset.itemFilter;
        // A filtered bulk action must not include hidden selections.
        checked.clear();
        $$("[data-item-filter]").forEach((el) =>
          el.setAttribute("aria-pressed", String(el === button)),
        );
        renderItems();
      }),
  );
  $("#itemRuleSearch").oninput = (event) => {
    query = event.target.value.trim().toLocaleLowerCase();
    checked.clear();
    renderItems();
  };
  renderItems();
}
function openReviewApproval(entry, decisions, revision, rulesRevision) {
  if (view === "changes" && reviewKind(entry) === "source") return openReviewEditor(entry);
  const members = data.entries.filter(e => e.company_id === entry.company_id && !e.archived);
  const pendingDrafts = members.filter(e => reviewDrafts.has(e.key));
  const included = decisions.filter(item => item.mode === "include");
  const byProduct = new Map(included.map(item => [item.itemKey, item]));
  const normalize = value => value.replace(/[\s\u200b]/g, "").toLowerCase();
  for (const item of included) {
    item.room_name = item.room_name || item.title;
    if (members.some(e => e.key === item.target_key)) continue;
    const owners = members.filter(e => e.rooms.some(room => normalize(room) === normalize(item.room_name)));
    item.target_key = members.length === 1 ? members[0].key : owners.length === 1 ? owners[0].key : "";
  }
  const archives = new Set(view === "desk" ? CampingDesk.approval(entry.key)?.archive_empty_keys || [] : []);
  const assigned = key => included.filter(item => item.target_key === key);
  openDialog(view === "desk" ? "수집 상품과 등록 객실 대조" : "변경 확인 · DB 반영", `<div class="approval-summary"><strong>${esc(entry.major || entry.sheet_title)}</strong><span>객실 ${included.length}개 · 제외 ${decisions.length - included.length}개</span></div>${pendingDrafts.length ? `<p class="warning-note">미저장 직접 입력 ${pendingDrafts.length}개 분류: ${esc(pendingDrafts.map(e => e.sheet_title).join(", "))}. 저장 시 아래 확인 목록으로 대체됩니다.</p>` : ""}${members.length > 1 ? `<div class="approval-assignments">${included.map((item, i) => `<div class="approval-assignment"><strong>${esc(item.title)}</strong><div class="item-rule-options" role="radiogroup" aria-label="${esc(item.title)} 저장 분류">${members.map(e => `<label><input type="radio" name="assign-${i}" data-assign="${esc(item.itemKey)}" value="${e.key}" ${item.target_key === e.key ? "checked" : ""}><span>${esc(e.sheet_title)}</span></label>`).join("")}</div></div>`).join("")}</div>` : ""}<div id="approvalPreview"></div><div id="approvalWarning" class="warning-note" role="status"></div><label class="manual-authority"><input type="checkbox" id="approveConfirmed">위 변경 내용과 저장할 객실 목록을 확인했습니다</label>`, [
    ["취소", () => $("#dialog").close()],
    [view === "desk" ? "일괄 저장 목록에 담기" : "변경수집 저장", async () => {
      if (!$("#approveConfirmed").checked) throw new Error("저장할 변경 목록을 확인해 주세요.");
      const approval = {
        key: entry.key, revision, rules_revision: rulesRevision, items_checked_at: entry.items_checked_at,
        decisions: decisions.map(({itemKey, mode, target_key, room_name}) => mode === "include"
          ? {itemKey, mode, target_key, room_name: room_name.trim()} : {itemKey, mode}),
        archive_empty_keys: members.filter(e => !assigned(e.key).length && archives.has(e.key)).map(e => e.key),
      };
      if (view === "desk") {
        CampingDesk.stageApproval(entry, approval);
        $("#dialog").close();
        return;
      }
      await saveReviewed("/api/approve-review", approval, members.map(e => e.key), true);
    }, true],
  ]);
  const showDiff = entry => {
    const names = assigned(entry.key).map(item => item.room_name.trim()).filter(Boolean);
    const before = new Set(entry.rooms.map(name => name.trim())), after = new Set(names);
    const added = names.filter(name => !before.has(name));
    const removed = entry.rooms.filter(name => !after.has(name.trim()));
    $(`[data-room-diff="${entry.key}"]`).innerHTML = diffNotes({added, removed});
  };
  const renderPreview = () => {
    $("#approvalPreview").innerHTML = members.map(e => {
      const rooms = assigned(e.key);
      const fields = rooms.map(item => `<li><label>원본 상품 · ${esc(item.title)}<input type="text"
        data-review-room-name="${esc(item.itemKey)}" aria-label="${esc(item.title)} 저장할 객실명" value="${esc(item.room_name)}"></label></li>`).join("");
      return `<section class="approval-preview"><h3>${esc(e.sheet_title)} <span>${e.rooms.length}개 → ${rooms.length}개</span></h3>
        <div class="change-grid"><label>현재 DB<textarea readonly aria-label="${esc(e.sheet_title)} 변경 전">${esc(e.rooms.join("\n"))}</textarea></label>
        <section><strong>저장할 객실명</strong>${fields ? `<ul class="review-room-list">${fields}</ul>` : "<p>배정된 객실이 없습니다.</p>"}</section></div>
        <div data-room-diff="${e.key}"></div>${!rooms.length ? `<label class="manual-authority"><input type="checkbox" data-archive-empty="${e.key}" ${archives.has(e.key) ? "checked" : ""}>객실이 없는 이 분류를 보관 처리합니다</label>` : ""}</section>`;
    }).join("");
    members.forEach(showDiff);
    updateApproval();
  };
  const updateApproval = () => {
    const missing = included.filter(item => !item.target_key).length;
    const empty = members.filter(e => !assigned(e.key).length && !archives.has(e.key));
    const names = included.map(item => normalize(item.room_name));
    const warning = !included.length ? "확정할 객실이 없습니다. 먼저 수집 결과를 확인해 주세요."
      : missing ? `${missing}개 객실의 저장 분류를 선택해 주세요.`
      : names.some(name => !name) ? "저장할 객실명을 입력해 주세요."
      : included.some(item => [...item.room_name.trim()].length > 180) ? "객실명은 180자 이내로 입력해 주세요."
      : new Set(names).size !== names.length ? "같은 업체의 객실명이 겹칩니다. 원본 상품별 이름을 확인해 주세요."
      : empty.length ? "객실이 없는 분류의 보관 여부를 확인해 주세요." : "";
    $("#approvalWarning").textContent = warning;
    $("#approvalWarning").hidden = !warning;
    $("#dialogActions .primary").disabled = data.busy || !!warning || !$("#approveConfirmed").checked;
  };
  $("#approvalPreview").oninput = event => {
    const item = byProduct.get(event.target.dataset.reviewRoomName);
    if (!item) return;
    item.room_name = event.target.value;
    $("#approveConfirmed").checked = false;
    showDiff(members.find(e => e.key === item.target_key));
    updateApproval();
  };
  $("#dialogBody").onchange = event => {
    const input = event.target;
    if (input.matches("[data-assign]")) {
      byProduct.get(input.dataset.assign).target_key = input.value;
      $("#approveConfirmed").checked = false;
      renderPreview();
    } else if (input.matches("[data-archive-empty]")) {
      input.checked ? archives.add(input.dataset.archiveEmpty) : archives.delete(input.dataset.archiveEmpty);
      $("#approveConfirmed").checked = false;
      updateApproval();
    } else if (input.id === "approveConfirmed") updateApproval();
  };
  renderPreview();
}
function reviewStage(e) {
  if (savedRecollectionDue(e)) return "saved";
  return ["inventory", "pricing", "availability", "source"].includes(e.review_reason_type)
    ? e.review_reason_type : reviewKind(e) || "inventory";
}
function roomDecisionItems(e) {
  const p = e.proposal;
  if (!p?.changed || p.error || !p.review?.length || e.review_recollection_pending ||
      !savedMatch(e) || reviewKind(e) !== "inventory" ||
      (p.revision && p.revision !== data.revision) || (p.parser_version && p.parser_version !== data.parser_version)) return [];
  const proposed = new Set(p.review.map(item => item?.title).filter(Boolean));
  return (e.item_groups?.review || []).filter(item => item?.itemKey && proposed.has(item.title));
}
function reviewTriage(entries) {
  const summary = {matched:0, check:0, inventory:0, unknown:0, decisions:[]};
  for (const entry of entries) {
    if (needsRoomReview(entry)) {
      summary.check++;
      if (catalogMatched(entry)) summary.inventory++;
      if (!entry.catalog_match && !savedMatch(entry)) summary.unknown++;
    } else summary.matched++;
    if (roomDecisionItems(entry).length) summary.decisions.push(entry);
  }
  return summary;
}
function reviewDiagnosis(e) {
  const r = e.result || {}, checks = r.room_checks || [];
  const status = r.previous_status || r.status || "";
  const type = e.review_reason_type || (e.room_inventory?.length ? "inventory" : r.raw_observation ? "availability"
    : /금액|가격/.test(status) ? "pricing" : "");
  if (type === "pricing") {
    const hidden = checks.filter(check => check.price_issue === "closed_hidden").length;
    return {title: hidden || /금액 미표시/.test(status) ? "금액 미표시" : "객실 금액 확인",
      action: hidden || /금액 미표시/.test(status)
        ? "마감 객실은 사이트에서 금액이 숨겨질 수 있습니다. 확인한 객실별 단가를 DB에 저장한 뒤 일괄 재집계하세요."
        : "금액 범위·숙박 단위를 확인하세요. 확정할 수 있는 객실별 금액을 DB에 저장한 뒤 일괄 재집계하세요."};
  }
  if (type === "availability") {
    if (checks.some(check => ["restricted", "conflict"].includes(check.detail_availability))) {
      return {title: "예약 상태 확인", action: r.status || "선택 날짜의 상품 상세에서 예약 제한과 판매 상태를 확인하세요."};
    }
    const raw = r.raw_observation;
    const counts = Number.isInteger(raw?.closed) && Number.isInteger(raw?.confirmed_sold)
      ? `마감 표시 ${raw.closed}개 · 명시적 매진 ${raw.confirmed_sold}개. ` : "";
    return {title: "마감 관측 · 실제 예약 미확인", action: counts + "휴무·판매 중지 여부를 예약 원본에서 확인하세요. 실제 매진 근거가 확인될 때까지 통계에서 제외합니다."};
  }
  if (type === "inventory") return {title: "객실 구성 확인", action: "예약 사이트의 개별 객실 수와 DB 목록을 대조하세요. 묶음 상품과 누락·중복을 확인하고 수정 내용을 저장하세요."};
  return null;
}
function reviewAction(e) {
  const r = e.result || {}, p = e.proposal || {};
  if (savedRecollectionDue(e)) return {title: e.review_recollection_attempted ? "재집계 확인 실패 · 통계 제외 유지" : "DB 저장 완료 · 재집계 전까지 통계 제외", action: `${e.review_recollection_attempted ? `남은 문제: ${r.status || p.review_reason || p.error || "수집 결과 확인 필요"}. ` : ""}객실과 금액을 더 수정할 수 있습니다. 점검을 마치면 ‘수정 저장한 캠핑장’으로 일괄 재집계하세요.`};
  if (reviewKind(e) !== "source") return {title: "객실 정보 확인 필요 · 통계 제외", action: "예약 사이트의 개별 객실 수와 금액을 확인한 뒤 DB를 수정·저장하세요."};
  if (r.counting_eligible === undefined || r.pricing_verified === undefined) return {title: "객실·금액 재검증 필요 · 통계 제외", action: "이전 수집 기록에는 개별 객실·금액 검증 결과가 없습니다. 전체 수집 후 남는 오류를 점검하세요."};
  const reason = r.status && r.status !== "정상" ? r.status : p.review_reason || p.error || "예약 상태를 확인하지 못했습니다.";
  if (/소개|후기/.test(reason)) return {title: "예약 상품 대신 소개·후기 화면이 열렸습니다", action: "선택 날짜의 예약 페이지에서 객실 판매 여부를 확인하세요. DB의 객실·금액을 확인하고 저장한 뒤 일괄 재집계하세요."};
  if (/경로 변경|예약 탭/.test(reason)) return {title: "예약 페이지에서 객실 상품을 찾지 못했습니다", action: "예약 페이지의 운영 여부를 확인하세요. 객실과 금액을 확인해 DB에 저장하세요. 원본 조회가 해결되기 전에는 통계에서 제외됩니다."};
  return {title: reason, action: "예약 사이트의 객실 수·예약 상태·금액을 대조하고 DB를 수정·저장하세요. 미확인 내용이 남으면 재집계 후에도 점검에 유지됩니다."};
}
function reviewSourceUrl(e, day = $("#checkin").value) {
  const base = `https:\x2f\x2fm.place.naver.com/accommodation/${encodeURIComponent(e.company_id)}/room`;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return base;
  const checkout = new Date(day + "T00:00:00Z");
  if (!Number.isFinite(checkout.getTime())) return base;
  checkout.setUTCDate(checkout.getUTCDate() + 1);
  const params = new URLSearchParams({entry: "pll", businessCategory: "camping", level: "top", guest: "2",
    checkin: day.replaceAll("-", ""), checkout: checkout.toISOString().slice(0, 10).replaceAll("-", "")});
  return `${base}?${params}`;
}
function renderChanges() {
  if (!data) return;
  const all = reviewEntries(), entries = visibleReviews();
  const triage = reviewTriage(all);
  const names = triage.decisions.length === 1 ? ` · ${triage.decisions[0].sheet_title}` : "";
  const labels = {matched:`객실 연결 완료 · 예약·금액 확인 ${triage.matched}`, check:`객실·수량·원본 점검 ${triage.check}`,
    decision:`객실 포함·제외 후보 ${triage.decisions.length}개 분류${names}`};
  $("#reviewTriage").hidden = !all.length;
  $$("[data-triage]").forEach(button => {
    const group = button.dataset.triage;
    button.textContent = labels[group];
    button.hidden = group === "decision" && !triage.decisions.length;
    button.setAttribute("aria-pressed", String($("#reviewMatchFilter").value === group));
  });
  $("#reviewTriageUnknown").hidden = !triage.check;
  $("#reviewTriageUnknown").textContent = `개별 상품 연결 점검 ${triage.check - triage.inventory} · 상품 연결 후 객실 구성·수량 점검 ${triage.inventory}` +
    (triage.unknown ? ` · 객실 대조 기록 없음 ${triage.unknown}` : "");
  const signature = JSON.stringify([all.length, reviewFilter, $("#reviewMatchFilter").value, $("#reviewSearch").value, $("#checkin").value, data.revision, data.busy,
    entries.map(e => [e.key, reviewStage(e), e.catalog_match, e.catalog_group_match, e.room_match, e.proposal, e.result, e.items_checked_at, e.rules_revision, reviewDrafts.get(e.key)])]);
  const oldResults = data.entries.filter(e => !e.archived && e.result && !confirmedClosure(e) && (e.result.counting_eligible === undefined || e.result.pricing_verified === undefined));
  $("#reviewMigration").classList.toggle("hidden", !oldResults.length);
  $("#reviewMigrationText").textContent = `이전 기준으로 수집한 ${oldResults.length}개 분류는 객실 수·금액 재검증이 필요합니다. 전체 수집을 한 번 실행하면 새 기준으로 검사하고, 남은 오류만 이곳에서 수정합니다.`;
  $("#reviewMigrateCollect").disabled = data.busy || reviewSaving || reviewCollectionStarting || reviewDrafts.size > 0;
  const daily = data.daily_review_job;
  $("#dailyReview").classList.toggle("hidden", !daily);
  if (daily) $("#dailyReviewResult").textContent = daily.scheduled_date + " · " + changeReviewText(daily);
  const matching = all.filter(reviewMatchesListFilter);
  const counts = {all: matching.length, inventory: 0, pricing: 0, availability: 0, source: 0, saved: 0};
  matching.forEach(e => counts[reviewStage(e)]++);
  $$("[data-review-count]").forEach(el => el.textContent = counts[el.dataset.reviewCount]);
  $("#proposalSummary").textContent = `객실·수량·원본 점검 ${triage.check}개 · 객실 연결 후 예약·금액 확인 ${triage.matched}개 · 현재 표시 ${entries.length}개 분류`;
  updateReviewControls();
  if (signature === proposalSignature) return;
  proposalSignature = signature;
  const opened = new Set($$("[data-review-detail][open]").map(el => el.dataset.reviewDetail));
  $("#changeList").innerHTML = entries.map(e => {
    const draft = reviewDrafts.get(e.key), stage = reviewStage(e), action = reviewAction(e);
    const r = e.result || {}, source = reviewKind(e) === "source";
    const decisions = roomDecisionItems(e);
    const pickRooms = decisions.length || (!source && stage !== "saved" && proposalReady(e) && reviewItems(e).length > 0);
    const inventory = reviewInventory(e), diagnosis = reviewDiagnosis(e);
    const match = savedMatch(e);
    const roomReview = needsRoomReview(e);
    const ratePlans = Object.keys(r.duplicate_rate_plans || {}).length;
    const excluded = match?.excluded_offers ?? (ratePlans + Object.keys(r.excluded_group_offers || {}).length);
    const excludedLabel = excluded === ratePlans ? "연박 요금제" : "선택일 판매상품";
    const expected = match?.expected ?? r.physical_room_count ?? e.rooms.length;
    const prices = Number.isInteger(r.priced_rooms) ? `적용 단가 ${r.priced_rooms}/${expected}` : "적용 단가 미확인";
    const sourceOnly = {title: "숙박일 예약 원본 확인", action: r.status || "선택일의 객실별 예약 상태를 확인하세요."};
    const guidance = decisions.length ? {title:"객실 포함·제외 후보", action:decisions.map(item =>
      item.title + (item.reason ? " · " + item.reason : "")).join(" / ")} : stage === "saved" ? action :
      !roomReview && !["pricing", "availability"].includes(stage) ? sourceOnly : diagnosis || action;
    const title = [e.major, e.sheet_title].filter((name, i, names) => name && names.indexOf(name) === i).join(" / ");
    const label = draft ? "저장 전 수정" : stage === "saved" ? "수정 저장 · 재집계 대기" : roomReview ? "객실·수량·원본 점검" : "객실 연결 완료";
    return `<article class="review-row" data-proposal="${e.key}"><div class="review-heading"><label class="review-select"><input type="checkbox" data-apply="${e.key}" aria-label="${esc(title)} 재수집 대상 선택" ${reviewSelected.has(e.key) ? "checked" : ""} ${data.busy ? "disabled" : ""}></label><div><strong>${esc(title)}</strong><small>DB 목록 ${e.rooms.length}개${excluded ? ` · ${excludedLabel} ${esc(excluded)}개 제외` : ""} · ${esc(catalogMatchText(e))} · ${esc(prices)} · 예약 조회일 ${esc(r.date || "기록 없음")}</small></div><span class="badge ${!draft && (!roomReview || stage === "saved") ? "ok" : "warn"}">${label}</span></div>
      <div class="review-guidance"><strong>${esc(guidance.title)}</strong><p>${esc(guidance.action)}</p>${inventory.grouped.length ? `<p class="review-inventory-warning">DB에 묶음 이름 ${inventory.grouped.length}개가 있습니다. 실제 개별 객실 ${inventory.count}개 후보를 확인해 주세요.</p>` : ""}${stage === "saved" && !e.review_recollection_attempted && r.status && r.status !== "정상" ? `<p>최근 미확인 사유: ${esc(r.status)}</p>` : ""}</div>
      <div class="review-row-actions"><a class="text-link" href="${esc(reviewSourceUrl(e))}" target="_blank" rel="noopener">예약 사이트 확인 ${icon("external-link")}</a>
      ${pickRooms ? `<button data-review-items="${e.key}" ${data.busy ? "disabled" : ""}>${icon("list-checks")}${decisions.length ? "상품 포함·제외 검토" : "수집 목록 적용"}</button>` : ""}
      ${roomReview || stage === "pricing" || draft ? `<button class="primary" data-review-edit="${e.key}" ${data.busy ? "disabled" : ""}>${icon("pencil")}${draft ? "수정 이어서 저장" : roomReview ? "객실·금액 DB 수정" : "등록 단가 수정"}</button>` : ""}
      ${draft ? `<button data-reset-review="${e.key}" ${data.busy ? "disabled" : ""}>수정 취소</button>` : ""}</div>
      <details data-review-detail="${e.key}" ${opened.has(e.key) ? "open" : ""}><summary>등록 객실과 수집 근거 보기</summary><div class="review-detail">${reviewComparison(e)}<p class="review-match">예약 조회 ${esc(r.checked_at || "없음")} · 상품 목록 확인 ${esc(e.items_checked_at || "없음")}</p></div></details></article>`;
  }).join("") || empty($("#reviewMatchFilter").value === "check" && !triage.check ? "점검할 객실·수량·원본 항목이 없습니다" :
    all.length ? "검색·필터에 맞는 항목이 없습니다" : "확인과 재수집을 마쳤습니다", "list-checks");
  updateReviewControls();
}
function reviewEntries() {
  return (data?.entries || []).filter(e => !e.archived && (needsAttention(e) || savedRecollectionDue(e) || reviewDrafts.has(e.key)));
}
function proposalReady(e) {
  const p = e.proposal;
  return !!(reviewKind(e) === "inventory" && p?.changed && p.safe && p.verified_change === true && !p.error && !p.review?.length && p.proposed?.length
    && p.revision === data.revision && p.parser_version === data.parser_version);
}
function reviewMatchesListFilter(e) {
  const filter = $("#reviewMatchFilter").value;
  if (filter === "decision") return roomDecisionItems(e).length > 0;
  if (filter === "check") return needsRoomReview(e);
  if (filter === "matched") return !needsRoomReview(e);
  return !filter || filter === "all" || filter === (savedMatch(e)?.status || "unverified");
}
function visibleReviews() {
  const query = $("#reviewSearch").value.trim().toLocaleLowerCase();
  return reviewEntries().filter(e => reviewMatchesListFilter(e) && (reviewFilter === "all" || reviewStage(e) === reviewFilter)
    && [e.major, e.sheet_title, e.company_id, ...e.rooms, ...reviewItems(e).map(item => item.title)].join(" ").toLocaleLowerCase().includes(query));
}
let reviewCollectionStarting = false, reviewSaving = false;
function reviewBatchKeys(scope = $("#batchCollectScope").value) {
  if (scope === "selected") return visibleReviews().filter(e => reviewSelected.has(e.key)).map(e => e.key);
  const targets = data.entries.filter(e => !e.archived &&
    (savedRecollectionDue(e) || (scope === "all" && needsAttention(e))));
  return [...new Set(targets.map(e => e.key))];
}
async function recollectReviews(keys, batchScope) {
  if (data.busy || reviewSaving || reviewCollectionStarting || !keys.length) return;
  if (keys.some(key => reviewDrafts.has(key))) throw new Error("재집계 대상의 객실·금액 수정을 먼저 저장하거나 취소해 주세요.");
  reviewCollectionStarting = true;
  try {
    updateReviewControls();
    const options = {change_review: true};
    if (batchScope === "all") options.review_all = true;
    if (batchScope === "saved") options.review_batch = true;
    await start("collect", keys, false, options);
  } catch (error) {
    if (batchScope) await refresh(true);
    throw error;
  } finally {
    reviewCollectionStarting = false;
    updateReviewControls();
  }
}
function reviewCanSave(e) {
  const draft = reviewDrafts.get(e.key);
  if (reviewKind(e) === "source" && !draft) return false;
  if ($("#reviewManual").checked) return !!reviewRooms(e).trim();
  return draft ? draft.revision === data.revision && !!draft.rooms.trim() : proposalReady(e);
}
function reviewRooms(e) {
  return reviewDrafts.get(e.key)?.rooms ?? (proposalReady(e) ? e.proposal.proposed.join("\n") : e.rooms.join("\n"));
}
function updateReviewControls() {
  if (!data) return;
  const visible = visibleReviews();
  const selectedEntries = visible.filter(e => reviewSelected.has(e.key));
  const count = selectedEntries.length;
  $("#reviewSelectAll").checked = !!visible.length && count === visible.length;
  $("#reviewSelectAll").indeterminate = count > 0 && count < visible.length;
  $("#reviewSelectedCount").textContent = `${selectedEntries.length}개 선택 · 저장 전 수정 ${reviewDrafts.size}개`;
  $("#applyLabel").textContent = "선택한 DB 수정 저장";
  const locked = data.busy || reviewSaving || reviewCollectionStarting || !!pendingReview;
  $$("[data-review-edit], [data-review-items], [data-reset-review]").forEach(button => button.disabled = locked);
  $("#reviewMigrateCollect").disabled = locked || reviewDrafts.size > 0;
  const batchKeys = reviewBatchKeys(), batchCount = batchKeys.length;
  const pendingDrafts = batchKeys.filter(key => reviewDrafts.has(key)).length;
  $("#batchCollectScope").disabled = locked;
  $("#batchCollectLabel").textContent = `일괄 재집계 (${batchCount})`;
  $("#applyAndCollect").disabled = locked || !batchCount || !!pendingDrafts;
  const scope = $("#batchCollectScope").value;
  $("#reviewBatchHint").textContent = pendingDrafts
    ? `대상 중 저장 전 수정 ${pendingDrafts}개가 있습니다. 해당 DB 수정을 저장하거나 취소한 뒤 재집계하세요.`
    : locked ? "저장 또는 수집 중입니다. 완료 후 목록과 대기 건수가 갱신됩니다."
    : batchCount ? `${scope === "selected" ? "화면에서 선택한" : scope === "all" ? "전체 확인 대상" : "저장 완료된"} ${batchCount}개 분류를 ${$("#checkin").value} 기준으로 객실 수·예약 상태·금액을 다시 수집하고 검증합니다.${reviewDrafts.size ? ` 다른 항목의 미저장 수정 ${reviewDrafts.size}개는 보관됩니다.` : ""}`
    : scope === "saved" ? "수정 저장한 캠핑장이 없습니다. 각 캠핑장에서 객실·금액을 확인하고 DB를 저장하세요."
    : scope === "selected" ? "재수집할 업체 왼쪽의 체크박스를 선택하세요." : "재수집할 확인 대상이 없습니다.";
  $("#applyChanges").disabled = locked || !selectedEntries.length || !selectedEntries.every(reviewCanSave);
  $("#reviewDelete").disabled = data.busy || !selectedEntries.length;
  $("#selectReady").disabled = data.busy || !visible.some(proposalReady);
  $$("[data-apply]").forEach(el => el.checked = reviewSelected.has(el.dataset.apply));
}
async function applyChanges() {
  const keys = visibleReviews().filter(e => reviewSelected.has(e.key)).map(e => e.key);
  if (!keys.length) throw new Error("변경을 확인한 항목을 선택해 주세요.");
  const entries = data.entries.filter((e) => keys.includes(e.key));
  if (!entries.every(reviewCanSave)) throw new Error("직접 확인 항목은 객실명을 수정하거나 재점검해 주세요. DB가 변경된 편집은 수정 취소 후 다시 확인해 주세요.");
  const removalDraft = entries.find(e => reviewDrafts.has(e.key)
    && e.rooms.some(room => !reviewRooms(e).split(/\r?\n/).map(name => name.trim()).filter(Boolean).includes(room)));
  if (removalDraft) return openReviewEditor(removalDraft);
  const edits = entries.map(e => reviewDrafts.has(e.key) ? reviewEdit(e, reviewDrafts.get(e.key)) : ({
    ...e, rooms: reviewRooms(e), rooms_only: true,
    room_authority: $("#reviewManual").checked ? "manual" : "auto",
    from_proposal: !$("#reviewManual").checked,
  }));
  await saveReviewed("/api/apply", {
    revision: data.revision, edits, force_manual: $("#reviewManual").checked, review_edit: true,
  }, keys);
}
function clearSavedReview(submission) {
  for (const key of submission.keys) {
    if (reviewDrafts.get(key) === submission.drafts.get(key)) {
      reviewDrafts.delete(key);
      reviewSelected.delete(key);
    }
  }
  proposalSignature = "";
}
function notifyReviewSaved(keys) {
  toast(`DB 저장 완료 · 일괄 재집계 대상 ${reviewBatchKeys("saved").length}개 분류`);
  if (view !== "changes") return;
  $("#batchCollectScope").value = "saved";
  updateReviewControls();
  const visible = new Set(visibleReviews().map(e => e.key));
  const last = data.entries.reduce((index, e, i) => keys.includes(e.key) ? i : index, -1);
  const next = [...data.entries.slice(last + 1), ...data.entries.slice(0, last + 1)]
    .find(e => visible.has(e.key) && !keys.includes(e.key) && !e.review_recollection_pending && !reviewDrafts.has(e.key));
  const target = next && ($(`[data-review-edit="${next.key}"]`) || $(`[data-review-detail="${next.key}"] > summary`));
  (target || $("#reviewSearch"))?.focus();
}
async function saveReviewed(path, payload, keys, dismissDialog = false) {
  if (data.busy || reviewSaving || reviewCollectionStarting || pendingReview) throw new Error("진행 중인 작업이 끝난 뒤 저장해 주세요.");
  const submission = {keys, drafts: new Map(keys.map(key => [key, reviewDrafts.get(key)]))};
  let savedNow = false, refreshed;
  reviewSaving = true;
  try {
    updateReviewControls();
    const saved = await api(path, {...payload, collect_after: false});
    if (saved.queued) {
      pendingReview = {...submission, id: saved.job_id};
      toast("객실·금액 DB 저장을 요청했습니다. 저장 완료 후 일괄 재집계할 수 있습니다.");
    } else {
      clearSavedReview(submission);
      savedNow = true;
    }
    refreshed = await refresh(true);
    if (view !== "changes") showView("changes");
  } finally {
    reviewSaving = false;
    updateReviewControls();
  }
  if (dismissDialog) $("#dialog").close();
  if (savedNow) {
    if (refreshed === false) toast("DB 저장 완료 · 연결을 복구하면 재수집 대상 수를 표시합니다.");
    else notifyReviewSaved(keys);
  }
}

function renderDiscoveries() {
  const signature = JSON.stringify(data.discoveries);
  if (signature === discoverySignature) return;
  discoverySignature = signature;
  $("#discoveryCount").textContent =
    "검색 후보 " + data.discoveries.length + "개";
  $("#discoveryList").innerHTML = data.discoveries.length
    ? `<div class="discovery-table"><table><thead><tr><th></th><th>업체 / 중분류</th><th>객실</th><th>예약 확인</th><th>원본</th></tr></thead><tbody>${data.discoveries.map((d, i) => `<tr><td><input type="checkbox" data-discovery="${i}" ${d.existing || !d.verified ? "disabled" : ""} aria-label="${esc(d.name)} 추가 선택"></td><td><span class="row-title">${esc(d.name)}</span><input data-discovery-title="${i}" value="${esc(d.name.slice(0, 31))}" maxlength="31" aria-label="중분류 이름"><div class="row-sub">${esc(d.company_id)} · ${esc(d.region)}</div></td><td>${d.rooms.length}</td><td><span class="badge ${d.verified ? "ok" : "warn"}">${d.existing ? "기존 DB 업체" : esc(d.status)}</span></td><td><a href="${esc(d.url)}" target="_blank" rel="noopener" title="네이버 원본 확인">${icon("external-link")}</a></td></tr>`).join("")}</tbody></table></div>`
    : empty("지역 검색 또는 링크 확인 결과가 표시됩니다", "map-pin");
}
async function addDiscoveries() {
  const indices = $$("[data-discovery]:checked").map((el) =>
    Number(el.dataset.discovery),
  );
  if (!indices.length)
    throw new Error("예약 링크와 객실이 확인된 신규 업체를 선택해 주세요.");
  const edits = indices.map((i) => {
    const d = data.discoveries[i];
    return {
      company_id: d.company_id,
      major: d.name,
      sheet_title: $(`[data-discovery-title="${i}"]`).value,
      region: d.region,
      rooms: d.rooms,
      price: "",
    };
  });
  const saved = await api("/api/apply", { revision: data.revision, edits });
  selected = new Set(saved.keys);
  activeKey = saved.keys[0];
  await refresh(true);
  showView("catalog");
  renderInspector();
  toast(saved.keys.length + "개 업체를 DB에 추가했습니다.");
}
function jobTitle(job) {
  if (job.kind === "catalog") return job.ai_review_requested ? "AI 상품·기준가 재검증" : "AI 상품·기준가 수집";
  if (job.ai_review_requested) return "AI 검토 항목 재수집";
  if (job.kind === "collect" && job.source_job_id && !job.scheduled_date) return "AI 자동 수집 · 오늘 예약";
  if (job.ai_monitor_requested && !job.scheduled_date) return "예약현황 수집 · AI 검토";
  if (job.scheduled_date) return "22시 예약 수집" + (job.retry_count ? " · 시작 재시도" : "");
  return kinds[job.kind] || job.kind || "활동 로그";
}
function changeReviewText(job) {
  if (job.kind === "catalog") {
    if (job.state === "queued") return "원장 수집 대기";
    if (job.state === "running") return "판매상품·기준가 확인 중";
    if (!["completed","issues"].includes(job.state)) return "원장 저장 완료 미확인";
    const r = job.catalog_review;
    if (!r) return "저장된 원장 점검 집계 없음";
    const fields = [["processed","상품 원본 조회"],["changed_entries","분류 수정"],["needs_review","AI 원본 재점검 대상"],["unprocessed","미처리"],["prices_saved","상품 기준가 저장"]];
    return fields.filter(([key]) => Number.isSafeInteger(r[key]) && r[key] >= 0)
      .map(([key,label]) => `${label} ${r[key]}${key === "prices_saved" ? "개" : "개 분류"}`).join(" · ");
  }
  const audit = job.ai_review;
  if (audit && ["completed", "issues", "stopped"].includes(job.state) &&
      ["total","processed","normal","needs_review","unprocessed","changed_entries","verified_after_fix"]
        .every(k => Number.isSafeInteger(audit[k]) && audit[k] >= 0) &&
      audit.processed + audit.unprocessed === audit.total && audit.normal + audit.needs_review === audit.processed &&
      audit.changed_entries <= audit.processed && audit.verified_after_fix <= Math.min(audit.changed_entries, audit.normal)) {
    return `Codex 검토 ${audit.total}개 분류 · 원장 수정 ${audit.changed_entries}개 · 수정 후 검증 완료 ${audit.verified_after_fix}개 · 확인 필요 ${audit.needs_review}개 · 미처리 ${audit.unprocessed}개`;
  }
  const r = job.change_review;
  if (r && ["completed", "issues", "stopped"].includes(job.state)) {
    const valid = ["pending", "auto_handled", "needs_action", "collection_failed", "new"]
      .every(key => Number.isSafeInteger(r[key]) && r[key] >= 0);
    if (valid && r.auto_handled + r.needs_action + r.collection_failed === r.pending) {
      return `시작 시 점검 대상 ${r.pending}개 분류 · 자동 처리 ${r.auto_handled}개 · 사용자 확인 ${r.needs_action}개 · 수집 실패·미완료 ${r.collection_failed}개 · 새로 발견 ${r.new}개`;
    }
  }
  const unsaved = job.unpublished_review;
  if (["failed", "interrupted"].includes(job.state) && Number.isSafeInteger(unsaved?.pending)
      && Number.isSafeInteger(unsaved.collection_failed) && unsaved.collection_failed >= 0 && unsaved.collection_failed <= unsaved.pending) {
    return `점검 결과 미저장 · 시작 시 점검 대상 ${unsaved.pending}개 분류 · 수집 실패·미완료 ${unsaved.collection_failed}개`;
  }
  if (job.change_review_requested === false && job.kind === "collect" && job.scheduled_date) return "등록 사이트의 당일 예약 상태 수집";
  if (!job.scheduled_date && !job.change_review_requested) return "";
  if (job.state === "queued") return "변경 점검 대기 중";
  if (job.state === "running") return "수집 중 · 변경 점검 결과 저장 전";
  return "저장된 변경 점검 집계 없음";
}
function renderJobs() {
  const signature = JSON.stringify(data.jobs);
  if (signature === jobsSignature) return;
  jobsSignature = signature;
  $("#jobCount").textContent = data.jobs.length + "개 작업";
  $("#jobList").innerHTML = data.jobs.map((j, i) => {
    const review = changeReviewText(j);
    return `<div class="job-row" data-job="${i}" tabindex="0" role="button"><div>${esc(formatTime(j.started_at))}<small>${j.kind === "catalog" ? "날짜 미지정 원장" : j.date ? "체크인 " + esc(j.date) : ""}</small></div><div><strong>${esc(jobTitle(j))}</strong><small>${j.kind === "catalog" ? "분류 처리 " + esc(j.completed ?? "—") + "/" + esc(j.total ?? "—") : `처리 ${j.completed}/${j.total} · 정상 ${j.normal} · 확인 필요 ${j.issues}`}</small>${review ? `<small>${esc(review)}</small>` : ""}</div><span class="badge ${j.state === "completed" ? "ok" : j.state === "failed" ? "error" : "warn"}">${esc(states[j.state])}</span><span class="muted">${j.finished_at ? esc(j.finished_at.slice(11, 16)) : "진행 중"}</span></div>`;
  }).join("") || empty("작업 이력이 없습니다", "clipboard-list");
}
function showLog(job = data.job) {
  if (job.remote_log) {
    return api('/api/job', {id: job.id}).then(showLog).catch(error => toast(error.message, true));
  }
  const review = changeReviewText(job);
  const logs = (job.logs || []).map(l =>
    `<div class="log-line"><time>${esc(l.time.slice(11))}</time>${esc(l.text)}</div>`,
  ).join("");
  openDialog(
    jobTitle(job),
    (review ? `<p>${esc(review)}</p>` : "") + (logs || empty("기록 없음")),
    [["닫기", () => $("#dialog").close()]],
  );
}
$$("nav button").forEach(
  (b) =>
    (b.onclick = () => {
      if (drawerDirty) {
        toast("입력한 내용을 먼저 저장해 주세요.");
        return;
      }
      showView(b.dataset.view);
    }),
);
$("#reviewStartupRetry").onclick = guarded(prepareReviewRetry);
$("#search").oninput = render;
$("#summarySearch").oninput = () => { renderSummary(); icons(); };
$("#refreshBusiness").onclick = guarded(async()=>{
  if (drawerDirty) throw new Error("입력한 내용을 먼저 저장해 주세요.");
  await api("/api/business-refresh", {revision:data.revision, date:$("#checkin").value});
  await refresh(true);
  toast(data.cloud ? "저장 자료 영업 보정 재계산 요청됨" : "영업 보정 재계산 완료");
});
$$("[data-business-mode]").forEach(button=>button.onclick=()=>{
  businessMode=button.dataset.businessMode;
  $$("[data-business-mode]").forEach(b=>b.setAttribute("aria-pressed",String(b===button)));
  renderSummary(); icons();
});
$("#editOrder").onclick = $("#catalogOrder").onclick = openOrderEditor;
$("#addCamp").onclick = guarded(() => openAddCamp());
$("#collectIssues").onclick = guarded(() => recollectReviews(data.entries.filter(needsAttention).map(e => e.key)));
$("#businessRows").onclick = guarded(async event => {
  const unit = event.target.closest("[data-unit-price]");
  if (unit) { editUnitPrice(data.entries.find(e=>e.key===unit.dataset.unitPrice),Number(unit.dataset.unitIndex)); return; }
  const toggle = event.target.closest("[data-company-toggle]");
  if (toggle) {
    const id = toggle.dataset.companyToggle;
    if (expandedCompanies.has(id)) expandedCompanies.delete(id); else expandedCompanies.add(id);
    renderSummary(); icons(); return;
  }
  const trend = event.target.closest("[data-company-trend]");
  if (trend) {
    const g = companies(data.entries).get(trend.dataset.companyTrend);
    if (g) await openTrend(g[0].key,g);
    return;
  }
  const edit = event.target.closest("[data-summary-edit]");
  if (edit) editModal([data.entries.find(e => e.key === edit.dataset.summaryEdit)]);
  const history = event.target.closest("[data-summary-history]");
  if (history) await openTrend(history.dataset.summaryHistory);
  const copy = event.target.closest("[data-summary-copy]");
  if (copy) editModal([data.entries.find(e => e.key === copy.dataset.summaryCopy)], true);
  const remove = event.target.closest("[data-summary-delete]");
  if (remove) confirmListRemoval([remove.dataset.summaryDelete]);
  const collect = event.target.closest("[data-summary-collect]");
  if (collect) await start("collect", [collect.dataset.summaryCollect]);
});
$("#statusFilter").onchange = () => {
  selected.clear();
  render();
};
$("#checkin").onchange = () => {
  tableSignature = "";
  render();
};
$("#reload").onclick = guarded(async () => {
  if (drawerDirty) throw new Error("입력한 내용을 먼저 저장해 주세요.");
  await refresh(true);
  renderInspector();
  toast("새로고침 완료");
});
$("#selectAll").onchange = (e) => {
  for (const entry of visibleEntries())
    e.target.checked ? selected.add(entry.key) : selected.delete(entry.key);
  render();
};
$("#catalogRows").onclick = (e) => {
  const check = e.target.closest("[data-select]");
  if (check) {
    check.checked
      ? selected.add(check.dataset.select)
      : selected.delete(check.dataset.select);
    render();
    return;
  }
  const row = e.target.closest("[data-key]");
  if (row) {
    if (drawerDirty) {
      toast("입력한 내용을 먼저 저장해 주세요.");
      return;
    }
    activeKey = row.dataset.key;
    inspectorTab = "rooms";
    renderInspector();
    render();
  }
};
$("#catalogRows").onkeydown = (e) => {
  if (e.key === "Enter" && e.target.matches("tr")) e.target.click();
};
$("#collectAll").onclick = guarded(() => startTopCollection(false));
$("#deskAiHistory").onclick = () => showView("history");
$("#deskAiCollect").onclick = guarded(() => startTopCollection(true));
$("#collectSelected").onclick = guarded(() => start("collect", [...selected]));
$("#scanSelected").onclick = guarded(() => start("scan", [...selected]));
$("#stop").onclick = guarded(async () => {
  const r = await api("/api/stop", {});
  toast(r.message);
});
$("#bulkEdit").onclick = () =>
  editModal(data.entries.filter((e) => selected.has(e.key)));
$("#applyChanges").onclick = guarded(applyChanges);
$("#reviewMigrateCollect").onclick = guarded(() => {
  if (reviewDrafts.size) throw new Error("수정 중인 DB를 먼저 저장해 주세요.");
  return start("collect", [], true, {change_review: true});
});
$("#batchCollectScope").onchange = updateReviewControls;
$("#applyAndCollect").onclick = guarded(() => {
  const scope = $("#batchCollectScope").value;
  return recollectReviews(reviewBatchKeys(scope), scope);
});
$("#reviewSearch").oninput = () => { renderChanges(); icons(); };
$("#reviewMatchFilter").onchange = () => { renderChanges(); icons(); };
$$("[data-triage]").forEach(button => button.onclick = () => {
  reviewFilter = "all";
  $("#reviewSearch").value = "";
  $("#reviewMatchFilter").value = button.dataset.triage;
  $$("[data-review-filter]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.reviewFilter === "all")));
  renderChanges(); icons();
});
$("#reviewManual").onchange = () => { proposalSignature = ""; renderChanges(); icons(); };
$$("[data-review-filter]").forEach(button => button.onclick = () => {
  reviewFilter = button.dataset.reviewFilter;
  $$("[data-review-filter]").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
  renderChanges(); icons();
});
$("#reviewSelectAll").onchange = event => {
  visibleReviews().forEach(e => event.target.checked ? reviewSelected.add(e.key) : reviewSelected.delete(e.key));
  $("#batchCollectScope").value = "selected";
  updateReviewControls();
};
$("#selectReady").onclick = () => {
  reviewSelected.clear();
  visibleReviews().filter(proposalReady).forEach(e => reviewSelected.add(e.key));
  updateReviewControls();
};
$("#reviewDelete").onclick = guarded(() => confirmListRemoval(visibleReviews().filter(e => reviewSelected.has(e.key)).map(e => e.key)));
$("#changeList").onchange = event => {
  const key = event.target.dataset.apply;
  if (key) {
    event.target.checked ? reviewSelected.add(key) : reviewSelected.delete(key);
    $("#batchCollectScope").value = "selected";
    updateReviewControls();
  }
};
$("#changeList").oninput = event => {
  const key = event.target.dataset.proposed;
  if (!key) return;
  const old = reviewDrafts.get(key);
  reviewDrafts.set(key, {rooms: event.target.value, revision: old?.revision ?? data.revision});
  reviewSelected.add(key);
  $(`[data-draft-note="${key}"]`).textContent = "저장 전 수정";
  updateReviewControls();
};
$("#changeList").addEventListener(
  "click",
  guarded(async (e) => {
    const edit = e.target.closest("[data-review-edit]");
    if (edit) editModal([data.entries.find(entry => entry.key === edit.dataset.reviewEdit)]);
    const button = e.target.closest("[data-review-items]");
    if (button) {
      openItemRules(button.dataset.reviewItems);
    }
    const recollect = e.target.closest("[data-review-recollect]");
    if (recollect) await recollectReviews([recollect.dataset.reviewRecollect]);
    const remove = e.target.closest("[data-review-delete]");
    if (remove) confirmListRemoval([remove.dataset.reviewDelete]);
    const reset = e.target.closest("[data-reset-review]");
    if (reset) {
      reviewDrafts.delete(reset.dataset.resetReview);
      proposalSignature = "";
      renderChanges(); icons();
    }
  }),
);
$("#archive").onclick = guarded(() => confirmListRemoval([...selected], $("#statusFilter").value !== "archived"));
$("#discoverForm").onsubmit = guarded(async (e) => {
  e.preventDefault();
  await start("discover", null, false, {
    region: $("#region").value,
    keyword: $("#keyword").value,
    limit: Number($("#limit").value),
  });
});
$("#verifyLinks").onclick = guarded(() =>
  start("verify", null, false, {
    links: $("#importLinks").value,
    region: $("#region").value,
  }),
);
$("#region").oninput = () =>
  ($("#naverSearch").href =
    "https:\x2f\x2fmap.naver.com/p/search/" +
    encodeURIComponent($("#region").value + " " + $("#keyword").value));
$("#addDiscoveries").onclick = guarded(addDiscoveries);
$("#dailyReviewLog").onclick = () => { if (data.daily_review_job) showLog(data.daily_review_job); };
$("#jobList").onclick = (e) => {
  const row = e.target.closest("[data-job]");
  if (row) showLog(data.jobs[Number(row.dataset.job)]);
};
$("#jobList").onkeydown = (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    e.target.click();
  }
};
$("#showLog").onclick = () => showLog();
$("#closeDialog").onclick = () => $("#dialog").close();
window.addEventListener("beforeunload", (e) => {
  if (drawerDirty || reviewDrafts.size || CampingDesk.volatile()) {
    e.preventDefault();
    e.returnValue = "";
  }
});
window.addEventListener("resize", () => {
  for (const selector of ["#historyChart", "#trendRate", "#trendRevenue"]) {
    redrawHistoryChart.get($(selector))?.();
  }
});
$("#dialog").addEventListener("close", () => { activeTrend = null; pendingAdd = null; });
CampingDesk.bind();
icons();
setInitialLoading(true);
refresh();
async function poll() {
  if (!document.hidden) await refresh();
  setTimeout(poll, window.bookingCloudApi ? (data?.busy ? 12000 : 45000) : 2200);
}
setTimeout(poll, window.bookingCloudApi ? 12000 : 2200);
