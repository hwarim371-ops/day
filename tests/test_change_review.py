import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from openpyxl import Workbook
import booking_manager as manager
import naver_room_booking_upgraded as core
from booking_store import entry_key
from cloud.runner import execute
from test_cloud import FakeBridge
from test_manager import FakeCollector
from test_room_classifier import card


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = Path(self.temp.name)
        wb = Workbook()
        ws = wb.active
        ws.title = "DB"
        ws.append(["고유번호", "대분류", "중분류", "금액", "세분류1", "세분류2"])
        for i in range(8):
            ws.append([str(123450000 + i), "테스트", f"분류{i}", "5만원", "A-1", "A-2"])
        wb.save(folder / core.DB_FILENAME)
        wb.close()
        self.manager = manager.Manager(folder)
        self.entries, self.rev = self.manager.store.entries()
        self.keys = [entry_key(e) for e in self.entries]
        self.visited = []
        self.views = {e.company_id: self.catalog("A-1", "A-2") for e in self.entries}
        views, visited = self.views, self.visited

        class Collector(FakeCollector):
            def get_snapshot(self, company):
                visited.append(company)
                value = views[company]
                if isinstance(value, Exception):
                    raise value
                return "https://example.invalid", value

            refresh_snapshot = recheck_snapshot = get_snapshot

        self.collector = Collector

    def catalog(self, *names):
        return {"roomCards": [dict(card(name, name), priceAmount=50000) for name in names],
                "strictRoomCards": True, "listingStable": True, "occupancy_evidence": "verified"}

    def seed(self, keys):
        for key in keys:
            self.manager.data["proposals"][key] = {"changed": True, "safe": True, "added": ["이전 후보"],
                                                   "review": [], "removed": [], "excluded": []}
        self.manager.persist()

    def run_daily(self, previous_state=None):
        with patch.object(core, "BrowserCollector", self.collector):
            _, job = execute(FakeBridge(), self.manager, {"kind": "collect", "payload": {
                "all": True, "revision": self.manager.store.entries()[1], "date": "2026-12-01"}}, previous_state)
        return job

    def test_same_legacy_scheduled_payload_checks_seven_and_rerun(self):
        # Start with a healthy first row: the seven dashboard entries should be visited first.
        self.seed(self.keys[1:])
        self.views[self.entries[2].company_id] = self.catalog("A-1", "A-2", "A-3")
        self.views[self.entries[3].company_id] = self.catalog("A-1", "A-2", "독채 별관")
        self.views[self.entries[4].company_id] = TimeoutError("시간 초과")
        self.views[self.entries[5].company_id] = self.catalog()
        self.manager.store.meta["manual_rooms"] = {self.keys[6]: {"rooms": ["A-1", "A-2"]}}
        self.views[self.entries[6].company_id] = self.catalog("A-1")
        # An extra candidate needs a DB decision, while a missing manual room needs a fresh source read.
        job = self.run_daily()
        self.assertEqual(job["change_review"], {
            "pending": 7, "auto_handled": 3, "needs_action": 1, "collection_failed": 3, "new": 0})
        self.assertIn("변경 점검 7건 중 자동 처리 3건", job["message"])
        self.assertEqual(self.visited[0], self.entries[1].company_id)
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["A-1", "A-2", "A-3"])
        self.assertEqual(self.manager.store.entries()[0][6].rooms, ["A-1", "A-2"])
        manual = self.manager.data["proposals"][self.keys[6]]
        result = self.manager.data["results"][self.keys[6]]
        self.assertTrue(manual["collection_review"])
        self.assertFalse(manual["changed"])
        self.assertEqual(manual["removed"], [])
        self.assertEqual(manual["manual_missing"], ["A-2"])
        self.assertEqual((manual["manual_source"]["dated_matched"], manual["manual_source"]["dated_missing"]), (1, 1))
        self.assertEqual((result["matched"], result["missing"], result["total"]), (1, 1, None))
        for index in (4, 5):
            p = self.manager.data["proposals"][self.keys[index]]
            self.assertEqual(p["added"], ["이전 후보"])
            self.assertFalse(p["safe"])
            self.assertTrue(p["review_reason"])
        pending = [r for r in self.manager.state()["entries"] if manager.needs_change_review(r)]
        self.assertEqual(len(pending), 4)
        job = self.run_daily()
        self.assertEqual(job["change_review"], {
            "pending": 4, "auto_handled": 0, "needs_action": 1, "collection_failed": 3, "new": 0})
        self.assertEqual(len(self.manager.store.history(self.keys[2])), 1)

    def test_empty_queue_reports_new_and_respects_published_queue_after_upgrade(self):
        self.seed(self.keys[:2])
        published = self.manager.state()
        for row in published["entries"]:
            row["proposal"] = None
        self.views[self.entries[3].company_id] = self.catalog("A-1", "A-2", "독채 별관")
        job = self.run_daily(published)
        self.assertEqual(job["change_review"], {
            "pending": 0, "auto_handled": 0, "needs_action": 0, "collection_failed": 0, "new": 1})

    def test_legacy_absence_and_excluded_review_project_as_source_without_erasing_saved_rooms(self):
        entry, key = self.entries[0], self.keys[0]
        title = "구역 안내"
        source = dict(card(title, "notice"), itemUrl="https://m.place.naver.com/accommodation/123450000/room/0?reviewItem=0")
        self.manager.data["catalogs"][entry.company_id] = {"snapshot": {"roomCards": [source]}}
        old = {"before": entry.rooms, "proposed": entry.rooms[:1], "removed": entry.rooms[1:],
               "added": [], "review": [{"title": title}], "changed": True, "safe": False}
        self.manager.data["proposals"][key] = old
        row = self.manager.state()["entries"][0]
        self.assertEqual(row["review_kind"], "source")
        self.assertEqual(row["proposal"]["source_missing"], entry.rooms[1:])
        self.assertEqual(row["proposal"]["proposed"], entry.rooms)
        self.assertEqual((row["proposal"]["removed"], row["proposal"]["review"]), ([], []))
        self.assertEqual(old["proposed"], entry.rooms[:1])

    def test_package_review_resolves_inventory_without_storing_an_occupancy_rate(self):
        from test_inventory_evidence import offer
        names = ["가든 카라반", "언덕 카라반"]
        key = self.keys[0]
        self.manager.store.apply({"revision": self.rev, "edits": [{
            "key": key, "rooms_only": True, "room_authority": "auto", "rooms": names}]})
        package = offer("[아침 PKG] 가든 카라반", 2)
        source = self.views[self.entries[0].company_id]
        source["roomCards"] = [offer(names[0], 1), package, offer(names[1], 3)]
        self.manager.data["proposals"][key] = {"changed": True, "added": [package["title"]]}
        job = self.run_daily()
        self.assertEqual(job["change_review"]["auto_handled"], 1)
        row = self.manager.state()["entries"][0]
        self.assertIsNone(row["review_kind"])
        self.assertFalse(manager.needs_change_review(row))
        self.assertTrue(row["result"]["inventory_verified"])
        self.assertIsNone(row["result"]["reserved"])
        self.assertIsNone(self.manager.store.history(key)[-1]["rate"])
        self.assertEqual(self.manager.store.entries()[0][0].rooms, names)

    def test_existing_webapp_can_recollect_all_seven_by_key_without_new_ui(self):
        self.seed(self.keys[1:])
        published = self.manager.state()
        with patch.object(core, "BrowserCollector", self.collector):
            for selection, expected in [([self.keys[0]], None), (self.keys[1:], 7)]:
                _, job = execute(FakeBridge(), self.manager, {"kind": "collect", "payload": {
                    "keys": selection, "revision": self.rev, "date": "2026-12-01"}}, published)
                self.assertEqual((job.get("change_review") or {}).get("auto_handled"), expected)

    def test_unvisited_rows_fail_closed_and_last_known_details_survive(self):
        self.seed(self.keys[1:])
        self.views[self.entries[1].company_id] = RuntimeError("네이버 접근 제한")
        with self.assertRaisesRegex(RuntimeError, "수집 미확인 7건"):
            self.run_daily()
        self.assertEqual(self.manager.job["state"], "failed")
        self.assertEqual(self.manager.job["change_review"]["collection_failed"], 7)
        self.assertEqual(len(self.visited), 1)
        self.assertEqual(self.manager.data["proposals"][self.keys[1]]["added"], ["이전 후보"])

    def test_later_closure_preserves_verified_same_day_revenue(self):
        source = self.views[self.entries[0].company_id]
        for card in source["roomCards"]:
            card["statusLabels"] = ["예약완료"]
            card["availabilityState"] = "closed"
        self.run_daily()
        before = self.manager.store.history(self.keys[0])[-1]
        self.assertEqual(before["revenue"], 100000)
        self.views[self.entries[0].company_id] = dict(self.catalog(),
            occupancy_evidence="closed", occupancy_issue="휴장 확인")
        self.run_daily()
        self.assertEqual(self.manager.store.history(self.keys[0])[-1], before)
        result = self.manager.data["results"][self.keys[0]]
        self.assertEqual((result["reserved"], result["occupancy_evidence"]), (2, "verified"))
        self.assertEqual(result["later_observation"]["occupancy_evidence"], "closed")

    def test_unconfirmed_full_occupancy_alone_is_not_a_db_change(self):
        source = self.views[self.entries[0].company_id]
        for card in source["roomCards"]:
            card["statusLabels"] = ["예약마감"]
            card["availabilityState"] = "closed"
        job = self.run_daily()
        row = self.manager.state()["entries"][0]
        self.assertIsNone(row["result"]["reserved"])
        self.assertEqual(row["result"]["raw_observation"]["closed"], 2)
        self.assertFalse(manager.needs_change_review(row))
        self.assertTrue(manager.needs_change_review({**row, "changed": True}))
        self.assertEqual(job["change_review"]["new"], 0)
        self.assertEqual(job["issues"], 1)
        history = self.manager.store.history(self.keys[0])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["occupancy_evidence"], "unknown")
        self.assertEqual(history[0]["raw_observation"], {"closed": 2, "total": 2, "confirmed_sold": 0})
        self.assertTrue(all(history[0][field] is None for field in ("reserved", "total", "rate", "revenue")))

    def test_failed_first_read_has_one_nonnumeric_marker_only_for_attempted_rows(self):
        self.seed(self.keys[1:])
        self.views[self.entries[1].company_id] = RuntimeError("네이버 접근 제한")
        with self.assertRaises(RuntimeError):
            self.run_daily()
        for index, key in enumerate(self.keys):
            history = self.manager.store.history(key)
            if index == 1:
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["occupancy_evidence"], "unknown")
                self.assertIsNone(history[0]["revenue"])
            else:
                self.assertEqual(history, [])

    def test_parser_only_staleness_requests_recollection_without_creating_a_room_change(self):
        self.run_daily()
        self.manager.data["results"][self.keys[0]]["parser_version"] = "older"
        row = self.manager.state()["entries"][0]
        self.assertTrue(row["result"]["stale"])
        self.assertTrue(row["result"]["parser_stale_only"])
        self.assertFalse(manager.needs_change_review(row))
        self.manager.data["results"][self.keys[0]]["rules_revision"] = "different"
        self.assertTrue(manager.needs_change_review(self.manager.state()["entries"][0]))

    def test_verified_scan_accepts_exact_multiline_ui_proposal_only(self):
        entry = self.entries[0]
        key = self.keys[0]
        self.views[entry.company_id] = self.catalog("A-1", "A-2", "A-3")
        with patch.object(core, "BrowserCollector", self.collector):
            self.manager.start("scan", {"keys": [key], "date": "2026-12-01", "revision": self.rev})
            self.manager.worker.join(5)
        proposal = self.manager.data["proposals"][key]
        self.assertTrue(proposal["verified_change"])
        edit = {"rooms_only": True, "from_proposal": True, "key": key, "room_authority": "auto"}
        with self.assertRaises(ValueError):
            self.manager.apply({"revision": self.rev, "edits": [{**edit, "rooms": "A-1"}]})
        self.manager.apply({"revision": self.rev, "edits": [{**edit, "rooms": "\n".join(proposal["proposed"])}]})
        self.assertEqual(self.manager.store.entries()[0][0].rooms, ["A-1", "A-2", "A-3"])

    def test_confirmed_closure_recorded_with_empty_counts_and_open_inventory_review_retained(self):
        self.seed([self.keys[1]])
        for index in (0, 1):
            self.views[self.entries[index].company_id] = dict(self.catalog(),
                occupancy_evidence="closed", occupancy_issue="휴장 확인")
        job = self.run_daily()
        self.assertEqual(job["change_review"]["collection_failed"], 1)
        self.assertEqual(job["change_review"]["new"], 0)
        for index in (0, 1):
            row = self.manager.state()["entries"][index]
            self.assertEqual(row["result"]["status"], "휴장 확인")
            self.assertIsNone(row["result"]["reserved"])
            self.assertEqual(manager.needs_change_review(row), index == 1)
            history = self.manager.store.history(self.keys[index])[-1]
            self.assertEqual(history["occupancy_evidence"], "closed")
            self.assertIsNone(history["revenue"])


if __name__ == "__main__":
    unittest.main()
