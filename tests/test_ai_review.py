import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from io import BytesIO

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from test_manager import fixture, FakeCollector
from test_room_classifier import card
import booking_manager
from booking_store import entry_key
from cloud.snapshot import pack


class CodexReviewedRooms(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        fixture(self.folder)
        self.manager = booking_manager.Manager(self.folder)
        self.entry = self.manager.store.entries()[0][2]
        self.key = entry_key(self.entry)

    def snapshot(self, *names):
        cards = []
        for index, name in enumerate(names, 1):
            path = f"/booking/3/bizes/200/items/{index}"
            cards.append({**card(name, path), "text": f"{name}\n캠핑사이트, 기준 2인\n최소 1박\n50,000원",
                          "itemUrl": f"https://m.booking.naver.com{path}?startDate=2026-12-06&endDate=2026-12-07",
                          "availabilityState": "available", "availabilityEvidence": True, "priceAmount": 50000})
        return {"url": f"https://m.place.naver.com/accommodation/{self.entry.company_id}/room?checkin=20261206&checkout=20261207",
                "listingStable": True, "occupancy_evidence": "verified", "selectedStayText": "12.6 ~ 12.7 1박",
                "roomCards": cards, "strictRoomCards": True}

    def run_review(self, view, second=None, **payload):
        class Collector(FakeCollector):
            def get_snapshot(self, company):
                return view["url"], copy.deepcopy(view)

            def refresh_snapshot(self, company):
                other = view if second is None else second
                return other["url"], copy.deepcopy(other)

        with patch.object(booking_manager.core, "BrowserCollector", Collector):
            self.manager.start("collect", {"keys": [self.key], "revision": self.manager.store.entries()[1],
                               "date": "2026-12-06", "ai_review": True, "change_review": True,
                               "source_job_id": "preceding-full-job", **payload})
            self.manager.worker.join(10)
        self.assertFalse(self.manager.busy())
        return self.manager.job

    def test_verified_addition_recounts_saved_db_and_survives_cloud_roundtrip(self):
        before = self.manager.store.db.read_bytes()
        job = self.run_review(self.snapshot("B-1", "B-2", "B-3"))
        report = job["ai_review"]
        self.assertEqual(job["normal"], 1, job["message"])
        self.assertEqual((report["changed_entries"], report["verified_after_fix"]), (1, 1))
        self.assertEqual(report["rows"][0]["added"], [{"title": "B-3", "item_key": "product:/booking/3/bizes/200/items/3"}])
        self.assertEqual(report["rows"][0]["outcome"], "fixed_verified")
        self.assertEqual(self.manager.data["results"][self.key]["total"], 3)
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1", "B-2", "B-3"])
        self.assertEqual(next(self.manager.store.home.glob("수정전_*/" + self.manager.store.db.name)).read_bytes(), before)
        with ZipFile(BytesIO(pack(self.manager))) as archive:
            current = json.loads(archive.read("state.json"))
            self.assertEqual(current["job"]["ai_review"], report)
        replay = self.run_review(self.snapshot("B-1", "B-2", "B-3"))
        self.assertEqual(replay["ai_review"]["changed_entries"], 0)
        self.assertEqual(replay["ai_review"]["rows"][0]["outcome"], "verified")

    def test_stable_product_rename_keeps_existing_rate(self):
        original = self.snapshot("B-1", "B-2")
        self.manager.data["catalogs"][self.entry.company_id] = {"snapshot": original}
        self.manager.store.meta["unit_prices"] = {self.key: {"B-1": 45000}}
        job = self.run_review(self.snapshot("숲속-1", "B-2"))
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["숲속-1", "B-2"], job["message"])
        self.assertEqual(self.manager.store.meta["unit_prices"][self.key], {"숲속-1": 45000})
        self.assertEqual(job["ai_review"]["rows"][0]["renamed"][0]["before"], "B-1")

    def test_changed_second_read_manual_and_wrong_date_do_not_modify_ledger(self):
        before = self.manager.store.db.read_bytes()
        valid = self.snapshot("B-1", "B-2", "B-3")
        wrong_date = copy.deepcopy(valid)
        wrong_date["roomCards"][2]["itemUrl"] = wrong_date["roomCards"][2]["itemUrl"].replace("12-06", "12-05")
        for first, second in ((valid, self.snapshot("B-1", "B-2")), (wrong_date, valid), (valid, wrong_date)):
            report = self.run_review(first, second)["ai_review"]
            self.assertEqual(report["changed_entries"], 0)
            self.assertEqual(self.manager.store.db.read_bytes(), before)
        self.manager.store.meta["manual_rooms"] = {self.key: {"rooms": self.entry.rooms}}
        report = self.run_review(valid)["ai_review"]
        self.assertEqual(self.manager.store.db.read_bytes(), before)
        self.assertEqual(report["needs_review"], 1)
        self.assertTrue(report["rows"][0]["reason"])

    def restored_unit(self, number):
        return {"title": f"B-{number}", "itemKey": f"product:/booking/3/bizes/200/items/{number}",
                "index": number - 1, "reason": "stable_listing_absence", "checkin_date": "2026-11-27"}

    def configure_inactive(self, *units):
        meta = self.manager.store.meta
        meta["auto_inactive_rooms"] = {self.key: list(units)}
        meta["room_rules"] = {self.entry.company_id: {
            u["itemKey"]: {"mode": "include", "title": u["title"]} for u in units}}
        return meta["room_rules"][self.entry.company_id]

    def test_restores_only_confirmed_returning_products_and_preserves_existing_prices(self):
        units = [self.restored_unit(i) for i in (3, 4, 5)]
        self.configure_inactive(*units)
        prices = {"B-1": 47000, "B-3": 52000}
        self.manager.store.meta["unit_prices"] = {self.key: prices.copy()}
        view = self.snapshot("B-1", "B-2", "B-3", "B-4")
        before = self.manager.store.db.read_bytes()
        job = self.run_review(view)
        self.assertEqual(job["normal"], 1, job["message"])
        row = job["ai_review"]["rows"][0]
        self.assertEqual(row["outcome"], "fixed_verified")
        self.assertEqual(row["restored"], [{"title": u["title"], "item_key": u["itemKey"]} for u in units[:2]])
        self.assertEqual(row["added"], [])
        self.assertEqual(self.manager.store.meta["auto_inactive_rooms"][self.key], [units[2]])
        self.assertEqual(self.manager.store.meta["unit_prices"][self.key], prices)
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1", "B-2", "B-3", "B-4"])
        self.assertEqual(self.manager.data["results"][self.key]["total"], 4)
        self.assertEqual(next(self.manager.store.home.glob("수정전_*/" + self.manager.store.db.name)).read_bytes(), before)
        with ZipFile(BytesIO(pack(self.manager))) as archive:
            self.assertEqual(json.loads(archive.read("state.json"))["job"]["ai_review"]["rows"][0], row)
            self.assertEqual(json.loads(archive.read("catalog.json"))["auto_inactive_rooms"][self.key], [units[2]])
        self.assertEqual(self.run_review(view)["ai_review"]["changed_entries"], 0)

    def test_unproven_restorations_preserve_ledger_and_archive(self):
        before = self.manager.store.db.read_bytes()
        for case in ("wrong_prior_id", "no_include", "wrong_rule_title", "duplicate_rule", "duplicate_archive",
                     "renamed_return", "wrong_date", "changed_second_read", "also_added", "manual",
                     "unknown_reason", "missing_reason", "existing_product_rebound"):
            with self.subTest(case=case):
                unit = self.restored_unit(3)
                regular = self.snapshot("B-1", "B-2", "B-3")
                second = None
                self.manager.store.meta["manual_rooms"] = {}
                if case == "wrong_prior_id":
                    unit["itemKey"] = self.restored_unit(9)["itemKey"]
                elif case == "unknown_reason":
                    unit["reason"] = "owner_hold"
                elif case == "missing_reason":
                    del unit["reason"]
                elif case == "existing_product_rebound":
                    self.manager.data["catalogs"][self.entry.company_id] = {"snapshot": self.snapshot("B-1", "B-2")}
                    existing = regular["roomCards"][0]
                    existing["itemKey"] = existing["itemKey"].replace("/items/1", "/items/8")
                    existing["itemUrl"] = existing["itemUrl"].replace("/items/1", "/items/8")
                inactive = [unit, unit.copy()] if case == "duplicate_archive" else [unit]
                rules = self.configure_inactive(*inactive)
                if case == "no_include":
                    rules.clear()
                elif case == "wrong_rule_title":
                    rules[unit["itemKey"]]["title"] = "다른 객실"
                elif case == "duplicate_rule":
                    rules[self.restored_unit(9)["itemKey"]] = rules[unit["itemKey"]].copy()
                elif case == "renamed_return":
                    regular = self.snapshot("B-1", "B-2", "새 객실 3")
                elif case == "wrong_date":
                    regular["roomCards"][2]["itemUrl"] = regular["roomCards"][2]["itemUrl"].replace("12-06", "12-05")
                elif case == "changed_second_read":
                    second = self.snapshot("B-1", "B-2")
                elif case == "also_added":
                    regular = self.snapshot("B-1", "B-2", "B-3", "B-4")
                elif case == "manual":
                    self.manager.store.meta["manual_rooms"] = {self.key: {"rooms": self.entry.rooms}}
                job = self.run_review(regular, second)
                self.assertEqual(job["ai_review"]["changed_entries"], 0)
                self.assertEqual(self.manager.store.db.read_bytes(), before)
                self.assertEqual(self.manager.store.meta["auto_inactive_rooms"][self.key], inactive)

    def test_ai_monitor_and_broad_scopes_cannot_write_rooms(self):
        before = self.manager.store.db.read_bytes()
        snap = self.snapshot("B-1", "B-2", "B-3")
        job = self.run_review(snap, ai_monitor=True, ai_review=False)
        self.assertNotIn("ai_review", job)
        self.assertEqual(self.manager.store.db.read_bytes(), before)
        job = self.run_review(snap, all=True)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.manager.store.db.read_bytes(), before)
