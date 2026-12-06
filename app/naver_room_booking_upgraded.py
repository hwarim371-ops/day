from __future__ import annotations

import argparse
import json
import csv
import booking_file_lock
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qs, urlencode, urlsplit

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from booking_business import percent_number_format
from booking_detail import DetailReader
from booking_pricing import nightly_exact
from room_classifier import filtered_snapshot, grouped_room_inventory, item_key, non_booking_card, partition
from room_stays import BOOKING_CLOSED_LABELS, BOOKING_ITEM, BOOKING_LIST, CONFIRMED_SALE_LABELS, MAX_NIGHTS, apply_detail_availability, combine_stays, confirmed_sale, dated_item_url, required_stays, snapshot_occupancy_evidence, unit_title, verified_dates


APP_TITLE = "네이버 객실 예약현황 자동화 Upgrade"
DB_FILENAME = "객실_DB.xlsx"
RESULT_FILENAME = "예약현황_Result.xlsx"
DEFAULT_STATUS_WORDS = "예매완료,예약마감,예약완료,예약 완료,판매완료,매진"
DEFAULT_FOLDER = os.environ.get(
    "NAVER_BOOKING_FOLDER",
    r"C:\Users\wisec\OneDrive\Desktop\네이버객실예약현황프로그램",
)
BACKUP_FOLDERNAME = "백업"
PRICE_HEADER = "금액"
STATUS_SHEET_NAME = "현황"
RESULT_META_SHEETS = {STATUS_SHEET_NAME}
OCCUPANCY_EVIDENCE_HEADER = "관측근거"
OCCUPANCY_REASON_HEADER = "관측사유"
RAW_OCCUPANCY_HEADER = "마감 관측"
PRICE_BASIS_HEADER = "예상매출 단가 기준"
REGISTERED_SALES_HEADER = "등록 사이트 집계 근거"
_LEGACY_ESTIMATE = object()
PRODUCT_TYPE_OPTIONS = ["일반캠핑", "글램핑", "카라반", "펜션", "방갈로", "기타"]
SPECIAL_PRODUCT_TYPES = ["글램핑", "카라반", "펜션", "방갈로"]
LEGACY_ROOM_START_COL = 4
ROOM_START_COL = 5


@dataclass
class DbEntry:
    excel_row: int
    company_id: str
    major: str
    sheet_title: str
    price: str
    rooms: list[str]


@dataclass
class RoomMatch:
    room_name: str
    found: bool
    reserved: bool
    evidence: str
    confirmed_sale: bool = False


@dataclass
class EntryResult:
    entry: DbEntry
    reserved_count: int
    matched_count: int
    db_room_count: int
    saved_total: int
    missing_count: int
    status: str
    url: str
    reserved_rooms: list[str]
    missing_rooms: list[str]
    detected_rooms: list[str]
    db_updated: bool = False
    occupancy_evidence: str | None = None
    raw_observation: dict[str, int] | None = None
    occupancy_scope: str | None = None


def log_time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def normalize_name(value: object) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"\s+", "", text)
    text = text.replace("\u200b", "")
    return text.strip()


def normalize_words(words: str | Iterable[str]) -> list[str]:
    if isinstance(words, str):
        raw = [part.strip() for part in words.split(",")]
    else:
        raw = [str(part).strip() for part in words]
    result = []
    for word in raw:
        key = normalize_name(word)
        if key and key not in result:
            result.append(key)
    return result


def contains_room_key(text_key: str, room_key: str) -> bool:
    if not text_key or not room_key:
        return False

    start = text_key.find(room_key)
    while start != -1:
        end = start + len(room_key)
        before = text_key[start - 1] if start > 0 else ""
        after = text_key[end] if end < len(text_key) else ""

        # Avoid A1 matching A10, site1 matching site10, etc.
        if room_key[-1:].isdigit() and after.isdigit():
            start = text_key.find(room_key, start + 1)
            continue

        # Very short room names need ASCII/digit boundaries, but Korean status
        # text right after the room name is allowed: A1예약마감 is a valid card.
        if len(room_key) <= 3:
            if before.isascii() and before.isalnum():
                start = text_key.find(room_key, start + 1)
                continue
            if after.isascii() and after.isalnum():
                start = text_key.find(room_key, start + 1)
                continue

        return True

    return False


def parse_date(value: str | None) -> date:
    if not value:
        return date.today()
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("날짜는 2026-05-24 또는 20260524 형식으로 입력해 주세요.")


def same_day(cell_value: object, target: date) -> bool:
    if isinstance(cell_value, datetime):
        return cell_value.date() == target
    if isinstance(cell_value, date):
        return cell_value == target
    if isinstance(cell_value, str):
        text = cell_value.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
            try:
                return datetime.strptime(text, fmt).date() == target
            except ValueError:
                pass
    return False


def ensure_folder(folder: str | Path) -> Path:
    path = Path(folder).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"폴더가 존재하지 않습니다: {path}")
    if not path.is_dir():
        raise NotADirectoryError(f"폴더가 아닙니다: {path}")
    return path


def infer_product_type(*parts: object) -> str:
    text = normalize_name(" ".join("" if part is None else str(part) for part in parts)).lower()
    if "글램핑" in text:
        return "글램핑"
    if "카라반" in text or "캠핑카" in text or "트레일러" in text:
        return "카라반"
    if "펜션" in text or "스테이" in text or "풀빌라" in text or "독채" in text:
        return "펜션"
    if "방갈로" in text or "방가로" in text:
        return "방갈로"
    if "오토캠핑" in text or "캠핑" in text or "사이트" in text or "데크" in text or "파쇄석" in text:
        return "일반캠핑"
    return "기타"


def entry_product_type(entry: "DbEntry") -> str:
    title_type = infer_product_type(entry.sheet_title)
    if title_type in SPECIAL_PRODUCT_TYPES:
        return title_type
    major_type = infer_product_type(entry.major)
    if major_type in SPECIAL_PRODUCT_TYPES:
        return major_type
    room_type = infer_product_type(*entry.rooms[:6])
    if room_type in SPECIAL_PRODUCT_TYPES and title_type == "기타" and major_type == "기타":
        return room_type
    return "일반캠핑"


def room_product_type(room_name: object) -> str:
    text = normalize_name(room_name).lower()
    if "글램핑" in text or "glamping" in text:
        return "글램핑"
    if "카라반" in text or "캠핑카" in text or "트레일러" in text or "caravan" in text:
        return "카라반"
    if "펜션" in text or "스테이" in text or "풀빌라" in text or "독채" in text:
        return "펜션"
    if "방갈로" in text or "방가로" in text:
        return "방갈로"
    if "오토캠핑" in text or "캠핑" in text or "사이트" in text or "데크" in text or "파쇄석" in text:
        return "일반캠핑"
    return "기타"


def normalized_room_list(rooms: Iterable[object]) -> list[str]:
    return [normalize_name(room) for room in rooms if normalize_name(room)]


def same_room_list(left: Iterable[object], right: Iterable[object]) -> bool:
    return normalized_room_list(left) == normalized_room_list(right)


def same_room_set(left: Iterable[object], right: Iterable[object]) -> bool:
    left_keys = normalized_room_list(left)
    right_keys = normalized_room_list(right)
    return len(left_keys) == len(right_keys) and set(left_keys) == set(right_keys)


def result_has_full_detected_copy(result: "EntryResult") -> bool:
    return bool(result.detected_rooms) and same_room_set(result.entry.rooms, result.detected_rooms)


def split_rooms_by_product_type(entries: list["DbEntry"], detected_rooms: list[str]) -> tuple[dict[int, list[str]], str]:
    if len(entries) < 2:
        return {}, "같은 업체번호 DB 행이 2개 이상일 때만 자동분리할 수 있습니다."
    if not detected_rooms:
        return {}, "네이버에서 객실명을 찾지 못했습니다."

    type_counts = Counter(entry_product_type(entry) for entry in entries)
    duplicated_types = [product_type for product_type, count in type_counts.items() if count > 1]
    if duplicated_types:
        return {}, f"같은 분류 행이 여러 개 있습니다: {', '.join(duplicated_types)}"

    by_type = {entry_product_type(entry): entry for entry in entries}
    assignments: dict[int, list[str]] = {entry.excel_row: [] for entry in entries}
    fallback_type = "일반캠핑" if "일반캠핑" in by_type else ("기타" if "기타" in by_type else "")
    unassigned: list[str] = []

    for room in detected_rooms:
        detected_type = room_product_type(room)
        target_entry = by_type.get(detected_type)
        if target_entry:
            assignments[target_entry.excel_row].append(room)
        elif detected_type == "기타" and fallback_type:
            assignments[by_type[fallback_type].excel_row].append(room)
        else:
            unassigned.append(room)

    empty_special = [
        entry_product_type(entry)
        for entry in entries
        if entry_product_type(entry) in SPECIAL_PRODUCT_TYPES and not assignments.get(entry.excel_row)
    ]
    if empty_special:
        return {}, (
            "객실명만으로 "
            + ", ".join(empty_special)
            + " 객실을 구분하지 못했습니다. DB관리에서 객실명을 나눠 주세요."
        )
    if unassigned:
        return {}, f"분류를 판단하지 못한 객실 {len(unassigned)}개가 있습니다."

    updates = {
        entry.excel_row: assignments[entry.excel_row]
        for entry in entries
        if assignments[entry.excel_row] and not same_room_list(entry.rooms, assignments[entry.excel_row])
    }
    if not updates:
        return {}, "이미 분류별로 나뉘어 있습니다."

    return updates, f"{sum(len(rooms) for rooms in assignments.values())}개 객실을 자동분리했습니다."


def has_meta_column(ws) -> bool:
    header = normalize_name(ws.cell(row=1, column=LEGACY_ROOM_START_COL).value)
    return header in {normalize_name(PRICE_HEADER), normalize_name("상품유형")}


def db_room_start_col(ws) -> int:
    return ROOM_START_COL if has_meta_column(ws) else LEGACY_ROOM_START_COL


def normalize_price(value: object) -> str:
    if type(value) in (int, float) and 0 <= value < 1000 and int(value) == value:
        return f"{int(value)}원"
    if value is None:
        return ""
    text = str(value).strip()
    if text in PRODUCT_TYPE_OPTIONS:
        return ""
    return text


def parse_price_amount(value: object) -> float | None:
    text = normalize_price(value).replace(",", "").replace(" ", "")
    if re.fullmatch(r"\d+(?:\.\d+)?만(?:원)?", text):
        return float(re.sub(r"만원?$", "", text)) * 10000
    if re.fullmatch(r"\d+(?:\.0+)?원?", text):
        amount = float(text.rstrip("원"))
        return amount if amount >= 1000 or text.endswith("원") else None
    return None


def format_price_text(value: object) -> str:
    amount = parse_price_amount(value)
    if amount is None:
        return "" if value is None else str(value).strip()
    return f"{int(amount):,}"


def format_date_text(value: object) -> str:
    if isinstance(value, datetime):
        return value.date().strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if value in (None, ""):
        return ""
    return str(value)


def safe_int(value: object, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def calc_rate(reserved: int, total: int) -> float | None:
    if total <= 0:
        return None
    return reserved / total


def refresh_db_headers(ws) -> None:
    ws.cell(row=1, column=1).value = "업체 고유인덱스번호"
    ws.cell(row=1, column=2).value = "대분류"
    ws.cell(row=1, column=3).value = "중분류(시트명에 반영)"
    ws.cell(row=1, column=4).value = PRICE_HEADER
    for col in range(ROOM_START_COL, max(ws.max_column, ROOM_START_COL) + 1):
        ws.cell(row=1, column=col).value = f"세분류_{col - ROOM_START_COL + 1}"


def ensure_db_schema(db_path: Path) -> bool:
    if not db_path.exists():
        raise FileNotFoundError(f"{DB_FILENAME} 파일이 없습니다: {db_path}")

    wb = load_workbook(db_path)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    if has_meta_column(ws):
        if normalize_name(ws.cell(row=1, column=LEGACY_ROOM_START_COL).value) == normalize_name("상품유형"):
            backup_db_file(db_path)
            for row in range(2, ws.max_row + 1):
                if ws.cell(row=row, column=4).value in PRODUCT_TYPE_OPTIONS:
                    ws.cell(row=row, column=4).value = None
            refresh_db_headers(ws)
            wb.save(db_path)
        return False

    backup_db_file(db_path)
    ws.insert_cols(LEGACY_ROOM_START_COL)
    refresh_db_headers(ws)
    wb.save(db_path)
    return True


def load_db(db_path: Path, migrate: bool = True) -> list[DbEntry]:
    if not db_path.exists():
        raise FileNotFoundError(f"{DB_FILENAME} 파일이 없습니다: {db_path}")

    if migrate:
        ensure_db_schema(db_path)

    wb = load_workbook(db_path, read_only=True, data_only=True)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    entries: list[DbEntry] = []
    room_start_col = db_room_start_col(ws)

    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not any(value not in (None, "") for value in row):
            continue

        company_id = "" if row[0] is None else str(row[0]).strip()
        major = "" if row[1] is None else str(row[1]).strip()
        sheet_title = "" if row[2] is None else str(row[2]).strip()
        price = ""
        if room_start_col == ROOM_START_COL and len(row) >= 4:
            price = normalize_price(row[3])
        rooms = [
            str(value).strip()
            for value in row[room_start_col - 1 :]
            if value not in (None, "") and str(value).strip()
        ]

        if not company_id or not sheet_title:
            raise ValueError(f"DB {row_idx}행의 업체 고유번호 또는 중분류가 비어 있습니다.")

        entries.append(
            DbEntry(
                excel_row=row_idx,
                company_id=company_id,
                major=major,
                sheet_title=sheet_title,
                price=price,
                rooms=rooms,
            )
        )

    wb.close()
    if not entries:
        raise ValueError("DB에 수집할 업체가 없습니다.")

    return entries


def ensure_result_workbook(result_path: Path) -> None:
    if result_path.exists():
        return
    wb = Workbook()
    wb.save(result_path)


def assert_result_writable(result_path: Path) -> None:
    ensure_result_workbook(result_path)
    try:
        with open(result_path, "r+b"):
            pass
    except PermissionError as exc:
        raise PermissionError(f"{RESULT_FILENAME} 파일이 열려 있습니다. 엑셀을 닫고 다시 실행해 주세요.") from exc


def backup_result_file(result_path: Path) -> Path | None:
    if not result_path.exists():
        return None
    backup_dir = result_path.parent / BACKUP_FOLDERNAME
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"예약현황_Result_backup_{stamp}.xlsx"
    shutil.copy2(result_path, backup_path)
    return backup_path


def backup_db_file(db_path: Path) -> Path | None:
    if not db_path.exists():
        return None
    backup_dir = db_path.parent / BACKUP_FOLDERNAME
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"객실_DB_backup_{stamp}.xlsx"
    shutil.copy2(db_path, backup_path)
    return backup_path


def write_db_rooms(db_path: Path, updates: dict[int, list[str]]) -> int:
    if not updates:
        return 0

    ensure_db_schema(db_path)
    wb = load_workbook(db_path)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    start_col = db_room_start_col(ws)
    max_room_count = max((len(rooms) for rooms in updates.values()), default=0)
    max_col = max(ws.max_column, start_col + max_room_count + 5)

    for row_idx, rooms in updates.items():
        for col in range(start_col, max_col + 1):
            ws.cell(row=row_idx, column=col).value = None
        for offset, room in enumerate(rooms):
            ws.cell(row=row_idx, column=start_col + offset).value = room

    refresh_db_headers(ws)
    wb.save(db_path)
    return len(updates)


def style_header(ws) -> None:
    headers = ["일자", "예약객실 수", "총 객실수", "가동률", "금액", "추정매출"]
    fill = PatternFill(start_color="5A9BD5", end_color="5A9BD5", fill_type="solid")
    font = Font(bold=True, color="FFFFFF")
    align = Alignment(horizontal="center", vertical="center")
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col)
        cell.value = header
        cell.fill = fill
        cell.font = font
        cell.alignment = align
    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 15
    ws.column_dimensions["C"].width = 15
    ws.column_dimensions["D"].width = 12
    ws.column_dimensions["E"].width = 14
    ws.column_dimensions["F"].width = 16


def get_or_create_result_sheet(wb, title: str):
    if title in wb.sheetnames:
        ws = wb[title]
        if ws.max_row < 1 or ws["A1"].value != "일자":
            style_header(ws)
        return ws

    ws = wb.create_sheet(title=title)
    style_header(ws)
    if "Sheet" in wb.sheetnames and len(wb.sheetnames) > 1:
        blank = wb["Sheet"]
        if blank.max_row == 1 and blank.max_column == 1 and blank["A1"].value is None:
            wb.remove(blank)
    return ws


RESERVATION_COLUMNS = {"예약 완료 확인 수": "reserved", "예약 상태 확인 객실 수": "total", "예약 완료 객실 예상매출": "revenue"}


def occupancy_columns(ws) -> dict[str, int]:
    headers = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
    columns = {}
    for column, label in enumerate(headers, 1):
        if label in (OCCUPANCY_EVIDENCE_HEADER, OCCUPANCY_REASON_HEADER, RAW_OCCUPANCY_HEADER, PRICE_BASIS_HEADER, REGISTERED_SALES_HEADER) or label in RESERVATION_COLUMNS:
            columns.setdefault(label, column)
    return columns


def stored_room_counts(values) -> tuple[int, int] | None:
    counts = [re.fullmatch(r"(\d+)(?:\.0+)?", str(value).strip()) for value in values]
    if not all(counts):
        return None
    reserved, total = (int(match[1]) for match in counts)
    return (reserved, total) if total > 0 and reserved <= total else None


def occupancy_observation_reason(status: str) -> str:
    if status.startswith("오류:"):
        return "네이버 접근 제한" if "접근 제한" in status or "접근이 제한" in status else "예약 화면 조회 실패"
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", status)
    reason = " ".join(clean.split())[:120]
    return reason if reason and reason != "정상" else "예약 상태 미확인"


def format_raw_occupancy(value: dict | None) -> str | None:
    if not value:
        return None
    closed, total = value.get("closed"), value.get("total")
    if any(type(count) is not int for count in (closed, total)) or not 0 <= closed <= total or total <= 0:
        return None
    confirmed = value.get("confirmed_sold")
    suffix = f" · 매진 확인 {confirmed}" if type(confirmed) is int and 0 <= confirmed <= closed else ""
    return f"{closed}/{total}{suffix}"


def read_raw_occupancy(value: object) -> dict[str, int] | None:
    match = re.fullmatch(r"(\d+)/(\d+)(?: · 매진 확인 (\d+))?", str(value or ""))
    if not match:
        return None
    closed, total = int(match[1]), int(match[2])
    result = {"closed": closed, "total": total}
    if match[3] is not None:
        result["confirmed_sold"] = int(match[3])
    return result if format_raw_occupancy(result) == value else None


def write_result_row(wb, result: EntryResult, target_date: date, *, reservation_fact=None,
                     ledger_revenue=_LEGACY_ESTIMATE, registered_sales=None) -> bool:
    from booking_business import selected_sales_summary
    roster = selected_sales_summary(registered_sales, target_date.isoformat()) if registered_sales else None
    physical_scope_unknown = bool(roster and roster.get("physical_scope_unknown"))
    observed_closed = result.occupancy_evidence == "closed"
    observed_unknown = result.occupancy_evidence == "unknown" or physical_scope_unknown
    has_counts = not observed_closed and not observed_unknown
    if not roster and has_counts and (result.status != "정상" or result.missing_count or result.saved_total <= 0):
        return False
    ws = get_or_create_result_sheet(wb, result.entry.sheet_title)

    matches = [row for row in range(2, ws.max_row + 1)
               if same_day(ws.cell(row, 1).value, target_date)]
    columns = occupancy_columns(ws)
    evidence_column = columns.get(OCCUPANCY_EVIDENCE_HEADER)
    for row in matches:
        previous = ws.cell(row, evidence_column).value if evidence_column else None
        if roster and roster["count_basis"] == "registered_closure":
            continue
        if (observed_closed or observed_unknown) and previous == "verified":
            return False
        if observed_unknown and (previous == "closed" or (previous != "unknown"
                and stored_room_counts((ws.cell(row, 2).value, ws.cell(row, 3).value)))):
            return False
    write_row = matches[0] if matches else ws.max_row + 1
    for duplicate in reversed(matches[1:]):
        ws.delete_rows(duplicate)
    ws[f"A{write_row}"] = target_date
    ws[f"A{write_row}"].number_format = "yyyy-mm-dd"
    reserved = roster["reserved"] if roster else result.reserved_count if has_counts else None
    total = roster["total"] if roster else result.saved_total if has_counts else None
    if physical_scope_unknown:
        total = None
    ws[f"B{write_row}"] = reserved
    ws[f"C{write_row}"] = total
    rate = calc_rate(reserved, total) if total else None
    ws[f"D{write_row}"] = rate
    ws[f"D{write_row}"].number_format = percent_number_format(rate)
    if ledger_revenue is _LEGACY_ESTIMATE and (reservation_fact or {}).get("price_basis") == "ledger":
        same_count = (reservation_fact.get("reserved") == result.reserved_count
                      and reservation_fact.get("total") == result.saved_total)
        ledger_revenue = reservation_fact.get("revenue") if same_count else None
    if roster:
        ledger_revenue = roster["revenue"]
    from_ledger = ledger_revenue is not _LEGACY_ESTIMATE
    if from_ledger:
        # The official session priced individual booked sites. A section rate
        # cannot fill a missing site rate, even when every booking is known.
        ws[f"E{write_row}"] = None
        ws[f"F{write_row}"] = ledger_revenue if roster or has_counts else None
    else:
        price = parse_price_amount(result.entry.price)
        ws[f"E{write_row}"] = price if price is not None else result.entry.price
        ws[f"F{write_row}"] = result.reserved_count * price if has_counts and price is not None else None
    ws[f"E{write_row}"].number_format = "#,##0"
    ws[f"F{write_row}"].number_format = "#,##0"
    details = {
        OCCUPANCY_EVIDENCE_HEADER: "unknown" if physical_scope_unknown else result.occupancy_evidence,
        OCCUPANCY_REASON_HEADER: "통대관 포함 실물 분모 미확인" if physical_scope_unknown else occupancy_observation_reason(result.status) if observed_unknown else None,
        RAW_OCCUPANCY_HEADER: format_raw_occupancy(result.raw_observation) if observed_unknown else None,
        PRICE_BASIS_HEADER: "원장" if from_ledger else None,
        REGISTERED_SALES_HEADER: json.dumps(roster, ensure_ascii=False, separators=(",", ":")) if roster else None,
    }
    for name, value in details.items():
        column = columns.get(name)
        if not column:
            if value is None:
                continue
            column = ws.max_column + 1
            ws.cell(1, column, name)
        cell = ws.cell(write_row, column)
        cell.value = value
        if value is not None:
            cell.data_type = "s"
    if roster:
        ws.column_dimensions[ws.cell(1, occupancy_columns(ws)[REGISTERED_SALES_HEADER]).column_letter].hidden = True
    for header, field in RESERVATION_COLUMNS.items():
        column = columns.get(header)
        if not column and reservation_fact is None:
            continue
        if not column:
            column = ws.max_column + 1
            ws.cell(1, column, header)
        ws.cell(write_row, column).value = reservation_fact.get(field) if reservation_fact else None
    return True


def read_result_history_from_ws(ws) -> list[dict[str, object]]:
    days = {}
    columns = occupancy_columns(ws)
    for values in ws.iter_rows(min_row=2, max_col=max((6, *columns.values())), values_only=True):
        day = values[0]
        if day in (None, ""):
            continue
        date_text = format_date_text(day)
        evidence = values[columns[OCCUPANCY_EVIDENCE_HEADER] - 1] if OCCUPANCY_EVIDENCE_HEADER in columns else None
        ledger = PRICE_BASIS_HEADER in columns and values[columns[PRICE_BASIS_HEADER] - 1] == "원장"
        basis = {"price_basis": "ledger"} if ledger else {}
        fact = {}
        if REGISTERED_SALES_HEADER in columns:
            receipt = values[columns[REGISTERED_SALES_HEADER] - 1]
            if isinstance(receipt, str):
                from booking_business import selected_sales_summary
                try:
                    projected = selected_sales_summary(json.loads(receipt), date_text)
                except (ValueError, TypeError):
                    projected = None
                if projected:
                    basis["selected_day_sales"] = projected
        if evidence in {"verified", "unknown"} and all(header in columns for header in RESERVATION_COLUMNS):
            candidate = {field: values[columns[header] - 1] for header, field in RESERVATION_COLUMNS.items()}
            reserved, total, amount = (candidate[field] for field in ("reserved", "total", "revenue"))
            if (type(total) is int and type(reserved) is int and total > 0 and 0 <= reserved <= total
                    and (amount is None or type(amount) is int and amount >= 0)):
                fact = {"reservation_fact": {**candidate, **({"price_basis": "ledger"} if ledger else {})}}
        if evidence in {"closed", "unknown"}:
            if evidence == "closed" or date_text not in days:
                point = {
                    "date": day, "date_text": date_text, "reserved": None, "total": None, "rate": None,
                    "price": values[4], "revenue": None, "occupancy_evidence": evidence,
                }
                if evidence == "unknown" and OCCUPANCY_REASON_HEADER in columns:
                    reason = values[columns[OCCUPANCY_REASON_HEADER] - 1]
                    if isinstance(reason, str) and reason.strip():
                        point["observation_reason"] = occupancy_observation_reason(reason)
                if evidence == "unknown" and RAW_OCCUPANCY_HEADER in columns:
                    raw = read_raw_occupancy(values[columns[RAW_OCCUPANCY_HEADER] - 1])
                    if raw:
                        point["raw_observation"] = raw
                days[date_text] = {**point, **fact, **basis}
            continue
        # An unanswered count is unknown. Only completed whole-room counts
        # contribute to occupancy, revenue and operating-day assumptions.
        counts = stored_room_counts(values[1:3])
        if not counts:
            continue
        reserved, total = counts
        rate = calc_rate(reserved, total)
        price = values[4]
        revenue = None if values[5] == "" else values[5]
        if revenue is None and not evidence and not ledger:
            # Legacy rows lacked a per-room estimate. A dated observation's blank
            # amount must survive even if the category has a representative rate.
            amount = parse_price_amount(price)
            revenue = reserved * amount if amount is not None else None
        days[date_text] = {
            "date": day, "date_text": date_text, "reserved": reserved,
            "total": total, "rate": rate, "price": price, "revenue": revenue,
            **({"occupancy_evidence": "verified"} if evidence == "verified" else {}), **fact, **basis,
        }
    return [days[key] for key in sorted(days)]


def latest_history_item(wb, sheet_title: str) -> dict[str, object] | None:
    if sheet_title not in wb.sheetnames:
        return None
    history = read_result_history_from_ws(wb[sheet_title])
    return history[-1] if history else None


def overview_columns(ws):
    """Match both the desktop and collection workbook by their headings."""
    labels = {normalize_name(cell.value): cell.column for cell in ws[1] if cell.value}
    aliases = {
        "company": ("업체번호", "고유인덱스"), "section": ("중분류",),
        "date": ("체크인", "최근일자"), "status": ("수집상태", "상태"),
        "price": ("입력금액", "금액"), "revenue": ("추정매출",),
    }
    return {key: labels[name] for key, names in aliases.items() for name in names if name in labels}


def history_status(latest: dict | None) -> str:
    if not latest:
        return "수집전"
    return {"closed": "휴장 확인", "unknown": "예약 상태 미확인"}.get(latest.get("occupancy_evidence"), "정상")


def write_status_sheet(wb, entries: list[DbEntry]) -> None:
    if STATUS_SHEET_NAME in wb.sheetnames:
        ws = wb[STATUS_SHEET_NAME]
        ws.delete_rows(1, ws.max_row)
    else:
        ws = wb.create_sheet(STATUS_SHEET_NAME, 0)

    headers = [
        "상태",
        "DB행",
        "고유인덱스",
        "대분류",
        "중분류",
        "금액",
        "최근일자",
        "예약객실",
        "총객실",
        "가동률",
        "추정매출",
        "비고",
        "확인 예약분 소계(원)",
    ]
    fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
    font = Font(bold=True, color="FFFFFF")
    align = Alignment(horizontal="center", vertical="center")
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col)
        cell.value = header
        cell.fill = fill
        cell.font = font
        cell.alignment = align

    active_titles = {entry.sheet_title for entry in entries}
    row_idx = 2
    for entry in entries:
        latest = latest_history_item(wb, entry.sheet_title)
        evidence = latest.get("occupancy_evidence") if latest else None
        valid = latest is not None and evidence not in {"closed", "unknown"}
        status = history_status(latest)
        reserved = safe_int(latest["reserved"]) if valid else 0
        total = safe_int(latest["total"]) if valid else len(entry.rooms)
        rate = calc_rate(reserved, total) if valid else None
        price = latest.get("price") if latest and latest.get("price_basis") == "ledger" else entry.price
        numeric_price = parse_price_amount(price)
        revenue = latest.get("revenue") if valid else None
        roster = (latest or {}).get("selected_day_sales")
        if roster:
            valid = True
            reserved, total, revenue = roster["reserved"], roster["registered"], roster["revenue"]
            rate = calc_rate(reserved, total)
            status = "일부 조회" if roster["unknown"] else "등록 사이트 예약 확인"
            if roster.get("physical_scope_unknown"):
                total = rate = revenue = None
                status = "판매상품 예약 확인 · 실물 객실 수 미확인"
        values = [
            status,
            entry.excel_row,
            entry.company_id,
            entry.major,
            entry.sheet_title,
            numeric_price if numeric_price is not None else price,
            latest["date"] if latest else "",
            reserved if valid else "",
            total if roster or evidence not in {"closed", "unknown"} else "",
            rate,
            revenue,
            latest.get("observation_reason", "") if latest else "",
            roster.get("known_revenue") if roster else None,
        ]
        for col, value in enumerate(values, start=1):
            ws.cell(row=row_idx, column=col).value = value
        ws.cell(row=row_idx, column=7).number_format = "yyyy-mm-dd"
        ws.cell(row=row_idx, column=10).number_format = percent_number_format(rate)
        ws.cell(row=row_idx, column=6).number_format = "#,##0"
        ws.cell(row=row_idx, column=11).number_format = "#,##0"
        ws.cell(row=row_idx, column=13).number_format = "#,##0"
        row_idx += 1

    for sheet_name in wb.sheetnames:
        if sheet_name in RESULT_META_SHEETS or sheet_name in active_titles:
            continue
        ws_old = wb[sheet_name]
        from company_report import generated
        if generated(ws_old) or (ws_old.max_row <= 1 and ws_old.max_column <= 1 and ws_old["A1"].value is None):
            continue
        latest = latest_history_item(wb, sheet_name)
        has_counts = latest is not None and latest.get("occupancy_evidence") not in {"closed", "unknown"}
        reserved = safe_int(latest["reserved"]) if has_counts else 0
        total = safe_int(latest["total"]) if has_counts else 0
        rate = calc_rate(reserved, total)
        values = [
            "DB없음",
            "",
            "",
            "",
            sheet_name,
            "",
            latest["date"] if latest else "",
            reserved if has_counts else "",
            total if has_counts else "",
            rate,
            "",
            "객실_DB.xlsx에 없는 옛 결과 시트입니다.",
        ]
        for col, value in enumerate(values, start=1):
            ws.cell(row=row_idx, column=col).value = value
        ws.cell(row=row_idx, column=7).number_format = "yyyy-mm-dd"
        ws.cell(row=row_idx, column=10).number_format = percent_number_format(rate)
        row_idx += 1

    widths = [12, 8, 14, 18, 24, 12, 14, 10, 10, 10, 14, 34, 22]
    for col, width in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + col)].width = width
    ws.freeze_panes = "A2"


def read_status_rows(folder: Path) -> list[dict[str, object]]:
    db_path = folder / DB_FILENAME
    result_path = folder / RESULT_FILENAME
    entries = load_db(db_path)
    entry_by_title = {entry.sheet_title: entry for entry in entries}
    rows: list[dict[str, object]] = []
    if not result_path.exists():
        for entry in entries:
            rows.append({"state": "수집전", "entry": entry, "sheet": entry.sheet_title, "latest": None, "orphan": False})
        return rows

    wb = load_workbook(result_path, data_only=True)
    for entry in entries:
        latest = latest_history_item(wb, entry.sheet_title)
        rows.append(
            {
                "state": history_status(latest),
                "entry": entry,
                "sheet": entry.sheet_title,
                "latest": latest,
                "orphan": False,
            }
        )
    for sheet_name in wb.sheetnames:
        if sheet_name in RESULT_META_SHEETS or sheet_name in entry_by_title:
            continue
        ws = wb[sheet_name]
        from company_report import generated
        if generated(ws) or (ws.max_row <= 1 and ws.max_column <= 1 and ws["A1"].value is None):
            continue
        rows.append(
            {
                "state": "DB없음",
                "entry": None,
                "sheet": sheet_name,
                "latest": latest_history_item(wb, sheet_name),
                "orphan": True,
            }
        )
    return rows


def read_result_history(folder: Path, sheet_title: str) -> list[dict[str, object]]:
    result_path = folder / RESULT_FILENAME
    if not result_path.exists():
        return []
    wb = load_workbook(result_path, data_only=True)
    if sheet_title not in wb.sheetnames:
        return []
    return read_result_history_from_ws(wb[sheet_title])


def build_naver_room_url(company_id: str, checkin: date, nights: int = 1) -> str:
    if type(nights) is not int or not 1 <= nights <= MAX_NIGHTS:
        raise ValueError("숙박기간은 1~7박이어야 합니다.")
    checkout = checkin + timedelta(days=nights)
    return (
        f"https://m.place.naver.com/accommodation/{company_id}/room"
        f"?entry=pll&businessCategory=camping&level=top&guest=2"
        f"&checkin={checkin.strftime('%Y%m%d')}"
        f"&checkout={checkout.strftime('%Y%m%d')}"
    )


def parse_company_id(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError("네이버 링크 또는 업체 고유번호를 입력해 주세요.")

    patterns = [
        r"/accommodation/(\d+)",
        r"/place/(\d+)",
        r"/restaurant/(\d+)",
        r"/hospital/(\d+)",
        r"/hairshop/(\d+)",
        r"place/(\d+)",
        r"accommodation/(\d+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)

    digits = re.sub(r"\D", "", text)
    if digits:
        return digits

    raise ValueError("링크에서 업체 고유번호를 찾지 못했습니다.")


def add_or_update_db_entry(
    db_path: Path,
    company_id: str,
    major: str,
    sheet_title: str,
    rooms: list[str],
    price: str = "",
) -> tuple[str, int]:
    if not rooms:
        raise ValueError("네이버 화면에서 객실명을 찾지 못했습니다.")

    ensure_db_schema(db_path)
    wb = load_workbook(db_path)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    target_row = None
    price = normalize_price(price)

    for row in range(2, ws.max_row + 1):
        row_company_id = "" if ws.cell(row=row, column=1).value is None else str(ws.cell(row=row, column=1).value).strip()
        row_sheet_title = "" if ws.cell(row=row, column=3).value is None else str(ws.cell(row=row, column=3).value).strip()
        if row_company_id == company_id and row_sheet_title == sheet_title:
            target_row = row
            break

    action = "updated"
    if target_row is None:
        target_row = ws.max_row + 1
        action = "added"
        ws.cell(row=target_row, column=1).value = company_id
        ws.cell(row=target_row, column=2).value = major
        ws.cell(row=target_row, column=3).value = sheet_title
    else:
        if major:
            ws.cell(row=target_row, column=2).value = major
        ws.cell(row=target_row, column=3).value = sheet_title
    ws.cell(row=target_row, column=4).value = price

    start_col = db_room_start_col(ws)
    max_col = max(ws.max_column, start_col + len(rooms) + 5)
    for col in range(start_col, max_col + 1):
        ws.cell(row=target_row, column=col).value = None
    for offset, room in enumerate(rooms):
        ws.cell(row=target_row, column=start_col + offset).value = room

    refresh_db_headers(ws)
    wb.save(db_path)
    return action, target_row


def save_db_entry(
    db_path: Path,
    row_idx: int | None,
    company_id: str,
    major: str,
    sheet_title: str,
    price: str,
    rooms: list[str],
) -> int:
    company_id = company_id.strip()
    major = major.strip()
    sheet_title = sheet_title.strip()
    rooms = [room.strip() for room in rooms if room.strip()]
    if not company_id:
        raise ValueError("업체 고유인덱스번호를 입력해 주세요.")
    if not sheet_title:
        raise ValueError("중분류/시트명을 입력해 주세요.")
    if not rooms:
        raise ValueError("세분류 객실명을 1개 이상 입력해 주세요.")

    ensure_db_schema(db_path)
    wb = load_workbook(db_path)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    target_row = row_idx if row_idx and row_idx >= 2 else ws.max_row + 1
    if target_row > ws.max_row + 1:
        raise ValueError(f"DB {target_row}행을 찾지 못했습니다.")

    ws.cell(row=target_row, column=1).value = company_id
    ws.cell(row=target_row, column=2).value = major
    ws.cell(row=target_row, column=3).value = sheet_title
    ws.cell(row=target_row, column=4).value = normalize_price(price)

    start_col = db_room_start_col(ws)
    max_col = max(ws.max_column, start_col + len(rooms) + 5)
    for col in range(start_col, max_col + 1):
        ws.cell(row=target_row, column=col).value = None
    for offset, room in enumerate(rooms):
        ws.cell(row=target_row, column=start_col + offset).value = room

    refresh_db_headers(ws)
    wb.save(db_path)
    return target_row


def delete_db_entry(db_path: Path, row_idx: int) -> None:
    if row_idx < 2:
        raise ValueError("삭제할 DB 행을 선택해 주세요.")
    ensure_db_schema(db_path)
    wb = load_workbook(db_path)
    ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
    if row_idx > ws.max_row:
        raise ValueError(f"DB {row_idx}행을 찾지 못했습니다.")
    ws.delete_rows(row_idx, 1)
    refresh_db_headers(ws)
    wb.save(db_path)


def split_room_text(value: str) -> list[str]:
    rooms: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\n\r]+|\s*\|\s*", value or ""):
        room = part.strip()
        key = normalize_name(room)
        if room and key not in seen:
            seen.add(key)
            rooms.append(room)
    return rooms


EXTRACT_SCRIPT = r"""
({ statusKeys, statusOnly = false }) => {
  const normalize = (value) => (value || "").replace(/\s+/g, "").replace(/\u200b/g, "").trim();
  const isVisible = (el) => {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return false;
    if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || style.opacity === "0") return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 8 && rect.height >= 8;
  };
  const textOf = (el) => (typeof el.innerText === "string" ? el.innerText : el.textContent || "").trim();
  const regionCache = new WeakMap();
  const unrelated = el => {
    if (!el || el === document.body || el === document.documentElement) return false;
    if (regionCache.has(el)) return regionCache.get(el);
    let excluded = unrelated(el.parentElement) ||
      el.matches("aside,[role='complementary'],[class*='review' i],[id*='review' i],[class*='recommend' i],[id*='recommend' i],[class*='nearby' i]");
    if (!excluded && el.matches("section,article,[role='region'],div")) {
      const heading = el.querySelector(":scope > h2,:scope > h3,:scope > header h2,:scope > header h3");
      excluded = !!heading && /(?:함께본다른|주변추천|근처다른|이런(?:숙소|캠핑장)도|(?:주변|추천)(?:숙소|캠핑장))/.test(normalize(textOf(heading)));
    }
    regionCache.set(el, excluded);
    return excluded;
  };
  const roomStatusKeys = new Set([...statusKeys, '마감', '예약마감']);
  const hasStatus = (key) => statusKeys.some((status) => key.includes(status));
  const pickTitle = (el, fallbackText, productLinks) => {
    const productImage = productLinks.map(link => link.querySelector("img[alt]")).find(img => img?.alt.trim());
    if (productImage && !/^(?:(?:대표|객실|사이트|상품)\s*)?(?:이미지|사진)(?:\s*\d+)?$/i.test(productImage.alt.trim())) return productImage.alt.trim();
    const named = el.querySelector('span.fjSjb');
    if (named && textOf(named).trim()) return textOf(named).trim();
    if (merchantItems) {
      const heading = el.querySelector("[data-product-title],[class*='productname' i],[class*='item_title' i],h2,h3");
      if (heading && isVisible(heading) && textOf(heading)) return textOf(heading).split("\n")[0].trim();
      const lines = productLinks.map(textOf).concat(fallbackText).flatMap(t => t.split("\n")).map(t => t.trim());
      const name = lines.find(t => t && !roomStatusKeys.has(normalize(t)) &&
        !/^(?:예약가능|예약하기|판매중지|예약불가|휴무|휴장|네이버페이|Npay|별점|리뷰|기준\s*\d+인|\d[\d,.\s~～–원-]*원|\d\.\d+)$/.test(normalize(t)));
      if (name) return name;
    }
    const selectors = [
      "span.fjSjb",
      "strong",
      "b",
      "h2",
      "h3",
      "[class*='title']",
      "[class*='name']"
    ];
    for (const selector of selectors) {
      const items = Array.from(el.querySelectorAll(selector));
      for (const item of items) {
        if (!isVisible(item)) continue;
        const value = textOf(item).split("\n").map((line) => line.trim()).filter(Boolean)[0] || "";
        if (value && !/^[0-9,]+원$/.test(normalize(value)) && !roomStatusKeys.has(normalize(value))) return value.trim();
      }
    }

    for (const line of fallbackText.split("\n").map((line) => line.trim()).filter(Boolean)) {
      if (line && !/^[0-9,]+원$/.test(normalize(line)) && !roomStatusKeys.has(normalize(line))) return line;
    }
    return "";
  };
  const candidates = [];
  const roomCards = [];
  const seen = new Set();
  const seenRooms = new Set();
  const roomEvidence = (el, text) => {
    if (unrelated(el)) return false;
    const roomLink = el.querySelector("a[href*='/room/'], a[href*='/bizes/'][href*='/items/']");
    const capacity = /(?:기준|최대)\s*\d+\s*인|체크인|체크아웃|\d+\s*(?:㎡|m²)/.test(text);
    const roomTitle = el.querySelector("span.fjSjb");
    return !!roomLink || capacity || (!!roomTitle && hasStatus(normalize(text)));
  };

  const elements = new Set(document.querySelectorAll("li, article, [role='listitem']"));
  const merchantItems = /^\/booking\/\d+\/bizes\/\d+\/items\/?$/.test(location.pathname);
  const itemSelector = 'a[href*="/bizes/"][href*="/items/"]';
  if (merchantItems) {
    // Some mobile inventory cards use a block link or div instead of a list item.
    for (const a of document.querySelectorAll(itemSelector)) {
      if (a.closest("li,article,[role=listitem]") || !isVisible(a) || unrelated(a)) continue;
      let card = a;
      for (let p = a.parentElement; p && !p.matches("main,body,html,section,ul,ol,[role=list]"); p = p.parentElement) {
        if (unrelated(p) || textOf(p).length > 1800 ||
            Array.from(p.querySelectorAll(itemSelector)).some(link => new URL(link.href).pathname !== new URL(a.href).pathname)) break;
        card = p;
        if (p.matches("[data-item-id],[data-product-id],[class*='item_card' i],[class*='productcard' i]")) break;
      }
      elements.add(card);
    }
  }

  for (const el of elements) {
    if (!isVisible(el)) continue;
    const text = textOf(el);
    if (!text || text.length > 2500) continue;

    const rect = el.getBoundingClientRect();
    const key = `${Math.round(rect.x)}:${Math.round(rect.y)}:${normalize(text).slice(0, 140)}`;
    if (seen.has(key)) continue;
    seen.add(key);

    if (roomEvidence(el, text) || (merchantItems && el.matches(itemSelector))) {
      const nested = Array.from(el.querySelectorAll("li,article,[role='listitem']"));
      if (nested.some(child => child.querySelector("strong,b,h2,h3,span.fjSjb") && roomEvidence(child,textOf(child)))) continue;
      const links = el.matches(itemSelector) ? [el] : Array.from(el.querySelectorAll("a[href*='/bizes/'][href*='/items/'],a[href*='/room/']"));
      const bookingLinks = links.filter(link => {
        const url = new URL(link.href);
        return /^(?:(?:m\.)?booking|(?:m\.)?place)\.naver\.com$/.test(url.hostname)
          && /^\/booking\/\d+\/bizes\/\d+\/items\/\d+$/.test(url.pathname);
      });
      // A simultaneous Place introduction link does not make a real sale item ambiguous.
      const productLinks = bookingLinks.length ? bookingLinks : links;
      const productIds = [...new Set(productLinks.map(link => new URL(link.href).pathname).filter(Boolean))];
      if (productIds.length > 1) continue;
      const title = pickTitle(el, text, productLinks);
      const titleKey = normalize(title);
      const productKey = productIds[0] ? 'product:' + productIds[0] : 'name:' + titleKey.toLowerCase();
      const leaves = Array.from(el.querySelectorAll('*')).filter(n => !n.children.length && isVisible(n));
      const visibleLabels = leaves.map(textOf);
      const badgeNodes = leaves.filter(n => !unrelated(n) && !n.closest('[class*="coupon" i],[class*="countdown" i],[class*="promotion" i],[class*="policy" i],[class*="notice" i]'));
      const statuses = badgeNodes.map(textOf).filter(t => roomStatusKeys.has(normalize(t)));
      // A top-level text badge may precede the link. A coupon/notice's first line is not its room's status.
      const directLabels = Array.from(el.childNodes).filter(n => n.nodeType === Node.TEXT_NODE)
        .flatMap(n => n.textContent.split('\n')).map(t => t.trim());
      statuses.push(...directLabels.filter(t => roomStatusKeys.has(normalize(t))));
      const restriction = /^(?:휴장|휴무|미운영|운영중단|운영중지|판매중지|예약불가|예약접수종료|예약접수마감|판매종료)$/;
      const weatherStop = /^(?:오늘|당일)?(?:우천|폭우|호우|강풍|폭설|태풍|기상악화|악천후)(?:(?:으)?로(?:인한|인해)?|때문에)?(?:임시)?(?:휴장|휴무|미운영|운영중단|운영중지|예약중단)$/;
      const bookingDisabled = [el, ...el.querySelectorAll('button[disabled], [aria-disabled="true"], input[disabled]')].some(n =>
        (n.disabled === true || n.getAttribute('aria-disabled') === 'true') && isVisible(n) &&
        /^(?:예약하기|예약가능|즉시예약|지금예약|예약신청)$/.test(normalize(n.getAttribute('aria-label') || n.value || textOf(n))));
      const notOperating = bookingDisabled || directLabels.some(t => weatherStop.test(normalize(t)))
        || badgeNodes.some(n => weatherStop.test(normalize(textOf(n))))
        || directLabels.some(t => restriction.test(normalize(t))) || leaves.some(n => restriction.test(normalize(textOf(n)))
        || (n.parentElement !== el && restriction.test(normalize(textOf(n.parentElement)))));
      const bookingAction = /^(?:예약하기|예약가능|즉시예약|지금예약|예약신청)$/;
      const openAction = [el, ...el.querySelectorAll('button,a[href],[role="button"],input[type=submit]')].some(n =>
        isVisible(n) && !unrelated(n) && !n.closest('nav,[disabled],[aria-disabled="true"],[class*="coupon" i]') &&
        bookingAction.test(normalize(n.getAttribute('aria-label') || n.value || textOf(n))));
      const explicitlyOpen = openAction || directLabels.some(t => normalize(t) === "예약가능") || badgeNodes.some(n => normalize(textOf(n)) === "예약가능");
      const priceTexts = statusOnly ? [] : [...visibleLabels, ...text.split('\n').map(t => t.trim())];
      const hasPrice = priceTexts.some(t => /^[\d,]+\s*(?:원\s*)?(?:[~～–-]\s*[\d,]+\s*)?원(?:\s*(?:Npay|네이버페이)\s*\+?)?$/i.test(t));
      const prices = [...new Set(priceTexts.filter(t => /^[\d,]+\s*원$/.test(t))
        .map(t => Number(t.replace(/\D/g, ''))).filter(n => n > 0))];
      if (title && !seenRooms.has(productKey)) {
        seenRooms.add(productKey);
        roomCards.push({
          schemaVersion: 3,
          itemKey: productKey,
          itemUrl: productLinks[0] ? productLinks[0].href : '',
          unitEvidence: true,
          overnightEvidence: /최소\s*\d+\s*박|\d+\s*박|침실|침대|캠핑사이트|파쇄석|일반노지|글램핑|카라반|일반객실|독채|온돌룸/.test(text) ||
            (merchantItems && /^\/booking\/3\//.test(location.pathname) && /기준\s*\d+\s*인/.test(text) &&
             /사이트\s*\([^)]*\d+(?:\.\d+)?\s*m\s*[x×]\s*\d+(?:\.\d+)?\s*m/i.test(text)),
          ...(statusOnly ? {} : {priceAmount: prices.length === 1 ? prices[0] : null}),
          statusLabels: [...new Set(statuses)],
          availabilityState: notOperating ? "not_operating" : explicitlyOpen && statuses.length ? "unknown" : undefined,
          availabilityEvidence: !notOperating && !statuses.length && (explicitlyOpen || (merchantItems ? prices.length === 1 : hasPrice)),
          explicitBookingOpen: explicitlyOpen,
          bookingDisabled,
          title,
          titleKey,
          text,
          textKey: normalize(text),
          reserved: !notOperating && !explicitlyOpen && statuses.length > 0,
          x: Math.round(rect.x),
          y: Math.round(rect.y),
        });
      }
    }

    if (roomCards.length >= 1200) break;
  }

  const bodyText = document.body ? textOf(document.body) : "";
  const bodyKey = normalize(bodyText);
  const listing = "li,article,[role='listitem']";
  const lines = Array.from(document.querySelectorAll("p,span,div,[role='alert'],[role='status']"))
    .filter(el => isVisible(el) && !unrelated(el) && !el.closest(listing) && !el.querySelector(listing))
    .filter(el => Array.from(el.querySelectorAll("*")).every(child => !textOf(child) || (isVisible(child) && !unrelated(child))))
    .flatMap(el => textOf(el).split('\n')).map(line => line.trim());
  const selectedDay = /^(?:선택(?:하신|한)|조회(?:하신|한)|해당)\s*(?:날짜|일자|일정)(?:에는|는|에|이)?\s*/;
  const dayNotices = lines.filter(line => selectedDay.test(line)).map(line => line.replace(selectedDay, ""));
  const closed = dayNotices.some(line => /^(?:(?:정기\s*)?(?:휴장|휴무)(?:일)?(?:입니다|이에요)?|영업하지\s*않습니다|운영하지\s*않습니다)[.!]?$/.test(line));
  const cutoff = dayNotices.some(line => /^예약\s*(?:접수|신청)?\s*(?:시간이\s*지났습니다|가?\s*(?:종료|마감)되었습니다|기간이\s*아닙니다)[.!]?$/.test(line));
  return {
    title: document.title,
    url: location.href,
    bodyKey,
    bodyText: bodyText.slice(0, 8000),
    bookingListingLinks: [...new Set(Array.from(document.querySelectorAll('a[href]'))
      .filter(el => isVisible(el) && !unrelated(el))
      .filter(el => /^(?:(?:네이버)?예약(?:하기)?|객실(?:예약|보기)?|모든객실보기)$/.test(
        normalize(textOf(el) || el.getAttribute("aria-label"))))
      .map(el => el.href).filter(u => /^https:\/\/(?:m\.)?(?:place|booking)\.naver\.com\//.test(u)))],
    placeLinks: [...new Set(Array.from(document.querySelectorAll('a[href]'))
      .filter(el => isVisible(el) && !unrelated(el) && /^(?:업체|장소|플레이스|네이버지도|네이버플레이스|장소정보)(?:홈|보기|바로가기)?$/.test(
        normalize(textOf(el) || el.getAttribute("aria-label")))).map(el => el.href)
      .filter(u => /^https:\/\/(?:m\.)?place\.naver\.com\//.test(u)))],
    candidates,
    roomCards,
    availabilityNotice: closed ? "closed" : cutoff ? "cutoff" : "",
    selectedStayText: Array.from(document.querySelectorAll('button,a,[role="button"]'))
      .filter(el => isVisible(el) && !unrelated(el)).flatMap(el => [textOf(el), el.getAttribute("aria-label") || ""])
      .find(t => (/\d+월\s*\d+일[\s\S]*부터[\s\S]*\d+월\s*\d+일[\s\S]*까지/.test(t) ||
        /\d{1,2}\s*[월.]\s*\d{1,2}[^\d]{0,12}[~～–]\s*(?:\d{4}\.\s*)?\d{1,2}\s*[월.]\s*\d{1,2}/.test(t)) && /\d+\s*박/.test(t)) || '',
    roomEvidenceFiltered: true,
    strictRoomCards: true,
    pendingListing: Array.from(document.querySelectorAll("[aria-busy='true'],button,a")).some(el =>
      isVisible(el) && !unrelated(el) && (el.getAttribute("aria-busy") === "true" ||
      /^(?:객실|상품|사이트|숙소)\s*(?:더보기|더\s*보기|더\s*불러오기)$/.test(textOf(el)))),
    statusOccurrences: statusKeys.reduce((sum, status) => {
      return sum + (bodyKey.split(status).length - 1);
    }, 0),
  };
}
"""


EXPAND_ROOMS_SCRIPT = r"""
() => {
  const candidates = Array.from(document.querySelectorAll("button,[role='button'],a[href^='#']"));
  const more = candidates.filter(el => {
    if (el.closest("form,aside,[class*='review'],[id*='review']") || el.disabled ||
        el.getAttribute("aria-disabled") === "true" || !el.getClientRects().length ||
        (el.checkVisibility && !el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))) return false;
    if (el.hasAttribute("href") && !el.getAttribute("href").startsWith("#")) return false;
    const label = (el.innerText || el.getAttribute("aria-label") || "").replace(/\s+/g,"");
    return /^(?:객실|상품|사이트|숙소)(?:더보기|더불러오기)$/.test(label);
  });
  if (more.length !== 1) return false;
  more[0].click();
  return true;
}
"""


def import_playwright():
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright가 설치되어 있지 않습니다. install_upgrade.bat를 먼저 실행해 주세요."
        ) from exc
    return sync_playwright, PlaywrightTimeoutError


PLACE_TAB = re.compile(r"/(?:accommodation|place|camping)/(\d+)(?:/(home|booking|room))?")


def source_route(url, company_id, merchants):
    """Recognize only this Place's tabs and previously bound booking storefronts."""
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if parsed.scheme != "https":
        return None
    if parsed.netloc in {"m.place.naver.com", "place.naver.com"}:
        match = PLACE_TAB.fullmatch(path)
        if match and match[1] == company_id:
            return match[2] or "home"
    if parsed.netloc in {"m.booking.naver.com", "booking.naver.com"}:
        listing = BOOKING_LIST.fullmatch(path)
        if listing and listing[1] in merchants:
            return "storefront"
    return None


def dated_listing_url(url, route, checkin, nights):
    parsed = urlsplit(url)
    checkout = checkin + timedelta(days=nights)
    if route == "storefront":
        merchant = BOOKING_LIST.fullmatch(parsed.path)[1]
        parsed = parsed._replace(path=merchant + "/items")
        dates = {"endDate": checkout.isoformat(), "guests": 2, "startDate": checkin.isoformat()}
    else:
        dates = {"guest": 2, "businessCategory": "camping",
                 "checkin": checkin.strftime("%Y%m%d"), "checkout": checkout.strftime("%Y%m%d")}
    return parsed._replace(query=urlencode(dates), fragment="").geturl()


def linked_place_ids(snapshot):
    places = set()
    for link in snapshot.get("placeLinks", []):
        dest = urlsplit(link)
        place = PLACE_TAB.fullmatch(dest.path.rstrip("/"))
        if dest.scheme == "https" and dest.netloc in {"m.place.naver.com", "place.naver.com"} and place:
            places.add(place[1])
    return places


def dated_sale_listing(snapshot, company_id, merchants, checkin, nights, bound_items, published, shared=()):
    route = source_route(snapshot.get("url", ""), company_id, merchants)
    if route not in {"room", "booking", "storefront"} or snapshot_occupancy_evidence(snapshot, checkin, nights)[0] != "verified":
        return False
    checkout = checkin + timedelta(days=nights)
    businesses = set()
    for card in snapshot.get("roomCards", []):
        if non_booking_card(card):
            continue
        link = urlsplit(card.get("itemUrl", ""))
        match = BOOKING_ITEM.fullmatch(item_key(card))
        params = parse_qs(link.query)
        if (not match or link.scheme != "https" or link.netloc not in {"m.booking.naver.com", "booking.naver.com",
                "m.place.naver.com", "place.naver.com"} or "product:" + link.path != item_key(card)
                or params.get("startDate") != [checkin.isoformat()] or params.get("endDate") != [checkout.isoformat()]
                or params.get("guests", ["2"]) != ["2"]):
            return False
        businesses.add(match[1])
    if businesses.intersection(shared):
        return False
    if route == "storefront":
        path = BOOKING_LIST.fullmatch(urlsplit(snapshot["url"]).path)[1]
        place_ids = linked_place_ids(snapshot)
        same_place = place_ids == {company_id}
        if place_ids and not same_place:
            return False
        current_item = any(item_key(card) in bound_items for card in snapshot["roomCards"])
        linked = (current_item and (path in published or same_place)) or (path in published and same_place)
        return businesses == {path} and linked
    registered = {match[1] for key in bound_items if (match := BOOKING_ITEM.fullmatch(key))}
    return len(businesses) == 1 and (not registered or businesses <= registered)


def selected_sale_source(snapshot, company_id, checkin, bindings, shared):
    if snapshot.get("roomEvidenceFiltered") is not True or snapshot.get("availabilityNotice"):
        return None
    merchant_paths = {m[1] for c in snapshot.get("roomCards") or [] if (m := BOOKING_ITEM.fullmatch(item_key(c)))}
    if len(merchant_paths) != 1 or merchant_paths & shared:
        return None
    merchant = next(iter(merchant_paths))
    route = source_route(snapshot.get("url", ""), company_id, merchant_paths)
    published = set(snapshot.get("publishedBookingMerchants") or [])
    # Direct Place room/booking links are the owner's list. A standalone
    # storefront must be linked from that Place and link back to the same Place.
    if (route not in {"room", "booking", "storefront"} or linked_place_ids(snapshot) - {company_id}
            or route == "storefront" and (merchant not in published or linked_place_ids(snapshot) != {company_id})
            or not dated_sale_listing(snapshot, company_id, merchant_paths, checkin, 1, bindings, published)):
        return None
    return {"company_id": company_id, "merchant_path": merchant, "date": checkin.isoformat(), "url": snapshot["url"]}


def booking_listing_issue(snapshot, requested_url):
    if snapshot.get("roomEvidenceFiltered"):
        expected = urlsplit(requested_url)
        final = urlsplit(snapshot.get("url", ""))
        if final.scheme != "https" or final.netloc not in {"m.place.naver.com", "place.naver.com", "m.booking.naver.com", "booking.naver.com"}:
            return "네이버 예약 목록 대신 외부 페이지 연결 · 예약 재고 미확인"
        if expected.netloc != final.netloc or expected.path.rstrip("/") != final.path.rstrip("/"):
            return "네이버 예약 탭 경로 변경 · 예약 상품 미확인"
    if snapshot.get("availabilityNotice"):
        return ""
    cards = snapshot.get("roomCards", [])
    if cards and all(non_booking_card(card) for card in cards):
        return "네이버 소개·후기 화면 · 예약 상품 미확인"
    if snapshot.get("roomEvidenceFiltered") and not any(BOOKING_ITEM.fullmatch(item_key(card)) for card in cards):
        return "네이버 판매 상품 목록 미확인"
    return ""


def status_snapshot(snapshot):
    """Keep dated identity and availability evidence without archiving a second price list."""
    def status_card(card):
        kept = {k: v for k, v in card.items() if k not in {
            "priceAmount", "detailPriceAmount", "detailPriceIssue", "detailPriceConflict",
            "text", "textKey", "stayMembers"}}
        # Remove page amounts, retaining pitch specifications and booking badges used for matching.
        text = re.sub(r"(?:[₩￦]\s*[\d,]+|(?:[\d,]+\s*(?:원\s*)?[~～–—-]\s*)?[\d,]+\s*(?:만\s*)?원)", "", card.get("text", ""))
        if text:
            kept.update(text=text, textKey=normalize_name(text))
        if card.get("stayMembers"):
            kept["stayMembers"] = [status_card(member) for member in card["stayMembers"]]
        return kept

    return {**{key: snapshot[key] for key in ("url", "selectedSaleSource", "registeredRosterSource", "listingStable",
                "strictRoomCards", "occupancy_evidence", "checkin_date") if key in snapshot},
            "roomCards": [status_card(card) for card in snapshot.get("roomCards", [])]}


class BrowserCollector:
    def __init__(
        self,
        checkin: date | None,
        status_words: list[str],
        show_browser: bool,
        wait_seconds: int,
        progress: Callable[[str], None],
    ) -> None:
        self.checkin = checkin
        self.status_words = status_words
        self.show_browser = show_browser
        self.wait_seconds = wait_seconds
        self.progress = progress
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._timeout_error = TimeoutError
        self._snapshots: dict[str, dict] = {}
        self._price_snapshots: dict[str, dict] = {}
        self._detail_reader = DetailReader()
        self._known_catalogs = {}
        self._bound_items = {}
        self._shared_businesses = set()
        self._catalog_item_sources = {}
        self._alternate_seconds = 150.0
        self._room_rules = {}
        self._reviewing = False
        self.status_only = False

    def configure_stays(self, catalogs, rules, bindings=None, catalog_item_sources=None):
        self._known_catalogs = catalogs
        self._room_rules = rules
        self._bound_items = bindings or {}
        self._catalog_item_sources = catalog_item_sources or {}
        owners = {}
        for company, records in self._bound_items.items():
            for identity in records:
                merchant = BOOKING_ITEM.fullmatch(identity)
                if merchant:
                    owners.setdefault(merchant[1], set()).add(company)
        self._shared_businesses = {merchant for merchant, companies in owners.items() if len(companies) > 1}

    def _partial_listing_states(self, company_id, snapshot, records):
        """A known unit's visible booking control can survive an unfinished listing."""
        if (snapshot.get("occupancy_issue") != "예약 목록 미확인" or snapshot.get("listingStable") is not False
                or not snapshot.get("roomEvidenceFiltered") or snapshot.get("availabilityNotice")
                or not verified_dates(snapshot, self.checkin, 1)):
            return {}
        merchants = {match[1] for key in records if (match := BOOKING_ITEM.fullmatch(key))}
        if len(merchants) != 1 or merchants & self._shared_businesses:
            return {}
        route = source_route(snapshot.get("url", ""), company_id, merchants)
        if (route not in {"room", "booking", "storefront"} or linked_place_ids(snapshot) - {company_id}
                or route == "storefront" and linked_place_ids(snapshot) != {company_id}):
            return {}
        states = {}
        for card in snapshot.get("roomCards") or []:
            key = item_key(card)
            member = BOOKING_ITEM.fullmatch(key)
            if member and member[1] not in merchants:
                return {}
            names = records.get(key) or []
            if (len(names) != 1 or normalize_name(names[0]) != normalize_name(card.get("title"))
                    or not dated_item_url(card.get("itemUrl"), key, self.checkin)
                    or card.get("availabilityState") in {"unknown", "not_operating"}
                    or self._room_rules.get(company_id, {}).get(key, {}).get("mode") == "exclude"):
                continue
            labels = {normalize_name(label) for label in card.get("statusLabels") or []}
            if card.get("explicitBookingOpen") is True and card.get("availabilityEvidence") is True and not labels:
                states[key] = "available"
            elif (labels and labels <= CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS
                    and not card.get("explicitBookingOpen") and not card.get("availabilityEvidence")):
                states[key] = "closed"
        return states

    def _recover_bound_rooms(self, company_id, snapshot):
        records = self._bound_items.get(company_id)
        if not isinstance(records, dict) or self._detail_reader.blocked:
            return snapshot
        cards = snapshot.get("roomCards", [])
        current_ids = {item_key(c) for c in cards}
        listing_verified = snapshot.get("listingStable") is True and snapshot.get("occupancy_evidence") == "verified"
        if not listing_verified and any(BOOKING_ITEM.fullmatch(key) for key in current_ids):
            states = self._partial_listing_states(company_id, snapshot, records)
            return {**snapshot, "partialListingStates": states} if states else snapshot
        if listing_verified:
            known_businesses = {m[1] for key in current_ids & records.keys() if (m := BOOKING_ITEM.fullmatch(key))}
        else:
            # An unavailable listing can lead us back to a previously identified item, but
            # cannot establish a complete inventory. Never follow a redirect to another Place.
            if (snapshot.get("occupancy_evidence") != "unknown" or not snapshot.get("roomEvidenceFiltered")
                    or snapshot.get("availabilityNotice")):
                return snapshot
            known_businesses = {m[1] for key, choices in records.items() if choices and (m := BOOKING_ITEM.fullmatch(key))}
            if len(known_businesses) != 1:
                return snapshot
            route = source_route(snapshot.get("url", ""), company_id, known_businesses)
            if not route or route == "storefront" and linked_place_ids(snapshot) != {company_id}:
                return snapshot
        known_businesses -= self._shared_businesses
        current_names = {normalize_name(c.get("title")) for c in cards} if listing_verified else set()
        names = Counter(normalize_name(n) for choices in records.values() for n in choices)
        candidates = []
        for key, choices in records.items():
            match = BOOKING_ITEM.fullmatch(key)
            if (key in current_ids or not match or match[1] not in known_businesses or len(choices) != 1
                    or self._room_rules.get(company_id, {}).get(key, {}).get("mode") == "exclude"):
                continue
            title = choices[0]
            unit = re.sub(r"^\[[^\]]+\]\s*", "", title).strip()
            if (names[normalize_name(title)] != 1 or normalize_name(title) in current_names
                    or grouped_room_inventory(title) or re.search(r"연박|특가|패키지|그룹존|단체동", title)
                    or listing_verified and ("+" in title or not re.fullmatch(
                        r"[A-Za-z가-힣][A-Za-z가-힣\s-]*\d{1,3}(?:번|호|동)?", unit))):
                continue
            url = "https://m.booking.naver.com" + key.removeprefix("product:") + "?" + urlencode(
                {"startDate": self.checkin.isoformat(), "endDate": (self.checkin + timedelta(days=1)).isoformat()})
            candidates.append({"title": title, "itemKey": key, "itemUrl": url})
        if not candidates:
            return snapshot
        if not listing_verified:
            # Spread a bounded lookup across dates instead of always starting with the same sites.
            offset = self.checkin.toordinal() % len(candidates)
            candidates = candidates[offset:] + candidates[:offset]
        details = self._detail_reader.read(self._context, candidates, self.checkin, status_only=self.status_only)
        recovered = []
        unresolved = {}
        for candidate in candidates:
            proof = details.get(candidate["itemKey"], {})
            labels = set(proof.get("detailStatusLabels", []))
            sold = bool(labels & (CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS))
            verified_unit = proof.get("detailCheck") == "verified" and proof.get("detailOvernightUnit") is True
            verified_state = verified_unit and (labels == {"예약가능"} or sold and labels <= CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS)
            if not listing_verified:
                receipt = {"source_url": candidate["itemUrl"], "detail_check": proof.get("detailCheck"),
                           "issue": "등록 상품 상세에서 선택 날짜 객실명·숙박 근거 미확인"}
                if verified_unit:
                    receipt.update(identity_item_key=candidate["itemKey"], detail_overnight_unit=True, identity_only=True,
                                   issue="날짜 지정 상세에서 등록 객실 확인 · 업체 예약 목록 미확인")
                unresolved[candidate["title"]] = receipt
                if not verified_state:
                    continue
            elif not verified_state:
                unresolved[candidate["title"]] = {"source_url": candidate["itemUrl"],
                        "detail_check": proof.get("detailCheck"), "issue": "등록 상품 상세에서 선택 날짜의 숙박 객실·판매 상태 미확인"}
                if (proof.get("detailCheck") == "verified" and proof.get("detailOvernightUnit") is True
                        and not sold and "예약가능" not in labels):
                    unresolved[candidate["title"]].update(identity_item_key=candidate["itemKey"],
                        detail_price=proof.get("detailPriceAmount"), issue="상품 상세에서 객실명 확인 · 실제 판매 상태 미확인")
                continue
            recovered.append({**candidate, **proof, "titleKey": normalize_name(candidate["title"]),
                "text": candidate["title"], "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True,
                "availabilityState": "closed" if sold else "available", "availabilityEvidence": not sold,
                "reserved": sold, "saleConfirmed": sold, "statusLabels": sorted(labels), "detailOnlySource": True})
        if not listing_verified:
            verified = sum(bool(check.get("identity_only")) for check in unresolved.values())
            self.progress(f"{company_id}: 예약 목록 미확인 · 등록 상품 상세에서 객실명 {verified}/{len(candidates)}개 확인")
            return {**snapshot, "roomCards": [], "missingDetailChecks": unresolved,
                    "datedDetailSaleCards": recovered, "detailIdentityCount": verified, "listingStable": False}
        if recovered:
            self.progress(f"{company_id}: 목록 미노출 객실 {len(recovered)}개 · 선택 날짜 예약 상세에서 이름·숙박·판매 상태 확인")
        return {**snapshot, "roomCards": [*cards, *recovered], "missingDetailChecks": unresolved}

    def __enter__(self) -> "BrowserCollector":
        sync_playwright, timeout_error = import_playwright()
        self._timeout_error = timeout_error
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=not self.show_browser,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-extensions",
                "--disable-geolocation",
                "--no-sandbox",
                "--window-size=390,800",
            ],
        )
        self._context = self._browser.new_context(
            viewport={"width": 390, "height": 800},
            locale="ko-KR",
            user_agent=(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                "Mobile/15E148 Safari/604.1"
            ),
        )
        self._page = self._context.new_page()
        self._page.on("dialog", lambda dialog: dialog.accept())
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
        finally:
            if self._playwright:
                self._playwright.stop()

    def _read_sale_page(self, url, nights, **kwargs):
        page = self._read_snapshot(url, **kwargs)
        listing = BOOKING_LIST.fullmatch(urlsplit(page.get("url", "")).path)
        if not listing or not listing[2] or not verified_dates(page, self.checkin, nights):
            return page
        # A relative product link may omit the selection visible above the card.
        # Preserve the actual link and only carry the verified stay to an
        # otherwise unfiltered product link belonging to this very merchant.
        for card in page.get("roomCards", []):
            link = urlsplit(card.get("itemUrl") or "")
            item = BOOKING_ITEM.fullmatch(item_key(card))
            params = parse_qs(link.query, keep_blank_values=True)
            if (item and item[1] == listing[1] and link.scheme == "https" and link.netloc in {"booking.naver.com", "m.booking.naver.com"}
                    and "product:" + link.path == item_key(card) and params.keys() <= {"lang","area","theme","tab"}
                    and not link.fragment):
                card["listingItemUrl"] = card["itemUrl"]
                params.update(startDate=[self.checkin.isoformat()], endDate=[(self.checkin + timedelta(days=nights)).isoformat()],
                              guests=["2"])
                card["itemUrl"] = link._replace(query=urlencode(params, doseq=True)).geturl()
        return page

    def _place_sale_fallback(self, page):
        # If the merchant list was unavailable, a price on a Place preview
        # alone cannot establish that an individual site is open.
        for card in page.get("roomCards", []):
            if (card.get("availabilityEvidence") and not card.get("explicitBookingOpen")
                    and not any(normalize_name(label) == "예약가능" for label in card.get("statusLabels", []))):
                card.update(availabilityEvidence=False, availabilityState="unknown")
        return page

    def _read_alternate_listing(self, url, nights, attempted):
        if url in attempted or len(attempted) >= 4 or self._alternate_seconds < 4:
            return None
        attempted.add(url)
        started = time.monotonic()
        try:
            return self._read_sale_page(url, nights, deadline=started + min(18, self._alternate_seconds))
        except (TimeoutError, self._timeout_error):
            return None
        finally:
            self._alternate_seconds -= time.monotonic() - started

    def _read_dated_listing(self, company_id, nights):
        bound_items = self._bound_items.get(company_id, {})
        known_merchants = {m[1] for key in bound_items if (m := BOOKING_ITEM.fullmatch(key))}
        saved = self._known_catalogs.get(company_id, {}).get("snapshot", {})
        trusted_ids = set(self._catalog_item_sources.get(company_id, ())).intersection(bound_items)
        if saved.get("strictRoomCards") is True and saved.get("listingStable") is True and saved.get("occupancy_evidence") == "verified":
            for card in saved.get("roomCards") or []:
                key = item_key(card)
                item_url = urlsplit(card.get("itemUrl") or "")
                if (key in bound_items and item_url.scheme == "https" and item_url.netloc in {"booking.naver.com", "m.booking.naver.com"}
                        and "product:" + item_url.path == key):
                    trusted_ids.add(key)

        # Prefer the merchant's sales list. Previously proven product IDs bind
        # the company only if the same items are still present on this dated page.
        attempted = set()
        direct_page = None
        if len(known_merchants) == 1 and trusted_ids and not known_merchants & self._shared_businesses:
            merchant = next(iter(known_merchants))
            direct = dated_listing_url("https://m.booking.naver.com" + merchant, "storefront", self.checkin, nights)
            attempted.add(direct)
            try:
                direct_page = self._read_sale_page(direct, nights)
            except (TimeoutError, self._timeout_error):
                pass
            if (direct_page and source_route(direct_page.get("url", ""), company_id, known_merchants) == "storefront"
                    and verified_dates(direct_page, self.checkin, nights) and not linked_place_ids(direct_page) - {company_id}):
                if direct_page.get("availabilityNotice") in {"closed", "cutoff"}:
                    return direct_page["url"], direct_page
                if (dated_sale_listing(direct_page, company_id, known_merchants, self.checkin, nights, trusted_ids, known_merchants, self._shared_businesses)
                        and any(item_key(card) in trusted_ids for card in direct_page["roomCards"])):
                    if self.status_only and nights == 1:
                        # This exact dated merchant and an independently saved product ID
                        # prove the current registered roster's source without a Place backlink.
                        direct_page = {**direct_page, "registeredRosterSource": {"company_id": company_id,
                            "merchant_path": merchant, "date": self.checkin.isoformat(), "url": direct_page["url"]}}
                    return direct_page["url"], direct_page

        tried_merchant = bool(attempted)
        primary = build_naver_room_url(company_id, self.checkin, nights)
        snapshot = self._read_sale_page(primary, nights)
        issue = booking_listing_issue(snapshot, primary)
        final_url = snapshot.get("url", "")
        route = source_route(final_url, company_id, known_merchants)
        advertised = snapshot.get("bookingListingLinks", []) if route in {"room", "booking", "home"} else []
        published = set()
        for link in advertised:
            dest = urlsplit(link)
            listing = BOOKING_LIST.fullmatch(dest.path)
            if dest.scheme == "https" and dest.netloc in {"m.booking.naver.com", "booking.naver.com"} and listing:
                published.add(listing[1])
        merchants = (known_merchants | published) - self._shared_businesses
        if not issue and snapshot.get("roomEvidenceFiltered"):
            evidence, reason = snapshot_occupancy_evidence(snapshot, self.checkin, nights)
            if evidence == "unknown" and reason != "예약 접수기간 미확인":
                issue = reason
            elif evidence == "verified" and not dated_sale_listing(snapshot, company_id, known_merchants, self.checkin, nights, bound_items, set(), self._shared_businesses):
                issue = "조회일·업체와 일치하는 예약 상품 미확인"
            elif evidence != "verified":
                return primary, snapshot
        if not issue and not advertised:
            return primary, self._place_sale_fallback(snapshot) if tried_merchant else snapshot

        if issue and dated_sale_listing(snapshot, company_id, merchants, self.checkin, nights, bound_items, published, self._shared_businesses):
            if tried_merchant and route in {"room", "booking"}:
                snapshot = self._place_sale_fallback(snapshot)
            return final_url, {**snapshot, "publishedBookingMerchants": sorted(published)}
        if route:
            attempted.add(primary)
            no_product = not any(BOOKING_ITEM.fullmatch(item_key(card)) for card in snapshot.get("roomCards", []))
            if (issue and route in {"room", "home", "booking"} and not advertised and no_product
                    and not snapshot.get("availabilityNotice") and not linked_place_ids(snapshot) - {company_id}):
                # A Place home/room page can omit all booking links. Only ask the
                # same Place's official booking tab for its current sales link.
                from booking_catalog_source import _place_merchants
                own_tab = dated_listing_url("https://m.place.naver.com/accommodation/" + company_id + "/booking",
                                            "booking", self.checkin, nights)
                tab = self._read_alternate_listing(own_tab, nights, attempted)
                if tab is not None:
                    dest = urlsplit(tab.get("url", ""))
                    listing = BOOKING_LIST.fullmatch(dest.path)
                    linked = linked_place_ids(tab)
                    if linked - {company_id}:
                        return primary, {**snapshot, "occupancy_evidence": "unknown", "occupancy_issue": "다른 플레이스의 예약 탭 연결"}
                    if source_route(tab.get("url",""), company_id, set()) in {"room", "booking", "home"}:
                        discovered = _place_merchants(tab, company_id)
                    elif (dest.scheme == "https" and dest.netloc in {"m.booking.naver.com", "booking.naver.com"}
                            and listing and (listing[1] in known_merchants or linked == {company_id})):
                        discovered = {listing[1]}
                    else:
                        return primary, {**snapshot, "occupancy_evidence": "unknown", "occupancy_issue": "공식 예약 탭의 업체 연결 미확인"}
                    if len(discovered) == 1 and not discovered & self._shared_businesses:
                        published = discovered
                        merchants = discovered
                        if (source_route(tab["url"], company_id, merchants) == "storefront"
                                and dated_sale_listing(tab, company_id, merchants, self.checkin, nights, bound_items, published, self._shared_businesses)):
                            return tab["url"], {**tab, "publishedBookingMerchants": sorted(published)}
                        advertised = ["https://m.booking.naver.com" + next(iter(discovered))]
                        # A redirect already served this exact selection. Never
                        # re-read the same rejected page under another alias.
                        if tab["url"] == dated_listing_url(advertised[0], "storefront", self.checkin, nights):
                            attempted.add(tab["url"])
                    elif discovered:
                        return primary, {**snapshot, "occupancy_evidence": "unknown", "occupancy_issue": "여러 업체에 걸친 예약 목록"}

            # A fresh Place link can confirm a listing we already read when
            # all the historical product IDs have changed.
            if (published and direct_page and source_route(direct_page.get("url", ""), company_id, published) == "storefront"
                    and dated_sale_listing(direct_page, company_id, merchants, self.checkin, nights, bound_items, published, self._shared_businesses)):
                return direct_page["url"], {**direct_page, "publishedBookingMerchants": sorted(published)}

            # The dedicated booking inventory precedes other Place tabs.
            links = sorted(advertised, key=lambda link: source_route(link, company_id, merchants) != "storefront")
            if route != "home":
                links.append(final_url)
            if len(known_merchants) == 1 and (not published or known_merchants == published):
                links.append("https://m.booking.naver.com" + next(iter(known_merchants)))
            for link in links:
                candidate_type = source_route(link, company_id, merchants)
                if candidate_type not in {"room", "booking", "storefront"}:
                    continue
                requested = dated_listing_url(link, candidate_type, self.checkin, nights)
                if candidate_type != "storefront" and urlsplit(requested).path == urlsplit(primary).path:
                    continue
                tried_merchant |= candidate_type == "storefront"
                alternate = self._read_alternate_listing(requested, nights, attempted)
                if alternate is None or not dated_sale_listing(alternate, company_id, merchants, self.checkin, nights, bound_items, published, self._shared_businesses):
                    continue
                self.progress(f"{company_id}: 연결된 예약 목록에서 조회 날짜·판매 상품 확인")
                if tried_merchant and candidate_type != "storefront":
                    alternate = self._place_sale_fallback(alternate)
                return alternate["url"], {**alternate, "publishedBookingMerchants": sorted(published)}
        if not issue:
            return primary, self._place_sale_fallback(snapshot) if tried_merchant else snapshot
        return primary, {**snapshot, "occupancy_evidence": "unknown", "occupancy_issue": issue}

    def get_base_catalog(self, company_id: str) -> dict:
        from booking_catalog_source import collect_base_catalog
        return collect_base_catalog(self, company_id)

    def _catalog_scroll_state(self, deadline):
        from booking_catalog_source import CATALOG_SCROLL_DOM
        previous, same, observed = None, 0, set()
        for _ in range(18):
            if deadline is not None and time.monotonic() + 0.6 >= deadline:
                break
            sample = self._page.evaluate(CATALOG_SCROLL_DOM)
            current = set(sample["ids"])
            if observed - current:
                return {"listingStable": False, "catalogScrollUnsafe": True,
                        "catalogScrollReason": "목록을 스크롤하는 중 이전 상품이 사라져 전체 상품 번호 대조 불가"}
            observed = current
            same = same + 1 if sample["bottom"] and sample == previous else 0
            if same >= 2:
                return {"listingStable": True}
            previous = sample
            self._page.wait_for_timeout(600)
        return {"listingStable": False, "catalogScrollReason": "스크롤 조회 한도 내에 상품 목록의 끝이 안정되지 않음"}

    def _read_base_catalog_page(self, url, deadline):
        from booking_catalog_source import CATALOG_DOM
        if url == "button":
            if not self._page.evaluate(CATALOG_DOM, True):
                return {"url": self._page.url, "catalogUndated": True, "catalogIncomplete": True,
                        "catalogIncompleteReason": "다음 상품 페이지를 여는 버튼을 확인할 수 없음"}
            self._page.wait_for_timeout(900)
            scroll = self._catalog_scroll_state(deadline)
            snap = self._page.evaluate(EXTRACT_SCRIPT, {"statusKeys": self.status_words})
            if any(word in snap.get("bodyText", "") for word in ("서비스 이용이 제한", "접근이 제한", "자동입력 방지", "비정상적인 접근")):
                raise RuntimeError("네이버 접근 제한: 기본 목록 확인을 중단합니다.")
            snap.update(scroll)
        else:
            snap = self._read_snapshot(url, deadline=deadline, base_catalog=True)
        extra = self._page.evaluate(CATALOG_DOM, False)
        if extra.get("url") != snap.get("url"):
            return {**snap, "catalogIncomplete": True, "catalogIncompleteReason": "상품 확인 도중 다른 화면으로 이동됨"}
        # Dated collection treats a visible room 'more' link as pending. An
        # undated reader follows the identified continuation before counting.
        snap["pendingListing"] = bool(extra["catalogLoading"]) if "catalogLoading" in extra else bool(
            snap.get("pendingListing") and not extra.get("catalogNext"))
        return {**snap, **extra}

    def get_snapshot(self, company_id: str) -> tuple[str, dict]:
        if company_id in self._snapshots:
            cached = self._snapshots[company_id]
            return cached.get("listingSourceUrl", build_naver_room_url(company_id, self.checkin)), cached

        self.progress(f"[{log_time()}] 접속: {company_id}")
        try:
            url, snapshot = self._read_dated_listing(company_id, 1)
        except (TimeoutError, self._timeout_error):
            # Only an ordinary timeout on this property is eligible. Auth/access errors propagate.
            landed = self._page.url if self._page else ""
            if not source_route(landed, company_id, set()):
                raise
            url = build_naver_room_url(company_id, self.checkin)
            snapshot = {"url": landed, "roomCards": [], "roomEvidenceFiltered": True, "listingStable": False,
                        "occupancy_evidence": "unknown", "occupancy_issue": "예약 목록 조회 시간 초과"}
            snapshot = self._recover_bound_rooms(company_id, snapshot)
            if not snapshot.get("missingDetailChecks"):
                raise
        evidence, reason = snapshot_occupancy_evidence(snapshot, self.checkin, 1)
        listing_issue = snapshot.get("occupancy_issue") or booking_listing_issue(snapshot, url)
        if listing_issue:
            evidence, reason = "unknown", listing_issue
        snapshot = {**snapshot, "occupancy_evidence": evidence, "occupancy_issue": reason, "listingSourceUrl": url}
        if evidence == "verified":
            snapshot["checkin_date"] = self.checkin.isoformat()
        if evidence != "verified":
            if evidence == "unknown" and "missingDetailChecks" not in snapshot:
                snapshot = self._recover_bound_rooms(company_id, snapshot)
            self._snapshots[company_id] = snapshot
            return url, snapshot
        # An entirely replaced room list may have no matching registered item.
        # Preserve independent evidence of who sells these new dated products.
        source = selected_sale_source(snapshot, company_id, self.checkin,
                                      self._bound_items.get(company_id, {}), self._shared_businesses)
        if source:
            snapshot["selectedSaleSource"] = source
        snapshot = self._recover_bound_rooms(company_id, snapshot)
        known = self._known_catalogs.get(company_id, {}).get("snapshot", {}).get("roomCards", [])
        durations = required_stays(snapshot.get("roomCards", []) + known, self._room_rules.get(company_id))
        if durations:
            views = {1: snapshot}
            for nights in durations:
                if nights > MAX_NIGHTS:
                    continue
                self.progress(f"{company_id}: {nights}박 상품 전용 일정 조회")
                try:
                    _, views[nights] = self._read_dated_listing(company_id, nights)
                    if snapshot_occupancy_evidence(views[nights], self.checkin, nights)[0] != "verified":
                        views[nights] = {**views[nights], "roomCards": [], "listingStable": False}
                except Exception as exc:
                    if "접근 제한" in str(exc) or "접근이 제한" in str(exc):
                        raise
                    views[nights] = {"roomCards": [], "listingStable": False}
                    self.progress(f"{company_id}: {nights}박 조회 실패 · 미확인 유지")
            remaining = 16 if self._reviewing else 4
            deadline = time.monotonic() + 60 if self._reviewing else None
            verified_absences = 0
            def confirm(product, siblings, nights):
                nonlocal remaining, verified_absences
                if remaining <= 0 or (deadline is not None and time.monotonic() >= deadline):
                    return None
                remaining -= 1
                try:
                    proof = self._confirm_unlisted(company_id, product, siblings, nights)
                    verified_absences += bool(proof)
                    return proof
                except Exception as exc:
                    if "접근 제한" in str(exc):
                        raise
                    self.progress(f"{company_id}: 판매목록 교차 확인 실패 · 미확인 유지")
                    return None
            snapshot = combine_stays(snapshot, views, self.checkin, self.status_words, known,
                                     self._room_rules.get(company_id), None if self.status_only else confirm)
            if self._reviewing:
                unknown = sum(e["state"] == "unknown" for c in snapshot["roomCards"]
                              for e in c.get("stayEvidence", ()))
                self.progress(f"{company_id}: 연박 상품 교차 확인 · 판매목록 미게시 확인 {verified_absences}개"
                              f" · 숙박기간 상태 미확인 {unknown}개")
        else:
            snapshot = combine_stays(snapshot, {1: snapshot}, self.checkin, self.status_words,
                                     known, self._room_rules.get(company_id))
        self._snapshots[company_id] = snapshot
        return url, snapshot

    def enrich_matched_details(self, snapshot, rooms, matches, supplied_prices, previous_checks=()):
        if snapshot.get("occupancy_evidence") != "verified" or snapshot.get("listingStable") is not True:
            return snapshot, matches
        candidates = []
        for room, card in zip(rooms, matches):
            if (not card or card.get("stayEvidence") or card.get("ratePlanEvidence")
                    or card.get("occupancyScope") == "room_type" or card.get("inventoryUnitCount")
                    or not card.get("unitEvidence")):
                continue
            needs_quote = not self.status_only and room not in supplied_prices and nightly_exact(card, confirmed_room=True) is None
            needs_status = card.get("availabilityState") == "closed" and not confirmed_sale(card, self.checkin if self.status_only else None)
            if self.status_only and card.get("availabilityState") == "unknown" and not card.get("statusLabels"):
                needs_status = True
            if needs_quote or needs_status:
                candidates.append(card)
        prior_order = {"deferred": 0, "unavailable": 1, "blocked": 1}
        priorities = {urlsplit(check["source_url"]).path: prior_order[check["detail_check"]]
                      for check in previous_checks if check.get("source_url") and check.get("detail_check") in prior_order}
        candidates.sort(key=lambda card: priorities.get(item_key(card).removeprefix("product:"), 2))
        if not candidates:
            return snapshot, matches
        details = self._detail_reader.read(self._context, candidates, self.checkin, status_only=self.status_only)
        if not details:
            return snapshot, matches
        def enrich(card):
            proof = details.get(item_key(card)) if card else None
            if not proof:
                return card
            if self.status_only:
                if (card.get("availabilityState") == "unknown" and not card.get("statusLabels")
                        and proof.get("detailCheck") == "verified" and card.get("overnightEvidence") is True
                        and dated_item_url(card.get("itemUrl"), item_key(card), self.checkin)):
                    labels = set(proof.get("detailStatusLabels") or ())
                    if labels == {"예약가능"}:
                        return {**card, **proof, "availabilityState": "available", "availabilityEvidence": True, "reserved": False}
                    if labels and labels <= CONFIRMED_SALE_LABELS | BOOKING_CLOSED_LABELS:
                        card = {**card, "availabilityState": "closed", "reserved": True}
                return apply_detail_availability({**card, **proof}, proof.get("detailStatusLabels"), self.checkin)
            observed = nightly_exact(card, confirmed_room=True)
            quote = proof.get("detailPriceAmount")
            conflict = observed is not None and quote is not None and observed != quote
            return apply_detail_availability({**card, **proof, "detailPriceConflict": conflict}, proof.get("detailStatusLabels"), self.checkin)
        return {**snapshot, "roomCards": [enrich(card) for card in snapshot["roomCards"]]}, [enrich(card) for card in matches]

    def get_price_snapshot(self, company_id: str) -> tuple[str, dict]:
        url = f"https://m.place.naver.com/accommodation/{company_id}/room?entry=pll&businessCategory=camping"
        if company_id not in self._price_snapshots:
            self._price_snapshots[company_id] = self._read_snapshot(url)
        return url, self._price_snapshots[company_id]

    def confirm_inventory_withdrawal(self, company_id, item_id, siblings):
        proof = self._confirm_unlisted(company_id, {"itemKey": item_id}, siblings, 1)
        if not proof:
            return None
        # A date-specific redirect can mean that sales for that night have closed.
        # Check the same product without dates before setting aside an inventory unit.
        target = proof["detailUrl"].split("?", 1)[0]
        business = BOOKING_ITEM.fullmatch(item_id).group(1)
        redirect = self._storefront_redirect(target, business)
        if not redirect:
            return None
        return {**proof, "undatedDetailUrl": target, "undatedRedirectUrl": redirect}

    def _confirm_unlisted(self, company_id, product, siblings, nights):
        key = item_key(product)
        match = BOOKING_ITEM.fullmatch(key)
        if not match:
            return None
        business = match.group(1)
        same_business = {s for s in siblings if BOOKING_ITEM.fullmatch(s) and
                         BOOKING_ITEM.fullmatch(s).group(1) == business}
        if not same_business:
            return None
        catalog_url, catalog = self.get_price_snapshot(company_id)
        ids = {item_key(c) for c in catalog.get("roomCards", [])}
        if (not catalog.get("listingStable") or catalog.get("url") != catalog_url or
                key in ids or not ids.intersection(same_business)):
            return None
        # A missing card alone is inconclusive. A withdrawn detail page returns to
        # the same business's functioning reservation storefront.
        origin = "https://m.booking.naver.com"
        target = origin + key.removeprefix("product:") + "?" + urlencode({
            "area": "pll", "startDate": self.checkin.isoformat(),
            "endDate": (self.checkin + timedelta(days=nights)).isoformat(),
            "tab": "details", "theme": "place", "lang": "ko"})
        redirect = self._storefront_redirect(target, business)
        return {"catalogUrl": catalog_url, "detailUrl": target, "redirectUrl": redirect} if redirect else None

    def _storefront_redirect(self, target, business):
        landing = "https://m.booking.naver.com" + business
        self._page.goto(target, wait_until="domcontentloaded", timeout=15000)
        self._page.wait_for_url(re.compile(re.escape(landing) + r"/?(?:\?.*)?$"), timeout=7500)
        self._page.get_by_role("link", name="모든 객실 보기", exact=True).wait_for(timeout=5000)
        final = urlsplit(self._page.url)
        if final.scheme != "https" or final.netloc != "m.booking.naver.com" or final.path.rstrip("/") != business:
            return None
        return self._page.url

    def _read_snapshot(self, url: str, *, deadline=None, base_catalog=False) -> dict:
        if not self._page:
            raise RuntimeError("브라우저가 준비되지 않았습니다.")
        if self._detail_reader.blocked:
            raise RuntimeError("네이버 접근 제한: DB를 변경하지 않고 중단합니다.")

        timeout_ms = max(self.wait_seconds, 5) * 1000
        def remaining_ms():
            if deadline is None:
                return timeout_ms
            left = int(1000 * (deadline - time.monotonic()))
            if left <= 0:
                raise TimeoutError("연결된 예약 탭 조회 시간 초과")
            return min(timeout_ms, left)
        response = self._page.goto(url, wait_until="domcontentloaded", timeout=remaining_ms())
        if response and response.status in (403, 429):
            raise RuntimeError("네이버 접근 제한: DB를 변경하지 않고 중단합니다.")
        response_text = self._page.inner_text("body", timeout=remaining_ms())
        if any(word in response_text for word in ("서비스 이용이 제한", "접근이 제한", "자동입력 방지", "비정상적인 접근")):
            raise RuntimeError("네이버 접근 제한: DB를 변경하지 않고 중단합니다.")
        try:
            idle_timeout = 2000 if base_catalog else 3500
            self._page.wait_for_load_state("networkidle", timeout=min(remaining_ms(), idle_timeout) if deadline else timeout_ms)
        except self._timeout_error:
            pass
        self._page.wait_for_timeout(min(600 if base_catalog else 2000, remaining_ms()))
        scroll = self._catalog_scroll_state(deadline) if base_catalog else None
        listing_stable = scroll["listingStable"] if base_catalog else self._scroll_to_bottom(deadline)
        remaining_ms()
        snapshot = self._page.evaluate(EXTRACT_SCRIPT, {"statusKeys": self.status_words, "statusOnly": self.status_only})
        if any(word in snapshot.get("bodyText", "") for word in ("서비스 이용이 제한", "접근이 제한", "자동입력 방지", "비정상적인 접근")):
            raise RuntimeError("네이버 접근 제한: DB를 변경하지 않고 중단합니다.")
        if base_catalog:
            snapshot.update(scroll)
        else:
            snapshot["listingStable"] = bool(listing_stable and not snapshot.get("pendingListing"))
        return snapshot

    def refresh_snapshot(self, company_id: str) -> tuple[str, dict]:
        self._snapshots.pop(company_id, None)
        return self.get_snapshot(company_id)

    def recheck_snapshot(self, company_id: str) -> tuple[str, dict]:
        self._price_snapshots.pop(company_id, None)
        self._reviewing = True
        try:
            url, snapshot = self.refresh_snapshot(company_id)
            if not snapshot.get("detailIdentityCount"):
                if not verified_dates(snapshot, self.checkin, 1):
                    raise RuntimeError("재점검 화면의 체크인·체크아웃이 요청 날짜와 다릅니다.")
                listing_issue = booking_listing_issue(snapshot, url)
                if listing_issue:
                    raise RuntimeError(listing_issue)
            return url, snapshot
        finally:
            self._reviewing = False

    def _scroll_to_bottom(self, deadline=None, *, base_catalog=False) -> bool:
        if not self._page:
            return False
        if base_catalog:
            return self._catalog_scroll_state(deadline)["listingStable"]
        last_signature = None
        stable_count = 0
        pause_ms = 1200
        origin = urlsplit(self._page.url)
        room_tab = (origin.scheme == "https" and origin.netloc in {"m.place.naver.com", "place.naver.com",
                    "m.booking.naver.com", "booking.naver.com"} and re.fullmatch(
                        r"/(?:(?:accommodation|place|camping)/\d+/(?:booking|room)|booking/\d+/bizes/\d+(?:/items)?)/?", origin.path))
        for _ in range(12):
            if deadline is not None and time.monotonic() + pause_ms / 1000 >= deadline:
                return False
            try:
                signature = self._page.evaluate("document.body ? document.body.scrollHeight : 0")
                self._page.evaluate("window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
                expanded = room_tab and urlsplit(self._page.url) == origin and self._page.evaluate(EXPAND_ROOMS_SCRIPT)
                self._page.wait_for_timeout(pause_ms)
            except Exception:
                return False
            if signature == last_signature and not expanded:
                stable_count += 1
                if stable_count >= 2:
                    return True
            else:
                stable_count = 0
                last_signature = signature
        return False


def room_key_positions(text_key: str, room_key: str) -> list[int]:
    positions: list[int] = []
    start = text_key.find(room_key)
    while start != -1:
        end = start + len(room_key)
        before = text_key[start - 1] if start > 0 else ""
        after = text_key[end] if end < len(text_key) else ""
        valid = True
        if room_key[-1:].isdigit() and after.isdigit():
            valid = False
        if len(room_key) <= 3:
            if before.isascii() and before.isalnum():
                valid = False
            if after.isascii() and after.isalnum():
                valid = False
        if valid:
            positions.append(start)
        start = text_key.find(room_key, start + 1)
    return positions


def line_contains_any_room(line_key: str, room_keys: list[str], current_key: str) -> bool:
    return any(key != current_key and contains_room_key(line_key, key) for key in room_keys)


def source_contains_room_key(source_text: object, room_key: str) -> bool:
    text = "" if source_text is None else str(source_text)
    for line in re.split(r"[\r\n]+", text):
        if contains_room_key(normalize_name(line), room_key):
            return True
    return contains_room_key(normalize_name(text), room_key)


def status_near_room_key(
    room_key: str,
    source_text: object,
    status_words: list[str],
    room_keys: list[str],
) -> bool:
    text = "" if source_text is None else str(source_text)
    if not text or not room_key:
        return False

    # Prefer visible line order: a status belongs only to the current room
    # until another known room name starts the next block.
    lines = [line.strip() for line in re.split(r"[\r\n]+", text) if line.strip()]
    for index, line in enumerate(lines):
        line_key = normalize_name(line)
        if not contains_room_key(line_key, room_key):
            continue

        segment = [line]
        for next_line in lines[index + 1 : index + 7]:
            next_key = normalize_name(next_line)
            if line_contains_any_room(next_key, room_keys, room_key):
                break
            segment.append(next_line)
            if len(normalize_name(" ".join(segment))) >= 260:
                break

        segment_key = normalize_name(" ".join(segment))
        if any(status in segment_key for status in status_words):
            return True

    text_key = normalize_name(text)
    positions = room_key_positions(text_key, room_key)
    if not positions:
        return False

    all_other_positions: list[int] = []
    for key in room_keys:
        if key == room_key:
            continue
        all_other_positions.extend(room_key_positions(text_key, key))

    for start in positions:
        following = [pos for pos in all_other_positions if pos > start]
        next_room = min(following) if following else len(text_key)
        end = min(next_room, start + 260)
        begin = max(0, start - 40)
        segment_key = text_key[begin:end]
        if any(status in segment_key for status in status_words):
            return True

    return False


def choose_best_candidate(
    room_key: str,
    candidates: list[dict],
    status_words: list[str],
    room_keys: list[str],
) -> tuple[dict | None, bool]:
    scored = []
    for candidate in candidates:
        text_key = candidate.get("textKey") or ""
        context_key = candidate.get("contextKey") or ""
        if not (
            source_contains_room_key(candidate.get("text"), room_key)
            or source_contains_room_key(candidate.get("context"), room_key)
            or contains_room_key(text_key, room_key)
            or contains_room_key(context_key, room_key)
        ):
            continue

        reserved = status_near_room_key(
            room_key,
            "\n".join([str(candidate.get("text") or ""), str(candidate.get("context") or "")]),
            status_words,
            room_keys,
        )
        text_len = len(candidate.get("text") or "")
        context_len = len(candidate.get("context") or "")
        score = context_len + (text_len * 0.3)
        if candidate.get("preferred"):
            score -= 700
        if reserved:
            score -= 400
        scored.append((score, candidate, reserved))

    if not scored:
        return None, False

    scored.sort(key=lambda item: item[0])
    _, best, reserved = scored[0]
    return best, reserved


def choose_best_room_card(
    room_key: str,
    room_cards: list[dict],
    status_words: list[str],
    room_keys: list[str],
    aliases: dict | None = None,
) -> tuple[dict | None, bool]:
    alias = (aliases or {}).get(room_key.casefold())
    # A name chosen for a captured product belongs only to that product.
    pinned = isinstance(alias, dict)
    identity = alias.get("itemKey") if pinned else alias
    if identity:
        identified = [c for c in room_cards if c.get("itemKey") == identity or identity in c.get("memberItemKeys", [])]
        if len(identified) == 1:
            card = identified[0]
            reserved = any(normalize_name(label) in status_words for label in card.get("statusLabels", []))
            return card, reserved
    if pinned:
        return None, False
    room_key = normalize_name(unit_title(room_key))
    scored = []
    for card in room_cards:
        title_key = card.get("titleKey") or normalize_name(card.get("title"))
        text_key = card.get("textKey") or normalize_name(card.get("text"))
        if not title_key:
            continue
        if not contains_room_key(title_key, room_key):
            continue

        title_gap = abs(len(title_key) - len(room_key))
        text_len = len(card.get("text") or "")
        y = int(card.get("y") or 0)
        score = title_gap * 20 + min(text_len, 2000) * 0.05 + y * 0.001
        if title_key == room_key:
            score -= 200
        reserved = any(normalize_name(label) in status_words for label in card.get("statusLabels", [])) if card.get("schemaVersion") == 3 else status_near_room_key(
            room_key,
            "\n".join([str(card.get("title") or ""), str(card.get("text") or "")]),
            status_words,
            room_keys,
        )
        scored.append((score, card, reserved))

    if not scored:
        return None, False

    scored.sort(key=lambda item: item[0])
    exact = [item for item in scored if normalize_name(item[1].get("title")) == room_key]
    if len(exact) == 1:
        _, best, reserved = exact[0]
        return best, reserved
    if len(scored) > 1:
        return None, False
    _, best, reserved = scored[0]
    return best, reserved


def clean_detected_room_name(value: object, status_words: list[str]) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""

    key = normalize_name(text)
    noise = {
        "예약",
        "예약하기",
        "예약가능",
        "예약 가능",
        "상세보기",
        "상세 보기",
        "더보기",
        "펼쳐보기",
        "접기",
        "객실",
        "사이트",
        "날짜선택",
        "가격",
        "요금",
    }
    if text in noise or key in {normalize_name(item) for item in noise}:
        return ""
    noise_keywords = (
        "쿠폰",
        "할인",
        "혜택",
        "이벤트",
        "프로모션",
        "네이버페이",
        "포인트",
        "적립",
        "리뷰",
        "사진",
        "알림받기",
        "공유",
        "찜하기",
        "결제",
        "무료",
        "공지",
        "안내",
    )
    if any(keyword in key for keyword in noise_keywords):
        return ""
    if re.search(r"\*{2,}|입장권|이용권|오전권|오후권|바베큐장|바비큐장", key):
        return ""
    if re.match(r"^(기준|최대)\d+인|^(체크인|체크아웃)", key):
        return ""
    if any(status in key for status in status_words):
        return ""
    if re.fullmatch(r"[0-9,]+(원|%|개)?", key):
        return ""
    if len(text) > 180:
        return ""
    return text


def extract_detected_rooms(snapshot: dict, status_words: list[str]) -> list[str]:
    rooms: list[str] = []
    seen: set[str] = set()

    for card in partition(snapshot, snapshot.get("roomRules"))["room"]:
        room = str(card.get("title") or "").strip()
        key = normalize_name(room)
        if room and key not in seen:
            seen.add(key)
            rooms.append(room)

    # Fallback: old Naver pages often expose the room title as span.fjSjb.
    if not rooms and not snapshot.get("roomEvidenceFiltered"):
        for candidate in snapshot.get("candidates") or []:
            if candidate.get("tag") != "span":
                continue
            room = clean_detected_room_name(candidate.get("text"), status_words)
            key = normalize_name(room)
            if room and key not in seen:
                seen.add(key)
                rooms.append(room)

    return rooms


def analyze_entry_snapshot(entry: DbEntry, snapshot: dict, status_words: list[str], total_mode: str, url: str) -> EntryResult:
    observation = snapshot.get("occupancy_evidence")
    checkin = None
    if observation == "verified" and snapshot.get("listingStable") is True:
        try:
            checkin = date.fromisoformat(snapshot.get("checkin_date") or "")
        except (TypeError, ValueError):
            pass
    if observation in {"closed", "unknown"}:
        missing = entry.rooms if observation == "unknown" else []
        return EntryResult(entry, 0, 0, len(entry.rooms), 0, len(missing),
                           snapshot.get("occupancy_issue") or "예약 상태 미확인", url, [], list(missing), [],
                           occupancy_evidence=observation)
    snapshot, _ = filtered_snapshot(snapshot, snapshot.get("roomRules"))
    candidates = snapshot.get("candidates") or []
    room_cards = snapshot.get("roomCards") or []
    detected_rooms = extract_detected_rooms(snapshot, status_words)
    matches: list[RoomMatch] = []
    matched_ids: list[str] = []
    detail_states = []
    room_type_only = False
    room_keys = [normalize_name(room) for room in entry.rooms if normalize_name(room)]

    for room in entry.rooms:
        room_key = normalize_name(room)
        card, reserved = choose_best_room_card(room_key, room_cards, status_words, room_keys, snapshot.get("roomAliases"))
        if card:
            room_type_only |= card.get("occupancyScope") == "room_type"
            if card.get("detailAvailability") in {"restricted", "conflict"}:
                # The item identity is verified even when it cannot establish a booking.
                matched_ids.append(item_key(card))
                detail_states.append(card["detailAvailability"])
                matches.append(RoomMatch(room, True, False, " / ".join(card.get("detailStatusLabels", []))))
                continue
            if card.get("availabilityState") in {"unknown", "not_operating"}:
                reason = "숙박기간별 예약상태 미확인" if card.get("stayEvidence") else "예약 상태 미확인"
                matches.append(RoomMatch(room, False, False, reason))
                continue
            if card.get("availabilityState") in {"available", "closed"}:
                reserved = card["availabilityState"] == "closed"
            evidence = " ".join((card.get("text") or card.get("title") or "").split())
            matched_ids.append(item_key(card))
            matches.append(RoomMatch(room, True, reserved, evidence[:300], reserved and confirmed_sale(card, checkin)))
            continue

        candidate, reserved = (None, False) if snapshot.get("strictRoomCards") else choose_best_candidate(room_key, candidates, status_words, room_keys)
        if candidate:
            evidence = " ".join((candidate.get("context") or candidate.get("text") or "").split())
            matches.append(RoomMatch(room, True, reserved, evidence[:300]))
        else:
            matches.append(RoomMatch(room, False, False, ""))

    matched = [match for match in matches if match.found]
    reserved = [match for match in matched if match.reserved]
    missing = [match.room_name for match in matches if not match.found]

    matched_count = len(matched)
    db_count = len(entry.rooms)
    if total_mode == "db":
        saved_total = db_count
    elif total_mode == "max":
        saved_total = max(db_count, matched_count)
    else:
        saved_total = matched_count

    if db_count == 0:
        status = "DB 객실 없음"
    elif matched_count == 0:
        status_occurrences = snapshot.get("statusOccurrences") or 0
        missing_state = sum(match.evidence == "예약 상태 미확인" for match in matches)
        if missing_state == db_count:
            status = f"등록 객실 {db_count}개 목록에 표시 · 개별 예약 상태 표시 미확인"
        else:
            status = f"객실명 매칭 실패, DB후보 {len(detected_rooms)}개, 상태문구 {status_occurrences}회 발견"
    elif len(matched_ids) != len(set(matched_ids)):
        status = "같은 화면 상품에 여러 객실명이 매칭됨 · 중복 집계 확인 필요"
    elif missing:
        status = f"일부 매칭 실패 {len(missing)}개, DB후보 {len(detected_rooms)}개"
    else:
        status = "정상"
    if detail_states:
        reasons = []
        for code, label in (("restricted", "운영·예약 제한"), ("conflict", "목록·상세 상태 충돌")):
            count = detail_states.count(code)
            if count:
                reasons.append(f"{label} {count}개")
        detail_reason = "예약 상세 " + " · ".join(reasons)
        status = detail_reason if status == "정상" else f"{status} · {detail_reason}"
        observation = "unknown"
    unknown_stays = sum(m.evidence == "숙박기간별 예약상태 미확인" for m in matches)
    if unknown_stays:
        status += f" · 숙박기간별 예약상태 미확인 {unknown_stays}개"
    raw_observation = None
    if room_type_only and status == "정상":
        status = "객실형 판매상태 확인 · 실물 객실 수 미확인"
        observation = "unknown"
        saved_total = 0
        reserved = []
    if observation == "verified" and status == "정상" and reserved:
        confirmed_count = sum(match.confirmed_sale for match in reserved)
        if confirmed_count != len(reserved):
            raw_observation = {"closed": len(reserved), "total": db_count, "confirmed_sold": confirmed_count}
            status = "예약마감 관측 · 실제 매진 미확인"
    if observation == "verified" and status != "정상":
        observation = "unknown"

    return EntryResult(
        entry=entry,
        reserved_count=len(reserved),
        matched_count=matched_count,
        db_room_count=db_count,
        saved_total=saved_total,
        missing_count=len(missing),
        status=status,
        url=url,
        reserved_rooms=[match.room_name for match in reserved],
        missing_rooms=missing,
        detected_rooms=detected_rooms,
        occupancy_evidence=observation,
        raw_observation=raw_observation,
        occupancy_scope="room_type" if room_type_only else None,
    )


def write_run_log(log_path: Path, results: list[EntryResult]) -> None:
    log_path.parent.mkdir(exist_ok=True)
    with open(log_path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "엑셀행",
                "업체고유번호",
                "대분류",
                "중분류",
                "금액",
                "예약객실수",
                "화면매칭객실수",
                "DB객실수",
                "저장총객실수",
                "누락객실수",
                "상태",
                "URL",
                "예약객실명",
                "누락객실명",
                "네이버감지객실명",
                "DB업데이트",
                OCCUPANCY_EVIDENCE_HEADER,
                "마감관측객실수",
                "마감관측총객실수",
                "확인매진객실수",
            ]
        )
        for result in results:
            has_counts = result.occupancy_evidence not in {"closed", "unknown"}
            raw = result.raw_observation or {}
            writer.writerow(
                [
                    result.entry.excel_row,
                    result.entry.company_id,
                    result.entry.major,
                    result.entry.sheet_title,
                    result.entry.price,
                    result.reserved_count if has_counts else None,
                    result.matched_count,
                    result.db_room_count,
                    result.saved_total if has_counts else None,
                    result.missing_count,
                    result.status,
                    result.url,
                    " | ".join(result.reserved_rooms),
                    " | ".join(result.missing_rooms[:40]),
                    " | ".join(result.detected_rooms[:80]),
                    "Y" if result.db_updated else "",
                    result.occupancy_evidence or "",
                    raw.get("closed"),
                    raw.get("total"),
                    raw.get("confirmed_sold"),
                ]
            )


def db_rooms_changed(result: EntryResult) -> bool:
    return not same_room_list(result.detected_rooms, result.entry.rooms)


def result_needs_db_repair(result: EntryResult) -> bool:
    if result.occupancy_evidence == "closed":
        return False
    return (
        result.missing_count > 0
        or result.matched_count == 0
        or result.status.startswith("오류:")
        or result.status.startswith("분류필요")
    )


def write_db_update_candidates(log_path: Path, results: list[EntryResult]) -> int:
    company_counts = Counter(result.entry.company_id for result in results)
    candidates = [
        result
        for result in results
        if result.detected_rooms
        and (
            result_needs_db_repair(result)
            or (company_counts[result.entry.company_id] == 1 and db_rooms_changed(result))
        )
    ]
    if not candidates:
        return 0

    log_path.parent.mkdir(exist_ok=True)
    with open(log_path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "엑셀행",
                "업체고유번호",
                "대분류",
                "중분류",
                "금액",
                "현재DB객실수",
                "네이버감지객실수",
                "자동업데이트여부",
                "관리메모",
                "현재DB객실명",
                "네이버감지객실명",
            ]
        )
        for result in candidates:
            writer.writerow(
                [
                    result.entry.excel_row,
                    result.entry.company_id,
                    result.entry.major,
                    result.entry.sheet_title,
                    result.entry.price,
                    result.db_room_count,
                    len(result.detected_rooms),
                    "Y" if result.db_updated else "",
                    "같은 업체번호가 여러 행이면 자동으로 섞지 않습니다. DB관리에서 분류해 주세요."
                    if company_counts[result.entry.company_id] > 1
                    else "",
                    " | ".join(result.entry.rooms),
                    " | ".join(result.detected_rooms),
                ]
            )
    return len(candidates)


def update_single_campground_db(
    folder: Path,
    target: str,
    major: str,
    sheet_title: str,
    price: str,
    checkin: date,
    status_words: list[str],
    show_browser: bool,
    wait_seconds: int,
    progress: Callable[[str], None],
) -> tuple[str, int, int]:
    company_id = parse_company_id(target)
    major = major.strip()
    sheet_title = sheet_title.strip()
    if not major:
        major = sheet_title or company_id
    if not sheet_title:
        sheet_title = major
    price = normalize_price(price)

    db_path = folder / DB_FILENAME
    if not db_path.exists():
        raise FileNotFoundError(f"{DB_FILENAME} 파일이 없습니다: {db_path}")

    with BrowserCollector(checkin, status_words, show_browser, wait_seconds, progress) as collector:
        url, snapshot = collector.get_snapshot(company_id)
        if snapshot.get("occupancy_evidence") in {"closed", "unknown"}:
            raise ValueError(snapshot["occupancy_issue"])
        rooms = extract_detected_rooms(snapshot, status_words)

    if not rooms:
        raise ValueError("네이버 화면에서 객실명을 찾지 못했습니다. 날짜를 바꾸거나 브라우저 화면을 확인해 주세요.")

    db_backup_path = backup_db_file(db_path)
    if db_backup_path:
        progress(f"[{log_time()}] DB 파일 백업 완료: {db_backup_path.name}")

    action, row = add_or_update_db_entry(db_path, company_id, major, sheet_title, rooms, price)
    action_text = "추가" if action == "added" else "업데이트"
    progress(f"[{log_time()}] DB {action_text} 완료: {sheet_title} / 금액 {price or '-'} ({len(rooms)}개 객실, {row}행)")

    candidate_path = folder / BACKUP_FOLDERNAME / f"single_db_update_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    candidate_path.parent.mkdir(exist_ok=True)
    with open(candidate_path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        room_headers = [f"세분류_{index}" for index in range(1, len(rooms) + 1)]
        writer.writerow(["업체 고유인덱스번호", "대분류", "중분류(시트명에 반영)", "금액", *room_headers])
        writer.writerow([company_id, major, sheet_title, price, *rooms])

    detail_path = folder / BACKUP_FOLDERNAME / f"single_db_update_detail_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with open(detail_path, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["업체고유번호", "대분류", "중분류", "금액", "객실수", "URL", "객실명"])
        writer.writerow([company_id, major, sheet_title, price, len(rooms), url, " | ".join(rooms)])
    progress(f"[{log_time()}] 추가/업데이트 기록 저장: {candidate_path}")
    return action, row, len(rooms)


@contextmanager
def collection_run_lock(folder: Path):
    lock_path = folder / BACKUP_FOLDERNAME / "booking_collection.lock"
    lock_path.parent.mkdir(exist_ok=True)
    lock_file = open(lock_path, "a+b")
    locked = False
    try:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        try:
            booking_file_lock.acquire(lock_file)
            locked = True
        except OSError as exc:
            raise RuntimeError("다른 예약현황 수집이 이미 실행 중입니다. 기존 수집이 끝난 뒤 다시 실행해 주세요.") from exc

        lock_file.seek(1)
        lock_file.truncate()
        lock_file.write(f"pid={os.getpid()} started={datetime.now().isoformat()}".encode("ascii"))
        lock_file.flush()
        yield
    finally:
        if locked:
            lock_file.seek(0)
            booking_file_lock.release(lock_file)
        lock_file.close()


def run_collection(
    folder: Path,
    checkin: date,
    status_words: list[str],
    total_mode: str,
    db_update_mode: str,
    show_browser: bool,
    wait_seconds: int,
    progress: Callable[[str], None],
    stop_event: threading.Event | None = None,
    result_callback: Callable[[EntryResult], None] | None = None,
    target_excel_rows: set[int] | None = None,
) -> list[EntryResult]:
    with collection_run_lock(folder):
        return _run_collection_impl(
            folder=folder,
            checkin=checkin,
            status_words=status_words,
            total_mode=total_mode,
            db_update_mode=db_update_mode,
            show_browser=show_browser,
            wait_seconds=wait_seconds,
            progress=progress,
            stop_event=stop_event,
            result_callback=result_callback,
            target_excel_rows=target_excel_rows,
        )


def _run_collection_impl(
    folder: Path,
    checkin: date,
    status_words: list[str],
    total_mode: str,
    db_update_mode: str,
    show_browser: bool,
    wait_seconds: int,
    progress: Callable[[str], None],
    stop_event: threading.Event | None = None,
    result_callback: Callable[[EntryResult], None] | None = None,
    target_excel_rows: set[int] | None = None,
) -> list[EntryResult]:
    db_path = folder / DB_FILENAME
    result_path = folder / RESULT_FILENAME
    all_entries = load_db(db_path)
    catalog_path = folder / BACKUP_FOLDERNAME / "통합관리" / "catalog.json"
    if catalog_path.exists():
        from booking_store import collectible_entries, read_json
        all_entries = collectible_entries(all_entries, read_json(catalog_path, {}))
    if target_excel_rows is not None:
        entries = [entry for entry in all_entries if entry.excel_row in target_excel_rows]
    else:
        entries = all_entries
    if not entries:
        progress(f"[{log_time()}] 수집할 활성 항목이 없습니다.")
        return []
    company_counts = Counter(entry.company_id for entry in all_entries)
    entries_by_company: dict[str, list[DbEntry]] = {}
    for entry in all_entries:
        entries_by_company.setdefault(entry.company_id, []).append(entry)
    assert_result_writable(result_path)
    backup_path = backup_result_file(result_path)

    if backup_path:
        progress(f"[{log_time()}] 결과 파일 백업 완료: {backup_path.name}")
    if target_excel_rows:
        progress(f"[{log_time()}] DB {len(all_entries)}개 행 중 문제 항목 {len(entries)}개만 재수집")
    else:
        progress(f"[{log_time()}] DB {len(entries)}개 행 로드 완료")

    wb = load_workbook(result_path)
    results: list[EntryResult] = []

    with BrowserCollector(checkin, status_words, show_browser, wait_seconds, progress) as collector:
        for index, entry in enumerate(entries, start=1):
            if stop_event and stop_event.is_set():
                progress(f"[{log_time()}] 사용자가 중지했습니다.")
                break
            if not entry.rooms:
                progress(f"[{log_time()}] {entry.excel_row}행 {entry.sheet_title}: 객실명 없음, 건너뜀")
                continue

            try:
                url, snapshot = collector.get_snapshot(entry.company_id)
                result = analyze_entry_snapshot(entry, snapshot, status_words, total_mode, url)
                if company_counts[entry.company_id] > 1 and result.detected_rooms and result_has_full_detected_copy(result):
                    result.status = (
                        f"분류필요: {entry_product_type(entry)} 행이 네이버 전체객실 {len(result.detected_rooms)}개를 모두 들고 있습니다. "
                        "같은 업체 자동분리 또는 DB관리에서 나눠 주세요"
                    )
                elif company_counts[entry.company_id] > 1 and result_needs_db_repair(result) and result.detected_rooms:
                    result.status = (
                        f"분류필요: 같은 업체번호가 {company_counts[entry.company_id]}개 행에 있음, "
                        f"DB관리에서 {entry_product_type(entry)} 객실만 나눠 주세요"
                    )
                if result.status != "정상" and result.occupancy_evidence != "closed":
                    result.occupancy_evidence = "unknown"
                if write_result_row(wb, result, checkin):
                    wb.save(result_path)
                results.append(result)
                if result_callback:
                    result_callback(result)
                progress(
                    f"[{log_time()}] {index}/{len(entries)} {entry.sheet_title}: "
                    f"{result.reserved_count}/{result.saved_total} (금액 {entry.price or '-'}) "
                    f"(매칭 {result.matched_count}, DB {result.db_room_count}) - {result.status}"
                )
            except Exception as exc:
                result = EntryResult(
                    entry=entry,
                    reserved_count=0,
                    matched_count=0,
                    db_room_count=len(entry.rooms),
                    saved_total=0,
                    missing_count=len(entry.rooms),
                    status=f"오류: {exc}",
                    url=build_naver_room_url(entry.company_id, checkin),
                    reserved_rooms=[],
                    missing_rooms=entry.rooms,
                    detected_rooms=[],
                    occupancy_evidence="unknown",
                )
                write_result_row(wb, result, checkin)
                results.append(result)
                if result_callback:
                    result_callback(result)
                progress(f"[{log_time()}] {entry.sheet_title}: 오류 - {exc}")

    db_updates: dict[int, list[str]] = {}
    if db_update_mode in {"auto-safe", "auto-all"}:
        for company_id, group_entries in entries_by_company.items():
            if len(group_entries) < 2:
                continue
            group_results = [result for result in results if result.entry.company_id == company_id and result.detected_rooms]
            if not group_results:
                continue
            if not any(result.status.startswith("분류필요") for result in group_results):
                continue
            detected_rooms = max((result.detected_rooms for result in group_results), key=len)
            split_updates, split_note = split_rooms_by_product_type(group_entries, detected_rooms)
            if split_updates:
                db_updates.update(split_updates)
                for result in group_results:
                    if result.entry.excel_row in split_updates:
                        result.db_updated = True
                        result.status = f"{result.status} - 자동분리 적용"
                progress(f"[{log_time()}] 같은 업체 자동분리: {company_id} - {split_note}")
            else:
                progress(f"[{log_time()}] 자동분리 보류: {company_id} - {split_note}")

        for result in results:
            unique_company = company_counts[result.entry.company_id] == 1
            changed = db_rooms_changed(result)
            if result.entry.excel_row in db_updates:
                continue
            if unique_company and result.detected_rooms and changed:
                db_updates[result.entry.excel_row] = result.detected_rooms
                result.db_updated = True
            elif not unique_company and result.detected_rooms and changed and result_needs_db_repair(result):
                progress(
                    f"[{log_time()}] 자동보류: {result.entry.sheet_title}은 같은 업체번호가 여러 행이라 "
                    "일반/글램핑이 섞이지 않도록 DB관리에서 분류해 주세요."
                )

        if db_updates:
            db_backup_path = backup_db_file(db_path)
            if db_backup_path:
                progress(f"[{log_time()}] DB 파일 백업 완료: {db_backup_path.name}")
            updated_count = write_db_rooms(db_path, db_updates)
            mode_text = "전체 자동" if db_update_mode == "auto-all" else "안전 자동"
            progress(f"[{log_time()}] DB {mode_text} 업데이트 완료: {updated_count}개 행")
        else:
            progress(f"[{log_time()}] DB 자동 업데이트 대상 없음")

    log_path = folder / BACKUP_FOLDERNAME / f"booking_run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    write_run_log(log_path, results)
    progress(f"[{log_time()}] 상세 로그 저장: {log_path}")
    if db_update_mode in {"candidates", "auto-safe", "auto-all"}:
        candidate_path = folder / BACKUP_FOLDERNAME / f"db_update_candidates_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        candidate_count = write_db_update_candidates(candidate_path, results)
        if candidate_count:
            progress(f"[{log_time()}] DB 업데이트 후보 저장: {candidate_path}")
    write_status_sheet(wb, load_db(db_path))
    wb.save(result_path)
    progress(f"[{log_time()}] 예약현황 현황 시트 업데이트 완료")
    return results


def run_collection_until_normal(
    folder: Path,
    checkin: date,
    status_words: list[str],
    total_mode: str,
    show_browser: bool,
    wait_seconds: int,
    progress: Callable[[str], None],
    stop_event: threading.Event | None = None,
    max_rounds: int = 5,
    result_callback: Callable[[int, EntryResult], None] | None = None,
    initial_target_rows: set[int] | None = None,
) -> list[EntryResult]:
    max_rounds = max(1, int(max_rounds))
    merged_results: dict[int, EntryResult] = {}
    target_rows: set[int] | None = set(initial_target_rows) if initial_target_rows else None

    for round_index in range(1, max_rounds + 1):
        if stop_event and stop_event.is_set():
            progress(f"[{log_time()}] 자동 일괄 보정 중지")
            break

        if target_rows:
            progress(f"[{log_time()}] 자동 일괄 보정 {round_index}/{max_rounds}회차 시작 - 문제 항목 {len(target_rows)}개만 재수집")
        else:
            progress(f"[{log_time()}] 자동 일괄 보정 {round_index}/{max_rounds}회차 시작 - 전체 수집")

        round_results = run_collection(
            folder=folder,
            checkin=checkin,
            status_words=status_words,
            total_mode=total_mode,
            db_update_mode="auto-all",
            show_browser=show_browser,
            wait_seconds=wait_seconds,
            progress=progress,
            stop_event=stop_event,
            result_callback=(lambda result, round_no=round_index: result_callback(round_no, result))
            if result_callback
            else None,
            target_excel_rows=target_rows,
        )

        for result in round_results:
            merged_results[result.entry.excel_row] = result

        issues = [result for result in merged_results.values() if result_needs_db_repair(result)]
        round_issues = [result for result in round_results if result_needs_db_repair(result)]
        updated = [result for result in round_results if result.db_updated]

        if not issues:
            progress(f"[{log_time()}] 모든 항목 정상 확인")
            break

        progress(
            f"[{log_time()}] 정상 아님: 전체 {len(issues)}개, "
            f"이번 회차 문제 {len(round_issues)}개, DB 자동수정 {len(updated)}개"
        )

        if not updated:
            progress(f"[{log_time()}] 더 이상 자동수정할 DB후보가 없어 반복을 멈춥니다.")
            break

        target_rows = {result.entry.excel_row for result in issues}
        if round_index < max_rounds:
            progress(f"[{log_time()}] 수정된 DB로 문제 항목 {len(target_rows)}개만 다시 수집합니다.")
        else:
            progress(f"[{log_time()}] 최대 반복 횟수에 도달했습니다.")

    return [merged_results[row] for row in sorted(merged_results)]


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--folder", default=DEFAULT_FOLDER, help="객실_DB.xlsx와 예약현황_Result.xlsx가 있는 폴더")
    parser.add_argument("--date", default=None, help="체크인 날짜. 예: 2026-05-24")
    parser.add_argument("--status-words", default=DEFAULT_STATUS_WORDS, help="예약 완료로 볼 문구. 쉼표로 구분")
    parser.add_argument(
        "--total-mode",
        choices=["matched", "db", "max"],
        default="matched",
        help="결과 파일의 총 객실수 기준: matched=화면매칭, db=DB, max=둘 중 큰 값",
    )
    parser.add_argument(
        "--db-update-mode",
        choices=["off", "candidates", "auto-safe", "auto-all"],
        default="candidates",
        help="DB 보정: off=안함, candidates=후보 저장, auto-safe/auto-all=단일 업체번호 자동 반영",
    )
    parser.add_argument("--update-db-target", help="DB에 추가/업데이트할 네이버 링크 또는 업체 고유번호")
    parser.add_argument("--update-db-major", default="", help="신규/특정 캠핑장 대분류")
    parser.add_argument("--update-db-sheet-title", default="", help="신규/특정 캠핑장 중분류/시트명")
    parser.add_argument("--update-db-price", default="", help="금액. 예: 50000 또는 50,000")
    parser.add_argument("--headless", action="store_true", help="브라우저를 화면에 보이지 않게 실행")
    parser.add_argument("--wait-seconds", type=int, default=25)
    parser.add_argument("--auto-repair-rounds", type=int, default=0, help="전체 수집 후 DB 일괄 보정/재수집 반복 횟수")
    parser.add_argument("--gui", action="store_true", help="GUI로 실행")
    args = parser.parse_args(argv)

    if args.gui:
        return gui_main()

    folder = ensure_folder(args.folder)
    checkin = parse_date(args.date)
    status_words = normalize_words(args.status_words)

    if args.update_db_target:
        update_single_campground_db(
            folder=folder,
            target=args.update_db_target,
            major=args.update_db_major,
            sheet_title=args.update_db_sheet_title,
            price=args.update_db_price,
            checkin=checkin,
            status_words=status_words,
            show_browser=not args.headless,
            wait_seconds=args.wait_seconds,
            progress=print,
        )
        return 0

    if args.auto_repair_rounds:
        run_collection_until_normal(
            folder=folder,
            checkin=checkin,
            status_words=status_words,
            total_mode=args.total_mode,
            show_browser=not args.headless,
            wait_seconds=args.wait_seconds,
            progress=print,
            max_rounds=args.auto_repair_rounds,
        )
    else:
        run_collection(
            folder=folder,
            checkin=checkin,
            status_words=status_words,
            total_mode=args.total_mode,
            db_update_mode=args.db_update_mode,
            show_browser=not args.headless,
            wait_seconds=args.wait_seconds,
            progress=print,
        )
    return 0


def gui_main() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    class BookingApp(tk.Tk):
        def __init__(self) -> None:
            super().__init__()
            self.title(APP_TITLE)
            self.geometry("1180x760")
            self.minsize(1040, 680)
            self.stop_event = threading.Event()
            self.worker: threading.Thread | None = None

            self.folder_var = tk.StringVar(value=DEFAULT_FOLDER)
            self.date_var = tk.StringVar(value=date.today().strftime("%Y-%m-%d"))
            self.status_var = tk.StringVar(value=DEFAULT_STATUS_WORDS)
            self.total_mode_var = tk.StringVar(value="matched")
            self.db_update_mode_var = tk.StringVar(value="candidates")
            self.show_browser_var = tk.BooleanVar(value=True)
            self.wait_var = tk.IntVar(value=25)
            self.auto_batch_repair_var = tk.BooleanVar(value=False)
            self.auto_batch_rounds_var = tk.IntVar(value=5)
            self.new_target_var = tk.StringVar(value="")
            self.new_major_var = tk.StringVar(value="")
            self.new_sheet_title_var = tk.StringVar(value="")
            self.new_price_var = tk.StringVar(value="")
            self.rerun_after_db_update_var = tk.BooleanVar(value=False)
            self.summary_var = tk.StringVar(value="수집 전")
            self.db_status_var = tk.StringVar(value="")
            self.db_search_var = tk.StringVar(value="")
            self.edit_row_var = tk.StringVar(value="")
            self.edit_company_var = tk.StringVar(value="")
            self.edit_major_var = tk.StringVar(value="")
            self.edit_sheet_var = tk.StringVar(value="")
            self.edit_price_var = tk.StringVar(value="")
            self.db_entries_by_row: dict[int, DbEntry] = {}
            self.status_rows_by_iid: dict[str, dict[str, object]] = {}
            self.last_issue_rows: set[int] = set()

            self._build_ui()

        def _build_ui(self) -> None:
            outer = ttk.Frame(self, padding=14)
            outer.pack(fill="both", expand=True)

            title = ttk.Label(outer, text=APP_TITLE, font=("Malgun Gothic", 16, "bold"))
            title.pack(anchor="w", pady=(0, 10))

            form = ttk.Frame(outer)
            form.pack(fill="x")
            form.columnconfigure(1, weight=1)

            ttk.Label(form, text="프로그램 폴더").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
            ttk.Entry(form, textvariable=self.folder_var).grid(row=0, column=1, sticky="ew", pady=4)
            ttk.Button(form, text="찾기", command=self.browse_folder).grid(row=0, column=2, padx=(8, 0), pady=4)

            ttk.Label(form, text="체크인 날짜").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
            ttk.Entry(form, textvariable=self.date_var, width=16).grid(row=1, column=1, sticky="w", pady=4)

            ttk.Label(form, text="예약 완료 문구").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
            ttk.Entry(form, textvariable=self.status_var).grid(row=2, column=1, columnspan=2, sticky="ew", pady=4)

            ttk.Label(form, text="총 객실수 기준").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
            total_mode = ttk.Combobox(
                form,
                textvariable=self.total_mode_var,
                state="readonly",
                width=28,
                values=[
                    "matched",
                    "db",
                    "max",
                ],
            )
            total_mode.grid(row=3, column=1, sticky="w", pady=4)
            ttk.Label(form, text="matched=기존 방식, db=DB 기준, max=둘 중 큰 값").grid(
                row=3, column=2, sticky="w", padx=(8, 0), pady=4
            )

            ttk.Label(form, text="DB 객실명 보정").grid(row=4, column=0, sticky="w", padx=(0, 8), pady=4)
            db_update_mode = ttk.Combobox(
                form,
                textvariable=self.db_update_mode_var,
                state="readonly",
                width=28,
                values=[
                    "candidates",
                    "auto-safe",
                    "auto-all",
                    "off",
                ],
            )
            db_update_mode.grid(row=4, column=1, sticky="w", pady=4)
            ttk.Label(form, text="auto는 단일 업체번호만 자동 반영, 혼합업체는 DB관리에서 분류").grid(
                row=4, column=2, sticky="w", padx=(8, 0), pady=4
            )

            options = ttk.Frame(outer)
            options.pack(fill="x", pady=(8, 6))
            ttk.Checkbutton(options, text="브라우저 화면 표시", variable=self.show_browser_var).pack(side="left")
            ttk.Label(options, text="대기시간").pack(side="left", padx=(18, 4))
            ttk.Spinbox(options, from_=5, to=90, width=6, textvariable=self.wait_var).pack(side="left")
            ttk.Label(options, text="초").pack(side="left", padx=(4, 0))
            ttk.Checkbutton(
                options,
                text="매칭실패 전체 일괄수정 후 정상까지 재수집",
                variable=self.auto_batch_repair_var,
            ).pack(side="left", padx=(18, 4))
            ttk.Label(options, text="최대").pack(side="left")
            ttk.Spinbox(options, from_=1, to=10, width=4, textvariable=self.auto_batch_rounds_var).pack(side="left", padx=(4, 2))
            ttk.Label(options, text="회").pack(side="left")

            db_frame = ttk.LabelFrame(outer, text="신규/특정 캠핑장 DB 추가 또는 업데이트", padding=10)
            db_frame.pack(fill="x", pady=(4, 10))
            db_frame.columnconfigure(1, weight=1)
            db_frame.columnconfigure(3, weight=1)

            ttk.Label(db_frame, text="네이버 링크/업체번호").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
            ttk.Entry(db_frame, textvariable=self.new_target_var).grid(row=0, column=1, columnspan=3, sticky="ew", pady=3)
            ttk.Label(db_frame, text="대분류").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
            ttk.Entry(db_frame, textvariable=self.new_major_var).grid(row=1, column=1, sticky="ew", pady=3)
            ttk.Label(db_frame, text="중분류/시트명").grid(row=1, column=2, sticky="w", padx=(12, 8), pady=3)
            ttk.Entry(db_frame, textvariable=self.new_sheet_title_var).grid(row=1, column=3, sticky="ew", pady=3)
            ttk.Label(db_frame, text="금액").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
            ttk.Entry(db_frame, textvariable=self.new_price_var, width=18).grid(row=2, column=1, sticky="w", pady=3)
            self.db_update_btn = ttk.Button(db_frame, text="DB 추가/업데이트", command=self.start_single_db_update)
            self.db_update_btn.grid(row=0, column=4, rowspan=3, sticky="ns", padx=(10, 0), pady=3)
            ttk.Checkbutton(db_frame, text="DB 수정 후 수정한 항목만 재수집", variable=self.rerun_after_db_update_var).grid(
                row=2, column=2, columnspan=2, sticky="w", pady=(6, 0)
            )

            buttons = ttk.Frame(outer)
            buttons.pack(fill="x", pady=(4, 10))
            self.start_btn = ttk.Button(buttons, text="수집 시작", command=self.start)
            self.start_btn.pack(side="left")
            self.stop_btn = ttk.Button(buttons, text="중지", command=self.stop, state="disabled")
            self.stop_btn.pack(side="left", padx=(8, 0))
            self.issue_rerun_btn = ttk.Button(buttons, text="알림항목 재검색/반영", command=self.rerun_issue_rows)
            self.issue_rerun_btn.pack(side="left", padx=(8, 0))
            ttk.Button(buttons, text="로그 지우기", command=lambda: self.log_text.delete("1.0", "end")).pack(
                side="left", padx=(8, 0)
            )

            self.progress = ttk.Progressbar(outer, mode="indeterminate")
            self.progress.pack(fill="x", pady=(0, 8))

            ttk.Label(outer, textvariable=self.summary_var, font=("Malgun Gothic", 10, "bold")).pack(
                fill="x", pady=(0, 6)
            )

            self.notebook = ttk.Notebook(outer)
            self.notebook.pack(fill="both", expand=True)

            log_tab = ttk.Frame(self.notebook, padding=8)
            result_tab = ttk.Frame(self.notebook, padding=8)
            status_tab = ttk.Frame(self.notebook, padding=8)
            db_tab = ttk.Frame(self.notebook, padding=8)
            self.notebook.add(log_tab, text="수집 로그")
            self.notebook.add(result_tab, text="수집 결과")
            self.notebook.add(status_tab, text="현황")
            self.notebook.add(db_tab, text="객실DB 관리")
            self.status_tab = status_tab
            self.db_tab = db_tab

            self.log_text = tk.Text(log_tab, height=20, wrap="word", font=("Malgun Gothic", 10))
            self.log_text.pack(fill="both", expand=True)
            self._build_result_tab(result_tab)
            self._build_status_tab(status_tab)
            self._build_db_tab(db_tab)

            self.log("기존 폴더를 선택한 뒤 수집 시작을 누르세요.")
            self.log("필요 파일: 객실_DB.xlsx, 예약현황_Result.xlsx")
            self.log("매칭 실패가 있으면 백업 폴더에 DB 업데이트 후보 CSV가 저장됩니다.")
            self.refresh_db_tree()
            self.refresh_status_tree()

        def _build_result_tab(self, parent) -> None:
            parent.rowconfigure(0, weight=1)
            parent.columnconfigure(0, weight=1)
            columns = (
                "round",
                "row",
                "company",
                "major",
                "sheet",
                "price",
                "reserved",
                "matched",
                "missing",
                "status",
            )
            self.result_tree = ttk.Treeview(parent, columns=columns, show="headings", height=14)
            headings = {
                "round": "회차",
                "row": "DB행",
                "company": "고유인덱스",
                "major": "대분류",
                "sheet": "중분류",
                "price": "금액",
                "reserved": "예약/총",
                "matched": "매칭/DB",
                "missing": "누락",
                "status": "결과",
            }
            widths = {
                "round": 50,
                "row": 60,
                "company": 100,
                "major": 120,
                "sheet": 160,
                "price": 90,
                "reserved": 80,
                "matched": 80,
                "missing": 60,
                "status": 360,
            }
            for column in columns:
                self.result_tree.heading(column, text=headings[column])
                self.result_tree.column(column, width=widths[column], anchor="center" if column in {"round", "row", "reserved", "matched", "missing"} else "w")
            result_scroll = ttk.Scrollbar(parent, orient="vertical", command=self.result_tree.yview)
            self.result_tree.configure(yscrollcommand=result_scroll.set)
            self.result_tree.grid(row=0, column=0, sticky="nsew")
            result_scroll.grid(row=0, column=1, sticky="ns")
            self.result_tree.bind("<Double-1>", self.load_result_selection_into_db_editor)

        def _build_status_tab(self, parent) -> None:
            parent.rowconfigure(1, weight=1)
            parent.columnconfigure(0, weight=2)
            parent.columnconfigure(1, weight=3)

            toolbar = ttk.Frame(parent)
            toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
            ttk.Button(toolbar, text="현황 새로고침", command=self.refresh_status_tree).pack(side="left")
            ttk.Label(toolbar, text="DB없음은 결과파일에는 남아 있지만 현재 객실DB에는 없는 옛 시트입니다.").pack(
                side="left", padx=(10, 0)
            )

            columns = ("state", "row", "company", "major", "sheet", "price", "latest", "reserved", "rate", "revenue")
            self.status_tree = ttk.Treeview(parent, columns=columns, show="headings", height=16)
            headings = {
                "state": "상태",
                "row": "DB행",
                "company": "고유인덱스",
                "major": "대분류",
                "sheet": "중분류",
                "price": "금액",
                "latest": "최근일자",
                "reserved": "예약/총",
                "rate": "가동률",
                "revenue": "추정매출",
            }
            widths = {
                "state": 70,
                "row": 55,
                "company": 95,
                "major": 120,
                "sheet": 160,
                "price": 85,
                "latest": 90,
                "reserved": 70,
                "rate": 70,
                "revenue": 95,
            }
            for column in columns:
                self.status_tree.heading(column, text=headings[column])
                self.status_tree.column(column, width=widths[column], anchor="center" if column in {"state", "row", "latest", "reserved", "rate"} else "w")
            status_scroll = ttk.Scrollbar(parent, orient="vertical", command=self.status_tree.yview)
            self.status_tree.configure(yscrollcommand=status_scroll.set)
            self.status_tree.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
            status_scroll.grid(row=1, column=0, sticky="nse", padx=(0, 8))
            self.status_tree.bind("<<TreeviewSelect>>", self.load_selected_status_history)
            self.status_tree.bind("<Double-1>", self.load_status_selection_into_db_editor)

            history_frame = ttk.LabelFrame(parent, text="날짜별 현황", padding=8)
            history_frame.grid(row=1, column=1, sticky="nsew")
            history_frame.rowconfigure(0, weight=1)
            history_frame.columnconfigure(0, weight=1)
            history_columns = ("date", "reserved", "total", "rate", "price", "revenue")
            self.history_tree = ttk.Treeview(history_frame, columns=history_columns, show="headings", height=16)
            history_headings = {
                "date": "일자",
                "reserved": "예약",
                "total": "총객실",
                "rate": "가동률",
                "price": "금액",
                "revenue": "추정매출",
            }
            history_widths = {"date": 100, "reserved": 60, "total": 60, "rate": 70, "price": 90, "revenue": 110}
            for column in history_columns:
                self.history_tree.heading(column, text=history_headings[column])
                self.history_tree.column(column, width=history_widths[column], anchor="center")
            history_scroll = ttk.Scrollbar(history_frame, orient="vertical", command=self.history_tree.yview)
            self.history_tree.configure(yscrollcommand=history_scroll.set)
            self.history_tree.grid(row=0, column=0, sticky="nsew")
            history_scroll.grid(row=0, column=1, sticky="ns")

        def _build_db_tab(self, parent) -> None:
            parent.rowconfigure(1, weight=1)
            parent.columnconfigure(0, weight=1)
            parent.columnconfigure(1, weight=1)

            toolbar = ttk.Frame(parent)
            toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
            ttk.Label(toolbar, text="검색").pack(side="left")
            ttk.Entry(toolbar, textvariable=self.db_search_var, width=28).pack(side="left", padx=(6, 4))
            ttk.Button(toolbar, text="새로고침", command=self.refresh_db_tree).pack(side="left", padx=(4, 0))
            ttk.Button(toolbar, text="복사하여 추가", command=self.copy_selected_db_entry).pack(side="left", padx=(4, 0))
            ttk.Button(toolbar, text="선택 삭제", command=self.delete_selected_db_entry).pack(side="left", padx=(4, 0))
            ttk.Label(toolbar, textvariable=self.db_status_var).pack(side="right")

            columns = ("row", "company", "major", "sheet", "price", "rooms")
            self.db_tree = ttk.Treeview(parent, columns=columns, show="headings", height=16)
            headings = {
                "row": "DB행",
                "company": "고유인덱스",
                "major": "대분류",
                "sheet": "중분류/시트명",
                "price": "금액",
                "rooms": "객실수",
            }
            widths = {"row": 55, "company": 110, "major": 130, "sheet": 180, "price": 90, "rooms": 65}
            for column in columns:
                self.db_tree.heading(column, text=headings[column])
                self.db_tree.column(column, width=widths[column], anchor="center" if column in {"row", "rooms"} else "w")
            db_scroll = ttk.Scrollbar(parent, orient="vertical", command=self.db_tree.yview)
            self.db_tree.configure(yscrollcommand=db_scroll.set)
            self.db_tree.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
            db_scroll.grid(row=1, column=0, sticky="nse", padx=(0, 8))
            self.db_tree.bind("<<TreeviewSelect>>", self.on_db_select)

            editor = ttk.LabelFrame(parent, text="선택한 DB 행 수정", padding=10)
            editor.grid(row=1, column=1, sticky="nsew")
            editor.columnconfigure(1, weight=1)
            editor.rowconfigure(5, weight=1)

            ttk.Label(editor, text="DB행").grid(row=0, column=0, sticky="w", pady=3)
            ttk.Entry(editor, textvariable=self.edit_row_var, width=12, state="readonly").grid(row=0, column=1, sticky="w", pady=3)
            ttk.Label(editor, text="고유인덱스").grid(row=1, column=0, sticky="w", pady=3)
            ttk.Entry(editor, textvariable=self.edit_company_var).grid(row=1, column=1, sticky="ew", pady=3)
            ttk.Label(editor, text="대분류").grid(row=2, column=0, sticky="w", pady=3)
            ttk.Entry(editor, textvariable=self.edit_major_var).grid(row=2, column=1, sticky="ew", pady=3)
            ttk.Label(editor, text="중분류/시트명").grid(row=3, column=0, sticky="w", pady=3)
            ttk.Entry(editor, textvariable=self.edit_sheet_var).grid(row=3, column=1, sticky="ew", pady=3)
            ttk.Label(editor, text="금액").grid(row=4, column=0, sticky="w", pady=3)
            ttk.Entry(editor, textvariable=self.edit_price_var, width=18).grid(row=4, column=1, sticky="w", pady=3)
            ttk.Label(editor, text="세분류/객실명").grid(row=5, column=0, sticky="nw", pady=3)
            self.room_text = tk.Text(editor, height=14, wrap="word", font=("Malgun Gothic", 10))
            self.room_text.grid(row=5, column=1, sticky="nsew", pady=3)
            room_scroll = ttk.Scrollbar(editor, orient="vertical", command=self.room_text.yview)
            self.room_text.configure(yscrollcommand=room_scroll.set)
            room_scroll.grid(row=5, column=2, sticky="ns", pady=3)

            edit_buttons = ttk.Frame(editor)
            edit_buttons.grid(row=6, column=1, sticky="ew", pady=(8, 0))
            ttk.Button(edit_buttons, text="저장", command=self.save_selected_db_entry).pack(side="left")
            ttk.Button(
                edit_buttons,
                text="저장 후 이 항목 재수집",
                command=lambda: self.save_selected_db_entry(rerun=True),
            ).pack(side="left", padx=(6, 0))
            ttk.Button(edit_buttons, text="네이버 객실 불러오기", command=self.load_rooms_from_naver_to_editor).pack(
                side="left", padx=(6, 0)
            )
            ttk.Button(edit_buttons, text="같은 업체 자동분리", command=self.auto_split_company_rooms).pack(
                side="left", padx=(6, 0)
            )

        def browse_folder(self) -> None:
            folder = filedialog.askdirectory(initialdir=self.folder_var.get() or DEFAULT_FOLDER)
            if folder:
                self.folder_var.set(folder)
                self.refresh_db_tree()
                self.refresh_status_tree()

        def log(self, message: str) -> None:
            self.log_text.insert("end", message + "\n")
            self.log_text.see("end")
            self.update_idletasks()

        def money_display(self, value: object) -> str:
            return format_price_text(value)

        def rate_display(self, value: object) -> str:
            if value in (None, ""):
                return ""
            try:
                return f"{float(value) * 100:.1f}%"
            except (TypeError, ValueError):
                return str(value)

        def clear_result_table(self) -> None:
            for item in self.result_tree.get_children():
                self.result_tree.delete(item)
            self.summary_var.set("수집 중")

        def add_result_row(self, round_no: int, result: EntryResult) -> None:
            status_label = "정상" if result.status == "정상" else "수정필요"
            self.result_tree.insert(
                "",
                "end",
                values=(
                    round_no,
                    result.entry.excel_row,
                    result.entry.company_id,
                    result.entry.major,
                    result.entry.sheet_title,
                    result.entry.price,
                    f"{result.reserved_count}/{result.saved_total}",
                    f"{result.matched_count}/{result.db_room_count}",
                    result.missing_count,
                    f"{status_label} - {result.status}",
                ),
            )

        def refresh_status_tree(self) -> None:
            try:
                folder = ensure_folder(self.folder_var.get())
                rows = read_status_rows(folder)
            except Exception as exc:
                for item in self.status_tree.get_children():
                    self.status_tree.delete(item)
                for item in self.history_tree.get_children():
                    self.history_tree.delete(item)
                self.status_rows_by_iid = {}
                self.summary_var.set(f"현황 읽기 실패: {exc}")
                return

            self.status_rows_by_iid = {}
            for item in self.status_tree.get_children():
                self.status_tree.delete(item)
            for item in self.history_tree.get_children():
                self.history_tree.delete(item)

            for index, row in enumerate(rows, start=1):
                entry = row.get("entry")
                latest = row.get("latest") or {}
                sheet = str(row.get("sheet") or "")
                reserved = safe_int(latest.get("reserved")) if latest else 0
                total = safe_int(latest.get("total")) if latest else (len(entry.rooms) if entry else 0)
                rate = calc_rate(reserved, total)
                price = entry.price if entry else latest.get("price", "")
                revenue = reserved * parse_price_amount(price) if parse_price_amount(price) is not None else latest.get("revenue", "")
                iid = f"status{index}"
                self.status_rows_by_iid[iid] = row
                self.status_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(
                        row.get("state", ""),
                        entry.excel_row if entry else "",
                        entry.company_id if entry else "",
                        entry.major if entry else "",
                        sheet,
                        self.money_display(price),
                        latest.get("date_text", "") if latest else "",
                        f"{reserved}/{total}" if latest else f"-/{total}" if total else "",
                        self.rate_display(rate),
                        self.money_display(revenue),
                    ),
                )

        def load_selected_status_history(self, _event=None) -> None:
            selected = self.status_tree.selection()
            if not selected:
                return
            row = self.status_rows_by_iid.get(selected[0])
            if not row:
                return
            sheet = str(row.get("sheet") or "")
            try:
                folder = ensure_folder(self.folder_var.get())
                history = read_result_history(folder, sheet)
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            for item in self.history_tree.get_children():
                self.history_tree.delete(item)
            for item in history:
                self.history_tree.insert(
                    "",
                    "end",
                    values=(
                        item.get("date_text", ""),
                        item.get("reserved", ""),
                        item.get("total", ""),
                        self.rate_display(item.get("rate")),
                        self.money_display(item.get("price")),
                        self.money_display(item.get("revenue")),
                    ),
                )

        def load_status_selection_into_db_editor(self, _event=None) -> None:
            selected = self.status_tree.selection()
            if not selected:
                return
            row = self.status_rows_by_iid.get(selected[0])
            entry = row.get("entry") if row else None
            if entry:
                self.load_entry_to_editor(entry)

        def refresh_db_tree(self) -> None:
            try:
                folder = ensure_folder(self.folder_var.get())
                entries = load_db(folder / DB_FILENAME)
            except Exception as exc:
                self.db_status_var.set(f"DB 읽기 실패: {exc}")
                return

            self.db_entries_by_row = {entry.excel_row: entry for entry in entries}
            search_key = normalize_name(self.db_search_var.get()).lower()
            for item in self.db_tree.get_children():
                self.db_tree.delete(item)
            for entry in entries:
                haystack = normalize_name(
                    f"{entry.company_id} {entry.major} {entry.sheet_title} {entry.price} {' '.join(entry.rooms[:8])}"
                ).lower()
                if search_key and search_key not in haystack:
                    continue
                self.db_tree.insert(
                    "",
                    "end",
                    iid=str(entry.excel_row),
                    values=(
                        entry.excel_row,
                        entry.company_id,
                        entry.major,
                        entry.sheet_title,
                        entry.price,
                        len(entry.rooms),
                    ),
                )
            self.db_status_var.set(f"DB {len(entries)}개 행")

        def select_db_row(self, row_text: str) -> None:
            if row_text in self.db_tree.get_children():
                self.db_tree.selection_set(row_text)
                self.db_tree.see(row_text)
                self.on_db_select()

        def on_db_select(self, _event=None) -> None:
            selected = self.db_tree.selection()
            if not selected:
                return
            entry = self.db_entries_by_row.get(int(selected[0]))
            if not entry:
                return
            self.load_entry_to_editor(entry)

        def load_entry_to_editor(self, entry: DbEntry) -> None:
            self.edit_row_var.set(str(entry.excel_row))
            self.edit_company_var.set(entry.company_id)
            self.edit_major_var.set(entry.major)
            self.edit_sheet_var.set(entry.sheet_title)
            self.edit_price_var.set(entry.price)
            self.room_text.delete("1.0", "end")
            self.room_text.insert("1.0", "\n".join(entry.rooms))
            self.notebook.select(self.db_tab)

        def load_result_selection_into_db_editor(self, _event=None) -> None:
            selected = self.result_tree.selection()
            if not selected:
                return
            values = self.result_tree.item(selected[0], "values")
            if len(values) < 2:
                return
            try:
                row_idx = int(values[1])
            except ValueError:
                return
            entry = self.db_entries_by_row.get(row_idx)
            if not entry:
                self.refresh_db_tree()
                entry = self.db_entries_by_row.get(row_idx)
            if entry:
                self.load_entry_to_editor(entry)

        def new_db_entry(self) -> None:
            self.edit_row_var.set("")
            self.edit_company_var.set("")
            self.edit_major_var.set("")
            self.edit_sheet_var.set("")
            self.edit_price_var.set("")
            self.room_text.delete("1.0", "end")
            self.notebook.select(self.db_tab)

        def copy_selected_db_entry(self) -> None:
            selected = self.db_tree.selection()
            if not selected:
                messagebox.showwarning(APP_TITLE, "복사할 DB 행을 선택해 주세요.")
                return
            entry = self.db_entries_by_row.get(int(selected[0]))
            if not entry:
                return
            self.edit_row_var.set("")
            self.edit_company_var.set(entry.company_id)
            self.edit_major_var.set(entry.major)
            self.edit_sheet_var.set(f"{entry.sheet_title}_복사")
            self.edit_price_var.set(entry.price)
            self.room_text.delete("1.0", "end")
            self.room_text.insert("1.0", "\n".join(entry.rooms))
            self.notebook.select(self.db_tab)
            self.log(f"[{log_time()}] {entry.sheet_title} 행을 복사했습니다. 중분류/객실명을 수정한 뒤 저장하세요.")

        def editor_rooms(self) -> list[str]:
            return split_room_text(self.room_text.get("1.0", "end"))

        def save_selected_db_entry(self, rerun: bool = False) -> None:
            if rerun and self.worker and self.worker.is_alive():
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                db_path = folder / DB_FILENAME
                row_text = self.edit_row_var.get().strip()
                row_idx = int(row_text) if row_text else None
                if rerun:
                    checkin = parse_date(self.date_var.get())
                    status_words = normalize_words(self.status_var.get())
                    total_mode = self.total_mode_var.get()
                    db_update_mode = self.db_update_mode_var.get()
                    show_browser = self.show_browser_var.get()
                    wait_seconds = int(self.wait_var.get())
                    if not status_words:
                        raise ValueError("예약 완료 문구가 비어 있습니다.")
                backup_db_file(db_path)
                saved_row = save_db_entry(
                    db_path=db_path,
                    row_idx=row_idx,
                    company_id=self.edit_company_var.get(),
                    major=self.edit_major_var.get(),
                    sheet_title=self.edit_sheet_var.get(),
                    price=self.edit_price_var.get(),
                    rooms=self.editor_rooms(),
                )
                self.log(f"[{log_time()}] DB 저장 완료: {saved_row}행")
                self.refresh_db_tree()
                self.refresh_status_tree()
                entry = self.db_entries_by_row.get(saved_row)
                if entry:
                    self.load_entry_to_editor(entry)
                if rerun:
                    self.stop_event.clear()
                    self.start_btn.configure(state="disabled")
                    self.db_update_btn.configure(state="disabled")
                    self.stop_btn.configure(state="normal")
                    self.progress.start(12)
                    self.clear_result_table()
                    self.notebook.select(1)
                    self.log(f"[{log_time()}] 저장한 DB {saved_row}행만 재수집을 시작합니다.")

                    def worker() -> None:
                        try:
                            results = run_collection(
                                folder=folder,
                                checkin=checkin,
                                status_words=status_words,
                                total_mode=total_mode,
                                db_update_mode=db_update_mode,
                                show_browser=show_browser,
                                wait_seconds=wait_seconds,
                                progress=lambda msg: self.after(0, self.log, msg),
                                stop_event=self.stop_event,
                                result_callback=lambda result: self.after(0, self.add_result_row, 1, result),
                                target_excel_rows={saved_row},
                            )
                            normal = sum(1 for item in results if item.status == "정상")
                            issue_count = len(results) - normal
                            self.after(
                                0,
                                self.summary_var.set,
                                f"부분 재수집 완료: 수정항목 {len(results)}개 중 정상 {normal}개 / 수정필요 {issue_count}개",
                            )
                            self.after(0, self.log, f"[{log_time()}] 부분 재수집 완료: {normal}/{len(results)}개 정상")
                            self.after(0, self.refresh_status_tree)
                            self.after(0, self.warn_if_mismatch, results)
                        except Exception as exc:
                            self.after(0, self.summary_var.set, f"오류: {exc}")
                            self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                            self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                        finally:
                            self.after(0, self.finish)

                    self.worker = threading.Thread(target=worker, daemon=True)
                    self.worker.start()
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))

        def delete_selected_db_entry(self) -> None:
            selected = self.db_tree.selection()
            if not selected:
                messagebox.showwarning(APP_TITLE, "삭제할 DB 행을 선택해 주세요.")
                return
            row_idx = int(selected[0])
            entry = self.db_entries_by_row.get(row_idx)
            if not entry:
                return
            if not messagebox.askyesno(APP_TITLE, f"{entry.sheet_title} DB 행을 삭제할까요?"):
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                db_path = folder / DB_FILENAME
                backup_db_file(db_path)
                delete_db_entry(db_path, row_idx)
                self.log(f"[{log_time()}] DB 삭제 완료: {row_idx}행 {entry.sheet_title}")
                self.new_db_entry()
                self.refresh_db_tree()
                self.refresh_status_tree()
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))

        def load_rooms_from_naver_to_editor(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            try:
                company_id = parse_company_id(self.edit_company_var.get())
                checkin = parse_date(self.date_var.get())
                status_words = normalize_words(self.status_var.get())
                show_browser = self.show_browser_var.get()
                wait_seconds = int(self.wait_var.get())
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            self.progress.start(12)
            self.start_btn.configure(state="disabled")
            self.db_update_btn.configure(state="disabled")
            self.log(f"[{log_time()}] 네이버 객실 불러오기 시작: {company_id}")

            def worker() -> None:
                try:
                    with BrowserCollector(checkin, status_words, show_browser, wait_seconds, lambda msg: self.after(0, self.log, msg)) as collector:
                        _url, snapshot = collector.get_snapshot(company_id)
                        rooms = extract_detected_rooms(snapshot, status_words)
                    if not rooms:
                        raise ValueError("네이버 화면에서 객실명을 찾지 못했습니다.")
                    self.after(0, self.room_text.delete, "1.0", "end")
                    self.after(0, self.room_text.insert, "1.0", "\n".join(rooms))
                    self.after(0, self.log, f"[{log_time()}] 네이버 객실 {len(rooms)}개 불러옴. 확인 후 [저장]을 누르세요.")
                except Exception as exc:
                    self.after(0, self.summary_var.set, f"오류: {exc}")
                    self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                    self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                finally:
                    self.after(0, self.finish)

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

        def auto_split_company_rooms(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                db_path = folder / DB_FILENAME
                company_id = parse_company_id(self.edit_company_var.get())
                checkin = parse_date(self.date_var.get())
                status_words = normalize_words(self.status_var.get())
                show_browser = self.show_browser_var.get()
                wait_seconds = int(self.wait_var.get())
                rerun_after_update = bool(self.rerun_after_db_update_var.get())
                total_mode = self.total_mode_var.get()
                db_update_mode = self.db_update_mode_var.get()
                entries = [entry for entry in load_db(db_path) if entry.company_id == company_id]
                if len(entries) < 2:
                    raise ValueError("같은 고유인덱스번호 DB 행이 2개 이상일 때만 자동분리할 수 있습니다.")
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            self.progress.start(12)
            self.start_btn.configure(state="disabled")
            self.db_update_btn.configure(state="disabled")
            self.log(f"[{log_time()}] 같은 업체 자동분리 시작: {company_id}")

            def worker() -> None:
                try:
                    with BrowserCollector(checkin, status_words, show_browser, wait_seconds, lambda msg: self.after(0, self.log, msg)) as collector:
                        _url, snapshot = collector.get_snapshot(company_id)
                        rooms = extract_detected_rooms(snapshot, status_words)
                    updates, note = split_rooms_by_product_type(entries, rooms)
                    if not updates:
                        raise ValueError(note)
                    db_backup_path = backup_db_file(db_path)
                    if db_backup_path:
                        self.after(0, self.log, f"[{log_time()}] DB 파일 백업 완료: {db_backup_path.name}")
                    updated_count = write_db_rooms(db_path, updates)
                    self.after(0, self.log, f"[{log_time()}] 같은 업체 자동분리 완료: {updated_count}개 행, {note}")
                    self.after(0, self.refresh_db_tree)
                    self.after(0, self.refresh_status_tree)
                    selected_row = self.edit_row_var.get().strip()
                    if selected_row:
                        self.after(0, self.select_db_row, selected_row)
                    if rerun_after_update:
                        target_rows = set(updates)
                        self.after(0, self.log, f"[{log_time()}] 자동분리로 수정된 {len(target_rows)}개 행만 재수집합니다.")
                        self.after(0, self.clear_result_table)
                        self.after(0, self.notebook.select, 1)
                        results = run_collection(
                            folder=folder,
                            checkin=checkin,
                            status_words=status_words,
                            total_mode=total_mode,
                            db_update_mode=db_update_mode,
                            show_browser=show_browser,
                            wait_seconds=wait_seconds,
                            progress=lambda msg: self.after(0, self.log, msg),
                            stop_event=self.stop_event,
                            result_callback=lambda result: self.after(0, self.add_result_row, 1, result),
                            target_excel_rows=target_rows,
                        )
                        normal = sum(1 for item in results if item.status == "정상")
                        issue_count = len(results) - normal
                        self.after(
                            0,
                            self.summary_var.set,
                            f"부분 재수집 완료: 수정항목 {len(results)}개 중 정상 {normal}개 / 수정필요 {issue_count}개",
                        )
                        self.after(0, self.log, f"[{log_time()}] 부분 재수집 완료: {normal}/{len(results)}개 정상")
                        self.after(0, self.refresh_status_tree)
                        self.after(0, self.warn_if_mismatch, results)
                except Exception as exc:
                    self.after(0, self.summary_var.set, f"오류: {exc}")
                    self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                    self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                finally:
                    self.after(0, self.finish)

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

        def warn_if_mismatch(self, results: list[EntryResult]) -> None:
            issues = [
                item
                for item in results
                if result_needs_db_repair(item)
            ]
            if not issues:
                self.last_issue_rows.clear()
                return
            self.last_issue_rows = {item.entry.excel_row for item in issues}

            first = issues[0]
            self.new_target_var.set(first.entry.company_id)
            self.new_major_var.set(first.entry.major)
            self.new_sheet_title_var.set(first.entry.sheet_title)
            self.new_price_var.set(first.entry.price)

            lines = [
                f"객실 정보가 맞지 않는 항목이 {len(issues)}개 있습니다.",
                "",
                "첫 문제 항목을 아래 DB 수정 입력칸에 자동으로 넣었습니다.",
                "확인 후 [DB 추가/업데이트]를 누르면 네이버에서 객실명을 다시 찾아 DB를 수정합니다.",
                "[알림항목 재검색/반영]을 누르면 아래 목록의 문제 항목만 다시 처리합니다.",
                "수집 결과 표에서 원하는 행을 선택한 뒤 누르면 선택 항목만 처리합니다.",
                "",
            ]
            for item in issues[:8]:
                lines.append(
                    f"- {item.entry.excel_row}행 {item.entry.sheet_title}: "
                    f"매칭 {item.matched_count}/DB {item.db_room_count}, 누락 {item.missing_count}"
                )
            if len(issues) > 8:
                lines.append(f"- 외 {len(issues) - 8}개")

            messagebox.showwarning(APP_TITLE, "\n".join(lines))

        def selected_or_last_issue_rows(self) -> set[int]:
            rows: set[int] = set()
            for item_id in self.result_tree.selection():
                values = self.result_tree.item(item_id, "values")
                if len(values) < 2:
                    continue
                try:
                    rows.add(int(values[1]))
                except (TypeError, ValueError):
                    pass
            return rows or set(self.last_issue_rows)

        def rerun_issue_rows(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            target_rows = self.selected_or_last_issue_rows()
            if not target_rows:
                messagebox.showinfo(APP_TITLE, "재검색할 문제 항목이 없습니다. 먼저 수집을 실행하거나 수집 결과에서 행을 선택해 주세요.")
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                checkin = parse_date(self.date_var.get())
                status_words = normalize_words(self.status_var.get())
                total_mode = self.total_mode_var.get()
                show_browser = self.show_browser_var.get()
                wait_seconds = int(self.wait_var.get())
                max_rounds = int(self.auto_batch_rounds_var.get())
                if not status_words:
                    raise ValueError("예약 완료 문구가 비어 있습니다.")
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            self.stop_event.clear()
            self.start_btn.configure(state="disabled")
            self.db_update_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.progress.start(12)
            self.clear_result_table()
            self.notebook.select(1)
            self.log(f"[{log_time()}] 알림/선택 문제 항목 {len(target_rows)}개만 재검색/반영을 시작합니다.")

            def worker() -> None:
                try:
                    results = run_collection_until_normal(
                        folder=folder,
                        checkin=checkin,
                        status_words=status_words,
                        total_mode=total_mode,
                        show_browser=show_browser,
                        wait_seconds=wait_seconds,
                        progress=lambda msg: self.after(0, self.log, msg),
                        stop_event=self.stop_event,
                        max_rounds=max_rounds,
                        result_callback=lambda round_no, result: self.after(0, self.add_result_row, round_no, result),
                        initial_target_rows=target_rows,
                    )
                    normal = sum(1 for item in results if item.status == "정상")
                    issue_count = len(results) - normal
                    self.after(
                        0,
                        self.summary_var.set,
                        f"문제 항목 재검색 완료: 대상 {len(results)}개 중 정상 {normal}개 / 수정필요 {issue_count}개",
                    )
                    self.after(0, self.log, f"[{log_time()}] 문제 항목 재검색 완료: {normal}/{len(results)}개 정상")
                    self.after(0, self.refresh_db_tree)
                    self.after(0, self.refresh_status_tree)
                    self.after(0, self.warn_if_mismatch, results)
                except Exception as exc:
                    self.after(0, self.summary_var.set, f"오류: {exc}")
                    self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                    self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                finally:
                    self.after(0, self.finish)

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

        def start(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                checkin = parse_date(self.date_var.get())
                status_words = normalize_words(self.status_var.get())
                auto_batch_repair = bool(self.auto_batch_repair_var.get())
                auto_batch_rounds = int(self.auto_batch_rounds_var.get())
                if not status_words:
                    raise ValueError("예약 완료 문구가 비어 있습니다.")
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            self.stop_event.clear()
            self.start_btn.configure(state="disabled")
            self.db_update_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.progress.start(12)
            self.clear_result_table()
            self.notebook.select(1)
            self.log(f"[{log_time()}] 수집 시작")

            def worker() -> None:
                try:
                    if auto_batch_repair:
                        results = run_collection_until_normal(
                            folder=folder,
                            checkin=checkin,
                            status_words=status_words,
                            total_mode=self.total_mode_var.get(),
                            show_browser=self.show_browser_var.get(),
                            wait_seconds=int(self.wait_var.get()),
                            progress=lambda msg: self.after(0, self.log, msg),
                            stop_event=self.stop_event,
                            max_rounds=auto_batch_rounds,
                            result_callback=lambda round_no, result: self.after(0, self.add_result_row, round_no, result),
                        )
                    else:
                        results = run_collection(
                            folder=folder,
                            checkin=checkin,
                            status_words=status_words,
                            total_mode=self.total_mode_var.get(),
                            db_update_mode=self.db_update_mode_var.get(),
                            show_browser=self.show_browser_var.get(),
                            wait_seconds=int(self.wait_var.get()),
                            progress=lambda msg: self.after(0, self.log, msg),
                            stop_event=self.stop_event,
                            result_callback=lambda result: self.after(0, self.add_result_row, 1, result),
                        )
                    normal = sum(1 for item in results if item.status == "정상")
                    issue_count = len(results) - normal
                    self.after(0, self.summary_var.set, f"완료: 전체 {len(results)}개 중 정상 {normal}개 / 수정필요 {issue_count}개")
                    self.after(0, self.log, f"[{log_time()}] 완료: {normal}/{len(results)}개 정상")
                    self.after(0, self.refresh_db_tree)
                    self.after(0, self.refresh_status_tree)
                    if not auto_batch_repair:
                        self.after(0, self.warn_if_mismatch, results)
                except Exception as exc:
                    self.after(0, self.summary_var.set, f"오류: {exc}")
                    self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                    self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                finally:
                    self.after(0, self.finish)

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

        def start_single_db_update(self) -> None:
            if self.worker and self.worker.is_alive():
                return
            try:
                folder = ensure_folder(self.folder_var.get())
                checkin = parse_date(self.date_var.get())
                status_words = normalize_words(self.status_var.get())
                target = self.new_target_var.get().strip()
                major = self.new_major_var.get().strip()
                sheet_title = self.new_sheet_title_var.get().strip()
                price = self.new_price_var.get().strip()
                rerun_after_update = bool(self.rerun_after_db_update_var.get())
                total_mode = self.total_mode_var.get()
                db_update_mode = self.db_update_mode_var.get()
                show_browser = self.show_browser_var.get()
                wait_seconds = int(self.wait_var.get())
                if not target:
                    raise ValueError("네이버 링크 또는 업체 고유번호를 입력해 주세요.")
                if not major and not sheet_title:
                    raise ValueError("대분류 또는 중분류/시트명 중 하나는 입력해 주세요.")
            except Exception as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

            self.stop_event.clear()
            self.start_btn.configure(state="disabled")
            self.db_update_btn.configure(state="disabled")
            self.stop_btn.configure(state="disabled")
            self.progress.start(12)
            self.log(f"[{log_time()}] 특정 캠핑장 DB 추가/업데이트 시작")

            def worker() -> None:
                try:
                    action, row, room_count = update_single_campground_db(
                        folder=folder,
                        target=target,
                        major=major,
                        sheet_title=sheet_title,
                        price=price,
                        checkin=checkin,
                        status_words=status_words,
                        show_browser=show_browser,
                        wait_seconds=wait_seconds,
                        progress=lambda msg: self.after(0, self.log, msg),
                    )
                    action_text = "추가" if action == "added" else "업데이트"
                    self.after(0, self.log, f"[{log_time()}] DB {action_text} 완료: {row}행, 객실 {room_count}개")
                    self.after(0, self.refresh_db_tree)
                    self.after(0, self.refresh_status_tree)
                    if rerun_after_update:
                        self.after(0, self.log, f"[{log_time()}] DB 수정 완료 후 {row}행만 재수집을 시작합니다.")
                        self.after(0, self.clear_result_table)
                        self.after(0, self.notebook.select, 1)
                        results = run_collection(
                            folder=folder,
                            checkin=checkin,
                            status_words=status_words,
                            total_mode=total_mode,
                            db_update_mode=db_update_mode,
                            show_browser=show_browser,
                            wait_seconds=wait_seconds,
                            progress=lambda msg: self.after(0, self.log, msg),
                            stop_event=self.stop_event,
                            result_callback=lambda result: self.after(0, self.add_result_row, 1, result),
                            target_excel_rows={row},
                        )
                        normal = sum(1 for item in results if item.status == "정상")
                        issue_count = len(results) - normal
                        self.after(0, self.summary_var.set, f"부분 재수집 완료: 수정항목 {len(results)}개 중 정상 {normal}개 / 수정필요 {issue_count}개")
                        self.after(0, self.log, f"[{log_time()}] 부분 재수집 완료: {normal}/{len(results)}개 정상")
                        self.after(0, self.refresh_status_tree)
                        self.after(0, self.warn_if_mismatch, results)
                except Exception as exc:
                    self.after(0, self.log, f"[{log_time()}] 오류: {exc}")
                    self.after(0, messagebox.showerror, APP_TITLE, str(exc))
                finally:
                    self.after(0, self.finish)

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

        def stop(self) -> None:
            self.stop_event.set()
            self.log(f"[{log_time()}] 중지 요청")

        def finish(self) -> None:
            self.progress.stop()
            self.start_btn.configure(state="normal")
            self.db_update_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")

    app = BookingApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
