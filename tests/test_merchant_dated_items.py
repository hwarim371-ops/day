"""The merchant home is a catalog. Only its dated /items list supplies daily booking statuses."""
from datetime import date
from importlib.util import find_spec
import shutil
import unittest
from unittest.mock import patch

from test_room_stays import WORDS
import naver_room_booking_upgraded as core


DAY = date(2026, 12, 6)
COMPANY = "1586828588"
MERCHANT = "/booking/3/bizes/821297"
HOME = "https://m.booking.naver.com" + MERCHANT
ITEMS = HOME + "/items?endDate=2026-12-07&guests=2&startDate=2026-12-06"
UNIT = MERCHANT + "/items/4786815"
KEY = "product:" + UNIT
TITLE = "*A구역/프리미엄 데크 1*텐트전용/애견O"


def page(url=ITEMS, item=None):
    row = {"title": TITLE, "text": TITLE + "\n예약마감", "itemKey": KEY, "itemUrl": "https://m.booking.naver.com" + UNIT,
           "unitEvidence": True, "overnightEvidence": True, "schemaVersion": 3, "statusLabels": ["예약마감"],
           "availabilityEvidence": False, "reserved": True}
    return {"url": url, "roomEvidenceFiltered": True, "strictRoomCards": True, "listingStable": True,
            "roomCards": [{**row, **(item or {})}], "selectedStayText": "12.6.(일) ~ 12.7.(월), 1박"}


def collector():
    c = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
    c.configure_stays({}, {}, {COMPANY: {KEY: [TITLE]}}, {COMPANY: {KEY}})
    return c


class MerchantDatedItems(unittest.TestCase):
    def test_catalog_bound_product_requests_the_same_merchant_dated_inventory(self):
        c = collector()
        with patch.object(c, "_read_snapshot", return_value=page()) as read:
            url, observed = c.get_snapshot(COMPANY)
        read.assert_called_once_with(ITEMS)
        self.assertEqual((url, observed["occupancy_evidence"]), (ITEMS, "verified"))
        card = observed["roomCards"][0]
        self.assertEqual((card["itemKey"], card["saleConfirmed"]), (KEY, True))
        self.assertEqual(card["listingItemUrl"], "https://m.booking.naver.com" + UNIT)
        self.assertTrue(core.dated_item_url(card["itemUrl"], KEY, DAY))

    def test_items_redirecting_to_catalog_or_another_guest_filter_never_counts(self):
        c = collector()
        fallback = {"url": core.build_naver_room_url(COMPANY, DAY), "listingStable": False,
                    "roomEvidenceFiltered": True, "availabilityNotice":"cutoff", "roomCards": []}
        for url in (ITEMS.replace("/items?", "?"), ITEMS.replace("guests=2", "guests=3"),
                    ITEMS.replace("guests=2&", ""), ITEMS + "&availableOnly=true", ITEMS.replace("12-06","12-05")):
            with self.subTest(url=url), patch.object(c, "_read_snapshot", side_effect=[page(url), fallback]) as read:
                _, observed = c.refresh_snapshot(COMPANY)
                self.assertEqual(observed["occupancy_evidence"], "unknown")
                self.assertEqual(read.call_args_list[0].args, (ITEMS,))
        for changes in ({"itemUrl": HOME + "/items/4786815?startDate=2026-12-01&endDate=2026-12-02"},
                        {"itemUrl": HOME + "/items/4786815?guests=3&startDate=2026-12-06&endDate=2026-12-07"}):
            with self.subTest(changes=changes), patch.object(c,"_read_snapshot",side_effect=[page(item=changes), fallback]):
                self.assertEqual(c.refresh_snapshot(COMPANY)[1]["occupancy_evidence"], "unknown")

    def test_place_preview_without_open_or_closed_status_cannot_replace_rejected_inventory(self):
        c = collector()
        primary = core.build_naver_room_url(COMPANY, DAY)
        current_link = HOME + "/items/4786815?startDate=2026-12-06&endDate=2026-12-07"
        fallback = page(primary, {"itemUrl": current_link, "statusLabels": [], "reserved": False,
                                  "priceAmount": 80000, "availabilityEvidence": True})
        with patch.object(c, "_read_snapshot", side_effect=[page(ITEMS.replace("/items?","?")), fallback]):
            _, observed = c.get_snapshot(COMPANY)
        self.assertEqual(observed["roomCards"][0]["availabilityState"], "unknown")
        self.assertFalse(observed["roomCards"][0]["saleConfirmed"])

    def test_empty_own_place_discovers_its_booking_tab_and_verifies_unbound_items(self):
        own = "https://m.place.naver.com/accommodation/" + COMPANY
        booking = core.dated_listing_url(own + "/booking", "booking", DAY, 1)
        primary = core.build_naver_room_url(COMPANY, DAY)
        empty = {"url": own + "/home", "roomEvidenceFiltered": True, "roomCards": []}
        official = {**empty, "url": booking, "bookingListingLinks": [HOME]}
        for backlink, state in ((own + "/home", "verified"), (own + "9/home", "unknown")):
            c = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
            current = {**page(), "placeLinks": [backlink]}
            with self.subTest(backlink=backlink), patch.object(c, "_read_snapshot", side_effect=[empty, official, current]) as read:
                _, observed = c.get_snapshot(COMPANY)
            self.assertEqual(observed["occupancy_evidence"], state)
            self.assertEqual([call.args[0] for call in read.call_args_list], [primary, booking, ITEMS])
        for budget, tab, count in ((0, official, 1), (90, {**official,"url":own+"9/booking"}, 2)):
            c = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
            c._alternate_seconds = budget
            with patch.object(c,"_read_snapshot",side_effect=[empty,tab]) as read:
                self.assertEqual(c.get_snapshot(COMPANY)[1]["occupancy_evidence"], "unknown")
                self.assertEqual(read.call_count, count)
        c = core.BrowserCollector(DAY, WORDS, False, 5, lambda _: None)
        with patch.object(c, "_read_snapshot", side_effect=[empty, RuntimeError("네이버 접근 제한")]) as read:
            with self.assertRaisesRegex(RuntimeError, "접근 제한"):
                c.get_snapshot(COMPANY)
            self.assertEqual(read.call_count,2)

    def test_revalidated_merchant_with_replacement_ids_reuses_its_current_dated_read(self):
        c = collector()
        own = "https://m.place.naver.com/accommodation/" + COMPANY
        new_path = MERCHANT + "/items/8888"
        current = {**page(item={"itemKey":"product:" + new_path, "itemUrl":"https://m.booking.naver.com" + new_path,
                                "title":"새 사이트 B-1"}), "placeLinks":[own + "/home"]}
        primary = core.build_naver_room_url(COMPANY,DAY)
        booking = core.dated_listing_url(own + "/booking","booking",DAY,1)
        empty = {"url":own + "/home", "roomEvidenceFiltered":True, "roomCards":[]}
        fresh_link = {**empty, "url":booking, "bookingListingLinks":[HOME]}
        with patch.object(c,"_read_snapshot",side_effect=[current,empty,fresh_link]) as read:
            url, observed = c.get_snapshot(COMPANY)
        self.assertEqual([call.args[0] for call in read.call_args_list],[ITEMS,primary,booking])
        self.assertEqual((url, observed["occupancy_evidence"], observed["roomCards"][0]["saleConfirmed"]), (ITEMS,"verified",True))

    def test_shared_merchant_cards_cannot_be_published_as_both_branches_from_place_tab(self):
        c = collector()
        other = KEY.rsplit("/", 1)[0] + "/999"
        c.configure_stays({}, {}, {COMPANY: {KEY:[TITLE]}, "2000001234": {other:["다른 캠핑장 1호"]}})
        current = page(core.build_naver_room_url(COMPANY,DAY), {
            "itemUrl":"https://m.booking.naver.com" + UNIT + "?startDate=2026-12-06&endDate=2026-12-07"})
        second = dict(current["roomCards"][0], itemKey=other, title="다른 캠핑장 1호",
                      itemUrl=current["roomCards"][0]["itemUrl"].replace("4786815","999"))
        current["roomCards"].append(second)
        with patch.object(c, "_read_snapshot", return_value=current) as read:
            _, observed = c.get_snapshot(COMPANY)
        self.assertEqual(observed["occupancy_evidence"], "unknown")
        self.assertNotIn("selectedSaleSource", observed)
        read.assert_called_once()

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
    def test_mobile_div_cards_with_plain_product_names_age_and_day_status(self):
        from playwright.sync_api import sync_playwright
        from urllib.parse import urlsplit
        markup = ('<main><button>12.6.(일) ~ 12.7.(월), 1박</button>'
                  '<div class="productcard"><a href="/booking/3/bizes/821297/items/4786815"><img alt="객실 사진"></a>'
                  f'<div>{TITLE}</div><span>예약마감</span><div>기준4인(최대 5인), 사이트(7m x 10m, 데크, 주차장)</div></div>'
                  '<div class="productcard"><a href="/booking/3/bizes/821297/items/2"><div>A구역/강자갈 2</div>'
                  '<strong>70,000원</strong><span>예약 가능</span><div>기준 2인, 사이트(8m x 10m)</div></a></div></main>')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=["--no-sandbox"])
            pg = browser.new_page()
            pg.route("**/*", lambda route:route.fulfill(body=markup,content_type="text/html; charset=utf-8"))
            pg.goto(ITEMS)
            raw = pg.evaluate(core.EXTRACT_SCRIPT, {"statusKeys": WORDS})
            browser.close()
        raw["listingStable"] = True
        c = collector()
        with patch.object(c, "_read_snapshot", return_value=raw):
            url, selected = c.get_snapshot(COMPANY)
        self.assertEqual(urlsplit(url).path, MERCHANT + "/items", [(r["title"],r["itemUrl"],r["overnightEvidence"]) for r in raw["roomCards"]] + [raw["selectedStayText"],selected.get("occupancy_issue")])
        self.assertEqual([(r["title"],r["availabilityState"],r["saleConfirmed"]) for r in selected["roomCards"]],
                         [(TITLE, "closed",True),("A구역/강자갈 2","available",False)])

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires local Chromium and Playwright")
    def test_status_only_uses_booking_control_independently_of_displayed_amount(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=["--no-sandbox"])
            pg = browser.new_page()
            pg.route("**/*", lambda route: route.fulfill(body="<main></main>", content_type="text/html; charset=utf-8"))
            pg.goto(ITEMS)
            for amount in ("", "999,000원", "60,000~80,000원"):
                for label, expected in (("", False), ("<button>예약하기</button>", True),
                                        ("<button disabled>예약하기</button>", False), ("예약마감", False)):
                    pg.set_content(f'<article><a href="{MERCHANT}/items/987"><strong>A-1</strong></a>'
                                   f'<p>캠핑사이트, 기준 2인</p><span>{amount}</span><div>{label}</div></article>')
                    raw = pg.evaluate(core.EXTRACT_SCRIPT, {"statusKeys": WORDS, "statusOnly": True})["roomCards"][0]
                    self.assertEqual(raw["availabilityEvidence"], expected, (amount, label))
                    self.assertEqual(raw["reserved"], label == "예약마감")
                    self.assertNotIn("priceAmount", raw)
            browser.close()
