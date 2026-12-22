"""Хранение текущих и исторических версий пакетов контроллеров полос."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


def history_database_path(config: Any | None = None) -> Path:
    """Определить путь отдельной SQLite с историей пакетов."""
    override = os.getenv("PACKAGE_VERSION_HISTORY_DB_PATH", "").strip()
    if override:
        return Path(override)
    if config is not None:
        raw = getattr(config, "raw", config)
        section = raw.get("package_versions", {}) if isinstance(raw, dict) else {}
        if isinstance(section, dict) and section.get("history_db_path"):
            return Path(str(section["history_db_path"]))
    return Path("/data/package_versions.db")


@contextmanager
def connect_history(path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть SQLite истории пакетов и обязательно закрыть соединение."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@contextmanager
def connect_history_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть историю пакетов только для чтения без миграции схемы."""
    if not path.exists():
        raise FileNotFoundError(path)
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=3)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=3000")
    try:
        yield connection
    finally:
        connection.close()


def init_package_history(path: Path) -> None:
    """Создать компактную схему текущих значений и истории изменений."""
    with connect_history(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS package_version_current (
                lane_id TEXT NOT NULL,
                package_name TEXT NOT NULL,
                status TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                reachable INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                checked_at TEXT NOT NULL,
                changed_at TEXT NOT NULL,
                PRIMARY KEY (lane_id, package_name)
            );

            CREATE TABLE IF NOT EXISTS package_version_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane_id TEXT NOT NULL,
                package_name TEXT NOT NULL,
                status TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                reachable INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_package_current_lane
                ON package_version_current(lane_id, package_name);
            CREATE INDEX IF NOT EXISTS idx_package_history_lane_time
                ON package_version_history(lane_id, first_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_package_history_package_time
                ON package_version_history(lane_id, package_name, first_seen_at DESC);
            """
        )


def _state_tuple(status: str, version: str, reachable: bool, error: str) -> tuple[str, str, int, str]:
    """Нормализовать состояние пакета для точного сравнения изменений."""
    return status, version, int(bool(reachable)), error


def record_package_results(path: Path, payload: dict[str, Any]) -> int:
    """Сохранить снимок и создать историю только при изменении состояния."""
    init_package_history(path)
    checked_at = str(payload.get("checked_at") or datetime.now().isoformat(timespec="seconds"))
    changes = 0
    with connect_history(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for item in payload.get("items", []):
            lane_id = str(item.get("lane_id") or "")
            reachable = bool(item.get("reachable"))
            host_error = str(item.get("error") or "")[:4000]
            for package_name, package_info in item.get("packages", {}).items():
                status = str(package_info.get("status") or "unknown")
                version = str(package_info.get("version") or "")
                error = str(package_info.get("error") or "")[:4000]
                if status == "not_applicable":
                    error = ""
                elif host_error and not reachable:
                    status = "ssh_error"
                    error = host_error
                current = connection.execute(
                    """SELECT status,version,reachable,error,checked_at,changed_at
                       FROM package_version_current
                       WHERE lane_id=? AND package_name=?""",
                    (lane_id, str(package_name)),
                ).fetchone()
                if current is not None and current["checked_at"] > checked_at:
                    continue
                new_state = _state_tuple(status, version, reachable, error)
                old_state = (
                    _state_tuple(
                        str(current["status"]),
                        str(current["version"]),
                        bool(current["reachable"]),
                        str(current["error"]),
                    )
                    if current is not None
                    else None
                )
                if old_state != new_state:
                    changes += 1
                    connection.execute(
                        """INSERT INTO package_version_history
                           (lane_id,package_name,status,version,reachable,error,first_seen_at,last_seen_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            lane_id,
                            str(package_name),
                            status,
                            version,
                            int(reachable),
                            error,
                            checked_at,
                            checked_at,
                        ),
                    )
                    changed_at = checked_at
                else:
                    changed_at = str(current["changed_at"])
                    connection.execute(
                        """UPDATE package_version_history SET last_seen_at=?
                           WHERE id=(SELECT id FROM package_version_history
                                    WHERE lane_id=? AND package_name=?
                                    ORDER BY first_seen_at DESC,id DESC LIMIT 1)""",
                        (checked_at, lane_id, str(package_name)),
                    )
                connection.execute(
                    """INSERT INTO package_version_current
                       (lane_id,package_name,status,version,reachable,error,checked_at,changed_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(lane_id,package_name) DO UPDATE SET
                           status=excluded.status,
                           version=excluded.version,
                           reachable=excluded.reachable,
                           error=excluded.error,
                           checked_at=excluded.checked_at,
                           changed_at=excluded.changed_at""",
                    (
                        lane_id,
                        str(package_name),
                        status,
                        version,
                        int(reachable),
                        error,
                        checked_at,
                        changed_at,
                    ),
                )
    return changes


def lane_package_current(path: Path, lane_id: str | None = None) -> list[dict[str, Any]]:
    """Получить краткий снимок одной либо всех полос одним запросом."""
    if not path.exists():
        return []
    try:
        with connect_history_readonly(path) as connection:
            sql = """SELECT lane_id,package_name,status,version,reachable,error,checked_at,changed_at
                     FROM package_version_current"""
            params = ()
            if lane_id is not None:
                sql += " WHERE lane_id=?"
                params = (str(lane_id),)
            rows = connection.execute(sql + " ORDER BY lane_id,package_name", params).fetchall()
    except (sqlite3.Error, FileNotFoundError):
        return []
    return [dict(row) for row in rows]


def lane_package_history(path: Path, lane_id: str, *, limit: int = 2000) -> list[dict[str, Any]]:
    """Получить историю смены версий и состояний одной полосы."""
    if not path.exists():
        return []
    safe_limit = max(1, min(int(limit), 10000))
    try:
        with connect_history_readonly(path) as connection:
            rows = connection.execute(
                """SELECT lane_id,package_name,status,version,reachable,error,first_seen_at,last_seen_at
                   FROM package_version_history WHERE lane_id=?
                   ORDER BY first_seen_at DESC,package_name,id DESC LIMIT ?""",
                (str(lane_id), safe_limit),
            ).fetchall()
    except (sqlite3.Error, FileNotFoundError):
        return []
    return [dict(row) for row in rows]


def cleanup_package_history(path: Path, cutoff: datetime) -> int:
    """Удалить исторические состояния старше настроенной глубины хранения."""
    if not path.exists():
        return 0
    init_package_history(path)
    with connect_history(path) as connection:
        deleted = connection.execute(
            """DELETE FROM package_version_history AS history
               WHERE last_seen_at < ? AND NOT EXISTS (
                   SELECT 1 FROM package_version_current AS current
                   WHERE current.lane_id = history.lane_id
                     AND current.package_name = history.package_name
                     AND current.changed_at = history.first_seen_at
               )""",
            (cutoff.isoformat(timespec="seconds"),),
        ).rowcount
    return max(0, int(deleted))


def package_history_health(path: Path) -> dict[str, Any]:
    """Быстро проверить доступность истории пакетов без полного сканирования."""
    if not path.exists():
        return {"ready": False, "path": str(path), "current_rows": 0}
    try:
        with connect_history_readonly(path) as connection:
            current_rows = int(
                connection.execute("SELECT COUNT(*) FROM package_version_current").fetchone()[0]
            )
            last_checked = connection.execute(
                "SELECT MAX(checked_at) FROM package_version_current"
            ).fetchone()[0]
        return {
            "ready": True,
            "path": str(path),
            "current_rows": current_rows,
            "last_checked_at": last_checked,
        }
    except (sqlite3.Error, FileNotFoundError) as exc:
        return {"ready": False, "path": str(path), "current_rows": 0, "error": str(exc)}
