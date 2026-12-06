import copy
import unittest

import test_catalog_review as catalog_tests
from booking_store import entry_key
from room_classifier import normalize


class InitialCatalogInventory(unittest.TestCase):
    def setUp(self):
        self.fixture = catalog_tests.UndatedCatalog()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.manager = self.fixture.manager
        self.entry = self.fixture.entries[2]
        self.key = self.fixture.key
        self.manager.store.meta["held_companies"] = [self.fixture.entries[0].company_id]

    def collect(self, *sources):
        return self.fixture.run_job(list(sources), all=True, ai_monitor=True)["catalog_review"]

    def test_initial_job_confirms_changes_and_saves_different_unit_prices(self):
        source = self.fixture.catalog(["B-1", "B-2", "프리미엄 데크 3", "숲속 강자갈 4"])
        for room, high in zip(source["rooms"], [80000, 70000, 110000, 69000]):
            room.update(max_price=high, price_evidence=f"1박 50,000~{high:,}원")
        next_source = copy.deepcopy(source)
        next_source["rooms"].reverse()
        report = self.collect(source, next_source)
        self.assertEqual((report["processed"], report["normal"], report["prices_saved"]), (1, 1, 4))
        self.assertEqual(len(self.fixture.calls), 2)
        current = self.manager.state()["entries"][2]
        self.assertEqual(current["rooms"], [room["title"] for room in source["rooms"]])
        self.assertEqual(current["catalog_review"]["matched_count"], 4)
        ledger = self.manager.data["catalog_unit_bindings"][self.key]
        self.assertEqual({name: record["item_key"] for name, record in ledger.items()},
                         {normalize(r["title"]): r["item_key"] for r in source["rooms"]})
        for room in source["rooms"]:
            self.assertEqual(current["catalog_prices"][room["item_key"]]["amount"], room["max_price"])
        self.assertEqual(self.collect(source)["prices_saved"], 0)
        self.assertEqual(len(self.fixture.calls), 3)

    def test_failed_or_changed_confirmation_cannot_replace_units_or_rates(self):
        source = self.fixture.catalog(["B-1", "B-2"])
        self.collect(source)
        old = copy.deepcopy(self.manager.store.meta["catalog_prices"])
        ledger = copy.deepcopy(self.manager.data["catalog_unit_bindings"])
        new = self.fixture.catalog(["B-1", "B-2", "애견 데크 3"])
        changed = copy.deepcopy(new)
        changed["rooms"][-1]["item_key"] += "9"
        for second in (changed, RuntimeError("원본 확인 실패")):
            report = self.collect(new, second)
            self.assertEqual((report["needs_review"], report["prices_saved"]), (1, 0))
            self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1", "B-2"])
            self.assertEqual(self.manager.store.meta["catalog_prices"], old)
            self.assertEqual(self.manager.data["catalog_unit_bindings"], ledger)
            self.assertTrue(self.manager.data["catalog_reviews"][self.key]["source_url"].endswith(self.entry.company_id + "/booking"))

    def test_unobserved_list_end_can_price_only_an_existing_bound_room(self):
        source = self.fixture.catalog(["B-1", "B-2"])
        self.collect(source)
        previous = copy.deepcopy(self.manager.store.meta["catalog_prices"][self.key])
        partial = self.fixture.catalog(["B-1", "B-2", "새 데크 3"])
        first, second, extra = partial["rooms"]
        partial["rooms"] = [first, extra]
        first.update(max_price=82000, price_evidence="1박 50,000~82,000원")
        partial.update(inventory_complete=False, source_count=None, unresolved_count=None, reason="객실 목록의 끝 미확인")
        report = self.collect(partial)
        self.assertEqual(len(self.fixture.calls), 2)
        self.assertEqual((report["needs_review"], report["prices_saved"]), (1, 1))
        row = self.manager.state()["entries"][2]
        self.assertEqual(row["rooms"], ["B-1", "B-2"])
        self.assertIsNone(row["catalog_review"]["source_count"])
        self.assertIsNone(row["catalog_review"]["unresolved_count"])
        self.assertFalse(row["catalog_review"]["inventory_verified"])
        self.assertNotIn("None", row["catalog_review"]["reason"])
        self.assertEqual(row["catalog_prices"][first["item_key"]]["amount"], 82000)
        self.assertEqual(row["catalog_prices"][second["item_key"]], previous[second["item_key"]])
        self.assertNotIn(extra["item_key"], row["catalog_prices"])
        self.assertEqual(self.manager.data["catalog_unit_bindings"][self.key][normalize("B-2")]["item_key"], second["item_key"])

    def test_price_uses_merchant_link_and_keeps_the_observed_listing_url(self):
        source = self.fixture.catalog(["B-1", "B-2"])
        merchant_url = source["source_url"]
        source["source_url"] += "/items"
        self.collect(source)
        row = self.manager.state()["entries"][2]
        self.assertEqual(row["catalog_review"]["source_url"], source["source_url"])
        for rate in row["catalog_prices"].values():
            self.assertEqual(rate["source_url"], merchant_url)
            self.assertEqual(rate["listing_url"], source["source_url"])

    def test_storefront_observations_preserve_the_compared_urls_on_the_catalog_receipt(self):
        source = self.fixture.catalog(["B-1", "B-2"])
        root = source["source_url"]
        source["showcase_urls"] = [
            root + "?startDate=2026-12-06&endDate=2026-12-07",
            root + "?startDate=2026-12-09&endDate=2026-12-10",
        ]
        self.collect(source)
        entry = self.manager.state()["entries"][2]
        self.assertEqual(entry["catalog_review"]["showcase_urls"], source["showcase_urls"])
        self.assertEqual(entry["catalog_review"]["source_url"], root)
        self.assertEqual({rate["source_url"] for rate in entry["catalog_prices"].values()}, {root})

    def test_missing_unit_or_archived_sibling_cannot_be_auto_reassigned(self):
        source = self.fixture.catalog(["B-1", "B-2"])
        self.collect(source)
        prior = copy.deepcopy(self.manager.store.meta["catalog_prices"])
        self.collect(self.fixture.catalog(["B-1"]))
        self.assertEqual(self.manager.data["catalog_reviews"][self.key]["matched_count"], 1)
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1", "B-2"])
        second = source["rooms"][1]["item_key"]
        self.assertEqual(self.manager.store.meta["catalog_prices"][self.key][second], prior[self.key][second])
        self.assertEqual(len(self.fixture.calls), 2)
        first, sibling = self.fixture.entries[:2]
        self.manager.store.meta["held_companies"] = [self.entry.company_id]
        self.manager.store.meta["archived"] = [entry_key(sibling)]
        self.manager.store.apply({"revision": self.manager.store.entries()[1], "edits": [{
            "key": entry_key(sibling), "rooms_only": True, "rooms": [first.rooms[0], *sibling.rooms]}]})
        mixed = self.fixture.catalog([*first.rooms, *sibling.rooms])
        report = self.collect(mixed)
        self.assertEqual((report["processed"], report["normal"]), (1, 1))
        self.assertEqual(self.manager.store.entries()[0][0].rooms, first.rooms)
        self.assertEqual(self.manager.data["catalog_reviews"][entry_key(first)]["matched_count"], len(first.rooms))
        self.assertEqual(len(self.fixture.calls), 3)
