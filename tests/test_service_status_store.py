"""Тесты хранения текущих статусов и истории переходов служб."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config_loader import AppConfig
from app.service_status_store import (
    lane_service_current,
    lane_service_history,
    lane_service_snapshot,
    record_service_results,
)


class ServiceStatusStoreTests(unittest.TestCase):
    """Проверить создание истории только при реальном изменении состояния."""

    def _payload(self, status: str, checked_at: str) -> dict:
        active_state = "active" if status == "active" else "failed"
        return {
            "checked_at": checked_at,
            "items": [
                {
                    "lane_id": "23",
                    "reachable": True,
                    "error": "",
                    "services": {
                        "nginx": {
                            "id": "nginx",
                            "name": "Nginx",
                            "unit": "nginx.service",
                            "status": status,
                            "load_state": "loaded",
                            "active_state": active_state,
                            "sub_state": "running" if status == "active" else "failed",
                            "unit_file_state": "enabled",
                            "error": "",
                        }
                    },
                }
            ],
        }

    def test_current_and_history_are_updated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "services.db"
            self.assertEqual(record_service_results(path, self._payload("active", "2026-07-29T10:00:00")), 1)
            self.assertEqual(record_service_results(path, self._payload("active", "2026-07-29T10:30:00")), 0)
            self.assertEqual(record_service_results(path, self._payload("failed", "2026-07-29T11:00:00")), 1)
            current = lane_service_current(path, "23")
            history = lane_service_history(path, "23", "nginx")
            self.assertEqual(current[0]["status"], "failed")
            self.assertEqual(len(history), 2)
            self.assertEqual(history[1]["last_seen_at"], "2026-07-29T10:30:00")

    def test_snapshot_contains_unchecked_configured_service(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "services.db"
            external_path = Path(directory) / "external-services.db"
            record_service_results(
                external_path,
                self._payload("active", "2026-07-29T09:00:00"),
            )
            config = AppConfig(
                raw={
                    "service_monitor": {
                        "enabled": True,
                        "database_path": str(path),
                        "services": [{"id": "nginx", "name": "Nginx", "unit": "nginx.service"}],
                    },
                    "lanes": [{"id": "23"}],
                },
                path=Path("/tmp/test.yml"),
            )
            with patch.dict(
                os.environ,
                {"SERVICE_STATUS_DB_PATH": str(external_path)},
            ):
                snapshot = lane_service_snapshot(
                    config,
                    config.lanes[0],
                    database_path=path,
                )
            self.assertEqual(snapshot[0]["status"], "not_checked")
            self.assertEqual(snapshot[0]["unit_name"], "nginx.service")


if __name__ == "__main__":
    unittest.main()
