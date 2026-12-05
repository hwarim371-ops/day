import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_matches import annotate_room_matches, record_room_identities


class RoomMatchTests(unittest.TestCase):
    def row(self, name="A", product=123):
        identity = f"product:/booking/3/bizes/99/items/{product}"
        link = "https://m.booking.naver.com" + identity[8:] + "?startDate=2030-06-01&endDate=2030-06-02"
        return {"rooms": [name], "result": {"inventory_verified": True, "date": "2030-06-01",
                "room_checks": [{"room": name, "identity_item_key": identity, "source_url": link,
                                 "matched": False, "price_amount": None, "sale_confirmed": False}]}}

    def test_names_match_independently_of_price_and_sales(self):
        row = self.row()
        annotate_room_matches([row])
        self.assertEqual(row["room_match"], dict(status="matched", matched=1, expected=1, excluded_offers=0, date="2030-06-01"))
        row["result"]["occupancy_scope"] = "room_type"
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["status"], "quantity")

    def test_duplicate_product_wrong_date_and_unproven_name_are_not_matches(self):
        a, b = self.row(), self.row("B")
        annotate_room_matches([a,b])
        self.assertEqual([r["room_match"]["matched"] for r in (a,b)], [0,0])
        b["archived"] = True
        annotate_room_matches([a,b])
        self.assertEqual(a["room_match"]["matched"], 1)
        check = a["result"]["room_checks"][0]
        card = {"title": "A premium", "itemKey": check["identity_item_key"]}
        view = {"listingStable": True, "occupancy_evidence": "verified"}
        record_room_identities([check], [card], view)
        annotate_room_matches([a])
        self.assertEqual(a["room_match"]["matched"], 0)
        view["roomAliases"] = {"a": card["itemKey"]}
        record_room_identities([check], [card], view)
        annotate_room_matches([a])
        self.assertEqual(a["room_match"]["matched"], 1)
        check["source_url"] = check["source_url"].replace("2030-06-01", "2030-06-03")
        annotate_room_matches([a])
        self.assertEqual(a["room_match"]["matched"], 0)

    def test_new_inventory_saved_edits_and_verified_rate_exclusions(self):
        row = self.row()
        row["rooms"].append("stay plan")
        row["result"].update(physical_room_count=1, duplicate_rate_plans={"stay plan": "A"})
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["status"], "matched")
        self.assertEqual(row["room_match"]["excluded_offers"], 1)
        row["proposal"] = {"added": ["new"]}
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["status"], "quantity")
        row["review_recollection_pending"] = True
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["status"], "unverified")
