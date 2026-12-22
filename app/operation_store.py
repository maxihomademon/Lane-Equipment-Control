"""Хранилище прогресса длительных операций.

Прогресс хранится в отдельной SQLite-базе, поэтому его видят все Gunicorn-
воркеры и контейнер сборщика статистики.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_RUNTIME_DB = Path("/data/runtime.db")
_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()


class ActiveOperation(RuntimeError):
    """Идентификатор уже поставленного в очередь действия с этим ресурсом."""

    def __init__(self, operation_id: str):
        super().__init__(operation_id)
        self.operation_id = operation_id


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


@contextmanager
def _connect(path: Path = _RUNTIME_DB):
    """Открыть runtime-базу и гарантированно освободить файловый дескриптор."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_operation_store(path: Path = _RUNTIME_DB) -> None:
    """Создать таблицу операций и пометить зависшие операции после перезапуска."""
    canonical = str(path.resolve())
    if canonical in _INITIALIZED_PATHS and path.is_file():
        return
    with _INIT_LOCK:
        if canonical in _INITIALIZED_PATHS and path.is_file():
            return
        with _connect(path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    current INTEGER NOT NULL DEFAULT 0,
                    total INTEGER NOT NULL DEFAULT 0,
                    percent REAL NOT NULL DEFAULT 0,
                    lane_id TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    result_url TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS operation_guards (
                    resource TEXT PRIMARY KEY,
                    operation_id TEXT UNIQUE NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_operations_status_updated
                    ON operations(status, updated_at DESC);
                """
            )
            conn.execute(
                """
                UPDATE operations
                SET status='failed', error='Операция прервана перезапуском приложения',
                    message='Операция прервана', finished_at=?, updated_at=?
                WHERE status IN ('queued', 'running')
                  AND updated_at < ?
                """,
                (_now(), _now(), (datetime.now() - timedelta(hours=25)).isoformat(timespec="milliseconds")),
            )
            conn.execute(
                "DELETE FROM operation_guards WHERE operation_id NOT IN (SELECT id FROM operations WHERE status IN ('queued','running'))"
            )
        _INITIALIZED_PATHS.add(canonical)


@dataclass(frozen=True)
class Operation:
    """Снимок состояния фоновой операции."""

    id: str
    kind: str
    title: str
    status: str
    stage: str
    message: str
    current: int
    total: int
    percent: float
    lane_id: str
    metadata: dict[str, Any]
    result: dict[str, Any]
    result_url: str
    error: str
    created_at: str
    started_at: str | None
    updated_at: str
    finished_at: str | None

    @property
    def duration_seconds(self) -> float | None:
        """Вернуть длительность операции в секундах, если она уже началась."""
        if not self.started_at:
            return None
        try:
            start = datetime.fromisoformat(self.started_at)
            end = datetime.fromisoformat(self.finished_at or self.updated_at)
        except ValueError:
            return None
        return round(max(0.0, (end - start).total_seconds()), 1)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["duration_seconds"] = self.duration_seconds
        return payload


def _row_to_operation(row: sqlite3.Row) -> Operation:
    return Operation(
        id=str(row["id"]),
        kind=str(row["kind"]),
        title=str(row["title"]),
        status=str(row["status"]),
        stage=str(row["stage"]),
        message=str(row["message"]),
        current=int(row["current"]),
        total=int(row["total"]),
        percent=float(row["percent"]),
        lane_id=str(row["lane_id"]),
        metadata=json.loads(row["metadata_json"] or "{}"),
        result=json.loads(row["result_json"] or "{}"),
        result_url=str(row["result_url"]),
        error=str(row["error"]),
        created_at=str(row["created_at"]),
        started_at=row["started_at"],
        updated_at=str(row["updated_at"]),
        finished_at=row["finished_at"],
    )


class OperationStore:
    """CRUD-интерфейс для прогресса длительных операций."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else Path(os.getenv("OPERATION_DB_PATH") or _RUNTIME_DB)
        init_operation_store(self.path)

    def create(
        self,
        kind: str,
        title: str,
        *,
        total: int = 0,
        lane_id: str = "",
        metadata: dict[str, Any] | None = None,
        resource: str = "",
    ) -> str:
        operation_id = uuid.uuid4().hex
        now = _now()
        with _connect(self.path) as conn:
            # Межпроцессная блокировка должна охватывать и проверку, и постановку в очередь.
            conn.execute("BEGIN IMMEDIATE")
            if resource:
                active = conn.execute(
                    """SELECT o.id FROM operations o JOIN operation_guards g ON g.operation_id=o.id
                       WHERE g.resource=? AND o.status IN ('queued','running')""",
                    (resource,),
                ).fetchone()
                if active:
                    raise ActiveOperation(active["id"])
                conn.execute(
                    "INSERT OR REPLACE INTO operation_guards VALUES (?, ?)", (resource, operation_id)
                )
            conn.execute(
                """INSERT INTO operations
                (id, kind, title, status, stage, message, current, total, percent,
                 lane_id, metadata_json, result_json, created_at, updated_at)
                VALUES (?, ?, ?, 'queued', 'queued', 'Ожидание запуска', 0, ?, 0, ?, ?, '{}', ?, ?)""",
                (
                    operation_id,
                    kind,
                    title,
                    max(0, total),
                    lane_id,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return operation_id

    def start(self, operation_id: str, *, stage: str = "start", message: str = "Операция запущена") -> None:
        now = _now()
        with _connect(self.path) as conn:
            conn.execute(
                "UPDATE operations SET status='running', stage=?, message=?, started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?",
                (stage, message, now, now, operation_id),
            )

    def update(
        self,
        operation_id: str,
        *,
        current: int | None = None,
        total: int | None = None,
        percent: float | None = None,
        stage: str | None = None,
        message: str | None = None,
        lane_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        values: dict[str, Any] = {"updated_at": _now()}
        if current is not None:
            values["current"] = max(0, int(current))
        if total is not None:
            values["total"] = max(0, int(total))
        if percent is not None:
            values["percent"] = max(0.0, min(100.0, float(percent)))
        elif current is not None:
            with _connect(self.path) as conn:
                row = conn.execute("SELECT total FROM operations WHERE id=?", (operation_id,)).fetchone()
                effective_total = int(total if total is not None else (row[0] if row else 0))
            if effective_total > 0:
                values["percent"] = max(0.0, min(100.0, int(current) * 100.0 / effective_total))
        if stage is not None:
            values["stage"] = stage
        if message is not None:
            values["message"] = message
        if lane_id is not None:
            values["lane_id"] = lane_id
        if metadata is not None:
            values["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
        assignments = ", ".join(f"{key}=?" for key in values)
        with _connect(self.path) as conn:
            conn.execute(f"UPDATE operations SET {assignments} WHERE id=?", [*values.values(), operation_id])

    def finish(
        self,
        operation_id: str,
        *,
        message: str = "Операция завершена",
        result: dict[str, Any] | None = None,
        result_url: str = "",
    ) -> None:
        now = _now()
        with _connect(self.path) as conn:
            conn.execute(
                """UPDATE operations SET status='completed', stage='completed', message=?,
                percent=100, result_json=?, result_url=?, finished_at=?, updated_at=? WHERE id=?""",
                (message, json.dumps(result or {}, ensure_ascii=False), result_url, now, now, operation_id),
            )
            conn.execute("DELETE FROM operation_guards WHERE operation_id=?", (operation_id,))

    def fail(
        self,
        operation_id: str,
        error: str,
        *,
        message: str = "Операция завершилась ошибкой",
        result: dict[str, Any] | None = None,
    ) -> None:
        now = _now()
        with _connect(self.path) as conn:
            conn.execute(
                """UPDATE operations SET status='failed', stage='failed', message=?, error=?, result_json=?,
                finished_at=?, updated_at=? WHERE id=?""",
                (message, str(error), json.dumps(result or {}, ensure_ascii=False), now, now, operation_id),
            )
            conn.execute("DELETE FROM operation_guards WHERE operation_id=?", (operation_id,))

    def get(self, operation_id: str) -> Operation | None:
        with _connect(self.path) as conn:
            row = conn.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        return _row_to_operation(row) if row else None

    def active(self, limit: int = 20) -> list[Operation]:
        with _connect(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM operations WHERE status IN ('queued','running') ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [_row_to_operation(row) for row in rows]

    def recent(self, limit: int = 50) -> list[Operation]:
        with _connect(self.path) as conn:
            rows = conn.execute(
                """SELECT id,kind,title,status,stage,message,current,total,percent,lane_id,metadata_json,
                          '{}' AS result_json,result_url,error,created_at,started_at,updated_at,finished_at
                   FROM operations ORDER BY created_at DESC LIMIT ?""",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_operation(row) for row in rows]
