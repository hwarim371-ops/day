import copy
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_group_matches import annotate_group_matches, group_units, ingest_group_catalogs

DAY = "2026-11-21"


def product(unit, item, day=DAY, merchant=100, **changes):
    path = f"/booking/3/bizes/{merchant}/items/{item}"
    checkout = date.fromisoformat(day) + timedelta(days=1)
    card = dict(title=unit, itemKey="product:" + path,
                itemUrl=f"https://m.booking.naver.com{path}?startDate={day}&endDate={checkout}",
                unitEvidence=True, overnightEvidence=True, schemaVersion=3, text="캠핑사이트, 최소 1박")
    return {**card, **changes}


def catalog(*cards, day=DAY):
    return dict(checked_at=day+"T22:00:00", snapshot=dict(strictRoomCards=True, roomCards=list(cards)))


def entry(key, rooms, company="11"):
    return dict(key=key, company_id=company, rooms=rooms)


class GroupMatches(unittest.TestCase):
    def setUp(self):
        self.entries = [entry("a", ["A 사이트 (A1-A2)", "B 사이트 (B1-B2)"])]
        self.a1 = product("[A존 - 한가족 사이트] A1", 101)
        self.a2 = product("[A존 - 두가족 사이트] A2", 102)
        self.b1, self.b2 = product("B1", 201), product("B2",202)
        self.store = {}

    def ingest(self, cats):
        return ingest_group_catalogs(self.entries, cats, self.store, {}, {})

    def report(self, bindings=None, rules=None):
        annotate_group_matches(self.entries, self.store, bindings or {}, rules or {}, {})
        return self.entries[0]["catalog_group_match"]

    def test_strict_matching_and_no_changes_to_financial_or_room_metrics(self):
        self.assertFalse(group_units("A 사이트 (B1-B2)"))
        self.assertFalse(group_units("A 사이트 (A-1~A-2) 어린이 1명 할인"))
        self.entries[0].update(room_match={"status": "unverified"}, result={"revenue": None})
        before = copy.deepcopy(self.entries)
        self.assertEqual(self.ingest({"11":catalog(self.b1,self.b2,self.a1,self.a2,product("B3",203))}),1)
        outcome=self.report()
        self.assertEqual((outcome["status"],outcome["matched_groups"],outcome["matched_units"]),("matched",2,4))
        self.assertEqual(outcome["groups"][0]["units"][0],{"unit":"A1","item_key":self.a1["itemKey"]})
        self.assertEqual({k:v for k,v in self.entries[0].items() if k!="catalog_group_match"},before[0])

    def test_no_mixing_individual_observations_across_days_or_catalogs(self):
        late="2026-11-28"
        self.assertEqual(self.ingest({"11":catalog(self.a1,product("A2",102,late))}),0)
        self.ingest({"11":catalog(self.a1,self.a2)})
        self.ingest({"11":catalog(product("B1",201,late),product("B2",202,late),day=late)})
        self.assertEqual(self.report()["matched_units"],2)
        self.ingest({"11":catalog(self.a1,self.a2,self.b1,self.b2)})
        self.assertEqual(self.report()["matched_units"],4)
        self.assertEqual(self.report()["source_checked_at"],DAY+"T22:00:00")

    def test_overlapping_registration_and_pending_edits_block_historical_matches(self):
        self.ingest({"11": catalog(self.a1, self.a2)})
        current = self.entries[0]
        current.update(review_recollection_pending=True, result={"stale": True})
        self.assertEqual(self.report()["matched_groups"], 0)
        current["review_identity_attempted"] = True
        self.assertEqual(self.report()["matched_groups"], 1)
        current["result"]["superseded"] = True
        self.assertEqual(self.report()["matched_groups"], 0)
        current["result"] = {}
        self.entries.append(entry("other", ["A 사이트 (A1-A3)"]))
        self.assertEqual(self.report()["matched_groups"], 0)

    def test_newer_replacement_ids_take_priority_over_a_larger_older_catalog(self):
        new = "2026-11-28"
        older = {"11": catalog(self.a1, self.a2, self.b1, self.b2)}
        newer = {"11": catalog(product("A1", 301, new), product("A2", 302, new), day=new)}
        for sequence in ([older, newer], [newer, older]):
            self.store = {}
            for receipt in sequence:
                self.ingest(receipt)
            outcome = self.report()
            self.assertEqual(outcome["matched_groups"], 1)
            self.assertEqual(outcome["groups"][0]["units"][0]["item_key"], "product:/booking/3/bizes/100/items/301")

    def test_duplicate_product_price_plan_zone_merchant_and_wrong_listing(self):
        for cards in ([self.a1,self.a2,product("[특가] A1",105)],
                      [self.a1,product("A2",101)],
                      [self.a1,product("A2",102,merchant=102)],
                      [self.a1,product("[B존] A2",102)],
                      [self.a1,product("A2",102,overnightEvidence=False)],
                      [self.a1,product("A2",102,occupancyScope="room_type")],
                      [self.a1,product("A2",102,itemUrl="https://m.place.naver.com/accommodation/11/room/2?reviewItem=2")]):
            with self.subTest(cards=cards):
                self.assertEqual(self.ingest({"11":catalog(*cards)}),0)
        self.assertEqual(self.ingest({"11":catalog(self.a1,self.a2),"22":catalog(self.a1)}),0)

    def test_conflicting_ownership_edits_and_exclusions(self):
        self.ingest({"11":catalog(self.a1,self.a2,self.b1,self.b2)})
        self.entries.append(entry("other",["[A존] A1"]))
        self.assertEqual(self.report()["matched_units"],2)
        self.entries[1]["rooms"]=["다른 이름"]
        self.assertEqual(self.report(bindings={"other":{"다른이름": self.b1["itemKey"]}})["matched_units"],2)
        self.assertEqual(self.report(rules={"11":{self.a1["itemKey"]:{"mode":"exclude"}}})["matched_units"],2)
        self.entries[1].update(company_id="22")
        self.assertEqual(self.report(bindings={"other":{"다른이름": self.b1["itemKey"]}})["matched_units"],0)
        self.entries[0]["rooms"][1]="B 사이트 (B1-B3)"
        self.assertEqual(self.report()["matched_units"],0)

if __name__=="__main__":
    unittest.main()
