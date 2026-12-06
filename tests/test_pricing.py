import copy
import tempfile
import unittest
from dataclasses import asdict
from datetime import date
from pathlib import Path
from unittest.mock import patch

from test_manager import fixture, FakeCollector
from test_cloud import FakeBridge
from booking_manager import Manager, price_review_status, review_diagnosis
from booking_store import entry_key
from booking_pricing import apply_catalog_rates, nightly_max, nightly_exact, nightly_price_check
import naver_room_booking_upgraded as core
from cloud.runner import execute
from cloud.snapshot import pack, unpack


def card(title, price, detail="최소 1박", **extra):
    return {"title": title, "text": f"{title}\n{price}\n캠핑사이트, 기준 2인\n{detail}", **extra}


class PriceParsing(unittest.TestCase):
    def test_undated_price_cache_never_replaces_dated_booking_snapshot(self):
        collector = core.BrowserCollector(core.parse_date("2026-11-15"), [], False, 25, lambda _: None)
        bookings, prices = {"source": "bookings"}, {"source": "prices"}
        with patch.object(collector, "_read_snapshot", side_effect=[bookings, prices]) as read:
            dated_url, current = collector.get_snapshot("123456789")
            price_url, listed = collector.get_price_snapshot("123456789")
            self.assertIn("checkin=20261115", dated_url)
            self.assertNotIn("checkin=", price_url)
            self.assertIs(collector.get_snapshot("123456789")[1], current)
            self.assertIs(collector.get_price_snapshot("123456789")[1], listed)
            self.assertEqual(read.call_count, 2)

    def test_range_and_single(self):
        for text, expected in [("70,000 ~ 80,000원", 80000), ("70,000원~80,000원", 80000),
                               ("80000원", 80000), ("70,000～80,000원 Npay+", 80000),
                               ("70,000 ~\n부터\n 80,000원\n네이버페이", 80000)]:
            self.assertEqual(nightly_max(card("A-1", text)), expected)

    def test_no_guess_from_addons_discounts_and_specs(self):
        for text in ["추가 인원 30000원", "쿠폰 30000원", "80,000원부터", "9m X 6m", "예약마감", "0원"]:
            self.assertIsNone(nightly_max(card("A-1", text)))
        self.assertEqual(nightly_max(card("A-1", "80,000원\n추가요금\n100,000원")), 80000)

    def test_noise_and_multi_night_excluded(self):
        for title, detail in [("공지사항", "최소 1박"), ("캠크닉 G-11", "8시간 이용"),
                              ("쿠폰", ""), ("(2박) 사이트-6", "최소 2박"), ("A-1", "최소 3박")]:
            self.assertIsNone(nightly_max(card(title, "200,000원", detail)))

    def test_explicit_multi_night_price_units(self):
        self.assertEqual(nightly_max(card("(2박) 사이트-6", "1박 기준: 80000원", "최소 2박")), 80000)
        self.assertEqual(nightly_max(card("(2박) 사이트-6", "2박 총액: 140000~160000원", "최소 2박")), 80000)
        self.assertIsNone(nightly_max(card("[2박] 사이트-6", "160000원", "")))
        self.assertIsNone(nightly_max(card("(2박) 사이트-6", "2박 총액: 160001원", "최소 2박")))
        self.assertIsNone(nightly_max(card("쿠폰", "1박 기준: 80000원")))

    def test_known_room_can_omit_type_but_not_unit_or_day_use_evidence(self):
        known = card("A8", "70,000 ~\n부터\n80,000원", "", schemaVersion=3,
                     unitEvidence=True, overnightEvidence=False)
        self.assertIsNone(nightly_max(known))
        self.assertEqual(nightly_max(known, confirmed_room=True), 80000)
        self.assertIsNone(nightly_max({**known, "unitEvidence": False}, confirmed_room=True))
        self.assertIsNone(nightly_max({**known, "title": "캠크닉"}, confirmed_room=True))
        self.assertIsNone(nightly_max({**known, "title": "쿠폰"}, confirmed_room=True))

    def test_floorplan_note_on_confirmed_room_is_not_a_notice_product(self):
        known = card("T5 글램핑 (더블,트윈베드/배치도 확인)", "199,000 ~\n부터\n289,000원",
                     schemaVersion=3, unitEvidence=True, overnightEvidence=True)
        self.assertIsNone(nightly_max(known))
        self.assertEqual(nightly_max(known, confirmed_room=True), 289000)
        for title in ["배치도 확인", "(배치도 확인)", "공지사항 (배치도 확인)"]:
            self.assertIsNone(nightly_max({**known, "title": title}, confirmed_room=True))

    def test_exact_price_rejects_range_and_multiple_unlabelled_prices(self):
        for value in ["70,000~80,000원", "70,000 ~\n부터\n80,000원", "80,000원\n60,000원"]:
            self.assertIsNone(nightly_exact(card("A-1", value)))
        self.assertEqual(nightly_exact(card("A-1", "1박 기준: 60000원")), 60000)
        self.assertEqual(nightly_exact(card("[2박] A-1", "2박 총액: 120000원")), 60000)
        for title in ["쿠폰", "A 사이트(A1-A6)", "이용안내"]:
            self.assertIsNone(nightly_exact(card(title, "", priceAmount=80000, unitEvidence=True), confirmed_room=True))

    def test_price_missing_reason_distinguishes_closed_hidden_range_and_duration(self):
        hidden = card("A-1", "예약마감", availabilityState="closed", statusLabels=["예약마감"])
        self.assertEqual(nightly_price_check(hidden), {"amount": None, "issue": "closed_hidden"})
        self.assertEqual(nightly_price_check(card("A-1", "")), {"amount": None, "issue": "missing"})
        self.assertEqual(nightly_price_check(card("A-1", "70000~80000원")), {"amount": None, "issue": "range"})
        self.assertEqual(nightly_price_check(card("[2박] A-1", "160000원", "최소 2박")), {"amount": None, "issue": "duration"})
        self.assertEqual(nightly_price_check(card("A-1", "80000원")), {"amount": 80000, "issue": None})

    def test_review_diagnosis_keeps_pricing_separate_from_inventory_and_availability(self):
        result = {"status": "객실 금액 미확인 1개 · DB 금액 점검 필요", "room_checks": [{"price_amount": None}]}
        self.assertEqual(review_diagnosis({"result": result}), ("pricing", 1))
        saved = {**result, "status": "수정 저장 완료 · 재수집 대기", "previous_status": result["status"]}
        self.assertEqual(review_diagnosis({"result": saved, "review_recollection_pending": True}), ("pricing", 1))
        self.assertEqual(review_diagnosis({"result": {"status": "예약마감 관측 · 실제 매진 미확인", "matched": 2}}), ("availability", 2))
        self.assertEqual(review_diagnosis({"result": result, "proposal": {"added": ["A-3"]}}), ("inventory", 1))

    def test_review_identifies_unreachable_listing_and_partial_inventory(self):
        result = {"status": "예약 상품 미확인", "matched": 0, "missing": 2}
        self.assertEqual(review_diagnosis({"result": result, "room_inventory": [{"room": "A1~A2"}],
                                           "proposal": {"error": "예약 페이지 미확인"}}), ("source", 2))
        result.update(status="일부 매칭 실패", matched=3, missing=1, diagnosis={"missing": ["A2"]})
        self.assertEqual(review_diagnosis({"result": result}), ("inventory", 1))
        checks = [{"price_amount": None, "price_issue": "closed_hidden", "detail_check": state}
                  for state in ("verified", "deferred", "unavailable")]
        self.assertIn("상품 상세 재조회 필요 2개", price_review_status(checks))


class PricingIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.m = Manager(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def save(self, index=0, **changes):
        row = self.m.state()["entries"][index]
        return self.m.apply({"revision": self.m.store.entries()[1], "edits": [{**row, **changes}]})

    def collect(self, collector=FakeCollector):
        row = self.m.state()["entries"][0]
        with patch.object(core, "BrowserCollector", collector):
            execute(FakeBridge(), self.m, {"kind": "collect", "payload": {
                "keys": [row["key"]], "revision": self.m.store.entries()[1], "date": "2026-11-15"}})

    def test_price_only_updates_excel_and_preserves_collection(self):
        self.collect()
        key = self.m.state()["entries"][0]["key"]
        before = copy.deepcopy(self.m.data["results"][key])
        old_history = self.m.store.history(key)[0]
        self.save(price="80000")
        row = self.m.state()["entries"][0]
        self.assertFalse(row["changed"])
        self.assertFalse(row["result"]["stale"])
        self.assertEqual(row["result"]["checked_at"], before["checked_at"])
        self.assertEqual((row["result"]["reserved"], row["result"]["total"]), (1, 2))
        history = self.m.store.history(key)
        self.assertEqual(history[0], old_history)
        self.assertEqual((history[-1]["price"], history[-1]["revenue"]), (80000, 80000))
        wb = core.load_workbook(self.m.store.result)
        self.assertEqual(wb[core.STATUS_SHEET_NAME].cell(2, 10).value, 80000)
        wb.close()
        with tempfile.TemporaryDirectory() as directory:
            unpack(pack(self.m), directory)
            reopened = Manager(directory)
            self.assertFalse(reopened.state()["entries"][0]["result"]["stale"])
            self.assertEqual(reopened.store.meta["price_policy"][key]["mode"], "manual")

    def test_price_edit_does_not_hide_existing_issues_or_pending_rooms(self):
        self.collect()
        key = self.m.state()["entries"][0]["key"]
        self.m.data["results"][key]["status"] = "객실 확인 필요"
        self.save(price="80000")
        self.assertEqual(self.m.state()["entries"][0]["result"]["status"], "객실 확인 필요")
        self.save(rooms=["A-1", "new room"])
        self.save(price="90000")
        row = self.m.state()["entries"][0]
        self.assertTrue(row["changed"])
        self.assertTrue(row["result"]["superseded"])

    def test_price_and_rooms_still_need_collection(self):
        self.collect()
        self.save(price="80000", rooms=["A-1"])
        self.assertTrue(self.m.state()["entries"][0]["changed"])

    def test_identical_manual_confirmation_still_clears_old_proposal(self):
        self.save(room_authority="manual")
        self.collect()
        key = self.m.state()["entries"][0]["key"]
        self.m.data["proposals"][key] = {"error": "old review"}
        self.save()
        self.assertIsNone(self.m.state()["entries"][0]["proposal"])

    def test_manual_price_survives_rename_and_clear_releases(self):
        self.save(price="80000")
        old = self.m.state()["entries"][0]["key"]
        self.save(sheet_title="renamed", price="90000")
        key = self.m.state()["entries"][0]["key"]
        self.assertNotIn(old, self.m.store.meta["price_policy"])
        self.assertEqual(self.m.store.meta["price_policy"][key]["mode"], "manual")
        self.save(price="")
        self.assertEqual(self.m.store.meta["price_policy"][key]["mode"], "auto_max")

    def test_selected_date_prices_sum_reserved_units_without_rewriting_db(self):
        class PricedCollector(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                for item in snapshot["roomCards"]:
                    amount = 80000 if item["title"] == "A-1" else 90000
                    item["text"] = item["text"].replace("50000원", f"{amount}원")
                return url, snapshot
            def get_price_snapshot(self, company):
                raise AssertionError("undated maximum must not replace selected-date prices")
        self.collect(PricedCollector)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["price"], "5만원")
        self.assertEqual(row["rooms"], ["A-1", "A-2"])
        self.assertEqual(row["result"]["status"], "정상")
        self.assertFalse(row["result"]["stale"])
        self.assertEqual(row["result"]["revenue"], 80000)
        self.assertEqual([check["price_amount"] for check in row["result"]["room_checks"]], [80000, 90000])
        self.assertEqual(self.m.store.history(row["key"])[-1]["revenue"], 80000)
        self.save(price="80000")
        self.collect(PricedCollector)
        self.assertEqual(self.m.state()["entries"][0]["price"], "80000")

    def test_room_catalog_maxima_are_estimates_with_separate_dated_quotes(self):
        class Dated(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                for index, item in enumerate(snapshot["roomCards"], 1):
                    path = f"/booking/3/bizes/44/items/{index}"
                    item.update(itemKey="product:" + path, schemaVersion=3, unitEvidence=True, overnightEvidence=True,
                                itemUrl=f"https://m.booking.naver.com{path}?startDate=2026-11-15&endDate=2026-11-16",
                                availabilityState="closed" if item["reserved"] else "available")
                    if item["reserved"]:
                        item["text"] = item["text"].replace("50000원", "")
                return url, snapshot

        key = self.m.state()["entries"][0]["key"]
        old_history = self.m.store.history(key)
        rates = {f"product:/booking/3/bizes/44/items/{i}": {
            "title": name, "amount": high, "min_amount": low, "max_amount": high, "basis": "catalog_high",
            "checked_at": "2026-11-15T07:00:00+09:00", "source_url": "https://m.booking.naver.com/booking/3/bizes/44"}
            for i, name, low, high in [(1, "A-1", 70000, 95000), (2, "A-2", 120000, 120000)]}
        self.m.store.meta["catalog_prices"] = {key: rates}
        self.m.store.save_meta()
        self.assertEqual(self.m.store.history(key), old_history)
        self.collect(Dated)
        result = self.m.state()["entries"][0]["result"]
        self.assertEqual((result["status"], result["reserved"], result["revenue"]), ("정상", 1, 95000))
        self.assertEqual([(r["room"], r["price_amount"], r["price_source"], r["observed_price_amount"])
                          for r in result["room_checks"]], [("A-1", 95000, "catalog_high", None),
                          ("A-2", 120000, "catalog_high", 50000)])
        self.assertEqual(result["room_checks"][0]["catalog_price"]["min_amount"], 70000)
        self.assertEqual(result["reservation_fact"], {"reserved": 1, "total": 2, "revenue": 95000})
        self.assertEqual(self.m.store.history(key)[0], old_history[0])
        self.assertEqual(self.m.store.history(key)[-1]["revenue"], 95000)
        rates[next(iter(rates))].update(amount=103000, max_amount=103000)
        self.m.store.save_meta()
        reopened = Manager(self.folder)
        self.assertEqual(reopened.state()["entries"][0]["result"]["room_checks"][0]["catalog_price"]["amount"], 95000)
        self.assertEqual(reopened.store.history(key)[-1]["revenue"], 95000)
        self.save(price="85000", unit_prices={"A-1": 90000})
        self.collect(Dated)
        result = self.m.state()["entries"][0]["result"]
        self.assertEqual([(r["price_source"], r["price_amount"], r["catalog_price"]["amount"]) for r in result["room_checks"]],
                         [("manual", 90000, 103000), ("manual", 85000, 120000)])

    def test_catalog_price_requires_one_dated_identity_and_effective_room_rate(self):
        key = "product:/booking/3/bizes/44/items/1"
        url = "https://m.booking.naver.com/booking/3/bizes/44"
        day = date(2026, 11, 15)
        check = {"matched": True, "identity_item_key": key, "price_amount": None,
                 "source_url": url + "/items/1?startDate=2026-11-15&endDate=2026-11-16"}
        record = {"title": "A-1", "amount": 92000, "min_amount": 63000, "max_amount": 92000, "basis": "catalog_high",
                  "checked_at": "2026-11-15T07:00:00+09:00", "source_url": url}
        for bad_check, bad_record in [
                ({"matched": False}, {}), ({"identity_item_key": key+"0"}, {}),
                ({"source_url": url+"/items/1"}, {}), ({"source_url": check["source_url"].replace("11-15", "11-14")}, {}),
                ({}, {"checked_at":"2026-11-15T15:00:01+00:00"}), ({}, {"checked_at":"2026-11-15T07:00:00"}),
                ({}, {"source_url": url+"2"}), ({}, {"source_url": url+"?startDate=2026-11-15"}),
                ({}, {"amount": 0}), ({}, {"amount": 300000}), ({}, {"min_amount": 100000}),
                ({}, {"basis": "room_type"}), ({}, {"min_amount": True})]:
            probe = {**check, **bad_check}
            apply_catalog_rates([probe], {key: {**record, **bad_record}}, day)
            self.assertIsNone(probe["price_amount"], (bad_check, bad_record))
        dupes = [check.copy(), check.copy()]
        apply_catalog_rates(dupes, {key: record}, day)
        self.assertTrue(all("catalog_price" not in row for row in dupes))

    def test_catalog_rate_follows_section_rename_only_within_property(self):
        e = self.m.state()["entries"][0]
        rates = {"product:/booking/3/bizes/44/items/1": {"amount": 87000}}
        self.m.store.meta["catalog_prices"] = {e["key"]: rates}
        self.m.store.save_meta()
        self.save(sheet_title="명칭 변경")
        renamed_key = self.m.state()["entries"][0]["key"]
        self.assertEqual(self.m.store.meta["catalog_prices"], {renamed_key: rates})
        with self.assertRaisesRegex(ValueError, "기존 업체번호"):
            self.save(company_id="876543210")
        self.assertEqual(self.m.store.meta["catalog_prices"], {renamed_key: rates})

    def test_verified_history_keeps_missing_room_estimate_blank(self):
        wb = core.load_workbook(self.m.store.result)
        sheet = wb["오토캠핑"]
        sheet.cell(1, 7, core.OCCUPANCY_EVIDENCE_HEADER)
        sheet.append([date(2026, 11, 15), 2, 2, 1, 70000, None, "verified"])
        sheet.append([date(2026, 11, 16), 1, 2, 0.5, 60000, None])
        history = core.read_result_history_from_ws(sheet)
        self.assertIsNone(history[-2]["revenue"])
        self.assertEqual(history[-1]["revenue"], 60000)
        wb.close()

    def test_unconfirmed_or_missing_price_keeps_previous(self):
        class EmptyCollector(FakeCollector):
            def get_price_snapshot(self, company):
                return "", {"listingStable": True, "roomCards": [card("A-1", "예약마감")]}
        self.collect(EmptyCollector)
        self.assertEqual(self.m.state()["entries"][0]["price"], "5만원")

    def test_known_dated_room_with_untyped_undated_price(self):
        class UntypedCollector(FakeCollector):
            def get_price_snapshot(self, company):
                return "", {"listingStable": True, "roomCards": [
                    card("A-1", "70000~80000원", "", schemaVersion=3,
                         unitEvidence=True, overnightEvidence=False)]}
        self.collect(UntypedCollector)
        self.assertEqual(self.m.state()["entries"][0]["price"], "5만원")
        self.assertEqual(self.m.state()["entries"][0]["result"]["revenue"], 50000)

    def test_price_does_not_turn_partial_room_matching_into_success(self):
        class PartialCollector(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                snapshot["roomCards"] = [c for c in snapshot["roomCards"] if c["title"] != "A-2"]
                return url, snapshot
            def get_price_snapshot(self, company):
                return "", {"listingStable": True, "roomCards": [card("A-1", "80000원")]}
        self.collect(PartialCollector)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["price"], "5만원")
        self.assertEqual(row["result"]["missing"], 1)
        self.assertNotEqual(row["result"]["status"], "정상")
        self.assertEqual(self.m.store.history(row["key"])[-1]["date"], "2026-11-15")
        self.assertIsNone(self.m.store.history(row["key"])[-1]["reserved"])

    def test_price_save_failure_rolls_back_workbooks_and_policy(self):
        import os
        self.collect()
        db, result = self.m.store.db.read_bytes(), self.m.store.result.read_bytes()
        state = copy.deepcopy(self.m.data["results"])
        replace = os.replace
        def fail(source, target):
            if Path(target) == self.m.store.result:
                raise PermissionError("locked workbook")
            return replace(source, target)
        with patch("booking_store.os.replace", side_effect=fail), self.assertRaises(PermissionError):
            self.save(price="80000")
        self.assertEqual(self.m.store.db.read_bytes(), db)
        self.assertEqual(self.m.store.result.read_bytes(), result)
        self.assertEqual(self.m.data["results"], state)
        self.assertFalse(self.m.store.meta.get("price_policy"))

    def test_missing_current_price_excludes_all_counts_and_preserves_database(self):
        class MissingPrice(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                snapshot["roomCards"][1]["text"] = snapshot["roomCards"][1]["text"].replace("50000원", "금액 미정")
                return url, snapshot
        before = self.m.store.db.read_bytes()
        self.collect(MissingPrice)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["result"]["priced_rooms"], 1)
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertFalse(row["result"]["pricing_verified"])
        self.assertEqual(row["review_kind"], "source")
        self.assertIsNone(row["result"]["reserved"])
        self.assertIsNone(row["business_adjustment"])
        self.assertEqual(self.m.store.db.read_bytes(), before)

    def test_review_saves_unit_prices_only_and_recollects_verified_sum(self):
        self.collect()
        row = self.m.state()["entries"][0]
        self.m.apply({"revision": self.m.state()["revision"], "review_edit": True, "edits": [
            {**row, "price": "", "price_mode": "auto", "unit_prices": {"A-1": 71000, "A-2": 82000}}]})
        row = self.m.state()["entries"][0]
        self.assertTrue(row["review_recollection_pending"])
        self.assertFalse(row["review_recollection_attempted"])
        self.assertIsNone(row["business_adjustment"])
        self.collect()
        row = self.m.state()["entries"][0]
        self.assertFalse(row["review_recollection_pending"])
        self.assertEqual(row["result"]["revenue"], 71000)
        self.assertEqual(row["result"]["room_checks"][0]["price_source"], "manual")
        self.assertEqual(row["result"]["room_checks"][0]["observed_price_amount"], 50000)
        self.assertEqual(self.m.store.history(row["key"])[-1]["revenue"], 71000)
        with tempfile.TemporaryDirectory() as directory:
            unpack(pack(self.m), directory)
            reopened = Manager(directory)
            self.assertEqual(reopened.state()["entries"][0]["unit_prices"], {"A-1": 71000, "A-2": 82000})

    def test_unit_prices_follow_names_and_reject_invalid_or_unknown_rooms(self):
        row = self.m.state()["entries"][0]
        for prices in [{"A-1": -1}, {"A-1": True}, {"missing": 50000}, {"A-1": 1.2}]:
            with self.assertRaisesRegex(ValueError, "객실별 금액"):
                self.save(unit_prices=prices)
        self.save(unit_prices={"A-1": 60000, "A-2": 70000})
        self.save(rooms=["A-1"], unit_prices={"A-1": 60000})
        self.assertEqual(self.m.state()["entries"][0]["unit_prices"], {"A-1": 60000})
        self.save(unit_prices={})
        self.assertEqual(self.m.state()["entries"][0]["unit_prices"], {})

    def test_saved_review_stays_pending_when_site_is_closed_without_room_verification(self):
        row = self.m.state()["entries"][0]
        self.m.apply({"revision": self.m.state()["revision"], "review_edit": True, "edits": [
            {**row, "price_mode": "manual", "price": "60000"}]})
        class ClosedCollector(FakeCollector):
            def get_snapshot(self, company):
                return "https://m.place.naver.com", {"occupancy_evidence": "closed", "occupancy_issue": "휴장 확인", "roomCards": []}
        self.collect(ClosedCollector)
        row = self.m.state()["entries"][0]
        self.assertTrue(row["review_recollection_pending"])
        self.assertTrue(row["review_recollection_attempted"])
        self.assertFalse(row["result"]["counting_eligible"])

    def test_manual_list_keeps_names_but_new_physical_room_requires_review(self):
        self.save(room_authority="manual", price="50000", price_mode="manual")
        class AddedRoom(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                for index, item in enumerate(snapshot["roomCards"], 1):
                    item.update(itemKey=f"product:/booking/3/bizes/777/items/{index}", schemaVersion=3,
                                unitEvidence=True, overnightEvidence=True)
                snapshot["roomCards"].append({"title": "A-3", "text": "A-3\n캠핑사이트\n최소 1박\n50000원",
                    "itemKey": "product:/booking/3/bizes/777/items/5", "schemaVersion": 3,
                    "unitEvidence": True, "overnightEvidence": True})
                return url, snapshot
        before = self.m.store.db.read_bytes()
        self.collect(AddedRoom)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["rooms"], ["A-1", "A-2"])
        self.assertEqual(row["proposal"]["added"], ["A-3"])
        self.assertIn({"title": "A-3", "itemKey": "product:/booking/3/bizes/777/items/5",
                       "reason": "수기 등록 목록 밖 · 이 분류의 집계 제외"}, row["proposal"]["excluded"])
        self.assertEqual(row["review_kind"], "inventory")
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertEqual(self.m.store.db.read_bytes(), before)

    def test_manual_list_cannot_hide_new_grouped_booking_product(self):
        self.save(room_authority="manual", price="50000", price_mode="manual")
        identity = "product:/booking/3/bizes/777/items/5"
        class AddedGroup(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                snapshot["roomCards"].append({"title": "C 사이트(C1-C4)", "text": "C 사이트(C1-C4)\n캠핑사이트\n최소 1박\n50000원",
                    "itemKey": identity, "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True})
                return url, snapshot
        before = self.m.store.db.read_bytes()
        self.collect(AddedGroup)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["rooms"], ["A-1", "A-2"])
        self.assertEqual([item["title"] for item in row["proposal"]["review"]], ["C 사이트(C1-C4)"])
        self.assertEqual(row["review_kind"], "inventory")
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertEqual(self.m.store.db.read_bytes(), before)
        # Older snapshots lacked the product ID and called both exclusions owner choices.
        old_exclusions = [{"title": "C 사이트(C1-C4)", "reason": "사용자가 제외한 상품"}]
        result = self.m.data["results"][row["key"]]
        self.m.data["proposals"][row["key"]]["excluded"] = old_exclusions
        result["excluded_items"] = old_exclusions
        self.m.data["catalogs"][row["company_id"]]["checked_at"] = result["checked_at"]
        restored = self.m.state()["entries"][0]
        self.assertEqual(restored["proposal"]["excluded"], [
            {"title": "C 사이트(C1-C4)", "reason": "수기 등록 목록 밖 · 이 분류의 집계 제외", "itemKey": identity}])
        self.assertEqual(restored["result"]["excluded_items"], restored["proposal"]["excluded"])
        self.assertEqual(result["excluded_items"], old_exclusions)
        # An explicit owner's exclusion remains different from implicit manual-list filtering.
        self.m.store.meta.setdefault("room_rules", {}).setdefault(row["company_id"], {})[identity] = {"mode": "exclude"}
        self.collect(AddedGroup)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["result"]["status"], "정상")
        self.assertTrue(row["result"]["counting_eligible"])
        self.assertFalse(row["proposal"]["review"])
        self.assertIn({"title": "C 사이트(C1-C4)", "itemKey": identity, "reason": "사용자가 제외한 상품"},
                      row["proposal"]["excluded"])

    def test_manual_list_keeps_new_room_type_in_review(self):
        self.save(room_authority="manual", price="50000", price_mode="manual")
        class AddedType(FakeCollector):
            def get_snapshot(self, company):
                url, snapshot = super().get_snapshot(company)
                snapshot["roomCards"].append({"title": "가든 카라반", "text": "가든 카라반\n카라반\n최소 1박\n50000원",
                    "itemKey": "product:/booking/3/bizes/777/items/5", "schemaVersion": 3,
                    "unitEvidence": True, "overnightEvidence": True, "occupancyScope": "room_type"})
                return url, snapshot
        self.collect(AddedType)
        row = self.m.state()["entries"][0]
        self.assertEqual([item["title"] for item in row["proposal"]["review"]], ["가든 카라반"])
        self.assertEqual(row["review_kind"], "inventory")
        self.assertFalse(row["result"]["counting_eligible"])

    def test_closed_hidden_prices_stay_reviewed_without_repeating_the_same_page(self):
        reads = []
        class HiddenPrice(FakeCollector):
            def get_snapshot(self, company):
                reads.append(company)
                url, snapshot = super().get_snapshot(company)
                item = snapshot["roomCards"][0]
                item.update(availabilityState="closed", statusLabels=["매진"],
                            itemUrl="https://m.booking.naver.com/booking/3/bizes/777/items/1")
                item["text"] = item["text"].replace("50000원", "")
                return url, snapshot
            refresh_snapshot = recheck_snapshot = get_snapshot
        row = self.m.state()["entries"][0]
        with patch.object(core, "BrowserCollector", HiddenPrice):
            _, job = execute(FakeBridge(), self.m, {"kind": "collect", "payload": {
                "keys": [row["key"]], "revision": self.m.state()["revision"], "date": "2026-11-15", "auto_review": True}})
        row = self.m.state()["entries"][0]
        self.assertIn("마감 객실 1개 · 원본에 금액 미표시", row["result"]["status"])
        self.assertEqual((row["review_kind"], row["review_reason_type"], row["review_blocked_count"]), ("source", "pricing", 1))
        check = row["result"]["room_checks"][0]
        self.assertEqual(check["price_issue"], "closed_hidden")
        self.assertEqual(check["availability_state"], "closed")
        self.assertTrue(check["sale_confirmed"])
        self.assertEqual(check["source_url"], "https://m.booking.naver.com/booking/3/bizes/777/items/1")
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertEqual(job["auto_review"]["deferred_pricing"], 1)
        self.assertEqual(reads, [row["company_id"]])

    def test_duplicate_long_stay_db_items_show_inventory_action_without_changing_db(self):
        row = self.m.state()["entries"][0]
        rooms = ["1번 더블룸", "[연박특가] 1번 더블룸", "2번 더블룸"]
        self.m.store.apply({"revision": self.m.state()["revision"], "edits": [
            {"key": row["key"], "rooms_only": True, "rooms": rooms, "room_authority": "auto"}]})
        class DuplicateTariffs(FakeCollector):
            def get_snapshot(self, company):
                cards = []
                for index, title in enumerate(rooms, 1):
                    closed = "연박특가" in title
                    cards.append({"title": title, "text": title + "\n일반객실, 기준 2인 (최대 3인)\n최소 1박\n" + ("예약마감" if closed else "80000원"),
                        "itemKey": f"product:/booking/3/bizes/777/items/{index}", "schemaVersion": 3,
                        "unitEvidence": True, "overnightEvidence": True,
                        "availabilityState": "closed" if closed else "available", "statusLabels": ["예약마감"] if closed else []})
                return "https://m.place.naver.com", {"roomCards": cards, "listingStable": True, "occupancy_evidence": "verified"}
            refresh_snapshot = recheck_snapshot = get_snapshot
        before = self.m.store.db.read_bytes()
        self.collect(DuplicateTariffs)
        row = self.m.state()["entries"][0]
        self.assertEqual(row["result"]["status"], "연박특가 중복 1개 · DB 목록 확인 필요")
        self.assertTrue(any("매칭 2/3 · 연박특가 중복" in line["text"] for line in self.m.job["logs"]))
        self.assertEqual(row["review_reason_type"], "inventory")
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertEqual(row["rooms"], rooms)
        self.assertEqual(self.m.store.db.read_bytes(), before)

        # With one entirely mapped section, the approved tariff remains in the
        # DB while the two independent rooms determine occupancy and revenue.
        self.m.store.meta["archived"].append(self.m.state()["entries"][1]["key"])
        self.m.data["room_bindings"][row["key"]] = {
            core.normalize_name(name).casefold(): f"product:/booking/3/bizes/777/items/{index}"
            for index, name in enumerate(rooms, 1)}
        class PricedRooms(DuplicateTariffs):
            def get_snapshot(self, company):
                url, source = super().get_snapshot(company)
                source["roomCards"][2].update(availabilityState="closed", reserved=True, statusLabels=["매진"])
                return url, source
            refresh_snapshot = recheck_snapshot = get_snapshot
        self.collect(PricedRooms)
        state = self.m.state()
        saved = next(e for e in state["entries"] if e["key"] == row["key"])
        r = saved["result"]
        self.assertEqual((r["status"], r["db_count"], r["physical_room_count"], r["matched"]), ("정상", 3, 2, 2))
        self.assertEqual((r["reserved"], r["total"], r["revenue"]), (1, 2, 80000))
        self.assertEqual(r["duplicate_rate_plans"], {rooms[1]: rooms[0]})
        self.assertTrue(any("마감 1/2, 매칭 2/2 (DB 등록 3개, 연박 요금제 제외 1개) · 정상" in line["text"]
                            for line in state["job"]["logs"]))
        self.assertEqual(saved["business_adjustment"]["rate"], .5)
        self.assertEqual(saved["rooms"], rooms)
        self.assertEqual(self.m.store.db.read_bytes(), before)
        import io
        from openpyxl import load_workbook
        from booking_business import workbook_bytes
        book = load_workbook(io.BytesIO(workbook_bytes(self.m.store.result, state, {})), data_only=True)
        try:
            tariff = next(values for values in book["동별 단가"].values if values[3] == rooms[1])
            self.assertEqual((tariff[6], tariff[7]), ("연박 요금제 · 객실 수 제외", None))
            history = next(values for values in book[saved["sheet_title"]].values if str(values[0]).startswith(r["date"]))
            self.assertEqual(history[1:4], (1, 2, .5))
        finally:
            book.close()

    def test_room_type_closure_remains_observed_closed_without_claiming_available(self):
        entry = self.m.store.entries()[0][0]
        cards = [{"title": room, "text": room + "\n캠핑사이트\n최소 1박\n50000원",
                  "itemKey": f"product:/booking/3/bizes/777/items/{index}", "schemaVersion": 3,
                  "unitEvidence": True, "overnightEvidence": True, "occupancyScope": "room_type",
                  "availabilityState": "closed", "statusLabels": ["예약마감"]}
                 for index, room in enumerate(entry.rooms, 1)]
        result = core.analyze_entry_snapshot(entry, {"roomCards": cards, "occupancy_evidence": "verified"}, [], "matched", "")
        self.assertEqual(result.occupancy_evidence, "unknown")
        self.assertEqual(result.reserved_rooms, [])
        checks = self.m._room_checks(entry, cards, result)
        self.assertTrue(all(check["availability_state"] == "closed" for check in checks))
        self.assertTrue(all(check["sale_confirmed"] is False for check in checks))
        self.assertTrue(all(check["reserved"] is None for check in checks))

    def test_latest_source_error_excludes_previous_verified_result(self):
        self.collect()
        before = self.m.state()["entries"][0]["result"]
        class FailedCollector(FakeCollector):
            def get_snapshot(self, company):
                raise RuntimeError("원본 접근 실패")
        self.collect(FailedCollector)
        row = self.m.state()["entries"][0]
        self.assertFalse(row["result"]["counting_eligible"])
        self.assertIsNone(row["result"]["revenue"])
        self.assertEqual(row["result"]["previous_verified"]["reserved"], before["reserved"])
        self.assertEqual(row["review_kind"], "source")
        self.assertIsNone(row["business_adjustment"])


if __name__ == "__main__":
    unittest.main()
