"""Проверка соответствия логов, строк MariaDB и фотографий одной транзакции."""

from __future__ import annotations

import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

from app.antenna_report import MatchResult, Transaction
from app.mariadb_enrichment import (
    MARIADB_TRANSACTION_COLUMNS,
    _select_record,
    _unresolved_counts,
    enrich_rows,
)
from app.mariadb_photos import (
    MariaDBConfigurationError,
    _inspect_schema,
    _merge_photo_config,
    fetch_photo_blob,
    fetch_photo_metadata,
)

CFG = {"mariadb_defaults": {"enabled": True, "host": "db.example", "user": "reader"}}
LANE = {"id": "7"}
ITEM = {"vehicleuuid": "v-1", "mariadb_id": "11", "transaction_count": "23"}
NOW = "2026-07-14 08:00:00"


def match(uuid="v-1", count="23"):
    tx = Transaction(
        timestamp=datetime.fromisoformat(NOW),
        line="",
        vehicleuuid=uuid,
        transaction_count=count,
        mop_number="",
        recognized_plate="",
        lane_mode="",
        mop_type="",
        mop_observ_code="",
        pasage_observ_code="",
        vehicle_class="",
        device_add_vehicle="",
        device_set_class="",
        device_delete_vehicle="",
    )
    return MatchResult(tx, None, None, None, "", None, None, "")


class LocalSQL:
    """Исполнить SQL выборки на синтетических данных с DB-API плейсхолдерами SQLite."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row

    @contextmanager
    def connect(self, _cfg):
        yield self

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, query, parameters):
        self.result = self.db.execute(query.replace("%s", "?"), parameters)

    def fetchone(self):
        row = self.result.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.result.fetchall()]


class TransactionIntegrityTests(unittest.TestCase):
    def test_same_count_different_uuid_never_matches(self):
        record = {"vehicleuuid": "v-2", "dt": NOW}
        self.assertIsNone(_select_record(match(), {}, {"23": [record]}))

    def test_fallback_requires_one_compatible_record_in_window(self):
        row = match()
        valid = {"dt": "2026-07-14 08:05:00"}
        far = {"dt": "2026-07-14 08:05:01"}
        self.assertEqual(_select_record(row, {}, {"23": [far, valid]}), valid)
        self.assertIsNone(_select_record(row, {}, {"23": [valid, {"dt": NOW}]}))
        self.assertIsNone(_select_record(row, {}, {"23": [far, {}]}))

    def test_unresolved_counts_deduplicate_without_losing_reused_number(self):
        rows = [match("v-1"), match("v-2"), match("v-3"), match("v-4", "0")]
        self.assertEqual(_unresolved_counts(rows, {"v-1": {"id": 1}}), ["23", "0"])

    def test_batch_fallback_obeys_lane_and_uuid(self):
        sql = LocalSQL()
        self.addCleanup(sql.db.close)
        columns = ", ".join(f"`{name}`" for name in MARIADB_TRANSACTION_COLUMNS)
        sql.db.execute(f"CREATE TABLE transactions ({columns})")
        sql.db.executemany(
            "INSERT INTO transactions (id, lane, vehicleuuid, transaction_count, dt) VALUES (?,?,?,?,?)",
            [
                (11, "7", "v-1", "23", NOW),
                (12, "7", None, "23", NOW),
                (13, "8", None, "23", NOW),
                (14, "7", "other", "24", NOW),
            ],
        )
        with patch("app.mariadb_enrichment.open_mariadb_connection", sql.connect):
            rows, summary = enrich_rows(CFG, LANE, [match(), match("v-2"), match("v-4", "24")])
        self.assertTrue(summary.connected)
        self.assertEqual((summary.matched_rows, summary.missing_rows), (2, 1))
        self.assertEqual(rows[0].mariadb_record["id"], 11)
        self.assertEqual(rows[1].mariadb_record["id"], 12)
        self.assertEqual(rows[2].mariadb_status, "not_found")

    @patch("app.mariadb_enrichment.open_mariadb_connection")
    def test_disabled_transaction_integration_never_connects(self, connect):
        rows, status = enrich_rows(CFG, {"mariadb": False}, [match()])
        self.assertFalse(status.enabled)
        self.assertEqual(rows[0].mariadb_status, "disabled")
        connect.assert_not_called()


class PhotoIntegrityTests(unittest.TestCase):
    def setUp(self):
        sql = LocalSQL()
        self.addCleanup(sql.db.close)
        sql.db.execute(
            "CREATE TABLE photos (id TEXT PRIMARY KEY, vehicleuuid, transaction_count, transaction_id, photo, mime_type)"
        )
        sql.db.executemany(
            "INSERT INTO photos VALUES (?,?,?,?,?,?)",
            [
                ("1", "v-1", "23", "11", b"GIF89a-test", "image/svg+xml"),
                ("2", "v-2", "23", "11", b"GIF89a-other", "image/gif"),
                ("3", "v-1", "23", "11", b"<svg></svg>", "image/png"),
                ("4", "v-1", "23", "11", b"<html></html>", "image/jpeg"),
            ],
        )
        self.enterContext(patch("app.mariadb_photos.open_mariadb_connection", sql.connect))
        self.fields = self.enterContext(patch("app.mariadb_photos._load_column_definitions"))
        self.fields.return_value = [
            {"Field": name}
            for name in (
                "id",
                "vehicleuuid",
                "transaction_count",
                "transaction_id",
                "photo",
                "mime_type",
            )
        ]

    def test_listing_and_download_enforce_same_vehicle_uuid(self):
        result = fetch_photo_metadata(CFG, LANE, ITEM)
        self.assertEqual(result.error, "")
        self.assertEqual({photo["photo_id"] for photo in result.photos}, {"1", "3", "4"})
        self.assertEqual(fetch_photo_blob(CFG, LANE, ITEM, "1"), (b"GIF89a-test", "image/gif"))
        with self.assertRaises(FileNotFoundError):
            fetch_photo_blob(CFG, LANE, ITEM, "2")

    def test_active_content_refused_even_with_declared_image_type(self):
        for photo_id in ("3", "4"):
            with self.subTest(photo_id=photo_id), self.assertRaises(FileNotFoundError):
                fetch_photo_blob(CFG, LANE, ITEM, photo_id)

    def test_missing_photo_id_or_disabled_integration_skips_database(self):
        cases = [
            ({}, LANE),
            (CFG, {"mariadb": False}),
            (CFG, {"mariadb": {"photos": False}}),
            (
                {"mariadb_defaults": {"enabled": True, "photos": {"enabled": False}}},
                {"mariadb": {"photos": {"limit": 1}}},
            ),
        ]
        with patch("app.mariadb_photos.open_mariadb_connection") as connect:
            for cfg, lane in cases:
                self.assertFalse(fetch_photo_metadata(cfg, lane, ITEM).enabled)
                with self.assertRaises(FileNotFoundError):
                    fetch_photo_blob(cfg, lane, ITEM, "1")
            with self.assertRaises(FileNotFoundError):
                fetch_photo_blob(CFG, LANE, ITEM, "")
            connect.assert_not_called()

    def test_count_only_requires_opt_in_and_absence_of_stronger_columns(self):
        self.fields.return_value = [{"Field": "id"}, {"Field": "transaction_count"}]
        with self.assertRaises(MariaDBConfigurationError):
            _inspect_schema(None, _merge_photo_config({}), ITEM, {})
        settings = _merge_photo_config({"photos": {"allow_count_only": True}})
        schema = _inspect_schema(None, settings, ITEM, {})
        self.assertEqual(schema.match_pairs, (("transaction_count", "23", "transaction_count"),))
        self.fields.return_value.append({"Field": "vehicleuuid"})
        with self.assertRaises(MariaDBConfigurationError):
            _inspect_schema(None, settings, {"transaction_count": "23"}, {})

    def test_legacy_conflict_cannot_use_another_transactions_id(self):
        self.fields.return_value = [{"Field": "id"}, {"Field": "transaction_id"}]
        item = {**ITEM, "mariadb_payload": '{"vehicleuuid":"v-2","id":11}'}
        with self.assertRaises(MariaDBConfigurationError):
            _inspect_schema(None, _merge_photo_config({}), item, {})

    @patch("app.mariadb_photos._MAX_PHOTO_BYTES", 5)
    def test_oversized_photo_rejected(self):
        with self.assertRaises(FileNotFoundError):
            fetch_photo_blob(CFG, LANE, ITEM, "1")
