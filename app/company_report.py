"""Derived company views; category sheets remain the source of historical counts."""
from collections import defaultdict
from datetime import timedelta
import math
import re
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from booking_pricing import PRICE_SOURCE_LABELS, ledger_rate, pending_detail_reads
from booking_business import (confirmed_booking_subtotal, entry_counting_blocked, normalize_history, observed_day_sales, percent_number_format,
                              historical_zero_sales, uncounted_dated_offers, registered_section_size, reviewed_histories, selected_sales_summary, unique_dated_entries, valid_counts, valid_day)

MARK = "camping-insights:company-report:"


def generated(ws):
    comment = ws["A1"].comment
    return bool(comment and comment.author == "Camping Insights" and comment.text.startswith(MARK))


def _sheet(wb, name, columns, widths, protected):
    for ws in list(wb):
        if ws.title not in protected and generated(ws) and ws["A1"].comment.text == MARK + name:
            del wb[ws.title]
    ws = wb.create_sheet(name)
    ws.append(columns)
    ws["A1"].comment = Comment(MARK + name, "Camping Insights")
    for cell, width in zip(ws[1], widths):
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="205548")
        ws.column_dimensions[cell.column_letter].width = width
    ws.freeze_panes = "D2"
    return ws


def _append(ws, row, rates, amounts):
    ws.append(row)
    for col, value in enumerate(row, 1):
        cell = ws.cell(ws._current_row, col)
        if isinstance(value, str):
            cell.data_type = "s"
        if col in rates:
            cell.number_format = percent_number_format(value)
        elif col in amounts:
            cell.number_format = '#,##0'


def _sum(rows, key):
    values = [r[key] for r in rows if _amount(r.get(key))]
    return sum(values) if values else None


def _amount(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _summary(rows, adjusted):
    measured = [h for h in rows if valid_counts(h)]
    values = [(h.get("business_adjustment") or h) if adjusted else h for h in measured]
    sold, total = _sum(values, "reserved"), _sum(values, "total")
    return [sold, total, sold/total if total else None, _sum(values, "revenue"),
            sum(_amount(h.get("revenue")) for h in values)]


def _review_type(entry):
    known = entry.get("review_reason_type")
    if known in {"pricing", "availability", "inventory", "source"}:
        return known
    result = entry.get("result") or {}
    status = str(result.get("previous_status") or result.get("status", ""))
    if entry.get("room_inventory") or result.get("occupancy_scope") == "room_type" or "중복" in status:
        return "inventory"
    if (result.get("raw_observation") and not result.get("reservation_fact")) or "실제 매진 미확인" in status:
        return "availability"
    if any(text in status for text in ("객실 금액", "객실별 금액 검증", "원본에 금액 미표시", "금액 범위·단위 미확인")):
        return "pricing"
    return "inventory" if entry.get("review_kind") == "inventory" else "source"


def _review_source_url(entry, checkin):
    company = str(entry.get("company_id", ""))
    day = valid_day(checkin)
    if not re.fullmatch(r"[0-9]+", company) or day is None:
        return ""
    return (f"https://m.place.naver.com/accommodation/{company}/room?entry=pll&businessCategory=camping"
            f"&checkin={day:%Y%m%d}&checkout={day + timedelta(days=1):%Y%m%d}")


def _previous_booking_reference(entry, checkin):
    bindings = ((entry.get("result") or {}).get("diagnosis") or {}).get("bindings") or {}
    day = valid_day(checkin)
    if not isinstance(bindings, dict) or day is None:
        return ""
    for value in bindings.values():
        match = re.fullmatch(r"product:(/booking/[0-9]+/bizes/[0-9]+/items/[0-9]+)", str(value))
        if match:
            return ("https://m.booking.naver.com" + match.group(1)
                    + f"?startDate={day.isoformat()}&endDate={(day + timedelta(days=1)).isoformat()}")
    return ""


def _add_review_view(wb, state, protected):
    columns = ["업체번호", "캠핑장", "객실 분류", "조회일", "점검 유형", "등록 객실", "매칭 객실",
               "예약가능 관측", "마감 관측", "예약 완료 확인", "금액 확인 객실", "금액 미확인 객실명",
               "원본에서 미확인 객실명", "현재 상태", "점검 사유", "다음 조치", "예약 원본", "과거 예약상품 참고(현재 미검증)",
               "객실 목록 판정", "날짜·상품 ID 대조 수", "대조 대상 수", "별도 판매상품 제외 수",
               "과거 원본 포함 상품 ID 대조", "상품 ID 근거 확인 수", "ID만 저장된 수", "가장 최근 상품 근거 시각",
               "구역별 연결 구역 수", "구역 내 개별 상품 수", "구역별 상품 확인 시각"]
    ws = _sheet(wb, "점검 목록", columns, [17, 30, 32, 15, 20, 12, 12, 15, 14, 16, 16, 48, 48, 28, 48, 62, 16, 24, 24, 19, 14, 18, 30, 22, 20, 26, 20, 20, 26], protected)
    ws["I1"].comment = Comment("선택 날짜에 객실별 예약 상품에서 관측된 마감 수입니다.", "Camping Insights")
    ws["J1"].comment = Comment("선택 날짜·상품이 확인된 마감, 예약마감, 매진 및 판매 완료 표시를 예약 완료로 집계합니다. 휴장·판매 제한·원본 미확인은 제외합니다.", "Camping Insights")
    labels = {"pricing": "금액 확인", "availability": "마감 원인 확인", "inventory": "객실 구성 확인", "source": "예약 원본 확인"}
    actions = {
        "pricing": "금액 미확인 객실은 AI 정보 수집으로 기준 단가 확인 또는 직접 단가 입력 → 일괄 저장",
        "availability": "객실별 예약 상태와 휴장·판매중지 등 충돌 여부 확인 → 필요한 DB 수정·저장 → 일괄 재집계",
        "inventory": "실물 객실 수·판매상품 중복 확인 → 객실 목록 수정·저장 → 일괄 재집계",
        "source": "예약 원본 경로·누락 객실 확인 → DB 대조 및 필요한 수정·저장 → 일괄 재집계",
    }
    for entry in state["entries"]:
        if entry.get("archived"):
            continue
        r, proposal = entry.get("result") or {}, entry.get("proposal") or {}
        pending = entry.get("review_recollection_pending") is True
        if (r.get("occupancy_evidence") == "closed" and r.get("status") in {"휴장 확인", "미영업 확인"}
                and not pending and not entry.get("changed") and not proposal.get("changed")):
            continue
        if not (pending or entry.get("review_kind") in {"source", "inventory"} or entry.get("changed")
                or proposal.get("changed") or r.get("counting_eligible") is False
                or r.get("status") not in (None, "정상")):
            continue
        checks = [c for c in r.get("room_checks", []) if isinstance(c, dict)]
        matched_checks = [c for c in checks if c.get("matched") is True]
        def availability(check):
            if "availability_state" in check:
                return check["availability_state"]
            return "closed" if check.get("reserved") is True else "available" if check.get("reserved") is False else "unknown"
        known = [availability(c) for c in matched_checks if availability(c) in {"available", "closed"}]
        available = known.count("available") if known else None
        raw = r.get("raw_observation") or {}
        def bounded_count(value):
            return type(value) is int and 0 <= value <= len(entry.get("rooms", []))
        closed = raw.get("closed") if bounded_count(raw.get("closed")) else (known.count("closed") if known else None)
        confirmed = raw.get("confirmed_sold") if (bounded_count(raw.get("confirmed_sold"))
                    and closed is not None and raw["confirmed_sold"] <= closed) else (
            sum(c.get("sale_confirmed") is True and availability(c) == "closed" for c in matched_checks)
            if matched_checks and all(type(c.get("sale_confirmed")) is bool for c in matched_checks) else "미확인")
        identified = [c for c in checks if c.get("matched") is True or c.get("identity_item_key")]
        priced_rooms = sum(ledger_rate(c) is not None for c in identified)
        missing_price = [c["room"] for c in identified if c.get("room") and ledger_rate(c) is None]
        missing_rooms = [c["room"] for c in checks if c.get("room") and c.get("matched") is not True and not c.get("identity_item_key")]
        if not checks:
            missing_rooms = r.get("missing_rooms") or []
        kind = _review_type(entry)
        day = r.get("date") or (state.get("job") or {}).get("date") or state.get("today")
        url = _review_source_url(entry, day)
        previous_url = _previous_booking_reference(entry, day)
        waiting = pending and not entry.get("review_recollection_attempted")
        status = "DB 저장 완료 · 재집계 대기" if waiting else "저장 DB 유지 · 재점검 필요" if pending else "집계 제외 · 점검 필요"
        action = "수정 캠핑장 일괄 재집계" if waiting else actions[kind]
        if not waiting and kind == "availability" and pending_detail_reads(checks, sale=True):
            action = "선택 날짜 상품 상세에서 예약 상태 재확인"
        reason = (r.get("previous_status") if r.get("status") == "수정 저장 완료 · 재수집 대기" else r.get("status"))
        reason = reason or proposal.get("review_reason") or proposal.get("error") or "객실 DB 변경 확인 필요"
        match = entry.get("room_match") or {}
        catalog = entry.get("catalog_match") or {}
        group = entry.get("catalog_group_match") or {}
        catalog_label = {"matched": "등록 객실의 상품 ID 전부 확인", "partial": "일부 등록 객실만 연결",
                         "registered": "등록 ID 원본 재확인", "unverified": "상품 ID 미확인"}.get(catalog.get("status"))
        if not waiting and (catalog.get("status") == "matched" or match.get("status") == "matched"):
            if kind in {"availability", "source"}:
                action = "등록 객실명 유지 · 선택 날짜의 예약 상태 재확인"
        if not waiting and group.get("status") == "matched" and group.get("matched_groups") == len(entry["rooms"]):
            action = "등록 구역명 유지 · 구역에 연결된 개별 상품의 선택 날짜 예약 상태 재확인"
        match_label = {"matched": "객실 목록 일치", "partial": "일부 객실 일치", "quantity": "실물 수량 확인 필요",
                       "unverified": "객실 목록 미확인"}.get(match.get("status"), "판정 기록 없음")
        _append(ws, [str(entry.get("company_id", "")), entry.get("major") or entry["sheet_title"], entry["sheet_title"],
                     day, labels[kind], len(entry.get("rooms", [])), r.get("matched"), available, closed, confirmed,
                     priced_rooms if checks else None, "\n".join(missing_price), "\n".join(missing_rooms), status, reason, action, url, previous_url,
                     match_label, match.get("matched"), match.get("expected"), match.get("excluded_offers"),
                     catalog_label, catalog.get("matched"), catalog.get("registered_only"), catalog.get("source_checked_at"),
                     group.get("matched_groups"), group.get("matched_units"), group.get("source_checked_at")], (), ())
        for column in (12, 13, 14, 15, 16):
            ws.cell(ws._current_row, column).alignment = Alignment(vertical="top", wrap_text=True)
        for column, target in ((17, url), (18, previous_url)):
            if target:
                cell = ws.cell(ws._current_row, column)
                cell.value = "열기" if column == 17 else "과거 상품(미검증)"
                cell.hyperlink = target
                cell.style = "Hyperlink"
    ws.auto_filter.ref = ws.dimensions


def add_company_views(wb, state, histories):
    protected = {e["sheet_title"] for e in state["entries"]}
    groups = defaultdict(list)
    for e in unique_dated_entries(state["entries"]):
        if not e.get("archived"):
            groups[e.get("company_id") or e["key"]].append(e)
    confirmed_columns = (any("selected_day_sales" in (e.get("result") or {}) for entries in groups.values() for e in entries)
                         or any("selected_day_sales" in row or historical_zero_sales(row, row.get("date"))
                                for rows in histories.values() for row in rows))
    header = ["체크인", "업체번호", "업체 / 대표 분류", "구분", "객실 분류", "확인 분류", "등록 분류",
              "원본 마감", "원본 객실", "원본 가동률", "원본 예상매출", "원본 금액확인",
              "보정 마감", "영업 객실", "보정 가동률", "보정 예상매출", "보정 금액확인", "관측 범위",
              "예약 완료 확인 수", "등록 사이트 수", "예약률·가동률"]
    widths = [15,17,38,14,34,12,12,12,12,15,19,15,12,12,15,19,15,44,18,20,14]
    if confirmed_columns:
        header.extend(["전체 예상매출(원)", "단가 확인 예약 자리 수", "확인 예약분 소계(원)"])
        widths.extend([24, 25, 24])
    current = _sheet(wb, "업체별 현황", header, widths, protected)
    trend = _sheet(wb, "업체별 일별 추이", header, widths, protected)
    detail = _sheet(wb, "동별 단가", ["업체번호","업체 / 대표 분류","객실 분류","등록 객실·사이트","객실별 적용금액","최근 체크인","집계 상태","보정 예상매출",
                                   "예약 원본 표시","선택 날짜 원본 금액","적용 금액 근거","상품 상세 조회"],
                    [17,38,34,48,17,17,18,20,22,19,22,32], protected)
    detail_status = {"verified": "상품·날짜 확인", "unverified": "상품·날짜 확인 불가",
                     "unavailable": "조회 실패", "blocked": "접근 제한", "deferred": "조회 시간 한도"}
    if confirmed_columns:
        # Historical formulas and column positions are retained for existing workbook consumers.
        for ws in (current, trend):
            ws.column_dimensions.group("H", "Q", hidden=True)
    current.sheet_properties.outlinePr.summaryBelow = False
    day = (state.get("job") or {}).get("date") or state.get("today")
    for cid, entries in groups.items():
        first = entries[0]
        name = first.get("major") or first["sheet_title"]
        if not (len(entries)>1 and " " in name and all(e.get("major")==name for e in entries)):
            title = first["sheet_title"] if len(entries)==1 else first["sheet_title"].split("(")[0].split(" ")[0]
            if name != title:
                name += " / " + title
        def record(ws, d, label, title, rows, count, current_roster=None):
            measured = [r for r in rows if valid_counts(r)]
            closed = sum(r.get("occupancy_evidence") == "closed" and not r.get("review_recollection_pending") for r in rows)
            legacy = sum(not r.get("occupancy_evidence") for r in measured)
            unknown = count - len(measured) - closed
            unpriced = sum(not _amount(h.get("revenue")) for h in measured)
            coverage = [f"관측 {len(measured)}/{count}분류"]
            if closed:
                coverage.append(f"미영업 확인 {closed}")
            if unknown:
                coverage.append(f"미확인 {unknown}")
            if legacy:
                coverage.append(f"과거 근거 미기록 {legacy}")
            if unpriced:
                coverage.append(f"금액 미확인 {unpriced}")
            legacy_unpriced = any(not _amount(h.get("revenue")) and h.get("price_basis") != "ledger" for h in measured)
            incomplete_company = label == "업체 합계" and (len(measured) + closed < count or legacy_unpriced)
            if incomplete_company:
                coverage.append("업체 합계 제외")
            empty = [None, None, None, None, 0]
            raw = empty if incomplete_company else _summary(rows, False)
            adjusted = empty if incomplete_company else _summary(rows, True)
            if unpriced:
                raw[3] = adjusted[3] = None
            facts = [r["reservation_fact"] for r in rows if r.get("reservation_fact")
                     and r.get("occupancy_evidence") != "closed" and not r.get("review_recollection_pending")]
            chosen = [fact for row in rows if (fact := selected_sales_summary(row.get("selected_day_sales"), d) or historical_zero_sales(row, d))]
            confirmed = [None, None, None]
            amount, priced, subtotal = None, None, None
            can_project = len(chosen) + closed == count or current_roster is not None
            if chosen and can_project:
                sold = sum(f["reserved"] for f in chosen)
                measured_sites = sum(f["total"] for f in chosen)
                units = max(current_roster or 0, measured_sites)
                confirmed = [sold, units, sold / units]
                priced = sum(f["priced_reserved"] for f in chosen)
                if all(f["revenue"] is not None for f in chosen):
                    amount = sum(f["revenue"] for f in chosen)
                unseen = units - measured_sites + sum(f["unknown"] for f in chosen)
                subtotal = confirmed_booking_subtotal(chosen, unseen)
                scope_unknown = any(f.get("physical_scope_unknown") for f in chosen)
                if unseen or scope_unknown:
                    amount = None
                coverage = [f"등록 사이트 {units}개 · 확인 예약 {sold}개"]
                if unseen or len(chosen) + closed < count:
                    coverage.append(f"일부 조회 · 상태 미확인 {unseen}자리 · 수집 분류 {len(chosen)}/{count}")
                # Both business rates use the same registered-site denominator.
                if scope_unknown:
                    confirmed = [sold, None, None]
                    coverage = ["통대관 포함 실물 분모 미확인", f"확인 예약 {sold}개"]
                raw = adjusted = [*confirmed, amount, priced]
            elif chosen:
                subtotal = confirmed_booking_subtotal(chosen, True)
                raw = adjusted = empty
                coverage.append("미수집 분류의 당시 등록 사이트 수 미확인")
            elif facts and not any("selected_day_sales" in row for row in rows) and len(facts) + closed == count:
                sold, units = sum(f["reserved"] for f in facts), sum(f["total"] for f in facts)
                confirmed = [sold, units, sold / units]
            if confirmed_columns:
                confirmed.extend([amount, priced, subtotal])
            _append(ws, [d,str(cid),name,label,title,len(measured),count,*raw,*adjusted," · ".join(coverage),*confirmed],
                    (10,15,21),(11,16,22,24))
        days = defaultdict(list)
        sections = []
        for e in entries:
            r = e.get("result") or {}
            a = e.get("business_adjustment")
            pending = e.get("review_recollection_pending") is True
            blocked = entry_counting_blocked(e)
            explicit_closure = (r.get("occupancy_evidence") == "closed" and not pending
                                and not r.get("stale") and not e.get("changed")
                                and not (e.get("proposal") or {}).get("changed"))
            records = reviewed_histories({e["key"]: histories.get(e["key"], [])}, [e]).get(e["key"], [])
            for h in normalize_history(records):
                days[h["date"]].append(h)
            ok = bool(a and valid_counts(r) and r.get("status") == "정상" and not r.get("stale") and not e.get("changed")
                      and not blocked and a["date"] == r.get("date"))
            # Current revenue is the collector's verified sum, never a category's
            # representative maximum price multiplied by its reservation count.
            raw = dict(r, revenue=r.get("revenue"), business_adjustment=a) if ok else None
            observation = raw if ok else {"occupancy_evidence": "closed"} if explicit_closure else None
            if (observation is None and r.get("reservation_fact") and not pending and not e.get("changed")
                    and not r.get("superseded") and (not r.get("stale") or r.get("booking_labels_revalidated"))):
                observation = {"occupancy_evidence": "unknown", "reservation_fact": r["reservation_fact"]}
            selected_sales = observed_day_sales(e, day)
            if selected_sales or "selected_day_sales" in r:
                observation = {**(observation or {"occupancy_evidence": "unknown"}), "selected_day_sales": selected_sales}
            sections.append((e["sheet_title"], [observation] if observation and r.get("date") == day else []))
            booked = set(r.get("reserved_rooms") or [])
            physical_count = r["physical_room_count"] if r.get("physical_room_count") is not None else len(e["rooms"])
            identifiable = ok and (r["reserved"] in (0,physical_count) or
                                   (len(booked)==r["reserved"] and booked.issubset(e["rooms"])))
            checks = {c.get("room"): c for c in r.get("room_checks", []) if isinstance(c, dict)}
            dated_fact = (r.get("selected_day_sales") or {}) if selected_sales else {}
            dated_rooms = {row["room"]: row for row in dated_fact.get("rooms", [])}
            exclusive = {offer["room"]: offer for offer in r.get("exclusive_offers") or []
                         if selected_sales and offer.get("date") == day and offer.get("checked_at") == r.get("checked_at")}
            other_products = uncounted_dated_offers(e, day)
            components = {name for offer in exclusive.values() if offer.get("counted") and offer["room"] in dated_rooms
                          for name in offer.get("included_rooms") or []}
            for room in e["rooms"]:
                if room in dated_rooms:
                    site = dated_rooms[room]
                    rate = ledger_rate(site)
                    sold = site["sale_confirmed"]
                    observed = "예약마감 확인" if sold else "마감 표시 없음" if site.get("status_basis") == "no_closure" else "예약 가능 표시"
                    state_label = "예약 완료" if sold else "예약 가능"
                    if site.get("sale_unit") == "exclusive_group":
                        state_label += " · 통대관 한 팀"
                    _append(detail, [str(cid), name, e["sheet_title"], room, rate, day, state_label,
                                     rate if sold else 0, observed, None,
                                     PRICE_SOURCE_LABELS.get(site.get("price_source")) if rate else None, None], (), (5,8,10))
                    continue
                if room in components or room in other_products:
                    product = other_products.get(room) or {}
                    reason = "통대관에 포함 · 개별 집계 제외" if room in components else product["reason"]
                    _append(detail, [str(cid), name, e["sheet_title"], room, product.get("price_amount"), day, reason, None,
                                     None, None, PRICE_SOURCE_LABELS.get(product.get("price_source")), None], (), (5,8,10))
                    continue
                group_reason = ((r.get("excluded_group_offers") or {}).get(room)
                                or (r.get("group_offer_reviews") or {}).get(room))
                if group_reason:
                    _append(detail, [str(cid), name, e["sheet_title"], room, None, r.get("date"),
                                     group_reason, None, None, None, None, None], (), (5,8,10))
                    continue
                base_room = (r.get("duplicate_rate_plans") or {}).get(room)
                if base_room:
                    _append(detail, [str(cid), name, e["sheet_title"], room, None, r.get("date"),
                                     "연박 요금제 · 객실 수 제외", None, base_room, None, None, None], (), (5,8,10))
                    continue
                check = checks.get(room, {})
                price = ledger_rate(check)
                room_identifiable = (ok and check.get("matched") is True and type(check.get("reserved")) is bool
                                     if check else identifiable)
                sold = room_identifiable and (check["reserved"] if check else
                                               r["reserved"] == physical_count or room in booked)
                closed = ok and a.get("assumed_closed")
                if pending:
                    status = "재집계 확인 필요" if e.get("review_recollection_attempted") else "재집계 대기"
                elif explicit_closure or not room_identifiable:
                    status = "미영업 확인" if explicit_closure else "미확인"
                else:
                    status = "미영업 추정" if closed else "예약 마감" if sold else "마감 아님"
                display = {"available": "예약 가능 표시", "closed": "마감 표시",
                           "unavailable": "운영·예약 제한"}.get(check.get("availability_state"), "미확인")
                if check.get("detail_availability") == "conflict":
                    display = "목록·상세 상태 불일치"
                elif check.get("sale_confirmed") is True:
                    display = "예약 완료 · 마감" if check.get("sale_basis") == "booking_closed" else "예약 완료"
                proof = r.get("reservation_fact") or {}
                if (proof and not pending and not e.get("changed") and not r.get("superseded")
                        and (not r.get("stale") or r.get("booking_labels_revalidated"))
                        and check.get("matched") and check.get("detail_availability") not in {"restricted", "conflict"}):
                    if check.get("sale_confirmed") is True and check.get("availability_state") == "closed":
                        status, room_identifiable, sold, closed = "예약 완료", True, True, False
                    elif check.get("availability_state") == "available":
                        status, room_identifiable, sold, closed = "예약 가능", True, False, False
                source = PRICE_SOURCE_LABELS[check["price_source"]] if price is not None else None
                _append(detail, [str(cid), name, e["sheet_title"], room, price, r.get("date"), status,
                                 None if not room_identifiable else 0 if closed or not sold else price, display,
                                 check.get("observed_price_amount"), source, detail_status.get(check.get("detail_check"))], (), (5,8,10))
        eligible_entries = [e for e in entries if not e.get("held")]
        historical_gaps = (state.get("today") and state["today"] != day
                           and any((e.get("result") or {}).get("date") != day for e in eligible_entries))
        current_roster = None if historical_gaps else sum(registered_section_size(e, day) for e in eligible_entries)
        record(current, day, "업체 합계", None, [r for _, rows in sections for r in rows], len(eligible_entries), current_roster)
        start = current._current_row+1
        for title, rows in sections:
            record(current,day,"분류",title,rows,1)
        current.row_dimensions.group(start,current._current_row,hidden=True)
        for d, rows in sorted(days.items(), reverse=True):
            record(trend,d,"업체 합계",None,rows,len(entries))
    for ws in (current, trend, detail):
        ws.auto_filter.ref = ws.dimensions
    _add_review_view(wb, state, protected)
