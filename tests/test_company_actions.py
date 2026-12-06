import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from test_cloud import FakeBridge
from test_manager import FakeCollector, core, fixture, manager
from booking_store import entry_key
from cloud.runner import execute
from cloud.snapshot import pack, unpack


class CompanyActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.manager = manager.Manager(self.folder)
        entries, self.revision = self.manager.store.entries()
        self.keys = [entry_key(e) for e in entries]
        self.company = self.keys[:2]
        self.scope = {"company_scope": True, "keys": self.company, "revision": self.revision}

    def test_hold_and_resume_persist_by_company_and_preserve_data(self):
        store = self.manager.store
        original = store.db.read_bytes(), store.result.read_bytes()
        store.meta["review_recollection_pending"] = {self.keys[0]: "saved-1"}
        store.save_meta()
        with patch.object(core, "BrowserCollector", side_effect=AssertionError("unexpected collection")):
            response, job = execute(FakeBridge(), self.manager, {"kind": "hold", "payload": {**self.scope, "held": True}})
            self.assertEqual(response, {"keys": self.company, "companies": 1, "count": 2, "held": True})
            self.assertEqual((job["state"], job["completed"], job["total"]), ("completed", 2, 2))
            self.assertEqual((store.db.read_bytes(), store.result.read_bytes()), original)
            destination = self.folder / "restored"
            destination.mkdir()
            unpack(pack(self.manager), destination)
            restored = manager.Manager(destination)
            self.assertEqual([r["held"] for r in restored.state()["entries"]], [True, True, False])
            self.assertFalse(any(r["archived"] for r in restored.state()["entries"]))
            self.assertEqual(restored.store.meta["review_recollection_pending"], {self.keys[0]: "saved-1"})
            self.assertEqual([entry_key(e) for e in restored.select({"all": True, "revision": self.revision})], self.keys[2:])
            with self.assertRaisesRegex(ValueError, "보류"):
                restored.select(self.scope)
            with self.assertRaisesRegex(ValueError, "보류"):
                restored.start("scan", {"keys": self.company[:1], "revision": self.revision})
            with self.assertRaisesRegex(ValueError, "대기"):
                restored.start("collect", {**self.scope, "company_scope": False, "review_batch": True})
            restored.hold({**self.scope, "held": False})
            restored.hold({**self.scope, "held": False})
            self.assertEqual([entry_key(e) for e in restored.select(self.scope)], self.company)
            self.assertEqual(len(restored.select({"all": True, "revision": self.revision})), 3)

    def test_new_category_of_held_company_inherits_hold_and_must_be_selected_to_resume(self):
        self.manager.hold({**self.scope, "held": True})
        store = self.manager.store
        workbook = load_workbook(store.db)
        workbook["DB"].append(["123456789", "테스트 캠핑장", "추가 분류", "6만원", "C-1"])
        workbook.save(store.db)
        workbook.close()
        current = self.manager.state()
        held = [row["key"] for row in current["entries"] if row["held"]]
        self.assertEqual(len(held), 3)
        with self.assertRaisesRegex(ValueError, "분류가 바뀌"):
            self.manager.hold({**self.scope, "revision": current["revision"], "held": False})
        self.manager.hold({**self.scope, "keys": held, "revision": current["revision"], "held": False})
        self.assertEqual(len(self.manager.select({"revision": current["revision"], "all": True})), 4)

    def test_invalid_group_cannot_change_any_company(self):
        for method, flag in [(self.manager.archive, {"archived": True}), (self.manager.hold, {"held": True})]:
            for change in [{"keys": []}, {"keys": self.keys[:1]}, {"keys": [self.keys[0]] * 2},
                           {"keys": self.company + ["absent"]}, {"keys": True}, {"revision": "stale"}, {"all": True}]:
                with self.subTest(method=method.__name__, change=change), self.assertRaises(ValueError):
                    method({**self.scope, **flag, **change})
        with patch.object(self.manager.store, "save_meta", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.manager.hold({**self.scope, "held": True})
            with self.assertRaises(OSError):
                self.manager.archive({**self.scope, "archived": True})
        self.assertEqual(self.manager.store.meta["archived"], [])
        self.assertFalse(self.manager.store.meta.get("held_companies"))

    def test_company_archive_preserves_history_and_legacy_restore(self):
        original_history = self.manager.store.history(self.keys[0])
        originals = self.manager.store.db.read_bytes(), self.manager.store.result.read_bytes()
        response, job = execute(FakeBridge(), self.manager, {"kind": "archive", "payload": {**self.scope, "archived": True}})
        self.assertEqual((response["companies"], response["count"], job["completed"]), (1, 2, 2))
        self.assertEqual((self.manager.store.db.read_bytes(), self.manager.store.result.read_bytes()), originals)
        self.assertEqual([r["archived"] for r in self.manager.state()["entries"]], [True, True, False])
        self.assertEqual(self.manager.store.history(self.keys[0]), original_history)
        self.assertEqual(self.manager.archive({**self.scope, "company_scope": False, "archived": False}), {"count": 2})
        self.assertEqual(len(self.manager.select({"all": True, "revision": self.revision})), 3)

    def test_only_selected_collects_and_full_skips_held_company(self):
        seen = set()

        class CountingCollector(FakeCollector):
            def get_snapshot(self, company):
                seen.add(company)
                return super().get_snapshot(company)

        with patch.object(core, "BrowserCollector", CountingCollector):
            _, job = execute(FakeBridge(), self.manager, {"kind": "collect", "payload": self.scope})
            self.assertEqual(seen, {"123456789"})
            self.assertEqual((job["completed"], job["total"]), (2, 2))
            seen.clear()
            self.manager.hold({**self.scope, "held": True})
            rev = self.manager.state()["revision"]
            _, job = execute(FakeBridge(), self.manager, {"kind": "collect", "payload": {"revision": rev, "all": True}})
            self.assertEqual(seen, {"987654321"})
            self.assertEqual((job["completed"], job["total"]), (1, 1))

    def test_desktop_recollecting_only_held_rows_never_opens_browser(self):
        self.manager.hold({**self.scope, "held": True})
        with patch.object(core, "BrowserCollector", side_effect=AssertionError("unexpected collection")):
            results = core.run_collection(self.folder, date(2026, 12, 6), ["예약마감"], "db", "off", False, 1,
                                          lambda text: None, target_excel_rows={2, 3})
        self.assertEqual(results, [])
