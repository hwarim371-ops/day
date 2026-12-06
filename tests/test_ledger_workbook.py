import sys
import unittest
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import naver_room_booking_upgraded as core
from booking_manager import Manager
from test_selected_day_report import DAY, entry


class LedgerWorkbookTests(unittest.TestCase):
    def test_official_estimates_and_missing_rates_survive_save_and_summary(self):
        day = date.fromisoformat(DAY)
        camp = core.DbEntry(2, "821297", "샘플", "데크", "50000", ["A1", "A2"])
        result = core.EntryResult(camp, 1, 2, 2, 2, 0, "정상", "", ["A1"], [], [],
                                  occupancy_evidence="verified")
        wb = Workbook()
        sheet = core.get_or_create_result_sheet(wb, camp.sheet_title)
        # An unmarked price-only row written by a historical standalone workbook.
        sheet.append([day - timedelta(days=1), 1, 2, 0.5, 50000])
        for booked, amount in ((1, None), (1, 74000), (0, 0)):
            with self.subTest(booked=booked, amount=amount):
                result.reserved_count = booked
                fact = {"reserved": booked, "total": 2, "revenue": amount, "price_basis": "ledger"}
                self.assertTrue(core.write_result_row(wb, result, day, reservation_fact=fact))
                save = BytesIO()
                wb.save(save)
                save.seek(0)
                wb.close()
                wb = load_workbook(save)
                sheet = wb[camp.sheet_title]
                old, current = core.read_result_history_from_ws(sheet)
                self.assertEqual(old["revenue"], 50000)
                self.assertNotIn("price_basis", old)
                self.assertEqual(current["reservation_fact"], fact)
                self.assertEqual((current["reserved"], current["total"], current["rate"], current["price"],
                                  current["revenue"], current["price_basis"]), (booked, 2, booked / 2, None, amount, "ledger"))
                core.write_status_sheet(wb, [camp])
                status = list(wb[core.STATUS_SHEET_NAME].values)[1]
                self.assertEqual(status[7:11], (booked, 2, booked / 2, amount))
                self.assertIsNone(status[5])
        wb.close()

    def test_partial_two_of_five_survives_excel_roundtrip_and_day_overview(self):
        checkin = date.fromisoformat(DAY)
        names = [f"사이트 {i}" for i in range(1, 6)]
        camp = core.DbEntry(2, "821297", "가야지", "사이트", "", names)
        result = core.EntryResult(camp, 2, 2, 5, 2, 3, "일부 매칭", "", names[:2], names[2:], [],
                                  occupancy_evidence="unknown")
        sale = {"date": DAY, "registered": 5, "total": 2, "reserved": 2, "available": 0, "added": 0,
                "price_basis": "ledger", "priced_reserved": 2, "revenue": 160000}
        wb = Workbook()
        self.assertTrue(core.write_result_row(wb, result, checkin, registered_sales=sale))
        stream = BytesIO()
        wb.save(stream)
        wb.close()
        stream.seek(0)
        wb = load_workbook(stream)
        ws = wb[camp.sheet_title]
        self.assertEqual([ws.cell(2,c).value for c in (2, 3, 4, 6)], [2, 5, .4, None])
        row, = core.read_result_history_from_ws(ws)
        fact = row["selected_day_sales"]
        self.assertEqual((fact["count_basis"], fact["unknown"], fact["available"]), ("registered_partial", 3, 0))
        core.write_status_sheet(wb, [camp])
        overview = list(wb[core.STATUS_SHEET_NAME].values)[1]
        self.assertEqual(overview[7:11], (2, 5, .4, None))
        self.assertEqual(overview[12], 160000)
        wb.close()

    def test_official_overview_counts_confirmed_rooms_but_ignores_day_quote(self):
        day = date.fromisoformat(DAY)
        ignored_quote = entry("42", 80000)
        ignored_quote["result"]["selected_day_sales"]["rooms"][0]["price_source"] = "selected_date"
        master_price = entry("43", 70000)
        archived = entry("44", 90000)
        archived["archived"] = True
        for camp in (ignored_quote, master_price, archived):
            camp.setdefault("archived", False)
            camp["price"] = "90000"
        manager = SimpleNamespace(state=lambda **_: {"entries": [ignored_quote, master_price, archived]})
        wb = Workbook()
        Manager._overview(manager, wb, day)
        _, unknown_amount, priced = list(wb[core.STATUS_SHEET_NAME].values)
        self.assertEqual(unknown_amount[4:10], (1, 3, 3, 1 / 3, None, None))
        self.assertEqual(priced[4:10], (1, 3, 3, 1 / 3, None, None))
        self.assertEqual((unknown_amount[12], priced[12]), (None, 70000))
        master_price["result"]["selected_day_sales"]["physical_scope_unknown"] = True
        Manager._overview(manager, wb, day)
        priced = list(wb[core.STATUS_SHEET_NAME].values)[2]
        self.assertEqual(priced[4:10], (1, None, 3, None, None, None))
        self.assertEqual(priced[12], 70000)
        wb.close()


if __name__ == "__main__":
    unittest.main()
