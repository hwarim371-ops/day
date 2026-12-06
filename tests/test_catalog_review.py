import copy
import io
import json
from datetime import datetime, timedelta, timezone
from dataclasses import asdict
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from test_manager import fixture
from booking_manager import Manager, core
from booking_catalog_review import project_catalog_review
from booking_store import entry_key
from cloud.runner import execute
from cloud.snapshot import pack, unpack


class UndatedCatalog(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.folder = Path(workspace.name)
        fixture(self.folder)
        self.manager = Manager(self.folder)
        self.entries, self.rev = self.manager.store.entries()
        self.key = entry_key(self.entries[2])
        self.calls = []

    def catalog(self, names, merchant="200"):
        path = f"/booking/3/bizes/{merchant}"
        return {"verified": True, "source_url": "https://m.booking.naver.com" + path, "merchant_path": path,
                "rooms": [{"item_key": f"product:{path}/items/{i}", "title": name, "min_price": 50000,
                           "max_price": 75000, "price_evidence": "1박 50,000~75,000원"} for i, name in enumerate(names, 1)]}

    def run_job(self, sources, **params):
        visits = self.calls
        class Source:
            def __init__(self, checkin, *args):
                if checkin is not None:
                    raise AssertionError("catalog received a check-in")
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def configure_stays(self, catalogs, rules, bindings):
                pass
            def get_base_catalog(self, company):
                visits.append(company)
                value = sources.pop(0)
                if isinstance(value, Exception):
                    raise value
                return copy.deepcopy(value() if callable(value) else value)
        class Bridge:
            def call(self, action, **kwargs):
                return {"stopRequested": False}
        payload = {"keys": [self.key], "revision": self.manager.store.entries()[1], **params}
        with patch.object(core, "BrowserCollector", Source):
            _, job = execute(Bridge(), self.manager, {"kind": "catalog", "payload": payload})
        self.assertIsNone(job["date"])
        return job

    def test_manual_roster_retry_is_an_ai_issue_but_requires_no_repeat_user_edits(self):
        rooms = self.entries[2].rooms
        reason = "달력 또는 예약 날짜 입력에 실제 선택 날짜가 표시됨"
        self.manager.store.meta["manual_rooms"] = {self.key: {"rooms": list(rooms)}}
        self.manager.store.meta["unit_prices"] = {self.key: {name: 250000 for name in rooms}}
        job = self.run_job([ValueError(reason)])
        row = self.manager.state()["entries"][2]
        projected = row["catalog_review"]
        stored = copy.deepcopy(self.manager.data["catalog_reviews"][self.key])
        self.assertEqual((job["issues"], job["catalog_review"]["needs_review"], job["normal"]), (1, 1, 0))
        self.assertTrue(stored["needs_review"])
        self.assertNotIn("user_action_required", stored)
        self.assertEqual((projected["source_needs_review"], projected["user_action_required"], projected["needs_review"]),
                         (True, False, False))
        self.assertEqual(projected["reason"], reason)
        self.assertEqual(project_catalog_review(row), projected)
        with ZipFile(io.BytesIO(pack(self.manager))) as z:
            raw = json.loads(z.read("workspace.json"))
            viewed = json.loads(z.read("state.json"))
            self.assertEqual(raw["catalog_reviews"][self.key], stored)
            self.assertEqual(viewed["entries"][2]["catalog_review"], projected)

        for delta in ({"unit_prices": {rooms[0]: 250000}}, {"room_inventory": [{"room": rooms[0]}]},
                      {"proposal": {"added": ["new"]}}, {"result": {"group_offer_reviews": {"평일 전체 대관": 1}}},
                      {"room_authority": "auto"}, {"result": {"status": "분류 간 객실 중복: 객실 배정 확인 필요"}},
                      {"changed": True, "review_recollection_attempted": False, "review_identity_attempted": False}):
            with self.subTest(delta=delta):
                self.assertTrue(project_catalog_review({**row, **delta})["user_action_required"])
        for reason in ("등록된 상품의 업체 번호와 현재 플레이스의 예약 업체 번호가 다름", "개별 숙박 객실 미확인",
                       "동일 객실명·상품 식별자 중복 또는 페이지 간 금액 불일치 · B-1"):
            self.assertTrue(project_catalog_review({**row, "catalog_review": {**stored, "reason": reason}})["needs_review"])

    def test_bound_auto_roster_can_use_each_direct_price_or_manually_set_common_price(self):
        reason = "예약 사이트가 날짜가 지정된 주소로 이동함"
        self.run_job([ValueError(reason)])
        row = self.manager.state()["entries"][2]
        rooms = row["rooms"]
        proof = {name: {"item_key": f"product:/booking/3/bizes/200/items/{i}",
                        "source_checked_at": "2026-12-06T21:08:15"} for i, name in enumerate(rooms, 1)}
        total = len(rooms)
        match = {"status": "matched", "expected": total, "matched": total, "rooms": proof}
        for prices in ({"unit_prices": {r: 250000 for r in rooms}, "price_policy": {"mode": "auto_max"}, "price_amount": 280000},
                       {"unit_prices": {}, "price_policy": {"mode": "manual"}, "price_amount": 120000}):
            active = {**row, **prices, "room_authority": "auto", "catalog_match": match}
            self.assertFalse(project_catalog_review(active)["needs_review"])
            for invalid in ({**match, "status": "registered"}, {**match, "expected": total + 1},
                            {**match, "rooms": dict.fromkeys(rooms, proof[rooms[0]])},
                            {**match, "rooms": {**proof, rooms[0]: {**proof[rooms[0]], "source_checked_at": None}}}):
                self.assertTrue(project_catalog_review({**active, "catalog_match": invalid})["needs_review"])

    def test_group_product_settles_only_the_ledger_item_proven_by_the_same_dated_listing(self):
        self.run_job([ValueError("예약 사이트가 날짜가 지정된 주소로 이동함")])
        base = self.manager.state()["entries"][2]
        rooms = ["캐빈3", "캐빈3,4"]
        day, stamp = "2026-12-06", "2026-12-06T22:10:00"
        merchant = "/booking/3/bizes/200"
        entry = {**base, "room_authority": "manual", "rooms": rooms,
                 "unit_prices": {rooms[0]: 190000, rooms[1]: 340000},
                 "room_inventory": [{"room": rooms[1], "units": ["캐빈3", "캐빈4"]}]}
        listing = {"company_id": entry["company_id"], "merchant_path": merchant, "date": day,
                   "url": "https://m.booking.naver.com" + merchant + "/items?guests=2&startDate=2026-12-06&endDate=2026-12-07"}
        key = "product:" + merchant + "/items/30"
        offer = {"room": rooms[1], "item_key": key, "structure": "one_sale_product", "product_count": 1,
                 "date": day, "checked_at": stamp, "source_url": "https://m.booking.naver.com" + key[8:] +
                 "?startDate=2026-12-06&endDate=2026-12-07", "listing_url": listing["url"],
                 "overlaps_registered": [rooms[0]], "physical_count": None, "counted": False,
                 "availability_state": "unknown"}
        result = {"date": day, "checked_at": stamp, "selected_day_sales": {"listing_source": listing},
                  "grouped_sale_products": [offer]}
        entry["result"] = result
        original = copy.deepcopy(entry)
        review = project_catalog_review(entry)
        self.assertEqual((review["source_needs_review"], review["user_action_required"]), (True, False))
        self.assertEqual(entry, original)
        for offer_changes in ({"date": "2026-12-05"}, {"checked_at": stamp + "Z"}, {"overlaps_registered": []},
                              {"structure": "unverified"}, {"product_count": 2}, {"product_count": True},
                              {"physical_count": 2}, {"counted": True}, {"listing_url": ""}, {"item_key": key + "1"}):
            with self.subTest(offer_changes=offer_changes):
                altered = {**entry, "result": {**result, "grouped_sale_products": [{**offer, **offer_changes}]}}
                self.assertTrue(project_catalog_review(altered)["needs_review"])
        for blocked in ({"grouped_sale_products": []}, {"grouped_sale_products": [offer, offer]},
                        {"superseded": True}, {"stale": True}, {"legacy": True}, {"group_offer_reviews": {rooms[0]: "수량 미확인"}},
                        {"room_checks": [{"room": rooms[0], "identity_item_key": key}]},
                        {"selected_day_sales": {"listing_source": {**listing, "company_id": "77777"}}}):
            with self.subTest(blocked=blocked):
                self.assertTrue(project_catalog_review({**entry, "result": {**result, **blocked}})["needs_review"])
        for unsettled in ({"unit_prices": {rooms[0]: 190000}}, {"proposal": {"added": ["캐빈4"]}},
                          {"room_inventory": entry["room_inventory"] + [{"room": rooms[0]}]}):
            self.assertTrue(project_catalog_review({**entry, **unsettled})["needs_review"])

    def test_resolved_exclusive_does_not_need_a_catalog_exception_or_weaken_real_conflicts(self):
        self.run_job([ValueError("예약 사이트가 날짜가 지정된 주소로 이동함")])
        entry = self.manager.state()["entries"][2]
        rooms = entry["rooms"]
        ids = {room: {"item_key": f"product:/booking/3/bizes/200/items/{i}",
                      "source_checked_at": "2026-12-06T22:00:00"} for i, room in enumerate(rooms, 1)}
        match = {"status": "matched", "expected": len(rooms), "matched": len(rooms), "rooms": ids}
        result = {"exclusive_offers": [{"room": rooms[-1], "item_key": ids[rooms[-1]]["item_key"]}]}
        entry.update(room_authority="auto", catalog_match=match, unit_prices={room: 120000 for room in rooms}, result=result)
        self.assertFalse(project_catalog_review(entry)["needs_review"])
        for changes in ({"unit_prices": {}}, {"result": {**result, "group_offer_reviews": {rooms[-1]: "미확인"}}},
                        {"result": {**result, "room_checks": [{"room": rooms[-1], "identity_item_key": ids[rooms[0]]["item_key"]}]}}):
            self.assertTrue(project_catalog_review({**entry, **changes})["needs_review"])

    def test_stored_catalog_high_can_complete_missing_rates_only_for_identical_official_rooms(self):
        rooms = self.entries[2].rooms
        self.run_job([ValueError("달력 또는 예약 날짜 입력에 실제 선택 날짜가 표시됨")])
        row = self.manager.state()["entries"][2]
        ids = {name: "product:/booking/3/bizes/200/items/" + str(i) for i, name in enumerate(rooms, 1)}
        proof = {name: {"item_key": iid, "source_checked_at": "2024-12-06T12:08:15"} for name, iid in ids.items()}
        match = {"status": "matched", "matched": len(rooms), "expected": len(rooms), "rooms": proof}
        record = {"amount": 80000, "max_amount": 80000, "min_amount": 60000, "basis": "catalog_high",
                  "title": rooms[-1], "source_url": "https://m.booking.naver.com/booking/3/bizes/200",
                  "merchant_path": "/booking/3/bizes/200", "checked_at": "2024-12-06T12:08:15+09:00"}
        sku = ids[rooms[-1]]
        entry = {**row, "room_authority": "auto", "catalog_match": match, "price_policy": {"mode": "auto_max"},
                 "price_amount": 280000, "unit_prices": {name: 250000 for name in rooms[:-1]}, "catalog_prices": {sku: record}}
        self.assertFalse(project_catalog_review(entry)["user_action_required"])
        for bad in ({"amount": 90000}, {"basis": "selected_date"}, {"min_amount": 99999}, {"checked_at": "2099-01-01T00:00:00+09:00"},
                    {"checked_at": "2024-01-01T00:00:00"}, {"merchant_path": "/booking/3/bizes/210"},
                    {"source_url": "https://m.booking.naver.com/booking/3/bizes/201"},
                    {"source_url": record["source_url"] + "?startDate=2024-12-06"}, {"title": ""}):
            with self.subTest(bad=bad):
                self.assertTrue(project_catalog_review({**entry, "catalog_prices": {sku: {**record, **bad}}})["needs_review"])
        for authority in ("manual", "auto"):
            conflict = {"room": rooms[-1], "identity_item_key": sku + "8"}
            self.assertTrue(project_catalog_review({**entry, "result": {"room_checks": [conflict]},
                "unit_prices": {r: 250000 for r in rooms}, "room_authority": authority})["needs_review"])
        self.assertTrue(project_catalog_review({**entry, "catalog_prices": {}})["user_action_required"])

    def test_missing_online_price_of_linked_complete_catalog_stays_ai_only_with_manual_rates(self):
        rooms = self.entries[2].rooms
        src = self.catalog(rooms)
        src["rooms"][0].update(min_price=None, max_price=None, price_evidence="")
        self.manager.store.meta["manual_rooms"] = {self.key: {"rooms": list(rooms)}}
        self.manager.store.meta["unit_prices"] = {self.key: {r: 120000 for r in rooms}}
        self.run_job([src])
        row = self.manager.state()["entries"][2]
        receipt = row["catalog_review"]
        self.assertTrue(receipt["source_needs_review"])
        self.assertFalse(receipt["user_action_required"])
        for delta in ({"inventory_verified": False}, {"unresolved_count": 1}, {"matched_count": 1},
                      {"reason": "등록 객실 1개 상품 ID 또는 분류 대조 필요"}, {"rooms": receipt["rooms"][:1]}):
            self.assertTrue(project_catalog_review({**row, "catalog_review": {**receipt, **delta}})["needs_review"])

    def test_initial_set_base_prices_without_touching_daily_results_and_history_bytes(self):
        day = "2026-12-02"
        results = {self.key: {"date": day, "reserved": 1, "total": 2, "status": "정상",
                              "reservation_fact": {"reserved": 1, "total": 2, "revenue": 60000}}}
        self.manager.data["results"] = copy.deepcopy(results)
        self.manager.store.meta["unit_prices"] = {self.key: {"B-1": 62000}}
        self.manager.store.save_meta()
        original = pack(self.manager)
        state = unpack(original, self.folder)
        self.manager = Manager(self.folder)
        with ZipFile(io.BytesIO(original)) as z:
            result_bytes, history_bytes = z.read("result.xlsx"), z.read("history.json")
        source = self.catalog(["B-1","B-2","B-3"])
        job = self.run_job([source], ai_monitor=True)
        self.assertEqual((job["issues"],job["catalog_review"]["prices_saved"]),(1,2))
        current = self.manager.store.meta["catalog_prices"][self.key]
        self.assertEqual(len(current), 2)
        self.assertEqual(next(iter(current.values()))["amount"], 75000)
        row = self.manager.state()["entries"][2]
        self.assertEqual(row["catalog_review"]["source_count"],3)
        self.assertEqual((row["catalog_review"]["matched_count"], row["catalog_review"]["priced_count"]),(2,2))
        self.assertEqual(row["rooms"], ["B-1","B-2"])
        self.assertEqual(row["unit_prices"], {"B-1":62000})
        self.assertEqual(self.manager.data["results"], results)
        with ZipFile(io.BytesIO(pack(self.manager))) as bundle:
            self.assertEqual(bundle.read("result.xlsx"), result_bytes)
            self.assertEqual(bundle.read("history.json"), history_bytes)
            self.assertEqual(json.loads(bundle.read("state.json"))["revision"],state["revision"])

    def test_followup_verifies_twice_adds_room_and_replay_avoids_db_edit(self):
        source = self.catalog(["B-1","B-2","B-3"])
        for room, high in zip(source["rooms"], [80000, 70000, 90000]):
            room.update(max_price=high, price_evidence=f"1박 50,000~{high:,}원")
        params = {"ai_review":True, "source_job_id":"undated-source"}
        job = self.run_job([source,source], **params)
        report = job["ai_review"]
        self.assertEqual(self.calls, [self.entries[2].company_id] * 2)
        self.assertEqual((report["normal"], report["changed_entries"],report["verified_after_fix"]),(1,1,1))
        self.assertEqual(report["rows"][0]["added"][0]["title"],"B-3")
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1","B-2","B-3"])
        self.assertEqual(report["prices_saved"],3)
        self.assertEqual([self.manager.store.meta["catalog_prices"][self.key][r["item_key"]]["amount"]
                          for r in source["rooms"]], [80000,70000,90000])
        revision = self.manager.store.entries()[1]
        again = self.run_job([source,source], **params)
        self.assertEqual((again["ai_review"]["changed_entries"],again["ai_review"]["prices_saved"]),(0,0))
        self.assertEqual(self.manager.store.entries()[1],revision)

    def test_source_drift_and_unknown_pricing(self):
        source = self.catalog(["B-1","B-2"]);other = copy.deepcopy(source)
        other["rooms"][0]["max_price"] = 90000
        job = self.run_job([source, other], ai_review=True, source_job_id="examined")
        self.assertEqual((job["issues"], job["ai_review"]["prices_saved"]), (1,0))
        self.assertNotIn(self.key, self.manager.store.meta.get("catalog_prices",{}))
        other["rooms"][0].update(min_price=None,max_price=None,price_evidence="")
        job = self.run_job([other])
        self.assertEqual(job["issues"],1)
        receipt = self.manager.state()["entries"][2]["catalog_review"]
        self.assertTrue(receipt["inventory_verified"])
        self.assertEqual((receipt["priced_count"],receipt["rooms"][0]["max_price"]), (1,None))

    def test_missing_displayed_price_preserves_last_confirmed_for_same_product_only(self):
        source = self.catalog(["B-1","B-2"])
        iid = source["rooms"][0]["item_key"]
        self.run_job([source])
        prior = self.manager.store.meta["catalog_prices"][self.key][iid].copy()
        hidden = copy.deepcopy(source)
        hidden["rooms"][0].update(min_price=None,max_price=None,price_evidence="")
        job = self.run_job([hidden])
        self.assertEqual(job["catalog_review"]["prices_saved"], 0)
        self.assertEqual(self.manager.state()["entries"][2]["catalog_review"]["priced_count"], 1)
        self.assertEqual(self.manager.store.meta["catalog_prices"][self.key][iid], prior)
        new = copy.deepcopy(hidden)
        new["rooms"][0]["item_key"] = iid[:-1] + "9"
        self.run_job([new])
        self.assertNotIn(iid,self.manager.store.meta["catalog_prices"][self.key])
        self.assertNotIn(new["rooms"][0]["item_key"],self.manager.store.meta["catalog_prices"][self.key])

    def test_restore_rechecks_approved_identity_and_prior_rename_keeps_manual_unit_rate(self):
        src = self.catalog(["B-1","B-2","B-3"])
        third = src["rooms"][2]
        self.manager.store.meta["auto_inactive_rooms"] = {self.key:[
            {"title":"B-3","itemKey":third["item_key"],"index":2,"reason":"stable_listing_absence"}]}
        self.manager.store.meta["room_rules"] = {self.entries[2].company_id:{
            third["item_key"]:{"title":"B-3","mode":"include"}}}
        self.manager.store.meta["unit_prices"] = {self.key:{"B-1":60000}}
        params = {"ai_review":True,"source_job_id":"checked-catalog"}
        job = self.run_job([src,src],**params)
        self.assertEqual(job["ai_review"]["rows"][0]["restored"][0]["item_key"],third["item_key"])
        self.assertFalse(self.manager.store.meta["auto_inactive_rooms"][self.key])
        renamed = copy.deepcopy(src)
        renamed["rooms"][0]["title"] = "숲 1호"
        job = self.run_job([renamed,renamed],**params)
        self.assertEqual(job["ai_review"]["rows"][0]["renamed"][0]["before"],"B-1")
        self.assertEqual(self.manager.store.meta["unit_prices"][self.key],{"숲 1호":60000})
        self.assertEqual(self.manager.data["results"],{})

    def test_split_source_once_omits_peer_inventory_and_never_writes_manual_labels(self):
        keys = [entry_key(e) for e in self.entries[:2]]
        source = self.catalog(["A-1","A-2","G-1","G-2"])
        job = self.run_job([source],keys=keys)
        rows = self.manager.state()["entries"]
        self.assertEqual(job["normal"],2)
        self.assertEqual([r["title"] for r in rows[1]["catalog_review"]["rooms"]],["G-1","G-2"])
        self.assertEqual(len(self.calls),1)
        self.manager.store.meta["manual_rooms"] = {self.key:{"rooms":["B-1","B-2"]}}
        src = self.catalog(["B-1","B-2","B-3"])
        job = self.run_job([src,src],ai_review=True,source_job_id="old")
        self.assertEqual(job["issues"],1)
        self.assertEqual(self.manager.store.entries()[0][2].rooms,["B-1","B-2"])

    def test_partial_type_catalog_prices_only_previously_bound_ids(self):
        source = self.catalog(["B-1","B-2"])
        mixed = self.catalog(["B-1","B-2","B-3"])
        mixed.update(inventory_complete=False, unresolved_count=2, reason="랜덤 배정 상품 2개")
        job = self.run_job([mixed,mixed], ai_review=True, source_job_id="examined")
        self.assertEqual((job["issues"], job["catalog_review"]["prices_saved"]), (1,0))
        self.run_job([source])
        first, second = [p["item_key"] for p in source["rooms"]]
        prior = self.manager.store.meta["catalog_prices"][self.key][second].copy()
        mixed["rooms"].pop(1)
        mixed["rooms"][0]["max_price"] = 82000
        job = self.run_job([mixed,mixed], ai_review=True, source_job_id="examined")
        receipt = self.manager.state()["entries"][2]["catalog_review"]
        rates = self.manager.store.meta["catalog_prices"][self.key]
        self.assertEqual((receipt["source_count"], receipt["unresolved_count"], receipt["matched_count"], receipt["priced_count"]),
                         (4,2,1,1))
        self.assertFalse(receipt["inventory_verified"])
        self.assertEqual((job["issues"],rates[first]["amount"],rates[second]),(1,82000,prior))
        self.assertEqual(self.manager.store.entries()[0][2].rooms, ["B-1","B-2"])

    def test_time_budget_and_access_limit_save_distinct_partial_results(self):
        source = self.catalog(["A-1","A-2","G-1","G-2"])
        with patch("booking_catalog_review.monotonic",side_effect=[0,0,1111]):
            job = self.run_job([source],all=True)
        report = job["catalog_review"]
        self.assertEqual((job["state"], report["processed"],report["unprocessed"],report["defer_reason"]),
                         ("issues",2,1,"time_budget"))
        self.assertEqual(report["rows"][-1]["defer_reason"],"time_budget")
        self.assertEqual(len(self.manager.store.meta["catalog_prices"][entry_key(self.entries[0])]),2)
        job = self.run_job([RuntimeError("접근이 제한되었습니다.")],all=True)
        self.assertEqual((job["issues"],job["catalog_review"]["defer_reason"]),(1,"access_limited"))
        def stop():
            self.manager.stop.set()
            return source
        job = self.run_job([stop],all=True)
        self.assertEqual((job["state"],job["catalog_review"]["defer_reason"],job["completed"]),("stopped","stopped",0))

    def test_repeated_limited_runs_visit_unseen_companies_and_explicit_keys_keep_order(self):
        first = self.catalog(["A-1","A-2","G-1","G-2"])
        last = self.catalog(["B-1","B-2"])
        for batch in (first, last):
            with patch("booking_catalog_review.monotonic",side_effect=[0,0,1111]):
                self.run_job([batch],all=True)
        a, b = self.entries[0].company_id, self.entries[2].company_id
        self.assertEqual(self.calls,[a,b])
        self.assertEqual(len(self.manager.data["catalog_reviews"]),3)
        self.calls.clear()
        self.run_job([last,last,first,first],keys=[self.key,entry_key(self.entries[0])],ai_review=True,source_job_id="examined")
        self.assertEqual(self.calls,[b,b,a,a])

    def test_edit_moves_receipt_for_same_rooms_and_rejects_cross_company_prices(self):
        source = self.catalog(["B-1","B-2"])
        self.run_job([source])
        old_receipt = copy.deepcopy(self.manager.data["catalog_reviews"][self.key])
        old_prices = copy.deepcopy(self.manager.store.meta["catalog_prices"][self.key])
        values = {**asdict(self.entries[2]), "sheet_title":"새 분류명"}
        def save(edit):
            return self.manager.apply({"revision":self.manager.store.entries()[1], "edits":[edit]})["keys"][0]
        new = save({**values, "key":self.key})
        self.assertNotIn(self.key,self.manager.data["catalog_reviews"])
        self.assertNotIn(self.key,self.manager.store.meta["catalog_prices"])
        self.assertEqual(self.manager.data["catalog_reviews"][new], old_receipt)
        self.assertEqual(self.manager.store.meta["catalog_prices"][new], old_prices)
        with self.assertRaisesRegex(ValueError,"업체번호는 변경"):
            save({**values, "key":new, "company_id":"234567890"})
        unrelated = {**values, "sheet_title":"별도 업체", "company_id":"234567890"}
        orphan_key = entry_key(core.DbEntry(**unrelated))
        self.manager.data["catalog_reviews"][orphan_key] = old_receipt.copy()
        self.manager.store.meta["catalog_prices"][orphan_key] = old_prices.copy()
        new_company = save(unrelated)
        self.assertNotIn(new_company,self.manager.data["catalog_reviews"])
        self.assertNotIn(new_company,self.manager.store.meta["catalog_prices"])
        save({"key":new,"rooms_only":True,"rooms":["B-1","B-9"]})
        self.assertNotIn(new,self.manager.data["catalog_reviews"])
        self.assertEqual(self.manager.store.meta["catalog_prices"][new],old_prices)

    def test_catalog_rejects_checkin_and_today_collection_uses_korean_admission_date(self):
        with self.assertRaisesRegex(ValueError,"체크인"):
            self.manager.start("catalog",{"date":"2026-12-05","all":True,"revision":self.rev})
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                stamp = datetime(2026,12,6,17,45,tzinfo=timezone.utc)
                return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)
        payload = {"all":True,"revision":self.rev,"date":"2026-12-05","today_only":True}
        with patch("booking_manager.datetime",Clock), patch.object(self.manager,"_execute"):
            submitted = self.manager.start("collect",payload)
            self.manager.worker.join()
            self.assertEqual(submitted["date"],"2026-12-07")
            queued = self.manager.start("collect",payload,published_state={"revision":self.rev,"entries":[]})
            self.manager.worker.join()
            self.assertEqual(queued["date"],"2026-12-05")
