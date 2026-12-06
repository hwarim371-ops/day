import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_business import assess, desk_history, historical_zero_sales, history_review_marker, reviewed_histories, selected_sales_summary, unique_dated_entries
from booking_daily_report import add_daily_report
from booking_manager import Manager, PARSER_VERSION
from company_report import add_company_views

DAY = "2026-12-06"


def entry(company="42", booked_price=None):
    rooms = []
    for index in range(1, 4):
        path = f"/booking/3/bizes/23/items/{index}"
        sold = index == 1
        rooms.append({"room": f"데크 {index}", "item_key": "product:" + path,
                      "source_url": f"https://booking.naver.com{path}?startDate={DAY}&endDate=2026-12-07",
                      "availability_state": "closed" if sold else "available", "sale_confirmed": sold,
                      "price_amount": booked_price if sold else None, "price_source": "manual" if sold and booked_price else None,
                      "registered": index < 3})
    sales = {"date": DAY, "reserved": 1, "available": 2, "total": 3, "revenue": booked_price,
             "priced_reserved": int(booked_price is not None), "registered": 3, "added": 1, "rooms": rooms}
    return {"key": company, "company_id": company, "sheet_title": company, "major": "캠핑장",
            "rooms": ["데크 1", "데크 2", "미개방 데크"],
            "result": {"date": DAY, "checked_at": DAY + "T10:00:00", "status": "목록 일부 미확인",
                       "occupancy_evidence": "unknown", "selected_day_sales": sales}}


class SelectedDayReport(unittest.TestCase):
    def test_complete_zero_without_prices_survives_legacy_history_and_workbook(self):
        camp = entry()
        camp["rooms"] = ["데크 1", "데크 2", "데크 3"]
        receipt = {"date": DAY, "checked_at": DAY + "T12:30:00", "db_count": 3, "total": 3,
                   "reserved": 0, "revenue": None, "occupancy_evidence": "verified", "status": "정상",
                   "reservation_fact": {"reserved": 0, "total": 3, "revenue": None}}
        camp["result"] = receipt.copy()
        days = {camp["key"]: [receipt.copy()]}
        state = {"today": DAY, "entries": [camp]}
        summary = desk_history(days, DAY)["historyByKey"][camp["key"]][0]["selected_day_sales"]
        self.assertEqual((summary["reserved"], summary["registered"], summary["unknown"], summary["revenue"]),
                         (0, 3, 0, 0))
        wb = Workbook()
        add_daily_report(wb, state, days)
        self.assertEqual(list(wb["당일 업체 집계"].values)[1][3:9], (3, 0, 3, 0.0, 0, 0))
        add_company_views(wb, state, days)
        self.assertEqual(list(wb["업체별 현황"].values)[1][18:23], (0, 3, 0, 0, 0))
        self.assertNotIn("selected_day_sales", camp["result"])
        self.assertNotIn("selected_day_sales", days[camp["key"]][0])
        wb.close()
        price_pending = {**receipt, "total": None, "reserved": None, "missing": 0, "inventory_verified": True,
                         "occupancy_evidence": "unknown", "status": "객실 금액 미확인 3개 · DB 금액 확인 필요"}
        self.assertEqual(historical_zero_sales(price_pending, DAY)["revenue"], 0)
        for update in ({"date": "2026-12-05"}, {"selected_day_sales": None}, {"total": 2}, {"db_count": 4},
                       {"counting_eligible": False}, {"review_recollection_pending": True}, {"stale": True},
                       {"occupancy_evidence": "closed"}, {"status": "오류: 수집 실패"},
                       {"occupancy_evidence": "unknown", "status": "예약 화면 조회 실패", "total": None}):
            self.assertIsNone(historical_zero_sales({**receipt, **update}, DAY), update)

    def test_summary_survives_pending_attempt_and_only_same_day_replaced(self):
        e = dict(entry(), changed=True, review_recollection_pending=True, review_recollection_attempted=True)
        e["result"]["stale"] = True
        raw = {"date": "2026-12-05", "total": 5, "reserved": 4}
        history = reviewed_histories({"42": [raw]}, [e])
        marker = history["42"][1]
        self.assertIsNone(marker["reserved"])
        self.assertEqual(marker["selected_day_sales"]["reserved"], 1)
        self.assertIsNone(marker["selected_day_sales"]["revenue"])
        self.assertNotIn("rooms", marker["selected_day_sales"])
        for disabled in (dict(e, review_recollection_attempted=False),
                         dict(e, result={**e["result"], "superseded": True}),
                         dict(e, result={**e["result"], "date": "2026-12-07"})):
            self.assertIsNone(history_review_marker(disabled)["selected_day_sales"])
        updated = reviewed_histories(history, [dict(e, review_recollection_attempted=False)])
        points = desk_history(updated, DAY)["historyByKey"]["42"]
        self.assertEqual(points[0]["reserved"], 4)
        self.assertIsNone(points[1]["selected_day_sales"])

    def test_healthy_summary_merges_with_existing_observation(self):
        e = entry(booked_price=50000)
        e["result"].update(occupancy_evidence="verified", status="정상")
        histories = {"42": [{"date": DAY, "total": 2, "reserved": 1, "revenue": 80000}]}
        record, = reviewed_histories(histories, [e])["42"]
        self.assertEqual((record["total"], record["revenue"], record["business_adjustment"]["total"]), (2, 80000, 2))
        self.assertEqual(record["selected_day_sales"]["total"], 3)
        selected, = desk_history({"42": [record]}, DAY)["historyByKey"]["42"]
        self.assertIsNone(selected["selected_day_sales"]["revenue"])

    def test_old_quotes_preserve_bookings_without_publishing_an_estimate(self):
        e = entry(booked_price=88000)
        old_sales = e["result"]["selected_day_sales"]
        old_sales["rooms"][0]["price_source"] = "selected_date"
        original = copy.deepcopy(e)
        history = {"42": [{"date": DAY, "selected_day_sales": {k: v for k, v in old_sales.items() if k != "rooms"}}]}
        summary = desk_history(history, DAY)["historyByKey"]["42"][0]["selected_day_sales"]
        self.assertIsNone(summary)  # A compact legacy receipt cannot assign its unregistered sale.
        wb = Workbook()
        add_company_views(wb, {"entries": [e], "today": DAY}, history)
        for title in ("업체별 현황", "업체별 일별 추이"):
            self.assertEqual(list(wb[title].values)[1][18:23], (1, 3, 1/3, None, 0))
        add_daily_report(wb, {"entries": [e]}, history)
        row = list(wb["당일 객실 근거"].values)[1]
        self.assertEqual(row[5:9], ("예약 완료", None, None, None))
        self.assertEqual(e, original)
        self.assertEqual(history["42"][0]["selected_day_sales"]["revenue"], 88000)
        wb.close()

    def test_compact_ledger_summary_retains_verified_amount_and_booked_count(self):
        e = entry(booked_price=50000)
        e["result"].update(price_basis="ledger", pricing_verified=False, counting_eligible=True,
                           status="정상", occupancy_evidence="verified")
        e["result"]["selected_day_sales"]["price_basis"] = "ledger"
        saved = history_review_marker(e)
        summary = desk_history({"42": [saved]}, DAY)["historyByKey"]["42"][0]["selected_day_sales"]
        self.assertEqual((summary["price_basis"], summary["reserved"], summary["revenue"]), ("ledger", 1, None))
        self.assertNotIn("occupancy_evidence", saved)

    def test_store_retains_partial_day_under_matching_token_and_rejects_superseded_retry(self):
        for token, expected in [("same", True), ("newer", False)]:
            with self.subTest(token=token):
                manager = Manager.__new__(Manager)
                old = dict(entry()["result"], review_recollection_token="same", fingerprint="f", rules_revision="r",
                           parser_version=PARSER_VERSION)
                manager.data = {"results": {"42": old}, "catalog_evidence": {}, "history_reviews": {}}
                manager.store = SimpleNamespace(meta={"review_recollection_pending": {"42": token}})
                rooms = [{**r, "source_url": r["source_url"].split("?")[0] + "?startDate=2026-12-07&endDate=2026-12-08"}
                         for r in old["selected_day_sales"]["rooms"]]
                new = {**old, "date": "2026-12-07", "selected_day_sales": dict(old["selected_day_sales"], date="2026-12-07", rooms=rooms)}
                manager._record_observation("42", new)
                days = manager.data["history_reviews"]["42"]
                self.assertEqual(bool(days[DAY]["selected_day_sales"]), expected)
                self.assertEqual(bool(days["2026-12-07"]["selected_day_sales"]), expected)

    def test_current_company_uses_all_operating_sections_and_keeps_missing_history_unknown(self):
        measured = entry(booked_price=80000)
        missing = {"company_id": measured["company_id"], "key": "uncollected", "major": "캠핑장",
                   "sheet_title": "다른 구역", "rooms": ["A-1", "A-2"]}
        for closed, denominator in ((False, 5), (True, 3)):
            with self.subTest(closed=closed):
                if closed:
                    missing["result"] = {"date": DAY, "occupancy_evidence": "closed", "status": "휴장 확인"}
                state = {"entries": [measured, missing], "today": DAY}
                book = Workbook()
                add_daily_report(book, state, {})
                day_row = list(book["당일 업체 집계"].values)[1]
                self.assertEqual((day_row[3], day_row[4], day_row[6]), (denominator, 1, 1/denominator))
                add_company_views(book, state, {})
                company = list(book["업체별 현황"].values)[1]
                self.assertEqual(company[18:21], (1, denominator, 1/denominator))
                if not closed:
                    historical = list(book["업체별 일별 추이"].values)[1]
                    self.assertEqual(historical[18:21], (None, None, None))
                book.close()

    def test_partial_item_proof_and_booking_subtotal_survive_compaction_and_excel(self):
        e = entry(booked_price=70000)
        source = {"date": DAY, "company_id": "42", "merchant_path": "/booking/3/bizes/23",
                  "url": "https://m.booking.naver.com/booking/3/bizes/23/items?guests=2&startDate=2026-12-06&endDate=2026-12-07"}
        fact = e["result"]["selected_day_sales"]
        fact.update(count_basis="registered_partial", listing_source=source, unknown_rooms=["미개방 데크"])
        fact["rooms"][1]["status_basis"] = "no_closure"
        summary = selected_sales_summary(fact, DAY)
        self.assertEqual((summary["reserved"], summary["available"], summary["unknown"], summary["known_revenue"],
                          summary["revenue"]), (1, 1, 1, 70000, None))
        point = desk_history({"42": [{"date": DAY, "selected_day_sales": summary}]}, DAY)["historyByKey"]["42"][0]
        self.assertEqual(point["selected_day_sales"], summary)
        self.assertEqual(summary["inferred_items"], [{k: fact["rooms"][1][k] for k in ("item_key", "source_url")}])
        for bad in ([], [dict(summary["inferred_items"][0], source_url=source["url"])],
                    [dict(summary["inferred_items"][0], source_url=summary["inferred_items"][0]["source_url"] + "&guests=7")],
                    [dict(summary["inferred_items"][0], item_key="product:/booking/3/bizes/31/items/2")]):
            self.assertIsNone(selected_sales_summary({**summary, "inferred_items": bad}, DAY))
        self.assertIsNone(selected_sales_summary(summary, "2026-12-05"))
        book = Workbook()
        add_daily_report(book, {"today": DAY, "entries": [e]}, {})
        self.assertEqual(list(book["당일 업체 집계"].values)[1][8:], (None, 1, 1, 70000, "일부 조회"))
        lines = {r[4]: r for r in list(book["당일 객실 근거"].values)[1:]}
        self.assertEqual((lines["미개방 데크"][5], lines["미개방 데크"][8]), ("당일 상태 미확인", None))
        add_company_views(book, {"today": DAY, "entries": [e]}, {})
        for title in ("업체별 현황", "업체별 일별 추이"):
            self.assertEqual(list(book[title].values)[1][18:24], (1, 3, 1/3, None, 1, 70000))
        book.close()

    def test_exclusive_sale_does_not_count_uncertain_physical_capacity(self):
        e = entry(booked_price=170000)
        fact = e["result"]["selected_day_sales"]
        fact.update(physical_scope_unknown=True, scope_hold_rooms=["데크 3"])
        fact["rooms"][0]["sale_unit"] = "exclusive_group"
        self.assertIsNone(assess([], {**e["result"], "total": 3, "reserved": 1, "occupancy_evidence": "verified"})["rate"])
        book = Workbook()
        state = {"entries": [e], "today": DAY}
        add_daily_report(book, state, {})
        row = list(book["당일 업체 집계"].values)[1]
        self.assertEqual((row[3], row[4], row[6], row[8], row[11]), (None, 1, None, None, 170000))
        self.assertIn("분모 미확인", row[12])
        add_company_views(book, state, {})
        self.assertEqual(list(book["업체별 현황"].values)[1][18:24], (1, None, None, None, 1, 170000))
        book.close()

    def test_uncounted_group_only_product_can_show_dated_evidence_with_no_site_metric(self):
        e = entry()
        name = "여름 구역 전체 통대관"
        e["rooms"] = [name]
        r = e["result"]
        sample = r["selected_day_sales"]["rooms"][0]
        r.update(selected_day_sales=None, group_offer_reviews={name: "실물 구성 미확인"},
                 group_offer_checks=[{"room": name, "identity_item_key": sample["item_key"],
                                      "source_url": sample["source_url"], "matched": True, "availability_state": "closed",
                                      "sale_confirmed": True, "price_source": "manual", "price_amount": 220000}])
        for checked_day, expected in ((DAY, 1), ("2026-12-05", 0)):
            r["date"] = checked_day
            wb = Workbook()
            add_daily_report(wb, {"job": {"kind": "collect", "date": DAY}, "entries": [e]}, {})
            detail = list(wb["당일 객실 근거"].values)[1:]
            self.assertEqual(len(detail), expected)
            if expected:
                self.assertEqual((detail[0][6], detail[0][8], detail[0][-1]), (220000, None, "통대관 · 집계 제외"))
                self.assertIn("예약마감", detail[0][5])
            self.assertEqual(wb["당일 업체 집계"].max_row, 1)
            wb.close()

    def test_dated_report_leaves_missing_historical_capacity_out_of_rate(self):
        measured = entry(booked_price=80000)
        other = {"company_id": measured["company_id"], "key": "other", "major": "캠핑장", "sheet_title": "다른 구역",
                 "rooms": ["B-1", "B-2"], "result": {"date": "2026-12-07", "checked_at": "2026-12-07T10:00:00"}}
        state = {"entries": [measured, other], "today": "2026-12-07", "job": {"kind": "collect", "date": DAY}}
        wb = Workbook()
        add_daily_report(wb, state, {})
        row = list(wb["당일 업체 집계"].values)[1]
        self.assertEqual((row[3], row[4], row[6], row[8], row[9], row[11]), (None, 1, None, None, None, 80000))
        self.assertIn("당시 등록 분모", row[-1])
        wb.close()

    def test_replay_needs_matching_archived_capture_timestamp(self):
        e = entry(booked_price=70000)
        e["result"]["registered_sales_replayed"] = True
        def project(time):
            rows = {"42": [{"date": DAY, "checked_at": time, "occupancy_evidence": "unknown", "selected_day_sales": None}]}
            return reviewed_histories(rows, [e])["42"][0]["selected_day_sales"]
        self.assertIsNone(project(DAY+"T09:00:00"))
        self.assertIsNone(project(None))
        self.assertEqual(project(e["result"]["checked_at"])["known_revenue"], 70000)

    def test_export_partial_dates_and_duplicate_sources(self):
        e = entry()
        state = {"entries": [e], "today": DAY}
        wb = Workbook()
        add_company_views(wb, state, {})
        for title in ["업체별 현황", "업체별 일별 추이"]:
            row = list(wb[title].values)[1]
            self.assertEqual(row[18:23], (1, 3, 1/3, None, 0))
        add_daily_report(wb, state, {})
        summary, = list(wb["당일 업체 집계"].values)[1:]
        self.assertEqual(summary[3:], (3, 1, 1, 1/3, 0, None, 1, 0, None, "일부 조회"))
        details = list(wb["당일 객실 근거"].values)[1:]
        self.assertEqual([row[4] for row in details], ["데크 1", "데크 2"])
        self.assertTrue(all(r[-1] == "등록" for r in details))
        self.assertIn("startDate=2026-12-06", wb["당일 객실 근거"]["K2"].hyperlink.target)
        duplicate = copy.deepcopy(e)
        duplicate.update(company_id="999", key="999", sheet_title="999")
        duplicate["result"]["selected_day_sales"]["rooms"] = duplicate["result"]["selected_day_sales"]["rooms"][:1]
        canonical = unique_dated_entries([e, duplicate])
        day_summary = history_review_marker(canonical[0])["selected_day_sales"]
        self.assertEqual((day_summary["total"], day_summary["reserved"], day_summary["revenue"]), (3, 0, None))
        self.assertIsNone(history_review_marker(canonical[1])["selected_day_sales"])
        self.assertEqual(e["result"]["selected_day_sales"]["total"], 3)
        add_company_views(wb, {"entries": [e, duplicate], "today": DAY}, {})
        for title in ("업체별 현황", "업체별 일별 추이"):
            row = next(row for row in list(wb[title].values)[1:] if row[1] == "42")
            self.assertEqual(row[18:23], (0, 3, 0, None, 0))
        add_daily_report(wb, {"entries": [e, duplicate]}, {})
        summary, = list(wb["당일 업체 집계"].values)[1:]
        self.assertEqual(summary[3:], (3, 0, 1, 0, 0, None, 2, 0, None, "일부 조회"))
        self.assertEqual(wb["당일 객실 근거"].max_row, 2)
        wb.close()
