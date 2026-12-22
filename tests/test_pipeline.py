"""Сквозной тест журнала Driveway, обработки статистики и интерфейса Flask."""

import os
import re
import secrets
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml
from werkzeug.security import generate_password_hash

from app.collector import collect_once
from app.operation_store import OperationStore
from app.ssh_client import SSHExecutor, SSHResult
from app.statistics_db import connect_readonly
from app.web import create_app

NORMAL = "11111111-1111-1111-1111-111111111111"
SPECIAL = "22222222-2222-2222-2222-222222222222"


def _run_locally(_executor, command, max_output_bytes=None):
    """Выполнить сгенерированную приложением команду без сетевого подключения."""
    completed = subprocess.run(
        ["/bin/sh", "-c", command],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if max_output_bytes and len(completed.stdout.encode()) > max_output_bytes:
        raise AssertionError("Превышен лимит вывода команды")
    return SSHResult(command, completed.stdout, completed.stderr, completed.returncode)


def _write_driveway_log(path):
    """Два проезда с разными кодами, одна пара чтений антенн и одно предупреждение."""
    start = datetime.now(ZoneInfo("Europe/Moscow")) - timedelta(minutes=5)
    marker = "write_transaction | write_transaction_query sql=INSERT INTO transactions SET"
    lines = [
        "TRACE | antenna | Start validation for OBU with LID: A and PAN: 999 from entry_antenna",
        "TRACE | antenna | Start validation for OBU with LID: B and PAN: 999 from payment_antenna",
        f"TRACE | {marker} vehicleuuid='{NORMAL}', transaction_count=1, mop_number='999', pasage_observ_code=0",
        "WARNING | test | Synthetic warning",
        f"TRACE | {marker} vehicleuuid='{SPECIAL}', transaction_count=2, mop_number='888', pasage_observ_code=1",
    ]
    path.write_text(
        "".join(
            f"{start + timedelta(seconds=index):%Y-%m-%d %H:%M:%S},000 | {line}\n"
            for index, line in enumerate(lines)
        ),
        encoding="utf-8",
    )


class StatisticsPipelineTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = root / "statistics.db"
        self.runtime = root / "runtime.db"
        self.password = secrets.token_urlsafe(24)
        log = root / "driveway.log"
        _write_driveway_log(log)
        fixture = Path(__file__).parent / "fixtures" / "config.yml"
        config = yaml.safe_load(fixture.read_text(encoding="utf-8"))
        config["auth"]["users"][0]["password_hash"] = generate_password_hash(self.password)
        config["lanes"][0]["antenna_report"] = {"log": {"path": str(log)}}
        config["statistics"].update(
            database_path=str(self.db),
            full_archive_backfill=True,
            refresh_overlap_hours=26,
            backfill_chunk_days=2,
        )
        config["service_monitor"]["database_path"] = str(root / "services.db")
        config["package_versions"].update(
            cache_path=str(root / "packages.json"),
            history_db_path=str(root / "packages.db"),
        )
        config_path = root / "config.yml"
        config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        self.enterContext(
            patch.dict(
                os.environ,
                CONFIG_PATH=str(config_path),
                STATISTICS_DB_PATH=str(self.db),
                OPERATION_DB_PATH=str(self.runtime),
                SERVICE_STATUS_DB_PATH=str(root / "services.db"),
                PACKAGE_VERSION_HISTORY_DB_PATH=str(root / "packages.db"),
                PACKAGE_VERSION_CACHE_PATH=str(root / "packages.json"),
                SECRET_KEY=secrets.token_urlsafe(32),
                SESSION_COOKIE_SECURE="false",
            )
        )

    def test_driveway_to_authenticated_reports_and_idempotent_refresh(self):
        with patch.object(SSHExecutor, "run", autospec=True, side_effect=_run_locally) as run:
            initial = collect_once(startup=True)
            repeat = collect_once(startup=False)
        self.assertEqual((initial.errors, repeat.errors), (0, 0))
        self.assertGreaterEqual(run.call_count, 4)
        self.assertEqual((repeat.transactions, repeat.log_events), (2, 1))
        self.assertTrue(self.runtime.is_file())
        self.assertEqual([op.status for op in OperationStore().recent()], ["completed", "completed"])
        with connect_readonly(self.db) as conn:
            rows = conn.execute("SELECT vehicleuuid, antenna_code FROM transactions ORDER BY vehicleuuid")
            self.assertEqual([tuple(row) for row in rows], [(NORMAL, "both"), (SPECIAL, "neither")])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM log_events").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT backfill_complete FROM collection_state").fetchone()[0],
                1,
            )

        app = create_app()
        app.config.update(TESTING=True)
        client = app.test_client()
        self.assertEqual(client.get("/summary").status_code, 302)
        form = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', form)
        self.assertIsNotNone(token)
        login = client.post(
            "/login",
            data={
                "username": "admin",
                "password": self.password,
                "csrf_token": token[1],
            },
        )
        self.assertEqual(login.status_code, 302)
        self.assertEqual(login.location, "/")

        all_codes = {"range": "hour", "filters_applied": "1"}
        summary = client.get("/summary", query_string=all_codes)
        self.assertEqual(summary.status_code, 200)
        html = summary.get_data(as_text=True)
        self.assertIn('class="large-total">2 (100.00%)', html)
        self.assertIn("1 (50.00%)", html)
        self.assertIn(NORMAL, html)
        self.assertIn(SPECIAL, html)

        only_missing = {**all_codes, "antenna_code": "neither"}
        lane = client.get("/lane/23/statistics", query_string=only_missing)
        self.assertEqual(lane.status_code, 200)
        html = lane.get_data(as_text=True)
        self.assertIn('class="large-total">1 (100.00%)', html)
        self.assertIn(SPECIAL, html)
        self.assertNotIn(NORMAL, html)

        for query, expected in [({"range": "hour"}, NORMAL), (only_missing, SPECIAL)]:
            with self.subTest(query=query):
                export = client.get("/summary/download/detail/json", query_string=query)
                self.assertEqual(export.status_code, 200)
                payload = export.get_json()
                self.assertEqual(payload["total"], 1)
                self.assertEqual([row["vehicleuuid"] for row in payload["transactions"]], [expected])
