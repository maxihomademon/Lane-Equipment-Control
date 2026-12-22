"""Проверка целостности статистики при повторных и прерванных проходах."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from app.antenna_report import parse_log_window
from app.statistics_db import (
    begin_backfill,
    connect,
    connect_readonly,
    database_health,
    ensure_collection_profile,
    get_collection_states,
    init_database,
    upsert_rows,
)


class StatisticsReliabilityTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "stats #1?.db"
        init_database(self.path)
        self.start = datetime(2026, 8, 3)
        self.end = self.start + timedelta(days=1)

    def test_offline_refresh_keeps_the_last_verified_record(self):
        marker = "INSERT INTO transactions SET"
        (row,) = parse_log_window(
            "2026-08-03 12:00:00,000 | TRACE | test | "
            f"{marker} vehicleuuid='11111111-1111-1111-1111-111111111111', transaction_count=1",
            self.start,
            self.end,
            transaction_marker=marker,
            entry_sources=[],
            exit_sources=[],
            time_delta_minutes=10,
        )
        enriched = replace(row, mariadb_status="matched", mariadb_record={"id": 8, "mop_type": 10})
        self.assertEqual(upsert_rows(self.path, "A", [enriched]), 1)
        self.assertEqual(upsert_rows(self.path, "A", [replace(row, mariadb_status="error")]), 0)
        with connect_readonly(self.path) as conn:
            saved = conn.execute("SELECT mariadb_status, mariadb_id, mop_type FROM transactions").fetchone()
        self.assertEqual(tuple(saved), ("matched", "8", "10"))
        self.assertEqual(upsert_rows(self.path, "A", [replace(row, mariadb_status="not_found")]), 1)

    def test_profile_change_rediscovers_archive_boundaries(self):
        ensure_collection_profile(self.path, parser_version="p", retention_days=10)
        begin_backfill(self.path, "A", self.start, self.end, self.start)
        ensure_collection_profile(self.path, parser_version="p", retention_days=365)
        state = get_collection_states(self.path)[0]
        self.assertIsNone(state["archive_start"])
        self.assertIsNone(state["archive_end"])
        self.assertIsNone(state["backfill_next_start"])

    def test_health_requires_event_table(self):
        self.assertTrue(database_health(self.path)["ready"])
        with connect(self.path) as conn:
            conn.execute("DROP TABLE log_events")
        self.assertFalse(database_health(self.path)["ready"])

    def test_recreate_after_deletion(self):
        self.path.unlink()
        init_database(self.path)
        self.assertTrue(database_health(self.path)["ready"])
