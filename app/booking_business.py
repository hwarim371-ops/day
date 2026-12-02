"""Owner-requested operating-day assumptions, separate from observed closures."""
from __future__ import annotations

import io
import math
from datetime import date, timedelta


POLICY = {"version": "weekday-off-v2", "window_days": 28, "min_weekdays": 10,
          "min_weekends": 4, "weekday_average_full_only": True,
          "weekend_days": ["Friday", "Saturday"]}


def valid_day(value):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def valid_counts(row):
    total, reserved = row.get("total"), row.get("reserved")
    return (not counting_blocked(row)
            and row.get("occupancy_evidence") in (None, "", "verified")
            and type(total) is int and total > 0 and type(reserved) is int
            and 0 <= reserved <= total)


def counting_blocked(row):
    """Explicit verification failures also exclude plausible-looking old counts."""
    return (row.get("counting_eligible") is False
            or row.get("pricing_verified") is False
            or row.get("review_recollection_pending") is True)


def entry_counting_blocked(entry):
    result = entry.get("result") or {}
    return (entry.get("review_recollection_pending") is True or entry.get("changed")
            or result.get("stale") or counting_blocked(result)
            or (entry.get("proposal") or {}).get("changed"))


def percent_number_format(value):
    if isinstance(value, (int, float)) and 0.9995 <= value < 1:
        return '"100% 미만"'
    return "0.0%"


def is_weekend(day):
    return day.weekday() in (4, 5)


def normalize_history(rows):
    days = {}
    for row in rows:
        day = valid_day(row.get("date"))
        if not day:
            continue
        evidence = row.get("occupancy_evidence")
        if valid_counts(row):
            days[day] = {**row, "date": day.isoformat()}
        elif evidence in ("closed", "unknown") or counting_blocked(row):
            # Keep the original records intact, but never let an earlier success
            # hide the latest failed check for the same check-in date.
            days[day] = {**row, "date": day.isoformat(), "reserved": None,
                         "total": None, "rate": None, "revenue": None}
    return [days[day] for day in sorted(days)]


def assess(history, current):
    day = valid_day(current.get("date"))
    evidence = current.get("occupancy_evidence")
    excluded = evidence in ("closed", "unknown") or counting_blocked(current)
    if not day or (not excluded and not valid_counts(current)):
        return None
    # Current observations replace the same day's last successful record. Future
    # observations must not affect an earlier check-in date's calculation.
    start = day - timedelta(days=POLICY["window_days"] - 1)
    sample = [h for h in normalize_history([*history, current])
              if valid_counts(h) and start <= valid_day(h["date"]) <= day]
    weekdays = [h for h in sample if not is_weekend(valid_day(h["date"]))]
    weekends = [h for h in sample if is_weekend(valid_day(h["date"]))]
    weekday_total = sum(h["total"] for h in weekdays)
    weekend_total = sum(h["total"] for h in weekends)
    weekday_reserved = sum(h["reserved"] for h in weekdays)
    weekend_reserved = sum(h["reserved"] for h in weekends)
    sufficient = (len(weekdays) >= POLICY["min_weekdays"]
                  and len(weekends) >= POLICY["min_weekends"])
    # Compare integer room-day totals, not rounded display percentages. A single
    # full weekday or an average merely higher than weekends is not enough.
    pattern = (sufficient and weekday_reserved == weekday_total
               and weekend_reserved < weekend_total)
    weekend = is_weekend(day)
    if current.get("review_recollection_pending") is True:
        reason = "recollection_pending"
    elif evidence == "closed":
        reason = "observed_closed"
    elif counting_blocked(current):
        reason = "verification_required"
    elif evidence == "unknown":
        reason = "observation_unknown"
    elif weekend:
        reason = "weekend"
    elif evidence == "verified" and current["reserved"] == current["total"]:
        reason = "unchanged"
    else:
        reason = "insufficient" if not sufficient else "weekday_average_full" if pattern else "unchanged"
    closed = reason == "weekday_average_full"
    revenue = current.get("revenue")
    if isinstance(revenue, bool) or not isinstance(revenue, (int, float)) or not math.isfinite(revenue) or revenue < 0:
        revenue = None
    return {"policy_version": POLICY["version"], "date": day.isoformat(), "reason": reason,
            "occupancy_evidence": evidence,
            "assumed_closed": closed, "day_type": "weekend" if weekend else "weekday",
            "sample_start": start.isoformat(), "sample_end": day.isoformat(),
            "weekday_days": len(weekdays), "weekend_days": len(weekends), "sufficient": sufficient,
            "weekday_rate": weekday_reserved / weekday_total if weekday_total else None,
            "weekend_rate": weekend_reserved / weekend_total if weekend_total else None,
            "reserved": None if excluded else 0 if closed else current["reserved"],
            "total": None if excluded else 0 if closed else current["total"],
            "rate": None if excluded or closed else current["reserved"] / current["total"],
            "revenue": None if excluded else 0 if closed else revenue}


def annotate_history(rows):
    normalized = normalize_history(rows)
    # At most one record per date survives normalization. Earlier records cannot
    # fall inside this row's calendar window, even with missing dates.
    lookback = POLICY["window_days"] - 1
    return [{**row, "business_adjustment": assess(normalized[max(0, index - lookback):index], row)}
            for index, row in enumerate(normalized)]


def reviewed_histories(histories, entries):
    """Expose latest review failures without overwriting historical source cells."""
    result = {key: annotate_history(rows) for key, rows in histories.items()}
    for entry in entries:
        current = entry.get("result") or {}
        if not valid_day(current.get("date")) or entry.get("archived"):
            continue
        pending = entry.get("review_recollection_pending") is True
        blocked = (entry_counting_blocked(entry)
                   or current.get("status") not in (None, "정상"))
        if not blocked and current.get("occupancy_evidence") not in ("closed", "unknown"):
            continue
        explicit_closure = (current.get("occupancy_evidence") == "closed" and not pending
                            and not current.get("stale") and not entry.get("changed")
                            and not (entry.get("proposal") or {}).get("changed"))
        marker = {**current, "occupancy_evidence": "closed" if explicit_closure else "unknown",
                  "counting_eligible": False, "review_recollection_pending": pending,
                  "reserved": None, "total": None, "rate": None, "revenue": None}
        result[entry["key"]] = annotate_history([*result.get(entry["key"], []), marker])
    return result


def reason_label(adjustment):
    if not adjustment:
        return "집계 제외"
    return {"weekend": "주말 · 원본 유지", "weekday_average_full": "평일 미영업 추정 · 평일 평균 100%",
            "observed_closed": "미영업 확인", "observation_unknown": "예약 상태 미확인",
            "recollection_pending": "DB 수정 저장 · 재집계 대기",
            "verification_required": "객실·금액 검증 필요 · 집계 제외",
            "insufficient": "비교 자료 부족 · 원본 유지", "unchanged": "보정 없음"}[adjustment["reason"]]


def workbook_bytes(path, state, histories):
    """Append derived columns to an export without rewriting stored observations."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from naver_room_booking_upgraded import STATUS_SHEET_NAME, overview_columns

    histories = reviewed_histories(histories, state["entries"])
    wb = load_workbook(path)
    headers = ["보정 가동률", "보정 예상매출", "영업 보정 사유", "평일 평균(28일)",
               "주말 평균(28일)", "평일 표본일", "주말 표본일", "보정 기준"]

    def report_columns(ws, minimum=1):
        existing = {str(cell.value).replace(" ", ""): cell.column for cell in ws[1] if cell.value}
        # Earlier exports used this three-column layout. Recognize it as a
        # group so unrelated columns called "사유" stay intact.
        previous = existing.get("보정가동률")
        if previous and (existing.get("보정매출"), existing.get("사유")) == (previous + 1, previous + 2):
            existing.setdefault("보정예상매출", previous + 1)
            existing.setdefault("영업보정사유", previous + 2)
        columns = []
        next_column = max(ws.max_column + 1, minimum)
        for title in headers:
            column = existing.get(title.replace(" ", ""))
            if column is None:
                column = next_column
                next_column += 1
            columns.append(column)
        return columns

    def write(ws, row, columns, adjustment):
        a = adjustment or {}
        values = [a.get("rate"), a.get("revenue"), reason_label(adjustment),
                  a.get("weekday_rate"), a.get("weekend_rate"),
                  a.get("weekday_days"), a.get("weekend_days"), POLICY["version"]]
        for offset, value in enumerate(values):
            cell = ws.cell(row, columns[offset], value)
            if value is None:
                cell.value = None
            if isinstance(value, str):
                cell.data_type = "s"
            cell.number_format = percent_number_format(value) if offset in (0, 3, 4) else "#,##0" if offset == 1 else "General"
    def heading(ws, columns):
        for offset, (column, title) in enumerate(zip(columns, headers)):
            cell = ws.cell(1, column, title)
            cell.font = Font(name="맑은 고딕", color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="2563A6")
            ws.column_dimensions[get_column_letter(column)].width = 38 if offset == 2 else 20
        ws.auto_filter.ref = ws.dimensions

    try:
        entries = {e["sheet_title"]: e for e in state["entries"]}
        if STATUS_SHEET_NAME in wb.sheetnames:
            ws = wb[STATUS_SHEET_NAME]
            columns = overview_columns(ws)
            if {"section", "date"} <= columns.keys():
                export_columns = report_columns(ws)
                for row in range(2, ws.max_row + 1):
                    entry = entries.get(str(ws.cell(row, columns["section"]).value))
                    a = entry.get("business_adjustment") if entry and not entry.get("archived") and not entry_counting_blocked(entry) else None
                    raw = ws.cell(row, columns["date"]).value
                    row_date = raw.date().isoformat() if hasattr(raw, "hour") else raw.isoformat() if isinstance(raw, date) else str(raw)
                    write(ws, row, export_columns, a if a and a["date"] == row_date else None)
                heading(ws, export_columns)
        for title, entry in entries.items():
            if title not in wb.sheetnames or title == STATUS_SHEET_NAME:
                continue
            ws = wb[title]
            export_columns = report_columns(ws, minimum=7)
            records = {h["date"]: h.get("business_adjustment") for h in histories.get(entry["key"], [])}
            current = entry.get("result") or {}
            if current.get("date") and entry_counting_blocked(entry):
                records[current["date"]] = assess([], {**current, "counting_eligible": False,
                    "review_recollection_pending": entry.get("review_recollection_pending") is True})
            for row in range(2, ws.max_row + 1):
                raw = ws.cell(row, 1).value
                row_date = raw.date().isoformat() if hasattr(raw, "hour") else raw.isoformat() if isinstance(raw, date) else str(raw)
                write(ws, row, export_columns, records.get(row_date))
            heading(ws, export_columns)
        from company_report import add_company_views
        add_company_views(wb, state, histories)
        output = io.BytesIO()
        wb.save(output)
        return output.getvalue()
    finally:
        wb.close()
