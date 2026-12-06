import sys
import unittest
from copy import deepcopy
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_grouped_products import grouped_sale_products
from test_booking_schedule import card, listing


DAY = date(2026, 12, 6)
STAMP = "2026-12-06T22:10:00"
OWNER = "123456789"
MERCHANT = "/booking/3/bizes/123"
LIST = "https://m.booking.naver.com" + MERCHANT + "/items?startDate=2026-12-06&endDate=2026-12-07&guests=2"


class GroupedProductTest(unittest.TestCase):
    def setUp(self):
        self.rooms = ["산촌마을 캐빈3,4", "산촌마을 캐빈3", "108,109 패밀리 글램핑"]
        cards = [card(name, DAY, index=i + 1, closed=i == 0) for i, name in enumerate(self.rooms)]
        cards[0]["title"] = "산촌마을 캐빈 3,4"
        cards[2].update(statusLabels=[], availabilityEvidence=False, availabilityState="unknown")
        self.capture = {"checked_at": STAMP, "snapshot": {**listing(cards), "checkin_date": DAY.isoformat(),
            "selectedSaleSource": {"date": DAY.isoformat(), "company_id": OWNER, "merchant_path": MERCHANT, "url": LIST}}}
        self.result = {"checked_at": STAMP, "date": DAY.isoformat(),
                       "room_checks": [{"room": name, "price_source": "manual", "price_amount": 100_000} for name in self.rooms]}

    def rows(self, **options):
        return grouped_sale_products(self.rooms, self.result, self.capture,
                                     **{"company_id": OWNER, "rules": {}, "bindings": {}, **options})

    def test_one_product_has_no_physical_denominator_and_can_overlap_a_single(self):
        overlapping, independent = self.rows()
        self.assertEqual((overlapping["availability_state"], overlapping["overlaps_registered"]), ("closed", [self.rooms[1]]))
        self.assertEqual((independent["availability_state"], independent["overlaps_registered"]), ("no_closure", []))
        for row in (independent, overlapping):
            self.assertEqual((row["product_count"], row["price_amount"], row["listing_url"]), (1, 100_000, LIST))
            self.assertIsNone(row["physical_count"])
            self.assertFalse(row["counted"])

    def test_stale_other_merchant_filtered_and_duplicate_cards_cannot_create_receipts(self):
        self.assertEqual(self.rows(company_id="9876"), [])
        self.result["checked_at"] += "1"
        self.assertEqual(self.rows(), [])
        self.result["checked_at"] = STAMP
        cards = self.capture["snapshot"]["roomCards"]
        cards.append(deepcopy(cards[0]))
        self.assertEqual([r["room"] for r in self.rows()], [self.rooms[2]])
        cards[-1]["itemKey"] = cards[-1]["itemKey"].replace("bizes/123", "bizes/111")
        self.assertEqual(self.rows(), [])

    def test_different_stay_rule_and_owner_selection_are_respected(self):
        cards = self.capture["snapshot"]["roomCards"]
        cards[0]["text"] += "\n최소 2박"
        self.assertEqual(self.rows(rules={cards[2]["itemKey"]: {"mode": "exclude"}}), [])
        cards[2]["statusLabels"] = ["휴장"]
        self.result["room_checks"][2].update(price_source="listing")
        row, = self.rows()
        self.assertEqual(row["availability_state"], "unknown")
        self.assertIsNone(row["price_amount"])
        self.assertEqual(self.rows(bindings={"108,109패밀리글램핑": cards[0]["itemKey"]}), [])

    def test_new_daily_worker_persists_the_product_receipt_without_modifying_registered_rooms(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from openpyxl import load_workbook
        import naver_room_booking_upgraded as core
        from booking_manager import Manager
        from cloud.runner import execute
        from test_manager import FakeCollector, fixture
        from test_cloud import FakeBridge

        room = self.rooms[-1]
        class Merchant(FakeCollector):
            def get_snapshot(self, company):
                items = [card("B-1", DAY, index=31, closed=False), card(room, DAY, index=32)]
                return LIST, {**listing(items), "selectedSaleSource": {"company_id": company,
                    "date": DAY.isoformat(), "merchant_path": MERCHANT, "url": LIST}}

        with TemporaryDirectory() as temp:
            folder = Path(temp)
            fixture(folder)
            db = folder / core.DB_FILENAME
            book = load_workbook(db)
            book.active.cell(4, 6, room)
            book.save(db)
            book.close()
            manager = Manager(folder)
            entry = manager.state()["entries"][2]
            with patch.object(core, "BrowserCollector", Merchant):
                execute(FakeBridge(), manager, {"kind": "collect", "payload": {
                    "keys": [entry["key"]], "revision": manager.store.entries()[1], "date": DAY.isoformat()}})
            saved = manager.data["results"][entry["key"]]
            receipt, = saved["grouped_sale_products"]
            self.assertEqual((receipt["availability_state"], receipt["room"], receipt["counted"]), ("closed", room, False))
            self.assertNotIn(room, [r["room"] for r in saved["selected_day_sales"]["rooms"]])
            reloaded = Manager(folder).state()["entries"][2]
            self.assertEqual(reloaded["rooms"], entry["rooms"])
            self.assertEqual(reloaded["result"]["grouped_sale_products"], [receipt])
