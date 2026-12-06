import unittest
import shutil
from importlib.util import find_spec
from datetime import date
from pathlib import Path
import sys
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_detail import DetailReader, dated_item_url, detail_proof
from booking_pricing import nightly_price_check
from naver_room_booking_upgraded import BrowserCollector, status_snapshot

DAY = date(2026, 12, 31)
ID = "product:/booking/3/bizes/123/items/1"
URL = "https://m.booking.naver.com" + ID[8:] + "?startDate=2026-12-31&endDate=2027-01-01"
CARD = {"title": "A-1", "text": "A-1\n캠핑사이트, 기준 2인\n예약마감",
        "itemKey": ID, "itemUrl": URL, "schemaVersion": 3, "unitEvidence": True,
        "overnightEvidence": True, "statusLabels": ["예약마감"], "availabilityState": "closed"}
PERIOD = "12.31 ~ 01.01 1박"


def proof(text, statuses=(), **values):
    page = {"url": URL, "title": "A-1", "blocks": [{"text": text, "statuses": statuses}], **values}
    return detail_proof(page, CARD, DAY)


class DetailTest(unittest.TestCase):
    def test_status_only_detail_and_saved_source_contain_no_day_rate(self):
        source = {"url": URL, "title": CARD["title"], "blocks": [
            {"text": PERIOD + "\n1박 요금 70,000원", "statuses": ["예약 마감"]}]}
        self.assertEqual(detail_proof(source, CARD, DAY, status_only=True),
                         {"detailCheck": "verified", "detailStatusLabels": ["예약마감"]})
        raw = {**CARD, "text": "A-1\n예약마감 60,000 ~ 80,000원", "priceAmount": 80000,
               "stayMembers": [{**CARD, "text": "A-1\n예약마감 ₩70,000", "detailPriceAmount": 70000}]}
        saved = status_snapshot({"roomCards": [raw], "bodyText": "70,000원"})
        self.assertEqual(saved["roomCards"][0]["itemKey"], ID)
        self.assertEqual(saved["roomCards"][0]["statusLabels"], ["예약마감"])
        for field in ("60,000", "80,000", "70,000", "priceAmount", "detailPriceAmount", "bodyText"):
            self.assertNotIn(field, repr(saved))
        self.assertEqual(raw["priceAmount"], 80000)

    def test_unlabelled_dated_card_can_recover_its_status_from_a_booking_control(self):
        collector = BrowserCollector(DAY, ["예약마감"], False, 5, lambda _: None)
        collector.status_only = True
        card = {**CARD, "availabilityState": "unknown", "statusLabels": [], "availabilityEvidence": False}
        snapshot = {"roomCards": [card], "occupancy_evidence": "verified", "listingStable": True}
        for labels, expected in ((["예약가능"], "available"), (["예약마감"], "closed"), ([], "unknown")):
            source = {"url": URL, "title": "A-1", "blocks": [{"text": PERIOD + "\n1박 요금 999,000원", "statuses": labels}]}
            receipt = detail_proof(source, card, DAY, status_only=True)
            collector._detail_reader.read = Mock(return_value={ID: receipt})
            _, [matched] = collector.enrich_matched_details(snapshot, ["A-1"], [card], {})
            self.assertEqual(matched["availabilityState"], expected)
            self.assertNotIn("detailPriceAmount", matched)

    def test_date_amount_and_sale_need_same_product_and_selected_period(self):
        text = PERIOD + "\n객실 요금\n85,000원\n예약마감"
        result = proof(text, ["예약 마감"])
        self.assertEqual(result, {"detailCheck": "verified", "detailPriceAmount": 85000,
                                  "detailStatusLabels": ["예약마감"]})
        for wrong in [URL.replace("items/1", "items/2"), URL.replace("endDate=", "unused="),
                      URL.replace("m.booking.naver.com", "example.com"), URL.replace("2026-12-31", "2025-12-31")]:
            self.assertFalse(dated_item_url(wrong, ID, DAY))
            self.assertEqual(proof(text, url=wrong)["detailCheck"], "unverified")
        for start in ["12.30 ~ 01.01 1박", "2025.12.31 ~ 2026.01.01 1박", "01.01 ~ 12.31 1박",
                      "12.31 ~ 01.01 2박", "12.31 ~ 01.01 1박\n12.15부터 적용"]:
            self.assertEqual(proof(start + "\n1박 요금 85000원")["detailCheck"], "unverified")
        self.assertEqual(proof(text, title="B-1")["detailCheck"], "unverified")

    def test_ambiguous_quotes_and_generic_text_never_supply_price_or_sale(self):
        for line in ["추가 인원 50000원", "인원 추가\n60,000원", "요금 범위 50,000~80,000원",
                     "객실 요금 50,000원\n객실 요금 70,000원", "객실 요금\n50,000원\n~",
                     "쿠폰 할인 9000원", "최대 50000원", "객실 요금\n0원", "체크아웃 요금\n50000원"]:
            result = proof(PERIOD + "\n" + line + "\n예약완료")
            self.assertIsNone(result["detailPriceAmount"])
            self.assertEqual(result["detailStatusLabels"], [])

    def test_enrichment_confirms_dated_booking_close_and_refuses_conflicting_amounts(self):
        collector = BrowserCollector(DAY, ["예약마감"], False, 5, lambda _: None)
        quote = proof(PERIOD + "\n객실 요금 70000원", ["예약 마감"])
        collector._detail_reader.read = Mock(return_value={ID: quote})
        snapshot = {"roomCards": [CARD], "occupancy_evidence": "verified", "listingStable": True}
        enriched, matches = collector.enrich_matched_details(snapshot, ["A-1"], [CARD], {})
        self.assertEqual(nightly_price_check(matches[0], confirmed_room=True)["amount"], 70000)
        self.assertTrue(matches[0]["saleConfirmed"])
        self.assertNotIn("detailCheck", CARD)
        self.assertEqual(matches, enriched["roomCards"])
        listing_quote = {**CARD, "text": CARD["text"] + "\n60000원"}
        _, matches = collector.enrich_matched_details({**snapshot, "roomCards": [listing_quote]}, ["A-1"], [listing_quote], {})
        self.assertEqual(nightly_price_check(matches[0], confirmed_room=True), {"amount": None, "issue": "conflict"})
        collector._detail_reader.read.reset_mock()
        _, matches = collector.enrich_matched_details({**snapshot, "occupancy_evidence": "unknown"}, ["A-1"], [CARD], {})
        collector._detail_reader.read.assert_not_called()
        self.assertEqual(matches, [CARD])

    def test_partially_closed_inventory_requests_status_even_with_a_manual_price(self):
        collector = BrowserCollector(DAY, ["예약마감"], False, 5, lambda _: None)
        other = {**CARD, "title": "A-2", "itemKey": ID + "2", "statusLabels": ["예약가능"],
                 "availabilityState": "available"}
        cards = [CARD, other]
        quote = proof(PERIOD + "\n예약 완료", ["예약 완료"])
        collector._detail_reader.read = Mock(return_value={ID: quote})
        snapshot = {"roomCards": cards, "occupancy_evidence": "verified", "listingStable": True}
        _, matches = collector.enrich_matched_details(snapshot, ["A-1", "A-2"], cards, {"A-1", "A-2"})
        self.assertEqual(collector._detail_reader.read.call_args.args[1], [CARD])
        self.assertTrue(matches[0]["saleConfirmed"])
        self.assertEqual(matches[1], other)

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires local Chromium and Playwright")
    def test_rendered_detail_scopes_price_and_status_to_visible_product(self):
        from playwright.sync_api import sync_playwright
        from booking_detail import READ_DETAIL
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=shutil.which("chromium"), args=["--no-sandbox"])
            context = browser.new_context()
            page = context.new_page()
            heading = "<h1>A-1</h1>"
            period = "<button>12.31 ~ 01.01 1박</button>"
            quote = '<p>객실 요금</p><p>60,000원</p><span role="status">매진</span>'
            fixtures = [
                ("<main>" + heading + "<section>" + period + quote + '<nav><button>예약완료</button></nav></section></main>', 60000, ["매진"]),
                ("<main>" + heading + "</main><article><h2>B-2</h2>" + period + quote + "</article>", None, []),
                ("<main>" + heading + "<article><strong>B-2</strong>" + period + quote + "</article></main>", None, []),
                ("<main>" + heading + '<article><a href="/booking/3/bizes/123/items/2"><strong>B-2</strong></a>' + period + quote + "</article></main>", None, []),
                ("<main>" + heading + period + '<div style="opacity:0">' + quote + "</div></main>", None, []),
                ("<main>" + heading + period + '<div aria-hidden="true">' + quote + "</div></main>", None, []),
                (heading + '<section class="recommend">' + period + quote + "</section>", None, [])]
            for markup, expected_amount, expected_labels in fixtures:
                page.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=markup))
                page.goto(URL)
                value = page.evaluate(READ_DETAIL, CARD["title"])
                result = detail_proof(value, CARD, DAY) if value else {}
                self.assertEqual((result.get("detailPriceAmount"), result.get("detailStatusLabels", [])),
                                 (expected_amount, expected_labels))
                page.unroute("**/*")
            dynamic = ("<main>" + heading + period + '<div id="invoice"></div></main><script>'
                       + "setTimeout(() => {document.querySelector('#invoice').innerHTML = "
                       + repr(quote) + "}, 600);</script>")
            page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=dynamic))
            read = DetailReader().read(page.context, [CARD], DAY)[ID]
            self.assertEqual((read.get("detailPriceAmount"), read.get("detailStatusLabels")), (60000, ["매진"]))
            browser.close()

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires local Chromium and Playwright")
    def test_listing_booking_closure_badge_is_scoped_to_its_room(self):
        from playwright.sync_api import sync_playwright
        from naver_room_booking_upgraded import EXTRACT_SCRIPT
        with sync_playwright() as browser_api:
            browser = browser_api.chromium.launch(executable_path=shutil.which("chromium"), args=["--no-sandbox"])
            page = browser.new_page()
            badges = ["<span>마감</span>", "<span>예약 마감</span>", "<div class=coupon><span>마감</span></div>",
                      "<div><span>예약접수</span><span>마감</span></div>", "<div>마감 임박</div>"]
            page.set_content("".join(
                f'<article>{badge}<a href="{URL.replace("/items/1?",f"/items/{index}?")}"><strong>객실 {index}</strong></a>'
                f'<span>캠핑사이트, 기준 2인</span></article>' for index, badge in enumerate(badges)))
            cards = page.evaluate(EXTRACT_SCRIPT, {"statusKeys":["매진"]})["roomCards"]
            self.assertEqual([c["reserved"] for c in cards], [True, True, False, False, False])
            self.assertEqual(cards[3]["availabilityState"], "not_operating")
            browser.close()

    def test_cloud_collection_counts_closed_cards_without_requesting_prices(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import naver_room_booking_upgraded as core
        from booking_manager import Manager
        from cloud.runner import execute
        from test_cloud import FakeBridge
        from test_manager import fixture, FakeCollector

        class DatedCollector(BrowserCollector):
            def __enter__(self):
                self._detail_reader.read = Mock(side_effect=AssertionError("already closed on the selected listing"))
                return self

            def get_snapshot(self, company):
                url, snapshot = FakeCollector.get_snapshot(self, company)
                snapshot["checkin_date"] = self.checkin.isoformat()
                for index, card in enumerate(snapshot["roomCards"], 1):
                    identity = f"product:/booking/3/bizes/123/items/{index}"
                    closed = card["title"].startswith("A")
                    card.update(itemKey=identity, itemUrl=URL.replace("items/1?", f"items/{index}?"),
                                schemaVersion=3, unitEvidence=True, overnightEvidence=True,
                                availabilityState="closed" if closed else "available",
                                statusLabels=["예약마감"] if closed else [], reserved=closed)
                    if closed:
                        card["text"] = card["title"] + "\n캠핑사이트, 기준 2인\n예약마감"
                return url, snapshot

        with TemporaryDirectory() as temp:
            folder = Path(temp)
            fixture(folder)
            manager = Manager(folder)
            row = manager.state()["entries"][0]
            manager.store.meta["unit_prices"] = {row["key"]: {"A-1": 95000, "A-2": 65000}}
            db_before = manager.store.db.read_bytes()
            with patch.object(core, "BrowserCollector", DatedCollector):
                execute(FakeBridge(), manager, {"kind": "collect", "payload": {
                    "keys": [row["key"]], "revision": manager.store.entries()[1], "date": DAY.isoformat()}})
            observed = manager.state()["entries"][0]["result"]
            self.assertTrue(observed["counting_eligible"], observed["status"])
            self.assertEqual(observed["reserved"], 2)
            self.assertEqual(observed["revenue"], 160000)
            self.assertTrue(all(c["sale_confirmed"] and c["price_source"] == "manual"
                                and not c.get("observed_price_origin") for c in observed["room_checks"]))
            self.assertEqual(manager.store.db.read_bytes(), db_before)

    def test_cache_rechecks_failed_detail_once_and_does_not_reuse_another_title(self):
        context, reader = Mock(), DetailReader()
        page = context.new_page.return_value
        page.goto.return_value.status = 503
        for _ in range(3):
            self.assertEqual(reader.read(context, [CARD], DAY)[ID], {"detailCheck": "unavailable"})
        self.assertEqual(context.new_page.call_count, 2)
        renamed = {**CARD, "title": "A-2"}
        page.goto.return_value.status = 200
        page.wait_for_function.return_value.json_value.return_value = {"url": URL, "title": "A-2",
            "blocks": [{"text": PERIOD + "\n1박 요금 70000원", "statuses": []}]}
        self.assertEqual(reader.read(context, [renamed], DAY)[ID]["detailPriceAmount"], 70000)
        self.assertEqual(reader.read(context, [renamed, CARD], DAY)[ID], {"detailCheck": "unverified"})
        self.assertEqual(context.new_page.call_count, 3)
        another_day = date(2027, 1, 1)
        tomorrow = {**renamed, "itemUrl": URL.replace("endDate=2027-01-01", "endDate=2027-01-02")
                    .replace("startDate=2026-12-31", "startDate=2027-01-01")}
        self.assertEqual(reader.read(context, [tomorrow], another_day)[ID], {"detailCheck": "unverified"})
        self.assertEqual(context.new_page.call_count, 4)

    def test_budget_and_access_limit_leave_job_running_without_supplying_an_amount(self):
        context, reader = Mock(), DetailReader()
        reader.remaining_seconds = 0
        self.assertEqual(reader.read(context, [CARD], DAY)[ID], {"detailCheck": "deferred"})
        context.new_page.assert_not_called()
        reader.remaining_seconds = 60
        page = context.new_page.return_value
        page.goto.return_value.status = 429
        self.assertEqual(reader.read(context, [CARD], DAY)[ID], {"detailCheck": "blocked"})
        self.assertEqual(reader.read(context, [CARD], DAY)[ID], {"detailCheck": "blocked"})
        self.assertEqual(context.new_page.call_count, 1)
        reader = DetailReader()
        page.goto.return_value.status = 200
        page.wait_for_function.return_value.json_value.return_value = {"url": URL, "title": "A-1",
            "blocks": [{"text": PERIOD + "\n1박 요금 50,000원", "statuses": []}]}
        self.assertEqual(reader.read(context, [CARD, CARD], DAY)[ID]["detailPriceAmount"], 50000)
        reader.read(context, [CARD], DAY)
        self.assertEqual(context.new_page.call_count, 2)


if __name__ == "__main__":
    unittest.main()
