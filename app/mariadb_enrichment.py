"""Дополнение транзакций данными MariaDB каждой полосы."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from .antenna_report import MatchResult, normalize_plate

LOG = logging.getLogger("lane-mariadb")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")
_COUNT_WINDOW_SECONDS = 300

MARIADB_TRANSACTION_COLUMNS: tuple[str, ...] = (
    "id",
    "vehicleuuid",
    "UUID",
    "operatorid",
    "turnuuid",
    "start_payment_dt",
    "dt",
    "transaction_count",
    "country",
    "society",
    "network",
    "plaza",
    "lane",
    "lane_mode",
    "vehicle_class",
    "device_add_vehicle",
    "device_set_class",
    "device_delete_vehicle",
    "entry_plaza",
    "entry_lane",
    "entry_dt",
    "modulation_code",
    "modulation_table_version",
    "fare_type",
    "fare_table_version",
    "fare",
    "mop_type",
    "mop_number",
    "mop_expires",
    "mop_observ_code",
    "passage_type",
    "pasage_observ_code",
    "receipt_number",
    "balance_before",
    "balance_after",
    "pre_classification",
    "post_classification",
    "iou_number",
    "travel_time",
    "travel_time_version",
    "recognition_time",
    "recognized_plate",
    "card_id",
    "terminal_id",
    "auth_number",
    "rrn",
    "response_code",
    "prev_id",
    "insertl1_dt",
    "device_id",
    "anpr_id",
)

_COMPARE_FIELDS: tuple[str, ...] = (
    "transaction_count",
    "lane_mode",
    "vehicle_class",
    "device_add_vehicle",
    "device_set_class",
    "device_delete_vehicle",
    "mop_type",
    "mop_number",
    "mop_observ_code",
    "pasage_observ_code",
    "recognized_plate",
)


class MariaDBConfigurationError(RuntimeError):
    """Ошибка настройки подключения или имени SQL-объекта."""


class MariaDBQueryError(RuntimeError):
    """Ошибка выполнения запроса к MariaDB полосы."""


@dataclass(frozen=True)
class MariaDBStatus:
    """Итог сопоставления набора транзакций с MariaDB."""

    enabled: bool
    configured: bool
    connected: bool
    total_rows: int
    matched_rows: int
    missing_rows: int
    mismatch_rows: int
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "connected": self.connected,
            "total_rows": self.total_rows,
            "matched_rows": self.matched_rows,
            "missing_rows": self.missing_rows,
            "mismatch_rows": self.mismatch_rows,
            "error": self.error,
        }


def _merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        old = result.get(key)
        if key == "photos" and old is False:
            old = {"enabled": False}
        if isinstance(old, dict) and isinstance(value, dict):
            result[key] = _merge_dicts(old, value)
        else:
            result[key] = value
    return result


def resolve_mariadb_config(app_config: Any, lane: dict[str, Any]) -> dict[str, Any]:
    """Объединить глобальные и индивидуальные параметры MariaDB полосы."""
    raw = getattr(app_config, "raw", app_config)
    defaults = raw.get("mariadb_defaults", {}) if isinstance(raw, dict) else {}
    lane_cfg = lane.get("mariadb", {})
    if lane_cfg is False:
        return {"enabled": False}
    if defaults and not isinstance(defaults, dict):
        raise MariaDBConfigurationError("mariadb_defaults должен быть YAML-объектом.")
    if lane_cfg and not isinstance(lane_cfg, dict):
        raise MariaDBConfigurationError(f"mariadb полосы {lane.get('id')} должен быть YAML-объектом.")
    cfg = _merge_dicts(
        defaults if isinstance(defaults, dict) else {},
        lane_cfg if isinstance(lane_cfg, dict) else {},
    )
    cfg.setdefault("enabled", False)
    cfg.setdefault("required", False)
    cfg.setdefault("port", 3306)
    cfg.setdefault("database", "lane")
    cfg.setdefault("table", "transactions")
    cfg.setdefault("connect_timeout", 8)
    cfg.setdefault("read_timeout", 60)
    cfg.setdefault("write_timeout", 30)
    cfg.setdefault("batch_size", 300)
    cfg.setdefault("charset", "utf8mb4")
    cfg.setdefault("user_env", "LANE_DB_USER")
    cfg.setdefault("password_env", "LANE_DB_PASSWORD")
    cfg.setdefault("host_from_lane_ssh", True)

    if not cfg.get("host") and cfg.get("host_from_lane_ssh", True):
        lane_ssh = lane.get("ssh", {})
        if isinstance(lane_ssh, dict):
            cfg["host"] = lane_ssh.get("host")

    user_env = str(cfg.get("user_env", "")).strip()
    password_env = str(cfg.get("password_env", "")).strip()
    cfg["resolved_user"] = str(cfg.get("user") or (os.getenv(user_env, "") if user_env else ""))
    cfg["resolved_password"] = str(
        cfg.get("password")
        if cfg.get("password") is not None
        else (os.getenv(password_env, "") if password_env else "")
    )
    return cfg


def _validate_config(cfg: dict[str, Any]) -> None:
    for key in ("database", "table"):
        value = str(cfg.get(key, ""))
        if not _IDENTIFIER_RE.fullmatch(value):
            raise MariaDBConfigurationError(f"Недопустимое имя MariaDB {key}: {value!r}")
    if not str(cfg.get("host") or "").strip():
        raise MariaDBConfigurationError("Не задан MariaDB host.")
    if not str(cfg.get("resolved_user") or "").strip():
        env_name = str(cfg.get("user_env", "LANE_DB_USER"))
        raise MariaDBConfigurationError(
            f"Не задан пользователь MariaDB. Укажите {env_name} в .env или user в config.yml."
        )


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    """Преобразовать значения MariaDB в JSON-совместимый словарь."""
    return {str(key): _json_value(value) for key, value in record.items()}


def record_to_json(record: dict[str, Any] | None) -> str:
    """Сериализовать запись MariaDB в стабильный JSON."""
    return json.dumps(record or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def open_mariadb_connection(cfg: dict[str, Any]):
    """Открыть настроенное соединение MariaDB для транзакций и фотографий."""
    if cfg.get("enabled") is False:
        raise MariaDBConfigurationError("Интеграция с MariaDB отключена.")
    _validate_config(cfg)
    return pymysql.connect(
        host=str(cfg["host"]),
        port=int(cfg.get("port", 3306)),
        user=str(cfg["resolved_user"]),
        password=str(cfg.get("resolved_password", "")),
        database=str(cfg["database"]),
        charset=str(cfg.get("charset", "utf8mb4")),
        connect_timeout=max(1, min(int(cfg.get("connect_timeout", 8)), 120)),
        read_timeout=max(1, min(int(cfg.get("read_timeout", 60)), 3600)),
        write_timeout=max(1, min(int(cfg.get("write_timeout", 30)), 3600)),
        cursorclass=DictCursor,
        autocommit=True,
    )


def _chunks(values: list[str], size: int) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _key(value: Any) -> str:
    """Сохранить нулевой счётчик и нормализовать регистр UUID."""
    return "" if value is None else str(value).strip().lower()


def _unresolved_counts(rows: list[MatchResult], by_uuid: dict[str, dict[str, Any]]) -> list[str]:
    """Собрать уникальные номера за один проход по несопоставленным строкам."""
    return list(
        dict.fromkeys(
            _key(row.transaction.transaction_count)
            for row in rows
            if _key(row.transaction.transaction_count) and _key(row.transaction.vehicleuuid) not in by_uuid
        )
    )


def fetch_transaction_records(
    app_config: Any,
    lane: dict[str, Any],
    rows: Iterable[MatchResult],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], MariaDBStatus]:
    """Получить записи transactions для набора логовых транзакций."""
    materialized = list(rows)
    cfg = resolve_mariadb_config(app_config, lane)
    if not bool(cfg.get("enabled", False)):
        return (
            {},
            {},
            MariaDBStatus(False, False, False, len(materialized), 0, len(materialized), 0),
        )

    try:
        _validate_config(cfg)
    except MariaDBConfigurationError as exc:
        status = MariaDBStatus(True, False, False, len(materialized), 0, len(materialized), 0, str(exc))
        if bool(cfg.get("required", False)):
            raise
        return {}, {}, status

    uuids = list(
        dict.fromkeys(
            row.transaction.vehicleuuid.strip() for row in materialized if _key(row.transaction.vehicleuuid)
        )
    )
    if not uuids and not _unresolved_counts(materialized, {}):
        return (
            {},
            {},
            MariaDBStatus(True, True, False, len(materialized), 0, len(materialized), 0),
        )

    table = str(cfg["table"])
    columns_sql = ", ".join(f"`{column}`" for column in MARIADB_TRANSACTION_COLUMNS)
    batch_size = max(1, min(int(cfg.get("batch_size", 300)), 1000))
    by_uuid: dict[str, dict[str, Any]] = {}
    by_count: dict[str, list[dict[str, Any]]] = {}

    lane_value = _key(lane.get("id"))
    try:
        with open_mariadb_connection(cfg) as conn, conn.cursor() as cursor:
            for batch in _chunks(uuids, batch_size):
                placeholders = ",".join(["%s"] * len(batch))
                cursor.execute(
                    f"SELECT {columns_sql} FROM `{table}` WHERE `vehicleuuid` IN ({placeholders})",
                    batch,
                )
                for raw in cursor.fetchall():
                    record = normalize_record(raw)
                    key = _key(record.get("vehicleuuid"))
                    if not key:
                        continue
                    existing = by_uuid.get(key)
                    if existing is None or str(record.get("insertl1_dt") or "") >= str(
                        existing.get("insertl1_dt") or ""
                    ):
                        by_uuid[key] = record

            # Счётчик локален для полосы и может повторяться, в том числе в
            # одной выборке с другой строкой, уже сопоставленной по UUID.
            missing_counts = _unresolved_counts(materialized, by_uuid) if lane_value else []
            for batch in _chunks(missing_counts, batch_size):
                placeholders = ",".join(["%s"] * len(batch))
                cursor.execute(
                    f"SELECT {columns_sql} FROM `{table}` "
                    f"WHERE `transaction_count` IN ({placeholders}) AND `lane`=%s",
                    [*batch, lane_value],
                )
                for raw in cursor.fetchall():
                    record = normalize_record(raw)
                    key = _key(record.get("transaction_count"))
                    if key:
                        by_count.setdefault(key, []).append(record)
    except (OSError, ValueError, TypeError, pymysql.MySQLError) as exc:
        message = f"MariaDB {cfg.get('host')}:{cfg.get('port')}/{cfg.get('database')}: {exc}"
        if bool(cfg.get("required", False)):
            raise MariaDBQueryError(message) from exc
        return (
            {},
            {},
            MariaDBStatus(True, True, False, len(materialized), 0, len(materialized), 0, message),
        )

    matched = 0
    mismatch = 0
    for row in materialized:
        record = _select_record(row, by_uuid, by_count)
        if record:
            matched += 1
            if compare_record(row, record)[0]:
                mismatch += 1
    return (
        by_uuid,
        by_count,
        MariaDBStatus(
            True,
            True,
            True,
            len(materialized),
            matched,
            len(materialized) - matched,
            mismatch,
        ),
    )


def _normalize_compare(field: str, value: Any) -> str:
    text = "" if value is None else str(value).strip()
    if field == "recognized_plate":
        return normalize_plate(text)
    return text


def _parse_record_datetime(record: dict[str, Any]) -> datetime | None:
    for field in ("insertl1_dt", "dt", "start_payment_dt"):
        value = str(record.get(field) or "").strip()
        if not value:
            continue
        try:
            return datetime.fromisoformat(value).replace(tzinfo=None)
        except ValueError:
            continue
    return None


def _select_record(
    row: MatchResult,
    by_uuid: dict[str, dict[str, Any]],
    by_count: dict[str, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    uuid = _key(row.transaction.vehicleuuid)
    direct = by_uuid.get(uuid) if uuid else None
    if direct is not None:
        return direct

    count = _key(row.transaction.transaction_count)
    if not count:
        return None
    selected: dict[str, Any] | None = None
    for record in by_count.get(count, []):
        record_uuid = _key(record.get("vehicleuuid"))
        if uuid and record_uuid and uuid != record_uuid:
            continue
        record_time = _parse_record_datetime(record)
        if record_time is None:
            continue
        delta = abs((record_time - row.transaction.timestamp).total_seconds())
        if delta > _COUNT_WINDOW_SECONDS:
            continue
        if selected is not None:
            # При нескольких совместимых строках выбирать ближайшую рискованно.
            return None
        selected = record
    return selected


def compare_record(row: MatchResult, record: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Найти расхождения и поля, дополняемые из MariaDB."""
    mismatches: list[str] = []
    enriched: list[str] = []
    for field in _COMPARE_FIELDS:
        log_value = getattr(row.transaction, field, "")
        db_value = record.get(field)
        log_norm = _normalize_compare(field, log_value)
        db_norm = _normalize_compare(field, db_value)
        if not log_norm and db_norm:
            enriched.append(field)
        elif log_norm and db_norm and log_norm != db_norm:
            mismatches.append(field)
    return tuple(mismatches), tuple(enriched)


def enrich_rows(
    app_config: Any,
    lane: dict[str, Any],
    rows: Iterable[MatchResult],
) -> tuple[list[MatchResult], MariaDBStatus]:
    """Дополнить результаты парсинга данными MariaDB без замены логов."""
    materialized = list(rows)
    by_uuid, by_count, status = fetch_transaction_records(app_config, lane, materialized)
    if not status.connected:
        row_status = (
            "disabled" if not status.enabled else ("not_configured" if not status.configured else "error")
        )
        return [replace(row, mariadb_status=row_status) for row in materialized], status

    enriched_rows: list[MatchResult] = []
    for row in materialized:
        record = _select_record(row, by_uuid, by_count)
        if not record:
            enriched_rows.append(replace(row, mariadb_status="not_found"))
            continue
        mismatches, enriched = compare_record(row, record)
        enriched_rows.append(
            replace(
                row,
                mariadb_record=record,
                mariadb_mismatches=mismatches,
                mariadb_enriched_fields=enriched,
                mariadb_status="mismatch" if mismatches else "matched",
            )
        )
    return enriched_rows, status
