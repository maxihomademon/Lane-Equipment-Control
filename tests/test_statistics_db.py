"""Интеграционные тесты SQLite и сводных показателей."""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.log_events import ParsedLogEvent
from app.reporting import query_dashboard, query_transactions
from app.statistics_db import (
    cleanup_retention,
    connect,
    ensure_collection_profile,
    init_database,
    query_log_events,
    upsert_log_events,
)


class StatisticsDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "statistics.db"
        init_database(self.path)
        self.start = datetime(2026, 7, 21)
        self.end = self.start + timedelta(days=1)
        rows = [
            ("23", "2026-07-21T01:00:00.000", "1", "v1", "ABC123", "both", 1, "ok", "0", "10"),
            ("23", "2026-07-21T02:00:00.000", "2", "v2", "", "entry_only", 0, "pre_missing", "0", "0"),
            ("22", "2026-07-21T03:00:00.000", "3", "v3", "XYZ999", "exit_only", 1, "mismatch", "1", "12"),
            ("22", "2026-07-21T04:00:00.000", "4", "v4", "", "neither", 0, "both_missing", "0", "0"),
        ]
        with connect(self.path) as conn:
            conn.executemany(
                """
                INSERT INTO transactions (
                    lane_id, transaction_ts, transaction_count, vehicleuuid,
                    effective_plate, antenna_code, plate_status, plate_success,
                    classifier_code, classifier_status, pasage_observ_code,
                    mop_type, collected_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'test', ?, ?, 'test', ?, ?, '2026-07-21T05:00:00')
                """,
                rows,
            )

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_counts_and_percentages(self):
        dashboard = query_dashboard(self.path, self.start, self.end, ["23", "22"], {})
        values = dashboard["overall_all"]
        self.assertEqual(values["total_metric"], "4 (100.00%)")
        self.assertEqual(values["with_plate_metric"], "2 (50.00%)")
        self.assertEqual(values["both_metric"], "1 (25.00%)")
        self.assertEqual(values["entry_read_metric"], "2 (50.00%)")
        self.assertEqual(values["classifier_problem_metric"], "3 (75.00%)")

    def test_multi_value_filters(self):
        dashboard = query_dashboard(
            self.path,
            self.start,
            self.end,
            ["23", "22"],
            {"lane_id": ["23", "22"], "mop_type": ["10", "12"]},
        )
        self.assertEqual(dashboard["overall_all"]["total"], 2)
        self.assertEqual(dashboard["overall_all"]["with_plate_pct"], 100.0)

    def test_hourly_breakdown_for_one_day(self):
        dashboard = query_dashboard(self.path, self.start, self.end, ["23", "22"], {})
        self.assertEqual(dashboard["timeline"]["mode"], "single_day")
        self.assertEqual(len(dashboard["timeline"]["hourly"]), 24)
        hour_one = dashboard["timeline"]["hourly"][1]
        self.assertEqual(hour_one["total"], 1)
        self.assertEqual(hour_one["period_share_metric"], "1 (25.00%)")

    def test_multi_day_has_hourly_profile_and_daily_rows(self):
        dashboard = query_dashboard(
            self.path,
            self.start,
            self.start + timedelta(days=2),
            ["23", "22"],
            {},
        )
        self.assertEqual(dashboard["timeline"]["mode"], "multi_day")
        self.assertEqual(len(dashboard["timeline"]["hourly"]), 24)
        self.assertEqual(len(dashboard["timeline"]["daily"]), 2)

    def test_vehicleuuid_search_accepts_fragment(self):
        result = query_transactions(
            self.path,
            self.start,
            self.end,
            {"vehicleuuid": ["v3"]},
            limit=10,
        )
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["rows"][0]["vehicleuuid"], "v3")

    def test_problem_sorting(self):
        result = query_transactions(
            self.path,
            self.start,
            self.end,
            {},
            limit=10,
            sort="antenna_missing",
        )
        self.assertEqual(result["rows"][0]["antenna_code"], "neither")
        self.assertEqual(result["sort"], "antenna_missing")

    def test_unknown_filter_value_has_source_label(self):
        with connect(self.path) as conn:
            conn.execute("UPDATE transactions SET mop_observ_code='7201' WHERE vehicleuuid='v1'")
        dashboard = query_dashboard(self.path, self.start, self.end, ["23", "22"], {})
        label = dashboard["filter_labels"]["mop_observ_code"]["7201"]
        self.assertIn("из логов: 1", label)
        self.assertIn("неизвестное или служебное", label)

    def test_full_filter_set_is_available(self):
        dashboard = query_dashboard(self.path, self.start, self.end, ["23", "22"], {})
        expected = {
            "pasage_observ_code",
            "mop_observ_code",
            "mop_type",
            "lane_mode",
            "vehicle_class",
            "device_add_vehicle",
            "device_set_class",
            "device_delete_vehicle",
            "antenna_code",
            "classifier_code",
            "plate_presence",
            "plate_result",
            "mariadb_status",
        }
        self.assertTrue(expected.issubset(dashboard["filter_options"]))

    def test_collection_profile_forces_backfill_once(self):
        with connect(self.path) as conn:
            conn.execute(
                "INSERT INTO collection_state(lane_id, backfill_complete) VALUES('23', 1) "
                "ON CONFLICT(lane_id) DO UPDATE SET backfill_complete=1"
            )
        self.assertTrue(ensure_collection_profile(self.path, parser_version="9", retention_days=365))
        with connect(self.path) as conn:
            value = conn.execute(
                "SELECT backfill_complete FROM collection_state WHERE lane_id='23'"
            ).fetchone()[0]
        self.assertEqual(value, 0)
        self.assertFalse(ensure_collection_profile(self.path, parser_version="9", retention_days=365))

    def test_log_events_and_retention(self):
        events = [
            ParsedLogEvent("a", self.start + timedelta(hours=1), "ERROR", "mod", "err", "line1"),
            ParsedLogEvent("b", self.start + timedelta(hours=2), "WARNING", "mod", "warn", "line2"),
        ]
        self.assertEqual(upsert_log_events(self.path, "23", events), 2)
        result = query_log_events(self.path, self.start, self.end)
        self.assertEqual(result["summary"]["total_metric"], "2 (100.00%)")
        self.assertEqual(result["summary"]["error_metric"], "1 (50.00%)")
        deleted = cleanup_retention(self.path, self.end)
        self.assertEqual(deleted["transactions"], 4)
        self.assertEqual(deleted["log_events"], 2)

    def test_initialization_progress_is_monotonic(self):
        """Прогресс миграции не должен уменьшаться между этапами."""
        path = Path(self.tmp.name) / "progress.db"
        points: list[tuple[int, int]] = []
        init_database(path, progress=lambda _message, current, total: points.append((current, total)))
        self.assertTrue(points)
        self.assertEqual({total for _current, total in points}, {23})
        self.assertEqual(
            [current for current, _total in points], sorted(current for current, _total in points)
        )
        self.assertEqual(points[-1], (23, 23))


if __name__ == "__main__":
    unittest.main()
