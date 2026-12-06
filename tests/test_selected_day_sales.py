import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_selected_sales import selected_day_sales
from booking_pricing import pending_detail_reads
from test_booking_schedule import OFFER, card, listing


DAY = date(2026, 12, 6)


def source(title, key, *, booked=False, price=0, **changes):
    c = card(title, DAY, index=key, closed=booked)
    text = [title, "예약마감" if booked else "예약 가능", "캠핑사이트, 기준 2인", "파쇄석, 8m x 8m, 최소 1박"]
    if price:
        text.insert(1, f"{price:,}원")
    return {**c, "text": "\n".join(text), "priceAmount": price or None, **changes}


def receipt(c, *, manual=None):
    return {"room": c["title"], "identity_item_key": c["itemKey"], "source_url": c["itemUrl"],
            "availability_state": c["availabilityState"], "matched": True, "sale_confirmed": c["reserved"],
            "price_amount": manual, "price_source": "manual" if manual else None}


def sales(cards, checks, rooms=None, **options):
    return selected_day_sales(rooms if rooms is not None else [c["room"] for c in checks],
                              {**listing(cards), "checkin_date": DAY.isoformat()}, checks, DAY, **options)


class SelectedDaySalesTests(unittest.TestCase):
    def test_dated_partial_units_exclude_buyout_and_use_only_the_saved_rate(self):
        names = ["너른. B5", "너른. B6", "길쭉. [STAY & CAMP]", "널찍. [STAY & CAMP]",
                 "품은. C [프라이빗 단독 구역]", "우뚝. D [프라이빗 단독 구역]", OFFER]
        cards = [source(n, i, booked=i == 4, price=40000 if i != 4 else 0) for i, n in enumerate(names)]
        checks = [receipt(c, manual=50000 if i == 4 else 60000) for i, c in enumerate(cards)]
        f = sales(cards, checks)
        self.assertEqual((f["registered"], f["reserved"], f["available"], f["total"], f["revenue"]), (7, 1, 5, 6, 50000))
        self.assertEqual((f["price_basis"], f["rooms"][0]["price_amount"]), ("ledger", 60000))
        self.assertTrue(all(not any(k.startswith("observed_price") for k in room) for room in f["rooms"]))

    def test_daily_quote_cannot_become_unit_rate_or_revenue(self):
        c = source("A구역 사이트 1", 1, booked=True, price=80000, detailPriceAmount=90000)
        check = {**receipt(c), "price_amount": 80000, "price_source": "selected_date"}
        key = c["itemKey"]
        record = {"amount": 70000, "min_amount": 60000, "max_amount": 70000, "title": c["title"],
                  "basis": "catalog_high", "source_url": "https://m.booking.naver.com/booking/3/bizes/123",
                  "checked_at": "2026-12-06T01:00:00+09:00"}
        for current, expected in [({}, None), ({key: record}, 70000)]:
            f = sales([c], [{**check, "catalog_price": record}], catalog_prices=current)
            self.assertEqual((f["total"], f["reserved"], f["revenue"]), (1, 1, expected))
            self.assertEqual(f["rooms"][0]["price_amount"], expected)
            self.assertNotIn("observed_price_amount", f["rooms"][0])

    def test_missing_ledger_rate_does_not_request_another_reservation_detail_read(self):
        observed = {"matched": True, "detail_check": "deferred", "price_issue": "ledger",
                    "availability_state": "available", "sale_confirmed": False}
        self.assertEqual(pending_detail_reads([observed, {**observed, "availability_state": "closed",
                                                         "sale_confirmed": True}], sale=True), 0)
        self.assertEqual(pending_detail_reads([{**observed, "availability_state": "unknown"}], sale=True), 1)

    def test_unique_dated_new_pitches_count_without_writing_registration_or_manufacturing_rates(self):
        cards = [source(f"*D구역/호수뷰 {i}*데크/차박X", i, booked=True) for i in range(1, 21)]
        checks = [receipt(c) for c in cards[:15]]
        f = sales(cards, checks)
        self.assertEqual((f["registered"], f["reserved"], f["added"], f["total"], f["priced_reserved"], f["revenue"]),
                         (15, 20, 5, 20, 0, None))
        self.assertEqual(len(checks), 15)
        other = sales(cards, checks, allow_new=False, excluded_ids={cards[0]["itemKey"]},
                      excluded_names={cards[1]["title"]})
        self.assertEqual((other["reserved"], other["added"]), (13, 0))
        self.assertEqual(sales(cards, checks, rules={cards[-1]["itemKey"]: {"mode": "exclude"}})["total"], 19)
        # An archived duplicate does not revoke a verified assignment to an active
        # entry. Unassigned products of the archived section stay out of discovery.
        self.assertEqual(sales(cards, checks, excluded_new_names=[c["title"] for c in cards])["total"], 15)

    def test_unknown_source_and_suspicious_extra_do_not_change_verified_units(self):
        anchor = source("사이트 1", 1, price=70000)
        candidates = [source("사이트 2", 2, booked=True, detailAvailability="restricted"),
                      source("사이트 3", 3, booked=True, saleConfirmed=True, statusLabels=[]),
                      source("사이트 4", 4, booked=True, statusLabels=["휴장", "예약마감"]),
                      source("사이트 5", 5, booked=True, statusLabels=["예약마감", "예약가능"]),
                      source("사이트 6", 6, availabilityEvidence=False),
                      source("사이트 7", 7, booked=True, occupancyScope="room_type"),
                      source("사이트 8 (랜덤 배정)", 8), source("사이트 9 [패키지]", 9),
                      source("사이트 (10~13)", 10), source("A구역 전체대관", 11),
                      source("디럭스룸", 12), source("숙박안내 사이트 20", 20, overnightEvidence=False),
                      source("사이트 15", 15, detailAvailability="conflict"), source("사이트 16", 16, booked=True)]
        candidates[-1]["itemUrl"] = candidates[-1]["itemUrl"].replace("2026-12-06", "2026-12-05")
        foreign = source("사이트 17", 17)
        for k in ("itemUrl", "itemKey"):
            foreign[k] = foreign[k].replace("bizes/123", "bizes/456")
        repeated = source("사이트 18", 18)
        dupname = source(anchor["title"] + "0", 19)
        self.assertEqual(sales([anchor, *candidates, foreign, repeated, repeated,
                                dupname, source(dupname["title"], 21)], [receipt(anchor)])["total"], 1)
        self.assertIsNone(sales([anchor, foreign], [receipt(anchor), receipt(foreign)]))
        self.assertIsNone(sales([anchor], [receipt(anchor), receipt(anchor)]))
        for overrides in ({"checkin_date": None}, {"checkin_date": (DAY - timedelta(days=1)).isoformat()},
                          {"listingStable": False}, {"occupancy_evidence": "closed"}):
            self.assertIsNone(selected_day_sales([anchor["title"]],
                {**listing([anchor]), "checkin_date": DAY.isoformat(), **overrides}, [receipt(anchor)], DAY))

    def test_weather_closure_and_disabled_booking_control_override_a_price_or_sold_badge(self):
        for booked in (False, True):
            c = source("사이트 10", 10, booked=booked, price=70000)
            for status in ("우천 휴장", "기상 악화로 임시 휴장", "강풍으로 운영 중단"):
                blocked = {**c, "text": c["text"] + "\n" + status}
                self.assertIsNone(sales([blocked], [receipt(blocked)]))
            self.assertIsNone(sales([{**c, "bookingDisabled": True}], [receipt(c)]))
            policy = {**c, "text": c["text"] + "\n우천 시 환불 정책은 이용안내 참고"}
            self.assertEqual(sales([policy], [receipt(policy)])["total"], 1)

    def test_zero_bookings_has_verified_zero_revenue_even_when_price_missing(self):
        c = source("사이트 10", 10)
        f = sales([c], [receipt(c)])
        self.assertEqual((f["total"], f["revenue"]), (1, 0))
