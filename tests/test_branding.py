"""Проверка оформления и поведения страниц на тестовом приложении Flask."""

from __future__ import annotations

import importlib.util
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("flask"), "Требуется Flask")
class InterfaceTests(unittest.TestCase):
    def setUp(self):
        from app.web import create_app

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        env = patch.dict(
            os.environ,
            {
                "CONFIG_PATH": str(Path(__file__).parent / "fixtures" / "config.yml"),
                "STATISTICS_DB_PATH": str(root / "statistics.db"),
                "SERVICE_STATUS_DB_PATH": str(root / "statuses.db"),
                "PACKAGE_VERSION_HISTORY_DB_PATH": str(root / "packages.db"),
                "OPERATION_DB_PATH": str(root / "runtime.db"),
                "SECRET_KEY": secrets.token_hex(32),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app()
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def authenticate(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = "admin"
            session["_fresh"] = True

    def test_logo_and_build_version_on_both_sides_of_login(self):
        login = self.client.get("/login")
        self.authenticate()
        index = self.client.get("/")
        version = (Path(__file__).parents[1] / "BUILD_VERSION").read_text().strip()
        for response in (login, index):
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn('src="/static/R_LOGO_B.svg"', html)
            self.assertIn('alt="Рутолл"', html)
            self.assertIn(f"Версия {version}", html)
            self.assertIn('name="csrf_token"', html)
        self.assertIn('aria-current="page"', index.get_data(as_text=True))
        with self.client.get("/static/R_LOGO_B.svg") as logo:
            self.assertEqual(logo.mimetype, "image/svg+xml")
            self.assertIn(b"<svg", logo.data)

    def test_login_retry_escapes_username_and_never_echoes_password(self):
        self.app.config["WTF_CSRF_ENABLED"] = False
        password = secrets.token_hex(16)
        response = self.client.post("/login", data={"username": "<unknown>", "password": password})
        html = response.get_data(as_text=True)
        self.assertIn('role="alert"', html)
        self.assertIn('value="&lt;unknown&gt;"', html)
        self.assertNotIn(password, html)

    def test_failed_operation_preserves_escaped_diagnostics(self):
        from app.background_tasks import operation_store

        self.authenticate()
        store = operation_store()
        operation_id = store.create("service.status", "Проверка")
        store.start(operation_id)
        store.fail(
            operation_id,
            "Ошибка команды",
            result={
                "command": "systemctl status nginx",
                "exit_code": 17,
                "stdout": "<untrusted-output>",
                "stderr": "Служба не запущена",
            },
        )
        html = self.client.get(f"/operations/{operation_id}").get_data(as_text=True)
        self.assertIn('data-operation-status="failed"', html)
        self.assertIn("systemctl status nginx", html)
        self.assertIn("17</p>", html)
        self.assertIn("&lt;untrusted-output&gt;", html)
        self.assertIn("Служба не запущена", html)

    def test_pagination_preserves_repeated_filters_and_anchor(self):
        template = self.app.jinja_env.get_template("_statistics_macros.html")
        paginate = template.module.pagination
        self.assertFalse(paginate({"page": 1, "pages": 1}).strip())
        html = paginate(
            {
                "page": 1,
                "pages": 2,
                "prev_url": None,
                "next_url": "/summary?lane=1&lane=2&page=2#transactions",
            }
        )
        self.assertNotIn('rel="prev"', html)
        self.assertIn('href="/summary?lane=1&amp;lane=2&amp;page=2#transactions"', html)

    def test_unchecked_lane_has_neutral_ssh_status(self):
        self.authenticate()
        config = self.app.extensions["lane_config"]
        config.package_versions.update(enabled=True, packages=["nginx"])
        payload = {
            "checked_at": "2026-01-01T10:00:00",
            "lane_ids": ["23"],
            "packages": ["nginx"],
            "items": [
                {
                    "lane_id": "23",
                    "lane_name": "Полоса 23",
                    "reachable": None,
                    "packages": {"nginx": {"status": "not_applicable"}},
                }
            ],
        }
        with patch("app.web.load_package_results", return_value=payload):
            page = self.client.get("/summary/package-versions")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("не проверялся", html)
        self.assertIn("не проверяется", html)
