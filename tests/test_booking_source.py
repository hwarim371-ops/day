import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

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
    def test_operator_close_counts_selected_dated_unit_only_and_retains_unknown_cases(self):
        from room_stays import booking_closed_label, combine_stays
        open_card = listing(PLACE + "/room", "room")["roomCards"][0]
        closed = {**open_card, "statusLabels":["예약 마감"], "reserved":True, "availabilityEvidence":False}
        entry = core.DbEntry(2, COMPANY, "test", "rooms", "21000", [closed["title"]])
        def observe(card):
            snap = view([card])
            return combine_stays(snap, {1:snap}, DAY, WORDS)["roomCards"][0]
        for label in ("예약 마감", "마감"):
            item = {**closed, "statusLabels":[label]}
            with self.subTest(label=label):
                self.assertTrue(observe(item)["saleConfirmed"])
                stored = {**item, "availabilityState":"closed", "saleConfirmed":False}
                snap = {"roomCards":[stored], "occupancy_evidence":"verified",
                        "listingStable":True, "checkin_date":DAY.isoformat()}
                result = core.analyze_entry_snapshot(entry, snap, WORDS, "matched", "")
                self.assertEqual((result.status, result.reserved_count, result.saved_total), ("정상", 1, 1))
                self.assertFalse(core.confirmed_sale(stored))
                self.assertTrue(core.confirmed_sale(stored, DAY))
        self.assertFalse(observe(open_card)["saleConfirmed"])
        for invalid in ({"itemUrl":open_card["itemUrl"].replace(DAY.isoformat(),"2032-11-15")},
                        {"itemKey":"product:/accommodation/1/room/0"}, {"overnightEvidence":False},
                        {"statusLabels":["예약접수마감"]}, {"statusLabels":["예약불가"]}, {"statusLabels":["마감 임박"]},
                        {"detailAvailability":"restricted"}, {"detailAvailability":"conflict"},
                        {"statusLabels":["예약마감","예약가능"]}, {"statusLabels":["마감","판매중지"]},
                        {"stayEvidence":[{"nights":2}]}, {"ratePlanEvidence":[{}]}, {"occupancyScope":"room_type"},
                        {"title":"A 사이트 (A1-A6)"}, {"title":"(2박) A사이트 1호"}):
            with self.subTest(invalid=invalid):
                self.assertIsNone(booking_closed_label({**closed, **invalid}, DAY))

    def test_missing_registered_unit_needs_current_overnight_and_dated_sale_evidence(self):
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        missing_key = "product:" + MERCHANT + "/items/9000000003"
        records = {"product:" + ITEM: ["데크 1"], missing_key: ["데크 2"]}
        base = listing(PLACE + "/room", "room")
        base["occupancy_evidence"] = "verified"
        collector.configure_stays({}, {}, {COMPANY: records})
        proof = {"detailCheck": "verified", "detailOvernightUnit": True, "detailPriceAmount": 89000,
                 "detailStatusLabels": ["매진"]}
        for label in ("매진", "예약마감", "마감"):
            receipt = {**proof, "detailStatusLabels": [label]}
            with self.subTest(label=label), patch.object(collector._detail_reader, "read", return_value={missing_key: receipt}) as read:
                found = collector._recover_bound_rooms(COMPANY, base)["roomCards"][-1]
                self.assertTrue(found["detailOnlySource"] and found["saleConfirmed"] and found["reserved"])
                self.assertEqual(found["title"], "데크 2")
                self.assertIn("startDate=" + DAY.isoformat(), found["itemUrl"])
                read.assert_called_once()
        for change in ({"detailOvernightUnit": False}, {"detailCheck": "unverified"},
                       {"detailStatusLabels": []}, {"detailStatusLabels": ["예약마감", "휴장"]},
                       {"detailStatusLabels": ["매진", "예약가능"]}):
            with patch.object(collector._detail_reader, "read", return_value={missing_key: {**proof, **change}}):
                checked = collector._recover_bound_rooms(COMPANY, base)
                self.assertEqual(len(checked["roomCards"]), 1)
                self.assertIn("데크 2", checked["missingDetailChecks"])
                detail = checked["missingDetailChecks"]["데크 2"]
                if change.get("detailStatusLabels") == []:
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

    def test_missing_listing_can_verify_names_but_never_availability_or_revenue(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from openpyxl import Workbook
        from booking_manager import Manager
        from booking_store import entry_key
        from cloud.runner import execute
        from test_cloud import FakeBridge

        first = "데크 1 (성인2+아이2)"
        second = "데크 2"
        key = "product:" + ITEM
        other = "product:" + MERCHANT + "/items/20"

        class IdentityCollector(core.BrowserCollector):
            def __enter__(self):
                self._detail_reader.read = lambda *args, **kwargs: {
                    key: {"detailCheck": "verified", "detailOvernightUnit": True,
                          "detailStatusLabels": ["매진"], "detailPriceAmount": 99000},
                    other: {"detailCheck": "unverified"}}
                return self

            def _read_snapshot(self, url, **kwargs):
                return view([], url=PLACE + "/home", roomEvidenceFiltered=True, listingStable=False)

        with TemporaryDirectory() as tmp:
            wb = Workbook()
            wb.active.title = "DB"
            wb.active.append(["고유번호", "대분류", "중분류", "금액", "세분류1", "세분류2"])
            wb.active.append([COMPANY, "테스트", "캠핑", "", first, second])
            wb.save(Path(tmp) / core.DB_FILENAME)
            wb.close()
            mgr = Manager(tmp)
            entries, revision = mgr.store.entries()
            mgr.data["room_bindings"][entry_key(entries[0])] = {core.normalize_name(first): key, core.normalize_name(second): other}
            with patch.object(core, "BrowserCollector", IdentityCollector):
                _, job = execute(FakeBridge(), mgr, {"kind": "collect", "payload": {
                    "all": True, "revision": revision, "date": DAY.isoformat()}})
            row, = mgr.state()["entries"]
            result = row["result"]
            self.assertEqual(job["completed"], 1)
            self.assertEqual(row["room_match"]["matched"], 1)
            self.assertFalse(result["counting_eligible"] or result["identity_inventory_verified"])
            self.assertEqual((result["reserved"], result["total"], result["revenue"]), (None, None, None))
            check, failed = result["room_checks"]
            self.assertEqual(check["identity_item_key"], key)
            self.assertTrue(check["detail_only_source"])
            self.assertEqual((check["availability_state"], check["reserved"]), ("unknown", None))
            self.assertNotIn("observed_price_amount", check)
            self.assertIsNone(failed["identity_item_key"])
            sales = result["selected_day_sales"]
            self.assertEqual((sales["registered"], sales["reserved"], sales["available"], sales["unknown"],
                              sales["total"], sales["revenue"]), (2, 1, 0, 1, 2, None))
            self.assertEqual(sales["unknown_rooms"], [second])
            sold, = sales["rooms"]
            self.assertEqual((sold["room"], sold["item_key"]), (first, key))
            self.assertNotIn("observed_price_origin", sold)

    def test_complete_registered_closure_counts_as_an_operational_success(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from openpyxl import Workbook
        from booking_manager import Manager
        from cloud.runner import execute
        from test_cloud import FakeBridge
        from test_manager import FakeCollector
        from test_selected_day_sales import DAY as when, source

        rooms = ["햇빛동", "불빛동", "물빛동", "별빛동", "달빛동"]
        cards = [source(room, i, booked=i in (2, 4)) for i, room in enumerate(rooms)]
        for card in cards:
            if not card["reserved"]:
                card.update(availabilityState="unknown", availabilityEvidence=False)
        url = core.build_naver_room_url(COMPANY, when)
        proof = {"url": url, "date": when.isoformat(), "company_id": COMPANY, "merchant_path": "/booking/3/bizes/123"}

        class RosterCollector(FakeCollector):
            def get_snapshot(self, company):
                return url, {"url": url, "roomCards": cards, "listingStable": True, "occupancy_evidence": "verified",
                             "selectedSaleSource": proof, "checkin_date": when.isoformat()}

        with TemporaryDirectory() as tmp:
            wb = Workbook()
            wb.active.title = "DB"
            wb.active.append(["고유번호", "대분류", "중분류", "금액", *[f"세분류{i}" for i in range(len(rooms))]])
            wb.active.append([COMPANY, "공주", "히어위고", "", *rooms])
            wb.save(Path(tmp) / core.DB_FILENAME)
            wb.close()
            mgr = Manager(tmp)
            _, revision = mgr.store.entries()
            with patch.object(core, "BrowserCollector", RosterCollector):
                _, job = execute(FakeBridge(), mgr, {"kind": "collect", "payload": {
                    "all": True, "revision": revision, "date": when.isoformat()}})
            entry, = mgr.state()["entries"]
            result = entry["result"]
            self.assertEqual((job["normal"], job["issues"], result["status"], entry["review_kind"]), (1, 0, "정상", None))
            self.assertTrue(any("마감 미표시 기준 3개" in log["text"] for log in job["logs"]))
            self.assertEqual((result["matched"], result["missing"], result["occupancy_evidence"]), (2, 3, "unknown"))
            self.assertIn("3", result["source_status"])
            self.assertEqual(result["selected_day_sales"]["reserved"], 2)
            self.assertEqual(result["selected_day_sales"]["available"], 3)

    def test_all_new_units_require_independent_owner_listing_and_one_section(self):
        from booking_selected_sales import selected_day_sales
        snap = listing(PLACE + "/room", "room", occupancy_evidence="verified", checkin_date=DAY.isoformat())
        card = snap["roomCards"][0]
        card.update(title="데크 1", text="데크 1\n예약마감\n캠핑사이트, 기준 3인", statusLabels=["예약마감"],
                    availabilityState="closed", availabilityEvidence=False, reserved=True)
        snap["selectedSaleSource"] = core.selected_sale_source(snap, COMPANY, DAY, {}, set())
        self.assertIsNotNone(snap["selectedSaleSource"])
        rooms = ["판매종료된 옛이름"]
        f = selected_day_sales(rooms, snap, [], DAY, company_id=COMPANY)
        self.assertEqual((f["added"], f["total"], f["reserved"]), (1, 1, 1))
        self.assertIsNone(selected_day_sales(rooms, snap, [], DAY, company_id="99"))
        self.assertIsNone(selected_day_sales(rooms, snap, [], DAY, company_id=COMPANY, allow_new=False))
        self.assertIsNone(core.selected_sale_source({**snap, "selectedStayText": ""}, COMPANY, DAY, {}, set()))
        self.assertIsNone(core.selected_sale_source(snap, "99", DAY, {}, set()))
        self.assertIsNone(core.selected_sale_source(snap, COMPANY, DAY, {}, {MERCHANT}))
        loose_storefront = {**snap, "url": core.dated_listing_url(STORE, "storefront", DAY, 1),
                            "placeLinks": [PLACE + "/home"]}
        self.assertIsNone(core.selected_sale_source(loose_storefront, COMPANY, DAY, {}, set()))
        self.assertIsNotNone(core.selected_sale_source({**loose_storefront, "publishedBookingMerchants": [MERCHANT]},
                                                       COMPANY, DAY, {}, set()))

    def test_partial_listing_requires_verified_stay_bound_place_and_explicit_control(self):
        from booking_selected_sales import selected_day_sales
        base = listing(PLACE + "/room", "room", listingStable=False, occupancy_evidence="unknown",
                       occupancy_issue="예약 목록 미확인", checkin_date=DAY.isoformat())
        card = base["roomCards"][0]
        card.update(title="데크 1", text="데크 1\n예약마감\n캠핑사이트 · 1박", statusLabels=["예약 마감"],
                    availabilityEvidence=False, reserved=True)
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        collector.configure_stays({}, {}, {COMPANY: {card["itemKey"]: [card["title"]]}})
        checks = [{"room": card["title"], "matched": False, "source_url": card["itemUrl"],
                   "identity_item_key": None, "availability_state": "unknown", "price_source": "manual", "price_amount": 70000}]

        def tally(snapshot):
            source = collector._recover_bound_rooms(COMPANY, snapshot)
            return selected_day_sales(["데크 1", "데크 2"], source, checks, DAY)

        result = tally(base)
        self.assertEqual((result["registered"], result["total"], result["reserved"], result["revenue"]), (2, 1, 1, 70000))
        open_card = {**card, "statusLabels": [], "reserved": False, "availabilityEvidence": True}
        self.assertIsNone(tally({**base, "roomCards": [open_card]}))
        self.assertEqual(tally({**base, "roomCards": [{**open_card, "explicitBookingOpen": True}]})["available"], 1)
        for override in ({"selectedStayText": ""}, {"availabilityNotice": "closed"}, {"occupancy_issue": "예약 접수기간 미확인"},
                         {"roomEvidenceFiltered": False}, {"placeLinks": [PLACE + "99/home"]},
                         {"roomCards": [card, card]}, {"url": base["url"].replace(COMPANY, "12345")}):
            self.assertIsNone(tally({**base, **override}))
        collector.configure_stays({}, {}, {COMPANY: {card["itemKey"]: ["다른 객실"]}})
        self.assertIsNone(tally(base))

    def test_missing_listing_filters_owners_notices_and_unusable_detail(self):
        key = "product:" + ITEM
        intro = "product:/accommodation/" + COMPANY + "/room/0"
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        base = {"url": PLACE + "/home", "roomEvidenceFiltered": True,
                "occupancy_evidence": "unknown", "roomCards": [], "listingStable": False}
        for records, snapshot, rules in [
            ({COMPANY: {intro: ["자리1"]}}, base, {}),
            ({COMPANY: {key: ["자리1", "다른자리"]}}, base, {}),
            ({COMPANY: {key: ["자리1"]}, "99": {key: ["다른자리"]}}, base, {}),
            ({COMPANY: {key: ["자리1"]}}, {**base, "availabilityNotice": "cutoff"}, {}),
            ({COMPANY: {key: ["자리1"]}}, {**base, "url": PLACE + "99/home"}, {}),
            ({COMPANY: {key: ["자리1"]}}, {**base, "url": "https://outside.invalid"}, {}),
            ({COMPANY: {key: ["자리1"]}}, {**base, "url": STORE, "placeLinks": [PLACE + "99/home"]}, {}),
            ({COMPANY: {key: ["자리1"]}}, base, {COMPANY: {key: {"mode": "exclude"}}}),
        ]:
            collector.configure_stays({}, rules, records)
            with patch.object(collector._detail_reader, "read") as read:
                self.assertIs(collector._recover_bound_rooms(COMPANY, snapshot), snapshot)
                read.assert_not_called()

        collector.configure_stays({}, {}, {COMPANY: {key: ["자리1"]}})
        storefront = {**base, "url": STORE, "placeLinks": [PLACE + "/home"]}
        with patch.object(collector._detail_reader, "read", return_value={key: {"detailCheck": "verified", "detailOvernightUnit": True}}):
            verified = collector._recover_bound_rooms(COMPANY, storefront)
            self.assertEqual(verified["detailIdentityCount"], 1)
            self.assertFalse(verified["roomCards"])

    def test_timeout_recovery_only_on_own_place_and_blocked_status_stops(self):
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        key = "product:" + ITEM
        collector.configure_stays({}, {}, {COMPANY: {key: ["자리1"]}})
        collector._page = Mock()
        collector._page.url = PLACE + "/room"
        proof = {key: {"detailCheck": "verified", "detailOvernightUnit": True}}
        with patch.object(collector, "_read_dated_listing", side_effect=TimeoutError), \
                patch.object(collector._detail_reader, "read", return_value=proof):
            _, after = collector.recheck_snapshot(COMPANY)
            self.assertEqual(after["detailIdentityCount"], 1)
            self.assertFalse(after["roomCards"])
            self.assertEqual(after["occupancy_evidence"], "unknown")
            collector._page.url = "https://other.invalid"
            with self.assertRaises(TimeoutError):
                collector.refresh_snapshot(COMPANY)
        collector._page.goto.return_value.status = 403
        with patch.object(collector._detail_reader, "read") as read:
            with self.assertRaisesRegex(RuntimeError, "접근 제한"):
                collector.refresh_snapshot(COMPANY)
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

    def test_direct_dated_listing_for_registered_product_without_a_booked_or_open_label(self):
        from booking_selected_sales import selected_day_sales
        current = listing(STORE, "storefront")
        card, = current["roomCards"]
        card.update(text=card["title"] + "\n네이버페이\n캠핑사이트, 기준 2인\n최소 1박",
                    priceAmount=None, availabilityEvidence=False, reserved=False, statusLabels=[],
                    availabilityState="unknown")
        key = card["itemKey"]
        collector = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        collector.status_only = True
        collector.configure_stays({}, {}, {COMPANY: {key: [card["title"]]}}, {COMPANY: {key}})
        with patch.object(collector, "_read_snapshot", return_value=current) as read:
            _, snap = collector.get_snapshot(COMPANY)
        read.assert_called_once()
        self.assertFalse(snap.get("selectedSaleSource"))
        source = snap["registeredRosterSource"]
        self.assertEqual((source["url"], source["company_id"], source["date"]), (current["url"], COMPANY, DAY.isoformat()))
        self.assertEqual(core.status_snapshot(snap)["registeredRosterSource"], source)
        result = selected_day_sales([card["title"]], snap, [], DAY, company_id=COMPANY,
                                    bindings={core.normalize_name(card["title"]): key}, registered_roster=True)
        self.assertEqual((result["total"], result["reserved"], result["available"], result["revenue"]), (1, 0, 1, 0))
        self.assertEqual(result["rooms"][0]["status_basis"], "no_closure")
        self.assertIsNone(selected_day_sales([], snap, [], DAY, company_id=COMPANY, allow_new=True))
        for change in ({"availabilityNotice": "closed"}, {"availabilityNotice": "cutoff"},
                       {"listingStable": False}, {"placeLinks": [PLACE + "9/home"]}, {"roomCards": []},
                       {"selectedStayText": "11.18.(수) ~ 11.19.(목), 1박"}):
            collector._snapshots.clear()
            with self.subTest(change=change), patch.object(collector, "_read_snapshot", return_value={**current, **change}):
                _, rejected = collector.get_snapshot(COMPANY)
                self.assertNotIn("registeredRosterSource", rejected)
                self.assertIsNone(selected_day_sales([card["title"]], rejected, [], DAY, company_id=COMPANY,
                                                     registered_roster=True))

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
