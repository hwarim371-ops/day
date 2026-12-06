import sys
import unittest
from copy import deepcopy
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from openpyxl import load_workbook
import naver_room_booking_upgraded as core
from booking_exclusive import project_exclusive_offers
from booking_manager import Manager
from booking_matches import annotate_room_matches, annotate_catalog_matches
from booking_schedule import HOENGSEONG_A, SCOPES
from booking_selected_sales import summarize_selected_rooms
from cloud.runner import execute
from test_cloud import FakeBridge
from test_manager import FakeCollector, fixture


DAY = date(2026, 12, 6)
STAMP = "2026-12-06T22:13:55"
OWNER = "2081324391"
NAME = SCOPES[HOENGSEONG_A]["name"]
BASE = "/booking/3/bizes/1681606"
INDIVIDUAL = [("7806239", "너른. B5"), ("7806262", "너른. B6"),
              ("7796726", "길쭉. [STAY & CAMP]"), ("7806235", "널찍. [STAY & CAMP]"),
              ("7806267", "품은. C [프라이빗 단독 구역]"), ("7806288", "우뚝. D [프라이빗 단독 구역]")]


def sample(group_status="", group_rate=170000, member=False):
    rooms, checks, rows, cards = [], [], [], []
    source = {"company_id": OWNER, "merchant_path": BASE, "date": DAY.isoformat(),
              "url": "https://m.place.naver.com/accommodation/" + OWNER + "/room?guest=2&checkin=20261206&checkout=20261207"}
    individual = INDIVIDUAL + ([("7000000", "A-1")] if member else [])
    for sku, name in [*individual, ("7960886", NAME)]:
        path = BASE + "/items/" + sku
        group = name == NAME
        closed = (group_status == "예약마감" if group else sku in ("7806267", "7000000"))
        label = group_status if group else ("예약마감" if closed else "")
        url = "https://m.booking.naver.com" + path + "?startDate=2026-12-06&endDate=2026-12-07"
        ict = "product:" + path
        state = "closed" if closed else "unknown"
        amount = group_rate if group else 50000
        card = {"itemKey": ict, "itemUrl": url, "title": name, "text": name + "\n캠핑사이트, 기준 2인\n최소 1박\n" + label,
                "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True, "statusLabels": [label] if label else [],
                "availabilityState": state, "availabilityEvidence": False, "reserved": closed}
        check = {"room": name, "identity_item_key": ict, "source_url": url, "availability_state": state,
                 "matched": True, "sale_confirmed": closed, "price_source": "manual", "price_amount": amount}
        if not group:
            checks.append(check)
            rows.append({"room": name, "item_key": ict, "source_url": url, "availability_state": state if closed else "available",
                         "status_basis": "observed" if closed else "no_closure", "registered": True, "sale_confirmed": closed,
                         "price_amount": amount, "price_source": "manual"})
        rooms.append(name)
        cards.append(card)
    sale = summarize_selected_rooms(rows, DAY.isoformat(), len(rows), source)
    obs = {"room_checks": checks, "date": DAY.isoformat(), "checked_at": STAMP, "group_offer_checks": [check],
           "group_offer_reviews": {NAME: "구성 확인 필요"}, "identity_inventory_verified": True, "db_count": len(rooms), "selected_day_sales": sale}
    return rooms, obs, {"checked_at": STAMP, "snapshot": {"roomCards": cards, "listingStable": True, "strictRoomCards": True,
                          "occupancy_evidence": "verified", "checkin_date": DAY.isoformat(), "selectedSaleSource": source}}


class ExclusiveTest(unittest.TestCase):
    def test_listed_on_sunday_is_distinct_from_available_and_room_identity(self):
        rooms, obs, record = sample()
        p = project_exclusive_offers(rooms, obs, record, company_id=OWNER)
        o, = p["exclusive_offers"]
        self.assertEqual((o["state"], o["counted"], o["rate_amount"]), ("listed", False, 170000))
        self.assertEqual([(m["label"], m["count"]) for m in o["scope_members"]], [("A1", 1), ("A2", 1), ("A3", 1), ("ROOM", 2)])
        self.assertEqual(p["selected_day_sales"], obs["selected_day_sales"])
        self.assertFalse(p["group_offer_reviews"])
        e = {"rooms": rooms, "company_id": OWNER, "key": "one", "result": {**obs, **p}}
        annotate_room_matches([e])
        annotate_catalog_matches([e], {}, {}, {}, {})
        self.assertEqual((e["room_match"]["matched"], e["room_match"]["expected"]), (7, 7))
        self.assertEqual(e["catalog_match"]["rooms"][NAME]["sale_unit"], "exclusive_group")

    def test_sunday_dated_closure_counts_once_with_ambiguous_members_held(self):
        rooms, obs, record = sample("예약마감", member=True)
        p = project_exclusive_offers(rooms, obs, record, company_id=OWNER)
        o, = p["exclusive_offers"]
        f = p["selected_day_sales"]
        self.assertEqual((o["state"], o["counted"], o["included_rooms"]), ("closed", True, ["A-1"]))
        self.assertEqual(set(o["pending_overlap_rooms"]), {n for _, n in INDIVIDUAL[2:4]})
        self.assertTrue(f["physical_scope_unknown"])
        self.assertEqual((f["total"], f["reserved"], f["known_revenue"], f["revenue"]), (5, 2, 220000, None))
        self.assertEqual({r["room"] for r in f["rooms"] if r["sale_confirmed"]}, {NAME, INDIVIDUAL[4][1]})
        self.assertEqual(sum(r.get("sale_unit") == "exclusive_group" for r in f["rooms"]), 1)
        obs["group_offer_checks"][0]["price_amount"] = None
        p = project_exclusive_offers(rooms, obs, record, company_id=OWNER)
        self.assertIsNone(p["selected_day_sales"]["revenue"])
        self.assertIsNone(p["selected_day_sales"]["known_revenue"])
        self.assertEqual(p["selected_day_sales"]["reserved"], 2)

    def test_missing_or_competing_identity_and_conflicting_detail(self):
        rooms, obs, record = sample("예약마감")
        for wrong in ("00000", None):
            self.assertIsNone(project_exclusive_offers(rooms, obs, record, company_id=wrong))
        for values in ({"checked_at": "2026-12-06T22:00:01"}, {"db_count": len(rooms) + 1}):
            self.assertIsNone(project_exclusive_offers(rooms, {**obs, **values}, record, company_id=OWNER))
        for copied in ("A1 A2 A4, ROOM 2실", "A1 A2 A3 및 ROOM 3실", "구성 변경", "대관 운영 종료"):
            changed = deepcopy(record)
            changed["snapshot"]["roomCards"][-1]["text"] += "\n" + copied
            self.assertIsNone(project_exclusive_offers(rooms, obs, changed, company_id=OWNER))
        unchanged = deepcopy(record)
        unchanged["snapshot"]["roomCards"][-1]["text"] += "\nA1, A2, A3와 ROOM 2실"
        self.assertEqual(project_exclusive_offers(rooms, obs, unchanged, company_id=OWNER)["exclusive_offers"][0]["scope_verified_on"],
                         "2026-12-06")
        replacement = deepcopy(record)
        replacement["snapshot"]["roomCards"][-1]["title"] = "우리끼리 A 새상품"
        self.assertIsNone(project_exclusive_offers(rooms, obs, replacement, company_id=OWNER))
        duplicate = deepcopy(record)
        duplicate["snapshot"]["roomCards"].append(duplicate["snapshot"]["roomCards"][-1])
        self.assertIsNone(project_exclusive_offers(rooms, obs, duplicate, company_id=OWNER))
        self.assertIsNone(project_exclusive_offers(rooms, obs, record, company_id=OWNER, excluded_ids={HOENGSEONG_A}))
        record["snapshot"]["roomCards"][-1]["detailAvailability"] = "conflict"
        p = project_exclusive_offers(rooms, obs, record, company_id=OWNER)
        self.assertEqual(p["exclusive_offers"][0]["state"], "unknown")
        self.assertEqual(p["selected_day_sales"], obs["selected_day_sales"])

    def test_manager_persists_and_reopens_group_receipt(self):
        rooms, _, record = sample()
        class Collector(FakeCollector):
            def get_snapshot(self, company):
                snapshot = deepcopy(record["snapshot"])
                return snapshot["selectedSaleSource"]["url"], snapshot
        with TemporaryDirectory() as directory:
            path = Path(directory)
            fixture(path)
            db = path / core.DB_FILENAME
            book = load_workbook(db)
            sheet = book.active
            sheet.cell(4, 1, OWNER)
            for i, name in enumerate(rooms, 5):
                sheet.cell(4, i, name)
            book.save(db)
            book.close()
            manager = Manager(path)
            entry = manager.state()["entries"][2]
            key = entry["key"]
            manager.store.meta.setdefault("unit_prices", {})[key] = {name: 170000 if name == NAME else 50000 for name in rooms}
            with patch.object(core, "BrowserCollector", Collector):
                execute(FakeBridge(), manager, {"kind": "collect", "payload": {"keys": [key], "date": DAY.isoformat(),
                    "revision": manager.store.entries()[1]}})
            for active in (manager, Manager(path)):
                e = active.state()["entries"][2]
                self.assertEqual(e["result"]["exclusive_offers"][0]["state"], "listed")
                self.assertEqual(e["room_match"]["matched"], 7)
                self.assertFalse(e["result"]["group_offer_reviews"])
                self.assertEqual(e["result"]["selected_day_sales"]["reserved"], 1)
