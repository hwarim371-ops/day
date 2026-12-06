import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import naver_room_booking_upgraded as core
from booking_business import desk_history, history_review_marker
from booking_manager import restore_booking_labels
from booking_matches import confirmed_reservation_fact
from company_report import add_company_views

DAY = date(2026, 2, 3)


def sample():
    cards, checks = [], []
    for i, availability in enumerate(("closed", "available"), 1):
        path = f"/booking/3/bizes/15/items/{i}"
        url = f"https://m.booking.naver.com{path}?startDate={DAY}&endDate={DAY + timedelta(days=1)}"
        key, room = "product:" + path, f"테스트 {i}호"
        cards.append(dict(itemKey=key, schemaVersion=3, itemUrl=url, unitEvidence=True, overnightEvidence=True,
                          availabilityState=availability, title=room, statusLabels=["예약마감"] if i == 1 else []))
        checks.append(dict(room=room, identity_item_key=key, matched=True, availability_state=availability,
                           source_url=url, sale_confirmed=False, price_amount=None))
    stamp = DAY.isoformat() + "T09:00:00"
    catalog = dict(checked_at=stamp, snapshot=dict(roomCards=cards, listingStable=True, occupancy_evidence="verified",
                                                    checkin_date=DAY.isoformat()))
    result = dict(checked_at=stamp, date=DAY.isoformat(), status="예약마감 관측 · 실제 매진 미확인", room_checks=checks,
                  inventory_verified=True, occupancy_evidence="unknown", pricing_verified=False,
                  raw_observation={"closed": 1, "total": 2, "confirmed_sold": 0})
    return result, catalog


class BookingFacts(unittest.TestCase):
    def test_revalidates_only_same_run_dated_unique_product(self):
        result, catalog = sample()
        restore_booking_labels(result, catalog, 2)
        self.assertEqual(result["reservation_fact"], {"reserved": 1, "total": 2, "revenue": None, "price_basis": "ledger"})
        self.assertEqual(result["room_checks"][0]["sale_basis"], "booking_closed")
        self.assertIsNone(result["room_checks"][0]["price_amount"])
        for change in ("date", "time", "duplicate", "conflict", "restriction"):
            result, catalog = sample()
            card = catalog["snapshot"]["roomCards"][0]
            if change == "date": card["itemUrl"] = card["itemUrl"].replace(DAY.isoformat(), "2026-01-01")
            if change == "time": catalog["checked_at"] = "2026-02-03T09:05:00"
            if change == "duplicate": catalog["snapshot"]["roomCards"].append(dict(card))
            if change == "conflict": result["room_checks"][0]["detail_availability"] = "conflict"
            if change == "restriction": card["statusLabels"] = ["판매중지"]
            restore_booking_labels(result, catalog, 2)
            self.assertNotIn("reservation_fact", result, change)

    def test_whole_inventory_proof_and_history_survive_absent_room_prices(self):
        result, catalog = sample()
        restore_booking_labels(result, catalog, 2)
        fact = result["reservation_fact"]
        checks = result["room_checks"]
        for bad in [checks + [checks[0]], [checks[0], dict(checks[1], room=checks[0]["room"])],
                    [checks[0], dict(checks[1], identity_item_key=checks[0]["identity_item_key"])]]:
            self.assertIsNone(confirmed_reservation_fact(bad, DAY, 2))
        self.assertIsNone(confirmed_reservation_fact(checks, DAY + timedelta(days=1), 2))
        priced = [dict(checks[0], price_amount=79000), checks[1]]
        self.assertIsNone(confirmed_reservation_fact(priced, DAY, 2)["revenue"])
        for source, expected in [("selected_date", None), ("catalog_high", 79000), ("manual", 79000)]:
            priced[0]["price_source"] = source
            self.assertEqual(confirmed_reservation_fact(priced, DAY, 2)["revenue"], expected)
        wb = Workbook()
        entry = core.DbEntry(2, "15", "테스트", "테스트", "", [c["room"] for c in checks])
        held = core.EntryResult(entry, 1, 2, 2, 2, 0, result["status"], "", [], [], [], occupancy_evidence="unknown")
        self.assertTrue(core.write_result_row(wb, held, DAY, reservation_fact=fact, ledger_revenue=fact["revenue"]))
        point = core.read_result_history_from_ws(wb[entry.sheet_title])[0]
        self.assertEqual(point["reservation_fact"], fact)
        self.assertIsNone(point["revenue"])
        self.assertIsNone(point["total"])
        point["date"] = DAY.isoformat()
        history = desk_history({"room": [point]}, DAY.isoformat())
        self.assertEqual(history["historyByKey"]["room"][0]["reservation_fact"], fact)
        self.assertEqual(history_review_marker({"result": result})["reservation_fact"], fact)
        self.assertNotIn("reservation_fact", history_review_marker({"result": result, "review_recollection_pending": True}))
        add_company_views(wb, dict(entries=[dict(key="room", company_id="15", sheet_title="테스트", rooms=entry.rooms,
                                               result=result)], today=DAY.isoformat()), {"room": [point]})
        for title in ("업체별 현황", "업체별 일별 추이"):
            row = list(wb[title].values)[1]
            self.assertEqual(row[-3:], (1, 2, .5), title)
        held.occupancy_evidence = "closed"
        self.assertTrue(core.write_result_row(wb, held, DAY))
        self.assertNotIn("reservation_fact", core.read_result_history_from_ws(wb[entry.sheet_title])[0])
        wb.close()
