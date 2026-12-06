import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_manager import Manager
from cloud.runner import execute
from cloud.snapshot import pack, unpack
from room_classifier import item_key
from test_cloud import FakeBridge
from test_manager import FakeCollector, fixture


class BatchDesk(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        fixture(self.home)
        self.m = Manager(self.home)
        self.state = self.m.state()

    def edit(self, e, **fields):
        before = {k: copy.deepcopy(e[k]) for k in (
            "company_id", "major", "sheet_title", "region", "rooms", "price", "unit_prices", "room_authority")}
        before["price_policy"] = e["price_policy"].get("mode", "")
        row = {k: copy.deepcopy(e[k]) for k in ("key", "company_id", "major", "sheet_title", "region", "rooms", "price", "unit_prices")}
        return {**row, "baseline": before, **fields}

    def save(self, *edits, approvals=()):
        return execute(FakeBridge(), self.m, {"kind": "apply", "payload": {
            "desk_batch": True, "review_edit": True, "collect_after": False, "revision": self.state["revision"],
            "edits": list(edits), "source_approvals": list(approvals)}})

    def test_new_company_can_start_without_rooms_and_survives_the_cloud_snapshot(self):
        entries = self.m.store.entries()[0]
        new = {"company_id":"874923611", "major":"신규 캠핑장", "sheet_title":"신규 캠핑장",
               "price":"", "room_authority":"auto", "rooms":[]}
        def register(edit, **extra):
            return execute(FakeBridge(), self.m, {"kind":"apply", "payload":{
                "revision":self.m.store.entries()[1], "create_company":True, "edits":[edit], **extra}})
        reply, outcome = register(new)
        self.assertEqual(outcome["state"], "completed")
        revision = self.m.store.entries()[1]
        with tempfile.TemporaryDirectory() as folder:
            state = unpack(pack(self.m),folder)
            row = next(e for e in state["entries"] if e["key"] == reply["keys"][0])
            self.assertEqual((row["company_id"],row["rooms"],row["archived"]), (new["company_id"],[],False))
            restored = Manager(Path(folder)).store.entries()[0]
            self.assertEqual(restored[:-1],entries)
            self.assertEqual(restored[-1].rooms,[])
        for edit, extra in [
            ({**new,"sheet_title":"다른 이름"}, {}),
            ({**new,"company_id":"874923612"}, {}),
            ({**new,"key":reply["keys"][0],"rooms":["새 이름"]}, {}),
            ({**new,"company_id":"874923612","sheet_title":"다른 이름"},{"force_manual":True}),
        ]:
            with self.assertRaises(ValueError):
                register(edit,**extra)
        self.assertEqual(self.m.store.entries()[1],revision)

    def test_mixed_price_and_name_edit_commits_once_and_waits_for_collection(self):
        a,b,c = self.state["entries"]
        history_bytes = self.m.store.result.read_bytes()
        history_stamp = self.m.store.result.stat().st_mtime_ns
        with patch("naver_room_booking_upgraded.BrowserCollector", side_effect=AssertionError("no collection")), patch.object(
                self.m.store, "apply", wraps=self.m.store.apply) as transaction:
            saved, job = self.save(self.edit(a, rooms=["A-1","A-3"], room_authority="manual"),
                                   self.edit(c, unit_prices={"B-1":75000}))
        self.assertEqual(job["state"], "completed")
        self.assertEqual(transaction.call_count, 1)
        self.assertEqual(saved["saved_keys"], [a["key"],c["key"]])
        self.assertEqual(saved["review_recollection_pending"], saved["saved_keys"])
        self.assertEqual(history_bytes, self.m.store.result.read_bytes())
        self.assertEqual(history_stamp, self.m.store.result.stat().st_mtime_ns)
        self.assertEqual(self.m.state()["entries"][2]["price_policy"], {})
        with tempfile.TemporaryDirectory() as folder:
            state=unpack(pack(self.m), folder)
            rows=state["entries"]
            self.assertEqual(rows[0]["rooms"], ["A-1","A-3"])
            self.assertEqual(rows[2]["unit_prices"], {"B-1":75000})
            self.assertEqual(rows[2]["room_authority"], "auto")
            self.assertFalse(rows[1]["review_recollection_pending"])

    def test_invalid_later_edit_does_not_write_first_or_create_pending_request(self):
        a,b,c = self.state["entries"]
        before=self.m.store.db.read_bytes()
        with self.assertRaisesRegex(ValueError,"중복 객실"):
            self.save(self.edit(a, price="80000", price_mode="manual"), self.edit(b, rooms=["G-1","G-1"]))
        self.assertEqual(self.m.store.db.read_bytes(), before)
        self.assertFalse(any(e["review_recollection_pending"] for e in self.m.state()["entries"]))

    def test_desk_renames_existing_result_sheet_and_preserves_legacy_rows_and_can_start_without_history(self):
        a, b, c = self.state["entries"]
        wb = load_workbook(self.m.store.result)
        old_rows = list(wb[a["sheet_title"]].values)
        wb.close()
        self.save(self.edit(a, sheet_title="이름 바뀐 사이트"), self.edit(c, unit_prices={"B-1":35000}))
        wb = load_workbook(self.m.store.result)
        self.assertNotIn(a["sheet_title"], wb.sheetnames)
        self.assertEqual(list(wb["이름 바뀐 사이트"].values), old_rows)
        wb.close()
        self.m.store.result.unlink()
        self.state = self.m.state()
        a = self.state["entries"][0]
        self.save(self.edit(a, sheet_title="결과 없는 분류"))
        self.assertFalse(self.m.store.result.exists())

    def test_rejects_metadata_conflict_even_when_workbook_revision_is_identical(self):
        a,b,_ = self.state["entries"]
        old=self.edit(a, rooms=["새 객실"])
        self.m.store.meta["unit_prices"]={a["key"]: {"A-1":59000}}
        with self.assertRaisesRegex(ValueError,"원장 내용이 변경"):
            self.save(self.edit(b, region="서울"),old)
        self.assertEqual(self.m.state()["entries"][1]["region"],b["region"])

    def test_price_and_approved_source_assignments_validate_before_one_write(self):
        with patch("naver_room_booking_upgraded.BrowserCollector",FakeCollector):
            response,job=execute(FakeBridge(),self.m,{"kind":"collect","payload":{
                    "revision":self.state["revision"],"keys":[self.state["entries"][0]["key"]],"date":"2026-12-06"}})
        self.state=self.m.state()
        a,b,c=self.state["entries"]
        cards=self.m.data["dated_sources"][a["company_id"]]["snapshot"]["roomCards"]
        choices=[{"itemKey":item_key(item),"mode":"include","target_key":a["key"] if item["title"].startswith("A") else b["key"],
                  "room_name":"별관" if item["title"]=="A-1" else item["title"]} for item in cards]
        approval={"key":a["key"],"revision":self.state["revision"], "items_checked_at":a["items_checked_at"],
                  "rules_revision":a["rules_revision"],"decisions":choices,"archive_empty_keys":[]}
        inputs=[self.edit(a,rooms=["별관","A-2"],unit_prices={"별관":65000}),self.edit(b),self.edit(c,region="평창")]
        with patch.object(self.m.store,"apply",wraps=self.m.store.apply) as transaction:
            with self.assertRaisesRegex(ValueError,"상품 배정"):
                self.save(*[inputs[0],{**inputs[1],"rooms":["수동 이름"]},inputs[2]],approvals=[approval])
            self.assertFalse(transaction.called)
            response,job=self.save(*inputs,approvals=[approval])
            self.assertEqual(transaction.call_count,1)
        a,b,c=self.m.state()["entries"]
        self.assertEqual(a["unit_prices"],{"별관":65000})
        self.assertEqual(a["rooms"],["별관","A-2"])
        self.assertEqual(c["region"],"평창")
        self.assertTrue(all(e["review_recollection_pending"] for e in [a,b,c]))
        self.assertEqual(response["saved_keys"],[a["key"],b["key"],c["key"]])
