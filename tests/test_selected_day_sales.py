from copy import deepcopy
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_selected_sales import replay_registered_sales, selected_day_sales, valid_roster_room, valid_roster_source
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
    def test_same_observation_replays_sold_and_unlabelled_registered_products(self):
        camps = [("2006952871", ["A동(가야산뷰)", "B동(논/산/하천 뷰)"], set()),
                 ("37755291", [f"{section} {i}" for section in ("오페라", "숲속 카바나") for i in (1, 2, 3)], set()),
                 ("1267763026", ["햇빛동", "불빛동", "물빛동", "별빛동", "달빛동"], {1, 3})]
        for owner, rooms, booked in camps:
            proof = {"company_id": owner, "date": DAY.isoformat(), "merchant_path": "/booking/3/bizes/123",
                     "url": f"https://m.place.naver.com/accommodation/{owner}/room?checkin=20261206&checkout=20261207&level=top"}
            cards = [source(room, i, booked=i in booked) for i, room in enumerate(rooms)]
            for i, card in enumerate(cards):
                if i not in booked:
                    card.update(text=card["title"] + "\n네이버페이\n일반객실 · 기준 2인",
                                availabilityEvidence=False, availabilityState="unknown", statusLabels=[])
            checks = [{**receipt(card), "matched": i in booked} for i, card in enumerate(cards)]
            checked = "2026-12-06T21:08:15"
            obs = {"date": DAY.isoformat(), "checked_at": checked, "db_count": len(rooms), "selected_day_sales": None,
                   "identity_inventory_verified": True, "room_checks": checks}
            snap = {**listing(cards), "checkin_date": DAY.isoformat(), "selectedSaleSource": proof, "url": proof["url"]}
            record = {"checked_at": checked, "snapshot": snap}
            def tally(stored=obs, evidence=record):
                return replay_registered_sales(rooms, stored, evidence, company_id=owner, rules={}, bindings={})
            before = deepcopy((obs, record))
            with self.subTest(owner=owner):
                fact = tally()
                self.assertEqual((fact["total"], fact["reserved"], fact["available"], fact["unknown"]),
                                 (len(rooms), len(booked), len(rooms) - len(booked), 0))
                self.assertEqual(fact["revenue"], None if booked else 0)
                self.assertEqual(fact["inferred_available"], len(rooms) - len(booked))
                self.assertEqual(fact["listing_source"], proof)
                self.assertTrue(all(row["item_key"] for row in fact["rooms"]))
                self.assertEqual((obs, record), before)
            for change in ({"listingStable": False}, {"availabilityNotice": "cutoff"}, {"availabilityNotice": "closed"},
                           {"roomCards": cards[1:]}, {"roomCards": cards + cards[:1]}, {"roomCards": []},
                           {"selectedSaleSource": {**proof, "company_id": "9"}}, {"checkin_date": "2026-12-05"}):
                with self.subTest(change=change):
                    self.assertIsNone(tally(evidence={**record, "snapshot": {**snap, **change}}))
            self.assertIsNone(tally(evidence={**record, "checked_at": "2026-12-06T21:08:16"}))
            for flags in ({"superseded": True}, {"group_offer_reviews": {"대관": True}},
                          {"identity_inventory_verified": False}, {"db_count": len(rooms) + 1}):
                self.assertIsNone(tally(stored={**obs, **flags}))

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

    def test_verified_roster_keeps_five_named_units_without_turning_absence_into_direct_observation(self):
        rooms = ["햇빛동", "불빛동", "물빛동", "별빛동", "달빛동"]
        cards = [source(name, i, booked=i in (2, 4)) for i, name in enumerate(rooms)]
        card = cards[0]
        cards[0] = {**card, "availabilityState": "unknown", "availabilityEvidence": False}
        cards[1]["text"] += "\n90,000원"
        checks = [receipt(c) for c in cards]
        checks[0]["matched"] = False
        # The fourth registered room is missing on the complete, same-day list.
        del cards[3]
        checks[3] = {"room": rooms[3], "matched": False, "availability_state": "unknown"}
        source_ref = {"merchant_path": "/booking/3/bizes/123", "company_id": "91", "date": DAY.isoformat(),
                      "url": "https://m.booking.naver.com/booking/3/bizes/123/items?startDate=2026-12-06&endDate=2026-12-07&guests=2"}
        snapshot = {**listing(cards), "checkin_date": DAY.isoformat(), "selectedSaleSource": source_ref}
        fact = selected_day_sales(rooms, snapshot, checks, DAY, company_id="91", registered_roster=True, excluded_ids={None})
        self.assertEqual((fact["count_basis"], fact["registered"], fact["reserved"], fact["available"],
                          fact["unknown"], fact["inferred_available"]), ("registered_closure", 5, 2, 3, 0, 2))
        self.assertEqual([r["room"] for r in fact["rooms"]], rooms)
        visible, missing = fact["rooms"][0], fact["rooms"][3]
        self.assertEqual((visible["source_url"], missing["source_url"]), (cards[0]["itemUrl"], source_ref["url"]))
        self.assertEqual((visible["item_key"], missing["item_key"]), (cards[0]["itemKey"], None))
        self.assertTrue(all(valid_roster_room(r, source_ref, DAY) for r in (visible, missing)))
        self.assertFalse(valid_roster_room({**missing, "sale_confirmed": True}, source_ref, DAY))
        self.assertIsNone(fact["revenue"])
        for other in [dict(source_ref, date="2026-12-05"), dict(source_ref, company_id="92"),
                      dict(source_ref, url=source_ref["url"] + "&filter=available"),
                      dict(source_ref, url=source_ref["url"].replace("bizes/123", "bizes/456"))]:
            self.assertFalse(valid_roster_source(other, DAY, "91"))
            result = selected_day_sales(rooms, dict(snapshot, selectedSaleSource=other), checks, DAY,
                                        company_id="91", registered_roster=True)
            self.assertEqual((result["count_basis"], result["total"], result["unknown"], result["inferred_available"]),
                             ("registered_partial", 5, 2, 0))
        for change in [dict(listingStable=False), dict(occupancy_evidence="closed"), dict(checkin_date="2026-12-07")]:
            self.assertIsNone(selected_day_sales(rooms, dict(snapshot, **change), checks, DAY,
                                                 company_id="91", registered_roster=True))

    def test_zone_range_with_a_single_registered_pitch_uses_only_its_dated_card(self):
        sold = source("[반려견 B1~B5존] B-01", 11, booked=True)
        open_pitch = source("[파쇄석 C02~C05구역] C-03", 12, availabilityState="unknown",
                            availabilityEvidence=False, statusLabels=[])
        open_pitch["text"] = open_pitch["title"] + "\n캠핑사이트, 최소 1박"
        absent = "[반려견 B1~B5존] B-02"
        other = ["[반려견 B1~B5존] B-08", "[A1-A5 구역] D-01", "[반려견 B1~B5존] B-03,B-04",
                 "[반려견 B1~B5존]", "108,109 패밀리 글램핑", "산촌마을 캐빈3,4"]
        rooms = [sold["title"], open_pitch["title"], absent, *other]
        cards = [sold, open_pitch, *(source(name, i + 20) for i, name in enumerate(other))]
        checks = [receipt(sold, manual=70000), receipt(open_pitch), {"room":absent, "matched":False, "issue":"당일 원본 미확인"}]
        where = {"company_id":"91", "merchant_path":"/booking/3/bizes/123", "date":DAY.isoformat(),
                 "url":"https://m.place.naver.com/accommodation/91/room?checkin=20261206&checkout=20261207"}
        snap = {**listing(cards), "checkin_date":DAY.isoformat(), "selectedSaleSource":where}
        fact = selected_day_sales(rooms, snap, checks, DAY, company_id="91", registered_roster=True)
        self.assertEqual((fact["total"], fact["reserved"], fact["available"], fact["unknown"], fact["inferred_available"]),
                         (3, 1, 1, 1, 1))
        self.assertEqual((fact["count_basis"], fact["known_revenue"], fact["revenue"]), ("registered_partial", 70000, None))
        self.assertEqual(fact["inferred_items"], [{"item_key":open_pitch["itemKey"], "source_url":open_pitch["itemUrl"]}])
        self.assertEqual(fact["unknown_rooms"], [absent])
        direct = {**where, "url":"https://m.booking.naver.com/booking/3/bizes/123/items?guests=2&startDate=2026-12-06&endDate=2026-12-07"}
        direct_fact = selected_day_sales(rooms, {**snap, "selectedSaleSource":direct}, checks, DAY, company_id="91", registered_roster=True)
        self.assertEqual(direct_fact["unknown_rooms"], [absent])

    def test_replay_legacy_place_list_only_rows_and_bracketed_zone_members_requires_matching_receipt(self):
        ref = {"company_id":"91", "merchant_path":"/booking/3/bizes/123", "date":DAY.isoformat(),
               "url":"https://m.place.naver.com/accommodation/91/room?checkin=20261206&checkout=20261207"}
        a, b = source("A-01", 1, booked=True), source("[반려견 B1~B5존] B-02", 2)
        b.update(text=b["title"] + "\n캠핑사이트, 최소 1박", availabilityState="unknown", availabilityEvidence=False,statusLabels=[])
        rooms = [a["title"], "A-02", b["title"], "[반려견 B1~B5존] B-03"]
        checks = [receipt(a, manual=70000), receipt(b), {"room":"A-02","matched":False}, {"room":rooms[-1],"matched":False}]
        sn = {**listing([a,b]), "checkin_date":DAY.isoformat(),"selectedSaleSource":ref}
        old = selected_day_sales([rooms[0]], sn, checks[:1], DAY, company_id="91", registered_roster=True)
        old["rooms"].append({"room":"A-02","registered":True,"item_key":None,"source_url":ref["url"],"status_basis":"no_closure",
                             "availability_state":"available","sale_confirmed":False,"price_amount":None,"price_source":None})
        old.update(total=2, registered=2, available=1, inferred_available=1)
        obs = {"date":DAY.isoformat(),"checked_at":"2026-12-06T22:14:00","selected_day_sales":old,
               "db_count":4,"identity_inventory_verified":True,"room_checks":checks}
        record = {"checked_at":obs["checked_at"],"snapshot":sn}
        saved = deepcopy((obs, record))
        def replay(saved_obs=obs, saved_record=record):
            return replay_registered_sales(rooms, saved_obs, saved_record, company_id="91", rules={}, bindings={})
        f = replay()
        self.assertEqual((f["registered"],f["reserved"],f["available"],f["unknown"],f["known_revenue"],f["revenue"]),
                         (4,1,1,2,70000,None))
        self.assertEqual(f["unknown_rooms"],[rooms[1],rooms[3]])
        self.assertEqual((obs, record),saved)
        self.assertIsNone(replay(saved_record={**record,"checked_at":"2026-12-06T22:14:02"}))
        inconsistent = deepcopy(obs)
        inconsistent["selected_day_sales"]["rooms"][0]["sale_confirmed"] = False
        self.assertIsNone(replay(inconsistent))
        self.assertIsNone(replay(saved_record={**record,"snapshot":{**sn,"roomCards":[b]}}))

    def test_closure_conflicts_prevent_inference_and_unregistered_units_stay_out(self):
        a = source("사이트 1", 1, booked=True)
        b = source("사이트 2", 2, booked=True, detailAvailability="conflict")
        extra = source("사이트 3", 3, booked=True)
        src = {"company_id": "91", "merchant_path": "/booking/3/bizes/123", "date": DAY.isoformat(),
               "url":"https://m.place.naver.com/accommodation/91/room?level=top&entry=pll&checkin=20261206&checkout=20261207"}
        self.assertTrue(valid_roster_source(src, DAY))
        self.assertFalse(valid_roster_source(dict(src, url=src["url"].replace("level=top", "level=selected")), DAY))
        snap = {**listing([a, b, extra]), "checkin_date": DAY.isoformat(), "selectedSaleSource": src}
        fact = selected_day_sales(["사이트 1", "사이트 2", "사이트 4"], snap, [receipt(a), receipt(b)], DAY,
                                  company_id="91", registered_roster=True)
        self.assertEqual((fact["reserved"], fact["total"], fact["unknown"], fact["inferred_available"]), (1, 3, 2, 0))
        self.assertFalse(fact["added"])

    def test_registered_closed_businesses_and_non_operating_units_are_not_classified_open(self):
        active = source("독채 햇살", 1)
        off = source("사이트 2", 2, booked=False, availabilityState="not_operating", statusLabels=["휴장"],
                     availabilityEvidence=False)
        grouped = source("A 사이트 (A1-A6)", 3)
        source_ref = {"company_id": "91", "merchant_path": "/booking/3/bizes/123", "date": DAY.isoformat(),
                      "url":"https://m.place.naver.com/accommodation/91/booking?guest=2&checkin=20261206&checkout=20261207"}
        rooms = [c["title"] for c in [active, off, grouped]]
        snap = {**listing([active, off, grouped]), "checkin_date": DAY.isoformat(), "selectedSaleSource": source_ref}
        checks = [receipt(c) for c in [active, off, grouped]]
        fact = selected_day_sales(rooms, snap, checks, DAY, company_id="91", registered_roster=True)
        self.assertEqual((fact["registered"], fact["available"], fact["inferred_available"]), (1, 1, 0))
        for notice in ("closed", "cutoff"):
            self.assertIsNone(selected_day_sales(rooms, dict(snap, availabilityNotice=notice), checks, DAY,
                                                 company_id="91", registered_roster=True))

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
