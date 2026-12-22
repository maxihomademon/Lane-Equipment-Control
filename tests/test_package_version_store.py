"""Проверка истории изменения версий пакетов."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.package_version_store import (
    lane_package_current,
    lane_package_history,
    record_package_results,
)


class PackageVersionStoreTests(unittest.TestCase):
    """Проверить запись текущей версии и фиксацию только реальных изменений."""

    def test_version_history_tracks_changes(self) -> None:
        """Одинаковая версия продлевает период, новая создаёт запись истории."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "packages.db"
            first = {
                "checked_at": "2026-07-29T10:00:00",
                "items": [
                    {
                        "lane_id": "24",
                        "reachable": True,
                        "error": None,
                        "packages": {"driveway": {"status": "installed", "version": "1.0"}},
                    }
                ],
            }
            same = {
                "checked_at": "2026-07-29T10:30:00",
                "items": [
                    {
                        "lane_id": "24",
                        "reachable": True,
                        "error": None,
                        "packages": {"driveway": {"status": "installed", "version": "1.0"}},
                    }
                ],
            }
            changed = {
                "checked_at": "2026-07-29T11:00:00",
                "items": [
                    {
                        "lane_id": "24",
                        "reachable": True,
                        "error": None,
                        "packages": {"driveway": {"status": "installed", "version": "1.1"}},
                    }
                ],
            }
            self.assertEqual(record_package_results(path, first), 1)
            self.assertEqual(record_package_results(path, same), 0)
            self.assertEqual(record_package_results(path, changed), 1)
            current = lane_package_current(path, "24")
            history = lane_package_history(path, "24")
            self.assertEqual(current[0]["version"], "1.1")
            self.assertEqual(current[0]["changed_at"], "2026-07-29T11:00:00")
            self.assertEqual(len(history), 2)
            self.assertEqual(history[1]["last_seen_at"], "2026-07-29T10:30:00")


if __name__ == "__main__":
    unittest.main()
