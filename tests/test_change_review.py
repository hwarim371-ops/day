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
from room_classifier import item_key
from cloud.runner import execute
from cloud.snapshot import pack, unpack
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

    def save_review_rows(self, *indexes, **payload):
        edits = [{"key": self.keys[i], "rooms_only": True, "room_authority": "manual",
                  "rooms": ["A-1", "A-2"]} for i in indexes]
        return self.manager.apply({"revision": self.manager.state()["revision"], "review_edit": True,
                                   "edits": edits, **payload})

    def review_pending(self):
        return [row["key"] for row in self.manager.state()["entries"] if row["review_recollection_pending"]]

    def collect_keys(self, keys, *, batch=True):
        with patch.object(core, "BrowserCollector", self.collector):
            return execute(FakeBridge(), self.manager, {"kind": "collect", "payload": {
                "keys": keys, "revision": self.manager.state()["revision"], "date": "2026-12-01",
                "review_batch": batch}})

    def test_legacy_approval_saves_identical_rooms_without_browser_and_survives_snapshot(self):
        self.collect_keys([self.keys[0]], batch=False)
        state = self.manager.state()
        row = state["entries"][0]
        cards = self.manager.data["dated_sources"][row["company_id"]]["snapshot"]["roomCards"]
        payload = {"revision": state["revision"], "key": row["key"], "items_checked_at": row["items_checked_at"],
                   "rules_revision": row["rules_revision"], "collect_after": True, "date": "unused",
                   "decisions": [{"itemKey": item_key(c), "mode": "include", "target_key": row["key"]} for c in cards]}
        with patch.object(core, "BrowserCollector", side_effect=AssertionError("approval must only save")):
            response, job = execute(FakeBridge(), self.manager, {"kind": "approve-review", "payload": payload})
        self.assertEqual(job["state"], "completed")
        self.assertEqual(response["review_recollection_pending"], [row["key"]])
        self.assertEqual(self.manager.store.entries()[0][0].rooms, ["A-1", "A-2"])
        with tempfile.TemporaryDirectory() as restored:
            snapshot_state = unpack(pack(self.manager), restored)
            reopened = manager.Manager(restored)
            self.assertTrue(snapshot_state["entries"][0]["review_recollection_pending"])
            self.assertTrue(reopened.state()["entries"][0]["review_recollection_pending"])
            self.assertEqual(reopened.state()["entries"][0]["result"]["status"], "수정 저장 완료 · 재수집 대기")

    def test_failed_and_untouched_rows_stay_pending_but_success_is_ready_to_publish(self):
        self.save_review_rows(0, 1, 2)
        # This unrelated generic edit must not become part of the review batch.
        row = self.manager.state()["entries"][3]
        self.manager.apply({"revision": self.manager.state()["revision"], "edits": [{**row, "rooms": ["B-1"]}]})
        self.assertTrue(self.manager.state()["entries"][3]["pending_collection"])
        self.views[self.entries[1].company_id] = RuntimeError("네이버 접근 제한")
        _, progress = self.collect_keys(self.keys[:4])
        self.assertEqual(progress["state"], "issues")
        self.assertEqual(progress["review_recollection"], {"selected": 3, "completed": 1})
        self.assertEqual(self.visited, [e.company_id for e in self.entries[:2]])
        self.assertEqual(self.review_pending(), self.keys[1:3])
        self.assertIn("접근 제한", self.manager.state()["entries"][1]["result"]["status"])
        self.assertEqual(self.manager.store.history(self.keys[2]), [])
        with tempfile.TemporaryDirectory() as restored:
            unpack(pack(self.manager), restored)
            rows = manager.Manager(restored).state()["entries"]
            self.assertEqual([row["key"] for row in rows if row["review_recollection_pending"]], self.keys[1:3])

    def test_stopped_batch_keeps_unvisited_rows_and_daily_collection_retries_them(self):
        self.save_review_rows(0, 1)
        get_snapshot = self.collector.get_snapshot

        def stop_after_first_read(collector, company):
            result = get_snapshot(collector, company)
            self.manager.stop.set()
            return result

        with patch.object(self.collector, "get_snapshot", stop_after_first_read):
            _, progress = self.collect_keys(self.keys[:2])
        self.assertEqual(progress["state"], "stopped")
        self.assertEqual(self.review_pending(), self.keys[1:2])
        self.run_daily()
        self.assertEqual(self.review_pending(), [])
        self.visited.clear()
        with self.assertRaisesRegex(ValueError, "재수집 대기 중인 저장 항목이 없습니다"):
            self.collect_keys(self.keys[:2])
        self.assertEqual(self.visited, [])

    def test_same_date_and_same_list_confirmation_requires_new_success_after_restart(self):
        key = self.keys[0]
        self.save_review_rows(0)
        self.collect_keys([key])
        self.assertEqual(self.review_pending(), [])
        old_workspace = self.manager.state_path.read_bytes()
        # A DB transaction may finish just before the workspace status write is interrupted.
        self.save_review_rows(0)
        self.manager.state_path.write_bytes(old_workspace)
        self.manager = manager.Manager(self.temp.name)
        self.assertEqual(self.review_pending(), [key])
        self.views[self.entries[0].company_id] = TimeoutError("시간 초과")
        self.collect_keys([key])
        self.assertEqual(self.review_pending(), [key])
        self.assertIn("시간 초과", self.manager.state()["entries"][0]["result"]["status"])
        self.views[self.entries[0].company_id] = self.catalog("A-1", "A-2")
        self.collect_keys([key])
        self.assertEqual(self.review_pending(), [])
        self.assertEqual(len(self.manager.store.history(key)), 1)

    def test_legacy_room_editor_save_queues_key_but_generic_save_is_still_separate(self):
        key, generic_key = self.keys[:2]
        state = self.manager.state()
        self.manager.store.meta["changed"] = [generic_key]
        edit = {"key": key, "rooms_only": True, "room_authority": "manual", "from_proposal": False, "rooms": ["A-1", "A-2"]}
        saved = self.manager.apply({"revision": state["revision"], "force_manual": True, "edits": [edit]})
        self.assertEqual(saved["review_recollection_pending"], [key])
        self.assertEqual(self.review_pending(), [key])
        self.assertTrue(self.manager.state()["entries"][1]["pending_collection"])

    def test_explicit_review_editor_ignores_combined_collection_flag(self):
        key = self.keys[0]
        edit = {"key": key, "rooms_only": True, "room_authority": "manual", "rooms": "다른 객실"}
        with patch.object(core, "BrowserCollector", side_effect=AssertionError("review edit must only save")):
            result, progress = execute(FakeBridge(), self.manager, {"kind": "apply", "payload": {
                "review_edit": True, "revision": self.rev, "edits": [edit], "date": "unused", "collect_after": True}})
        self.assertEqual(progress["state"], "completed")
        self.assertEqual(result["review_recollection_pending"], [key])
        self.assertEqual(self.manager.store.entries()[0][0].rooms, ["다른 객실"])

    def test_review_all_collects_latest_active_review_queue_despite_client_filters(self):
        self.save_review_rows(0, 3)
        revision = self.manager.store.entries()[1]
        self.manager.archive({"revision": revision, "keys": self.keys[3:5], "archived": True})
        published = self.manager.state()
        published["entries"][5]["proposal"] = {"changed": True}
        self.seed([self.keys[1], self.keys[4]])
        self.manager.data["proposals"][self.keys[2]] = {"changed": False, "collection_review": True}
        payload = {"review_all": True, "change_review": True, "all": False, "revision": revision, "date": "2026-12-01",
                   "keys": [self.keys[3], self.keys[5], self.keys[0], self.keys[0]]}
        with patch.object(core, "BrowserCollector", self.collector):
            _, progress = execute(FakeBridge(), self.manager, {"kind": "collect", "payload": payload}, published)
        self.assertEqual((progress["total"], progress["completed"]), (3, 3))
        rooms = progress["room_matching"]
        self.assertEqual(rooms["complete"] + rooms["partial"] + rooms["unverified"], 3)
        self.assertIn("예약 상태 확인 완료", progress["message"])
        self.assertEqual(progress["change_review"], {"pending": 3, "auto_handled": 3, "needs_action": 0,
                                                   "collection_failed": 0, "new": 0})
        self.assertEqual(self.visited, [e.company_id for e in self.entries[:3]])
        self.assertEqual(self.review_pending(), [])

    def test_review_all_uses_no_browser_for_empty_stale_or_conflicting_request(self):
        payload = {"review_all": True, "all": False, "revision": self.rev, "date": "2026-12-01", "keys": self.keys[:1]}
        with patch.object(core, "BrowserCollector", side_effect=AssertionError("no collection expected")) as collector:
            for kind, update, message in [
                ("collect", {}, "수집할 확인 필요 항목이 없습니다"),
                ("collect", {"revision": "stale"}, "DB가 바뀌었습니다"),
                ("collect", {"all": True}, "다른 수집 범위"),
                ("collect", {"review_batch": True}, "다른 수집 범위"),
                ("scan", {}, "수집에서만"),
            ]:
                with self.subTest(kind=kind, update=update), self.assertRaisesRegex(ValueError, message):
                    self.manager.start(kind, {**payload, **update})
            collector.assert_not_called()

    def test_saved_review_batch_stays_separate_from_entire_review_queue(self):
        self.save_review_rows(0, 2)
        self.seed([self.keys[1]])
        _, progress = self.collect_keys(self.keys[:2])
        self.assertEqual((progress["total"], progress["completed"]), (1, 1))
        self.assertEqual(self.visited, [self.entries[0].company_id])
        self.assertEqual(self.review_pending(), [self.keys[2]])
        self.assertTrue(manager.needs_change_review(self.manager.state()["entries"][1]))

    def test_same_legacy_scheduled_payload_checks_seven_and_rerun(self):
        # Start with a healthy first row: the seven dashboard entries should be visited first.
        self.seed(self.keys[1:])
        self.views[self.entries[2].company_id] = self.catalog("A-1", "A-2", "A-3")
        self.views[self.entries[3].company_id] = self.catalog("A-1", "A-2", "독채 별관")
        self.views[self.entries[4].company_id] = TimeoutError("시간 초과")
        self.views[self.entries[5].company_id] = self.catalog()
        self.manager.store.meta["manual_rooms"] = {self.keys[6]: {"rooms": ["A-1", "A-2"]}}
        self.views[self.entries[6].company_id] = self.catalog("A-1")
        # New seasonal listings do not alter the registered roster. Missing registered rooms still need a new dated check.
        job = self.run_daily()
        self.assertEqual(job["change_review"], {
            "pending": 7, "auto_handled": 4, "needs_action": 0, "collection_failed": 3, "new": 0})
        self.assertIn("변경 점검 7건 중 자동 처리 4건", job["message"])
        self.assertEqual(self.visited[0], self.entries[1].company_id)
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["A-1", "A-2"])
        self.assertEqual(self.manager.data["proposals"][self.keys[2]]["proposed"], ["A-1", "A-2"])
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
        self.assertEqual(len(pending), 3)
        job = self.run_daily()
        self.assertEqual(job["change_review"], {
            "pending": 3, "auto_handled": 0, "needs_action": 0, "collection_failed": 3, "new": 0})
        self.assertEqual(len(self.manager.store.history(self.keys[2])), 1)

    def test_empty_queue_reports_new_and_respects_published_queue_after_upgrade(self):
        self.seed(self.keys[:2])
        published = self.manager.state()
        for row in published["entries"]:
            row["proposal"] = None
        self.views[self.entries[3].company_id] = self.catalog("A-1", "A-2", "독채 별관")
        job = self.run_daily(published)
        self.assertEqual(job["change_review"], {
            "pending": 0, "auto_handled": 0, "needs_action": 0, "collection_failed": 0, "new": 0})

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

    def test_package_only_inventory_stays_in_review_until_physical_units_are_verified(self):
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
        self.assertEqual(job["change_review"]["auto_handled"], 0)
        row = self.manager.state()["entries"][0]
        self.assertEqual(row["review_kind"], "inventory")
        self.assertEqual(row["review_reason_type"], "inventory")
        self.assertEqual(job["change_review"]["needs_action"], 1)
        self.assertTrue(manager.needs_change_review(row))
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

    def test_later_closure_preserves_history_but_excludes_current_count(self):
        source = self.views[self.entries[0].company_id]
        for card in source["roomCards"]:
            card["statusLabels"] = ["예약완료"]
            card["availabilityState"] = "closed"
        self.run_daily()
        before = self.manager.store.history(self.keys[0])[-1]
        self.assertEqual((before["reserved"], before["total"], before["revenue"]), (2, 2, None))
        self.views[self.entries[0].company_id] = dict(self.catalog(),
            occupancy_evidence="closed", occupancy_issue="휴장 확인")
        self.run_daily()
        self.assertEqual(self.manager.store.history(self.keys[0])[-1], before)
        result = self.manager.data["results"][self.keys[0]]
        self.assertEqual((result["reserved"], result["occupancy_evidence"]), (None, "closed"))
        self.assertEqual(result["previous_verified"]["reserved"], 2)
        self.assertFalse(result["counting_eligible"])

    def test_unconfirmed_full_occupancy_is_excluded_and_requires_source_review(self):
        source = self.views[self.entries[0].company_id]
        for card in source["roomCards"]:
            card["statusLabels"] = ["예약마감"]
            card["availabilityState"] = "closed"
        job = self.run_daily()
        row = self.manager.state()["entries"][0]
        self.assertIsNone(row["result"]["reserved"])
        self.assertEqual(row["result"]["raw_observation"]["closed"], 2)
        self.assertTrue(manager.needs_change_review(row))
        self.assertTrue(manager.needs_change_review({**row, "changed": True}))
        self.assertEqual(job["change_review"]["new"], 1)
        self.assertEqual(job["issues"], 1)
        history = self.manager.store.history(self.keys[0])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["occupancy_evidence"], "unknown")
        self.assertEqual(history[0]["raw_observation"], {"closed": 2, "total": 2, "confirmed_sold": 0})
        self.assertTrue(all(history[0][field] is None for field in ("reserved", "total", "rate", "revenue")))

    def test_daily_collection_requires_evidence_for_each_partially_closed_room(self):
        for index, label in enumerate(["예약마감", "매진", "예약가능"]):
            first, second = self.views[self.entries[index].company_id]["roomCards"]
            first.update(statusLabels=[label], availabilityState="available" if label == "예약가능" else "closed")
            second.update(statusLabels=["예약가능"], availabilityState="available")

        job = self.run_daily()
        weak, sold, open_rooms = [row["result"] for row in self.manager.state()["entries"][:3]]
        self.assertEqual(job["issues"], 1)
        self.assertFalse(weak["counting_eligible"])
        self.assertFalse(weak["pricing_verified"])
        self.assertEqual(weak["raw_observation"], {"closed": 1, "total": 2, "confirmed_sold": 0})
        self.assertEqual([c["availability_state"] for c in weak["room_checks"]], ["closed", "available"])
        self.assertTrue(all(weak[field] is None for field in ("total", "reserved", "revenue")))
        point = self.manager.histories()[self.keys[0]][-1]
        self.assertEqual(point["raw_observation"], weak["raw_observation"])
        self.assertTrue(all(point[field] is None for field in ("reserved", "total", "rate", "revenue")))
        self.assertEqual((sold["reserved"], sold["total"], sold["revenue"]), (1, 2, None))
        self.assertEqual((open_rooms["reserved"], open_rooms["total"], open_rooms["revenue"]), (0, 2, 0))

    def test_same_day_recheck_does_not_publish_last_verified_count_as_current(self):
        first, second = self.views[self.entries[0].company_id]["roomCards"]
        first.update(statusLabels=["매진"], availabilityState="closed")
        second.update(statusLabels=["예약가능"], availabilityState="available")
        self.collect_keys(self.keys[:1], batch=False)
        first["statusLabels"] = ["예약마감"]
        self.collect_keys(self.keys[:1], batch=False)

        with tempfile.TemporaryDirectory() as temp:
            published = unpack(pack(self.manager), temp)
            current = published["entries"][0]["result"]
            self.assertEqual(current["previous_verified"]["reserved"], 1)
            self.assertFalse(current["counting_eligible"])
            self.assertIsNone(current["reserved"])
            reopened = manager.Manager(temp)
            point = reopened.histories()[self.keys[0]][-1]
            self.assertEqual(point["occupancy_evidence"], "unknown")
            self.assertEqual(point["raw_observation"]["closed"], 1)
            self.assertIsNone(point["revenue"])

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

    def test_dated_success_and_failure_preserve_outstanding_inventory_proposal(self):
        company = self.entries[0].company_id
        key = self.keys[0]
        self.views[company] = self.catalog("A-1", "A-2", "A-3")
        with patch.object(core, "BrowserCollector", self.collector):
            self.manager.start("scan", {"keys": [key], "date": "2026-12-01", "revision": self.rev})
            self.manager.worker.join(5)
        proposal = self.manager.data["proposals"][key].copy()
        self.assertTrue(proposal["verified_change"])
        for source, expected in [(self.catalog("A-1", "A-2"), "정상"), (TimeoutError("시간 초과"), "시간 초과")]:
            self.views[company] = source
            self.collect_keys([key], batch=False)
            self.assertEqual(self.manager.data["proposals"][key], proposal)
            self.assertIn(expected, self.manager.data["results"][key]["status"])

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
