import json
import sys
import tempfile
import threading
import unittest
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from openpyxl import Workbook, load_workbook
import booking_manager as manager
import naver_room_booking_upgraded as core
from booking_store import Store, entry_key, exact_price, revision
from booking_discovery import place_id, check_access


def fixture(folder):
    wb = Workbook()
    ws = wb.active
    ws.title = "DB"
    ws.append(["고유번호", "대분류", "중분류", "금액", "세분류1", "세분류2"])
    ws.append(["123456789", "테스트 캠핑장", "오토캠핑", "5만원", "A-1", "A-2"])
    ws.append(["123456789", "테스트 캠핑장", "글램핑", "25만원", "G-1", "G-2"])
    ws.append(["987654321", "두번째 캠핑장", "다른 캠핑", "5~9만원", "B-1", "B-2"])
    wb.save(folder / core.DB_FILENAME)
    wb.close()
    wb = Workbook()
    ws = wb.active
    ws.title = "오토캠핑"
    ws.append(["일자", "예약", "전체", "비율", "금액", "추정매출"])
    ws.append([date(2026, 8, 1), 1, 2, .5, 50000, 50000])
    wb.save(folder / core.RESULT_FILENAME)
    wb.close()


class FakeCollector:
    def __init__(self, *args, **kwargs):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def get_snapshot(self, company):
        names = ["A-1", "A-2", "G-1", "G-2"] if company == "123456789" else ["B-1", "B-2"]
        cards = []
        for index, name in enumerate(names):
            sold = index % 2 == 0
            label = "매진" if sold else "예약 가능"
            cards.append({"title": name, "text": f"{name} {label}\n캠핑사이트\n최소 1박\n50000원",
                          "statusLabels": [label], "reserved": sold})
        return "https://m.place.naver.com", {"roomCards": cards, "occupancy_evidence": "verified", "listingStable": True}


class DatedFakeCollector(FakeCollector):
    """Distinct official products in a verified one-night reservation listing."""
    def __init__(self, checkin, *args):
        self.checkin = checkin

    def get_snapshot(self, company):
        _, snapshot = super().get_snapshot(company)
        base = f"https://m.booking.naver.com/booking/3/bizes/{company}"
        dates = f"startDate={self.checkin}&endDate={self.checkin + timedelta(days=1)}"
        for i, card in enumerate(snapshot["roomCards"], 1):
            card.update(itemKey=f"product:/booking/3/bizes/{company}/items/{i}",
                        itemUrl=f"{base}/items/{i}?{dates}", schemaVersion=3, unitEvidence=True,
                        overnightEvidence=True, availabilityState="closed" if card["reserved"] else "available")
        return f"{base}/items?{dates}", snapshot


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.store = Store(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def edit(self, index=0, **values):
        entry = self.store.entries()[0][index]
        return {**asdict(entry), "key": entry_key(entry), **values}

    def apply(self, edits, rev=None):
        return self.store.apply({"revision": rev or self.store.entries()[1], "edits": edits})

    def test_batch_and_backup(self):
        before = self.store.db.read_bytes()
        result = self.apply([self.edit(price="60000원"), self.edit(1, price="26만원")])
        self.assertEqual(len(result["keys"]), 2)
        self.assertEqual((Path(result["backup"]) / core.DB_FILENAME).read_bytes(), before)
        self.assertEqual(self.store.entries()[0][0].price, "60000원")

    def test_revision_conflict(self):
        old_rev = self.store.entries()[1]
        self.apply([self.edit(price="70000")])
        with self.assertRaisesRegex(ValueError, "변경"):
            self.apply([self.edit(price="60000")], old_rev)

    def test_duplicate_title_rejected(self):
        before = revision(self.store.db)
        with self.assertRaisesRegex(ValueError, "중복"):
            self.apply([self.edit(sheet_title="글램핑")])
        self.assertEqual(before, revision(self.store.db))

    def test_duplicate_room_across_groups_rejected(self):
        with self.assertRaisesRegex(ValueError, "동일 객실"):
            self.apply([self.edit(rooms=["A-1", "G-1"])])

    def test_room_move_atomic(self):
        self.apply([self.edit(rooms=["A-1"]), self.edit(1, rooms=["A-2", "G-1", "G-2"])])
        self.assertEqual(self.store.entries()[0][0].rooms, ["A-1"])

    def test_rename_history(self):
        result = self.apply([self.edit(sheet_title="오토캠핑 신규명")])
        history = self.store.history(result["keys"][0])
        self.assertEqual(history[0]["reserved"], 1)
        wb = load_workbook(self.store.result)
        self.assertNotIn("오토캠핑", wb.sheetnames)
        wb.close()

    def test_literal_formula_room(self):
        self.apply([self.edit(rooms=["=1+1", "A-2"])])
        wb = load_workbook(self.store.db)
        self.assertEqual(wb["DB"]["E2"].data_type, "s")
        wb.close()

    def test_precise_price(self):
        for value, expected in [("23만", 230000), ("5.5만원", 55000), ("50,000원", 50000), ("50000.0", 50000), ("25", None), ("5~9만원", None), ("", None)]:
            self.assertEqual(exact_price(value), expected)
            self.assertEqual(core.parse_price_amount(value), expected)

    def test_empty_selection_no_all(self):
        m = manager.Manager(self.folder)
        with self.assertRaisesRegex(ValueError, "선택"):
            m.start("collect", {"keys": [], "revision": self.store.entries()[1]})

    def test_archive_excludes_select(self):
        m = manager.Manager(self.folder)
        key = entry_key(self.store.entries()[0][0])
        m.archive({"revision": m.store.entries()[1], "keys": [key], "archived": True})
        self.assertEqual(len(m.select({"all": True, "revision": m.store.entries()[1]})), 2)
        self.assertEqual(len(m.store.history(key)), 1)

    def test_delete_and_restore_preserve_db_history_and_sibling(self):
        m = manager.Manager(self.folder)
        entries, rev = m.store.entries()
        keys = [entry_key(e) for e in entries]
        before_db, before_history = m.store.db.read_bytes(), m.store.result.read_bytes()
        m.archive({"revision": rev, "keys": [keys[0]], "archived": True})
        reopened = manager.Manager(self.folder)
        self.assertEqual(reopened.store.meta["archived"], [keys[0]])
        self.assertEqual([entry_key(e) for e in reopened.select({"all": True, "revision": rev})], keys[1:])
        reopened.archive({"revision": rev, "keys": [keys[0]], "archived": False})
        self.assertEqual(len(reopened.select({"all": True, "revision": rev})), 3)
        self.assertEqual(reopened.store.db.read_bytes(), before_db)
        self.assertEqual(reopened.store.result.read_bytes(), before_history)

    def test_batch_delete_only_selected_and_reject_invalid_keys(self):
        m = manager.Manager(self.folder)
        entries, rev = m.store.entries()
        keys = [entry_key(e) for e in entries]
        m.archive({"revision": rev, "keys": [keys[0], keys[2]], "archived": True})
        self.assertEqual([entry_key(e) for e in m.select({"all": True, "revision": rev})], [keys[1]])
        for invalid in [[], [keys[1], "missing"]]:
            with self.assertRaises(ValueError):
                m.archive({"revision": rev, "keys": invalid, "archived": True})
        self.assertEqual(set(m.store.meta["archived"]), {keys[0], keys[2]})

    def test_delete_rejects_stale_revision_and_busy(self):
        m = manager.Manager(self.folder)
        entries, rev = m.store.entries()
        payload = {"revision": rev, "keys": [entry_key(entries[0])], "archived": True}
        with self.assertRaises(ValueError):
            m.archive({**payload, "revision": "stale"})
        with patch.object(m, "busy", return_value=True), self.assertRaises(ValueError):
            m.archive(payload)
        self.assertEqual(m.store.meta["archived"], [])

    def test_split_proposal_preserves_group(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        snap = {"roomCards": [{"title": r} for r in ["A-1", "A-2", "G-1", "G-2", "NEW"]]}
        p = m._proposal(e, snap, m.store.entries()[1])
        self.assertFalse(p["safe"])
        self.assertEqual(p["proposed"], e.rooms)
        self.assertEqual(p["added"], ["NEW"])

    def test_failed_scan_preserves_db(self):
        m = manager.Manager(self.folder)
        before = m.store.db.read_bytes()
        with patch.object(FakeCollector, "get_snapshot", side_effect=RuntimeError("네이버 접근 제한")), patch.object(core, "BrowserCollector", FakeCollector):
            m.start("scan", {"all": True, "revision": m.store.entries()[1]})
            m.worker.join(5)
        self.assertFalse(m.worker.is_alive())
        self.assertEqual(m.job["state"], "failed")
        self.assertEqual(m.job["completed"], 1)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertTrue(next(iter(m.data["proposals"].values()))["error"])

    def test_target_collection_only(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        with patch.object(core, "BrowserCollector", FakeCollector):
            m.start("collect", {"keys": [entry_key(e)], "revision": m.store.entries()[1], "date": "2026-09-05"})
            m.worker.join(10)
        self.assertFalse(m.worker.is_alive())
        self.assertEqual(m.job["completed"], 1)
        self.assertEqual(len(m.data["results"]), 1)
        self.assertEqual(m.job["normal"], 1, m.job)
        self.assertEqual(m.data["results"][entry_key(e)]["reserved"], 1)
        self.assertEqual(m.store.history(entry_key(e))[-1]["reserved"], 1)

    def test_auto_review_retries_only_failed_company_and_counts_entries_once(self):
        calls = []

        class RetryCollector(FakeCollector):
            def get_snapshot(self, company):
                calls.append(("first", company))
                if company == "123456789":
                    raise TimeoutError("일시적인 응답 지연")
                return super().get_snapshot(company)

            def recheck_snapshot(self, company):
                calls.append(("retry", company))
                url, snapshot = super().get_snapshot(company)
                return url, {**snapshot, "listingStable": True}

        m = manager.Manager(self.folder)
        original = m.store.db.read_bytes()
        with patch.object(core, "BrowserCollector", RetryCollector):
            m.start("collect", {"all": True, "revision": m.store.entries()[1], "date": "2026-11-25"})
            m.worker.join(10)
        self.assertFalse(m.busy())
        self.assertEqual([c for c in calls if c[0] == "retry"], [("retry", "123456789")])
        self.assertEqual((m.job["completed"], m.job["normal"], m.job["issues"]), (3, 3, 0))
        self.assertEqual(m.job["auto_review"], {"pending": 2, "attempted": 2, "recovered": 2})
        self.assertEqual(m.store.db.read_bytes(), original)
        self.assertTrue(all(len([r for r in rows if r["date"] == "2026-11-25"]) == 1
                            for rows in m.store.histories().values()))

    def test_blocked_review_preserves_normal_rows_and_original_diagnosis(self):
        calls = []

        class BlockedCollector(FakeCollector):
            def get_snapshot(self, company):
                if company == "123456789":
                    raise TimeoutError("목록 응답 지연")
                return super().get_snapshot(company)

            def recheck_snapshot(self, company):
                calls.append(company)
                raise RuntimeError("네이버 접근이 제한됐습니다")

        m = manager.Manager(self.folder)
        before = m.store.db.read_bytes()
        with patch.object(core, "BrowserCollector", BlockedCollector):
            m.start("collect", {"all": True, "revision": m.store.entries()[1], "date": "2026-11-25"})
            m.worker.join(10)
        self.assertFalse(m.busy())
        self.assertEqual(calls, ["123456789"])
        self.assertEqual(m.job["state"], "issues")
        self.assertEqual((m.job["completed"], m.job["normal"], m.job["issues"]), (3, 1, 2))
        self.assertEqual(m.job["auto_review"], {"pending": 2, "attempted": 1, "recovered": 0})
        self.assertEqual(m.store.db.read_bytes(), before)
        e = m.store.entries()[0]
        self.assertIn("목록 응답 지연", m.data["results"][entry_key(e[0])]["status"])
        self.assertEqual(m.store.history(entry_key(e[2]))[-1]["date"], "2026-11-25")

    def test_restore_rejects_overlap_created_while_classification_was_archived(self):
        m = manager.Manager(self.folder)
        old, rev = m.store.entries()
        key = entry_key(old[0])
        m.archive({"revision": rev, "keys": [key]})
        added = m.apply({"revision": rev, "edits": [
            {**asdict(old[0]), "sheet_title": "새 분류", "room_authority": "manual"}]})
        rev = m.store.entries()[1]
        with self.assertRaisesRegex(ValueError, "겹칩니다"):
            m.archive({"revision": rev, "keys": [key], "archived": False})
        self.assertEqual(m.store.meta["archived"], [key])
        m.archive({"revision": rev, "keys": added["keys"]})
        m.archive({"revision": rev, "keys": [key], "archived": False})
        self.assertEqual(m.store.meta["archived"], added["keys"])

    def test_existing_overlapping_classifications_are_excluded_until_corrected(self):
        m = manager.Manager(self.folder)
        old, rev = m.store.entries()
        key = entry_key(old[0])
        with patch.object(core, "BrowserCollector", FakeCollector):
            m.start("collect", {"revision": rev, "keys": [key], "date": "2026-12-02"})
            m.worker.join(10)
        m.archive({"revision": rev, "keys": [key]})
        added = m.apply({"revision": rev, "edits": [
            {**asdict(old[0]), "sheet_title": "다른 분류", "room_authority": "manual"}]})
        with patch.object(core, "BrowserCollector", FakeCollector):
            m.start("collect", {"revision": m.store.entries()[1], "keys": added["keys"], "date": "2026-12-02"})
            m.worker.join(10)
        m.store.meta["archived"] = []  # Simulate a restoration saved by older versions.
        m.store.save_meta()
        conflicting = [row for row in m.state()["entries"] if row["key"] in [key, *added["keys"]]]
        self.assertEqual(len(conflicting), 2)
        for row in conflicting:
            self.assertIn("중복", row["result"]["status"])
            self.assertIsNone(row["business_adjustment"])
        m.archive({"revision": m.store.entries()[1], "keys": added["keys"]})
        self.assertEqual(m.state()["entries"][0]["business_adjustment"]["rate"], .5)
        self.assertIsNone(m.state()["entries"][0]["business_adjustment"]["revenue"])

    def test_recollection_repairs_duplicate_day_and_excludes_missing_counts(self):
        db, _ = self.store.entries()
        day = date(2026, 8, 1)
        wb = load_workbook(self.store.result)
        ws = wb[db[0].sheet_title]
        ws.append([day, 0, 2, 0, 50000, 0])  # Duplicate of the fixture's first day.
        ws.append([date(2026, 8, 2), None, 2, None, 50000, None])
        ws.append([date(2026, 8, 3), 0, 2, 0, 50000, 0])
        wb.save(self.store.result)
        wb.close()
        m = manager.Manager(self.folder)
        key = entry_key(db[0])
        with patch.object(core, "BrowserCollector", FakeCollector):
            m.start("collect", {"revision": m.store.entries()[1], "keys": [key], "date": day.isoformat()})
            m.worker.join(10)
        self.assertEqual(m.job["normal"], 1)
        self.assertEqual([(r["date"], r["reserved"], r["revenue"]) for r in m.store.history(key)],
                         [("2026-08-01", 1, None), ("2026-08-03", 0, 0)])
        wb = load_workbook(self.store.result, read_only=True)
        try:
            raw = list(wb[db[0].sheet_title].values)[1:]
            self.assertEqual(sum(core.same_day(row[0], day) for row in raw), 1)
            self.assertIsNone(raw[1][1])
        finally:
            wb.close()

    def test_unit_won_amount_round_trip_to_history(self):
        e = self.store.entries()[0][0]
        m = manager.Manager(self.folder)
        key = entry_key(e)
        day = "2026-12-02"
        with patch.object(core, "BrowserCollector", DatedFakeCollector):
            m.start("collect", {"revision": m.store.entries()[1], "keys": [key], "date": day})
            m.worker.join(10)
        for amount in (0, 500, 1000):
            e = m.store.entries()[0][0]
            price = f"{amount}원" if amount < 1000 else str(amount)
            m.apply({"revision": m.store.entries()[1],
                     "edits": [{**asdict(e), "key": key, "price": price}]})
            row = m.state()["entries"][0]
            self.assertEqual(row["price_amount"], amount)
            self.assertEqual(row["business_adjustment"]["revenue"], amount)
            self.assertEqual(m.store.history(key)[-1]["revenue"], amount)
        self.assertIsNone(exact_price("25"))  # Unitless small legacy strings are ambiguous.

    def test_count_room_scope(self):
        e = core.DbEntry(2, "123456789", "Test", "Test", "50000", [f"ROOM-{i}" for i in range(8)])
        snap = {"roomCards": [{"title": r, "text": r + (" 예약마감" if i < 4 else " 예약 가능")} for i, r in enumerate(e.rooms)]}
        result = core.analyze_entry_snapshot(e, snap, core.normalize_words(core.DEFAULT_STATUS_WORDS), "matched", "")
        self.assertEqual((result.matched_count, result.reserved_count), (8, 4))

    def test_coupon_not_room(self):
        self.assertEqual(core.extract_detected_rooms({"roomCards": [{"title": "첫 예약 쿠폰"}, {"title": "A-1"}]}, core.normalize_words(core.DEFAULT_STATUS_WORDS)), ["A-1"])

    def test_url_safety_and_block(self):
        self.assertEqual(place_id("https://m.place.naver.com/accommodation/123456789/room"), "123456789")
        self.assertEqual(place_id("https://evil.test/place/123456789"), "")
        self.assertEqual(place_id("https://booking.naver.com/booking/3/bizes/123456789"), "")
        with self.assertRaises(RuntimeError):
            check_access("서비스 이용이 제한되었습니다")

    def test_http_csrf(self):
        m = manager.Manager(self.folder)
        server = manager.make_server(m, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with urlopen(url + "/api/state") as r:
                self.assertEqual(len(json.load(r)["entries"]), 3)
            with self.assertRaises(HTTPError) as exc:
                urlopen(Request(url + "/api/stop", data=b"{}"))
            self.assertEqual(exc.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_file_lock(self):
        with core.collection_run_lock(self.folder):
            with self.assertRaises(RuntimeError):
                self.apply([self.edit(price="50000원")])

    def test_own_csv_does_not_replace_precise_results(self):
        path = self.store.backup / "booking_run_20260905_151100_123456.csv"
        path.write_text("엑셀행,업체고유번호,중분류,상태\n2,123456789,오토캠핑,정상\n", encoding="utf-8-sig")
        self.assertEqual(self.store.legacy_results(), {})

    def test_transaction_rolls_back_second_file_failure(self):
        import os
        before_db, before_result = self.store.db.read_bytes(), self.store.result.read_bytes()
        original_replace = os.replace
        def fail_result(source, target):
            if Path(target) == self.store.result:
                raise PermissionError("Excel is open")
            return original_replace(source, target)
        with patch("booking_store.os.replace", side_effect=fail_result):
            with self.assertRaises(PermissionError):
                self.apply([self.edit(sheet_title="새로운 이름")])
        self.assertEqual(self.store.db.read_bytes(), before_db)
        self.assertEqual(self.store.result.read_bytes(), before_result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
