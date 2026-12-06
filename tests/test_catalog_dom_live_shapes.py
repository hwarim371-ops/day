import shutil
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from booking_catalog_source import CATALOG_DOM, parse_catalog


MERCHANT = "/booking/3/bizes/821297"
ORIGIN = "https://m.booking.naver.com" + MERCHANT


def item(i, title, amount, details):
    return (f'<li><a href="{ORIGIN}/items/{i}"><div>{title}</div>'
            f'<div><strong>{amount}</strong> <span>Npay</span></div>'
            f'<div>{details}</div><div>별점 <strong>4.83</strong> 리뷰 21</div></a></li>')


@unittest.skipUnless(shutil.which("chromium") and find_spec("playwright"), "requires Chromium")
class MerchantCatalogCards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.driver = sync_playwright().start()
        cls.addClassCleanup(cls.driver.stop)
        cls.browser = cls.driver.chromium.launch(executable_path=shutil.which("chromium"), args=["--no-sandbox"])
        cls.addClassCleanup(cls.browser.close)
        cls.page = cls.browser.new_page()
        cls.page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<main></main>"))
        cls.page.goto(ORIGIN)

    def snapshot(self, rooms, controls=""):
        self.page.set_content(f'<main><h1>캠핑장</h1>{controls}<ul>{rooms}</ul></main>')
        return self.page.evaluate(CATALOG_DOM, False)

    def test_pitch_card_range_with_reviews_and_accommodation_card_without_dimensions(self):
        pitch = item(101, "*A구역/프리미엄 데크 1*텐트전용/애견O", "60,000 ~ 80,000원",
                     "기준4인(최대 5인), 사이트(7m x 10m, 데크, 주차장)")
        second = item(102, "*A구역/강자갈 2*울타리/애견O", "60,000 ~ 70,000원",
                      "기준4인(최대 5인), 사이트(9m x 10m, 강돌, 텐트 앞 주차)")
        glamping = item(103, "클라우드_가온3", "79,000원", "글램핑, 기준 2인 (최대 3인)<br>최소 1박")
        snap = self.snapshot(pitch + second + glamping, '<button role="tab" aria-selected="true">전체 (3)</button>')
        self.assertTrue(snap["catalogUndated"], snap)
        self.assertEqual(snap["catalogDateReason"], "")
        result = parse_catalog([{**snap, "listingStable": True}], MERCHANT, "1586828588", published=True)
        self.assertTrue(result["verified"], result)
        self.assertEqual([(r["title"], r["max_price"]) for r in result["rooms"]], [
            ("*A구역/프리미엄 데크 1*텐트전용/애견O", 80000),
            ("*A구역/강자갈 2*울타리/애견O", 70000), ("클라우드_가온3", 79000)])
        single = self.snapshot(glamping)
        self.assertTrue(single["catalogScope"])
        self.assertTrue(single["catalogCards"][0]["physicalSite"])
        photo_first = glamping.replace("<li>", f'<li><a href="{ORIGIN}/items/103"><img alt="객실 사진"></a>')
        self.assertEqual(self.snapshot(photo_first)["catalogCards"][0]["title"], "클라우드_가온3")

    def test_selected_dates_stock_and_filters_still_block_even_with_ratings(self):
        pitch = item(101, "A-1", "60,000 ~ 80,000원", "캠핑사이트, 기준 2인 (최대 4인)<br>데크, 4m x 6m, 최소 1박")
        for control in ('<input name="checkin" type="date" value="2026-12-06">',
                        '<input name="startDate" type="hidden" value="20261206">',
                        '<button>12.06 ~ 12.07 1박</button>'):
            self.assertFalse(self.snapshot(pitch, control)["catalogUndated"])
        filtered = self.snapshot(pitch, '<button role="tab" aria-selected="true">남은 객실</button>')
        self.assertIn("필터", filtered["catalogDateReason"])
        with_stock = self.snapshot(pitch.replace("별점", "<span>예약마감</span>별점"))
        self.assertIn("마감", with_stock["catalogDateReason"])

    def test_separate_booking_panel_can_show_dates_on_the_merchant_introduction(self):
        pitch = item(101, "*A구역/강자갈 2*울타리/애견O", "60,000 ~ 70,000원", "기준4인(최대 5인), 사이트(9m x 10m, 데크)")
        dates = '<button>12.06 ~ 12.07 1박</button>'
        target = f'<a href="{ORIGIN}/items?guests=2&startDate=2026-12-06&endDate=2026-12-07">예약하기</a>'
        panel = '<header>'+dates+target+'</header>'
        data = self.snapshot(pitch, panel)
        self.assertFalse(data["catalogUndated"])
        self.assertTrue(data["catalogShowcase"])
        for rooms, controls in [(pitch,dates), (pitch,'<header>'+dates+'</header>'),
                                (pitch.replace("별점", "<span>마감</span>별점"),panel),
                                (pitch,panel+'<button role="tab" aria-selected="true">재고 있음</button>')]:
            self.assertFalse(self.snapshot(rooms,controls)["catalogShowcase"])

    def test_unrelated_more_button_and_loading_are_distinct_from_an_inventory_page(self):
        glamping = item(103, "클라우드_가온3", "79,000원", "글램핑, 기준 2인 (최대 3인)<br>최소 1박")
        regular = self.snapshot(glamping, '<section><h2>이용안내</h2><button>더보기</button></section>')
        self.assertFalse(regular["catalogIncomplete"])
        self.assertEqual(regular["catalogNext"], "")
        more = self.snapshot(glamping, '<button>상품 더보기</button>')
        self.assertEqual(more["catalogNext"], "button")
        self.assertFalse(more["catalogLoading"])
        loading = self.snapshot(glamping, '<div aria-busy="true">상품 불러오는 중</div>')
        self.assertTrue(loading["catalogLoading"])
