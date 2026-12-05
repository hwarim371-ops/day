import unittest
from datetime import date, timedelta
from unittest.mock import patch

from test_room_stays import WORDS, product, view as sample_view
import naver_room_booking_upgraded as core


DAY = date(2032, 11, 17)
COMPANY = "9000000000"
MERCHANT = "/booking/3/bizes/9000000001"
STORE = "https://m.booking.naver.com" + MERCHANT
PLACE = "https://m.place.naver.com/place/" + COMPANY
ITEM = MERCHANT + "/items/9000000002"


def view(cards, nights=1, **overrides):
    overrides.setdefault("url", core.build_naver_room_url(COMPANY, DAY, nights))
    return sample_view(cards, nights, DAY, **overrides)


def listing(destination, route, **overrides):
    url = core.dated_listing_url(destination, route, DAY, 1)
    item_url = f"https://m.booking.naver.com{ITEM}?startDate={DAY}&endDate={DAY + timedelta(days=1)}"
    card = {**product(identity=ITEM, state="available"), "itemUrl": item_url}
    return view([card], url=url, roomEvidenceFiltered=True, **overrides)


class BookingSource(unittest.TestCase):
    def test_missing_registered_unit_needs_current_overnight_and_dated_sale_evidence(self):
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        missing_key = "product:" + MERCHANT + "/items/9000000003"
        records = {"product:" + ITEM: ["데크 1"], missing_key: ["데크 2"]}
        base = listing(PLACE + "/room", "room")
        base["occupancy_evidence"] = "verified"
        collector.configure_stays({}, {}, {COMPANY: records})
        proof = {"detailCheck": "verified", "detailOvernightUnit": True, "detailPriceAmount": 89000,
                 "detailStatusLabels": ["매진"]}
        with patch.object(collector._detail_reader, "read", return_value={missing_key: proof}) as read:
            found = collector._recover_bound_rooms(COMPANY, base)["roomCards"][-1]
            self.assertTrue(found["detailOnlySource"] and found["saleConfirmed"] and found["reserved"])
            self.assertEqual(found["title"], "데크 2")
            self.assertIn("startDate=" + DAY.isoformat(), found["itemUrl"])
            read.assert_called_once()
        for change in ({"detailOvernightUnit": False}, {"detailCheck": "unverified"},
                       {"detailStatusLabels": []}, {"detailStatusLabels": ["예약마감"]},
                       {"detailStatusLabels": ["매진", "예약가능"]}):
            with patch.object(collector._detail_reader, "read", return_value={missing_key: {**proof, **change}}):
                checked = collector._recover_bound_rooms(COMPANY, base)
                self.assertEqual(len(checked["roomCards"]), 1)
                self.assertIn("데크 2", checked["missingDetailChecks"])
                detail = checked["missingDetailChecks"]["데크 2"]
                if change.get("detailStatusLabels") in ([], ["예약마감"]):
                    self.assertEqual((detail["identity_item_key"], detail["detail_price"]), (missing_key, 89000))
                    from booking_matches import annotate_room_matches, record_room_identities
                    checks = [{"room": "데크 2", "matched": False, "reserved": None, "source_url": detail["source_url"]}]
                    checked["roomAliases"] = {"데크2": missing_key}
                    record_room_identities(checks, [None], checked)
                    entry = {"key": "demo", "rooms": ["데크 2"], "company_id": COMPANY,
                             "result": {"date": DAY.isoformat(), "room_checks": checks,
                                        "counting_eligible": False, "identity_inventory_verified": True, "occupancy_evidence": "unknown"}}
                    annotate_room_matches([entry])
                    self.assertEqual((entry["room_match"]["status"], entry["room_match"]["matched"]), ("matched", 1))
                    self.assertFalse(entry["result"]["counting_eligible"])
                    self.assertIsNone(checks[0]["reserved"])
                else:
                    self.assertNotIn("identity_item_key", detail)
        collector.configure_stays({}, {}, {COMPANY: records, COMPANY + "9": {missing_key: ["다른 객실"]}})
        with patch.object(collector._detail_reader, "read") as read:
            self.assertIs(collector._recover_bound_rooms(COMPANY, base), base)
            read.assert_not_called()

    def check(self, first, alternate=None):
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        collector.configure_stays({}, {}, {COMPANY: {"product:" + ITEM}})
        collector._timeout_error = TimeoutError
        with patch.object(collector, "_read_snapshot", side_effect=[first, alternate]) as read:
            result = collector.get_snapshot(COMPANY)
            self.assertEqual(result, collector.get_snapshot(COMPANY))
        return result, read.call_count

    def test_redirected_place_tab_checks_dated_products(self):
        current = listing(PLACE + "/booking", "booking")
        (url, found), reads = self.check(current)
        self.assertEqual((url, reads, found["occupancy_evidence"]), (current["url"], 1, "verified"))

    def test_historical_storefront_needs_current_place_backlink_and_bound_item(self):
        home = view([], url=PLACE + "/home", roomEvidenceFiltered=True)
        current = listing(STORE, "storefront", placeLinks=[PLACE + "/home"])
        (url, found), reads = self.check(home, current)
        self.assertEqual((url, reads, found["occupancy_evidence"]), (current["url"], 2, "verified"))
        for alt in ({**current, "placeLinks": [PLACE + "9/home"]},
                    {**current, "selectedStayText": ""},
                    {**current, "listingStable": False},
                    {**current, "roomCards": [{**current["roomCards"][0], "itemUrl": current["roomCards"][0]["itemUrl"] + "&startDate=1999-01-01"}]}):
            self.assertEqual(self.check(home, alt)[0][1]["occupancy_evidence"], "unknown")

    def test_published_storefront_and_compact_date_control(self):
        home = view([], url=PLACE + "/home", roomEvidenceFiltered=True, bookingListingLinks=[STORE])
        current = listing(STORE, "storefront", selectedStayText="11.17.(화) ~ 11.18.(수), 1박")
        self.assertEqual(self.check(home, current)[0][1]["occupancy_evidence"], "verified")
        for label in ("11.18.(수) ~ 11.19.(목), 1박", "11.17.(화) ~ 11.18.(수)", "2031.11.17 ~ 2031.11.18, 1박"):
            self.assertEqual(self.check(home, {**current, "selectedStayText": label})[0][1]["occupancy_evidence"], "unknown")

    def test_incomplete_primary_can_reach_valid_tab_but_explicit_cutoff_is_retained(self):
        base = listing("https://m.place.naver.com/accommodation/" + COMPANY + "/room", "room", bookingListingLinks=[STORE])
        alternate = listing(STORE, "storefront")
        for broken in ({"listingStable": False}, {"selectedStayText": "2031년 11월 17일 부터 2031년 11월 18일 까지 1박"}):
            (_, found), reads = self.check({**base, **broken}, alternate)
            self.assertEqual((reads, found["occupancy_evidence"], found["url"]), (2, "verified", alternate["url"]))
        (_, cutoff), reads = self.check({**base, "availabilityNotice": "cutoff"})
        self.assertEqual((reads, cutoff["occupancy_issue"]), (1, "예약 접수기간 미확인"))
        self.assertTrue(core.verified_dates({**base, "selectedStayText": "2032년 11월 17일 부터 2032년 11월 18일 까지 1박"}, DAY, 1))

    def test_merchant_redirect_needs_a_live_place_association(self):
        old_merchant = listing(STORE, "storefront")
        (_, found), _ = self.check(old_merchant, old_merchant)
        self.assertEqual(found["occupancy_evidence"], "unknown")
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        collector.configure_stays({}, {}, {COMPANY: {"product:" + ITEM}})
        collector._alternate_seconds = 0
        first = view([], url=PLACE + "/home", roomEvidenceFiltered=True, bookingListingLinks=[STORE])
        with patch.object(collector, "_read_snapshot", return_value=first) as read:
            self.assertEqual(collector.get_snapshot(COMPANY)[1]["occupancy_evidence"], "unknown")
            read.assert_called_once()

    def test_new_merchant_requires_live_links_in_both_directions(self):
        first = view([], url=PLACE + "/home", roomEvidenceFiltered=True, bookingListingLinks=[STORE])
        for links, expected in (([PLACE + "/home"], "verified"), ([], "unknown"), ([PLACE + "/home", PLACE + "9/home"], "unknown")):
            current = listing(STORE, "storefront", placeLinks=links)
            collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
            with patch.object(collector, "_read_snapshot", side_effect=[first, current]) as read:
                self.assertEqual(collector.get_snapshot(COMPANY)[1]["occupancy_evidence"], expected)
                self.assertEqual(read.call_count, 2)

    def test_primary_product_from_an_unrelated_merchant_is_rejected(self):
        base = listing("https://m.place.naver.com/accommodation/" + COMPANY + "/room", "room")
        other = dict(base["roomCards"][0])
        for field in ("itemUrl", "itemKey"):
            other[field] = other[field].replace(MERCHANT, MERCHANT + "9")
        (_, found), _ = self.check({**base, "roomCards": [other]}, listing(STORE, "storefront"))
        self.assertEqual(found["occupancy_evidence"], "unknown")

    def test_wrong_place_external_redirect_and_incomplete_multi_night(self):
        for url in (PLACE + "99/home", "https://evil.example/booking", STORE + "/items/98"):
            first = listing(PLACE + "/booking", "booking")
            first.update(url=url, bookingListingLinks=[STORE])
            (_, found), reads = self.check(first)
            self.assertEqual((reads, found["occupancy_evidence"]), (1, "unknown"))
        day1 = view([product(nights=2)])
        day2 = view([product(nights=2)], 2, url="https://evil.example/room?checkin=20321117&checkout=20321119", roomEvidenceFiltered=True)
        (_, found), reads = self.check(day1, day2)
        self.assertEqual(reads, 2)
        self.assertEqual(found["roomCards"][0]["availabilityState"], "unknown")
        self.assertFalse(found["listingStable"])
