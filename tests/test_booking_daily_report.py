import copy
import sys
import tempfile
import unittest
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from booking_business import workbook_bytes
from booking_daily_report import add_daily_report


DAY = '2026-12-06'


def product(name, item, availability, price=None, day=DAY, **fields):
    path = f'/booking/3/bizes/12/items/{item}'
    checkout = date.fromisoformat(day) + timedelta(days=1)
    return dict(room=name, identity_item_key='product:'+path, matched=True, availability_state=availability,
                observed_price_amount=price, source_url=f'https://booking.naver.com{path}?startDate={day}&endDate={checkout}',
                **fields)


def section(title, rooms, checks, **result):
    return dict(sheet_title=title, key=title, major='야영장', company_id='00123', rooms=rooms,
                result=dict(date=DAY, checked_at=DAY+'T08:00:00', room_checks=checks, **result))


def rows(wb, name):
    header, *data = list(wb[name].values)
    return [dict(zip(header, row)) for row in data]


class BookingDailyReport(unittest.TestCase):
    def test_catalog_estimate_is_separate_from_dated_quote_and_payment(self):
        a = product('A1', 1, 'closed', None, price_amount=95000, price_source='catalog_high', sale_confirmed=True)
        b = product('A2', 2, 'available', 75000, price_amount=120000, price_source='catalog_high')
        entry = section('사이트', ['A1', 'A2'], [a, b], counting_eligible=True)
        wb = Workbook()
        add_daily_report(wb, {'entries': [entry]}, {})
        summary, = rows(wb, '당일 업체 집계')
        first, second = rows(wb, '당일 객실 근거')
        self.assertEqual(summary['예약 완료 예상매출(원)'], 95000)
        self.assertIsNone(summary['마감 상품 표시가 합계(원)'])
        self.assertIsNone(summary['결제 매출(원)'])
        self.assertEqual((first['당일 표시가(원)'], first['객실별 적용단가(원)'], first['예약 완료 예상매출(원)']),
                         (None, 95000, 95000))
        self.assertEqual((second['당일 표시가(원)'], second['객실별 적용단가(원)'], second['예약 완료 예상매출(원)']),
                         (75000, 120000, 0))
        a['sale_confirmed'] = False
        add_daily_report(wb, {'entries': [entry]}, {})
        self.assertIsNone(rows(wb, '당일 업체 집계')[0]['예약 완료 예상매출(원)'])

    def test_partial_prices_confirmations_and_type_inventory(self):
        entry = section('글램핑', ['A1', 'A2', 'B1', 'B2', 'C1'], [
            product('A1', 1, 'closed', 65000, sale_confirmed=True),
            product('A2', 2, 'closed', None, price_amount=200000, price_source='manual', sale_confirmed=False),
            product('B1', 3, 'available', 89000),
            product('B2', 4, 'closed', 50000, detail_availability='conflict'),
            product('C1', 5, 'unavailable')], occupancy_scope='room_type', counting_eligible=False)
        wb = Workbook()
        add_daily_report(wb, {'entries': [entry]}, {})
        summary, = rows(wb, '당일 업체 집계')
        self.assertEqual(summary['예약마감 표시'], 2)
        self.assertEqual(summary['예약가능 표시'], 1)
        self.assertEqual(summary['미확인·제한'], 2)
        self.assertAlmostEqual(summary['마감표시 비율'], 2/3)
        self.assertEqual(summary['마감 상품 표시가 합계(원)'], 65000)
        self.assertEqual(summary['예약 완료 판정 수'], 1)
        self.assertEqual(summary['관측 범위'], '일부 관측 3/5')
        self.assertIn('2개 중 1개', summary['금액 확인 범위'])
        self.assertEqual(summary['캠핑장·원장 분류'], '야영장 / 글램핑')
        self.assertIsNone(summary['실물 가동률'])
        self.assertIsNone(summary['결제 매출(원)'])
        details = rows(wb, '당일 객실 근거')
        self.assertIn('객실형', details[0]['집계·점검 사유'])
        self.assertIsNone(details[1]['당일 표시가(원)'])

    def test_dated_room_link_and_confirmed_booking(self):
        check = product('A1', 77, 'closed', sale_confirmed=True)
        entry = section('구역', ['A1'], [check])
        wb = Workbook()
        add_daily_report(wb, {'entries': [entry]}, {})
        self.assertEqual(rows(wb, '당일 객실 근거')[0]['예약 완료 판정'], '예약 완료')
        self.assertEqual(wb['당일 객실 근거']['M2'].hyperlink.target, check['source_url'])
        self.assertEqual(rows(wb, '당일 업체 집계')[0]['예약 완료 판정 수'], 1)

    def test_deduplicates_across_sections_skips_archived_and_rate_plans(self):
        a = section('구역1', ['사이트1', '2번', '2번[2박]', '묶음', '확정'], [
            product('사이트1', 1, 'closed', 100000), product('2번', 2, 'closed', 200000),
            product('2번[2박]', 3, 'closed', 250000), product('확정', 4, 'available', 80000)],
            excluded_group_offers={'묶음': '통대관'})
        b = section('구역2', ['별칭', '표준', '[특가]표준'],
                    [product('별칭', 1, 'closed', 100000), product('표준', 5, 'closed', 60000)],
                    duplicate_rate_plans={'[특가]표준': '표준'})
        archived = dict(copy.deepcopy(b), archived=True, sheet_title='보관')
        wb = Workbook()
        add_daily_report(wb, {'entries': [a,b,archived]}, {})
        summary, = rows(wb, '당일 업체 집계')
        self.assertEqual(summary['총 등록명'], 8)
        self.assertEqual(summary['명시 제외'], 6)
        self.assertEqual(summary['마감표시 비율'], .5)
        self.assertEqual(summary['마감 상품 표시가 합계(원)'], 60000)
        self.assertIsNone(summary['예약 완료 판정 수'])

    def test_no_observation_dates_identity_and_stale_or_prior_results(self):
        a = section('구역', ['A','B','C'], [product('A', 10, 'available', 88000, day='2026-12-05'),
                {**product('B', 11, 'available', 99000), 'identity_item_key': None},
                {**product('C', 12, 'closed', 99000), 'source_url': 'https://example.com/'}])
        prior = section('전날', ['D'], [])
        prior['result']['date'] = '2026-12-05'
        stale = section('수정', ['E'], [product('E', 13, 'closed', 45000)], stale=True)
        wb = Workbook()
        state = {'job': {'kind': 'collect', 'date': DAY}, 'entries': [a,prior,stale]}
        add_daily_report(wb, state, {})
        summary, = rows(wb, '당일 업체 집계')
        for col in ['마감표시 비율','마감 상품 표시가 합계(원)','예약가능 표시','예약마감 표시','결제 매출(원)']:
            self.assertIsNone(summary[col])
        self.assertEqual(summary['미확인·제한'],5)
        self.assertEqual(summary['관측 범위'],'관측 없음 0/5')
        self.assertTrue(all(not v['당일 표시가(원)'] for v in rows(wb, '당일 객실 근거')))

    def test_prior_parser_and_only_price_are_not_a_measured_zero(self):
        a = section('이전', ['A1'], [product('A1', 1, 'closed', 99000)], parser_version='old')
        a.update(review_recollection_attempted=True, review_recollection_pending=True)
        b = section('상세 확인', ['B1'], [{**product('B1', 2, 'available', 45000), 'matched': False}])
        wb = Workbook()
        add_daily_report(wb, {'entries': [a,b], 'parser_version':'current'}, {})
        summary, = rows(wb, '당일 업체 집계')
        self.assertIsNone(summary['마감 상품 표시가 합계(원)'])
        self.assertIsNone(summary['마감표시 비율'])
        first, second = rows(wb, '당일 객실 근거')
        self.assertIsNone(first['당일 표시가(원)'])
        self.assertEqual(second['공개 판매 표시'], '미확인')
        self.assertEqual(second['당일 표시가(원)'],45000)
        b['result']['room_checks'][0]['matched'] = True
        add_daily_report(wb, {'entries': [b]}, {})
        summary, = rows(wb, '당일 업체 집계')
        self.assertEqual(summary['마감 상품 표시가 합계(원)'],0)
        self.assertEqual(summary['마감표시 비율'],0)
        self.assertIsNone(summary['결제 매출(원)'])

    def test_real_export_preserves_user_tabs_and_replaces_derived_export(self):
        wb = Workbook()
        wb.active.title = '당일 업체 집계'
        wb.active['A1'] = '수기 보관'
        wb.create_sheet('입력')
        state = {'entries': [section('입력', ['=1+1'], [])], 'job': {'kind':'collect','date': DAY}}
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp)/'result.xlsx'
            wb.save(file)
            for _ in range(2):
                data = workbook_bytes(file, state, {})
                file.write_bytes(data)
                exported = load_workbook(BytesIO(data))
                self.assertEqual(exported['당일 업체 집계']['A1'].value, '수기 보관')
                self.assertEqual(exported['당일 업체 집계1']['A2'].value, DAY)
                self.assertEqual(exported['당일 객실 근거']['F2'].data_type, 's')
                self.assertEqual(exported['당일 객실 근거'].max_row, 2)
                self.assertNotIn('당일 업체 집계2', exported.sheetnames)
                exported.close()

if __name__ == '__main__':
    unittest.main()
