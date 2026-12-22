"""Проверка извлечения ошибок и предупреждений из журналов."""

import unittest
from datetime import datetime

from app.log_events import level_counts, parse_log_events


class LogEventTests(unittest.TestCase):
    def test_error_warning_and_deduplication(self):
        text = "\n".join(
            [
                "2026-07-21 10:00:00,001 | ERROR | driveway.module | отказ устройства",
                "2026-07-21 10:01:00,002 | WARN | driveway.module | высокая задержка",
                "2026-07-21 10:01:00,002 | WARN | driveway.module | высокая задержка",
                "2026-07-22 10:00:00,001 | ERROR | driveway.module | вне диапазона",
            ]
        )
        events = parse_log_events(
            text,
            datetime(2026, 7, 21),
            datetime(2026, 7, 22),
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(level_counts(events), {"total": 2, "error": 1, "warning": 1})
        self.assertEqual(events[1].level, "WARNING")


if __name__ == "__main__":
    unittest.main()
