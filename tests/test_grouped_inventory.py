import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import naver_room_booking_upgraded as core
from booking_pricing import nightly_max
from room_classifier import classify, grouped_room_inventory, partition
from room_reconcile import plan_changes


def card(title, number=1, intro=False):
    path = (f"/accommodation/123456789/room/{number}" if intro
            else f"/booking/3/bizes/123/items/{number}")
    return {"title": title, "itemKey": "product:" + path,
            "itemUrl": "https://m.place.naver.com" + path + (f"?reviewItem={number}" if intro else ""),
            "schemaVersion": 3, "unitEvidence": True, "overnightEvidence": True,
            "availabilityEvidence": True, "availabilityState": "available", "statusLabels": [],
            "priceAmount": 50000, "text": title + "\n캠핑사이트, 기준 2인 (최대 4인)\n50,000원\n최소 1박"}


class GroupedInventoryTests(unittest.TestCase):
    names = [f"{letter} 사이트 ({letter}1-{letter}{count})"
             for letter, count in [("A", 6), ("B", 2), ("C", 4), ("D", 7), ("E", 2)]]

    def test_five_soupida_group_titles_offer_twenty_one_named_units_without_counts(self):
        hints = [grouped_room_inventory(name) for name in self.names]
        self.assertEqual([hint["count"] for hint in hints], [6, 2, 4, 7, 2])
        self.assertEqual(sum(hint["count"] for hint in hints), 21)
        self.assertEqual(hints[0]["units"], ["A1", "A2", "A3", "A4", "A5", "A6"])
        snapshot = {"roomCards": [card(name, i, intro=True) for i, name in enumerate(self.names, 1)]}
        grouped = partition(snapshot)
        self.assertEqual(len(grouped["excluded"]), 5)
        self.assertFalse(grouped["room"])
        self.assertEqual(sum(c["inventoryUnitCount"] for c in grouped["excluded"]), 21)
        self.assertTrue(all(c["inventoryEvidence"] == "name_range" for c in grouped["excluded"]))
        # An introduction being excluded from bookings must not erase the owner's DB.
        plan = plan_changes(self.names, snapshot, {}, {}, automatic=True)
        self.assertEqual(plan["rooms"], self.names)
        self.assertFalse(plan["excluded_db"])

    def test_lettered_padded_and_explicit_numbered_unit_ranges(self):
        cases = {
            "A 사이트 (A1~A3)": ["A1", "A2", "A3"],
            "A-01 ～ A-03": ["A-01", "A-02", "A-03"],
            "객실 (01~03)": ["01", "02", "03"],
            "1~3번": ["1번", "2번", "3번"],
            "A1~3": ["A1", "A2", "A3"],
        }
        for title, units in cases.items():
            with self.subTest(title=title):
                self.assertEqual(grouped_room_inventory(title)["units"], units)

    def test_shindam_cabin_number_list_requires_physical_unit_confirmation(self):
        # Observed 2026-12-03: a separate listing titled "산촌마을 캐빈 3,4"
        # advertises two bedrooms while "산촌마을 캐빈3" is also on the page.
        # Neither its rental count nor its overlap can be assumed from the name.
        title = "산촌마을 캐빈 3,4"
        hint = grouped_room_inventory(title)
        self.assertEqual(hint["units"], ["산촌마을 캐빈3", "산촌마을 캐빈4"])
        self.assertEqual(hint["count"], 2)
        actual = card(title)
        actual["text"] = "예약마감\n" + title + "\n일반객실, 기준 4인 (최대 6인)\n침실 2, 침대 2, 욕실 2, 최소 1박"
        self.assertEqual(classify(actual)[0], "review")
        self.assertEqual(classify(actual, {actual["itemKey"]: {"mode": "include"}})[0], "review")
        for text in ["캐빈 3,3", "캐빈 3,4인", "캐빈 3,4박", "캐빈 50,000", "객실 4,500", "캐빈 03,4", "캐빈 3,4m"]:
            with self.subTest(title=text):
                self.assertIsNone(grouped_room_inventory(text))

    def test_ambiguous_reversed_or_non_room_ranges_are_not_expanded(self):
        for title in ["A-1", "A1-A1", "A6-A1", "A1-B6", "A01-A6", "A-01~A03", "A1-A999",
                      "A1-A6, A8", "A1-A6~A8", "A1-A6/B1-B2", "사이트 4~6인", "객실 1~3박",
                      "사이트 4~6만원", "10~20평", "2026-12-03", "예약시간 09~18", "객실 01~03"]:
            with self.subTest(title=title):
                self.assertIsNone(grouped_room_inventory(title))

    def test_explicit_include_cannot_turn_a_group_into_one_physical_room(self):
        cards = [card(name, i) for i, name in enumerate(self.names, 1)]
        rules = {c["itemKey"]: {"mode": "include"} for c in cards}
        snapshot = {"roomCards": cards, "roomRules": rules, "occupancy_evidence": "verified"}
        self.assertEqual(len(partition(snapshot, rules)["review"]), 5)
        self.assertTrue(all(classify(c, rules)[0] == "review" for c in cards))
        self.assertTrue(all(nightly_max(c, confirmed_room=True) is None for c in cards))
        entry = core.DbEntry(2, "123456789", "화천", "수피다오토캠핑", "50000", self.names)
        result = core.analyze_entry_snapshot(entry, snapshot, [], "matched", "")
        self.assertEqual((result.matched_count, result.reserved_count, result.saved_total), (0, 0, 0))
        self.assertEqual(result.occupancy_evidence, "unknown")
        self.assertNotEqual(result.status, "정상")

    def test_non_room_notices_with_unit_ranges_remain_excluded(self):
        for title in ["공지 A1-A6", "A1-A6 예약안내", "당일 캠크닉 A1-A6"]:
            with self.subTest(title=title):
                self.assertEqual(classify(card(title))[0], "excluded")

    def test_owner_split_requires_independent_booking_cards_for_each_unit(self):
        rooms = [unit for name in self.names for unit in grouped_room_inventory(name)["units"]]
        entry = core.DbEntry(2, "123456789", "화천", "수피다오토캠핑", "50000", rooms)
        snapshot = {"roomCards": [card(name, i) for i, name in enumerate(self.names, 1)],
                    "occupancy_evidence": "verified"}
        unknown = core.analyze_entry_snapshot(entry, snapshot, [], "matched", "")
        self.assertEqual((unknown.matched_count, unknown.reserved_count), (0, 0))
        self.assertEqual(unknown.occupancy_evidence, "unknown")
        snapshot["roomCards"] = [card(name, i) for i, name in enumerate(rooms, 1)]
        actual = core.analyze_entry_snapshot(entry, snapshot, [], "matched", "")
        self.assertEqual((actual.matched_count, actual.saved_total, actual.reserved_count), (21, 21, 0))
        self.assertEqual((actual.status, actual.occupancy_evidence), ("정상", "verified"))


if __name__ == "__main__":
    unittest.main()
