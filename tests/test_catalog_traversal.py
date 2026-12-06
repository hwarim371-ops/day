import shutil
import unittest
from importlib.util import find_spec
from unittest.mock import Mock

from test_catalog_source import COMPANY, PATH, PLACE, STORE, BrowserCollector, card, page
from booking_catalog_source import parse_catalog


class CatalogTraversalTests(unittest.TestCase):
    def collector(self, pages, discovery=None):
        collector = BrowserCollector(None, [], False, 1, lambda _: None)
        collector._read_snapshot = Mock(return_value=discovery or {"url": PLACE, "bookingListingLinks": [STORE]})
        collector._read_base_catalog_page = Mock(side_effect=pages)
        return collector

    def test_dedicated_room_link_and_default_dates_are_only_merchant_discovery(self):
        current = page([card()], url=STORE+"/items")
        dated = page([], url=STORE+"?startDate=2026-12-06",
                     bookingListingLinks=[STORE+"/items?startDate=2026-12-06&tab=details"])
        collector = self.collector([dated,current])
        result = collector.get_base_catalog(COMPANY)
        self.assertTrue(result["inventory_complete"], result)
        self.assertEqual([c.args[0] for c in collector._read_base_catalog_page.call_args_list], [STORE,STORE+"/items"])
        self.assertEqual(result["source_url"], STORE+"/items")
        collector = self.collector([current], {"url":PLACE,"bookingListingLinks":[STORE+"/items?endDate=2026-12-07"]})
        self.assertTrue(collector.get_base_catalog(COMPANY)["verified"])
        self.assertEqual(collector._read_base_catalog_page.call_args.args[0], STORE+"/items")

    def test_only_individual_cards_survive_an_unproven_boundary(self):
        for kwargs in ({"catalogScope":False}, {"listingStable":False}, {"pendingListing":True}, {"catalogTotal":3}):
            result=self.collector([page([card()],**kwargs)]).get_base_catalog(COMPANY)
            self.assertTrue(result["verified"], result)
            self.assertFalse(result["inventory_complete"])
            self.assertIsNone(result["source_count"])
            self.assertIsNone(result["unresolved_count"])
            self.assertEqual(result["rooms"][0]["max_price"],80000)
            self.assertTrue(result["reason"])
        for kwargs in ({"catalogScrollUnsafe":True}, {"catalogUndated":False},{"catalogIncomplete":True},{"catalogTotal":0},
                       {"catalogNext":STORE+"/items?endDate=2026-12-07"}, {"url":STORE.replace(PATH,"/booking/3/bizes/666")}):
            result = self.collector([page([card()],catalogScope=False,**kwargs)]).get_base_catalog(COMPANY)
            self.assertFalse(result["verified"], result)
            self.assertEqual(result["rooms"],[])
        skipped = self.collector([page([card()],url=STORE+"?page=3")]).get_base_catalog(COMPANY)
        self.assertTrue(skipped["verified"])
        self.assertFalse(skipped["inventory_complete"])
        self.assertIsNone(skipped["source_count"])
        conflicting=[page([card()],catalogScope=False,catalogNext=STORE+"?page=2"),
                     page([card(2,"A-1")],url=STORE+"?page=2")]
        self.assertFalse(self.collector(conflicting).get_base_catalog(COMPANY)["verified"])

    def test_numbered_aliases_are_rooms_and_additional_rate_offers_are_unresolved(self):
        result = parse_catalog([page([card(1,"참좋은_잎새1(가온6)"),card(2,"참좋은_수풀1(라온2)"),
                                     card(3,"[연박특가] 참좋은_잎새1(가온6)")])], PATH, COMPANY)
        self.assertEqual([r["item_key"] for r in result["rooms"]],[card(1)["itemKey"],card(2)["itemKey"]])
        self.assertFalse(result["inventory_complete"])
        self.assertEqual(result["unresolved_count"],1)

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
    def test_mobile_scroller_and_room_more_link_read_all_pages(self):
        from playwright.sync_api import sync_playwright

        def site(i):
            return (f'<li style="height:180px"><a href="{STORE}/items/{i}"><h3>캠핑사이트 {i}번</h3></a>'
                    '<p>캠핑사이트, 기준 2인 (최대 4인)</p><p>데크, 4m x 6m, 최소 1박</p>'
                    '<span class="price">1박 기준 40,000~60,000원</span></li>')
        first='<h2>전체 사이트 4개</h2><ul style="height:200px;overflow:auto">'+site(1)+site(2)
        first+='<a href="?page=2">상품 더보기</a></ul>'
        second='<h2>전체 사이트 4개</h2><ul style="height:200px;overflow:auto">'+site(3)+site(4)+'</ul>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"),args=["--no-sandbox"])
            collector=BrowserCollector(None,[],False,1,lambda _: None)
            collector._page=browser.new_page()
            def serve(route):
                url=route.request.url
                body = first if url==STORE else second if url==STORE+"?page=2" else f'<a href="{STORE}">예약하기</a>'
                route.fulfill(content_type="text/html; charset=utf-8",body='<main>'+body+'</main>')
            collector._page.route("**/*",serve)
            collector._page.wait_for_timeout=lambda _:None
            result=collector.get_base_catalog(COMPANY)
            down=collector._page.locator('ul').evaluate("el=>el.scrollTop")
            browser.close()
        self.assertTrue(result["inventory_complete"],result)
        self.assertEqual(result["source_count"],4)
        self.assertEqual([r["max_price"] for r in result["rooms"]],[60000]*4)
        self.assertGreater(down, 0)
