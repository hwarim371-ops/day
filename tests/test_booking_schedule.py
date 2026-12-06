import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import naver_room_booking_upgraded as core
from booking_manager import Manager
from booking_schedule import dated_zone_offers, zone_offers
from cloud.runner import execute
from test_cloud import FakeBridge
from test_manager import FakeCollector, fixture


SATURDAY = date(2026, 12, 5)
OFFER = "나무. A [평일 프라이빗 통대관]"
PROMO = "[평일 BBQ 무료] 글램핑 G-1"


def card(title, when=SATURDAY, *, index=1, closed=True):
    path = f"/booking/3/bizes/123/items/{index}"
    status = "예약마감" if closed else "70,000원"
    return {"title": title, "text": f"{title}\n{status}\n캠핑사이트, 기준 2인 (최대 5인)\n최소 1박",
            "itemKey": "product:" + path, "itemUrl": "https://m.booking.naver.com" + path
            + f"?startDate={when.isoformat()}&endDate={(when + timedelta(days=1)).isoformat()}",
            "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True, "reserved": closed,
            "availabilityState": "closed" if closed else "available", "availabilityEvidence": not closed,
            "statusLabels": ["예약마감"] if closed else []}


def listing(cards):
    return {"occupancy_evidence": "verified", "listingStable": True, "strictRoomCards": True, "roomCards": cards}


class ProjectedOffersTest(unittest.TestCase):
    def test_weekday_promotion_is_a_room_and_dated_saturday_buyout_is_out_of_scope(self):
        names = [PROMO, "A-1 독채 전체 대관", "B동 단독구역", OFFER]
        cards = [card(name, index=i) for i, name in enumerate(names, 1)]
        excluded, pending = zone_offers(listing(cards), SATURDAY, names, cards)
        self.assertEqual(set(excluded), {OFFER})
        self.assertFalse(pending)
        for weekday in (SATURDAY - timedelta(days=1), SATURDAY + timedelta(days=1)):
            offer = card(OFFER, weekday)
            excluded, pending = zone_offers(listing([offer]), weekday, [OFFER], [offer])
            self.assertFalse(excluded)
            self.assertEqual(set(pending), {OFFER})

    def test_ambiguous_or_conflicting_scope_never_auto_excluded(self):
        base = card(OFFER)
        names = ["우리 A구역 [평일 통대관 불가]", "우리 A구역 [통대관]", "우리 A구역 [평일 통대관] 주말 가능"]
        for item in [card(text) for text in names] + [card(OFFER, closed=False),
                     {**base, "itemUrl": base["itemUrl"].replace("items/1", "items/2")},
                     {**base, "text": "예약마감\n예약 정보"}, {**base, "statusLabels": ["매진"]}]:
            name = item["title"]
            excluded, reviews = zone_offers(listing([item]), SATURDAY, [name], [item])
            self.assertFalse(excluded)
            self.assertIn(name, reviews)
        excluded, pending = zone_offers(listing([base, base]), SATURDAY, [OFFER], [base])
        self.assertFalse(excluded)
        self.assertIn(OFFER, pending)
        self.assertEqual(zone_offers({**listing([base]), "listingStable": False}, SATURDAY, [OFFER], [base]), ({}, {}))

    def test_zone_sale_card_requires_its_own_unique_dated_product(self):
        offer = card(OFFER, SATURDAY, closed=False)
        renamed = dict(offer, title="다른 대관 상품")
        for item, cards in ((offer, [offer, offer]), (renamed, [renamed])):
            self.assertFalse(dated_zone_offers(listing(cards), SATURDAY, [OFFER], [item])[2])
        self.assertFalse(dated_zone_offers(listing([offer]), SATURDAY + timedelta(days=1), [OFFER], [offer])[2])

    def test_manager_preserves_database_and_projects_room_counts_separately_from_rates(self):
        class ZoneCollector(FakeCollector):
            def __init__(self, checkin, *args):
                self.checkin = checkin

            def get_snapshot(self, company):
                return "https://m.place.naver.com", listing([
                    card("B-1", self.checkin, index=1, closed=False),
                    card(OFFER, self.checkin, index=2, closed=self.checkin == SATURDAY)])

        with TemporaryDirectory() as temp:
            folder = Path(temp)
            fixture(folder)
            source = folder / core.DB_FILENAME
            wb = load_workbook(source)
            wb.active.cell(4, 6, OFFER)
            wb.save(source)
            wb.close()
            manager = Manager(folder)
            before = source.read_bytes()
            key = manager.state()["entries"][2]["key"]
            for day in (SATURDAY, SATURDAY + timedelta(days=1)):
                with patch.object(core, "BrowserCollector", ZoneCollector):
                    execute(FakeBridge(), manager, {"kind": "collect", "payload": {
                        "keys": [key], "revision": manager.store.entries()[1], "date": day.isoformat()}})
                row = manager.state()["entries"][2]
                r = row["result"]
                self.assertEqual(row["rooms"], ["B-1", OFFER])
                self.assertEqual((r["db_count"], r["physical_room_count"], r["matched"], r["priced_rooms"]), (2, 1, 1, 1))
                self.assertEqual([c["room"] for c in r["room_checks"]], ["B-1"])
                self.assertEqual((r["selected_day_sales"]["total"], r["selected_day_sales"]["reserved"]), (1, 0))
                if day == SATURDAY:
                    self.assertTrue(r["counting_eligible"], r["status"])
                    self.assertEqual((r["total"], r["reserved"], r["revenue"]), (1, 0, 0))
                    self.assertIn(OFFER, r["excluded_group_offers"])
                    self.assertNotIn("group_offer_checks", r)
                else:
                    self.assertFalse(r["counting_eligible"])
                    self.assertIsNone(r["total"])
                    self.assertIn(OFFER, r["group_offer_reviews"])
                    receipt, = r["group_offer_checks"]
                    self.assertEqual((receipt["room"], receipt["availability_state"], receipt["observed_price_amount"]),
                                     (OFFER, "available", 70000))
                    self.assertIn("/items/2?", receipt["source_url"])
                    self.assertEqual(receipt["identity_item_key"], "product:/booking/3/bizes/123/items/2")
                    self.assertEqual(row["review_reason_type"], "inventory")
            self.assertEqual(source.read_bytes(), before)
