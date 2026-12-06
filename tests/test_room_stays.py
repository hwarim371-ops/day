import copy
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import Workbook

from test_manager import fixture, FakeCollector
from test_cloud import FakeBridge
from booking_manager import Manager
from cloud.runner import execute
import naver_room_booking_upgraded as core
from room_stays import apply_detail_availability, combine_stays, required_stays, unit_title, verified_dates
from room_classifier import filtered_snapshot


DAY = date(2026, 11, 17)
WORDS = core.normalize_words(core.DEFAULT_STATUS_WORDS)


def product(unit=1, nights=1, state="closed", suffix=" 자갈/9mX6m", identity=None):
    title = (f"({nights}박)" if nights > 1 else "") + f"*사이트-{unit}*" + suffix
    return {"schemaVersion": 3, "itemKey": "product:" + (identity or f"/{unit}/{nights}"),
            "title": title, "titleKey": core.normalize_name(title), "unitEvidence": True,
            "overnightEvidence": True, "statusLabels": ["예약마감"] if state == "closed" else [],
            "reserved": state == "closed", "availabilityEvidence": state == "available",
            "text": f"{title}\n캠핑사이트, 기준 2인\n최소 {nights}박\n" +
                    ("80,000원" if state == "available" else "예약마감"), "priceAmount": 80000}


def view(cards, nights=1, day=DAY, **extra):
    end = day + timedelta(days=nights)
    return {"roomCards": copy.deepcopy(cards), "strictRoomCards": True, "listingStable": True,
            "url": core.build_naver_room_url("1038800159", day, nights),
            "selectedStayText": f"{day.month}월 {day.day}일 부터 {end.month}월 {end.day}일 까지\n{nights}박",
            **extra}


def combined(one="closed", two="closed", **extra):
    base = view([product(), product(nights=2)])
    base["roomCards"][0] = product(state=one)
    second = view([product(), product(nights=2, state=two)], 2)
    return combine_stays(base, {1: base, 2: second}, DAY, WORDS, **extra)


class StayUnits(unittest.TestCase):
    def test_dated_detail_requires_sale_proof_per_unit(self):
        base = view([product(), product(unit=2)])
        snap = combine_stays(base, {1: base}, DAY, WORDS)
        snap["occupancy_evidence"] = "verified"
        entry = core.DbEntry(2, "123", "camp", "camp", "", [c["title"] for c in snap["roomCards"]])
        source = copy.deepcopy(snap["roomCards"])
        for labels, verified, confirmed in ((["예약마감"], False, 1), (["매진 임박"], False, 1),
                                             (["예약 완료"], True, 2)):
            snap["roomCards"] = [apply_detail_availability(source[0], ["매진"]),
                                 apply_detail_availability(source[1], labels)]
            result = core.analyze_entry_snapshot(entry, snap, WORDS, "matched", "")
            self.assertEqual(result.occupancy_evidence == "verified", verified)
            if not verified:
                self.assertEqual(result.raw_observation["confirmed_sold"], confirmed)
        self.assertFalse(source[0]["saleConfirmed"])

    def test_detail_restriction_or_conflict_preserves_identity_but_blocks_counts(self):
        base = view([product()])
        snap = combine_stays(base, {1: base}, DAY, WORDS)
        original = snap["roomCards"][0]
        entry = core.DbEntry(2, "123", "camp", "camp", "", [original["title"]])
        for labels, cause in ((["예약 접수 종료"], "제한"), (["휴장"], "제한"), (["예약 가능"], "충돌"),
                              (["매진", "휴장"], "충돌")):
            card = apply_detail_availability(original, labels)
            modified = {**snap, "roomCards": [card], "occupancy_evidence": "verified"}
            result = core.analyze_entry_snapshot(entry, modified, WORDS, "matched", "")
            self.assertIn(cause, result.status)
            self.assertEqual((result.occupancy_evidence, result.matched_count, result.missing_count,
                              result.reserved_rooms), ("unknown", 1, 0, []))
            self.assertFalse(card["saleConfirmed"])
        for extra in ({"stayEvidence": [{"nights": 2}]}, {"occupancyScope": "room_type"},
                      {"title": "A 사이트 (A1-A6)"}):
            compound = {**original, **extra}
            self.assertIs(apply_detail_availability(compound, ["매진"]), compound)

    def test_longer_stay_sold_out_does_not_prove_first_night_sold(self):
        one, two = product(), {**product(nights=2), "statusLabels": ["매진"]}
        base = view([one, two])
        card = combine_stays(base, {1: base, 2: view([one, two], 2)}, DAY, WORDS)["roomCards"][0]
        self.assertEqual(card["availabilityState"], "closed")
        self.assertTrue(card["stayEvidence"][1]["saleConfirmed"])
        self.assertFalse(card["saleConfirmed"])

    def test_review_checks_more_withdrawn_alternatives_but_requires_dates(self):
        ordinary = [product(unit=i) for i in range(1, 8)]
        known = ordinary + [product(unit=i, nights=2) for i in range(1, 8)]
        collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        company = "1038800159"
        collector.configure_stays({company: {"snapshot": {"roomCards": known}}}, {})
        with patch.object(collector, "_read_snapshot", side_effect=[view(ordinary), view(ordinary, 2),
                                                                    view(ordinary), view(ordinary, 2),
                                                                    view(ordinary, day=DAY + timedelta(days=1)),
                                                                    view(ordinary, 2)]) as read, \
                patch.object(collector, "_confirm_unlisted", return_value={"redirectUrl": "storefront"}) as proof:
            _, first = collector.get_snapshot(company)
            self.assertEqual(proof.call_count, 4)
            self.assertTrue(any(c["availabilityState"] == "unknown" for c in first["roomCards"]))
            _, after = collector.recheck_snapshot(company)
            self.assertEqual(proof.call_count, 11)
            self.assertTrue(all(c["availabilityState"] == "closed" for c in after["roomCards"]))
            with self.assertRaisesRegex(RuntimeError, "날짜"):
                collector.recheck_snapshot(company)
            self.assertEqual(read.call_count, 5)  # Do not query another duration after a rolled base date.
            self.assertFalse(collector._reviewing)

    def test_alternative_availability_is_one_physical_unit(self):
        for one, two, expected in [("closed", "closed", "closed"),
                                   ("closed", "available", "available"),
                                   ("available", "closed", "available"),
                                   ("available", "available", "available")]:
            with self.subTest(one=one, two=two):
                snapshot = combined(one, two)
                self.assertEqual(len(snapshot["roomCards"]), 1)
                card = snapshot["roomCards"][0]
                self.assertEqual(card["availabilityState"], expected)
                self.assertEqual(len(card["stayMembers"]), 2)
                entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [product()["title"]])
                result = core.analyze_entry_snapshot(entry, snapshot, WORDS, "matched", snapshot["url"])
                self.assertEqual((result.saved_total, result.reserved_count), (1, int(expected == "closed")))
                self.assertEqual(result.status, "정상")

    def test_second_tariff_on_one_night_page_is_not_used(self):
        base = view([product(), product(nights=2, state="available")])
        correct = view([product(), product(nights=2)], 2)
        result = combine_stays(base, {1: base, 2: correct}, DAY, WORDS)
        self.assertEqual(result["roomCards"][0]["availabilityState"], "closed")

    def test_missing_or_unverified_second_view_never_claims_closed(self):
        base = view([product(), product(nights=2)])
        failures = [view([], 2), view([product(nights=2)], 2, listingStable=False),
                    view([product(nights=2)], 2, selectedStayText=""),
                    view([product(nights=2)], 2, day=DAY + timedelta(days=1))]
        for second in failures:
            result = combine_stays(base, {1: base, 2: second}, DAY, WORDS)
            self.assertEqual(result["roomCards"][0]["availabilityState"], "unknown")
            entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [product()["title"]])
            counted = core.analyze_entry_snapshot(entry, result, WORDS, "matched", base["url"])
            self.assertEqual((counted.reserved_count, counted.matched_count), (0, 0))
            self.assertIn("숙박기간별 예약상태 미확인", counted.status)

    def test_valid_open_tariff_wins_even_if_other_view_fails(self):
        base = view([product(state="available"), product(nights=2)])
        result = combine_stays(base, {1: base}, DAY, WORDS)
        self.assertEqual(result["roomCards"][0]["availabilityState"], "available")

    def test_single_two_night_only_unit_can_match_canonical_db_title(self):
        base = view([product(unit=6, nights=2)])
        second = view([product(unit=6, nights=2)], 2)
        result = combine_stays(base, {1: base, 2: second}, DAY, WORDS)
        card, _ = core.choose_best_room_card(core.normalize_name(product(unit=6)["title"]),
                                             result["roomCards"], WORDS, [])
        self.assertIsNotNone(card)
        self.assertEqual(card["availabilityState"], "closed")

    def test_aliases_for_either_product_resolve_same_unit(self):
        cards = combined()["roomCards"]
        for key in ["product:/1/1", "product:/1/2"]:
            card, _ = core.choose_best_room_card("custom", cards, WORDS, ["custom"], {"custom": key})
            self.assertEqual(card, cards[0])

    def test_numbers_types_and_specs_are_not_fuzzy_merged(self):
        items = [product(), product(nights=2), product(unit=10, nights=2),
                 product(nights=2, suffix=" 데크/9mX6m", identity="deck"),
                 product(nights=2, suffix=" 자갈/8mX6m", identity="size")]
        base = view(items)
        result = combine_stays(base, {1: base, 2: view(items, 2)}, DAY, WORDS)
        self.assertEqual(len(result["roomCards"]), 4)
        self.assertEqual(unit_title("(2박) 감성 패키지"), "(2박) 감성 패키지")

    def test_ambiguous_duplicate_tariffs_need_review(self):
        items = [product(), product(identity="duplicate"), product(nights=2)]
        base = view(items)
        result = combine_stays(base, {1: base, 2: view(items, 2)}, DAY, WORDS)
        self.assertEqual(len(result["roomCards"]), 3)
        self.assertTrue(all(c["availabilityState"] == "unknown" for c in result["roomCards"]))

    def test_previously_seen_alternative_missing_now_remains_unknown(self):
        known = combined()["roomCards"]
        base = view([product()])
        result = combine_stays(base, {1: base, 2: view([product()], 2)}, DAY, WORDS, known=known)
        self.assertEqual(result["roomCards"][0]["availabilityState"], "unknown")
        self.assertEqual(len(result["roomCards"][0]["stayMembers"]), 2)

    def test_pre_upgrade_raw_catalog_preserves_missing_alternative(self):
        base = view([product()])
        result = combine_stays(base, {1: base, 2: view([product()], 2)}, DAY, WORDS,
                               known=[product(), product(nights=2)])
        self.assertEqual(result["roomCards"][0]["availabilityState"], "unknown")

    def test_confirmed_unlisted_tariff_is_not_a_booking_and_returns_if_seen(self):
        old = combined()["roomCards"]
        proof = Mock(return_value={"redirectUrl": "storefront"})
        for other in ("available", "closed"):
            items = [product(nights=2, state=other)]
            base = view(items)
            card = combine_stays(base, {1: base, 2: view(items, 2)}, DAY, WORDS,
                                 old, confirm_unlisted=proof)["roomCards"][0]
            self.assertEqual([e["state"] for e in card["stayEvidence"]], ["not_offered", other])
            self.assertEqual(card["availabilityState"], other)
            self.assertEqual(len(card["memberItemKeys"]), 2)
        items = [product(state="available"), product(nights=2)]
        base = view(items)
        proof.reset_mock()
        restored = combine_stays(base, {1: base, 2: view(items, 2)}, DAY, WORDS,
                                 [card], confirm_unlisted=proof)["roomCards"]
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["availabilityState"], "available")
        proof.assert_not_called()

    def test_incomplete_views_do_not_trigger_unlisting(self):
        proof = Mock(return_value={"redirectUrl": "storefront"})
        old = combined()["roomCards"]
        base = view([product(nights=2)], listingStable=False)
        result = combine_stays(base, {1: base, 2: view([product(nights=2)], 2)}, DAY, WORDS,
                               old, confirm_unlisted=proof)
        self.assertEqual(result["roomCards"][0]["availabilityState"], "unknown")
        proof.assert_not_called()

    def test_unlisting_requires_same_business_catalog_and_storefront(self):
        col = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        prefix = "product:/booking/3/bizes/123/items/"
        old, sibling = {"itemKey": prefix + "1"}, {"itemKey": prefix + "2"}
        col._page = Mock()
        col._page.url = "https://m.booking.naver.com/booking/3/bizes/123"
        snap = {"listingStable": True, "url": "catalog", "roomCards": [sibling]}
        with patch.object(col, "get_price_snapshot", return_value=("catalog", snap)):
            self.assertIsNone(col._confirm_unlisted("123", old, ["product:/booking/3/bizes/42/items/2"], 1))
            for cards, stable in [([sibling, old], True), ([], True), ([sibling], False)]:
                snap.update(roomCards=cards, listingStable=stable)
                self.assertIsNone(col._confirm_unlisted("123", old, [sibling["itemKey"]], 1))
            col._page.goto.assert_not_called()
            snap.update(roomCards=[sibling], listingStable=True)
            confirmation = col._confirm_unlisted("123", old, [sibling["itemKey"]], 1)
            self.assertIn("startDate=2026-11-17", confirmation["detailUrl"])
            self.assertIn("endDate=2026-11-18", confirmation["detailUrl"])
            col._page.url = "https://nid.naver.com/login"
            self.assertIsNone(col._confirm_unlisted("123", old, [sibling["itemKey"]], 1))

    def test_explicit_exclusion_is_not_restored_as_an_alternative(self):
        rules = {"product:/1/2": {"mode": "exclude"}}
        result = combined(rules=rules, known=combined()["roomCards"])
        filtered, groups = filtered_snapshot(result, rules)
        self.assertEqual(len(filtered["roomCards"]), 1)
        self.assertEqual(len(groups["excluded"]), 1)
        self.assertEqual(required_stays([product(nights=2)], rules), [])

    def test_user_confirmed_room_with_floorplan_note_gets_long_query(self):
        room = product(nights=2, suffix=" (배치도 확인)")
        self.assertEqual(required_stays([room]), [])
        self.assertEqual(required_stays([room], {room["itemKey"]: {"mode": "include"}}), [2])

    def test_single_night_new_unit_only_seen_on_long_view_is_unknown(self):
        base = view([product(nights=2)])
        second = view([product(nights=2), product(unit=9)], 2)
        result = combine_stays(base, {1: base, 2: second}, DAY, WORDS)
        ninth = next(c for c in result["roomCards"] if c["itemKey"] == "product:/9/1")
        self.assertEqual(ninth["availabilityState"], "unknown")

    def test_date_verification_includes_year_and_month_boundaries(self):
        for day in [date(2026, 11, 30), date(2026, 12, 31)]:
            snapshot = view([], 2, day)
            self.assertTrue(verified_dates(snapshot, day, 2))
            self.assertFalse(verified_dates(snapshot, day.replace(year=2025), 2))
        self.assertFalse(verified_dates(view([], 2), DAY, 1))

    def test_eight_regular_units_four_closed_is_unchanged(self):
        items = [product(unit=i, state="closed" if i < 5 else "available") for i in range(1, 9)]
        base = view(items)
        entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [p["title"] for p in items])
        result = core.analyze_entry_snapshot(entry, base, WORDS, "matched", base["url"])
        self.assertEqual((result.saved_total, result.reserved_count, result.status), (8, 4, "정상"))

    def collect_view(self, items, **overrides):
        collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        snapshot = view(items, **overrides)
        entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [card["title"] for card in items])
        with patch.object(collector, "_read_snapshot", return_value=snapshot):
            url, snapshot = collector.get_snapshot(entry.company_id)
        return core.analyze_entry_snapshot(entry, snapshot, WORDS, "matched", url)

    def test_rolled_incomplete_and_cutoff_single_night_views_do_not_count(self):
        strong = {**product(), "statusLabels": ["매진"]}
        for overrides, reason in [
            ({"day": DAY + timedelta(days=1)}, "조회 날짜 미확인"),
            ({"listingStable": False}, "예약 목록 미확인"),
            ({"availabilityNotice": "cutoff"}, "예약 접수기간 미확인"),
        ]:
            with self.subTest(reason=reason):
                result = self.collect_view([strong], **overrides)
                self.assertEqual((result.occupancy_evidence, result.reserved_count, result.saved_total), ("unknown", 0, 0))
                self.assertEqual(result.status, reason)
                self.assertIsNone(result.raw_observation)

    def test_place_intros_empty_listing_and_external_redirect_remain_unknown(self):
        intro_url = "https://m.place.naver.com/accommodation/1038800159/room/0?reviewItem=0"
        intro = {**product(), "title": "A 사이트 (A1-A6)", "overnightEvidence": False, "statusLabels": [],
                 "itemKey": "product:/accommodation/1038800159/room/0", "itemUrl": intro_url,
                 "availabilityEvidence": True}
        cases = [
            (view([intro], roomEvidenceFiltered=True), "네이버 소개·후기 화면 · 예약 상품 미확인", True),
            (view([], roomEvidenceFiltered=True), "네이버 판매 상품 목록 미확인", True),
            (view([product()], roomEvidenceFiltered=True, url="https://example.invalid/booking"),
             "네이버 예약 목록 대신 외부 페이지 연결 · 예약 재고 미확인", False),
        ]
        entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [intro["title"]])
        for snapshot, reason, visit_own_booking_tab in cases:
            with self.subTest(reason=reason):
                collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
                with patch.object(collector, "_read_snapshot", return_value=snapshot) as read:
                    url, checked = collector.get_snapshot(entry.company_id)
                expected = [core.build_naver_room_url(entry.company_id, DAY)]
                if visit_own_booking_tab:
                    expected.append("https://m.place.naver.com/accommodation/1038800159/booking"
                                    "?guest=2&businessCategory=camping&checkin=20261117&checkout=20261118")
                self.assertEqual([call.args[0] for call in read.call_args_list], expected)
                result = core.analyze_entry_snapshot(entry, checked, WORDS, "matched", url)
                self.assertEqual((result.occupancy_evidence, result.matched_count, result.status), ("unknown", 0, reason))
                self.assertEqual(result.missing_rooms, entry.rooms)

    def test_room_type_sale_cannot_assert_physical_occupancy(self):
        room_type = {**product(), "statusLabels": ["예약완료"], "occupancyScope": "room_type"}
        result = self.collect_view([room_type])
        self.assertEqual(result.status, "객실형 판매상태 확인 · 실물 객실 수 미확인")
        self.assertEqual((result.occupancy_scope, result.occupancy_evidence, result.matched_count,
                          result.reserved_count, result.saved_total), ("room_type", "unknown", 1, 0, 0))

    def test_generic_full_closure_is_a_raw_observation_but_confirmed_tuesday_sale_is_100(self):
        items = [product(unit=1), product(unit=2)]
        weak = self.collect_view(items)
        self.assertEqual(weak.occupancy_evidence, "unknown")
        self.assertEqual(weak.raw_observation, {"closed": 2, "total": 2, "confirmed_sold": 0})
        self.assertEqual(weak.status, "예약마감 관측 · 실제 매진 미확인")
        # One verified sale cannot establish that both units were actually sold.
        items[0]["statusLabels"] = ["매진"]
        self.assertEqual(self.collect_view(items).raw_observation["confirmed_sold"], 1)
        items[1]["statusLabels"] = ["예약 완료"]
        genuine = self.collect_view(items)
        self.assertEqual((genuine.occupancy_evidence, genuine.status, genuine.reserved_count, genuine.saved_total),
                         ("verified", "정상", 2, 2))
        self.assertEqual(core.calc_rate(genuine.reserved_count, genuine.saved_total), 1)

    def test_combined_weak_tariffs_do_not_invent_a_confirmed_sale_label(self):
        one, two = product(), product(nights=2)
        collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        entry = core.DbEntry(2, "1038800159", "camp", "camp", "80000", [one["title"]])
        with patch.object(collector, "_read_snapshot", side_effect=[view([one, two]), view([one, two], 2)]):
            url, snapshot = collector.get_snapshot(entry.company_id)
        card = snapshot["roomCards"][0]
        self.assertEqual(card["statusLabels"], ["예약마감"])
        self.assertFalse(card["saleConfirmed"])
        result = core.analyze_entry_snapshot(entry, snapshot, WORDS, "matched", url)
        self.assertEqual(result.raw_observation, {"closed": 1, "total": 1, "confirmed_sold": 0})

    def test_unconfirmed_read_does_not_replace_verified_observation(self):
        wb = Workbook()
        items = [{**product(), "statusLabels": ["매진"]}, {**product(unit=2), "statusLabels": ["예약완료"]}]
        good = self.collect_view(items)
        self.assertTrue(core.write_result_row(wb, good, DAY))
        partial = self.collect_view(items)
        partial.saved_total = partial.matched_count = partial.reserved_count = partial.missing_count = 1
        partial.status = "일부 매칭 실패 1개"
        self.assertFalse(core.write_result_row(wb, partial, DAY))
        self.assertFalse(core.write_result_row(wb, self.collect_view([product()]), DAY))
        closed = self.collect_view(items, availabilityNotice="closed")
        self.assertFalse(core.write_result_row(wb, closed, DAY))
        self.assertTrue(core.write_result_row(wb, closed, DAY + timedelta(days=1)))
        history = core.read_result_history_from_ws(wb["camp"])
        self.assertEqual([(row["occupancy_evidence"], row["reserved"], row["total"], row["rate"], row["revenue"])
                          for row in history], [("verified", 2, 2, 1.0, 160000), ("closed", None, None, None, None)])

    def test_unknown_day_keeps_reason_and_raw_observation_through_store_and_valid_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            fixture(folder)
            manager = Manager(folder)
            entry = manager.store.entries()[0][0]
            workbook = Workbook()
            sheet = core.get_or_create_result_sheet(workbook, entry.sheet_title)
            sheet["G1"] = "운영자 메모"
            sheet["G2"] = "현장 확인"
            sheet["A2"] = DAY
            weak = self.collect_view([product()])
            weak.entry = entry
            self.assertTrue(core.write_result_row(workbook, weak, DAY))
            self.assertIsNone(sheet["F2"].value)
            self.assertEqual((sheet["G1"].value, sheet["G2"].value), ("운영자 메모", "현장 확인"))
            self.assertEqual(sheet.cell(2, core.occupancy_columns(sheet)[core.RAW_OCCUPANCY_HEADER]).value, "1/1 · 매진 확인 0")
            workbook.save(manager.store.result)
            history = next(rows for rows in manager.store.histories().values() if rows)
            self.assertEqual(len(history), 1)
            row = history[0]
            self.assertEqual(row["date"], DAY.isoformat())
            self.assertEqual(row["occupancy_evidence"], "unknown")
            self.assertEqual(row["observation_reason"], "예약마감 관측 · 실제 매진 미확인")
            self.assertEqual(row["raw_observation"], {"closed": 1, "total": 1, "confirmed_sold": 0})
            self.assertTrue(all(row[key] is None for key in ("reserved", "total", "rate", "revenue")))
            self.assertIsNone(row["business_adjustment"]["rate"])
            verified = self.collect_view([{**product(), "statusLabels": ["매진"]}])
            verified.entry = entry
            self.assertTrue(core.write_result_row(workbook, verified, DAY))
            self.assertEqual(sheet["F2"].value, core.parse_price_amount(entry.price))
            self.assertEqual(sheet["G2"].value, "현장 확인")
            self.assertNotIn("raw_observation", core.read_result_history_from_ws(sheet)[0])
            self.assertNotIn("observation_reason", core.read_result_history_from_ws(sheet)[0])
            self.assertFalse(core.write_result_row(workbook, weak, DAY))
            self.assertEqual(sheet["F2"].value, core.parse_price_amount(entry.price))

    def test_unknown_cannot_replace_closed_or_legacy_valid_day_and_leaves_unattempted_days_empty(self):
        wb = Workbook()
        weak = self.collect_view([product()])
        sheet = core.get_or_create_result_sheet(wb, weak.entry.sheet_title)
        sheet.append([DAY, 1, 2, 0.5, 80000, 99999])
        self.assertFalse(core.write_result_row(wb, weak, DAY))
        self.assertEqual(sheet["F2"].value, 99999)
        self.assertFalse(core.occupancy_columns(sheet))
        closed = self.collect_view([product()], availabilityNotice="closed")
        next_day = DAY + timedelta(days=1)
        self.assertTrue(core.write_result_row(wb, closed, next_day))
        self.assertFalse(core.write_result_row(wb, weak, next_day))
        self.assertEqual([point.get("occupancy_evidence") for point in core.read_result_history_from_ws(sheet)], [None, "closed"])
        self.assertEqual(sheet.max_row, 3)

    def test_access_block_visible_after_initial_page_load_is_rejected(self):
        collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        collector._page = Mock()
        collector._page.inner_text.return_value = "예약 화면 불러오는 중"
        collector._page.evaluate.return_value = {"bodyText": "비정상적인 접근으로 서비스 이용이 제한됩니다."}
        with patch.object(collector, "_scroll_to_bottom", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "네이버 접근 제한"):
                collector._read_snapshot("https://example.invalid")

    def test_collector_queries_each_duration_once_and_refreshes_all(self):
        base = view([product(), product(nights=2)])
        second = view([product(), product(nights=2)], 2)
        collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
        with patch.object(collector, "_read_snapshot", side_effect=[base, second, base, second]) as read:
            first = collector.get_snapshot("1038800159")[1]
            self.assertIs(first, collector.get_snapshot("1038800159")[1])
            self.assertEqual(read.call_count, 2)
            self.assertIn("checkout=20261119", read.call_args.args[0])
            collector.refresh_snapshot("1038800159")
            self.assertEqual(read.call_count, 4)

    def test_failed_long_query_is_unknown_but_access_block_is_propagated(self):
        base = view([product(), product(nights=2)])
        for message in ["timeout", "네이버 접근 제한"]:
            collector = core.BrowserCollector(DAY, WORDS, False, 25, lambda _: None)
            with patch.object(collector, "_read_snapshot", side_effect=[base, RuntimeError(message)]):
                if "제한" in message:
                    with self.assertRaisesRegex(RuntimeError, "제한"):
                        collector.get_snapshot("1038800159")
                else:
                    self.assertEqual(collector.get_snapshot("1038800159")[1]["roomCards"][0]["availabilityState"], "unknown")

    def test_stay_limit_is_bounded(self):
        self.assertEqual(required_stays([product(nights=8)]), [8])
        with self.assertRaises(ValueError):
            core.build_naver_room_url("1038800159", DAY, 8)


class StayIntegration(unittest.TestCase):
    def test_manual_price_history_and_same_date_latest_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            fixture(folder)
            manager = Manager(folder)
            row = manager.state()["entries"][0]
            manager.apply({"revision": manager.store.entries()[1], "edits": [
                {**row, "rooms": [product()["title"]], "price": "80000", "room_authority": "manual"}]})
            class Collector(FakeCollector):
                current = "closed"
                def get_snapshot(self, company):
                    # This success-path fixture has explicit sold labels for
                    # both tariffs; a generic booking cutoff is not a sale.
                    first = {**product(), "statusLabels": ["매진"]}
                    second = {**product(nights=2, state=self.current),
                              "statusLabels": ["매진"] if self.current == "closed" else []}
                    base = view([first, second])
                    snapshot = combine_stays(base, {1: base, 2: view([first, second], 2)}, DAY, WORDS)
                    snapshot["occupancy_evidence"] = "verified"
                    return snapshot["url"], snapshot
            def collect():
                with patch.object(core, "BrowserCollector", Collector):
                    execute(FakeBridge(), manager, {"kind": "collect", "payload": {
                        "keys": [row["key"]], "revision": manager.store.entries()[1], "date": DAY.isoformat()}})
            collect()
            state = manager.state()["entries"][0]
            self.assertEqual((state["result"]["status"], state["result"]["total"], state["result"]["reserved"]), ("정상", 1, 1))
            self.assertEqual(state["price"], "80000")
            self.assertEqual(len(state["result"]["stay_units"]), 1)
            history_before = manager.store.history(row["key"])
            Collector.current = "available"
            collect()
            history = manager.store.history(row["key"])
            self.assertEqual(len(history), len(history_before))
            self.assertEqual(history[0], history_before[0])
            self.assertEqual((history[-1]["reserved"], history[-1]["total"], history[-1]["revenue"]), (0, 1, 0))
            self.assertEqual(manager.state()["entries"][0]["price"], "80000")


if __name__ == "__main__":
    unittest.main()
