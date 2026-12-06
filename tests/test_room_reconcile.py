import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import test_manager as fixtures
from test_room_classifier import card
import booking_manager as manager
import naver_room_booking_upgraded as core
from booking_store import entry_key
from room_classifier import classify
from room_reconcile import exact_bindings, plan_changes


def snapshot(*items, stable=True):
    return {"roomCards": list(items), "listingStable": stable, "strictRoomCards": True}


class Changes(unittest.TestCase):
    def test_unconfirmed_stay_blocks_automatic_inventory_shrink(self):
        names = ["A-1", "A-2", "A-3", "A-4"]
        unknown = {**card("A-3", "3"), "availabilityState": "unknown",
                   "stayEvidence": [{"nights": 2, "state": "unknown"}]}
        plan = plan_changes(names, snapshot(card("A-1", "1"), card("A-2", "2"), unknown),
                            {}, {}, automatic=True)
        self.assertEqual(plan["rooms"], names)
        self.assertEqual(plan["inactive_new"], [])

    def test_promotion_on_a_real_room_is_not_coupon(self):
        for name in ["여름특가 A-1", "[쿠폰 할인] 글램핑 1", "이벤트 카라반 2호", "당일특가 A-1"]:
            self.assertEqual(classify(card(name))[0], "room")
        self.assertEqual(classify(card("글램핑 할인 이벤트"))[0], "review")
        for name in ["할인쿠폰 받기", "이벤트", "더보기", "상세보기"]:
            self.assertEqual(classify(card(name))[0], "excluded")

    def test_day_use_with_coupon_words_is_excluded_before_promotion_review(self):
        for name in ["평일 당일치기 글램핑(숙박 불가 상품/쿠폰 사용 불가)",
                     "휴일 당일치기 글램핑(숙박 불가 상품/쿠폰 사용 불가)"]:
            self.assertEqual(classify(card(name))[0], "excluded")

    def test_standalone_shower_is_not_campsite_with_shower(self):
        self.assertEqual(classify(card("단독사용 개별샤워실"))[0], "excluded")
        self.assertEqual(classify(card("개별샤워실 20사이트(8미터10미터)"))[0], "room")

    def test_stable_id_rename_is_not_new_inventory(self):
        old = card("A-1")
        bindings = exact_bindings(["A-1"], [old], {})
        p = plan_changes(["A-1"], snapshot(card("숲속-1")), {}, bindings)
        self.assertEqual(p["rooms"], ["숲속-1"])
        self.assertEqual(len(p["renamed"]), 1)
        self.assertEqual(p["added"], [])

    def test_manual_name_uses_identity_without_overwrite(self):
        p = plan_changes(["A-1"], snapshot(card("숲속-1")), {}, {"a-1": "product:one"}, manual=True)
        self.assertEqual(p["rooms"], ["A-1"])
        self.assertFalse(p["changed"])
        e = core.DbEntry(2, "123456789", "", "Test", "", ["A-1"])
        s = snapshot(card("숲속-1", labels=["예약마감"]))
        s["roomAliases"] = {"a-1": "product:one"}
        r = core.analyze_entry_snapshot(e, s, core.normalize_words(core.DEFAULT_STATUS_WORDS), "matched", "")
        self.assertEqual((r.matched_count, r.reserved_count), (1, 1))

    def test_absence_never_deletes_room_or_marks_sold_out(self):
        p = plan_changes(["A-1", "A-2"], snapshot(card("A-1")), {}, {})
        self.assertEqual(p["rooms"], ["A-1", "A-2"])
        self.assertEqual(p["missing"], ["A-2"])
        p = plan_changes(["A-1"], snapshot(stable=False), {}, {})
        self.assertIn("수집 화면 불완전", p["summary"])
        self.assertFalse(p["changed"])

    def test_numbered_same_family_addition_only(self):
        s = snapshot(card("A-1", "1"), card("A-2", "2"), card("A-3", "3"))
        for item in s["roomCards"]:
            item["priceAmount"] = 50000
        p = plan_changes(["A-1", "A-2"], s, {}, {})
        self.assertEqual(p["rooms"], ["A-1", "A-2", "A-3"])
        for options in [{"manual": True}, {"split": True}]:
            self.assertFalse(plan_changes(["A-1", "A-2"], s, {}, {}, **options)["changed"])
        s["listingStable"] = False
        self.assertFalse(plan_changes(["A-1", "A-2"], s, {}, {})["changed"])

    def test_unknown_or_different_price_not_auto_added(self):
        s = snapshot(card("A-1", "1"), card("A-2", "2"), card("A-3", "3"))
        self.assertFalse(plan_changes(["A-1", "A-2"], s, {}, {})["changed"])
        for index, item in enumerate(s["roomCards"]):
            item["priceAmount"] = 50000 if index < 2 else 250000
        self.assertFalse(plan_changes(["A-1", "A-2"], s, {}, {})["changed"])

    def test_mixed_types_and_packages_never_added(self):
        s = snapshot(card("A-1", "1"), card("A-2", "2"), card("글램핑 3", "3"))
        p = plan_changes(["A-1", "A-2"], s, {}, {})
        self.assertFalse(p["changed"])
        self.assertEqual(p["uncertain_new"], ["글램핑 3"])

    def test_duplicate_identity_or_title_never_auto_rename(self):
        for items in [[card("새이름", "1"), card("다른이름", "1")],
                      [card("새이름", "1"), card("새이름", "2")]]:
            p = plan_changes(["A-1"], snapshot(*items), {}, {"a-1": "product:1"})
            self.assertFalse(p["changed"])

    def test_noise_cleanup_respects_manual_and_inclusion(self):
        s = snapshot(card("A-1", "1"), card("쿠폰받기", "2"))
        self.assertEqual(plan_changes(["A-1", "쿠폰받기"], s, {}, {})["rooms"], ["A-1"])
        self.assertFalse(plan_changes(["A-1", "쿠폰받기"], s, {}, {}, manual=True)["changed"])
        self.assertFalse(plan_changes(["A-1", "쿠폰받기"], s, {"product:2": {"mode": "include"}}, {})["changed"])
        self.assertFalse(plan_changes(["쿠폰받기"], snapshot(card("쿠폰받기")), {}, {})["changed"])

    def test_eight_rooms_four_closed_and_three_notices(self):
        items = [card(f"A-{i}", str(i), ["예약마감"] if i <= 4 else []) for i in range(1, 9)]
        items += [card(n, n, ["예약마감"]) for n in ["공지사항", "쿠폰받기", "더보기"]]
        e = core.DbEntry(2, "123456789", "", "Test", "", [f"A-{i}" for i in range(1, 9)])
        result = core.analyze_entry_snapshot(e, snapshot(*items), core.normalize_words(core.DEFAULT_STATUS_WORDS), "matched", "")
        self.assertEqual((result.matched_count, result.reserved_count, result.saved_total), (8, 4, 8))

    def test_user_exclusion_does_not_claim_a_real_room_is_a_notice(self):
        p = plan_changes(["A-1"], snapshot(card("A-1", "1"), card("글램핑 1", "2")), {"product:2": {"mode": "exclude"}}, {})
        self.assertNotIn("공지·혜택·비숙박", p["summary"])
        self.assertEqual(p["selected_exclusions"], 1)

    def test_numbered_facility_rename_without_old_product_id(self):
        old = "개별샤워실 20사이트(8미터10미터)"
        new = "공용샤워실 20사이트(8미터10미터)"
        p = plan_changes([old], snapshot(card(new, "20")), {}, {}, automatic=True)
        self.assertEqual(p["rooms"], [new])
        self.assertEqual(p["bindings"][new.replace(" ", "").casefold()], "product:20")
        self.assertEqual(p["uncertain_new"], [])
        p = plan_changes([old], snapshot(card(new, "20")), {}, {}, automatic=True, manual=True)
        self.assertEqual(p["rooms"], [old])
        self.assertTrue(p["identity_changed"])

    def test_different_unit_or_tariff_never_inferred_as_rename(self):
        for old, new in [
            ("개별샤워실 20사이트(8미터10미터)", "공용샤워실 21사이트(8미터10미터)"),
            ("S-5 개별화장실+개별개수대 파쇄석만 이용(노키즈존)", "S-5 독채 + 대형 파쇄석"),
        ]:
            p = plan_changes([old], snapshot(card(new)), {}, {}, automatic=True)
            self.assertEqual(p["renamed"], [])

    def test_ambiguous_same_number_names_not_merged(self):
        old = "개별샤워실 20사이트(8미터10미터)"
        names = ["공용샤워실 20사이트(8미터10미터)", "실내샤워실 20사이트(8미터10미터)"]
        p = plan_changes([old], snapshot(*(card(n, str(i)) for i, n in enumerate(names))), {}, {}, automatic=True)
        self.assertEqual(p["rooms"], [old])

    def test_small_absence_is_reversible_not_sold_out(self):
        rooms = [f"A-{i}" for i in range(1, 6)]
        s = snapshot(*(card(n, str(i)) for i, n in enumerate(rooms[:-1])))
        p = plan_changes(rooms, s, {}, {}, automatic=True)
        self.assertEqual(p["rooms"], rooms[:-1])
        self.assertEqual(p["missing"], [])
        self.assertEqual(p["inactive"][0]["title"], "A-5")
        self.assertIn("DB 제외 후보", p["summary"])
        s["roomCards"].append(card("A-5", "5"))
        restored = plan_changes(p["rooms"], s, {}, {}, automatic=True, inactive=p["inactive"])
        self.assertEqual(restored["rooms"], rooms)
        self.assertEqual(restored["inactive"], [])
        self.assertEqual(restored["restored"], ["A-5"])

    def test_broken_incomplete_or_large_shrink_cannot_be_normalized(self):
        rooms = [f"A-{i}" for i in range(1, 6)]
        for s in [snapshot(), snapshot(card("A-1", "1")),
                  snapshot(*(card(n, str(i)) for i, n in enumerate(rooms[:-1])), stable=False)]:
            p = plan_changes(rooms, s, {}, {}, automatic=True)
            self.assertEqual(p["inactive_new"], [])
            self.assertEqual(p["rooms"], rooms)
        old = [{"title": "A-5", "index": 4}]
        p = plan_changes(rooms[:-1], snapshot(*(card(n, str(i)) for i, n in enumerate(rooms[:3]))),
                         {}, {}, automatic=True, inactive=old)
        self.assertEqual(p["inactive_new"], [])

    def test_ambiguous_new_item_prevents_automatic_shrink(self):
        rooms = ["A-1", "A-2", "A-3", "A-4"]
        p = plan_changes(rooms, snapshot(card("A-1", "1"), card("A-2", "2"),
                                        card("A-3", "3"), card("다른 객실", "other")), {}, {}, automatic=True)
        self.assertEqual(p["rooms"], rooms)

    def test_explicit_exclusion_and_sibling_ownership_prevent_restore(self):
        old = [{"title": "A-5", "itemKey": "product:5", "index": 0}]
        s = snapshot(card("A-1", "1"), card("A-5", "5"))
        for options, rules in [({}, {"product:5": {"mode": "exclude"}}), ({"other_item_keys": {"product:5"}}, {})]:
            p = plan_changes(["A-1"], s, rules, {}, inactive=old, automatic=True, **options)
            self.assertEqual(p["restored"], [])


class Integration(unittest.TestCase):
    setUp = fixtures.Tests.setUp
    tearDown = fixtures.Tests.tearDown

    def run_job(self, kind, m, entry, first, refreshed=None):
        def dated_booking_snapshot(source):
            current = copy.deepcopy(source)
            current["occupancy_evidence"] = "verified" if current["listingStable"] else "unknown"
            for item in current["roomCards"]:
                # These integration fixtures exercise inventory changes with a
                # confirmed selected-date amount on every real product.
                amount = item.setdefault("priceAmount", 50000)
                item["text"] += f"\n{amount:,}원"
                closed = bool(item.get("statusLabels"))
                item["availabilityEvidence"] = not closed
                item["availabilityState"] = "closed" if closed else "available"
            return current
        class Collector(fixtures.FakeCollector):
            calls = 0
            def get_snapshot(self, company):
                return "https://m.place.naver.com", dated_booking_snapshot(first)
            def refresh_snapshot(self, company):
                Collector.calls += 1
                return "https://m.place.naver.com", dated_booking_snapshot(refreshed if refreshed is not None else first)
        with patch.object(core, "BrowserCollector", Collector):
            m.start(kind, {"keys": [entry_key(entry)], "revision": m.store.entries()[1], "date": "2026-10-20"})
            m.worker.join(15)
        self.assertFalse(m.busy())
        self.assertNotEqual(m.job["state"], "failed", m.job)
        return Collector.calls

    def scan(self, m, entry, first, refreshed=None):
        return self.run_job("scan", m, entry, first, refreshed)

    def collect(self, m, entry, first):
        source_keys = ("catalogs", "room_bindings", "catalog_unit_bindings", "catalog_reviews", "catalog_evidence")
        policy_keys = ("catalog_prices", "manual_rooms", "room_rules", "unit_prices", "auto_inactive_rooms")
        previous_sources = {key: copy.deepcopy(m.data.get(key)) for key in source_keys}
        previous_policy = {key: copy.deepcopy(m.store.meta.get(key)) for key in policy_keys}
        before = m.store.db.read_bytes()
        calls = self.run_job("collect", m, entry, first)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual({k: m.data.get(k) for k in previous_sources}, previous_sources)
        self.assertEqual({k: m.store.meta.get(k) for k in previous_policy}, previous_policy)
        return calls

    def approve(self, m, entry, rooms):
        saved = m.apply({"revision": m.store.entries()[1], "review_edit": True, "collect_after": False,
                         "edits": [{"key": entry_key(entry), "rooms_only": True,
                                    "rooms": rooms, "room_authority": "manual"}]})
        self.assertIn(entry_key(entry), saved["review_recollection_pending"])
        self.assertFalse(m.busy())
        return next(e for e in m.store.entries()[0] if entry_key(e) == entry_key(entry))

    def test_rename_waits_for_owner_save_then_recounts_with_backup_and_history(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        def rooms(first_name, labels=()):
            cards = []
            for number, name, statuses in [(1, first_name, labels), (2, "A-2", ())]:
                path = f"/booking/3/bizes/123/items/{number}"
                cards.append({**card(name, path, statuses), "itemUrl": "https://m.booking.naver.com" + path
                              + "?startDate=2026-10-20&endDate=2026-10-21"})
            return snapshot(*cards)

        m.data["catalogs"][e.company_id] = {"snapshot": rooms("A-1")}
        before = m.store.db.read_bytes()
        s = rooms("숲속-1", ["매진"])
        self.assertEqual(self.scan(m, e, s), 1)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(m.job["normal"], 0)
        self.assertNotIn(entry_key(e), m.data["results"])
        self.assertEqual(m.data["proposals"][entry_key(e)]["proposed"], ["숲속-1", "A-2"])
        self.assertFalse(list(m.store.home.glob("수정전_*/" + core.DB_FILENAME)))
        updated = self.approve(m, e, ["숲속-1", "A-2"])
        self.assertEqual(updated.rooms, ["숲속-1", "A-2"])
        self.assertEqual(updated.price, e.price)
        self.assertEqual(updated.sheet_title, e.sheet_title)
        self.collect(m, updated, s)
        self.assertEqual(m.job["normal"], 1)
        self.assertEqual(m.data["results"][entry_key(e)]["reserved"], 1)
        backups = list(m.store.home.glob("수정전_*/" + core.DB_FILENAME))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)
        self.assertEqual(len(m.store.history(entry_key(e))), 2)
        reopened = manager.Manager(self.folder)
        self.assertEqual(reopened.data["room_bindings"][entry_key(e)]["숲속-1"], "product:/booking/3/bizes/123/items/1")
        self.assertFalse(reopened.state()["entries"][0]["result"]["stale"])
        self.collect(reopened, updated, rooms("새 숲속 이름", ["매진"]))
        self.assertEqual(reopened.job["normal"], 1)
        self.assertEqual(reopened.data["results"][entry_key(e)]["reserved"], 1)
        self.assertEqual(reopened.store.entries()[0][0].rooms, ["숲속-1", "A-2"])

    def test_changed_second_read_preserves_original_db(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        m.data["catalogs"][e.company_id] = {"snapshot": snapshot(card("A-1", "1"), card("A-2", "2"))}
        before = m.store.db.read_bytes()
        self.assertEqual(self.scan(m, e, snapshot(card("NEW", "1"), card("A-2", "2")), snapshot(card("OTHER", "1"))), 1)
        self.assertEqual(before, m.store.db.read_bytes())
        self.assertEqual(m.job["auto_changes"]["entries"], 0)
        self.assertFalse(m.data["proposals"][entry_key(e)]["diagnosis"]["verified"])

    def test_only_problem_company_rechecked_once_no_deletion(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        before = m.store.db.read_bytes()
        self.assertEqual(self.scan(m, e, snapshot(card("A-1", "1"))), 1)
        self.assertEqual(self.collect(m, e, snapshot(card("A-1", "1"))), 0)
        self.assertEqual(m.job["completed"], 1)
        self.assertEqual(m.job["issues"], 1)
        self.assertEqual(m.store.db.read_bytes(), before)
        result = m.data["results"][entry_key(e)]
        self.assertEqual(result["missing_rooms"], ["A-2"])
        self.assertEqual(result["occupancy_evidence"], "unknown")
        self.assertFalse(result["counting_eligible"])

    def test_new_numbered_room_requires_owner_save_and_keeps_other_categories(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][2]
        s = snapshot(card("B-1", "1"), card("B-2", "2"), card("B-3", "3"))
        for item in s["roomCards"]:
            item["priceAmount"] = 50000
        before = m.store.db.read_bytes()
        self.assertEqual(self.scan(m, e, s), 1)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(m.data["proposals"][entry_key(e)]["proposed"], ["B-1", "B-2", "B-3"])
        self.assertEqual(m.job["normal"], 0)
        self.assertEqual(m.job["auto_changes"]["added"], 0)
        self.assertEqual(m.store.entries()[0][0].rooms, ["A-1", "A-2"])
        updated = self.approve(m, e, ["B-1", "B-2", "B-3"])
        self.collect(m, updated, s)
        self.assertEqual(m.store.entries()[0][2].rooms, ["B-1", "B-2", "B-3"])
        self.assertEqual(m.job["normal"], 1)

    def test_normal_entries_not_refetched(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        self.assertEqual(self.collect(m, e, snapshot(card("A-1", "1"), card("A-2", "2"))), 0)
        self.assertEqual(m.job["normal"], 1)

    def test_existing_sibling_rooms_are_not_reported_as_new(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        s = snapshot(card("A-1", "1"), card("A-2", "2"), card("G-1", "3"), card("G-2", "4"))
        self.scan(m, e, s)
        proposal = m.data["proposals"][entry_key(e)]
        self.assertEqual(proposal["diagnosis"]["uncertain_new"], [])
        self.assertEqual(proposal["diagnosis"]["summary"], "객실 구성 동일")
        self.collect(m, e, s)
        result = m.data["results"][entry_key(e)]
        self.assertEqual((result["matched"], result["db_count"]), (2, 2))
        self.assertEqual(m.job["normal"], 1)

    def test_manual_rename_is_collected_without_rewriting_user_names(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][0]
        m.store.meta["manual_rooms"] = {entry_key(e): {"rooms": list(e.rooms)}}
        m.store.meta["room_rules"] = {e.company_id: {"product:1": {"mode": "exclude"}}}
        m.data["catalogs"][e.company_id] = {"snapshot": snapshot(card("A-1", "1"), card("A-2", "2"))}
        before = m.store.db.read_bytes()
        self.scan(m, e, snapshot(card("A-1", "1"), card("A-2", "2")))
        self.assertEqual(m.data["room_bindings"][entry_key(e)]["a-1"], "product:1")
        self.collect(m, e, snapshot(card("숲속-1", "1", ["매진"]), card("A-2", "2")))
        self.assertEqual(before, m.store.db.read_bytes())
        self.assertEqual(m.job["normal"], 1)
        self.assertEqual(m.data["results"][entry_key(e)]["reserved"], 1)

    def test_aliases_cannot_double_count_across_categories(self):
        m = manager.Manager(self.folder)
        e, other = m.store.entries()[0][:2]
        m.data["room_bindings"][entry_key(other)] = {"g-1": "product:1"}
        self.collect(m, e, snapshot(card("A-1", "1"), card("A-2", "2"), card("G-2", "4")))
        self.assertEqual(m.job["normal"], 0)
        self.assertIn("분류 간 동일 상품 중복", m.data["results"][entry_key(e)]["status"])

    def test_non_room_removal_requires_owner_save_before_success(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][2]
        m.apply({"revision": m.store.entries()[1],
                 "edits": [{"key": entry_key(e), "rooms_only": True, "rooms": ["B-1", "쿠폰받기"]}]})
        e = m.store.entries()[0][2]
        current = snapshot(card("B-1", "1"), card("쿠폰받기", "2"))
        before = m.store.db.read_bytes()
        self.scan(m, e, current)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(m.data["proposals"][entry_key(e)]["proposed"], ["B-1"])
        self.collect(m, e, current)
        self.assertFalse(m.data["results"][entry_key(e)]["counting_eligible"])
        self.assertFalse(m.data["results"][entry_key(e)]["diagnosis"]["applied"])
        updated = self.approve(m, e, ["B-1"])
        self.collect(m, updated, current)
        self.assertEqual(m.store.entries()[0][2].rooms, ["B-1"])
        self.assertEqual(m.job["normal"], 1)

    def prepare_inventory(self, m, manual=False):
        e = m.store.entries()[0][0]
        rooms = [f"A-{i}" for i in range(1, 6)]
        m.apply({"revision": m.store.entries()[1], "edits": [{"key": entry_key(e),
            "rooms_only": True, "rooms": rooms, "room_authority": "manual" if manual else "auto"}]})
        return m.store.entries()[0][0]

    def test_missing_inventory_waits_for_owner_through_cloud_roundtrip(self):
        from cloud.snapshot import pack, unpack
        m = manager.Manager(self.folder)
        e = self.prepare_inventory(m, manual=True)
        before = m.store.db.read_bytes()
        s = snapshot(*(card(f"A-{i}", str(i), ["매진"] if i == 1 else []) for i in range(1, 5)))
        self.assertEqual(self.scan(m, e, s), 1)
        current = m.store.entries()[0][0]
        self.assertEqual(current.rooms, e.rooms)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertTrue(m.manual_rooms(current))
        self.assertEqual(current.price, e.price)
        self.assertEqual(m.job["normal"], 0)
        self.assertEqual(m.job["auto_changes"]["inactive"], 0)
        proposal = m.data["proposals"][entry_key(e)]
        self.assertEqual(proposal["diagnosis"]["rooms"], e.rooms[:-1])
        self.assertEqual(proposal["proposed"], e.rooms)
        self.collect(m, e, s)
        self.assertFalse(m.data["results"][entry_key(e)]["counting_eligible"])
        with tempfile.TemporaryDirectory() as folder:
            unpack(pack(m), folder)
            reopened = manager.Manager(folder)
            self.assertEqual(reopened.store.entries()[0][0].rooms, e.rooms)
            self.assertFalse(reopened.store.meta.get("auto_inactive_rooms", {}).get(entry_key(e)))
            approved = self.approve(reopened, e, e.rooms[:-1])
            self.collect(reopened, approved, s)
            self.assertEqual(reopened.store.entries()[0][0].rooms, e.rooms[:-1])
            self.assertEqual(reopened.job["normal"], 1)
            self.assertFalse(reopened.store.meta.get("review_recollection_pending", {}).get(entry_key(e)))
            self.assertEqual(len(reopened.store.history(entry_key(e))), 2)

    def test_preexisting_inactive_return_requires_owner_acceptance(self):
        m = manager.Manager(self.folder)
        e = self.prepare_inventory(m, manual=True)
        current = self.approve(m, e, e.rooms[:-1])
        archived = [{"title": "A-5", "itemKey": "product:5", "index": 4}]
        m.store.meta["auto_inactive_rooms"] = {entry_key(e): copy.deepcopy(archived)}
        before = m.store.db.read_bytes()
        s = snapshot(*(card(name, str(i)) for i, name in enumerate(e.rooms, 1)))
        self.scan(m, current, s)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(m.store.meta["auto_inactive_rooms"][entry_key(e)], archived)
        self.assertEqual(m.data["proposals"][entry_key(e)]["diagnosis"]["rooms"], e.rooms)
        self.assertEqual(m.job["auto_changes"]["restored"], 0)
        self.collect(m, current, s)
        result = m.data["results"][entry_key(e)]
        self.assertEqual((result["matched"], result["total"]), (4, 4))
        self.assertEqual(m.store.meta["auto_inactive_rooms"][entry_key(e)], archived)
        approved = self.approve(m, current, e.rooms)
        self.collect(m, approved, s)
        self.assertEqual(m.job["normal"], 1)
        self.assertFalse(m.store.meta.get("auto_inactive_rooms", {}).get(entry_key(e)))

    def test_inventory_change_requires_both_complete_equal_reads(self):
        for different in (False, True):
            m = manager.Manager(self.folder)
            e = self.prepare_inventory(m)
            before = m.store.db.read_bytes()
            first = snapshot(*(card(f"A-{i}", str(i)) for i in range(1, 5)), stable=different)
            second = snapshot(*(card(f"A-{i}", str(i)) for i in range(1, 6 if different else 5)))
            self.scan(m, e, first, second)
            self.assertEqual(m.store.db.read_bytes(), before)
            self.assertEqual(m.store.meta.get("auto_inactive_rooms", {}).get(entry_key(e), []), [])

    def test_manual_facility_rename_requires_confirmation_and_keeps_user_title(self):
        m = manager.Manager(self.folder)
        e = m.store.entries()[0][2]
        old = "개별샤워실 20사이트(8미터10미터)"
        new = "공용샤워실 20사이트(8미터10미터)"
        m.apply({"revision": m.store.entries()[1], "edits": [{"key": entry_key(e),
            "rooms_only": True, "rooms": [old], "room_authority": "manual"}]})
        e = m.store.entries()[0][2]
        before = m.store.db.read_bytes()
        self.assertEqual(self.scan(m, e, snapshot(card(new, "20"))), 1)
        self.assertEqual(self.collect(m, e, snapshot(card(new, "20"))), 0)
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(m.job["normal"], 1)
        self.assertEqual(m.data["results"][entry_key(e)]["matched"], 1)

    def test_user_new_room_list_cancels_automatic_restoration(self):
        m = manager.Manager(self.folder)
        e = self.prepare_inventory(m)
        self.collect(m, e, snapshot(*(card(f"A-{i}", str(i)) for i in range(1, 5))))
        current = m.store.entries()[0][0]
        m.store.meta["auto_inactive_rooms"] = {entry_key(e): [{"title": "A-6", "itemKey": "product:6", "index": 5}]}
        m.apply({"revision": m.store.entries()[1], "edits": [{"key": entry_key(e),
            "rooms_only": True, "rooms": current.rooms, "room_authority": "manual"}]})
        self.assertNotIn(entry_key(e), m.store.meta["auto_inactive_rooms"])

    def test_collection_never_attempts_db_replace_even_when_files_are_locked(self):
        import booking_store
        m = manager.Manager(self.folder)
        e = self.prepare_inventory(m)
        before = m.store.db.read_bytes()
        replace = booking_store.os.replace
        database_writes = []
        def fail_db(source, destination):
            if Path(destination) == m.store.db:
                database_writes.append(destination)
                raise PermissionError("locked DB")
            return replace(source, destination)
        with patch.object(booking_store.os, "replace", side_effect=fail_db):
            self.collect(m, e, snapshot(*(card(f"A-{i}", str(i)) for i in range(1, 5))))
        self.assertEqual(m.store.db.read_bytes(), before)
        self.assertEqual(database_writes, [])
        self.assertEqual(m.store.meta.get("auto_inactive_rooms", {}).get(entry_key(e), []), [])
        self.assertEqual(m.job["normal"], 0)
        self.assertNotIn("auto_changes", m.job)


if __name__ == "__main__":
    unittest.main()
