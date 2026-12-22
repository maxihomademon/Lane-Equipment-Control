"""Проверка группировки сообщений по полосе и источнику."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.log_events import ParsedLogEvent
from app.statistics_db import init_database, query_log_event_groups, upsert_log_events


class LogEventGroupTests(unittest.TestCase):
    """Проверить независимые группы одинакового источника на разных полосах."""

    def test_groups_are_scoped_by_lane_and_source(self) -> None:
        """Один источник на двух полосах должен образовать две группы."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "statistics.db"
            init_database(path)
            event_time = datetime(2026, 7, 29, 11, 16, 8, 320000)
            source = "driveway.hardware.lane_elements.antenna_topcon"
            upsert_log_events(
                path, "24", [ParsedLogEvent("a", event_time, "WARNING", source, "broken", "raw")]
            )
            upsert_log_events(path, "23", [ParsedLogEvent("b", event_time, "ERROR", source, "failed", "raw")])
            result = query_log_event_groups(
                path,
                datetime(2026, 7, 29),
                datetime(2026, 7, 30),
            )
            self.assertEqual(result["summary"]["total"], 2)
            self.assertEqual(len(result["groups"]), 2)
            self.assertEqual({row["lane_id"] for row in result["groups"]}, {"23", "24"})


if __name__ == "__main__":
    unittest.main()
