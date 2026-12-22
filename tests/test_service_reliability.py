"""Проверки протоколов SSH-команд и целостности снимков служб и пакетов."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app.config_loader import AppConfig
from app.errors import SSHExecutionError
from app.package_version_store import (
    cleanup_package_history,
    lane_package_current,
    lane_package_history,
    record_package_results,
)
from app.package_versions import (
    check_lane_packages,
    load_package_results,
    package_command,
    save_package_results,
    summarize_package_results,
)
from app.service_status_store import (
    cleanup_service_history,
    lane_service_history,
    lane_service_snapshot,
    record_service_results,
)
from app.service_statuses import (
    check_lane_services,
    effective_lane_services,
    parse_service_status_output,
    run_service_check,
    service_status_command,
)
from app.ssh_client import SSHResult

T1 = "2026-03-01T10:00:00"
T2 = "2026-03-01T10:30:00"
T3 = "2026-03-01T11:00:00"


def config() -> AppConfig:
    return AppConfig(
        raw={
            "service_monitor": {"services": ["nginx.service", "mariadb.service"]},
            "package_versions": {"packages": ["a", "b"]},
            "lanes": [
                {"id": "1", "ssh": {"host": "one.example"}},
                {"id": "2", "ssh": {"host": "two.example"}},
            ],
        },
        path=Path("config.yml"),
    )


class ProbeTests(unittest.TestCase):
    def test_posix_systemd_command_reads_snapshot_and_missing(self):
        services = effective_lane_services(config(), {"id": "1"})
        stub = """
systemctl() {
    for name; do :; done
    case "$name" in
      nginx.service) printf '%s\\n' ActiveState=active SubState=running UnitFileState=enabled LoadState=loaded ;;
      mariadb.service) printf '%s\\n' LoadState=not-found ActiveState=inactive; return 4 ;;
      *) return 2 ;;
    esac
}
"""
        result = subprocess.run(
            ["/bin/sh", "-c", stub + service_status_command(services)],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(len(result.stdout.splitlines()), 2)
        parsed = parse_service_status_output(result.stdout, services)
        self.assertEqual(parsed["nginx"]["status"], "active")
        self.assertEqual(parsed["nginx"]["unit_file_state"], "enabled")
        self.assertEqual(parsed["mariadb"]["status"], "not_found")

    def test_dpkg_query_treats_broken_metadata_as_unknown(self):
        stub = """
dpkg_query() {
    for name; do :; done
    case "$name" in
        a) printf 'installed 1.0' ;;
        b) return 1 ;;
        c) return 2 ;;
    esac
}
"""
        result = subprocess.run(
            [
                "/bin/sh",
                "-c",
                stub + package_command(["a", "b", "c"]).replace("dpkg-query", "dpkg_query"),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "a\tinstalled\t1.0",
                "b\tnot_installed\t-",
                "c\tunknown\t-",
            ],
        )

    @patch("app.service_statuses.SSHExecutor.run")
    def test_remote_failure_is_not_a_transport_failure(self, run):
        run.return_value = SSHResult("", "", "D-Bus unavailable", 1)
        cfg = config()
        result = check_lane_services(cfg, cfg.lanes[0])
        self.assertTrue(result["reachable"])
        self.assertEqual(result["services"]["nginx"]["status"], "unknown")
        self.assertEqual(result["services"]["nginx"]["error"], "D-Bus unavailable")

    @patch("app.service_statuses.SSHExecutor.run")
    def test_partial_response_does_not_hide_healthy_units(self, run):
        run.return_value = SSHResult(
            "",
            "__LANE_SERVICE_STATUS__\tnginx.service\tloaded\tactive\trunning\tenabled",
            "missing",
            1,
        )
        cfg = config()
        result = check_lane_services(cfg, cfg.lanes[0])
        self.assertEqual(result["services"]["nginx"]["error"], "")
        self.assertEqual(result["services"]["mariadb"]["error"], "missing")

    @patch("app.service_statuses.SSHExecutor.run", side_effect=SSHExecutionError("timeout"))
    def test_transport_failure_is_visible_per_service(self, run):
        payload = run_service_check(config(), ["2"])
        self.assertEqual(len(payload["items"]), 1)
        result = payload["items"][0]
        self.assertFalse(result["reachable"])
        self.assertEqual(result["services"]["nginx"]["status"], "ssh_error")
        self.assertEqual(result["services"]["mariadb"]["error"], "timeout")

    @patch("app.service_statuses.SSHExecutor.run")
    def test_empty_selection_never_probes_every_lane(self, run):
        self.assertEqual(run_service_check(config(), [])["items"], [])
        with self.assertRaises(ValueError):
            run_service_check(config(), ["wrong"])
        cfg = config()
        cfg.raw["service_monitor"]["enabled"] = False
        run_service_check(cfg)
        run.assert_not_called()

    @patch("app.package_versions.SSHExecutor.run")
    def test_unknown_package_error_is_local(self, run):
        run.return_value = SSHResult("", "a\tinstalled\t1\nb\tunknown\t-\n", "", 0)
        cfg = config()
        item = check_lane_packages(cfg, cfg.lanes[0], ["a", "b"])
        self.assertTrue(item["reachable"])
        self.assertEqual(item["packages"]["a"]["version"], "1")
        self.assertTrue(item["packages"]["b"]["error"])


def service_payload(at: str, unit: str, status: str):
    return {
        "checked_at": at,
        "items": [
            {
                "lane_id": "1",
                "reachable": True,
                "services": {"nginx": {"unit": unit, "status": status}},
            }
        ],
    }


def package_payload(at: str, lanes: list[str], packages: list[str], version: str):
    return {
        "schema_version": 1,
        "checked_at": at,
        "lane_ids": lanes,
        "packages": packages,
        "items": [
            {
                "lane_id": lane_id,
                "reachable": True,
                "packages": {name: {"status": "installed", "version": version} for name in packages},
            }
            for lane_id in lanes
        ],
    }


class StoreConsistencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "history #1.db"
        self.cfg = config()
        environment = patch.dict(
            os.environ,
            {
                "SERVICE_STATUS_DB_PATH": str(self.db),
                "PACKAGE_VERSION_HISTORY_DB_PATH": str(self.db),
                "PACKAGE_VERSION_CACHE_PATH": str(self.db.with_suffix(".json")),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_stale_service_observation_ignored_and_changed_unit_hidden(self):
        record_service_results(self.db, service_payload(T2, "nginx.service", "active"))
        self.assertEqual(
            record_service_results(self.db, service_payload(T1, "nginx.service", "failed")),
            0,
        )
        lane = self.cfg.lanes[0]
        self.assertEqual(lane_service_snapshot(self.cfg, lane)[0]["status"], "active")
        self.cfg.raw["service_monitor"]["services"] = [{"id": "nginx", "unit": "proxy.service"}]
        self.assertEqual(lane_service_snapshot(self.cfg, lane)[0]["status"], "not_checked")
        self.assertEqual(
            record_service_results(self.db, service_payload(T3, "proxy.service", "active")),
            1,
        )
        self.assertEqual(cleanup_service_history(self.db, datetime(2026, 4, 1)), 1)
        self.assertEqual(lane_service_history(self.db, "1", "nginx")[0]["unit_name"], "proxy.service")

    def test_service_writes_create_one_history_entry(self):
        payload = service_payload(T1, "nginx.service", "active")
        record_service_results(self.db, payload)
        changed = service_payload(T2, "nginx.service", "failed")
        with ThreadPoolExecutor(max_workers=4) as pool:
            changes = list(pool.map(lambda _: record_service_results(self.db, changed), range(8)))
        self.assertEqual(sum(changes), 1)
        self.assertEqual(len(lane_service_history(self.db, "1", "nginx")), 2)

    def test_single_lane_and_package_refresh_merge_with_other_results(self):
        initial = package_payload(T1, ["1", "2"], ["a", "b"], "1")
        save_package_results(self.cfg, initial)
        self.assertEqual(load_package_results(self.cfg), initial)
        record_package_results(self.db, initial)
        record_package_results(self.db, package_payload(T3, ["1"], ["a"], "3"))
        self.assertEqual(record_package_results(self.db, package_payload(T2, ["1"], ["a"], "2")), 0)
        data = load_package_results(self.cfg)
        self.assertEqual(data["checked_at"], T3)
        first, second = data["items"]
        self.assertEqual(first["packages"]["a"]["version"], "3")
        self.assertEqual(first["packages"]["b"]["version"], "1")
        self.assertEqual(second["packages"]["a"]["version"], "1")
        self.assertEqual(len(lane_package_history(self.db, "1")), 3)
        self.assertEqual(cleanup_package_history(self.db, datetime(2026, 4, 1)), 1)

    def test_excluded_package_does_not_inflate_denominator_or_ssh_errors(self):
        self.cfg.raw["lanes"][1]["package_versions"] = {"exclude_packages": ["b"]}
        payload = package_payload(T1, ["1", "2"], ["a", "b"], "1")
        payload["items"][1].update(
            {
                "reachable": False,
                "error": "failed",
                "packages": {
                    "a": {"status": "unknown"},
                    "b": {"status": "not_applicable"},
                },
            }
        )
        record_package_results(self.db, payload)
        self.assertEqual(lane_package_current(self.db, "2")[1]["status"], "not_applicable")
        summary = summarize_package_results(load_package_results(self.cfg))
        first, second = summary["packages"]
        self.assertEqual(first["errors"], 1)
        self.assertEqual(second["errors"], 0)
        self.assertEqual(second["version_metrics"]["1"], "1 (100.00%)")

    def test_parallel_cache_writes_are_atomic(self):
        payloads = [package_payload(T1, ["1"], ["a"], str(i)) for i in range(10)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda payload: save_package_results(self.cfg, payload), payloads))
        self.assertIn(load_package_results(self.cfg), payloads)
        self.assertFalse(list(self.db.parent.glob("*.tmp")))
