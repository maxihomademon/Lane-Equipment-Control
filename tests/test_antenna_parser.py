"""Проверка сопоставления транзакций, антенн, ГРНЗ и классификаторов."""

import unittest
from datetime import datetime

from app.antenna_report import parse_log_window, summarize_rows


class AntennaParserTests(unittest.TestCase):
    def test_full_transaction_is_matched(self):
        text = "\n".join(
            [
                "2026-07-21 10:00:00,000 | TRACE | antenna | Start validation for OBU with LID: A1 and PAN: 123456 from entry_antenna",
                "2026-07-21 10:00:01,000 | TRACE | antenna | Start validation for OBU with LID: B1 and PAN: 123456 from payment_antenna",
                "2026-07-21 10:00:02,000 | TRACE | driveway.engine.stop_and_go.vehicle_queue_manager | a vehicle (uuid: 11111111-1111-1111-1111-111111111111) was pre classified (classification data:  class: 4  marginal class: 0)",
                "2026-07-21 10:00:03,000 | TRACE | driveway.engine.stop_and_go.vehicle_queue_manager | a vehicle (11111111-1111-1111-1111-111111111111) was post classified in EXIT zone (classification data:  class: 4  marginal class: 0)",
                '2026-07-21 10:00:04,000 | TRACE | driveway.database.requests.write_vehicle_plate_request | grnz_query_str=\'INSERT INTO grnz VALUES ("11111111-1111-1111-1111-111111111111", "2026-07-21T10:00:04", "A123BC77")\'',
                "2026-07-21 10:00:05,000 | TRACE | driveway.database.requests.write_transaction | write_transaction_query sql=INSERT INTO transactions SET vehicleuuid='11111111-1111-1111-1111-111111111111', transaction_count=10, lane_mode=4, mop_number='123456', mop_type='10', mop_observ_code='0', pasage_observ_code=0, vehicle_class='4', recognized_plate=''",
            ]
        )
        rows = parse_log_window(
            text,
            datetime(2026, 7, 21),
            datetime(2026, 7, 22),
            transaction_marker="write_transaction | write_transaction_query sql=INSERT INTO transactions SET",
            entry_sources=["entry_antenna"],
            exit_sources=["payment_antenna"],
            time_delta_minutes=10,
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.antenna_code, "both")
        self.assertEqual(row.effective_plate, "A123BC77")
        self.assertEqual(row.classifier_code, "ok")
        summary = summarize_rows(rows)
        self.assertEqual(summary["both_metric"], "1 (100.00%)")
        self.assertEqual(summary["with_plate_metric"], "1 (100.00%)")


if __name__ == "__main__":
    unittest.main()
