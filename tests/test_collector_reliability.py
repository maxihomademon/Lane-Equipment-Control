"""Полные циклы со сбоями источника, настоящими SQLite и парсером Driveway."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import collector
from app.config_loader import AppConfig
from app.errors import SSHExecutionError
from app.operation_store import OperationStore
from app.ssh_client import SSHResult
from app.statistics_db import connect_readonly, get_collection_states

NOW = datetime(2026, 8, 4, 14)
START = datetime(2026, 7, 29)
END = START + timedelta(days=3)
LOG_DATA = (
    "2026-08-04 10:00:00,000 | ERROR | example | test event\n"
    "2026-08-04 10:01:00,000 | TRACE | write_transaction | "
    "write_transaction_query sql=INSERT INTO transactions SET "
    "vehicleuuid='00000000-0000-0000-0000-000000000001', transaction_count=1"
)


class CollectorReliabilityTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "stats.db"
        self.store = OperationStore(directory / "runtime.db")
        self.config = AppConfig(
            {
                "lanes": [
                    {"id": lane, "ssh": {"host": lane}, "antenna_report": {"log": {"path": "/test.log"}}}
                    for lane in ["A", "B"]
                ],
                "statistics": {"backfill_chunk_days": 3},
            },
            directory / "config.yml",
        )
        self.enterContext(patch.dict(os.environ, STATISTICS_DB_PATH=str(self.path)))
        self.enterContext(patch.object(collector, "load_config", return_value=self.config))
        self.enterContext(patch.object(collector, "OperationStore", return_value=self.store))
        self.enterContext(patch.object(collector, "_local_now", return_value=NOW))
        self.enterContext(patch.object(collector, "_STOP", False))
        self.calls = []
        self.failure = None

    def discover(self, _config, lane, *_args):
        self.calls.append(("discover", lane["id"]))
        return START, END

    def read(self, ssh_cfg, _report_cfg, start, *_args):
        self.calls.append((start, ssh_cfg["host"]))
        if self.failure == self.calls[-1]:
            raise SSHExecutionError("Ошибка чтения")
        return SSHResult("", LOG_DATA, "", 0)

    def run_cycle(self, *, startup=False):
        with (
            patch.object(collector, "_read_window", side_effect=self.read),
            patch.object(collector, "_discover_archive_range", side_effect=self.discover),
        ):
            return collector.collect_once(startup=startup)

    def states(self):
        return {row["lane_id"]: row for row in get_collection_states(self.path)}

    def test_reads_recent_data_on_all_lanes_before_discovery(self):
        result = self.run_cycle(startup=True)
        self.assertEqual(result.errors, 0)
        urgent = NOW - timedelta(hours=26)
        self.assertEqual(self.calls[:2], [(urgent, "A"), (urgent, "B")])
        self.assertGreater(self.calls.index(("discover", "A")), 1)
        for state in self.states().values():
            self.assertEqual(state["last_window_start"], urgent.isoformat())
            self.assertEqual(state["last_window_end"], (NOW + timedelta(minutes=1)).isoformat())
            self.assertEqual(state["rows_upserted"], 1)
            self.assertEqual(state["backfill_complete"], 1)
        self.assertEqual(self.store.recent()[0].status, "completed")

    def test_failure_does_not_skip_day_or_block_another_lane(self):
        failed_day = START + timedelta(days=1)
        self.failure = (failed_day, "A")
        with self.assertLogs(collector.LOG, level="ERROR"):
            result = self.run_cycle()
        self.assertEqual(result.errors, 1)
        self.assertEqual(self.store.recent()[0].status, "failed")
        self.assertNotIn((START + timedelta(days=2), "A"), self.calls)
        state = self.states()
        self.assertEqual(state["A"]["backfill_next_start"], failed_day.isoformat())
        self.assertEqual(state["A"]["backfill_complete"], 0)
        self.assertEqual(state["B"]["backfill_complete"], 1)
        self.failure = None
        self.calls.clear()
        self.assertEqual(self.run_cycle().errors, 0)
        self.assertNotIn((START, "A"), self.calls)
        self.assertIn((failed_day, "A"), self.calls)
        self.assertEqual(self.states()["A"]["backfill_complete"], 1)

    def test_fresh_read_failure_is_not_hidden_by_backfill(self):
        self.failure = (NOW - timedelta(hours=26), "A")
        with self.assertLogs(collector.LOG, level="ERROR"):
            self.assertEqual(self.run_cycle(startup=True).errors, 1)
        self.assertNotIn(("discover", "A"), self.calls)
        state = self.states()
        self.assertIsNone(state["A"]["last_success_at"])
        self.assertIsNone(state["A"]["last_window_end"])
        self.assertIn("Ошибка чтения", state["A"]["last_error"])
        self.assertEqual(state["B"]["backfill_complete"], 1)

    def test_log_write_failure_rolls_back_transactions(self):
        with (
            patch.object(collector, "upsert_log_events", side_effect=RuntimeError("write failed")),
            self.assertLogs(collector.LOG, level="ERROR"),
        ):
            self.assertEqual(self.run_cycle().errors, 2)
        with connect_readonly(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)
        self.assertEqual(self.run_cycle().errors, 0)
        self.assertEqual(self.run_cycle().errors, 0)
        with connect_readonly(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM log_events").fetchone()[0], 2)

    def test_failed_reader_does_not_expose_stdout(self):
        with (
            patch.object(collector.SSHExecutor, "run", return_value=SSHResult("", LOG_DATA, "", 1)),
            self.assertLogs(collector.LOG, level="ERROR"),
        ):
            self.assertEqual(collector.collect_once(startup=False).errors, 2)
        for state in self.states().values():
            self.assertIn("код 1", state["last_error"])
            self.assertNotIn("test event", state["last_error"])

    def test_discovery_errors_are_reported_after_saving_new_data(self):
        with (
            patch.object(collector, "_read_window", side_effect=self.read),
            patch.object(collector, "_discover_archive_range", side_effect=SSHExecutionError("discovery")),
            self.assertLogs(collector.LOG, level="ERROR"),
        ):
            result = collector.collect_once(startup=False)
        self.assertEqual(result.errors, 2)
        self.assertEqual(result.transactions, 2)
        self.assertEqual(self.store.recent()[0].status, "failed")
        self.assertEqual(self.states()["B"]["last_error"], "discovery")

    def test_one_shot_failure_returns_nonzero_exit_code(self):
        with (
            patch.dict(os.environ, COLLECT_ONCE="1"),
            patch.object(collector, "collect_once", return_value=collector.CycleTotals(errors=1)),
            patch.object(collector.signal, "signal"),
            patch.object(collector, "configure_logging"),
            self.assertRaises(SystemExit) as failure,
        ):
            collector.main()
        self.assertEqual(failure.exception.code, 1)

    def test_partial_archive_discovery_is_rejected(self):
        partial = SSHResult("", "2026-07-29\n2026-08-03", "gzip: unexpected EOF", 1)
        with (
            patch.object(collector, "_read_window", side_effect=self.read),
            patch.object(collector.SSHExecutor, "run", return_value=partial),
            self.assertLogs(collector.LOG, level="ERROR"),
        ):
            self.assertEqual(collector.collect_once(startup=False).errors, 2)
        for state in self.states().values():
            self.assertIn("unexpected EOF", state["last_error"])
            self.assertIsNone(state["backfill_next_start"])

    def test_interrupted_cycle_does_not_report_completion(self):
        def stop_after_read(*args):
            collector._STOP = True
            return self.read(*args)

        with patch.object(collector, "_read_window", side_effect=stop_after_read):
            result = collector.collect_once(startup=False)
        self.assertEqual(result.lanes, 1)
        self.assertEqual(self.store.recent()[0].status, "failed")
        self.assertIn("прерван", self.store.recent()[0].message)
