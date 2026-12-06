from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_manager import FakeCollector, fixture
from test_cloud import FakeBridge
from booking_manager import Manager, core
from booking_store import entry_key
from cloud.runner import execute


class CatalogDailyIdentity(unittest.TestCase):
    path = "/booking/3/bizes/44"
    stamp = "2026-11-15T07:00:00+09:00"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        fixture(folder)
        manager = Manager(folder)
        self.entry = manager.store.entries()[0][0]
        self.key = entry_key(self.entry)
        self.ids = [f"product:{self.path}/items/{i}" for i in (1, 2)]
        # A deployed 2.20 snapshot stores undated room IDs in its successful receipt.
        del manager.data["catalog_unit_bindings"]
        manager.data["catalog_reviews"] = {self.key: {"verified": True, "checked_at": self.stamp,
            "source_url": "https://m.booking.naver.com" + self.path, "rooms": [
                {"room_name": name, "item_key": iid} for name, iid in zip(self.entry.rooms, self.ids)]}}
        manager.persist()
        self.manager = Manager(folder)

    def test_dated_collection_cannot_replace_a_catalog_unit_with_another_product_of_the_same_name(self):
        manager = self.manager
        class Dated(FakeCollector):
            replacement = False
            hidden_prices = False
            def get_snapshot(inner, company):
                url, snapshot = super().get_snapshot(company)
                for i, item in enumerate(snapshot["roomCards"], 1):
                    path = f"{self.path}/items/{100 if inner.replacement and i == 1 else i}"
                    item.update(itemKey="product:" + path, schemaVersion=3, unitEvidence=True, overnightEvidence=True,
                                itemUrl=f"https://m.booking.naver.com{path}?startDate=2026-11-15&endDate=2026-11-16",
                                availabilityState="closed" if item["reserved"] else "available")
                    if inner.hidden_prices:
                        item["text"] = item["text"].replace("50000원", "")
                return url, snapshot
        def collect():
            with patch.object(core, "BrowserCollector", Dated):
                execute(FakeBridge(), manager, {"kind": "collect", "payload": {
                    "date": "2026-11-15", "keys": [self.key], "revision": manager.store.entries()[1]}})
            return manager.state()["entries"][0]["result"]
        result = collect()
        self.assertEqual((result["reservation_fact"]["reserved"], result["reservation_fact"]["total"]), (1, 2))
        Dated.hidden_prices = True
        self.assertEqual(collect()["reservation_fact"], {"reserved": 1, "total": 2, "revenue": None, "price_basis": "ledger"})
        Dated.replacement = True
        # A failed undated retry reports the failure while preserving the last registered ID.
        manager.data["catalog_reviews"][self.key] = {"verified": False, "rooms": []}
        result = collect()
        self.assertFalse(result.get("counting_eligible"))
        self.assertIsNone(result.get("reservation_fact"))
        self.assertIsNone(result["revenue"])
        self.assertIsNone(result["room_checks"][0]["identity_item_key"])
        self.assertEqual(manager.catalog_bindings(self.entry)["a-1"], self.ids[0])

    def test_user_edits_retain_only_active_unit_ids_and_explicit_product_choices_take_precedence(self):
        manager = self.manager
        manager.apply({"revision": manager.store.entries()[1], "edits": [
            {**asdict(self.entry), "key": self.key, "rooms": ["A-1", "새 객실"], "sheet_title": "새 분류명"}]})
        new = manager.store.entries()[0][0]
        ledger = manager.data["catalog_unit_bindings"]
        self.assertNotIn(self.key, ledger)
        self.assertEqual(ledger[entry_key(new)], {"a-1": {"item_key": self.ids[0], "checked_at": self.stamp}})
        new_id = "product:" + self.path + "/items/100"
        manager.store.meta.setdefault("manual_rooms", {})[entry_key(new)] = {
            "rooms": new.rooms, "capture_names": {new_id: "A-1"}}
        self.assertEqual(manager.catalog_bindings(new)["a-1"], new_id)
        self.assertEqual(manager.matching_aliases(new)["a-1"]["itemKey"], new_id)
