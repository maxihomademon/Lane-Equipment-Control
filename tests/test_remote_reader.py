"""Запуск команд чтения Driveway в локальном Bash без SSH и доступа к полосам."""

import gzip
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.antenna_report import (
    build_remote_log_date_range_command,
    build_remote_log_window_command,
    parse_remote_log_date_range,
)
from app.errors import SSHExecutionError

START = datetime(2026, 8, 3)
END = START + timedelta(days=1)
LOG_LINE = "2026-08-03 02:00:00,000 | ERROR | test | Ошибка"
ARCHIVE_LINE = "2026-08-02 23:59:59,999 |    WARN   | test | Предупреждение"
OLD_LINE = "2026-07-12 01:00:00,000 | ERROR | test | Архив"


class RemoteReaderTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = directory / "it's a folder $1"
        self.folder.mkdir()
        self.plain = self.folder / "driveway's $name.log"
        self.archive = self.folder / "driveway\nrotated.log.1.gz"
        self.plain.write_text(LOG_LINE, encoding="utf-8")
        self.archive.write_bytes(gzip.compress(f"{ARCHIVE_LINE}\n{OLD_LINE}".encode()))
        self.explicit = {"log": {"paths": [str(self.plain), str(self.folder / "missing"), str(self.archive)]}}
        self.discovery = {"log": {"directory": str(self.folder), "filename_pattern": "driveway*"}}

    @staticmethod
    def execute(command):
        return subprocess.run(
            ["/bin/sh", "-c", command],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    @staticmethod
    def commands(cfg):
        return (
            build_remote_log_window_command(cfg, START, END),
            build_remote_log_date_range_command(cfg),
        )

    def test_handles_quotes_newlines_rotation_and_missing_final_lf(self):
        for cfg in [self.explicit, self.discovery]:
            with self.subTest(cfg=cfg):
                window, dates = map(self.execute, self.commands(cfg))
                self.assertEqual(window.returncode, 0, window.stderr)
                self.assertCountEqual(window.stdout.splitlines(), [LOG_LINE, ARCHIVE_LINE])
                self.assertEqual(dates.returncode, 0, dates.stderr)
                self.assertEqual(dates.stdout.splitlines(), ["2026-07-12", "2026-08-03"])
                self.assertEqual(parse_remote_log_date_range(dates.stdout)[1], START.date())

    def test_empty_filter_is_successful(self):
        self.plain.write_text("2026-08-03 00:00:00,000 | INFO | test | unrelated\n")
        cfg = {"log": {"path": str(self.plain)}}
        window, dates = map(self.execute, self.commands(cfg))
        self.assertEqual(window.returncode, 0, window.stderr)
        self.assertEqual(window.stdout, "")
        self.assertEqual(dates.returncode, 0, dates.stderr)
        self.assertEqual(dates.stdout, "2026-08-03\n")
        self.plain.write_text("")
        for result in map(self.execute, self.commands(cfg)):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")

    def test_all_files_missing_is_failure(self):
        self.plain.unlink()
        self.archive.unlink()
        for cfg in [self.explicit, self.discovery]:
            for result in map(self.execute, self.commands(cfg)):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("LOG_FILES_MISSING", result.stderr)

    def test_gzip_read_failure_rejects_all_partial_results(self):
        self.archive.write_bytes(self.archive.read_bytes()[:-6])
        for cfg in [self.discovery, self.explicit]:
            for result in map(self.execute, self.commands(cfg)):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("gzip", result.stderr)

    def test_truncation_is_never_reported_as_success(self):
        cfg = {"log": {"path": str(self.plain)}, "max_output_bytes": len(LOG_LINE.encode()) + 1}
        result = self.execute(build_remote_log_window_command(cfg, START, END))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LOG_OUTPUT_LIMIT", result.stderr)
        self.assertEqual(result.stdout, "")
        cfg["max_output_bytes"] += 1
        result = self.execute(build_remote_log_window_command(cfg, START, END))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, LOG_LINE + "\n")

    def test_marker_is_literal(self):
        marker = "test's .* [tag] $val"
        hit = f"2026-08-03 00:00:00,000 | TRACE | {marker}"
        self.plain.write_text(f"{hit}\n2026-08-03 00:00:00,000 | TRACE | test's t")
        cfg = {"log": {"path": str(self.plain)}, "transaction_marker": marker}
        result = self.execute(build_remote_log_window_command(cfg, START, END))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, hit + "\n")

    def test_invalid_sources_fail_locally(self):
        for log in [
            {},
            {"path": "relative"},
            {"path": "/invalid\0"},
            {"directory": "/x", "filename_pattern": "a/b"},
        ]:
            with self.subTest(log=log):
                with self.assertRaises(SSHExecutionError):
                    build_remote_log_window_command({"log": log}, START, END)
                with self.assertRaises(SSHExecutionError):
                    build_remote_log_date_range_command({"log": log})
