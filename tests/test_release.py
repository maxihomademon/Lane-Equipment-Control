"""Проверки первоначальной настройки, валидации и фоновых операций."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from werkzeug.security import check_password_hash

from app.background_tasks import operation_store, submit_task
from app.config_loader import ConfigurationError, load_config
from app.operation_store import ActiveOperation, OperationStore
from app.web import create_app
from scripts.init_config import initialize

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "config.yml"


class ReleaseConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "config.yml"
        self.template = self.directory / "config.example.yml"

    def test_initialize_private_file_compatible_with_login(self):
        source = ROOT / "config" / "config.example.yml"
        self.template.write_bytes(source.read_bytes())
        password = secrets.token_urlsafe(24)
        with self.assertRaises(ConfigurationError):
            load_config(self.template)
        path = initialize(self.directory, password)
        self.assertEqual(path, self.path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        content = path.read_text(encoding="utf-8")
        self.assertNotIn(password, content)
        self.assertNotIn("__SET_PASSWORD_HASH__", content)
        cfg = load_config(path)
        self.assertTrue(check_password_hash(cfg.users[0]["password_hash"], password))
        self.assertTrue(cfg.ssh_defaults["strict_host_key_checking"])
        self.assertFalse(cfg.raw["mariadb_defaults"]["enabled"])
        with self.assertRaises(FileExistsError):
            initialize(self.directory, secrets.token_urlsafe(24))
        self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_invalid_input_never_leaves_a_partial_config(self):
        marker = "__SET_PASSWORD_HASH__"
        password = secrets.token_urlsafe(24)
        for template, value in (
            (marker, "short"),
            ("", password),
            (marker * 2, password),
        ):
            self.template.write_text(template, encoding="utf-8")
            with self.assertRaises(ValueError):
                initialize(self.directory, value)
            self.assertFalse(self.path.exists())

    def test_version_comes_from_the_installed_build(self):
        release = (ROOT / "BUILD_VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue(release)
        with patch.dict(os.environ, {"APP_BUILD_VERSION": "stale-image"}):
            self.assertEqual(load_config(FIXTURE).version, release)

    def test_duplicate_yaml_keys_rejected_before_last_value_wins(self):
        original = FIXTURE.read_text(encoding="utf-8")
        for duplicate in (
            "\napp:\n  title: Second\n",
            "\nextra:\n  flag: true\n  flag: false\n",
        ):
            self.path.write_text(original + duplicate, encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "Повторный ключ YAML"):
                load_config(self.path)

    def test_merge_keys_can_still_override_defaults(self):
        source = FIXTURE.read_text(encoding="utf-8")
        self.path.write_text(
            source + "\nbase: &base {port: 22, secure: true}\ncopy: {<<: *base, port: 2222}\n",
            encoding="utf-8",
        )
        self.assertEqual(load_config(self.path).raw["copy"], {"port": 2222, "secure": True})

    def _reject(self, raw):
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        with self.assertRaises(ConfigurationError):
            load_config(self.path)

    def test_duplicate_identifiers_are_rejected(self):
        raw = load_config(FIXTURE).raw
        for collection in (
            raw["auth"]["users"],
            raw["lanes"],
            raw["lanes"][0]["equipment"],
            raw["service_monitor"]["services"],
        ):
            collection.append(deepcopy(collection[0]))
            self._reject(raw)
            collection.pop()

    def test_wrong_types_and_invalid_values(self):
        original = load_config(FIXTURE).raw
        for section, key, value in (
            ("ssh_defaults", "strict_host_key_checking", "false"),
            ("ssh_defaults", "port", 65536),
            ("statistics", "enabled", 1),
            ("statistics", "timezone", "Invalid/Local"),
            ("service_monitor", "workers", 0),
            ("package_versions", "packages", "single"),
            ("mariadb_defaults", "photos", {"allow_count_only": "yes"}),
        ):
            with self.subTest(section=section, key=key):
                raw = deepcopy(original)
                raw[section][key] = value
                self._reject(raw)

    def test_unit_options_and_globs_are_rejected_at_all_entry_points(self):
        for unit in ("--all", "*.service", "nginx.service other"):
            with self.subTest(unit=unit):
                raw = load_config(FIXTURE).raw
                raw["lanes"][0]["equipment"][0]["service"] = unit
                self._reject(raw)
                raw = load_config(FIXTURE).raw
                raw["service_monitor"]["services"][0]["unit"] = unit
                self._reject(raw)
                raw = load_config(FIXTURE).raw
                raw["service_monitor"]["services"][0]["log"]["service"] = unit
                self._reject(raw)


class BackgroundReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "runtime.db"
        self.enterContext(patch.dict(os.environ, {"OPERATION_DB_PATH": str(self.path)}))
        self.store = operation_store()

    def test_service_and_equipment_restart_share_one_queue_entry(self):
        root = self.path.parent
        raw = load_config(FIXTURE).raw
        raw["lanes"][0]["equipment"][0]["service"] = "nginx"
        fixture = root / "config.yml"
        fixture.write_text(yaml.safe_dump(raw), encoding="utf-8")
        with (
            patch.dict(
                os.environ,
                CONFIG_PATH=str(fixture),
                SECRET_KEY=secrets.token_urlsafe(32),
                SESSION_COOKIE_SECURE="false",
                SERVICE_STATUS_DB_PATH=str(root / "services.db"),
                STATISTICS_DB_PATH=str(root / "statistics.db"),
            ),
            patch("app.background_tasks._EXECUTOR.submit") as queue,
        ):
            app = create_app()
            app.config.update(TESTING=True)
            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = "admin"
                session["_fresh"] = True
            service = "/lane/23/services/nginx"
            html = client.get(service).get_data(as_text=True)
            token = re.search(r'name="csrf_token" value="([^"]+)"', html)
            self.assertIsNotNone(token)
            self.assertEqual(client.post(service + "/restart").status_code, 400)
            queue.assert_not_called()
            data = {"csrf_token": token[1]}
            first = client.post(service + "/restart", data=data)
            second = client.post("/lane/23/equipment/test-device/restart", data=data)
            self.assertEqual(first.status_code, 302)
            self.assertEqual(first.location, second.location)
            queue.assert_called_once()
            self.assertEqual(len(self.store.active()), 1)

    def test_concurrent_stores_claim_the_same_resource_once(self):
        barrier = threading.Barrier(6, timeout=10)
        resource = "lane-1/nginx.service"

        def claim(_):
            store = OperationStore(self.path)
            barrier.wait()
            try:
                return store.create("restart", "Проверка", resource=resource)
            except ActiveOperation as active:
                return active.operation_id

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(claim, range(6)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual([op.id for op in self.store.active()], [ids[0]])
        other = self.store.create("restart", "Другая полоса", resource="lane-2/nginx.service")
        self.assertNotEqual(ids[0], other)
        self.store.finish(ids[0])
        self.assertNotEqual(self.store.create("restart", "Повтор", resource=resource), ids[0])

    def test_duplicate_submission_reuses_running_operation(self):
        started, release = threading.Event(), threading.Event()

        def wait_for_release(progress):
            progress(current=1, total=2)
            started.set()
            if not release.wait(10):
                raise TimeoutError("Не получен сигнал завершения")
            return {"exit_code": 0}

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch("app.background_tasks._EXECUTOR", pool),
        ):
            args = {
                "kind": "restart",
                "title": "Проверка",
                "resource": "lane-1/nginx.service",
            }
            first = submit_task(**args, task=wait_for_release)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.store.get(first).percent, 50)
                duplicate = Mock(return_value={})
                second = submit_task(**args, task=duplicate)
                self.assertEqual(first, second)
            finally:
                release.set()
        duplicate.assert_not_called()
        self.assertEqual(self.store.get(first).status, "completed")

    def test_nonzero_command_keeps_details_and_releases_resource(self):
        args = {
            "kind": "restart",
            "title": "Проверка",
            "resource": "lane-1/nginx.service",
        }
        details = {
            "exit_code": 5,
            "stdout": "private output",
            "stderr": "service missing",
        }
        with (
            self.assertLogs("lane-background-tasks", level="INFO") as logs,
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("app.background_tasks._EXECUTOR", pool),
        ):
            first = submit_task(**args, task=lambda _: details)
        op = self.store.get(first)
        self.assertEqual(op.status, "failed")
        self.assertIn("5", op.error)
        self.assertEqual(op.result, details)
        self.assertNotIn(details["stdout"], str([record.__dict__ for record in logs.records]))
        self.assertEqual(self.store.recent()[0].result, {})
        self.assertNotEqual(self.store.create(**args), first)

    def test_task_exception_frees_resource(self):
        with (
            self.assertLogs("lane-background-tasks", level="ERROR"),
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("app.background_tasks._EXECUTOR", pool),
        ):
            failed = submit_task(
                kind="status",
                title="Проверка",
                task=Mock(side_effect=RuntimeError("test failure")),
                resource="probe",
            )
        op = self.store.get(failed)
        self.assertEqual(op.status, "failed")
        self.assertIn("test failure", op.error)
        self.assertNotEqual(self.store.create("status", "Повтор", resource="probe"), failed)

    def test_executor_rejection_cannot_leave_queued_guard(self):
        with (
            patch(
                "app.background_tasks._EXECUTOR.submit",
                side_effect=RuntimeError("stopped"),
            ),
            self.assertRaises(RuntimeError),
        ):
            submit_task(kind="restart", title="Проверка", task=Mock(), resource="probe")
        self.assertEqual(self.store.active(), [])
        self.assertEqual(self.store.recent()[0].status, "failed")
        self.store.create("restart", "Повтор", resource="probe")

    def test_restart_reclaims_abandoned_guards_but_preserves_new_work(self):
        stale = self.store.create("restart", "Прервано", resource="stale")
        active = self.store.create("restart", "Выполняется", resource="active")
        self.store.start(active)
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute(
                    "UPDATE operations SET updated_at='2000-01-01T00:00:00' WHERE id=?",
                    (stale,),
                )
        finally:
            db.close()
        with patch("app.operation_store._INITIALIZED_PATHS", set()):
            reopened = OperationStore(self.path)
        self.assertEqual(reopened.get(stale).status, "failed")
        self.assertNotEqual(reopened.create("restart", "Повтор", resource="stale"), stale)
        with self.assertRaises(ActiveOperation) as duplicate:
            reopened.create("restart", "Дубликат", resource="active")
        self.assertEqual(duplicate.exception.operation_id, active)
