"""Проверка анализа физических петель по журналу Driveway."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.antenna_report import parse_log_window, summarize_rows
from app.reporting import query_transaction
from app.statistics_db import init_database, upsert_rows

UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
MARKER = "write_transaction | write_transaction_query sql=INSERT INTO transactions SET"


def log_line(timestamp: str, message: str, logger: str = "driveway.engine") -> str:
    """Сформировать строку журнала в рабочем формате Driveway."""
    return f"{timestamp} | INFO | {logger} | {message}"


def transaction_line(timestamp: str) -> str:
    """Сформировать транзакцию для тестового проезда."""
    return log_line(
        timestamp,
        "write_transaction_query sql=INSERT INTO transactions SET "
        f"vehicleuuid='{UUID}', transaction_count=21, lane_mode=4, "
        "mop_number='123456', mop_type='10', mop_observ_code='0', "
        "pasage_observ_code=0, vehicle_class='4', recognized_plate='A123BC77'",
        "driveway.database.requests.write_transaction",
    ).replace(" | write_transaction_query", " | write_transaction | write_transaction_query")


class LoopAnalysisTests(unittest.TestCase):
    def _parse(self, extra_lines: list[str]):
        text = "\n".join([*extra_lines, transaction_line("2026-07-31 12:00:09,000")])
        return parse_log_window(
            text=text,
            start=datetime(2026, 7, 31),
            end=datetime(2026, 8, 1),
            transaction_marker=MARKER,
            entry_sources=["entry_antenna"],
            exit_sources=["payment_antenna"],
            time_delta_minutes=10,
        )

    def test_complete_forward_passage_is_correlated(self):
        rows = self._parse(
            [
                log_line("2026-07-31 12:00:00,000", "---> ENTRY LOOP TOGGLED (true)"),
                log_line("2026-07-31 12:00:00,010", f"a vehicle was added in PRE zone: {UUID}"),
                log_line("2026-07-31 12:00:00,020", "-----> lane state: 2, 0, 0   vehicles: 1, 0, 0, 21"),
                log_line("2026-07-31 12:00:01,000", "---> ENTRY LOOP TOGGLED (false)"),
                log_line("2026-07-31 12:00:03,000", "---> PAYMENT LOOP TOGGLED (true)"),
                log_line("2026-07-31 12:00:03,010", f"mugshot request was sent for vehicle (uuid: {UUID})"),
                log_line("2026-07-31 12:00:04,000", "-----> lane state: 0, 2, 0   vehicles: 0, 1, 0, 21"),
                log_line("2026-07-31 12:00:06,000", "---> EXIT LOOP TOGGLED (true)"),
                log_line("2026-07-31 12:00:06,010", "-----> lane state: 0, 2, 1   vehicles: 0, 1, 1, 21"),
                log_line("2026-07-31 12:00:07,000", "---> PAYMENT LOOP TOGGLED (false)"),
                log_line("2026-07-31 12:00:08,000", "---> EXIT LOOP TOGGLED (false)"),
                log_line(
                    "2026-07-31 12:00:08,010", f"EXIT_LOOP_OFF was prescribed to vehicle (uuid: {UUID})"
                ),
                log_line("2026-07-31 12:00:08,020", f"push vehicle in history (uuid: {UUID})"),
            ]
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.loop_code, "complete")
        self.assertEqual([row.loop_count(name) for name in ("entry", "payment", "exit")], [1, 1, 1])
        self.assertEqual(row.loop_duration_ms("entry"), 1000)
        self.assertEqual(row.loop_duration_ms("payment"), 4000)
        self.assertEqual(row.loop_duration_ms("exit"), 2000)
        self.assertIn("lane state: 2, 0, 0", row.loop_match.excerpt)
        self.assertIn("EXIT_LOOP_OFF was prescribed", row.loop_match.excerpt)
        summary = summarize_rows(rows)
        self.assertEqual(summary["loop_complete_metric"], "1 (100.00%)")
        self.assertEqual(summary["loop_entry_detected_metric"], "1 (100.00%)")

    def test_short_pulse_is_anomaly(self):
        rows = self._parse(
            [
                log_line("2026-07-31 12:00:08,000", "---> EXIT LOOP TOGGLED (true)"),
                log_line("2026-07-31 12:00:08,100", "---> EXIT LOOP TOGGLED (false)"),
            ]
        )
        self.assertEqual(rows[0].loop_code, "anomaly")
        self.assertEqual(rows[0].loop_match.intervals[0].classification, "short_pulse")

    def test_loop_payload_is_saved_and_read(self):
        rows = self._parse(
            [
                log_line("2026-07-31 12:00:00,000", "---> ENTRY LOOP TOGGLED (true)"),
                log_line("2026-07-31 12:00:00,010", f"a vehicle was added in PRE zone: {UUID}"),
                log_line("2026-07-31 12:00:01,000", "---> ENTRY LOOP TOGGLED (false)"),
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "statistics.db"
            init_database(path)
            upsert_rows(path, "24", rows)
            item = query_transaction(
                path,
                "24",
                rows[0].transaction.timestamp.isoformat(timespec="milliseconds"),
                UUID,
                "21",
            )
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item["loop_code"], "partial")
        self.assertEqual(len(item["loop_intervals"]), 1)
        self.assertIn("ENTRY LOOP TOGGLED", item["loop_excerpt"])


if __name__ == "__main__":
    unittest.main()
