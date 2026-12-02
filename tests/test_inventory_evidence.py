import sys
import tempfile
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import booking_manager as manager
import naver_room_booking_upgraded as core
from booking_store import entry_key
from room_classifier import partition
from room_reconcile import plan_changes
from test_manager import fixture, FakeCollector
from test_room_classifier import card


def offer(title, key, capacity=4, business="10", state="available"):
    details = f"글램핑, 기준 2인 (최대 {capacity}인)\n침실 1, 침대 1, 욕실 1, 최소 1박"
    return dict(card(title, f"/booking/3/bizes/{business}/items/{key}", text=title + "\n" + details),
                reserved=state == "closed", availabilityEvidence=state == "available",
                statusLabels=["예약마감"] if state == "closed" else [])


class PackageInventory(unittest.TestCase):
    def test_plans_share_one_type_and_preserve_raw_offers_and_both_states(self):
        base = offer("가든 카라반 : 잔디 마당", 1, state="closed")
        promo = offer("[아침 PKG] 가든 카라반", 2)
        cards = [base, promo, offer("언덕 카라반", 3)]
        groups = partition({"roomCards": cards})
        self.assertEqual(len(groups["room"]), 2)
        self.assertEqual([c["itemKey"] for c in groups["excluded"]], [promo["itemKey"]])
        first = groups["room"][0]
        self.assertEqual(first["occupancyScope"], "room_type")
        self.assertEqual(first["availabilityState"], "available")
        self.assertFalse(first["reserved"])
        self.assertEqual([p["state"] for p in first["ratePlanEvidence"]], ["closed", "available"])
        self.assertTrue(base["reserved"])
        for state, expected in [("unknown", "unknown"), ("closed", "closed")]:
            cards[1] = offer("[아침 PKG] 가든 카라반", 2, state=state)
            result = partition({"roomCards": cards})["room"][0]
            self.assertEqual(result["availabilityState"], expected)
            self.assertFalse(result["saleConfirmed"])

    def test_unproven_types_remain_distinct_and_user_inclusion_wins(self):
        base = offer("가든 카라반 : 잔디 마당", 1)
        pkg = offer("[아침 PKG] 가든 카라반", 2)
        for cards, rules in [
                ([base, offer("[아침 PKG] 가든 카라반", 2, capacity=5)], {}),
                ([base, offer("[아침 PKG] 가든 카라반", 2, business="11")], {}),
                ([base, offer("[아침 PKG] 별동 가든 카라반", 2)], {}),
                ([base, offer("가든 카라반 : 별채", 3), pkg], {}),
                ([offer("가든 카라반 : 301호", 1), pkg], {}),
                ([base, pkg], {pkg["itemKey"]: {"mode": "include"}})]:
            with self.subTest(cards=[c["title"] for c in cards], rules=rules):
                grouped = partition({"roomCards": cards}, rules)
                self.assertEqual(len(grouped["room"]), len(cards))
                self.assertFalse(any(c.get("ratePlanEvidence") for c in grouped["room"]))

    def test_item_type_offers_never_establish_a_physical_occupancy_count(self):
        names = ["가든 카라반 : 잔디 마당", "언덕 카라반"]
        cards = [offer(names[0], 1, state="closed"), offer("[아침 PKG] 가든 카라반", 2), offer(names[1], 3)]
        snapshot = {"roomCards": cards, "listingStable": True, "occupancy_evidence": "verified"}
        entry = core.DbEntry(2, "12345000", "숙소", "숙소", "50000", names)
        observed = core.analyze_entry_snapshot(entry, snapshot, [], "matched", "")
        self.assertEqual((observed.occupancy_scope, observed.occupancy_evidence), ("room_type", "unknown"))
        self.assertEqual(observed.status, "객실형 판매상태 확인 · 실물 객실 수 미확인")
        self.assertFalse(observed.missing_count)

    def test_repeated_processing_is_safe_and_orphan_package_is_not_removed(self):
        pkg = offer("[아침 PKG] 가든 카라반", 2)
        snapshot = {"roomCards": [offer("가든 카라반", 1), pkg]}
        once = partition(snapshot)
        self.assertEqual(once, partition(snapshot))
        self.assertEqual(partition({"roomCards": [pkg]})["room"][0]["itemKey"], pkg["itemKey"])


class Withdrawals(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        path = Path(self.folder.name)
        fixture(path)
        self.manager = manager.Manager(path)
        entries, revision = self.manager.store.entries()
        entry = entries[2]
        self.key = entry_key(entry)
        self.rooms = [f"B-{i}" for i in range(1, 14)]
        self.manager.store.apply({"revision": revision, "edits": [{
            "rooms_only": True, "room_authority": "auto", "key": self.key, "rooms": self.rooms}]})
        self.entry = self.manager.store.entries()[0][2]
        self.cards = [dict(card(name, f"/booking/3/bizes/90/items/{i}"), availabilityEvidence=True)
                      for i, name in enumerate(self.rooms, 1)]
        self.ids = [c["itemKey"] for c in self.cards]
        self.snapshot = {"roomCards": self.cards[:-2], "listingStable": True, "occupancy_evidence": "verified"}
        self.manager.data["room_bindings"][self.key] = {name.lower(): iid for name, iid in zip(self.rooms, self.ids)}
        self.prior = [{"title": name, "itemKey": "", "index": i, "checkin_date": "2026-11-01",
                       "inactive_since": "2026-11-01T22:00:00"} for i, name in [(14, "B-16"), (15, "B-17")]]
        self.manager.store.meta["auto_inactive_rooms"] = {self.key: list(self.prior)}

    def collect(self, proof, returned=False):
        calls = []
        view = {**self.snapshot, "roomCards": self.cards if returned else self.snapshot["roomCards"]}

        class Recheck(FakeCollector):
            def get_snapshot(self, company):
                return "https://example.invalid", view

            refresh_snapshot = get_snapshot

            def confirm_inventory_withdrawal(self, company, product, siblings):
                calls.append(product)
                return proof.get(product)

        with patch.object(core, "BrowserCollector", Recheck):
            self.manager.start("collect", {"keys": [self.key], "revision": self.manager.store.entries()[1],
                                         "date": "2026-12-01"})
            self.manager.worker.join(10)
        self.assertFalse(self.manager.busy())
        self.assertNotEqual(self.manager.job["state"], "failed", self.manager.job["message"])
        return calls

    def test_absences_above_limit_need_independent_proof_but_never_auto_edit_db(self):
        proof = {"catalogUrl": "public catalog", "redirectUrl": "same business's serving storefront"}
        self.assertEqual(set(self.collect({self.ids[-2]: proof})), set(self.ids[-2:]))
        self.assertEqual(self.manager.store.entries()[0][2].rooms, self.rooms)
        self.collect({iid: proof for iid in self.ids[-2:]})
        self.assertEqual(self.manager.store.entries()[0][2].rooms, self.rooms)
        archived = self.manager.store.meta["auto_inactive_rooms"][self.key]
        self.assertEqual(archived, self.prior)
        diagnosis = self.manager.data["results"][self.key]["diagnosis"]
        self.assertEqual(diagnosis["rooms"], self.rooms[:-2])
        self.assertEqual([unit["itemKey"] for unit in diagnosis["inactive_new"]], self.ids[-2:])
        self.assertTrue(all(unit["reason"] == "verified_listing_absence" and unit["evidence"] == proof
                            for unit in diagnosis["inactive_new"]))
        self.assertFalse(diagnosis["applied"])
        self.assertFalse(self.manager.data["results"][self.key]["counting_eligible"])
        self.assertEqual(self.collect({}, returned=True), [])
        self.assertEqual(self.manager.store.entries()[0][2].rooms, self.rooms)
        self.assertEqual(self.manager.store.meta["auto_inactive_rooms"][self.key], self.prior)

    def test_dated_only_redirect_is_insufficient_for_inventory_change(self):
        col = core.BrowserCollector(date(2026, 12, 1), [], False, 25, lambda _: None)
        page = col._page = Mock()
        item = "/booking/3/bizes/90/items/13"
        sibling = "/booking/3/bizes/90/items/12"
        origin = "https://m.booking.naver.com"
        storefront = origin + "/booking/3/bizes/90"
        snap = {"url": "catalog", "listingStable": True, "roomCards": [{"itemKey": "product:" + sibling}]}
        def set_landing(target, **kwargs):
            page.url = storefront if "startDate" in target else origin + item
        with patch.object(col, "get_price_snapshot", return_value=("catalog", snap)):
            page.goto.side_effect = set_landing
            self.assertIsNone(col.confirm_inventory_withdrawal("99999", "product:" + item, ["product:" + sibling]))
            self.assertEqual(page.goto.call_count, 2)
            page.goto.side_effect = None
            page.url = storefront
            proof = col.confirm_inventory_withdrawal("99999", "product:" + item, ["product:" + sibling])
            self.assertEqual(proof["undatedDetailUrl"], origin + item)
            self.assertEqual(proof["undatedRedirectUrl"], storefront)
            self.assertIn("startDate=2026-12-01", proof["detailUrl"])

    def test_manual_or_unstable_or_changed_scope_never_requests_limit_override(self):
        bindings = self.manager.data["room_bindings"][self.key]
        for options, snapshot in [({"manual": True}, self.snapshot), ({"split": True}, self.snapshot),
                                  ({}, {**self.snapshot, "listingStable": False}),
                                  ({}, {**self.snapshot, "roomCards": self.cards[:8]})]:
            plan = plan_changes(self.rooms, snapshot, {}, bindings, automatic=True,
                                inactive=self.prior, withdrawn={iid: {"found": True} for iid in self.ids}, **options)
            self.assertEqual(plan["withdrawal_candidates"], [])
            self.assertEqual(plan["rooms"], self.rooms)
