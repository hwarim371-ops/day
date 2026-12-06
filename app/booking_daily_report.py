"""Latest check-in's public product observations, independent of accounting totals."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from openpyxl.comments import Comment

from booking_business import (confirmed_booking_subtotal, observed_day_sales, registered_section_size,
                              selected_sales_summary, uncounted_dated_offers, unique_dated_entries, valid_day)
from booking_selected_sales import valid_roster_source
from booking_detail import dated_item_url
from booking_pricing import PRICE_SOURCE_LABELS, ledger_rate
from company_report import _append, _sheet
from room_classifier import grouped_room_inventory, normalize
from room_stays import unit_title


@dataclass
class Product:
    company: str
    branch: str
    section: str
    name: str
    checked: str = ""
    identifier: str = ""
    url: str = ""
    status: str = ""
    confirmed: bool | None = None
    price: int | None = None
    origin: str = ""
    unit_rate: int | None = None
    unit_basis: str = ""
    estimate: int | None = None
    reason: str = ""
    excluded: bool = False


def report_day(state, entries, histories):
    # A partial recollection can intentionally target an earlier check-in date.
    for job in [state.get("job") or {}, *(state.get("jobs") or [])]:
        day = valid_day(job.get("date"))
        if job.get("kind") == "collect" and day and day < date.max:
            return day
    days = (valid_day((entry.get("result") or {}).get("date")) for entry in entries)
    latest = max((day for day in days if day and day < date.max), default=None)
    if latest is None:
        history_days = (valid_day(row.get("date")) for entry in entries for row in histories.get(entry["key"], []))
        latest = max((day for day in history_days if day and day < date.max), default=None)
    return latest


def observed_product(entry, name, result, checks, day, parser_version, has_history):
    product = Product(str(entry.get("company_id") or ""), entry.get("major") or "",
                      entry["sheet_title"], name)
    if not day or valid_day(result.get("date")) != day:
        product.reason = "날짜별 요약만 저장 · 객실별 원본 미확인" if has_history else "해당 체크인 날짜 수집 기록 없음"
        return product
    older_parser = parser_version and result.get("parser_version") and parser_version != result["parser_version"]
    if (older_parser or result.get("parser_stale_only") or result.get("superseded") or (result.get("stale") or entry.get("changed")
            or entry.get("review_recollection_pending")) and not entry.get("review_recollection_attempted")):
        product.reason = "변경 후 유효한 수집 결과 대기"
        return product
    product.checked = result.get("checked_at") or ""
    if name in (result.get("group_offer_reviews") or {}) or grouped_room_inventory(name):
        product.reason = "묶음 판매 대상 개별 배정 미확인"
        return product
    omitted = set(result.get("duplicate_rate_plans") or {}) | set(result.get("excluded_group_offers") or {})
    if name in omitted:
        product.excluded, product.reason = True, "별도 요금제·묶음 상품 제외"
        return product
    if len(checks) != 1:
        product.reason = "객실별 원본 기록 중복" if checks else "객실별 원본 기록 없음"
        return product
    check = checks[0]
    identity = check.get("identity_item_key")
    if "identity_item_key" not in check and check.get("matched") is True:
        identity = ((result.get("diagnosis") or {}).get("bindings") or {}).get(normalize(name))
    url = check.get("source_url")
    if not dated_item_url(url, identity, day):
        product.reason = "상품 ID·숙박 날짜 원본 미확인"
        return product
    product.identifier, product.url = identity, url
    if not product.checked:
        product.reason = "원본 조회 시각 미확인"
        return product
    if check.get("detail_availability") == "conflict":
        product.reason = "목록·상세 예약상태 충돌"
        return product
    price = check.get("observed_price_amount")
    if "observed_price_amount" not in check and check.get("price_source") == "selected_date":
        price = check.get("price_amount")
    if type(price) is int and price > 0:
        product.price = price
        product.origin = {"detail": "상세", "listing": "목록"}.get(check.get("observed_price_origin"), "날짜 지정 원본")
    rate = ledger_rate(check)
    if rate is not None:
        product.unit_rate = rate
        product.unit_basis = PRICE_SOURCE_LABELS[check["price_source"]]
    if check.get("matched") is True:
        status = check.get("availability_state")
        if "availability_state" not in check and result.get("occupancy_evidence") == "verified":
            if type(check.get("reserved")) is bool:
                status = "closed" if check["reserved"] else "available"
        if check.get("detail_availability") == "restricted":
            status = "unavailable"
        if status in {"available", "closed", "unavailable"}:
            product.status = status
        if status == "closed" and type(check.get("sale_confirmed")) is bool:
            product.confirmed = check["sale_confirmed"]
    if not product.status:
        product.reason = check.get("issue") or "판매 상태 미확인"
    elif product.status == "unavailable":
        product.reason = "판매 제한 · 마감 표시 비율 제외"
    elif result.get("occupancy_scope") == "room_type":
        product.reason = "객실형 판매상품 · 실물 객실 수 미확인"
    if (not product.reason and not entry.get("held") and not entry.get("changed")
            and not entry.get("review_recollection_pending") and not (entry.get("proposal") or {}).get("changed")
            and (result.get("counting_eligible") is True or result.get("reservation_fact"))):
        if product.status == "available":
            product.estimate = 0
        elif product.confirmed is True:
            product.estimate = product.unit_rate
    if product.price is None and product.status:
        product.reason = " · ".join(filter(None, [product.reason, check.get("issue") or "당일 표시가 미확인"]))
    return product


def add_confirmed_daily_report(wb, entries, day, protected=(), *, histories=None, today=None):
    """One row per verified physical site, with company rates using the same rows."""
    summary = _sheet(wb, "당일 업체 집계",
                     ["체크인", "업체 ID", "캠핑장", "등록 사이트", "예약 완료", "예약 가능", "예약률·가동률",
                      "단가 확인 예약 자리", "예상매출(원)", "일부 조회 미확인", "마감 표시 없음", "확인 예약분 소계(원)", "집계 범위"],
                     [16, 18, 54, 16, 15, 15, 23, 23, 26, 21, 20, 24, 36], protected)
    detail = _sheet(wb, "당일 객실 근거",
                    ["체크인", "업체 ID", "캠핑장", "분류", "확인한 사이트·객실", "예약 상태", "적용 단가(원)",
                     "단가 근거", "예약 예상매출(원)", "확인 시각", "해당 날짜 예약 원본", "원장 등록"],
                    [16, 18, 32, 30, 52, 16, 21, 26, 24, 25, 27, 16], protected)
    summary["G1"].comment = Comment("예약 완료 확인 수 ÷ 해당 날짜의 등록 사이트 수. 일부 조회는 확인된 예약만 포함합니다.", "Camping Insights")
    summary["I1"].comment = Comment("등록 사이트의 예약 상태와 예약 완료 자리의 원장 단가를 모두 확인한 경우의 예상매출입니다.", "Camping Insights")
    summary["L1"].comment = Comment("확인된 예약의 원장 단가 합계입니다. 확인된 예약 중 단가가 하나라도 누락되면 공란입니다.", "Camping Insights")
    groups = defaultdict(list)
    totals = {}
    labels = defaultdict(list)
    uncollected = Counter()
    missing_denominators = set()
    for entry in unique_dated_entries(entries):
        if entry.get("held") or entry.get("archived"):
            continue
        company = str(entry.get("company_id") or entry["key"])
        fact = observed_day_sales(entry, day)
        result = entry.get("result") or {}
        detail_extras = uncounted_dated_offers(entry, day)
        if fact:
            for room in (result.get("selected_day_sales") or {}).get("unknown_rooms") or []:
                detail_extras.setdefault(room, {"reason": "당일 상태 미확인", "label": "등록"})
        for room, product in detail_extras.items():
            url = product.get("source_url")
            _append(detail, [day, company, entry.get("major") or entry["sheet_title"], entry["sheet_title"], room,
                             product["reason"], product.get("price_amount"), PRICE_SOURCE_LABELS.get(product.get("price_source")),
                             None, result["checked_at"], "원본 열기" if url else None, product["label"]], (), (7, 9))
            if url:
                cell = detail.cell(detail.max_row, 11)
                cell.hyperlink, cell.style = url, "Hyperlink"
        original_eligible = fact is not None
        if not fact and today and today != day and result.get("date") != day:
            stored = next((row for row in reversed((histories or {}).get(entry["key"], [])) if row.get("date") == day), {})
            candidate = stored.get("selected_day_sales") or {}
            if candidate and (not candidate.get("listing_source") or valid_roster_source(candidate["listing_source"], day, company)):
                fact = selected_sales_summary(candidate, day)
            if not fact and stored.get("occupancy_evidence") != "closed":
                missing_denominators.add(company)
        if fact:
            label = " / ".join(dict.fromkeys([entry.get("major") or entry["sheet_title"], entry["sheet_title"]]))
            if label not in labels[company]:
                labels[company].append(label)
            if original_eligible:
                groups[company].extend((entry, room) for room in result["selected_day_sales"].get("rooms", []))
            totals.setdefault(company, []).append(fact)
        elif not today or today == day or result.get("date") == day:
            uncollected[company] += registered_section_size(entry, day)
    for company, facts in totals.items():
        included = groups[company]
        for entry, room in included:
            branch = entry.get("major") or entry["sheet_title"]
            booked = room["availability_state"] == "closed" and room["sale_confirmed"] is True
            price = ledger_rate(room)
            _append(detail, [day, company, branch, entry["sheet_title"], room["room"],
                             "예약 완료" if booked else "예약 가능 · 마감 표시 없음" if room.get("status_basis") == "no_closure" else "예약 가능", price,
                             PRICE_SOURCE_LABELS[room["price_source"]] if price is not None else None,
                             price if booked else 0, entry["result"]["checked_at"], "원본 열기",
                             "통대관 · 한 팀" if room.get("sale_unit") == "exclusive_group" else
                             "등록" if room["registered"] else "당일 발견"], (), (7, 9))
            link = detail.cell(detail.max_row, 11)
            link.hyperlink = room["source_url"]
            link.style = "Hyperlink"
        total = sum(f["registered"] for f in facts) + uncollected[company]
        sold = sum(f["reserved"] for f in facts)
        available = sum(f["available"] for f in facts)
        unknown = sum(f["unknown"] for f in facts) + uncollected[company]
        inferred = sum(f["inferred_available"] for f in facts)
        priced = sum(f["priced_reserved"] for f in facts)
        revenue = sum(f["revenue"] for f in facts) if not unknown and all(f["revenue"] is not None for f in facts) else None
        scope_unknown = any(f.get("physical_scope_unknown") for f in facts)
        missing_denominator = company in missing_denominators or scope_unknown
        coverage = ("통대관 포함 실물 분모 미확인" if scope_unknown else "당시 등록 분모 미확인" if missing_denominator
                    else "일부 조회" if unknown else "전체 조회")
        _append(summary, [day, company, " · ".join(labels[company]), None if missing_denominator else total, sold, available,
                          None if missing_denominator else sold / total, priced, None if missing_denominator else revenue,
                          None if missing_denominator else unknown, inferred, confirmed_booking_subtotal(facts, unknown or missing_denominator),
                          coverage], (7,), (9, 12))
    for ws in (summary, detail):
        ws.auto_filter.ref = ws.dimensions


def add_daily_report(wb, state, histories):
    entries = [entry for entry in state["entries"] if not entry.get("archived")]
    day = report_day(state, entries, histories)
    dates = [day.isoformat(), (day + timedelta(days=1)).isoformat()] if day else [None, None]
    protected = {e["sheet_title"] for e in state["entries"]}
    if any("selected_day_sales" in (entry.get("result") or {}) or observed_day_sales(entry, dates[0]) for entry in entries):
        add_confirmed_daily_report(wb, entries, dates[0], protected, histories=histories, today=state.get("today"))
        return
    summary = _sheet(wb, "당일 업체 집계",
                     ["체크인", "체크아웃", "업체 ID", "캠핑장·원장 분류", "총 등록명", "명시 제외", "예약가능 표시",
                      "예약마감 표시", "예약 완료 판정 수", "미확인·제한", "마감표시 비율",
                      "마감 표시가 확인 상품", "마감 상품 표시가 합계(원)", "관측 범위", "금액 확인 범위",
                      "실물 가동률", "결제 매출(원)", "예약 완료 예상매출(원)"],
                     [14, 14, 19, 30, 11, 12, 16, 16, 25, 16, 17, 21, 28, 18, 29, 15, 18, 24], protected)
    detail = _sheet(wb, "당일 객실 근거",
                    ["체크인", "체크아웃", "업체 ID", "캠핑장", "원장 분류", "등록 객실·사이트명",
                     "원본 조회 시각", "공개 판매 표시", "예약 완료 판정", "당일 표시가(원)",
                     "금액 근거", "상품 ID", "날짜 지정 원본 URL", "집계·점검 사유",
                     "객실별 적용단가(원)", "적용단가 근거", "예약 완료 예상매출(원)"],
                    [14, 14, 19, 28, 31, 46, 24, 19, 25, 18, 18, 47, 70, 55, 22, 39, 24], protected)
    summary["K1"].comment = Comment("마감 표시 ÷ (예약가능 표시 + 마감 표시). 공개 상태가 확인된 고유 상품만 포함합니다.", "Camping Insights")
    summary["M1"].comment = Comment("마감된 고유 상품에서 확인된 1박 표시가의 합계입니다. 가격 미확인 또는 관측 누락 시 금액 확인 범위를 확인하세요.", "Camping Insights")
    summary["P1"].comment = Comment("실물 재고, 실제 판매 수량 및 결제 원장 증거가 없어 실물 가동률과 결제 매출은 공란입니다.", "Camping Insights")
    summary["R1"].comment = Comment("전체 집계 대상의 예약 상태와 예약 완료 객실별 적용단가가 확인된 날의 예상 매출입니다.", "Camping Insights")
    groups = {}
    labels = defaultdict(list)
    identifiers = Counter()
    unit_names = Counter()
    for entry in entries:
        company = str(entry.get("company_id") or "")
        company_rows = groups.setdefault(company, [])
        label = " / ".join(dict.fromkeys(part for part in (entry.get("major"), entry["sheet_title"]) if part))
        if label not in labels[company]:
            labels[company].append(label)
        result = entry.get("result") or {}
        checks = defaultdict(list)
        for check in result.get("room_checks") or []:
            if isinstance(check, dict) and isinstance(check.get("room"), str):
                checks[check["room"]].append(check)
        has_history = bool(day and any(h.get("date") == dates[0] for h in histories.get(entry["key"], [])))
        for name in entry.get("rooms") or []:
            row = observed_product(entry, name, result, checks[name], day, state.get("parser_version"), has_history)
            company_rows.append(row)
            if not row.excluded:
                unit_names[company, normalize(unit_title(name))] += 1
                if row.identifier:
                    identifiers[row.identifier] += 1
    for company, rows in groups.items():
        for row in rows:
            if not row.excluded and (unit_names[company, normalize(unit_title(row.name))] > 1 or
                                      row.identifier and identifiers[row.identifier] > 1):
                row.excluded, row.reason = True, "동일 객실명·판매상품 중복 · 배정 확인"
            state_label = {"available": "예약가능", "closed": "예약마감", "unavailable": "판매 제한"}.get(row.status, "미확인")
            _append(detail, [*dates, company, row.branch, row.section, row.name, row.checked or None, state_label,
                             ("예약 완료" if row.confirmed else "미확인") if row.confirmed is not None else None,
                             row.price, row.origin or None, row.identifier or None, row.url or None, row.reason or None,
                             row.unit_rate, row.unit_basis or None, None if row.excluded else row.estimate], (), (10, 15, 17))
            if row.url:
                cell = detail.cell(detail.max_row, 13)
                cell.hyperlink = row.url
                cell.style = "Hyperlink"
        included = [row for row in rows if not row.excluded]
        available = sum(r.status == "available" for r in included)
        closed = [r for r in included if r.status == "closed"]
        known = available + len(closed)
        unknown = len(included) - known
        closed_prices = [r.price for r in closed if r.price is not None]
        confirmations = [r.confirmed for r in closed if r.confirmed is not None]
        coverage = "관측 없음" if not known else "일부 관측" if unknown else "대상 전체 관측"
        ambiguous = any(row.excluded and "배정 확인" in row.reason for row in rows)
        coverage += f" {known}/{len(included)}" + (" · 중복 보류" if ambiguous else "")
        measured_zero = bool(known and not closed and not unknown and not ambiguous)
        money = f"마감 {len(closed)}개 중 {len(closed_prices)}개 금액 확인" if closed else (
            "전체 관측 · 마감 상품 0개" if measured_zero else "마감 상품 미관측")
        subtotal = sum(closed_prices) if closed_prices or measured_zero else None
        estimate = (sum(row.estimate for row in included)
                    if included and not ambiguous and all(row.estimate is not None for row in included) else None)
        _append(summary, [*dates, company, " · ".join(labels[company]), len(rows), len(rows)-len(included),
                          available if known else None, len(closed) if known else None,
                          sum(confirmations) if (confirmations or measured_zero) and len(confirmations) == len(closed) else None,
                          unknown, len(closed)/known if known else None, len(closed_prices) if closed or measured_zero else None,
                          subtotal, coverage, money, None, None, estimate], (11,), (13, 17, 18))
    for ws in (summary, detail):
        ws.auto_filter.ref = ws.dimensions
