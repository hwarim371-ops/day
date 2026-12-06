import copy
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_manager import fixture, FakeCollector
from booking_business import POLICY, assess, annotate_history, desk_history, recover_history_reviews, reviewed_histories, workbook_bytes
from booking_manager import Manager
from booking_store import entry_key
from openpyxl import load_workbook
from cloud.snapshot import pack, unpack
from cloud.runner import execute
import naver_room_booking_upgraded as core


def history(start=date(2026, 10, 19), count=28, weekday=8, weekend=4):
    return [{"date": (start + timedelta(days=i)).isoformat(), "total": 10,
             "reserved": weekend if (start + timedelta(days=i)).weekday() in (4, 5) else weekday,
             "price": "10000", "revenue": 10000 * (weekend if (start + timedelta(days=i)).weekday() in (4, 5) else weekday)}
            for i in range(count)]


class PolicyTests(unittest.TestCase):
    def test_desk_history_window_keeps_failure_and_omits_unobserved_dates(self):
        raw = {"date": "2026-12-01", "occupancy_evidence": "unknown", "counting_eligible": False,
               "raw_observation": {"closed": 2, "total": 2, "confirmed_sold": 0, "other": 99}}
        rows = {"cat": [{"date": day, "total": 2, "reserved": 0, "details": "not needed"}
                        for day in ("2026-12-06", "2026-11-22", "2026-11-23", "2026-12-01", "2026-12-07")] + [raw]}
        found = desk_history(rows, "2026-12-06")
        self.assertEqual((found["start"], found["manifest"]), ("2026-11-23", None))
        kept = found["historyByKey"]["cat"]
        self.assertEqual([r["date"] for r in kept], ["2026-11-23", "2026-12-01", "2026-12-06"])
        self.assertEqual(kept[1]["raw_observation"], {"closed": 2, "total": 2, "confirmed_sold": 0})
        self.assertNotIn("reserved", kept[1])
        self.assertNotIn("details", kept[2])
        self.assertEqual(desk_history(rows, "2024-02-29")["historyByKey"], {})
        with self.assertRaises(ValueError):
            desk_history(rows, "2026-02-29")

    def test_sunday_through_thursday_require_a_sustained_pattern(self):
        for offset in range(7):
            day = date(2026, 11, 15) + timedelta(days=offset)
            rows = history(start=day-timedelta(days=27), weekday=10)
            a = assess(rows, {"date": day.isoformat(), "reserved": 10, "total": 10, "revenue": 90000})
            self.assertEqual(a["assumed_closed"], offset < 5)
            self.assertEqual(a["revenue"], 0 if offset < 5 else 90000)
            self.assertEqual(a["rate"], None if offset < 5 else 1)
            self.assertEqual(a["total"], 0 if offset < 5 else 10)

    def test_full_weekday_alone_keeps_unknown_revenue(self):
        a = assess([], {"date": "2026-11-15", "reserved": 1, "total": 1, "revenue": None})
        self.assertEqual(a["reason"], "insufficient")
        self.assertFalse(a["sufficient"])
        self.assertFalse(a["assumed_closed"])
        self.assertIsNone(a["revenue"])

    def test_average_reversal_below_full_keeps_original(self):
        rows = history()
        before = copy.deepcopy(rows)
        a = assess(rows, rows[-1])
        self.assertEqual((a["weekday_days"], a["weekend_days"]), (20, 8))
        self.assertEqual((a["weekday_rate"], a["weekend_rate"]), (.8, .4))
        self.assertEqual(a["reason"], "unchanged")
        self.assertEqual(a["revenue"], 80000)
        self.assertEqual(rows, before)

    def test_only_full_weekday_average_and_nonfull_weekends_are_closed(self):
        for weekday, weekend, expected in [(10,8,True),(10,0,True),(10,10,False),(9,8,False),(8,4,False)]:
            rows = history(weekday=weekday, weekend=weekend)
            a = assess(rows, rows[-1])
            self.assertEqual(a["assumed_closed"], expected)
            self.assertEqual(a["revenue"], 0 if expected else rows[-1]["revenue"])

    def test_one_full_day_does_not_override_the_average(self):
        rows = history(weekday=8, weekend=6)
        current = {**rows[-1], "reserved":10, "revenue":100000}
        a = assess(rows,current)
        self.assertFalse(a["assumed_closed"])
        self.assertEqual(a["revenue"],100000)
        self.assertLess(a["weekday_rate"],1)

    def test_verified_weekday_sellout_stays_full_despite_legacy_pattern(self):
        rows = history(weekday=10)
        current = {**rows[-1], "occupancy_evidence": "verified"}
        a = assess(rows, current)
        self.assertEqual(a["weekday_rate"], 1)
        self.assertEqual(a["occupancy_evidence"], "verified")
        self.assertEqual(a["reason"], "unchanged")
        self.assertFalse(a["assumed_closed"])
        self.assertEqual((a["rate"], a["reserved"], a["total"], a["revenue"]), (1, 10, 10, 100000))

    def test_explicit_closure_and_unknown_do_not_enter_weighted_sample(self):
        current = {"date": "2026-11-15", "reserved": 3, "total": 10, "revenue": 30000,
                   "occupancy_evidence": "verified"}
        closed = {**current, "date": "2026-11-12", "reserved": 10, "occupancy_evidence": "closed"}
        unknown = {**current, "date": "2026-11-13", "reserved": 10, "occupancy_evidence": "unknown"}
        previous = {**current, "date": closed["date"]}
        points = annotate_history([previous, closed, unknown, current])
        self.assertEqual([row["date"] for row in points], [closed["date"], unknown["date"], current["date"]])
        for point, reason in zip(points, ("observed_closed", "observation_unknown")):
            self.assertEqual(point["business_adjustment"]["reason"], reason)
            self.assertFalse(point["business_adjustment"]["assumed_closed"])
            for field in ("rate", "revenue", "reserved", "total"):
                self.assertIsNone(point[field])
                self.assertIsNone(point["business_adjustment"][field])
        a = points[-1]["business_adjustment"]
        self.assertEqual((a["weekday_days"], a["weekend_days"]), (1, 0))
        self.assertEqual(a["weekday_rate"], .3)
        self.assertIsNone(a["weekend_rate"])

    def test_latest_unknown_excludes_previous_success_without_mutating_records(self):
        current = {**history()[-1], "occupancy_evidence": "verified"}
        rows = [current, {**current, "occupancy_evidence": "unknown"}]
        before = copy.deepcopy(rows)
        point, = annotate_history(rows)
        self.assertEqual(point["occupancy_evidence"], "unknown")
        self.assertIsNone(point["business_adjustment"]["rate"])
        self.assertIsNone(point["revenue"])
        self.assertEqual(rows, before)

    def test_verification_failure_and_saved_edits_exclude_plausible_old_counts(self):
        verified = {**history()[-1], "occupancy_evidence": "verified"}
        for change, reason in [({"counting_eligible": False}, "verification_required"),
                               ({"pricing_verified": False}, "verification_required"),
                               ({"review_recollection_pending": True}, "recollection_pending")]:
            with self.subTest(change=change):
                current = {**verified, **change}
                point, = annotate_history([verified, current])
                self.assertIsNone(point["reserved"])
                self.assertIsNone(point["revenue"])
                assessment = point["business_adjustment"]
                self.assertEqual(assessment["reason"], reason)
                self.assertEqual(assessment["weekday_days"], 0)
                self.assertIsNone(assessment["rate"])

    def test_reviewed_history_masks_failed_latest_day_but_retains_prior_dates(self):
        rows = history(count=2)
        original = copy.deepcopy(rows)
        entry = {"key": "camp", "result": {**rows[-1], "status": "수집 오류",
                 "occupancy_evidence": "unknown", "counting_eligible": False}}
        values = reviewed_histories({"camp": rows}, [entry])["camp"]
        self.assertEqual(values[0]["reserved"], rows[0]["reserved"])
        self.assertIsNone(values[-1]["reserved"])
        self.assertIsNone(values[-1]["business_adjustment"]["revenue"])
        self.assertEqual(rows, original)

    def test_rounded_100_percent_is_not_exactly_full(self):
        rows = history(weekday=10)
        for row in rows:
            row.update(total=10000, reserved=10000 if date.fromisoformat(row["date"]).weekday() not in (4,5) else 8000)
        rows[0]["reserved"] -= 1
        a = assess(rows,rows[-1])
        self.assertEqual(round(a["weekday_rate"]*100,1),100)
        self.assertFalse(a["assumed_closed"])

    def test_missing_weekends_never_imply_zero_percent(self):
        rows = [r for r in history(weekday=10) if date.fromisoformat(r["date"]).weekday() not in (4,5)]
        a = assess(rows,rows[-1])
        self.assertIsNone(a["weekend_rate"])
        self.assertFalse(a["assumed_closed"])

    def test_equal_or_lower_is_not_closed(self):
        for weekday in (4, 2):
            rows = history(weekday=weekday)
            a = assess(rows, rows[-1])
            self.assertEqual(a["reason"], "unchanged")
            self.assertEqual(a["revenue"], rows[-1]["revenue"])

    def test_weekend_stays_open_when_averages_reverse(self):
        rows = history()
        a = assess(rows, rows[-2])
        self.assertEqual(a["reason"], "weekend")
        self.assertEqual(a["total"], 10)

    def test_requires_both_sample_minima(self):
        for count in (1, 7, 13):
            rows = history(count=count)
            rows[-1]["date"] = "2026-11-15"
            self.assertFalse(assess(rows, rows[-1])["sufficient"])
        rows = history(count=14)
        self.assertTrue(assess(rows, rows[-1])["sufficient"])

    def test_window_excludes_old_and_future_dates(self):
        current = history()[-1]
        rows = history(start=date(2026, 1, 1)) + history(start=date(2026, 11, 16))
        a = assess(rows, current)
        self.assertEqual((a["weekday_days"], a["weekend_days"]), (1, 0))
        self.assertEqual(a["reason"], "insufficient")

    def test_dedup_current_wins_and_invalid_counts_ignored(self):
        current = {"date":"2026-11-15", "reserved":2, "total":10, "revenue":None}
        rows = [{**current, "reserved":10}, {**current, "date":"2026-02-30"},
                {**current, "date":"2026-11-14", "reserved":11},
                {**current, "date":"2026-11-13", "reserved":True}]
        a = assess(rows, current)
        self.assertEqual(a["weekday_days"], 1)
        self.assertEqual(a["weekend_days"], 0)
        self.assertEqual(a["weekday_rate"], .2)
        self.assertIsNone(a["revenue"])

    def test_invalid_current_excluded(self):
        for change in ({"total":0}, {"reserved":11}, {"reserved":True}, {"date":"2026-02-30"}):
            self.assertIsNone(assess([], {**history()[-1], **change}))

    def test_historical_assessments_do_not_use_future_data(self):
        rows = history(weekday=10)
        points = annotate_history(rows)
        self.assertEqual(points[0]["business_adjustment"]["reason"], "insufficient")
        self.assertEqual(points[-1]["business_adjustment"]["reason"], "weekday_average_full")
        self.assertEqual(points[0]["reserved"], 10)
        self.assertEqual(points[-1]["revenue"], 100000)

    def test_average_is_room_day_weighted(self):
        rows = history(weekday=4, weekend=4)
        rows[0].update(total=100, reserved=90)
        a = assess(rows, rows[-1])
        self.assertAlmostEqual(a["weekday_rate"], (90+19*4)/(100+19*10))
        self.assertFalse(a["assumed_closed"])


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.manager = Manager(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def test_refresh_job_counts_successful_checks_separately_from_available_adjustments(self):
        day = "2026-12-03"
        latest = {"date": day}
        previous = {"date": "2026-12-02"}
        adjustment = {"date": day, "assumed_closed": True}
        def row(result, adjusted=None, archived=False):
            return {"result": result, "business_adjustment": adjusted, "archived": archived}
        bridge = Mock()
        bridge.call.return_value = {"stopRequested": False}
        for rows, expected in [
            ([row(None), row(previous), row(latest)], (3, 1, 0, 3, 0)),
            ([row(latest, adjustment), row(previous), row(latest), row(latest, adjustment, archived=True)], (3, 2, 1, 2, 1)),
            ([], (0, 0, 0, 0, 0)),
        ]:
            with self.subTest(expected=expected), patch.object(self.manager, "state",
                    return_value={"revision": "saved", "entries": rows}):
                result, job = execute(bridge, self.manager, {"kind": "business-refresh",
                                                            "payload": {"date": day, "revision": "saved"}})
                reviewed, dated, available, missing, closed = expected
                self.assertEqual(result, {"date": day, "normal": available, "assumed_closed": closed, "reviewed": reviewed,
                    "selected_date_results": dated, "available_adjustments": available, "missing_adjustments": missing})
                self.assertEqual((job["state"], job["completed"], job["total"], job["normal"], job["issues"]),
                                 ("completed", reviewed, reviewed, available, 0))
                self.assertIn(f"보정 자료 있음 {available}건, 없음 {missing}건", job["message"])
                self.assertEqual(job["logs"][0]["text"], job["message"])

    def test_cache_loads_workbook_once_and_returns_independent_values(self):
        from booking_store import load_workbook as loader
        with patch("booking_store.load_workbook", wraps=loader) as load:
            histories = self.manager.store.histories()
            first = load.call_count
            self.manager.store.histories()
            self.assertEqual(load.call_count, first)
        key = next(iter(histories))
        histories[key].clear()
        self.assertTrue(self.manager.store.history(key))

    def test_excel_appends_fields_and_keeps_original_cells(self):
        state = self.manager.state()
        before = self.manager.store.result.read_bytes()
        data = workbook_bytes(self.manager.store.result, state, self.manager.store.histories())
        self.assertEqual(before, self.manager.store.result.read_bytes())
        original = load_workbook(io.BytesIO(before))
        exported = load_workbook(io.BytesIO(data))
        try:
            for row in range(1, 3):
                self.assertEqual([original.active.cell(row,col).value for col in range(1,7)],
                                 [exported.active.cell(row,col).value for col in range(1,7)])
            self.assertEqual(exported.active.cell(1,7).value, "보정 가동률")
            self.assertEqual(exported.active.cell(2,9).value, "주말 · 원본 유지")
        finally:
            original.close()
            exported.close()

    def test_snapshot_round_trip_and_metadata(self):
        bundle = pack(self.manager)
        with ZipFile(io.BytesIO(bundle)) as z:
            state = json.loads(z.read("state.json"))
            records = json.loads(z.read("history.json"))
            self.assertEqual(state["business_policy"], POLICY)
            self.assertEqual(records[state["entries"][0]["key"]][0]["business_adjustment"]["reason"], "weekend")
        with tempfile.TemporaryDirectory() as temp:
            unpack(bundle, temp)
            restored = Manager(temp)
            self.assertEqual(restored.store.histories(), self.manager.store.histories())

    def test_snapshot_history_masks_pending_and_failed_latest_date_after_reload(self):
        from booking_store import fingerprint
        from room_classifier import PARSER_VERSION
        entry = self.manager.store.entries()[0][0]
        key = entry_key(entry)
        original = self.manager.store.history(key)
        for pending in (True, False):
            with self.subTest(pending=pending):
                self.manager.data["results"][key] = {**original[0], "fingerprint": fingerprint(entry),
                    "parser_version": PARSER_VERSION, "rules_revision": self.manager.rules_revision(entry.company_id),
                    "checked_at": "2026-12-03T09:00:00", "status": "정상" if pending else "수집 오류",
                    "occupancy_evidence": "verified" if pending else "unknown",
                    "counting_eligible": pending, "pricing_verified": pending}
                self.manager.store.meta["review_recollection_pending"] = {key: "saved-edit"} if pending else {}
                bundle = pack(self.manager)
                with ZipFile(io.BytesIO(bundle)) as archive:
                    row, = json.loads(archive.read("history.json"))[key]
                    self.assertIsNone(row["reserved"])
                    self.assertIsNone(row["revenue"])
                self.assertEqual(self.manager.store.history(key), original)
                with tempfile.TemporaryDirectory() as directory:
                    unpack(bundle, directory)
                    restored = Manager(directory)
                    self.assertEqual(restored.store.history(key), original)
                    history = reviewed_histories(restored.store.histories(), restored.state()["entries"])
                    self.assertIsNone(history[key][0]["reserved"])

    def test_failed_recheck_survives_next_day_roundtrip_until_same_date_verified_retry(self):
        entry = self.manager.store.entries()[0][0]
        key = entry_key(entry)
        original, = self.manager.store.history(key)
        day = original["date"]
        failed = {"date": day, "occupancy_evidence": "unknown", "status": "금액 미확인",
                  "counting_eligible": False}
        self.manager._record_observation(key, failed)
        self.manager._record_observation(key, {**failed, "date": "2026-08-02"})
        bundle = pack(self.manager)
        with tempfile.TemporaryDirectory() as folder:
            unpack(bundle, folder)
            restored = Manager(folder)
            self.assertEqual(restored.store.history(key), [original])
            self.assertEqual([p["rate"] for p in restored.histories()[key]], [None, None])
            with ZipFile(io.BytesIO(pack(restored))) as archive:
                first, second = json.loads(archive.read("history.json"))[key]
                self.assertIsNone(first["revenue"])
                self.assertEqual(second["date"], "2026-08-02")
                wb = load_workbook(io.BytesIO(archive.read("result.xlsx")))
                sheet = wb[entry.sheet_title]
                columns = {cell.value: cell.column for cell in sheet[1]}
                self.assertEqual(sheet.cell(2, 2).value, 1)
                self.assertIsNone(sheet.cell(2, columns["보정 가동률"]).value)
                wb.close()
            restored._record_observation(key, {**original, "status": "정상", "occupancy_evidence": "verified",
                                               "counting_eligible": True, "pricing_verified": True})
            first, second = restored.histories()[key]
            self.assertEqual(first["revenue"], original["revenue"])
            self.assertIsNone(second["revenue"])

    def test_legacy_failures_only_imported_from_latest_fully_attributed_job(self):
        day = "2026-12-03"
        labels = {"캠핑 / A": "a", "캠핑 / B": "b"}
        job = {"kind": "collect", "date": day, "state": "issues", "result_saved": True,
               "completed": 2, "total": 2, "issues": 1, "logs": [
                   {"text": "객실 변경 자동 판별 v2.14.1 · 객실명/비객실 구분"},
                   {"text": "1/2 캠핑 / A: 마감 1/1, 매칭 1/1 · 실제 매진 미확인"},
                   {"text": "2/2 캠핑 / B: 마감 0/0, 매칭 0/1 · 예약 원본 미확인"},
                   {"text": "자동 재점검 캠핑 / A: 마감 0/1, 매칭 1/1 · 정상"}]}
        self.assertEqual(set(recover_history_reviews([job], labels)), {"b"})
        for change in ({"issues": 0}, {"state": "failed"}, {"result_saved": False},
                       {"logs": job["logs"][:-2]}, {"completed": 1}, {"logs": job["logs"][1:]}):
            with self.subTest(change=change):
                self.assertEqual(recover_history_reviews([{**job, **change}, job], labels), {})

    def test_current_invalid_result_cannot_get_closed_assumption(self):
        state = self.manager.state()
        entry = self.manager.store.entries()[0][0]
        key = entry_key(entry)
        from booking_store import fingerprint
        from room_classifier import PARSER_VERSION
        self.manager.data["results"][key] = {"status":"정상", "date":"2026-11-15", "reserved":2,
            "total":2, "fingerprint":fingerprint(entry), "parser_version":PARSER_VERSION,
            "occupancy_evidence":"verified", "pricing_verified":True, "counting_eligible":True, "revenue":100000,
            "rules_revision":self.manager.rules_revision(entry.company_id)}
        with patch.object(self.manager.store, "histories", return_value={key:history(weekday=10)}):
            self.assertFalse(self.manager.state()["entries"][0]["business_adjustment"]["assumed_closed"])
            self.manager.data["results"][key]["status"] = "확인 필요"
            self.assertIsNone(self.manager.state()["entries"][0]["business_adjustment"])
            self.manager.data["results"][key]["status"] = "정상"
            self.manager.data["results"][key]["superseded"] = True
            self.assertIsNone(self.manager.state()["entries"][0]["business_adjustment"])

    def test_export_pending_edit_removes_derived_totals_but_preserves_original_cells(self):
        state = self.manager.state()
        entry = state["entries"][0]
        histories = self.manager.store.histories()
        record = histories[entry["key"]][0]
        entry.update(result={**record, "status": "정상"}, review_recollection_pending=True)
        before = self.manager.store.result.read_bytes()
        exported = load_workbook(io.BytesIO(workbook_bytes(self.manager.store.result, state, histories)))
        original = load_workbook(io.BytesIO(before))
        try:
            sheet = exported[entry["sheet_title"]]
            self.assertEqual([sheet.cell(2, col).value for col in range(1, 7)],
                             [original[entry["sheet_title"]].cell(2, col).value for col in range(1, 7)])
            self.assertIsNone(sheet.cell(2, 7).value)
            self.assertIsNone(sheet.cell(2, 8).value)
            self.assertEqual(sheet.cell(2, 9).value, "DB 수정 저장 · 재집계 대기")
            self.assertEqual(self.manager.store.result.read_bytes(), before)
        finally:
            exported.close()
            original.close()

    def test_export_matches_both_overview_layouts_by_heading(self):
        e = self.manager.store.entries()[0][0]
        day = date(2026, 8, 1)
        state = self.manager.state()
        state["entries"][0]["business_adjustment"] = assess([], {
            "date": day.isoformat(), "reserved": 1, "total": 2, "revenue": 50000})
        for heading, row in [
            (["업체번호", "대분류", "중분류", "체크인"], [e.company_id, e.major, e.sheet_title, day]),
            (["상태", "DB행", "고유인덱스", "대분류", "중분류", "금액", "최근일자"],
             ["정상", 2, e.company_id, e.major, e.sheet_title, 50000, day]),
        ]:
            wb = load_workbook(self.manager.store.result)
            if core.STATUS_SHEET_NAME in wb.sheetnames:
                del wb[core.STATUS_SHEET_NAME]
            ws = wb.create_sheet(core.STATUS_SHEET_NAME)
            ws.append(heading); ws.append(row)
            ws.cell(1, 13, "사용자 메모"); ws.cell(2, 13, "보존")
            wb.save(self.manager.store.result)
            wb.close()
            exported = load_workbook(io.BytesIO(workbook_bytes(self.manager.store.result, state, self.manager.store.histories())))
            try:
                ws = exported[core.STATUS_SHEET_NAME]
                columns = {cell.value: cell.column for cell in ws[1]}
                self.assertEqual(ws.cell(2, columns["보정 예상매출"]).value, 50000)
                self.assertEqual(ws.cell(2, columns["사용자 메모"]).value, "보존")
            finally:
                exported.close()

    def test_export_recalculates_legacy_adjustments_from_raw_records(self):
        entry = self.manager.store.entries()[0][0]
        wb = load_workbook(self.manager.store.result)
        ws = wb[entry.sheet_title]
        ws.delete_rows(1,ws.max_row)
        ws.append(['일자','예약','전체','비율','금액','추정매출','보정가동률','보정매출','사유'])
        for row in history():
            ws.append([date.fromisoformat(row['date']),row['reserved'],row['total'],row['reserved']/row['total'],
                       10000,row['revenue'],None,0,'평균 역전'])
        wb.save(self.manager.store.result)
        wb.close()
        state = self.manager.state()
        exported = load_workbook(io.BytesIO(workbook_bytes(self.manager.store.result,state,self.manager.store.histories())))
        try:
            last = exported[entry.sheet_title].max_row
            self.assertEqual(exported[entry.sheet_title].cell(last,6).value,80000)
            self.assertEqual(exported[entry.sheet_title].cell(last,8).value,80000)
            self.assertEqual(exported[entry.sheet_title].cell(last,9).value,'보정 없음')
        finally:
            exported.close()

    def test_export_preserves_observation_evidence_beside_legacy_report_fields(self):
        entry = self.manager.store.entries()[0][0]
        key = entry_key(entry)
        day = date(2026, 11, 15)
        wb = load_workbook(self.manager.store.result)
        ws = wb[entry.sheet_title]
        ws.delete_rows(1, ws.max_row)
        ws.append(["일자", "예약", "전체", "비율", "금액", "추정매출",
                   "보정가동률", "보정매출", "사유", "관측근거"])
        ws.append([day, None, None, None, None, None, 1, 100000, "이전 보고서", "closed"])
        wb.save(self.manager.store.result)
        wb.close()
        histories = {key: annotate_history([{"date": day.isoformat(), "occupancy_evidence": "closed"}])}
        exported = load_workbook(io.BytesIO(workbook_bytes(self.manager.store.result, self.manager.state(), histories)))
        try:
            ws = exported[entry.sheet_title]
            self.assertEqual(ws["G1"].value, "보정 가동률")
            self.assertIsNone(ws["G2"].value)
            self.assertIsNone(ws["H2"].value)
            self.assertEqual(ws["I2"].value, "미영업 확인")
            self.assertEqual((ws["J1"].value, ws["J2"].value), ("관측근거", "closed"))
            self.assertEqual(ws["K1"].value, "평일 평균(28일)")
        finally:
            exported.close()


if __name__ == "__main__":
    unittest.main()
