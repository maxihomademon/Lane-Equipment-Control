"""Получение фотографий проезда из MariaDB без копирования в SQLite.

Схема таблицы ``photos`` может отличаться между версиями ПО. Модуль проверяет
доступные столбцы, выбирает безопасные известные варианты и позволяет явно
переопределить их в ``config.yml``.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import pymysql

from .mariadb_enrichment import (
    MariaDBConfigurationError,
    normalize_record,
    open_mariadb_connection,
    resolve_mariadb_config,
)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")

_SCHEMA_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE: dict[tuple[str, str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_SCHEMA_CACHE_TTL_SECONDS = 300.0
_MAX_PHOTO_BYTES = 16 * 1024 * 1024
_MAX_STORED_BYTES = 24 * 1024 * 1024  # С учётом Base64 и заголовка data URI.
_MATCH_PRIORITY = ("vehicleuuid", "transaction_uuid", "transaction_id", "anpr_id")

DEFAULT_PHOTO_CONFIG: dict[str, Any] = {
    "enabled": True,
    "table": "photos",
    "allow_count_only": False,
    "limit": 20,
    "id_columns": ["id", "photo_id", "uuid", "UUID"],
    "blob_columns": [
        "photo",
        "image",
        "data",
        "content",
        "body",
        "bytes",
        "photo_data",
        "image_data",
    ],
    "mime_columns": ["mime_type", "mimetype", "content_type", "media_type"],
    "name_columns": ["filename", "file_name", "name", "type", "camera", "source"],
    "time_columns": ["dt", "created_at", "insert_dt", "timestamp", "photo_dt"],
    "url_columns": ["url", "photo_url", "image_url"],
    "match_columns": {
        "vehicleuuid": ["vehicleuuid", "vehicle_uuid"],
        "transaction_count": [
            "transaction_count",
            "transaction_no",
            "transaction_number",
        ],
        "transaction_id": ["transaction_id", "transactionid", "transaction_fk"],
        "transaction_uuid": ["transaction_uuid", "transactionuuid", "UUID", "uuid"],
        "anpr_id": ["anpr_id", "anprid"],
    },
}


@dataclass(frozen=True)
class PhotoSchema:
    """Автоматически определённая схема таблицы фотографий."""

    table: str
    id_column: str
    blob_column: str | None
    mime_column: str | None
    name_column: str | None
    time_column: str | None
    url_column: str | None
    match_pairs: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class PhotoQueryResult:
    """Результат чтения метаданных фотографий для интерфейса."""

    enabled: bool
    configured: bool
    connected: bool
    photos: tuple[dict[str, Any], ...] = ()
    error: str = ""
    schema: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "connected": self.connected,
            "photos": list(self.photos),
            "error": self.error,
            "schema": self.schema or {},
        }


def _merge_photo_config(mariadb_cfg: dict[str, Any]) -> dict[str, Any]:
    raw = mariadb_cfg.get("photos", {})
    if raw is False:
        return {"enabled": False}
    if raw and not isinstance(raw, dict):
        raise MariaDBConfigurationError("mariadb.photos должен быть YAML-объектом.")
    result = dict(DEFAULT_PHOTO_CONFIG)
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key == "match_columns" and isinstance(value, dict):
                merged = dict(DEFAULT_PHOTO_CONFIG["match_columns"])
                merged.update(value)
                result[key] = merged
            else:
                result[key] = value
    return result


def _safe_identifier(value: Any, title: str) -> str:
    text = str(value or "").strip()
    if not _IDENTIFIER_RE.fullmatch(text):
        raise MariaDBConfigurationError(f"Недопустимое имя {title}: {text!r}")
    return text


def _first_available(candidates: Any, columns: set[str]) -> str | None:
    for candidate in candidates or []:
        text = str(candidate)
        if text in columns:
            return _safe_identifier(text, "столбца photos")
    return None


def _transaction_values(item: dict[str, Any]) -> dict[str, str]:
    payload: dict[str, Any] = {}
    try:
        raw = item.get("mariadb_payload")
        if raw:
            parsed = raw if isinstance(raw, dict) else json.loads(str(raw))
            if isinstance(parsed, dict):
                payload = parsed
    except (TypeError, ValueError):
        payload = {}

    def first(*values: Any) -> str:
        for value in values:
            text = "" if value is None else str(value).strip()
            if text:
                return text
        return ""

    log_uuid = first(item.get("vehicleuuid"))
    stored_uuid = first(payload.get("vehicleuuid"))
    if log_uuid and stored_uuid and log_uuid.lower() != stored_uuid.lower():
        # Старый кеш мог содержать чужой результат поиска по счётчику.
        return {"vehicleuuid": log_uuid}

    return {
        "vehicleuuid": log_uuid or stored_uuid,
        "transaction_count": first(item.get("transaction_count"), payload.get("transaction_count")),
        "transaction_id": first(item.get("mariadb_id"), payload.get("id")),
        "transaction_uuid": first(item.get("mariadb_uuid"), payload.get("UUID"), payload.get("uuid")),
        "anpr_id": first(payload.get("anpr_id")),
    }


def _load_column_definitions(conn, table: str, cache_key: tuple[str, str, str, str]) -> list[dict[str, Any]]:
    """Кэшировать описание photos, чтобы не выполнять SHOW COLUMNS для каждого изображения."""
    now = time.monotonic()
    with _SCHEMA_CACHE_LOCK:
        cached = _SCHEMA_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return [dict(row) for row in cached[1]]
    with conn.cursor() as cursor:
        cursor.execute(f"SHOW COLUMNS FROM `{table}`")
        definitions = [dict(row) for row in cursor.fetchall()]
    with _SCHEMA_CACHE_LOCK:
        _SCHEMA_CACHE[cache_key] = (
            now + _SCHEMA_CACHE_TTL_SECONDS,
            [dict(row) for row in definitions],
        )
    return definitions


def _inspect_schema(
    conn, photo_cfg: dict[str, Any], item: dict[str, Any], mariadb_cfg: dict[str, Any]
) -> PhotoSchema:
    table = _safe_identifier(photo_cfg.get("table", "photos"), "таблицы photos")
    cache_key = (
        str(mariadb_cfg.get("host", "")),
        str(mariadb_cfg.get("port", 3306)),
        str(mariadb_cfg.get("database", "")),
        table,
    )
    definitions = _load_column_definitions(conn, table, cache_key)
    columns = {str(row.get("Field")) for row in definitions}
    primary = next(
        (str(row.get("Field")) for row in definitions if str(row.get("Key")) == "PRI"),
        None,
    )
    id_column = (
        str(photo_cfg.get("id_column") or "").strip()
        or primary
        or _first_available(photo_cfg.get("id_columns"), columns)
    )
    if not id_column or id_column not in columns:
        raise MariaDBConfigurationError(
            f"В таблице {table} не найден уникальный ID фотографии. "
            "Укажите mariadb_defaults.photos.id_column."
        )

    id_column = _safe_identifier(id_column, "идентификатора photos")
    values = _transaction_values(item)
    match_pairs: list[tuple[str, str, str]] = []
    match_cfg = photo_cfg.get("match_columns", {})
    if not isinstance(match_cfg, dict):
        raise MariaDBConfigurationError("photos.match_columns должен быть YAML-объектом.")
    # Список и скачивание должны использовать один и тот же самый сильный ключ.
    # Повторный счётчик нельзя добавлять к UUID через OR.
    available = columns - {id_column}
    has_strong_column = False
    for value_key in _MATCH_PRIORITY:
        column = _first_available(match_cfg.get(value_key), available)
        if not column:
            continue
        has_strong_column = True
        value = values.get(value_key, "")
        if value:
            match_pairs.append((column, value, value_key))
            break
    if not has_strong_column and photo_cfg.get("allow_count_only") is True:
        column = _first_available(match_cfg.get("transaction_count"), available)
        value = values.get("transaction_count", "")
        if column and value:
            match_pairs.append((column, value, "transaction_count"))
    if not match_pairs:
        raise MariaDBConfigurationError(
            f"Для таблицы {table} нет однозначной связи с проездом. "
            "Проверьте mariadb_defaults.photos.match_columns."
        )

    return PhotoSchema(
        table=table,
        id_column=id_column,
        blob_column=_first_available(photo_cfg.get("blob_columns"), columns),
        mime_column=_first_available(photo_cfg.get("mime_columns"), columns),
        name_column=_first_available(photo_cfg.get("name_columns"), columns),
        time_column=_first_available(photo_cfg.get("time_columns"), columns),
        url_column=_first_available(photo_cfg.get("url_columns"), columns),
        match_pairs=tuple(match_pairs),
    )


def _schema_dict(schema: PhotoSchema) -> dict[str, Any]:
    return {
        "table": schema.table,
        "id_column": schema.id_column,
        "blob_column": schema.blob_column or "",
        "mime_column": schema.mime_column or "",
        "name_column": schema.name_column or "",
        "time_column": schema.time_column or "",
        "url_column": schema.url_column or "",
        "match_columns": [pair[0] for pair in schema.match_pairs],
    }


def fetch_photo_metadata(app_config: Any, lane: dict[str, Any], item: dict[str, Any]) -> PhotoQueryResult:
    """Получить только лёгкие метаданные фотографий для страницы транзакции."""
    try:
        mariadb_cfg = resolve_mariadb_config(app_config, lane)
        if not mariadb_cfg.get("enabled"):
            return PhotoQueryResult(False, True, False)
        photo_cfg = _merge_photo_config(mariadb_cfg)
    except MariaDBConfigurationError as exc:
        return PhotoQueryResult(True, False, False, error=str(exc))
    if not photo_cfg.get("enabled"):
        return PhotoQueryResult(False, True, False)

    try:
        photo_connection_cfg = dict(mariadb_cfg)
        photo_connection_cfg["connect_timeout"] = min(int(mariadb_cfg.get("connect_timeout", 8)), 4)
        photo_connection_cfg["read_timeout"] = min(int(mariadb_cfg.get("read_timeout", 60)), 15)
        with open_mariadb_connection(photo_connection_cfg) as conn:
            schema = _inspect_schema(conn, photo_cfg, item, mariadb_cfg)
            selects = [f"`{schema.id_column}` AS photo_id"]
            if schema.name_column:
                selects.append(f"`{schema.name_column}` AS photo_name")
            else:
                selects.append("'' AS photo_name")
            if schema.time_column:
                selects.append(f"`{schema.time_column}` AS photo_ts")
            else:
                selects.append("NULL AS photo_ts")
            if schema.mime_column:
                selects.append(f"`{schema.mime_column}` AS mime_type")
            else:
                selects.append("'' AS mime_type")
            if schema.url_column:
                selects.append(f"`{schema.url_column}` AS external_url")
            else:
                selects.append("'' AS external_url")
            if schema.blob_column:
                selects.append(f"OCTET_LENGTH(`{schema.blob_column}`) AS size_bytes")
            else:
                selects.append("0 AS size_bytes")

            column, value, _ = schema.match_pairs[0]
            limit = max(1, min(int(photo_cfg.get("limit", 20)), 100))
            order = f"`{schema.time_column}` DESC, " if schema.time_column else ""
            sql = (
                f"SELECT {', '.join(selects)} FROM `{schema.table}` "
                f"WHERE `{column}`=%s ORDER BY {order}`{schema.id_column}` DESC LIMIT %s"
            )
            with conn.cursor() as cursor:
                cursor.execute(sql, [value, limit])
                rows = cursor.fetchall()

        photos: list[dict[str, Any]] = []
        for raw in rows:
            record = normalize_record(raw)
            external_url = str(record.get("external_url") or "")
            if external_url:
                parsed = urlparse(external_url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
                    external_url = ""
            photos.append(
                {
                    "photo_id": str(record["photo_id"]) if record.get("photo_id") is not None else "",
                    "name": str(record.get("photo_name") or "Фотография проезда"),
                    "timestamp": record.get("photo_ts"),
                    "mime_type": str(record.get("mime_type") or ""),
                    "size_bytes": int(record.get("size_bytes") or 0),
                    "external_url": external_url,
                    "blob_available": bool(
                        schema.blob_column and 0 < int(record.get("size_bytes") or 0) <= _MAX_STORED_BYTES
                    ),
                }
            )
        return PhotoQueryResult(True, True, True, tuple(photos), schema=_schema_dict(schema))
    except MariaDBConfigurationError as exc:
        return PhotoQueryResult(True, False, False, error=str(exc))
    except (OSError, ValueError, TypeError, pymysql.MySQLError) as exc:
        return PhotoQueryResult(True, True, False, error=str(exc))


def _decode_blob(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("data:") and "," in text:
            text = text.split(",", 1)[1]
        try:
            return base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            return b""
    return b""


def _guess_mime(data: bytes, configured: str) -> str:
    """Определять формат только по сигнатуре, не доверяя объявленному MIME."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def fetch_photo_blob(
    app_config: Any, lane: dict[str, Any], item: dict[str, Any], photo_id: str
) -> tuple[bytes, str]:
    """Получить одну фотографию по ID после повторной проверки схемы."""
    mariadb_cfg = resolve_mariadb_config(app_config, lane)
    if not mariadb_cfg.get("enabled") or not photo_id.strip():
        raise FileNotFoundError("Фотография недоступна.")
    photo_cfg = _merge_photo_config(mariadb_cfg)
    if not photo_cfg.get("enabled"):
        raise FileNotFoundError("Получение фотографий отключено.")
    photo_connection_cfg = dict(mariadb_cfg)
    photo_connection_cfg["connect_timeout"] = min(int(mariadb_cfg.get("connect_timeout", 8)), 4)
    photo_connection_cfg["read_timeout"] = min(int(mariadb_cfg.get("read_timeout", 60)), 15)
    with open_mariadb_connection(photo_connection_cfg) as conn:
        schema = _inspect_schema(conn, photo_cfg, item, mariadb_cfg)
        if not schema.blob_column:
            raise FileNotFoundError("В таблице photos не найден бинарный столбец изображения.")
        column, value, _ = schema.match_pairs[0]
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT `{schema.blob_column}` AS photo_blob FROM `{schema.table}` "
                f"WHERE `{schema.id_column}`=%s AND `{column}`=%s "
                f"AND OCTET_LENGTH(`{schema.blob_column}`) <= %s LIMIT 1",
                [photo_id, value, _MAX_STORED_BYTES],
            )
            row = cursor.fetchone()
    if not row:
        raise FileNotFoundError("Фотография не найдена.")
    data = _decode_blob(row.get("photo_blob"))
    if not data:
        raise FileNotFoundError("Фотография не содержит данных.")
    mime = _guess_mime(data, "")
    if mime == "application/octet-stream" or len(data) > _MAX_PHOTO_BYTES:
        raise FileNotFoundError("Неподдерживаемый формат или размер фотографии.")
    return data, mime
