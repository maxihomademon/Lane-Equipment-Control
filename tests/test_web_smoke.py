"""Дымовой тест Flask-маршрутов внутри Docker-образа."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class WebSmokeTests(unittest.TestCase):
    def test_livez_and_statistics_pages(self):
        from app.statistics_db import init_database
        from app.web import create_app

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "statistics.db"
            init_database(db_path)
            with patch.dict(
                os.environ,
                CONFIG_PATH=str(Path(__file__).parent / "fixtures" / "config.yml"),
                STATISTICS_DB_PATH=str(db_path),
                SERVICE_STATUS_DB_PATH=str(Path(directory) / "services.db"),
                OPERATION_DB_PATH=str(Path(directory) / "ops.db"),
                PACKAGE_VERSION_HISTORY_DB_PATH=str(Path(directory) / "packages.db"),
                SECRET_KEY="test-secret",
            ):
                app = create_app()
                app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
                client = app.test_client()
                self.assertEqual(client.get("/livez").status_code, 200)
                with client.session_transaction() as session:
                    session["_user_id"] = "admin"
                    session["_fresh"] = True
                self.assertEqual(client.get("/summary?filters_applied=1&range=day").status_code, 200)
                self.assertEqual(client.get("/lane/23").status_code, 200)
                self.assertEqual(client.get("/lane/23/statistics?range=day").status_code, 200)
                self.assertEqual(client.get("/lane/23/package-versions").status_code, 200)
                self.assertEqual(client.get("/lane/23/services/nginx").status_code, 200)
                self.assertEqual(client.get("/log-events?range=day").status_code, 200)


if __name__ == "__main__":
    unittest.main()
