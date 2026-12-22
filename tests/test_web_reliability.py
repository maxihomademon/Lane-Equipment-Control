"""Проверки границ выборок и доступности данных через настоящий Flask-клиент."""

import os
import re
import secrets
import tempfile
import unittest
from html import unescape
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

from app.statistics_db import connect, init_database
from app.web import create_app

BEGIN = "2026-08-03T00:00:00.000"
END = "2026-08-04T00:00:00.000"
PERIOD = {"range": "custom", "start": BEGIN, "end": END, "filters_applied": "1"}
INSERT = """
    INSERT INTO transactions (
        lane_id, transaction_ts, transaction_count, vehicleuuid, vehicle_class,
        antenna_code, plate_status, classifier_code, classifier_status,
        pasage_observ_code, collected_at
    )
    VALUES (?, ?, ?, ?, ?, 'neither', '', 'both_missing', '', '0', 'test')
"""


class WebReliabilityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "stats.db"
        self.key = root / "missing-key"
        fixture = Path(__file__).parent / "fixtures" / "config.yml"
        config = yaml.safe_load(fixture.read_text(encoding="utf-8"))
        config["ssh_defaults"]["key_path"] = str(self.key)
        config["lanes"][0]["ssh"]["host"] = "lane-private.invalid"
        config["lanes"][0]["mariadb"] = {"host": "db-private.invalid", "enabled": False}
        config_path = root / "config.yml"
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        self.enterContext(
            patch.dict(
                os.environ,
                CONFIG_PATH=str(config_path),
                STATISTICS_DB_PATH=str(self.db),
                OPERATION_DB_PATH=str(root / "runtime.db"),
                SERVICE_STATUS_DB_PATH=str(root / "services.db"),
                PACKAGE_VERSION_HISTORY_DB_PATH=str(root / "packages.db"),
                PACKAGE_VERSION_CACHE_PATH=str(root / "packages.json"),
                SECRET_KEY=secrets.token_urlsafe(32),
                SESSION_COOKIE_SECURE="false",
            )
        )
        init_database(self.db)
        # На границе начала учитывается ровно один проезд. История снятой
        # с обслуживания полосы 61 по-прежнему присутствует в базе.
        with connect(self.db) as conn:
            conn.executemany(
                INSERT,
                [
                    ("23", BEGIN, "0", "visible-00000", "1"),
                    ("23", END, "1", "outside-period", "2"),
                    ("61", BEGIN, "0", "archived-vehicle", "archived-class"),
                ],
            )
            conn.executemany(
                """INSERT INTO log_events
                   (lane_id,event_key,event_ts,level,source,message,collected_at)
                   VALUES (?, 'event', ?, 'ERROR', 'reader', ?, 'test')""",
                [("23", BEGIN, "visible-event"), ("61", BEGIN, "archived-event")],
            )
        app = create_app()
        app.config.update(TESTING=True)
        self.anonymous = app.test_client()
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = "admin"
            session["_fresh"] = True

    def _json(self, route, **filters):
        response = self.client.get(route, query_string={**PERIOD, **filters})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.private)
        self.assertTrue(response.cache_control.no_store)
        return response.get_json()

    def _extra_rows(self, count):
        with connect(self.db) as conn:
            conn.executemany(
                INSERT,
                (("23", BEGIN, str(i), f"visible-{i:05d}", "1") for i in range(1, count + 1)),
            )

    def test_removed_lane_is_excluded_from_all_breakdowns_and_filter_options(self):
        summary = self._json("/summary/download/summary/json")
        self.assertEqual(summary["overall"]["total"], 1)
        self.assertEqual([lane["lane_id"] for lane in summary["lanes"]], ["23"])
        self.assertEqual(sum(row["total"] for row in summary["payment_breakdown"]), 1)
        self.assertEqual(sum(row["total"] for row in summary["timeline"]["hourly"]), 1)
        html = self.client.get("/summary", query_string=PERIOD).get_data(as_text=True)
        self.assertIn("visible-00000", html)
        self.assertNotIn("outside-period", html)
        self.assertNotIn("archived-vehicle", html)
        self.assertNotIn("archived-class", html)

    def test_unknown_lane_filter_never_expands_to_all_rows(self):
        for selected, count in [("61", 0), (["61", "23"], 1), ("all", 1)]:
            with self.subTest(selected=selected):
                summary = self._json("/summary/download/summary/json", lane_id=selected)
                self.assertEqual(summary["overall"]["total"], count)
                detail = self._json("/summary/download/detail/json", lane_id=selected)
                self.assertEqual(detail["total"], count)
                self.assertEqual([row["lane_id"] for row in detail["transactions"]], ["23"] * count)
                logs = self._json("/log-events/download/json", lane_id=selected)
                self.assertEqual(logs["summary"]["total"], count)
                self.assertEqual(
                    [event["message"] for event in logs["rows"]],
                    ["visible-event"] * count,
                )

    def test_removed_lane_is_not_available_by_direct_links(self):
        query = {
            "ts": BEGIN,
            "vehicleuuid": "archived-vehicle",
            "transaction_count": "0",
        }
        for path in [
            "/lane/61/statistics",
            "/lane/61/statistics/download/detail/json",
            "/lane/61/statistics/transaction",
            "/lane/61/statistics/transaction/json",
            "/lane/61/statistics/transaction/photo",
            "/log-events/group?lane_id=61&source=reader",
        ]:
            with self.subTest(path=path):
                response = self.client.get(path) if "?" in path else self.client.get(path, query_string=query)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(b"archived-vehicle", response.data)

    def test_lane_json_contains_only_public_lane_metadata(self):
        for scope in ("summary", "detail"):
            with self.subTest(scope=scope):
                payload = self._json(f"/lane/23/statistics/download/{scope}/json", lane_id="61")
                self.assertEqual(payload["lane"], {"id": "23", "name": "Полоса 23"})
                self.assertEqual(payload["filters"]["lane_id"], ["23"])
                self.assertNotIn("private.invalid", str(payload))
                self.assertNotIn("archived-vehicle", str(payload))

    def test_anonymous_health_keeps_paths_and_diagnostics_private(self):
        liveness = self.anonymous.get("/livez")
        self.assertEqual(liveness.status_code, 200)
        self.assertEqual(liveness.get_json()["status"], "ok")
        health = self.anonymous.get("/healthz")
        self.assertEqual(health.status_code, 503)
        self.assertEqual(set(health.get_json()), {"status", "version"})
        self.assertEqual(health.get_json()["status"], "degraded")
        self.assertTrue(health.cache_control.no_store)
        diagnostic = self.client.get("/healthz").get_json()
        self.assertEqual(diagnostic["ssh_key_path"], str(self.key))
        self.assertFalse(diagnostic["ssh_key_readable"])
        self.assertTrue(diagnostic["statistics_database"]["ready"])

    def test_anonymous_clients_cannot_download_reports_or_read_operations(self):
        for path in [
            "/summary/download/detail/json",
            "/lane/23/statistics/download/summary/json",
            "/log-events/download/json",
        ]:
            with self.subTest(path=path):
                denied = self.anonymous.get(path, query_string=PERIOD)
                self.assertEqual(denied.status_code, 302)
                self.assertEqual(denied.location, "/login")
        for path in ["/api/operations/active", "/api/operations/example"]:
            with self.subTest(path=path):
                denied = self.anonymous.get(path)
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(set(denied.get_json()), {"error"})
                self.assertTrue(denied.cache_control.no_store)

    def test_invalid_ranges_are_rejected_before_render_or_export(self):
        invalid = [
            {"start": BEGIN, "end": BEGIN},
            {"start": END, "end": BEGIN},
            {"start": BEGIN, "end": "2027-08-05T00:00:00"},
            {"start": BEGIN + "+03:00", "end": END},
            {"start_date": "31.02.2026", "end_date": "01.03.2026"},
        ]
        for path in [
            "/summary",
            "/lane/23/statistics",
            "/summary/download/detail/json",
            "/log-events",
        ]:
            for bounds in invalid:
                with self.subTest(path=path, bounds=bounds):
                    response = self.client.get(path, query_string={"range": "custom", **bounds})
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn(b"visible-00000", response.data)

    def test_page_bounds_stable_ties_and_repeated_filters(self):
        self._extra_rows(100)
        filters = {**PERIOD, "vehicle_class": ["1", "3"], "sort": "oldest"}
        for path in ["/summary", "/lane/23/statistics"]:
            with self.subTest(path=path):
                first = self.client.get(path, query_string={**filters, "page": "-9"}).get_data(as_text=True)
                self.assertIn("Страница 1 из 2", first)
                self.assertNotIn('rel="prev"', first)
                link = re.search(r'rel="next" href="([^"]+)"', first)
                self.assertIsNotNone(link)
                target = urlsplit(unescape(link[1]))
                self.assertEqual(target.path, path)
                self.assertEqual(target.fragment, "transactions")
                self.assertEqual(parse_qs(target.query)["vehicle_class"], ["1", "3"])
                self.assertEqual(parse_qs(target.query)["page"], ["2"])
                last = self.client.get(path, query_string={**filters, "page": "999999999999"}).get_data(
                    as_text=True
                )
                self.assertIn("Страница 2 из 2", last)
                self.assertNotIn('rel="next"', last)
                ids = re.findall(r"<code>(visible-[0-9]+)</code>", first + last)
                self.assertEqual(ids, [f"visible-{i:05d}" for i in range(101)])

    def test_oversized_download_is_rejected_instead_of_truncated(self):
        self._extra_rows(10_000)
        response = self.client.get("/summary/download/detail/json", query_string=PERIOD)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("Content-Disposition", response.headers)
        self.assertIn("10001", response.get_data(as_text=True))
