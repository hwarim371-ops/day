"use strict";
const deskVenueMerchants = new WeakMap();
function deskMerchantByPlace(entries) {
  if (deskVenueMerchants.has(entries)) return deskVenueMerchants.get(entries);
  const paths = new Map(), owners = new Map();
  for (const entry of entries) {
    if (entry.archived || !/^\d+$/.test(String(entry.company_id))) continue;
    const merchants = paths.get(entry.company_id) || new Set();
    paths.set(entry.company_id,merchants);
    const review = entry.catalog_review;
    if (review?.verified === true) {
      const source = /^https:\/\/(?:m\.)?booking\.naver\.com(\/booking\/\d+\/bizes\/\d+)(?:\/items)?\/?(?:\?[^#]*)?$/.exec(review.source_url || "");
      if (source) merchants.add(source[1]);
    }
    for (const proof of Object.values(entry.catalog_match?.rooms || {})) {
      if (!proof?.source_checked_at || historyStamp(proof.checkin) === null) continue;
      const path = /^product:(\/booking\/\d+\/bizes\/\d+)\/items\/\d+$/.exec(proof.item_key);
      if (path) merchants.add(path[1]);
    }
    const result = entry.result, sales = result?.selected_day_sales;
    if (Array.isArray(sales?.rooms) && result.date === sales.date && result.checked_at && !result.superseded && !result.stale
        && !result.parser_stale_only && !entry.changed && !entry.pending_collection) {
      const start = historyStamp(sales.date);
      if (start !== null) {
        const next = new Date(start + 86400000).toISOString().slice(0,10);
        for (const room of sales.rooms) {
          if (datedBookingItem(room.source_url,sales.date,next) !== room.item_key) continue;
          const path = /^product:(\/booking\/\d+\/bizes\/\d+)\/items\/\d+$/.exec(room.item_key);
          if (path) merchants.add(path[1]);
        }
      }
    }
  }
  for (const [place, merchants] of paths) {
    for (const path of merchants) owners.set(path,owners.has(path) ? null : place);
  }
  const unique = new Map();
  for (const [path,place] of owners) {
    if (place && paths.get(place).size === 1) unique.set(place,path);
  }
  deskVenueMerchants.set(entries,unique);
  return unique;
}

function deskVenueUrl(entries, checkin, catalog = false) {
  const place = entries[0]?.company_id;
  if (!/^\d+$/.test(String(place)) || entries.some(entry => entry.company_id !== place)) return "";
  const ledger = typeof data !== "undefined" && Array.isArray(data?.entries) ? data.entries : entries;
  const merchant = deskMerchantByPlace(ledger).get(place);
  if (!merchant) return catalog ? "" : reviewSourceUrl(entries[0], checkin);
  const url = new URL("https:\x2f\x2fm.booking.naver.com" + merchant + (catalog ? "" : "/items"));
  const start = historyStamp(checkin);
  if (start !== null) {
    url.searchParams.set("startDate", checkin);
    url.searchParams.set("endDate", new Date(start + 86400000).toISOString().slice(0, 10));
    if (!catalog) url.searchParams.set("guests", "2");
  }
  return url.href;
}

const CampingDesk = (() => {
  let drafts, scope, filterName = "ledger", query = "", message = "", errorMessage = false;
  let historyKey = "", historyResponse, historyError = "", generation = 0, renderFrame = 0;
  let model, modelStamp, lastEntries, isSaving = false, collecting = false;
  const opened = new Set(), openedCategory = new Map(), selectedCompanies = new Map();
  let selectionDay = "", selectionAction = "";
  const day = () => $("#checkin").value;
  const formatNumber = number => number.toLocaleString("ko-KR");
  const rate = value => value == null ? "미확인" : formatOccupancy(value);
  const won = value => value == null ? "미확인" : formatNumber(value) + "원";
  const entryByKey = key => data?.entries.find(e => e.key === key);
  const dirty = group => group.entries.some(e => drafts.has(e.key));
  const pending = group => group.entries.some(pendingCollection);
  function issueKind(category) {
    const entry = category.entry;
    if (pendingCollection(entry) && !entry.review_recollection_attempted) return "";
    const r = entry.result, p = entry.proposal;
    if (!r && !p?.changed && !p?.error) return "";
    if (r?.status?.startsWith("오류") || p?.error) return "수집 오류";
    const note = BookingDeskEditor.reviewNote(entry,category,day());
    if (note) return note.informational ? "" : note.label;
    if (deskReservationClearsReview(entry, category, day())) return "";
    if (p?.added?.length || p?.review?.length || p?.manual_missing?.length || p?.manual_new_review) return "객실 구성 확인";
    if (r?.missing > 0 || r?.collection_review || p?.collection_review) return "예약 원본 확인";
    if (r?.status === "정상" && r.parser_stale_only && !p?.changed) return "";
    if (!needsAttention(entry) && !p?.changed) return "";
    if (savedMatch(entry)?.status === "quantity" || entry.room_inventory?.length || r?.occupancy_scope === "room_type") return "실물 수량 확인";
    const kind = entry.review_reason_type || reviewKind(entry);
    if (kind === "pricing") return "단가 확인";
    if (kind === "availability") return "마감 사유 확인";
    if (kind === "inventory") return "객실 구성 확인";
    return "예약 원본 확인";
  }
  function reasons(group) {
    const known = new Set(group.categories.map(issueKind).filter(Boolean));
    if (group.categories.some(c => c.reason === "동일 객실·판매상품의 분류 배정 확인")) known.add("객실 중복 확인");
    if (group.categories.some(c => c.reason === "객실별 판매 근거와 집계 수량 대조 필요")) known.add("예약 수량 확인");
    return [...known];
  }
  function attention(group) {
    return group.entries.some(e => drafts.conflict(e)) || group.partial && group.capacity > 0 || reasons(group).length > 0;
  }
  const catalogAttention = group => group.entries.some(entry => BookingDeskEditor.catalogAction(entry));
  function setMessage(text, isError = false) {
    message = text;
    errorMessage = isError;
    const live = $("#deskFeedback");
    if (live) {
      live.textContent = text;
      live.classList.toggle("is-error", isError);
    }
  }
  function reportError(text, initial = false) {
    setMessage(text || "자료를 불러오지 못했습니다.", true);
    if (initial && $("#deskRows")) {
      $("#deskRows").innerHTML = '<tr><td colspan="7" class="desk-empty">운영 자료를 불러오지 못했습니다. <button data-desk-reload>다시 불러오기</button></td></tr>';
      $("#deskRows [data-desk-reload]").disabled = false;
    }
  }
  function ensureStore() {
    const next = data.drive_url || data.folder || location.pathname;
    if (scope === next && drafts) return;
    scope = next;
    modelStamp = null; historyKey = ""; historyResponse = null;
    drafts = BookingDeskDrafts.create(data);
    opened.clear();
    openedCategory.clear();
    selectedCompanies.clear();
    generation++;
  }
  function stamp() {
    return [day(), data.manifest || [data.revision, data.job?.id, data.job?.state,
      data.job?.finished_at, data.entries.map(e => e.result?.checked_at || "").join()].join("|")].join("/");
  }
  function loadHistory(force = false) {
    if (!day() || (!force && day() === data.today && !$("#deskTrend").open)) return;
    const key = stamp();
    if (historyKey === key && !force) return;
    historyKey = key;
    historyResponse = null;
    historyError = "";
    const requestedDate = day();
    api("/api/desk-history?date=" + encodeURIComponent(requestedDate)).then(result => {
      if (key !== historyKey || stamp() !== key || result.date !== requestedDate) return;
      if (data.manifest && result.manifest && result.manifest !== data.manifest) {
        historyError = "저장 자료가 갱신됐습니다. 이력을 다시 불러오세요.";
      } else historyResponse = result;
      modelStamp = null;
      if (view === "desk") render();
    }).catch(err => {
      if (historyKey !== key) return;
      historyError = err.message || "이력 조회 실패";
      if (view === "desk") render();
    });
  }
  function figures() {
    const key = stamp() + businessMode + (data.order_revision || "");
    if (modelStamp !== key || !data.manifest && lastEntries !== data.entries) {
      model = deskMetrics(data.entries, day(), {
        historyByKey: historyKey === stamp() ? historyResponse?.historyByKey || {} : {},
        currentDay:data.today, mode: businessMode, parserVersion: data.parser_version
      });
      lastEntries = data.entries;
      modelStamp = key;
    }
    return model;
  }
  function tone(state, text) {
    return `<span class="desk-status" data-state="${state}"><span class="desk-status-mark" aria-hidden="true"></span>${esc(text)}</span>`;
  }
  function stateOf(group) {
    if (group.entries.some(e => drafts.conflict(e))) return ["conflict", "원장 변경 · 비교 필요"];
    if (group.entries.some(e => drafts.has(e.key) && drafts.problem(e))) return ["conflict", "입력 확인"];
    if (dirty(group)) return ["draft", "수정 중"];
    if (pending(group)) {
      const waiting = group.entries.filter(e => e.review_recollection_pending || e.pending_collection || e.changed);
      const checkedAfterSave = waiting.length && waiting.every(e => e.review_recollection_attempted &&
        !e.result?.superseded && e.result?.date === day());
      if (!checkedAfterSave) return ["pending", "저장됨 · 재수집 대기"];
      if (!(group.capacity > 0)) return ["review", "재수집 후 예약 미확인"];
    }
    const issues = reasons(group);
    if (issues.length) {
      const label = issues[0] + (issues.length > 1 ? " 외 " + (issues.length - 1) + "건" : "");
      return [issues.includes("수집 오류") ? "conflict" : "review", label];
    }
    if (group.capacity > 0 && group.partial) return ["review", "일부 조회"];
    if (group.categories.some(c => c.entry.result?.parser_stale_only && c.entry.result?.date === day() && c.reservationRate == null)) return ["missing","새 기준 재수집"];
    if (group.off) return ["missing", "휴장"];
    const info = typeof BookingDeskEditor !== "undefined" && group.categories
      .map(c => BookingDeskEditor.reviewNote(c.entry,c,day())).find(note => note?.informational);
    if (info) return ["ok", info.label];
    if (group.reservationRate == null && group.occupancyRate == null && group.revenue == null)
      return ["missing", group.categories.every(c => c.reason === "선택일 수집 기록 없음") ? "선택일 미수집" : "근거 미확인"];
    if (group.reservationRate != null && group.categories.every(c => c.off || c.reservationRate != null && c.capacity > 0)) {
      return ["ok", group.reserved === 0 && !group.categories.some(c => c.off) ? "전체 예약 가능" : "예약 확인 완료"];
    }
    if ([group.reservationRate,group.occupancyRate,group.revenue].some(v => v == null)) return ["missing", "일부 지표 확인"];
    return ["ok", "정상"];
  }
  function showKpis(totals) {
    const measured = (n, text) => `<em>${esc(text)}</em><span> · ${n}/${totals.companies}개 업체 확인</span>`;
    const base = totals.currentRoster ? "등록 사이트" : "당시 원장 수가 확인된 사이트";
    const registered = totals.capacity ?? totals.registered;
    const coverage = `${totals.reservationCompanies}/${totals.companies}개 업체 조회`;
    const count = registered == null ? "" : `${base} ${formatNumber(registered)}개 · `;
    const booked = totals.reserved == null ? "예약 완료 수 미확인" : `예약 완료 ${formatNumber(totals.reserved)}개`;
    const scope = totals.physicalScopeUnknown ? " · 통대관 포함 객실 수 미확인" : totals.capacity > 0 && totals.partial ? " · 일부 조회 · 확인된 예약 기준" : "";
    const list = [
      [totals.physicalScopeUnknown ? "판매 단위 예약률" : totals.unknown > 0 ? "확인된 예약 비율" : "가동률 (예약률)", rate(totals.reservationRate), `<em>${count}${booked}</em><span> · ${coverage}${scope}</span>`],
      [totals.partial ? "확인분 예상 매출" : "예상 매출", won(totals.partial ? totals.knownRevenue : totals.revenue), measured(totals.revenueCompanies, totals.revenue == null ? "예약·단가 근거 미확인" : "원장 단가 확인 업체 합계")]
    ];
    $("#deskKpis").innerHTML = list.map(([label,value,detail]) => `<div class="desk-kpi"><span>${label}</span><strong${value === "미확인" ? ' class="desk-unknown"' : ""}>${value}</strong><small>${detail}</small></div>`).join("");
  }
  function showBar() {
    const keys = drafts.keys(), n = keys.length;
    const saved = data.entries.filter(e => !e.archived && !e.held && savedRecollectionDue(e,day()));
    const waiting = isSaving || drafts.saving;
    $("#deskDraftCount").textContent = waiting ? "변경 사항 저장 중" : n ? `저장 전 수정 ${n}개 분류` : "저장 전 수정 없음";
    const save = $("#deskSave"), again = $("#deskRecollect");
    const label = save.querySelector("span") || save;
    label.textContent = waiting ? "일괄 저장 중…" : n ? `변경 일괄 저장 (${n})` : "변경 일괄 저장";
    save.disabled = !n || selectionLocked();
    (again.querySelector("span") || again).textContent = saved.length ? `저장 항목 재수집 (${saved.length})` : "저장 항목 재수집";
    again.disabled = !saved.length || selectionLocked() || saved.some(e => drafts.has(e.key));
    const lost = keys.filter(k => !entryByKey(k) || entryByKey(k).archived);
    let orphanButton = $("#deskOrphans");
    if (lost.length && !orphanButton) {
      orphanButton = document.createElement("button");
      orphanButton.id = "deskOrphans";
      orphanButton.onclick = () => showOrphans(lost);
      $("#deskDraftCount").after(orphanButton);
    }
    if (orphanButton) {
      orphanButton.hidden = !lost.length;
      orphanButton.textContent = `원장에서 빠진 수정 ${lost.length}개`;
      orphanButton.onclick = () => showOrphans(lost);
    }
    const notification = drafts.storageWarning || message;
    if ($("#deskFeedback").textContent !== notification) $("#deskFeedback").textContent = notification;
    $("#deskFeedback").classList.toggle("is-error", errorMessage || !!drafts.storageWarning);
  }
  function showOrphans(keys) {
    openDialog("원장에서 빠진 수정", keys.map(key => `<p>${esc(key)}</p><textarea readonly aria-label="임시 입력 내용">${esc(JSON.stringify(drafts.get(key), null, 2))}</textarea>`).join(""), [
      ["닫기", () => $("#dialog").close()], ["표시한 임시 입력 폐기", () => {
        keys.forEach(key => drafts.remove(key)); $("#dialog").close(); render();
      }]
    ]);
  }
  const held = group => group.entries.some(e => e.held === true);
  const memberKeys = group => JSON.stringify(group.entries.map(e => e.key).sort());
  function filter(value) { filterName = value; }
  function revealCompany(entry) {
    filter(entry.held ? "held" : "ledger");
    query = ""; $("#deskSearch").value = "";
    const id = String(entry.company_id || entry.key);
    opened.add(id); openedCategory.set(id,entry.key);
    render();
    const detail = document.getElementById("desk-detail-" + id);
    const ledger = detail?.querySelector(".desk-registered-editor");
    if (ledger) ledger.open = true;
    detail?.previousElementSibling?.querySelector("[data-desk-company]")?.focus({preventScroll:true});
    detail?.previousElementSibling?.scrollIntoView({block:"nearest"});
  }
  function matches(group) {
    if (held(group) !== (filterName === "held")) return false;
    if (filterName === "all" && !(group.capacity > 0)) return false;
    if (filterName === "draft" && !dirty(group) || filterName === "issue" && !attention(group) || filterName === "catalog" && !catalogAttention(group) || filterName === "saved" && !pending(group)) return false;
    if (!query) return true;
    const names = (group.categories || []).flatMap(c => (c.confirmedRooms || []).map(room => room.room));
    return [group.label, ...names, ...group.entries.flatMap(e => [e.company_id,e.major,e.sheet_title,e.region,...e.rooms,drafts.get(e.key)?.rooms])]
      .some(v => String(v || "").toLocaleLowerCase().includes(query));
  }
  function showFilters(groups, visible) {
    const active = groups.filter(g => !held(g));
    const counts = {all:active.filter(g => g.capacity > 0).length, ledger:active.length, held:groups.length-active.length, issue:active.filter(attention).length, catalog:active.filter(catalogAttention).length, draft:active.filter(dirty).length, saved:active.filter(pending).length};
    $$("#deskFilters [data-desk-filter]").forEach(b => {
      b.setAttribute("aria-pressed", String(b.dataset.deskFilter === filterName));
      const count = b.querySelector("[data-desk-filter-count]");
      if (count) count.textContent = String(counts[b.dataset.deskFilter]);
    });
    $("#deskCount").textContent = `업체 ${visible.length} / ${filterName === "held" ? counts.held : counts.ledger}곳`;
  }
  const working = () => !!(isSaving || collecting || drafts?.saving || drafts?.pending || selectionAction);
  const selectionLocked = () => !data || data.busy || working() || typeof aiDispatching !== "undefined" && aiDispatching;
  function showSelection(visible) {
    if (selectionDay !== day()) {selectedCompanies.clear(); selectionDay = day();}
    const kept = visible.filter(g => selectedCompanies.get(g.id) === memberKeys(g));
    selectedCompanies.clear();
    for (const group of kept) selectedCompanies.set(group.id, memberKeys(group));
    const count = kept.length, locked = selectionLocked();
    const head = $("#deskSelectAll");
    head.disabled = !visible.length || locked;
    head.checked = visible.length > 0 && count === visible.length;
    head.indeterminate = count > 0 && count < visible.length;
    for (const box of $$("#deskRows [data-desk-select-company]")) {
      box.checked = selectedCompanies.has(box.dataset.deskSelectCompany);
      box.disabled = locked;
      box.closest("tr").classList.toggle("is-selected", box.checked);
    }
    const hasDraft = kept.some(dirty);
    $("#deskSelectedCount").textContent = count ? `업체 ${count}곳 선택` + (hasDraft ? " · 선택한 업체의 수정을 먼저 저장해 주세요." : "") : "선택한 업체 없음";
    $("#deskSelection").classList.toggle("has-selection", !!count);
    for (const button of $$("#deskSelection [data-desk-action]")) {
      const action = button.dataset.deskAction;
      button.hidden = action === "hold" && filterName === "held" || action === "resume" && filterName !== "held";
      button.disabled = locked || !count || hasDraft || action === "collect" && (filterName === "held" || historyStamp(day()) === null);
    }
    if (data && typeof renderAiMonitor === "function") renderAiMonitor();
  }
  function selectCompanies(box) {
    if (selectionLocked()) return;
    const visible = figures().groups.filter(matches);
    const target = box === $("#deskSelectAll") ? visible : visible.filter(g => g.id === box.dataset.deskSelectCompany);
    for (const group of target) {
      if (box.checked) selectedCompanies.set(group.id, memberKeys(group));
      else selectedCompanies.delete(group.id);
    }
    showSelection(visible);
  }
  function selectedAction(action) {
    if (selectionLocked()) return;
    if (!["hold","resume","delete","collect"].includes(action) || selectionDay !== day()) return;
    const selected = figures().groups.filter(g => matches(g) && selectedCompanies.get(g.id) === memberKeys(g));
    if (!selected.length || selected.some(dirty)) return;
    const keys = selected.flatMap(g => g.entries.map(e => e.key));
    const revision = data.revision, date = day();
    const count = selected.length, label = `업체 ${count}곳 · ${keys.length}개 분류`;
    if (action === "collect" && (selected.some(held) || historyStamp(date) === null)) return;
    if (action === "resume" && selected.some(g => !held(g)) || action === "hold" && selected.some(held)) return;
    async function apply() {
      if (selectionLocked() || day() !== date || data.revision !== revision || selected.some(dirty)) {
        setMessage("업체 상태가 변경됐습니다. 대상과 날짜를 다시 확인해 주세요.", true);
        if (action === "delete") $("#dialog").close();
        return;
      }
      selectionAction = action;
      const status = {delete:"삭제",hold:"보류",resume:"보류 해제",collect:"재수집"};
      setMessage(`${label} ${status[action]} 요청 중…`); drawRows();
      try {
        if (action === "collect") {
          await api("/api/start",{kind:"collect",keys,revision,date,all:false,company_scope:true});
        } else if (action === "delete") {
          await api("/api/archive",{keys,revision,archived:true,company_scope:true});
        } else {
          await api("/api/hold",{keys,revision,held:action === "hold",company_scope:true});
        }
        selected.forEach(g => selectedCompanies.delete(g.id));
        if (action === "delete") $("#dialog").close();
        const current = await refresh(true);
        const result = action === "collect" ? `${date} 재수집 요청을 접수했습니다.` : status[action] + " 완료";
        setMessage(`${label} · ${result}` + (current ? "" : " · 원장 새로고침 필요"));
      } catch (err) {
        if (action === "delete") $("#dialog").close();
        setMessage(status[action] + " 확인 필요 · " + err.message, true);
        await refresh(true);
      } finally {selectionAction = ""; drawRows();}
    }
    if (action !== "delete") return apply();
    openDialog(`선택한 업체 ${count}곳 삭제`, `<p>총 ${keys.length}개 분류를 수집 대상에서 삭제합니다. 과거 기록은 보존되며 ‘보관한 항목’에서 복원할 수 있습니다.</p><ul class="removal-list">${selected.map(g => `<li><strong>${esc(g.label)}</strong><small>${g.entries.length}개 분류</small></li>`).join("")}</ul>`, [
      ["취소", () => $("#dialog").close()], ["선택 삭제",apply,true]
    ]);
  }
  function displayGroup(group) {
    const state = held(group) ? ["held", "수집 보류"] : stateOf(group), isOpen = opened.has(group.id);
    const categoryHint = group.entries.length > 1 ? `${group.entries.length}개 분류` : group.entries[0].region || "";
    const source = deskVenueUrl(group.entries, day());
    const companyName = source ? `<a class="desk-place-link" data-desk-company-link="${esc(group.id)}" href="${esc(source)}" target="_blank" rel="noopener noreferrer" aria-label="${esc(group.label)} 예약 사이트 열기 (새 탭)">${esc(group.label)}${icon("external-link")}</a>` : `<strong>${esc(group.label)}</strong>`;
    const toggle = `<button type="button" data-desk-company="${esc(group.id)}" class="desk-expand" aria-label="${esc(group.label)} 객실 편집 ${isOpen ? "접기" : "펼치기"}" title="객실 편집 ${isOpen ? "접기" : "펼치기"}" aria-expanded="${isOpen}" aria-controls="desk-detail-${esc(group.id)}">${icon(isOpen ? "chevron-down" : "chevron-right")}</button>`;
    const catalog = group.entries.map(e => ({entry:e, action:BookingDeskEditor.catalogAction(e)})).filter(row => row.action);
    const first = catalog[0];
    const catalogStatus = first ? `<button class="desk-catalog-alert" type="button" data-desk-catalog="${esc(first.entry.key)}" aria-controls="desk-detail-${esc(group.id)}" title="${esc(first.action.detail)}">${esc(first.action.label)}${catalog.length > 1 ? " · " + catalog.length + "개 분류" : ""}</button>` : "";
    const dates = group.categories.filter(c => c.entry.result?.date === day())
      .map(c => c.entry.result.checked_at).filter(Boolean).sort();
    const note = group.categories.map(c => BookingDeskEditor.reviewNote(c.entry,c,day())).find(n => n && n.label === state[1]);
    const explanation = note ? `<small class="desk-status-reason">${esc(note.detail)}</small>` : "";
    const checked = dates.length ? `<small class="desk-observed-time">예약 조회 ${esc(formatTime(dates.at(-1)))}</small>` : "";
    const revenue = group.revenue != null ? won(group.revenue) : group.unknown > 0 && group.knownRevenue != null ? "확인분 " + won(group.knownRevenue) : group.missingPrices > 0
      ? `예약 ${group.missingPrices}자리 단가 미확인` : group.reserved > 0 ? "예약 금액 미확인" : "미확인";
    const registered = group.registered ?? (day() === data.today ? group.entries.reduce((n,e) => n + (e.rooms?.length || 0),0) : null);
    const cell = v => `<td${v.includes("미확인") ? ' class="desk-unmeasured"' : ""}>${esc(v)}</td>`;
    return `<td><div class="desk-company-cell">${toggle}<div>${companyName}${categoryHint ? "<small>"+esc(categoryHint)+"</small>" : ""}${catalogStatus}</div></div></td><td>${group.capacity == null && registered == null ? "—" : formatNumber(group.capacity ?? registered)}</td>${cell(group.reserved == null ? "미확인" : formatNumber(group.reserved))}${cell(group.physicalScopeUnknown ? "실물 가동률 미확인" : group.unknown > 0 && group.reservationRate != null ? "확인분 " + rate(group.reservationRate) : rate(group.reservationRate))}${cell(revenue)}<td>${tone(...state)}${explanation}${checked}</td><td class="desk-choice"><label><input type="checkbox" data-desk-select-company="${esc(group.id)}" aria-label="${esc(group.label)} 선택"></label></td>`;

  }
  function editorFor(group) {
    const e = group.entries.find(item => item.key === openedCategory.get(group.id)) || group.entries[0];
    const category = group.categories.find(c => c.key === e.key);
    const tabs = group.entries.length > 1 ? `<div class="desk-category-switch" role="group" aria-label="편집할 분류">${group.entries.map(item => `<button data-desk-category="${esc(item.key)}" aria-pressed="${item.key === e.key}">${esc(item.sheet_title)}${drafts.has(item.key) ? " · 수정 중" : ""}${BookingDeskEditor.catalogAction(item) ? " · 확인 필요" : ""}</button>`).join("")}</div>` : "";
    const draft = drafts.get(e.key);
    const toolbar = `<div class="desk-category-head"><div>${tabs}</div><div class="desk-row-tools"><button data-desk-graph="${esc(group.id)}">${icon("chart-no-axes-combined")}업체 추이</button><button data-desk-archive="${esc(e.key)}" aria-label="${esc(e.sheet_title)} 보관">${icon("archive")}보관</button></div></div>`;
    const conflict = drafts.conflict(e) ? `<p class="desk-warning" role="status">편집 중 원장이 변경됐습니다. <button data-desk-compare="${esc(e.key)}">변경 내용 비교</button></p>` : "";
    const rich = BookingDeskEditor.render(e, draft, {day:day(), locked:false, category});
    return toolbar + conflict + rich + (draft ? `<button class="desk-reset" data-desk-reset="${esc(e.key)}">이 분류의 임시 수정 취소</button>` : "");
  }
  function reconcile(visible) {
    const tbody = $("#deskRows");
    const prev = new Map([...tbody.children].map(row => [row.dataset.token, row]));
    let cursor = tbody.firstElementChild;
    const rowFor = (token, className) => {
      let row = prev.get(token);
      if (!row) row = document.createElement("tr");
      row.dataset.token = token; row.className = className; prev.delete(token);
      if (row !== cursor) tbody.insertBefore(row, cursor);
      cursor = row.nextElementSibling;
      return row;
    };
    for (const group of visible) {
      const open = opened.has(group.id);
      const row = rowFor("g/" + group.id, "desk-company" + (open ? " is-open" : ""));
      const html = displayGroup(group);
      if (row._source !== html) {row.innerHTML = html; row._source = html;}
      if (!open) continue;
      const detail = rowFor("d/" + group.id, "desk-row-detail");
      detail.id = "desk-detail-" + group.id;
      const e = group.entries.find(item => item.key === openedCategory.get(group.id)) || group.entries[0];
      const signature = [generation, day(),e.key, data.revision, e.result?.checked_at, e.rules_revision, drafts.conflict(e), data.manifest].join("/");
      if (detail._source !== signature) {
        const focused = detail.contains(document.activeElement);
        if (!focused || detail._generation !== generation || detail._key !== e.key || detail._day !== day()) {
          detail.innerHTML = '<td colspan="7"><div class="desk-category">' + editorFor(group) + "</div></td>";
          detail._source = signature; detail._generation = generation; detail._key = e.key; detail._day = day();
        }
      }
      const fields = detail.querySelector(".desk-edit-fields");
      if (fields) fields.disabled = !!selectionAction && selectedCompanies.has(group.id);
      const archive = detail.querySelector("[data-desk-archive]");
      if (archive) archive.disabled = selectionLocked();
      const reset = detail.querySelector("[data-desk-reset]");
      if (drafts.has(e.key) && !reset) {
        const button = document.createElement("button");
        button.className = "desk-reset"; button.dataset.deskReset = e.key; button.textContent = "이 분류의 임시 수정 취소";
        detail.querySelector(".desk-category").append(button);
      } else if (!drafts.has(e.key)) reset?.remove();
    }
    for (const old of prev.values()) old.remove();
    if (!visible.length) tbody.innerHTML = '<tr><td colspan="7" class="desk-empty">' + (query ? "검색어와 일치하는 업체가 없습니다." : filterName === "draft" ? "수정 중인 업체가 없습니다." : filterName === "all" ? "선택일에 예약 상태가 확인된 자리가 없습니다. 원장 전체에서 등록 업체를 볼 수 있습니다." : "해당하는 업체가 없습니다.") + "</td></tr>";
  }
  function drawRows() {
    if (!data || view !== "desk") return;
    const groups = figures().groups, visible = groups.filter(matches);
    showFilters(groups, visible); reconcile(visible); showSelection(visible); showBar(); icons();
  }
  function draftChanged(entry, raw) {
    const before = [drafts.has(entry.key), drafts.problem(entry)].join("/");
    drafts.set(entry, raw);
    if (message) setMessage("");
    showBar();
    if (!query && before === [drafts.has(entry.key), drafts.problem(entry)].join("/")) return;
    if (!renderFrame) renderFrame = requestAnimationFrame(() => { renderFrame = 0; drawRows(); });
  }
  function render() {
    if (!data || view !== "desk") return;
    ensureStore();
    loadHistory();
    const result = figures();
    showKpis(result.totals); drawRows();
    showLastDate();
    resumeSave();
    showTrend();
  }
  const trendLabels = [["가동률 (예약률)","occupancyRate","occupancyCompanies"],["예상 매출","revenue","revenueCompanies"]];
  function spark(points, field, label) {
    const values = points.map(row => row.totals[field]);
    const known = values.filter(Number.isFinite);
    if (!known.length) return '<span class="desk-chart-empty">기간 내 확인된 자료 없음</span>';
    const top = field === "revenue" ? Math.max(1, ...known) : 1;
    let previous = null, drawing = "";
    for (const [i,v] of values.entries()) {
      if (!Number.isFinite(v)) {previous = null; continue;}
      const x = 6 + i * 268 / Math.max(1, values.length - 1), y = 46 - v * 39 / top;
      if (previous) drawing += `<line x1="${previous.x}" y1="${previous.y}" x2="${x}" y2="${y}" stroke="currentColor" stroke-width="2" />`;
      drawing += `<circle cx="${x}" cy="${y}" r="2.7" fill="currentColor"><title>${points[i].date} · ${field === "revenue" ? won(v) : rate(v)}</title></circle>`;
      previous = {x,y};
    }
    return `<svg class="desk-spark" viewBox="0 0 280 53" role="img" aria-label="${label} 추이 · ${known.length}일 확인"><path d="M6 46H274" stroke="#cfdbd6" />${drawing}</svg>`;
  }
  let trendSignature = "";
  function showTrend() {
    if (!$("#deskTrend").open) return;
    const slot = $("#deskTrendContent");
    const key = stamp() + "/" + businessMode + "/" + (historyResponse ? "ready" : historyError || "waiting");
    if (trendSignature === key) return;
    trendSignature = key;
    if (!historyResponse || historyKey !== stamp()) {
      slot.innerHTML = historyError ? `<p>${esc(historyError)} <button data-desk-history-retry>이력 다시 조회</button></p>` : '<p role="status">14일 수집 이력을 불러오는 중입니다.</p>';
      return;
    }
    const midnight = historyStamp(day());
    if (midnight == null) return;
    const points = Array.from({length:14}, (_,i) => {
      const date = new Date(midnight - (13-i)*86400000).toISOString().slice(0,10);
      return {date, totals:deskMetrics(data.entries, date, {historyByKey:historyResponse.historyByKey, currentDay:data.today,mode:businessMode,parserVersion:data.parser_version}).totals};
    });
    const charts = trendLabels.map(([label, field]) => `<div><strong>${label}</strong>${spark(points,field,label)}<small>${points[0].date.slice(5)} — ${day().slice(5)}</small></div>`).join("");
    const table = points.slice().reverse().map(p => `<tr><th scope="row">${p.date}</th>${trendLabels.map(([,f,c]) => `<td>${f === "revenue" ? won(p.totals[f]) : rate(p.totals[f])} <small>(${p.totals[c]}곳)</small></td>`).join("")}</tr>`).join("");
    slot.innerHTML = `<div class="desk-charts">${charts}</div><details><summary>날짜별 수치와 집계 업체 수</summary><div class="desk-history-scroll"><table><thead><tr><th>체크인</th><th>가동률 (예약률)</th><th>예상 매출</th></tr></thead><tbody>${table}</tbody></table></div></details>`;
  }
  function showLastDate() {
    const dates = data.entries.filter(e => !e.archived).map(e => e.result?.date).filter(Boolean).sort();
    const latest = dates.at(-1), button = $("#deskLatest");
    if (!button) return;
    button.hidden = !latest || day() <= latest;
    if (!button.hidden) {
      button.textContent = "최근 수집일 보기 · " + latest.slice(5).replace("-", ".");
      button.onclick = () => { $("#checkin").value = latest; render(); };
    }
  }
  let resolving = false, nextCheck = 0;
  function resumeSave() {
    if (!drafts?.pending || isSaving || resolving || Date.now() < nextCheck) return;
    resolving = true; nextCheck = Date.now() + 10000;
    drafts.reconcile(data, api).then(reply => {
      if (!reply) return;
      generation++;
      setMessage("이전에 요청한 변경의 저장을 확인했습니다.");
      return refresh(true);
    }).catch(err => setMessage(err.message, true)).finally(() => {
      resolving = false; if (view === "desk") showBar();
    });
  }
  function showConflict(e) {
    const draft = drafts.get(e.key);
    const column = (name, raw) => `<section><h3>${name}</h3><p>기본 단가 ${esc(raw.price || "미입력")}원</p><ul>${String(raw.rooms || "").split("\n").map(n => `<li>${esc(n)} · ${esc(raw.unit_prices?.[n] || "기본 단가")}</li>`).join("")}</ul></section>`;
    openDialog("원장과 임시 수정 비교", '<div class="change-grid">' + column("현재 원장", BookingDeskDrafts.initial(e)) + column("내 입력",draft) + "</div>", [
      ["닫기", () => $("#dialog").close()], ["현재 원장 기준으로 내 입력 유지", () => {
        drafts.rebase(e); generation++; $("#dialog").close(); render();
      },true]
    ]);
  }
  function stageApproval(entry, approval) {
    drafts.stageApproval(entry, approval, data);
    generation++; setMessage("상품 포함·제외 결정을 일괄 저장 목록에 담았습니다."); render();
  }
  function dbKeys() { return data.entries.filter(e => !e.archived && !e.held && savedRecollectionDue(e,day())).map(e => e.key); }
  async function save() {
    if (!drafts?.size || selectionLocked()) return;
    isSaving = true; setMessage("입력한 변경을 한 번에 저장하고 있습니다."); drawRows();
    let written = false;
    try {
      const result = await drafts.submit(data, api);
      written = true;
      const current = await refresh(true);
      generation++;
      setMessage(result.saved_keys.length + (current ? "개 분류를 저장했습니다. 저장 항목을 재수집할 수 있습니다." : "개 분류를 저장했습니다. 최신 원장 연결을 기다리고 있습니다."));
    } catch (err) {
      setMessage((written ? "저장 후 결과 확인 중 오류 · " : "저장 확인 필요 · ") + err.message, true);
    } finally { isSaving = false; render(); }
  }
  async function collectSaved() {
    const keys = dbKeys();
    if (!keys.length || selectionLocked()) return;
    if (keys.some(k => drafts.has(k))) {setMessage("재수집할 항목에 저장 전 수정이 남아 있습니다.", true); return;}
    collecting = true; drawRows();
    try {await recollectReviews(keys,"saved"); setMessage(`저장한 ${keys.length}개 분류의 재수집을 요청했습니다.`);}
    catch(err) {setMessage(err.message,true);}
    finally {collecting = false; render();}
  }
  function archived() {
    const entries = data.entries.filter(e => e.archived);
    openDialog("보관 항목", entries.length ? entries.map(e => `<p class="desk-archived-line"><strong>${esc(companyName([e]))}</strong><button data-desk-restore="${esc(e.key)}">복원</button></p>`).join("") : empty("보관한 항목이 없습니다."), [["닫기", () => $("#dialog").close()]]);
    for (const b of $$("#dialog [data-desk-restore]")) b.onclick = () => confirmListRemoval([b.dataset.deskRestore], false);
  }
  function handleClick(event) {
    const b = event.target.closest("button");
    if (!b) return;
    const a = b.dataset;
    if (a.deskCompany !== undefined) {
      if (opened.has(a.deskCompany)) opened.delete(a.deskCompany);
      else {
        opened.add(a.deskCompany);
        if (query) {
          const group = figures().groups.find(g => g.id === a.deskCompany);
          const matched = group?.entries.find(e => e.rooms.some(room => room.toLocaleLowerCase().includes(query)));
          if (matched) openedCategory.set(a.deskCompany,matched.key);
        }
      }
      drawRows();
      if (query && opened.has(a.deskCompany)) {
        const ledger = document.getElementById("desk-detail-" + a.deskCompany)?.querySelector(".desk-registered-editor");
        if (ledger) ledger.open = true;
      }
      const focus = [...$("#deskRows").querySelectorAll("[data-desk-company]")].find(el => el.dataset.deskCompany === a.deskCompany);
      focus?.focus({preventScroll:true});
    } else if (a.deskCatalog) {
      const entry = entryByKey(a.deskCatalog);
      if (!entry) return;
      const id = String(entry.company_id || entry.key);
      opened.add(id); openedCategory.set(id, entry.key); generation++; drawRows();
      const ledger = document.getElementById("desk-detail-" + id)?.querySelector(".desk-registered-editor");
      if (ledger) {
        ledger.open = true;
        ledger.querySelector("summary")?.focus({preventScroll:true});
        ledger.scrollIntoView({block:"nearest"});
      }
    } else if (a.deskCategory) {
      const entry = entryByKey(a.deskCategory);
      openedCategory.set(String(entry.company_id || entry.key), entry.key); generation++; drawRows();
      [...$("#deskRows").querySelectorAll("[data-desk-category]")].find(el => el.dataset.deskCategory === entry.key)?.focus({preventScroll:true});
    } else if (a.deskGraph) {
      const group = figures().groups.find(g => g.id === a.deskGraph);
      return openTrend(group.entries[0].key, group.entries);
    } else if (a.deskCompare) showConflict(entryByKey(a.deskCompare));
    else if (a.deskReset) {
      const key = a.deskReset;
      const grouped = !!drafts.approvalFor(key);
      const label = grouped ? "업체의 상품 배정 취소" : "이 분류의 임시 수정 취소";
      openDialog(label, grouped ? "<p>상품 포함·제외와 분류 배정을 취소합니다. 별도로 입력한 다른 분류의 수정은 유지됩니다.</p>" : `<p>${esc(entryByKey(key).sheet_title)}의 입력을 원장 값으로 되돌립니다.</p>`, [
        ["계속 편집", () => $("#dialog").close()], ["임시 수정 취소", () => {
          drafts.remove(key); generation++; $("#dialog").close(); render();
        },true]]);
    } else if (a.deskArchive) {
      if (selectionLocked()) return;
      if (drafts.has(a.deskArchive)) {setMessage("이 분류의 임시 수정을 먼저 저장하거나 취소해 주세요.", true);return;}
      confirmListRemoval([a.deskArchive], true);
    } else if (a.deskReload !== undefined) return refresh(true);
  }
  function bind() {
    BookingDeskEditor.bind($("#deskRows"), {getEntry:entryByKey, getDraft:key => drafts?.get(key), onDraft:draftChanged, day, onAdvanced:guarded(entry => openItemRules(entry.key))});
    $("#deskRows").addEventListener("click",guarded(handleClick));
    $("#deskRows").addEventListener("change", e => { if (e.target.matches("[data-desk-select-company]")) selectCompanies(e.target); });
    $("#deskSelectAll").onchange = e => selectCompanies(e.target);
    $("#deskSelection").onclick = guarded(e => {const b = e.target.closest("[data-desk-action]"); if (b && !b.disabled) return selectedAction(b.dataset.deskAction);});
    $("#deskSearch").oninput = e => {query = e.target.value.trim().toLocaleLowerCase(); drawRows();};
    $("#deskFilters").onclick = e => {const b=e.target.closest("[data-desk-filter]"); if (b) {filter(b.dataset.deskFilter);drawRows();}};
    $("#deskTrend").addEventListener("toggle", () => {if (data && $("#deskTrend").open) {loadHistory(); showTrend();}});
    $("#deskTrendContent").addEventListener("click", e => {if(e.target.closest("[data-desk-history-retry]")) {loadHistory(true);showTrend();}});
    $("#deskSave").onclick = guarded(save); $("#deskRecollect").onclick = guarded(collectSaved);
    const mode = $("#deskMode");
    if (mode) mode.onchange = () => {businessMode=mode.value;render();};
    if ($("#deskOrder")) $("#deskOrder").onclick = guarded(openOrderEditor);
    if ($("#deskArchived")) $("#deskArchived").onclick = guarded(archived);
  }
  function volatile() { return !!drafts?.size && !!drafts.storageWarning; }
  return {bind,render,stageApproval,filter,revealCompany,reportError,volatile,working,refreshActions:drawRows,approval:key => drafts?.approvalFor?.(key)};
})();
