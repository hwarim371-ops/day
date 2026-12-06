import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_matches import (annotate_room_matches, record_room_identities, annotate_catalog_matches,
                             exact_catalog_products, merge_catalog_proofs)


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

    def test_parser_only_upgrade_preserves_explicit_dated_identity_without_reviving_financials(self):
        row = self.row()
        result = row["result"]
        result.update(stale=True, parser_stale_only=True, counting_eligible=False, revenue=None)
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["matched"],1)
        self.assertFalse(result["counting_eligible"])
        self.assertIsNone(result["revenue"])
        # A change to the DB/rules or unqualified legacy label cannot use the exception.
        result["parser_stale_only"] = False
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["matched"],0)
        result["parser_stale_only"] = True
        check = result["room_checks"][0]
        result["diagnosis"] = {"bindings":{"a":check.pop("identity_item_key")}}
        check["matched"] = True
        annotate_room_matches([row])
        self.assertEqual(row["room_match"]["matched"],0)


class CatalogIdentityTests(unittest.TestCase):
    @staticmethod
    def card(name="A", number=1, day="2030-06-01"):
        identity = f"product:/booking/3/bizes/99/items/{number}"
        end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        return {"title": name, "itemKey": identity,
                "itemUrl": f"https://booking.naver.com{identity[8:]}?startDate={day}&endDate={end}",
                "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True, "text": name+"\n최소 1박"}

    def test_archive_requires_unique_dated_canonical_overnight_source(self):
        a = self.card("A",1)
        b = self.card("B",2)
        c = self.card("C",3)
        cat = {"checked_at": "2030-06-01T09:00:00", "snapshot": {"strictRoomCards": True, "roomCards": [
            a,b,dict(b,title="B duplicate"),dict(c,itemUrl="https://example.org/"),
            dict(self.card("D",4), overnightEvidence=False), self.card("E",5),self.card("E",6)]}}
        proof = exact_catalog_products(cat)
        self.assertEqual(set(proof), {"a"})
        self.assertEqual(proof["a"], {"checked_at":cat["checked_at"],"checkin":"2030-06-01","item_key":a["itemKey"]})
        target = {}
        self.assertEqual(merge_catalog_proofs(target,proof),1)
        self.assertEqual(merge_catalog_proofs(target,proof),0)
        self.assertEqual(merge_catalog_proofs(target,{"a":dict(proof["a"],checked_at="2030-05-31T00:00:01")}),0)
        cat["snapshot"]["listingStable"] = False
        self.assertEqual(exact_catalog_products(cat),{})

    def test_catalog_identity_uses_current_named_binding_independently_of_checkin_and_payment(self):
        a,b,c = (self.card(n,i) for i,n in enumerate(("A","B","C"),1))
        row = {"key":"branch","company_id":"place","rooms":["A","B"],"result":{"date":"2030-06-02",
                "occupancy_evidence":"unknown","revenue":None}}
        names = {"branch":{"a":a["itemKey"],"b":b["itemKey"]}}
        cat = {"checked_at":"2030-06-01T09:00:00","snapshot":{"strictRoomCards":True,"roomCards":[a,c]}}
        history = {"branch":exact_catalog_products(cat)}
        def status():
            annotate_catalog_matches([row],names,history,{}, {})
            return row["catalog_match"]
        first=status()
        self.assertEqual((first["status"],first["matched"],first["registered_only"]),("registered",1,1))
        self.assertEqual(first["rooms"]["A"]["checkin"],"2030-06-01")
        self.assertIsNone(first["rooms"]["B"]["source_checked_at"])
        self.assertIsNone(row["result"]["revenue"])
        row["result"]["parser_stale_only"]=True
        row["result"]["stale"]=True
        self.assertEqual(status()["matched"],1)
        row["changed"]=True
        self.assertEqual(status()["status"],"unverified")
        row["changed"]=False
        row["item_groups"]={"room":[dict(a,title="C")]}
        row["items_checked_at"]="2030-06-02T08:00:00"
        self.assertEqual(status()["matched"],0)
        row["item_groups"]={}
        annotate_catalog_matches([row],names,history,{"place":{a["itemKey"]:{"mode":"exclude"}}},{"branch":[{"itemKey":b["itemKey"]}]})
        self.assertEqual(row["catalog_match"]["status"],"unverified")

    def test_claims_cannot_match_multiple_active_categories_or_ordinal_place_urls(self):
        a=self.card()
        other="product:/accommodation/99/room/0"
        rows=[{"key":k,"company_id":"place","rooms":["A","B"]} for k in ("one","two")]
        bindings={k:{"a":a["itemKey"],"b":other} for k in ("one","two")}
        proofs={k:{"a":{"item_key":a["itemKey"],"checkin":"2030-06-01","checked_at":"2030-06-02T09:00:00"}} for k in bindings}
        annotate_catalog_matches(rows,bindings,proofs,{}, {})
        self.assertTrue(all(not row["catalog_match"]["rooms"] for row in rows))
        rows[1]["archived"]=True
        annotate_catalog_matches(rows,bindings,proofs,{}, {})
        self.assertEqual(rows[0]["catalog_match"]["status"],"partial")
        self.assertEqual(set(rows[0]["catalog_match"]["rooms"]),{"A"})

    def test_detail_recovers_only_bound_identity_when_listing_untrusted(self):
        a=self.card("A")
        check={"room":"A","source_url":a["itemUrl"],"matched":False}
        detail={"identity_item_key":a["itemKey"],"source_url":a["itemUrl"],"identity_only":True,"detail_overnight_unit":True,"detail_check":"verified"}
        snapshot={"occupancy_evidence":"unknown","roomAliases":{"a":a["itemKey"]},"missingDetailChecks":{"A":detail}}
        record_room_identities([check],[None],snapshot)
        self.assertEqual(check["identity_item_key"],a["itemKey"])
        self.assertFalse(check["matched"])
        detail["detail_overnight_unit"]=False
        record_room_identities([check],[None],snapshot)
        self.assertIsNone(check["identity_item_key"])

    def test_durable_import_uses_current_binding_and_does_not_change_saved_financial_results(self):
        import tempfile
        from copy import deepcopy
        from booking_manager import Manager
        from booking_store import entry_key
        from room_classifier import normalize
        from test_manager import fixture

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            fixture(path)
            manager = Manager(path)
            entry = manager.store.entries()[0][0]
            key = entry_key(entry)
            card = self.card(entry.rooms[0])
            manager.data["room_bindings"][key] = {normalize(entry.rooms[0]): card["itemKey"]}
            original_results = deepcopy(manager.data["results"])
            catalog = {"checked_at":"2030-06-01T11:00:00", "snapshot":{"strictRoomCards":True, "roomCards":[card]}}
            self.assertEqual(manager.ingest_catalog_history({"other-company":catalog}),0)
            self.assertEqual(manager.ingest_catalog_history({entry.company_id:catalog}),1)
            self.assertEqual(manager.ingest_catalog_history({entry.company_id:catalog}),0)
            reopened = Manager(path)
            row = next(row for row in reopened.state()["entries"] if row["key"] == key)
            self.assertEqual(row["catalog_match"]["matched"],1)
            self.assertEqual(row["room_match"]["matched"],0)
            self.assertEqual(reopened.data["results"],original_results)
