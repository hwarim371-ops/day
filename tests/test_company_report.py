import sys
import copy
import unittest
from pathlib import Path
from openpyxl import Workbook

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
from company_report import add_company_views


class CompanyReport(unittest.TestCase):
    def test_current_revenue_and_room_prices_use_verified_individual_checks(self):
        day = "2026-12-03"
        result = dict(date=day, status="정상", occupancy_evidence="verified", reserved=1, total=2,
                      reserved_rooms=["A1"], counting_eligible=True, pricing_verified=True, revenue=60000,
                      room_checks=[dict(room="A1", matched=True, reserved=True, price_amount=60000,
                                        price_source="selected_date"),
                                   dict(room="A2", matched=True, reserved=False, price_amount=90000,
                                        price_source="selected_date")])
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
            self.assertEqual(len(wb.sheetnames),4)
            self.assertEqual(wb.active["A1"].value,"user owned")
            row = list(wb["업체별 일별 추이"].values)[1]
            self.assertEqual(row[5:12],(2,2,None,None,None,None,0))
            self.assertIn("금액 미확인 1 · 업체 합계 제외", row[17])
            self.assertEqual(wb["동별 단가"].max_row,4)
        wb.close()
