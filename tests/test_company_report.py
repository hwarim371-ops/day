import sys
import copy
import unittest
from pathlib import Path
from openpyxl import Workbook

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
from company_report import add_company_views


class CompanyReport(unittest.TestCase):
    def test_review_sheet_separates_observed_closure_and_price_gaps_for_both_schemas(self):
        day = "2026-12-31"
        checks = [dict(room="A1", matched=True, reserved=False, price_amount=60000, price_source="manual", sale_confirmed=False),
                  dict(room="A2", matched=True, reserved=True, price_amount=None, sale_confirmed=False)]
        base = dict(key="price", company_id="123", major="캠핑장", sheet_title="가격 점검", rooms=["A1", "A2"],
                    review_kind="source", review_reason_type="pricing",
                    result=dict(date=day, status="객실 금액 미확인 1개 · DB 금액 점검 필요", matched=2,
                                pricing_verified=False, counting_eligible=False, priced_rooms=1, room_checks=checks,
                                diagnosis={"bindings": {"a1": "product:/booking/3/bizes/456/items/789"}}))
        missing = dict(key="source", company_id="456", major="원본 점검", sheet_title="원본 점검", rooms=["=2+2"],
                       review_kind="source", result=dict(date=day, status="예약 상품 미확인", matched=0, priced_rooms=0,
                       counting_eligible=False, room_checks=[dict(room="=2+2", matched=False, reserved=None, price_amount=None)]))
        closed = dict(key="closed", company_id="789", major="마감 점검", sheet_title="마감 점검", rooms=["C1"],
                      review_kind="source", result=dict(date=day, status="예약마감 관측 · 실제 매진 미확인", matched=1,
                      counting_eligible=False, raw_observation={"closed": 1, "total": 1, "confirmed_sold": 0}))
        normal = dict(key="normal", company_id="000", major="정상", sheet_title="정상", rooms=[], result={"status": "정상"})
        for modern in (True, False):
            with self.subTest(modern=modern):
                price = copy.deepcopy(base)
                if not modern:
                    price.pop("review_reason_type")
                    for check in price["result"]["room_checks"]:
                        check.pop("sale_confirmed")
                wb = Workbook()
                add_company_views(wb, dict(entries=[price, missing, closed, normal, {**missing, "archived": True}], today=day), {})
                sheet = wb["점검 목록"]
                self.assertEqual(sheet.max_row, 4)
                row = list(sheet.values)[1]
                self.assertEqual(row[4:11], ("금액 확인", 2, 2, 1, 1, 0 if modern else "미확인", 1))
                self.assertEqual(row[11:13], ("A2", ""))
                self.assertIn("금액 미확인 객실", row[15])
                self.assertIn("checkin=20261231&checkout=20270101", sheet.cell(2, 17).hyperlink.target)
                self.assertIn("/booking/3/bizes/456/items/789?startDate=2026-12-31&endDate=2027-01-01", sheet.cell(2, 18).hyperlink.target)
                self.assertIn("현재 미검증", sheet.cell(1, 18).value)
                self.assertEqual(sheet.cell(3, 13).value, "=2+2")
                self.assertEqual(sheet.cell(3, 13).data_type, "s")
                self.assertEqual(sheet.cell(4, 9).value, 1)
                self.assertEqual(sheet.cell(4, 10).value, 0)
                wb.close()

    def test_review_sheet_preserves_user_sheet_and_rebuilds_only_generated_copy(self):
        wb = Workbook()
        wb.active.title = "점검 목록"
        wb.active["A1"] = "사용자 메모"
        entry = dict(key="saved", company_id="123", major="캠핑장", sheet_title="객실", rooms=["A1"],
                     review_recollection_pending=True, result={"status": "정상", "date": "2026-12-03"})
        state = dict(entries=[entry], today="2026-12-03")
        for _ in range(2):
            add_company_views(wb, state, {})
            self.assertEqual(len(wb.sheetnames), 5)
            self.assertEqual(wb["점검 목록"]["A1"].value, "사용자 메모")
            review = wb["점검 목록1"]
            self.assertEqual(review.cell(2, 14).value, "DB 저장 완료 · 재집계 대기")
            self.assertEqual(review.cell(2, 16).value, "수정 캠핑장 일괄 재집계")
        wb.close()

    def test_room_sheet_distinguishes_observed_price_manual_price_and_detail_failure(self):
        wb = Workbook()
        entry = dict(key="a", company_id="1", major="A", sheet_title="A", rooms=["U"],
                     result={"date": "2026-12-01", "status": "목록·상세 상태 충돌", "counting_eligible": False,
                             "room_checks": [dict(room="U", matched=True, price_amount=80000, price_source="manual",
                                                  observed_price_amount=70000, detail_check="verified",
                                                  detail_availability="conflict")]})
        add_company_views(wb, {"entries": [entry]}, {})
        row = list(wb["동별 단가"].values)[1]
        self.assertEqual(row[4:12], (80000, "2026-12-01", "미확인", None, "목록·상세 상태 불일치",
                                     70000, "DB 직접 입력", "상품·날짜 확인"))
        wb.close()

    def test_current_revenue_and_room_prices_use_verified_individual_checks(self):
        day = "2026-12-03"
        result = dict(date=day, status="정상", occupancy_evidence="verified", reserved=1, total=2,
                      reserved_rooms=["A1"], counting_eligible=True, pricing_verified=True, revenue=60000,
                      room_checks=[dict(room="A1", matched=True, reserved=True, price_amount=60000,
                                        price_source="manual"),
                                   dict(room="A2", matched=True, reserved=False, price_amount=90000,
                                        price_source="catalog_high")])
        adjustment = dict(result, assumed_closed=False)
        entry = dict(key="a", company_id="01", major="캠핑장", sheet_title="a", rooms=["A1", "A2"],
                     result=result, price_amount=999000, business_adjustment=adjustment)
        wb = Workbook()
        add_company_views(wb, dict(entries=[entry], today=day), {"a": [dict(result, business_adjustment=adjustment)]})
        current = list(wb["업체별 현황"].values)[1]
        self.assertEqual((current[10], current[15]), (60000, 60000))
        detail = list(wb["동별 단가"].values)[1:]
        self.assertEqual([(row[3], row[4], row[7]) for row in detail], [("A1", 60000, 60000), ("A2", 90000, 0)])
        wb.close()

    def test_pending_edit_excludes_latest_day_and_preserves_earlier_history(self):
        day = "2026-12-03"
        result = dict(date=day, status="정상", occupancy_evidence="verified", reserved=1, total=1,
                      counting_eligible=True, pricing_verified=True, revenue=60000)
        adjustment = dict(result, assumed_closed=False)
        entry = dict(key="a", company_id="01", major="캠핑장", sheet_title="a", rooms=["A1"],
                     result=result, price_amount=60000, business_adjustment=adjustment,
                     review_recollection_pending=True)
        previous = dict(result, date="2026-12-02", business_adjustment=dict(adjustment, date="2026-12-02"))
        history = {"a": [previous, dict(result, business_adjustment=adjustment)]}
        before = copy.deepcopy(history)
        wb = Workbook()
        add_company_views(wb, dict(entries=[entry], today=day), history)
        current = list(wb["업체별 현황"].values)[1]
        latest, earlier = list(wb["업체별 일별 추이"].values)[1:]
        for row in (current, latest):
            self.assertEqual(row[7:11], (None, None, None, None))
            self.assertIn("업체 합계 제외", row[17])
        self.assertEqual(earlier[7:11], (1, 1, 1, 60000))
        self.assertEqual(list(wb["동별 단가"].values)[1][6:8], ("재집계 대기", None))
        self.assertEqual(history, before)
        wb.close()

    def test_confirmed_closed_section_is_not_an_unknown_company_error(self):
        day = "2026-12-03"
        verified = dict(date=day, status="정상", occupancy_evidence="verified", reserved=1, total=2,
                        revenue=60000, counting_eligible=True, pricing_verified=True)
        closed = dict(date=day, status="미영업 확인", occupancy_evidence="closed", counting_eligible=False)
        entries = [dict(key=key, company_id="01", major="캠핑장", sheet_title=key, rooms=[],
                        result=r, business_adjustment=dict(r)) for key, r in [("a", verified), ("b", closed)]]
        wb = Workbook()
        add_company_views(wb, dict(entries=entries, today=day), {e["key"]: [e["result"]] for e in entries})
        for name in ("업체별 현황", "업체별 일별 추이"):
            row = list(wb[name].values)[1]
            self.assertEqual(row[7:11], (1, 2, .5, 60000))
            self.assertNotIn("업체 합계 제외", row[17])
        wb.close()

    def test_unverified_rows_do_not_add_to_occupancy_and_near_full_keeps_its_value(self):
        day = "2026-12-01"
        wb = Workbook()
        entries, histories = [], {}
        for key, evidence, booked, total in [("a","verified",1999,2000),("b","unknown",1,1),("c","closed",None,None)]:
            row = dict(date=day, status="정상", occupancy_evidence=evidence, reserved=booked, total=total,
                       revenue=1999 if evidence == "verified" else None)
            adjustment = dict(row)
            entries.append(dict(key=key, company_id="01", major="캠핑장", sheet_title=key, rooms=[],
                                result=row, price_amount=None, business_adjustment=adjustment))
            histories[key] = [dict(row, business_adjustment=adjustment)]
        add_company_views(wb, dict(entries=entries, today=day), histories)
        for name in ("업체별 현황", "업체별 일별 추이"):
            row = list(wb[name].rows)[1]
            self.assertEqual([c.value for c in row[5:10]], [1,3,None,None,None])
            self.assertEqual(row[17].value, "관측 1/3분류 · 미영업 확인 1 · 미확인 1 · 업체 합계 제외")
        section = list(wb["업체별 현황"].rows)[2]
        self.assertEqual(section[9].value, 1999/2000)
        self.assertEqual(section[9].number_format, '"100% 미만"')
        wb.close()

    def test_idempotent_grouping_and_unknowns(self):
        wb = Workbook()
        wb.active.title = "업체별 현황"
        wb.active["A1"] = "user owned"
        day = "2026-11-19"
        entries, history = [], {}
        for key, rooms, reserved, price in [("w",["여울"],1,480000),("o",["오름","채움"],0,None)]:
            result = dict(date=day,status="정상",reserved=reserved,total=len(rooms))
            revenue = price*reserved if price is not None else None
            a = dict(date=day,reserved=reserved,total=len(rooms),revenue=revenue,assumed_closed=False)
            entries.append(dict(key=key,company_id="01",major="업체",sheet_title=key,rooms=rooms,result=result,
                                price_amount=price,business_adjustment=a))
            history[key] = [dict(result, revenue=revenue,business_adjustment=a)]
        state = dict(entries=entries,today=day)
        for _ in range(2):
            add_company_views(wb,state,history)
            self.assertEqual(len(wb.sheetnames),5)
            self.assertEqual(wb.active["A1"].value,"user owned")
            row = list(wb["업체별 일별 추이"].values)[1]
            self.assertEqual(row[5:12],(2,2,None,None,None,None,0))
            self.assertIn("금액 미확인 1 · 업체 합계 제외", row[17])
            self.assertEqual(wb["동별 단가"].max_row,4)
        wb.close()
