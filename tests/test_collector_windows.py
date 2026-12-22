"""Проверка посуточного разбиения диапазонов сборщика."""

import unittest
from datetime import datetime

from app.collector import _split_by_day


class CollectorWindowTests(unittest.TestCase):
    def test_range_is_split_on_midnight(self):
        windows = _split_by_day(
            datetime(2026, 7, 20, 23, 30),
            datetime(2026, 7, 22, 1, 15),
        )
        self.assertEqual(
            windows,
            [
                (datetime(2026, 7, 20, 23, 30), datetime(2026, 7, 21, 0, 0)),
                (datetime(2026, 7, 21, 0, 0), datetime(2026, 7, 22, 0, 0)),
                (datetime(2026, 7, 22, 0, 0), datetime(2026, 7, 22, 1, 15)),
            ],
        )


class _ProgressStub:
    """Минимальный приёмник прогресса для проверки планировщика."""

    def update(self, *_args, **_kwargs):
        return None


class _ConfigStub:
    """Минимальная конфигурация одной полосы без сетевых обращений."""

    def __init__(self):
        self.lanes = [{"id": "24", "antenna_report": {}}]


class CollectorPriorityTests(unittest.TestCase):
    def test_recent_windows_are_scheduled_before_backfill_chunk(self):
        from app.collector import _prepare_windows

        now = datetime(2026, 8, 4, 14, 0)
        states = {
            "24": {
                "backfill_complete": 0,
                "archive_start": "2025-08-04T00:00:00",
                "archive_end": "2026-08-04T14:01:00",
                "backfill_next_start": "2025-08-10T00:00:00",
            }
        }
        windows = _prepare_windows(
            _ConfigStub(),
            {
                "retention_days": 365,
                "startup_rescan_days": 2,
                "refresh_overlap_hours": 26,
                "backfill_chunk_days": 1,
                "full_archive_backfill": True,
            },
            states,
            now,
            startup=False,
            force_full=False,
            progress=_ProgressStub(),
            operation_id="test-operation",
        )

        current = [item for item in windows if not item.full_backfill]
        archive = [item for item in windows if item.full_backfill]
        self.assertTrue(current)
        self.assertTrue(archive)
        self.assertEqual(windows[: len(current)], current)
        self.assertEqual(archive[0].start, datetime(2025, 8, 10, 0, 0))
        self.assertEqual(archive[-1].end, datetime(2025, 8, 11, 0, 0))
        self.assertTrue(all(item.archive_end == datetime(2026, 8, 4, 14, 1) for item in archive))


if __name__ == "__main__":
    unittest.main()
