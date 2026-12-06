"""Undated inventory belongs to its merchant, not to a selected stay or an add-on."""
import shutil
import sys
import unittest
from datetime import date
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_catalog_source import CATALOG_DOM, _base_price, catalog_merchant, parse_catalog
from naver_room_booking_upgraded import BrowserCollector

COMPANY = "1234500"
PATH = "/booking/3/bizes/9876500"
STORE = "https://m.booking.naver.com" + PATH
PLACE = "https://m.place.naver.com/accommodation/" + COMPANY + "/room"


def card(item=1, title="A-1", price="1박 기준 60,000 ~ 80,000원", **extra):
    key = f"{PATH}/items/{item}"
    return {"itemUrl": "https://m.booking.naver.com" + key, "itemKey": "product:" + key, "title": title,
            "text": title + "\n캠핑사이트, 기준 2인\n최소 1박", "unitEvidence": True, "overnightEvidence": True,
            "schemaVersion": 3, "basePriceBlocks": [{"text": price}], **extra}


def page(cards, **extra):
    return {"url": STORE, "catalogUndated": True, "catalogScope": True, "catalogCards": cards, "catalogTotal": None,
            "listingStable": True, "placeLinks": [PLACE], **extra}


class CatalogSourceTests(unittest.TestCase):
    def test_currency_requires_a_whole_per_night_base_quote(self):
        for text, value in [("기본 1박 요금 21,000원", (21000,21000)), ("60,000원 ~ 80,000원 / 1박", (60000,80000)),
                            ("1박 기준 60,000 ~ 80,000원",(60000,80000)), ("60000원 - 80000원 (1박 기준)", (60000,80000))]:
            with self.subTest(text=text):
                self.assertEqual(_base_price([{"text": text}])[:2], value)
        for text in ("최저 60000원", "60000원부터", "1박 요금 60000원 ~", "30000원 / 인당", "추가 침대 요금 1박 21000원",
                     "최소 1박 21000원", "1박 70000원 → 60000원", "90,000 ~ 10,000원", "1박 6000,00원", "0원", "1박 0원",
                     "주중 1박 60,000원 주말 1박 80,000원", "30000원", "2박 요금 90000원"):
            with self.subTest(text=text):
                self.assertEqual(_base_price([{"text": text}]), (None,None,""))
        self.assertEqual(_base_price([{"text":"60,000 ~ 80,000원","nightly":True}])[:2], (60000,80000))
        self.assertEqual(_base_price([{"text":"1박 60,000원"},{"text":"1박 80,000원"}])[:2], (None,None))

    def test_inventory_and_rate_have_separate_confidence(self):
        result = parse_catalog([page([card(), card(2,"B-2","최저 40,000원")])],PATH,COMPANY)
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["rooms"][0]["min_price"],60000)
        self.assertEqual(result["rooms"][0]["max_price"],80000)
        self.assertIsNone(result["rooms"][1]["min_price"])
        self.assertEqual(result["source_url"], STORE)
        daypass = card(3,"바베큐장 오전권")
        self.assertEqual(len(parse_catalog([page([daypass, card()])],PATH,COMPANY)["rooms"]), 1)

    def test_wrong_merchant_dates_collisions_groups_and_partial_results_do_not_publish(self):
        for invalid in [page([card()],url=STORE+"?checkin=20261206"),
                        page([card()],url=STORE+"?foo=20261206"),page([card()],selectedStayText="12.06부터 12.07까지"),
                        page([card()],catalogUndated=False),page([card(itemUrl=STORE+"/items/1?startDate=2026-12-06")]),
                        page([card()],placeLinks=[PLACE.replace(COMPANY,"1234511")]),page([card()],placeLinks=[]),
                        page([card(2,"A 사이트 (A1-A6)")]),page([card(3,"객실 타입 A")]),page([card(4,"디럭스")]),
                        page([card(1,"A-1"),card(2,"A-1")]),page([card(),card(1,"B-2")]),page([card()],catalogTotal=2),
                        page([card()],catalogIncomplete=True),page([card()],listingStable=False),page([card()],catalogNext="button"),
                        page([card(itemUrl=STORE.replace("9876500","1112222")+"/items/1")])]:
            with self.subTest(case=invalid):
                self.assertFalse(parse_catalog([invalid],PATH,COMPANY)["verified"])
        self.assertTrue(parse_catalog([page([card()],placeLinks=[])],PATH,COMPANY,published=True)["verified"])
        for bad in (STORE + "?startDate=2026-12-06", STORE + "?page=2#stay", STORE.replace("naver.com","naver.site"),
                    STORE.replace("https","http"), STORE+"/items/1"):
            self.assertFalse(catalog_merchant(bad))

    def test_mixed_catalog_retains_individual_rates_and_suspends_inventory_changes(self):
        partial = parse_catalog([page([card(),card(2,"A 사이트 (A1-A6)"),card(3,"바베큐장 오전권")])],PATH,COMPANY)
        self.assertTrue(partial["verified"])
        self.assertFalse(partial["inventory_complete"])
        self.assertEqual((partial["source_count"],partial["unresolved_count"]), (2,1))
        self.assertEqual([(r["item_key"],r["max_price"]) for r in partial["rooms"]], [(card()["itemKey"],80000)])
        bad = parse_catalog([page([card(),card(2,"A 사이트 (A1-A6)"),card(3,"A 사이트 (A1-A6)")])],PATH,COMPANY)
        self.assertFalse(bad["verified"])
        self.assertEqual(bad["rooms"],[])

    def test_fresh_both_iterations_resolve_place_and_follow_every_page(self):
        collector = BrowserCollector(date(2032,1,1), [],False,1,lambda message:None)
        collector._read_snapshot = Mock(return_value={"url":PLACE,"bookingListingLinks":[STORE+"?startDate=2026-12-06"]})
        pages = [page([card()],catalogNext=STORE+"?page=2",catalogTotal=2),
                 page([card(2,"B-2")],url=STORE+"?page=2",catalogTotal=2)]
        collector._read_base_catalog_page = Mock(side_effect=pages + pages)
        for _ in range(2):
            result = collector.get_base_catalog(COMPANY)
            self.assertTrue(result["verified"], result)
            self.assertEqual([c["title"] for c in result["rooms"]], ["A-1","B-2"])
        self.assertEqual([c.args[0] for c in collector._read_base_catalog_page.call_args_list], [STORE, STORE+"?page=2"]*2)
        self.assertEqual(collector._read_snapshot.call_count,2)
        collector.configure_stays({}, {}, {"other":{card()["itemKey"]:[]}})
        self.assertFalse(collector.get_base_catalog(COMPANY)["verified"])
        self.assertEqual(collector._read_base_catalog_page.call_count,4)

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
    def test_merchant_pitch_cards_without_date_controls_or_price_metadata(self):
        from playwright.sync_api import sync_playwright
        biz="/booking/3/bizes/821297"
        origin="https://m.booking.naver.com" + biz
        owner="1586828588"
        titles=["*A구역/프리미엄 데크 1*텐트전용/애견O","*A구역/강자갈 2*울타리/애견O"]
        def site(i, title, amount):
            return (f'<a href="{origin}/items/{i}"><div>{title}</div><div>{amount} <span>Npay</span></div>'
                    '<div>기준4인(최대 5인)</div><div>사이트(7m x 10m, 데크, 주차장)</div></a>')
        html = ('<main><h1>가야지캠핑장</h1><div>' + site(4786815,titles[0],"60,000 ~ 80,000원")
                + site(4789543,titles[1],"60,000 ~ 70,000원") + '</div></main>')
        collector=BrowserCollector(None, [], False, 1, lambda text:None)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=shutil.which("chromium"),args=["--no-sandbox"])
            collector._page=browser.new_page()
            collector._page.route("**/*",lambda route: route.fulfill(content_type="text/html; charset=utf-8",body=html if route.request.url == origin
                                  else f'<main><a href="{origin}">예약하기</a></main>'))
            # Page navigation, extraction and merchant validation use the real collector; shorten only the scroll/settle delays.
            collector._page.wait_for_timeout=lambda ms:None
            result=collector.get_base_catalog(owner)
            html='<main><h1>가야지캠핑장</h1><div>'+site(4786815,titles[0],"60,000 ~ 80,000원")+'</div></main>'
            one=collector.get_base_catalog(owner)
            browser.close()
        self.assertTrue(one["verified"],one)
        self.assertEqual((one["source_count"],one["rooms"][0]["max_price"]),(1,80000))
        self.assertTrue(result["verified"],result)
        self.assertTrue(result["inventory_complete"])
        self.assertEqual([(r["title"],r["min_price"],r["max_price"]) for r in result["rooms"]],
                         [(titles[0],60000,80000),(titles[1],60000,70000)])
        self.assertTrue(all("날짜 미지정 객실 기본 표시가" in room["price_evidence"] for room in result["rooms"]))

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
    def test_real_reader_accepts_dated_merchant_home_with_separate_booking_calendar(self):
        from playwright.sync_api import sync_playwright
        from urllib.parse import urlsplit
        root = "https://m.booking.naver.com/booking/3/bizes/821297"
        day1 = "?startDate=2026-12-06&endDate=2026-12-07"
        day2 = "?startDate=2026-12-09&endDate=2026-12-10"
        def serve(route):
            url = route.request.url
            if url in (root+day1,root+day2):
                query = urlsplit(url).query
                card = f'<article><a href="{root}/items/4786815?{query}"><h3>*A구역/프리미엄 데크 1*텐트전용/애견O</h3>' \
                       '<div>60,000 ~ 80,000원 <span>Npay</span></div><div>기준4인(최대 5인), 사이트(7m x 10m, 데크)</div></a></article>'
                dates = '12.06 ~ 12.07' if url.endswith(day1) else '12.09 ~ 12.10'
                html = f'<header><button>{dates} 1박</button><a href="{root}/items?{query}&guests=2">예약하기</a></header><main>{card}</main>'
            else:
                html = f'<main><a href="{root+day1}">예약하기</a></main>'
            route.fulfill(content_type="text/html; charset=utf-8",body=html)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=shutil.which("chromium"),args=["--no-sandbox"])
            collector = BrowserCollector(None,[],False,1,lambda _:None)
            collector._page = browser.new_page()
            collector._page.route("**/*",serve)
            collector._page.wait_for_timeout=lambda _:None
            result=collector.get_base_catalog("1586828588")
            browser.close()
        self.assertTrue(result["inventory_complete"],result)
        self.assertEqual(result["showcase_urls"], [root+day1,root+day2])
        self.assertEqual(result["source_count"],1)
        self.assertEqual(result["rooms"][0]["max_price"],80000)

    @unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
    def test_rendered_catalog_excludes_extras_dated_state_and_recommendations(self):
        from playwright.sync_api import sync_playwright
        unit = ('<li><a href="'+STORE+'/items/1"><h3>A-1</h3></a><p>캠핑사이트, 기준 2인 · 최소 1박</p>'
                '<div><span>1박 기준</span> <span class="price">60,000 ~ 80,000원</span></div>'
                '<div class="option"><span class="price">추가 침대 10,000원</span></div></li>')
        def doc(markup):
            return '<main><h2>전체 객실 1개</h2><button>날짜 선택</button><ul>'+markup+'</ul></main>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"),args=["--no-sandbox"])
            p = browser.new_page()
            p.route("**/*", lambda route: route.fulfill(content_type="text/html",body=doc(unit)))
            p.goto(STORE)
            def parse(content):
                p.set_content(content)
                data=p.evaluate(CATALOG_DOM,False)
                return parse_catalog([{**data, "listingStable": True,"placeLinks":[PLACE]}],PATH,COMPANY), data
            result, data = parse(doc(unit)+'<aside>'+unit.replace("items/1","items/9")+'</aside>')
            self.assertTrue(result["verified"], data)
            self.assertEqual((result["rooms"][0]["min_price"],result["rooms"][0]["max_price"]), (60000,80000))
            for content in [doc(unit)+'<button>12.06 ~ 12.07 1박</button>', doc(unit)+'<input type="date" value="2026-12-06">',
                            doc(unit)+'<input type="hidden" name="startDate" value="2026-12-06">',
                            doc(unit.replace('</li>','<span>매진</span></li>')),doc(unit)+'<nav><button>다음 페이지</button></nav>']:
                self.assertFalse(parse(content)[0]["verified"])
            numbered = parse(doc(unit)+f'<nav><button aria-current="page">1</button><a href="{STORE}?page=2">2</a></nav>')[1]
            self.assertEqual(numbered["catalogNext"],STORE+"?page=2")
            for unsafe in ['<span class=price>21,000원부터</span>', '<div>추가 침대 <span class=price>21,000원</span></div>']:
                content = doc(unit.replace('<div><span>1박 기준</span> <span class="price">60,000 ~ 80,000원</span></div>',unsafe))
                record=parse(content)[0]["rooms"][0]
                self.assertIsNone(record["min_price"])
            browser.close()
