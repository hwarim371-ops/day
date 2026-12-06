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

    def test_ai_monitor_and_broad_scopes_cannot_write_rooms(self):
        before = self.manager.store.db.read_bytes()
        snap = self.snapshot("B-1", "B-2", "B-3")
        job = self.run_review(snap, ai_monitor=True, ai_review=False)
        self.assertNotIn("ai_review", job)
        self.assertEqual(self.manager.store.db.read_bytes(), before)
        job = self.run_review(snap, all=True)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.manager.store.db.read_bytes(), before)
