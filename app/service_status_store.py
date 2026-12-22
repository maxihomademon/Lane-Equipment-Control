"""SQLite-хранилище текущих состояний и истории systemd-служб полос."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .config_loader import AppConfig
from .service_statuses import effective_lane_services, service_monitor_config


def status_database_path(config: AppConfig) -> Path:
    """Определить путь отдельной базы состояния служб."""
    override = os.getenv("SERVICE_STATUS_DB_PATH", "").strip()
    return Path(override or str(service_monitor_config(config)["database_path"]))


@contextmanager
def _connect(path: Path):
    """Открыть базу на запись и гарантированно закрыть соединение."""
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
def _connect_readonly(path: Path):
    """Открыть существующую базу только для чтения."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    try:
        yield connection
    finally:
        connection.close()


def init_service_status_store(path: Path) -> None:
    """Создать таблицы текущих значений и переходов состояния."""
    with _connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS service_status_current (
                lane_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                service_name TEXT NOT NULL,
                unit_name TEXT NOT NULL,
                status TEXT NOT NULL,
                load_state TEXT NOT NULL,
                active_state TEXT NOT NULL,
                sub_state TEXT NOT NULL,
                unit_file_state TEXT NOT NULL,
                reachable INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                checked_at TEXT NOT NULL,
                changed_at TEXT NOT NULL,
                PRIMARY KEY (lane_id, service_id)
            );

            CREATE TABLE IF NOT EXISTS service_status_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lane_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                service_name TEXT NOT NULL,
                unit_name TEXT NOT NULL,
                status TEXT NOT NULL,
                load_state TEXT NOT NULL,
                active_state TEXT NOT NULL,
                sub_state TEXT NOT NULL,
                unit_file_state TEXT NOT NULL,
                reachable INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_service_current_lane
                ON service_status_current(lane_id, service_id);
            CREATE INDEX IF NOT EXISTS idx_service_history_lane_time
                ON service_status_history(lane_id, first_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_service_history_service_time
                ON service_status_history(lane_id, service_id, first_seen_at DESC);
            """
        )


def _state_tuple(item: dict[str, Any], reachable: bool) -> tuple[Any, ...]:
    """Сформировать сравнимое состояние без временных полей."""
    return (
        str(item.get("status") or "unknown"),
        str(item.get("load_state") or "unknown"),
        str(item.get("active_state") or "unknown"),
        str(item.get("sub_state") or "unknown"),
        str(item.get("unit_file_state") or "unknown"),
        int(bool(reachable)),
        str(item.get("error") or ""),
    )


def record_service_results(path: Path, payload: dict[str, Any]) -> int:
    """Сохранить текущий снимок и историю только при изменении состояния."""
    init_service_status_store(path)
    checked_at = str(payload.get("checked_at") or datetime.now().isoformat(timespec="seconds"))
    changes = 0
    with _connect(path) as connection:
        # Плановый цикл и ручная проверка могут закончиться в обратном порядке.
        connection.execute("BEGIN IMMEDIATE")
        for lane_item in payload.get("items", []):
            lane_id = str(lane_item.get("lane_id") or "")
            reachable = bool(lane_item.get("reachable"))
            lane_error = str(lane_item.get("error") or "")[:4000]
            for service_id, item in lane_item.get("services", {}).items():
                service_id = str(service_id)
                error = str(item.get("error") or (lane_error if not reachable else ""))[:4000]
                normalized = {**item, "error": error}
                current = connection.execute(
                    """SELECT * FROM service_status_current
                       WHERE lane_id=? AND service_id=?""",
                    (lane_id, service_id),
                ).fetchone()
                if current is not None and current["checked_at"] > checked_at:
                    continue
                new_state = _state_tuple(normalized, reachable)
                old_state = (
                    (
                        str(current["status"]),
                        str(current["load_state"]),
                        str(current["active_state"]),
                        str(current["sub_state"]),
                        str(current["unit_file_state"]),
                        int(current["reachable"]),
                        str(current["error"]),
                    )
                    if current is not None
                    else None
                )
                if old_state != new_state or current["unit_name"] != str(item.get("unit") or ""):
                    changes += 1
                    changed_at = checked_at
                    connection.execute(
                        """INSERT INTO service_status_history
                           (lane_id,service_id,service_name,unit_name,status,load_state,
                            active_state,sub_state,unit_file_state,reachable,error,
                            first_seen_at,last_seen_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            lane_id,
                            service_id,
                            str(item.get("name") or service_id),
                            str(item.get("unit") or ""),
                            *new_state,
                            checked_at,
                            checked_at,
                        ),
                    )
                else:
                    changed_at = str(current["changed_at"])
                    connection.execute(
                        """UPDATE service_status_history SET last_seen_at=?
                           WHERE id=(SELECT id FROM service_status_history
                                    WHERE lane_id=? AND service_id=?
                                    ORDER BY first_seen_at DESC,id DESC LIMIT 1)""",
                        (checked_at, lane_id, service_id),
                    )
                connection.execute(
                    """INSERT INTO service_status_current
                       (lane_id,service_id,service_name,unit_name,status,load_state,
                        active_state,sub_state,unit_file_state,reachable,error,
                        checked_at,changed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(lane_id,service_id) DO UPDATE SET
                         service_name=excluded.service_name,
                         unit_name=excluded.unit_name,
                         status=excluded.status,
                         load_state=excluded.load_state,
                         active_state=excluded.active_state,
                         sub_state=excluded.sub_state,
                         unit_file_state=excluded.unit_file_state,
                         reachable=excluded.reachable,
                         error=excluded.error,
                         checked_at=excluded.checked_at,
                         changed_at=excluded.changed_at""",
                    (
                        lane_id,
                        service_id,
                        str(item.get("name") or service_id),
                        str(item.get("unit") or ""),
                        *new_state,
                        checked_at,
                        changed_at,
                    ),
                )
    return changes


def lane_service_current(path: Path, lane_id: str) -> list[dict[str, Any]]:
    """Получить текущие статусы служб одной полосы."""
    if not path.exists():
        return []
    try:
        with _connect_readonly(path) as connection:
            rows = connection.execute(
                """SELECT * FROM service_status_current
                   WHERE lane_id=? ORDER BY service_name,service_id""",
                (str(lane_id),),
            ).fetchall()
    except (sqlite3.Error, FileNotFoundError):
        return []
    return [dict(row) for row in rows]


def lane_service_history(
    path: Path,
    lane_id: str,
    service_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Получить последние изменения состояния выбранной службы."""
    if not path.exists():
        return []
    safe_limit = max(1, min(int(limit), 1000))
    try:
        with _connect_readonly(path) as connection:
            rows = connection.execute(
                """SELECT * FROM service_status_history
                   WHERE lane_id=? AND service_id=?
                   ORDER BY first_seen_at DESC,id DESC LIMIT ?""",
                (str(lane_id), str(service_id), safe_limit),
            ).fetchall()
    except (sqlite3.Error, FileNotFoundError):
        return []
    return [dict(row) for row in rows]


def lane_service_snapshot(
    config: AppConfig,
    lane: dict[str, Any],
    *,
    database_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Объединить настройки служб с состояниями из явно выбранного хранилища."""
    definitions = effective_lane_services(config, lane)
    store_path = database_path if database_path is not None else status_database_path(config)
    current = {
        str(item["service_id"]): item for item in lane_service_current(store_path, str(lane.get("id") or ""))
    }
    result: list[dict[str, Any]] = []
    for definition in definitions:
        stored = current.get(str(definition["id"]), {})
        if stored.get("unit_name") != definition["unit"]:
            stored = {}
        result.append(
            {
                **definition,
                **stored,
                "service_id": str(definition["id"]),
                "service_name": str(definition["name"]),
                "unit_name": str(definition["unit"]),
                "status": str(stored.get("status") or "not_checked"),
                "active_state": str(stored.get("active_state") or "unknown"),
                "sub_state": str(stored.get("sub_state") or "unknown"),
                "load_state": str(stored.get("load_state") or "unknown"),
                "unit_file_state": str(stored.get("unit_file_state") or "unknown"),
                "checked_at": stored.get("checked_at"),
                "changed_at": stored.get("changed_at"),
                "error": str(stored.get("error") or ""),
            }
        )
    return result


def cleanup_service_history(path: Path, cutoff: datetime) -> int:
    """Удалить историю, не подтверждавшуюся после указанной даты."""
    if not path.exists():
        return 0
    init_service_status_store(path)
    with _connect(path) as connection:
        deleted = connection.execute(
            """DELETE FROM service_status_history AS history
               WHERE last_seen_at < ? AND NOT EXISTS (
                   SELECT 1 FROM service_status_current AS current
                   WHERE current.lane_id = history.lane_id
                     AND current.service_id = history.service_id
                     AND current.changed_at = history.first_seen_at
               )""",
            (cutoff.isoformat(timespec="seconds"),),
        ).rowcount
    return max(0, int(deleted))


def service_status_health(path: Path) -> dict[str, Any]:
    """Быстро проверить доступность базы статусов служб."""
    if not path.exists():
        return {"ready": False, "path": str(path), "current_rows": 0}
    try:
        with _connect_readonly(path) as connection:
            row = connection.execute("SELECT COUNT(*),MAX(checked_at) FROM service_status_current").fetchone()
        return {
            "ready": True,
            "path": str(path),
            "current_rows": int(row[0]),
            "last_checked_at": row[1],
        }
    except (sqlite3.Error, FileNotFoundError) as exc:
        return {"ready": False, "path": str(path), "current_rows": 0, "error": str(exc)}
