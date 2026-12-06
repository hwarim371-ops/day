"""Excel-backed catalog with revision checks and recoverable transactions."""
from __future__ import annotations

import csv
import copy
import hashlib
import json
import os
import re
import shutil
from urllib.parse import parse_qs, urlparse
from dataclasses import asdict
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook
from booking_business import annotate_history
import naver_room_booking_upgraded as core


def now():
    return datetime.now().isoformat(timespec="seconds")


def revision(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else ""


def atomic_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def read_json(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def entry_key(entry):
    return hashlib.sha256(f"{entry.company_id}|{entry.sheet_title}".encode()).hexdigest()[:20]


def collectible_entries(entries, meta):
    archived = set(meta.get("archived", ()))
    held = set(meta.get("held_companies", ()))
    return [entry for entry in entries if entry.company_id not in held and entry_key(entry) not in archived]


def fingerprint(entry):
    value = [entry.company_id, entry.major, entry.sheet_title, entry.price, entry.rooms]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def clean_rooms(value):
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or len(value) > 2000:
        raise ValueError("객실 목록을 확인해 주세요. 최대 2,000개입니다.")
    rooms, keys = [], set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("객실명은 문자로 입력해 주세요.")
        item = item.strip()
        if not item:
            continue
        key = core.normalize_name(item)
        if key in keys:
            raise ValueError(f"중복 객실명: {item}")
        if len(item) > 180:
            raise ValueError("객실명이 너무 깁니다.")
        keys.add(key)
        rooms.append(item)
    return rooms


def overlapping_rooms(entries, archived):
    owners = {}
    for entry in entries:
        if entry_key(entry) in archived:
            continue
        for room in entry.rooms:
            identity = (entry.company_id, core.normalize_name(room))
            owners.setdefault(identity, set()).add(entry.excel_row)
    return {room: rows for room, rows in owners.items() if len(rows) > 1}


def validate_room_ownership(before, old_archived, after, new_archived):
    previous = overlapping_rooms(before, old_archived)
    for room, current in overlapping_rooms(after, new_archived).items():
        if not current.issubset(previous.get(room, set())):
            raise ValueError("같은 업체의 여러 분류에 동일 객실이 겹칩니다. 객실을 나눠서 저장해 주세요.")


def exact_price(text):
    if type(text) in (int, float) and 0 <= text < 1000 and int(text) == text:
        return int(text)
    text = str(text or "").replace(",", "").replace(" ", "")
    if re.fullmatch(r"\d+(?:\.\d+)?만(?:원)?", text):
        return round(float(re.sub(r"만원?$", "", text)) * 10000)
    if re.fullmatch(r"\d+(?:\.0+)?원?", text):
        amount = int(float(text.rstrip("원")))
        return amount if amount >= 1000 or text.endswith("원") else None
    return None


def validate_entry(data, row):
    company = str(data.get("company_id", "")).strip()
    if not re.fullmatch(r"\d{5,15}", company):
        raise ValueError("업체번호는 네이버 플레이스 고유번호(숫자)로 입력해 주세요.")
    title = str(data.get("sheet_title", "")).strip()
    if not title or len(title) > 31 or re.search(r"[\\/*?:\[\]]", title) or title == core.STATUS_SHEET_NAME:
        raise ValueError("중분류는 31자 이내, 엑셀 시트에 사용할 수 있는 고유 이름이어야 합니다.")
    return core.DbEntry(row, company, str(data.get("major", "")).strip()[:120], title,
                        str(data.get("price", "")).strip()[:80], clean_rooms(data.get("rooms", [])))


class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.db = self.folder / core.DB_FILENAME
        self.result = self.folder / core.RESULT_FILENAME
        self.backup = self.folder / core.BACKUP_FOLDERNAME
        self.backup.mkdir(exist_ok=True)
        self.home = self.backup / "통합관리"
        self.home.mkdir(exist_ok=True)
        self.meta_path = self.home / "catalog.json"
        self.meta = read_json(self.meta_path, {"archived": [], "regions": {}, "changed": []})
        self.cache = None
        self.history_cache = None
        with core.collection_run_lock(self.folder):
            self.recover()

    def recover(self):
        journal = self.home / "transaction.json"
        if journal.exists():
            record = read_json(journal, {})
            # A crash between Excel replacements is rolled back before any new writes.
            for name in (core.DB_FILENAME, core.RESULT_FILENAME, "catalog.json"):
                backup = Path(record["backup"]) / name
                if backup.exists():
                    shutil.copy2(backup, self.meta_path if name == "catalog.json" else self.folder / name)
            journal.unlink()
            self.meta = read_json(self.meta_path, self.meta)

    def entries(self):
        stamp = (self.db.stat().st_mtime_ns, self.db.stat().st_size)
        if not self.cache or self.cache[0] != stamp:
            wb = load_workbook(self.db, read_only=True, data_only=True)
            try:
                ws = wb["DB"] if "DB" in wb.sheetnames else wb.active
                start = core.db_room_start_col(ws)
                entries = []
                for index, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
                    if not any(v not in (None, "") for v in row):
                        continue
                    entries.append(core.DbEntry(index, str(row[0] or "").strip(), str(row[1] or "").strip(),
                        str(row[2] or "").strip(), core.normalize_price(row[3]) if start == 5 else "",
                        [str(v).strip() for v in row[start-1:] if v not in (None, "")]))
                self.cache = (stamp, entries, revision(self.db))
            finally:
                wb.close()
        return self.cache[1], self.cache[2]

    def save_meta(self):
        atomic_json(self.meta_path, self.meta)

    def history(self, key):
        return self.histories().get(key, [])

    def histories(self):
        entries, rev = self.entries()
        if not self.result.exists():
            return {entry_key(e): [] for e in entries}
        stat = self.result.stat()
        stamp = (rev, stat.st_mtime_ns, stat.st_size)
        if self.history_cache and self.history_cache[0] == stamp:
            return copy.deepcopy(self.history_cache[1])
        wb = load_workbook(self.result, read_only=True, data_only=True)
        try:
            histories = {}
            for entry in entries:
                items = core.read_result_history_from_ws(wb[entry.sheet_title]) if entry.sheet_title in wb.sheetnames else []
                rows = [{"date": v["date_text"], "reserved": v["reserved"], "total": v["total"],
                     "rate": v["reserved"] / v["total"] if v["total"] else None,
                     "price": v["price"], "revenue": v.get("revenue"),
                     **{field: v[field] for field in ("occupancy_evidence", "observation_reason", "raw_observation", "reservation_fact", "price_basis")
                        if field in v}} for v in items]
                histories[entry_key(entry)] = annotate_history(rows)
            self.history_cache = (stamp, histories)
            return copy.deepcopy(histories)
        finally:
            wb.close()

    def legacy_results(self):
        latest = {}
        for path in sorted(self.backup.glob("booking_run_*.csv"), reverse=True)[:120]:
            if re.fullmatch(r"booking_run_\d{8}_\d{6}_\d{6}\.csv", path.name):
                continue
            try:
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    for row in csv.DictReader(stream):
                        e = core.DbEntry(0, row.get("업체고유번호", ""), "", row.get("중분류", ""), "", [])
                        key = entry_key(e)
                        if key in latest:
                            continue
                        number = lambda col: int(row.get(col) or 0)
                        raw_date = parse_qs(urlparse(row.get("URL", "")).query).get("checkin", [""])[0]
                        checkin = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if re.fullmatch(r"\d{8}", raw_date) else ""
                        evidence = row.get(core.OCCUPANCY_EVIDENCE_HEADER)
                        has_counts = evidence not in {"closed", "unknown"}
                        latest[key] = {"status": row.get("상태", "기록 없음"),
                            "reserved": number("예약객실수") if has_counts else None,
                            "matched": number("화면매칭객실수"), "total": number("저장총객실수") if has_counts else None,
                            "db_count": number("DB객실수"), "missing": number("누락객실수"),
                            "checked_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
                            "legacy": True, "date": checkin, "fingerprint": "",
                            **({"occupancy_evidence": evidence} if evidence else {})}
                        if evidence == "unknown":
                            latest[key]["observation_reason"] = core.occupancy_observation_reason(latest[key]["status"])
                        if row.get("마감관측총객실수"):
                            latest[key]["raw_observation"] = {"closed": number("마감관측객실수"),
                                "total": number("마감관측총객실수"), "confirmed_sold": number("확인매진객실수")}
            except (ValueError, OSError, UnicodeError):
                continue
        return latest

    def apply(self, payload, *, room_rules=None, archive_keys=(), _collection_locked=False, _inventory=None,
              _price_policy=None, _price_rows=None, _review_edit_keys=(), _capture_names=None,
              _history_on_change_only=False):
        with nullcontext() if _collection_locked else core.collection_run_lock(self.folder):
            entries, rev = self.entries()
            edits = payload.get("edits", [])
            manual_force = (payload.get("force_manual") is True and isinstance(edits, list)
                            and bool(edits) and all(e.get("room_authority") == "manual" for e in edits))
            if payload.get("revision") != rev and not manual_force:
                raise ValueError("DB가 다른 작업에서 변경되었습니다. 새로고침 후 다시 확인해 주세요.")
            if not edits or len(edits) > 1000:
                raise ValueError("수정할 항목을 선택해 주세요.")
            by_key = {entry_key(e): e for e in entries}
            replacement, added, touched, seen = {}, [], [], set()
            for edit in edits:
                key = edit.get("key")
                if key and (key not in by_key or key in seen):
                    raise ValueError("항목이 변경되었거나 중복 선택되었습니다. 새로고침해 주세요.")
                seen.add(key) if key else None
                row = by_key[key].excel_row if key else max([e.excel_row for e in entries] + [1]) + len(added) + 1
                if edit.get("room_authority") not in (None, "auto", "manual"):
                    raise ValueError("객실 목록의 확인 기준을 선택해 주세요.")
                values = {**asdict(by_key[key]), "rooms": edit.get("rooms")} if key and edit.get("rooms_only") else edit
                entry = validate_entry(values, row)
                if payload.get("create_company") is True and any(e.company_id == entry.company_id for e in entries):
                    raise ValueError("이미 등록된 업체번호입니다. 원장 전체, 보류 또는 보관한 항목에서 확인해 주세요.")
                if "unit_prices" in edit:
                    prices = edit["unit_prices"]
                    if not isinstance(prices, dict) or any(
                            not isinstance(room, str) or room not in entry.rooms
                            or type(amount) is not int or not 0 < amount <= 100000000
                            for room, amount in prices.items()):
                        raise ValueError("객실별 금액은 등록된 객실명과 1원 이상의 정수로 입력해 주세요.")
                if edit.get("room_authority") == "manual" and not entry.rooms:
                    raise ValueError("확정할 객실명을 하나 이상 입력해 주세요.")
                if key:
                    if by_key[key].company_id != entry.company_id:
                        raise ValueError("기존 업체번호는 변경할 수 없습니다. 신규 항목으로 추가해 주세요.")
                    replacement[key] = entry
                else:
                    added.append(entry)
                touched.append(entry_key(entry))
            final = [replacement.get(entry_key(e), e) for e in entries] + added
            titles = [e.sheet_title.casefold() for e in final]
            if len(titles) != len(set(titles)):
                raise ValueError("중분류/시트명이 중복됩니다. 분류별로 다른 이름을 입력해 주세요.")
            archived = set(self.meta["archived"])
            validate_room_ownership(entries, archived, final, archived | set(archive_keys))
            backup = self.home / ("수정전_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
            backup.mkdir()
            self.save_meta()
            for path in (self.db, self.result, self.meta_path):
                if path.exists():
                    shutil.copy2(path, backup / path.name)
            db_wb = load_workbook(self.db)
            # Only renaming an existing history sheet or repricing a historical observation edits results.
            update_history = not _history_on_change_only or bool(_price_rows) or any(
                by_key[key].sheet_title != entry.sheet_title for key, entry in replacement.items())
            result_wb = load_workbook(self.result) if update_history and self.result.exists() else None
            try:
                ws = db_wb["DB"] if "DB" in db_wb.sheetnames else db_wb.active
                if core.db_room_start_col(ws) != 5:
                    ws.insert_cols(4)
                    ws.cell(1, 4, core.PRICE_HEADER)
                for entry in list(replacement.values()) + added:
                    values = [entry.company_id, entry.major, entry.sheet_title, entry.price] + entry.rooms
                    for col in range(1, max(ws.max_column, len(values)) + 1):
                        cell = ws.cell(entry.excel_row, col)
                        cell.value = values[col-1] if col <= len(values) else None
                        if isinstance(cell.value, str):
                            cell.data_type = "s"
                review_pending = self.meta.setdefault("review_recollection_pending", {})
                catalog_prices = self.meta.get("catalog_prices", {})
                renamed_prices = {entry_key(entry): catalog_prices[key] for key, entry in replacement.items()
                                  if key != entry_key(entry) and key in catalog_prices and by_key[key].company_id == entry.company_id}
                for key, entry in replacement.items():
                    old = by_key[key].sheet_title
                    if old != entry.sheet_title and result_wb and old in result_wb.sheetnames:
                        if entry.sheet_title.casefold() in {s.casefold() for s in result_wb.sheetnames}:
                            raise ValueError("변경할 시트명에 과거 기록이 이미 있습니다. 다른 이름을 사용해 주세요.")
                        result_wb[old].title = entry.sheet_title
                    new_key = entry_key(entry)
                    if key != new_key:
                        for field in ("archived", "changed"):
                            self.meta[field] = [new_key if v == key else v for v in self.meta[field]]
                        if key in review_pending:
                            review_pending[new_key] = review_pending.pop(key)
                        self.meta["regions"][new_key] = self.meta["regions"].pop(key, "")
                        manual = self.meta.setdefault("manual_rooms", {}).pop(key, None)
                        if manual:
                            self.meta["manual_rooms"][new_key] = manual
                        inactive = self.meta.setdefault("auto_inactive_rooms", {}).pop(key, None)
                        if inactive:
                            self.meta["auto_inactive_rooms"][new_key] = inactive
                        unit_prices = self.meta.setdefault("unit_prices", {}).pop(key, None)
                        if unit_prices:
                            self.meta["unit_prices"][new_key] = unit_prices
                        catalog_prices.pop(key, None)
                        catalog_prices.pop(new_key, None)
                        pricing = self.meta.setdefault("price_policy", {}).pop(key, None)
                        if pricing:
                            self.meta["price_policy"][new_key] = pricing
                for entry in added:
                    catalog_prices.pop(entry_key(entry), None)
                catalog_prices.update(renamed_prices)
                for edit, key in zip(edits, touched):
                    entry = next(e for e in final if entry_key(e) == key)
                    unit_prices = self.meta.setdefault("unit_prices", {})
                    prices = edit.get("unit_prices", unit_prices.get(key, {}))
                    unit_prices[key] = {room: amount for room, amount in prices.items() if room in entry.rooms}
                    if "region" in edit and not edit.get("rooms_only"):
                        self.meta["regions"][key] = str(edit["region"])[:150]
                    authority = edit.get("room_authority")
                    if authority == "manual":
                        entry = next(e for e in final if entry_key(e) == key)
                        manual = self.meta.setdefault("manual_rooms", {})
                        existing = manual.get(key, {}).get("capture_names", {})
                        names = (_capture_names or {}).get(key, existing)
                        manual[key] = {"rooms": entry.rooms, "saved_at": now()}
                        retained = {identity: name for identity, name in names.items() if name in entry.rooms}
                        if retained:
                            manual[key]["capture_names"] = retained
                    elif authority == "auto":
                        self.meta.setdefault("manual_rooms", {}).pop(key, None)
                    if _inventory is None and edit.get("key") in by_key:
                        before = by_key[edit["key"]]
                        after = next(e for e in final if entry_key(e) == key)
                        if before.rooms != after.rooms or (authority == "manual" and before.price == after.price):
                            self.meta.setdefault("auto_inactive_rooms", {}).pop(key, None)
                if _inventory is not None:
                    self.meta.setdefault("auto_inactive_rooms", {}).update(_inventory)
                if _price_policy is not None:
                    self.meta.setdefault("price_policy", {}).update(_price_policy)
                if result_wb and _price_rows:
                    for key, record in _price_rows.items():
                        entry = replacement[key]
                        amount = exact_price(entry.price)
                        revenue = record.get("_price_revenue", record["reserved"] * amount if amount is not None else None)
                        if entry.sheet_title in result_wb.sheetnames:
                            history = result_wb[entry.sheet_title]
                            for row in range(2, history.max_row + 1):
                                if (core.same_day(history.cell(row, 1).value, core.parse_date(record["date"]))
                                        and history.cell(row, 2).value == record["reserved"]
                                        and history.cell(row, 3).value == record["total"]):
                                    history.cell(row, 5).value = amount if amount is not None else entry.price
                                    if amount is None:
                                        history.cell(row, 5).data_type = "s"
                                    history.cell(row, 6).value = revenue
                        if core.STATUS_SHEET_NAME in result_wb.sheetnames:
                            overview = result_wb[core.STATUS_SHEET_NAME]
                            columns = core.overview_columns(overview)
                            if not {"company", "section", "date", "status", "price", "revenue"} <= columns.keys():
                                continue
                            for row in range(2, overview.max_row + 1):
                                if (str(overview.cell(row, columns["company"]).value) == entry.company_id
                                        and overview.cell(row, columns["section"]).value == entry.sheet_title
                                        and core.same_day(overview.cell(row, columns["date"]).value, core.parse_date(record["date"]))
                                        and overview.cell(row, columns["status"]).value == "정상"):
                                    cell = overview.cell(row, columns["price"])
                                    cell.value = amount if amount is not None else entry.price
                                    if amount is None:
                                        cell.data_type = "s"
                                    overview.cell(row, columns["revenue"]).value = revenue
                self.meta["changed"] = sorted(set(self.meta["changed"] + touched))
                if room_rules is not None:
                    self.meta.setdefault("room_rules", {}).update(room_rules)
                self.meta["archived"] = sorted(set(self.meta["archived"]) | set(archive_keys))
                review_saved = [key for edit, key in zip(edits, touched)
                                if edit.get("key") in _review_edit_keys and key not in self.meta["archived"]]
                for key in review_saved:
                    # A new confirmation needs a new observation, even when workbook contents are identical.
                    review_pending[key] = backup.name
                core.refresh_db_headers(ws)
                db_temp = self.home / "pending_db.xlsx"
                db_wb.save(db_temp)
                result_temp = self.home / "pending_result.xlsx"
                if result_wb:
                    result_wb.save(result_temp)
                atomic_json(self.home / "transaction.json", {"backup": str(backup)})
                os.replace(db_temp, self.db)
                if result_wb:
                    os.replace(result_temp, self.result)
                self.save_meta()
                (self.home / "transaction.json").unlink()
            except Exception:
                self.recover()
                self.meta = read_json(self.meta_path, self.meta)
                raise
            finally:
                db_wb.close()
                if result_wb:
                    result_wb.close()
                self.cache = None
            result = {"keys": touched, "backup": str(backup), "revision": self.entries()[1]}
            if _review_edit_keys:
                result["review_recollection_pending"] = review_saved
            return result
