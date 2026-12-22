"""Схема SQLite, запись данных и оптимизированные статистические запросы."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from .antenna_report import MatchResult
from .log_events import ParsedLogEvent
from .statistics_metrics import add_percentages


def database_path(config: Any | None = None) -> Path:
    """Определить путь рабочей SQLite из окружения или config.yml."""
    env_path = os.getenv("STATISTICS_DB_PATH")
    if env_path:
        return Path(env_path)
    if config is not None:
        raw = getattr(config, "raw", config)
        if isinstance(raw, dict):
            value = raw.get("statistics", {}).get("database_path")
            if value:
                return Path(str(value))
    return Path("/data/statistics.db")


_INITIALIZED_PATHS: set[str] = set()
_INIT_THREAD_LOCK = threading.Lock()


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть изменяемое соединение и гарантированно закрыть его.

    Режим WAL включается только во время инициализации под межпроцессной
    блокировкой. Изменяющие PRAGMA в обычном соединении не выполняются.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=180)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=180000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _writer(path: Path, connection: sqlite3.Connection | None):
    """Транзакцию внешнего соединения завершает владелец, например сборщик."""
    return nullcontext(connection) if connection is not None else connect(path)


@contextmanager
def connect_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Открыть read-only соединение и гарантированно закрыть его."""
    if not path.exists():
        raise FileNotFoundError(f"База статистики ещё не создана: {path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _database_init_lock(path: Path, timeout_seconds: int = 180) -> Iterator[None]:
    """Сериализовать инициализацию схемы и WAL между процессами."""
    lock_path = path.with_name(f"{path.name}.init.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds

    with lock_path.open("a+") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Не удалось получить блокировку инициализации SQLite: {lock_path}"
                    ) from exc
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Однократно включить WAL с ожиданием кратковременной блокировки."""
    current = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if current == "wal":
        return

    deadline = time.monotonic() + 60
    while True:
        try:
            mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
            if mode != "wal":
                raise RuntimeError(f"SQLite не включил WAL, текущий режим: {mode}")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


ProgressReporter = Callable[[str, int, int], None]


def _report_progress(reporter: ProgressReporter | None, message: str, current: int, total: int) -> None:
    """Передать вызывающему коду безопасное состояние миграции SQLite."""
    if reporter is not None:
        reporter(message, current, total)


def init_database(path: Path, progress: ProgressReporter | None = None) -> None:
    """Инициализировать и мигрировать SQLite с наблюдаемым прогрессом."""
    canonical_path = str(path.resolve())
    if canonical_path in _INITIALIZED_PATHS and path.is_file():
        return

    with _INIT_THREAD_LOCK:
        if canonical_path in _INITIALIZED_PATHS and path.is_file():
            return
        with _database_init_lock(path):
            deadline = time.monotonic() + 300
            while True:
                try:
                    _init_database_locked(path, progress=progress)
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                        raise
                    # Предыдущий контейнер или внешний клиент может ещё
                    # освобождать блокировку. Повторяем миграцию целиком.
                    time.sleep(1.0)
        _INITIALIZED_PATHS.add(canonical_path)


def _init_database_locked(path: Path, *, progress: ProgressReporter | None = None) -> None:
    transaction_columns = {
        "mop_observ_code": "TEXT NOT NULL DEFAULT ''",
        "vehicle_class": "TEXT NOT NULL DEFAULT ''",
        "device_add_vehicle": "TEXT NOT NULL DEFAULT ''",
        "device_set_class": "TEXT NOT NULL DEFAULT ''",
        "device_delete_vehicle": "TEXT NOT NULL DEFAULT ''",
        "loop_code": "TEXT NOT NULL DEFAULT 'none'",
        "loop_entry_count": "INTEGER NOT NULL DEFAULT 0",
        "loop_payment_count": "INTEGER NOT NULL DEFAULT 0",
        "loop_exit_count": "INTEGER NOT NULL DEFAULT 0",
        "loop_entry_duration_ms": "INTEGER",
        "loop_payment_duration_ms": "INTEGER",
        "loop_exit_duration_ms": "INTEGER",
        "loop_anomaly_count": "INTEGER NOT NULL DEFAULT 0",
        "loop_payload": "TEXT NOT NULL DEFAULT ''",
        "loop_excerpt": "TEXT NOT NULL DEFAULT ''",
        "mariadb_found": "INTEGER NOT NULL DEFAULT 0",
        "mariadb_status": "TEXT NOT NULL DEFAULT ''",
        "mariadb_id": "TEXT NOT NULL DEFAULT ''",
        "mariadb_uuid": "TEXT NOT NULL DEFAULT ''",
        "mariadb_dt": "TEXT NOT NULL DEFAULT ''",
        "mariadb_insertl1_dt": "TEXT NOT NULL DEFAULT ''",
        "mariadb_mismatches": "TEXT NOT NULL DEFAULT ''",
        "mariadb_enriched_fields": "TEXT NOT NULL DEFAULT ''",
        "mariadb_payload": "TEXT NOT NULL DEFAULT ''",
        "mariadb_synced_at": "TEXT NOT NULL DEFAULT ''",
    }
    _report_progress(progress, "Подготовка режима WAL", 0, 23)
    with connect(path) as conn:
        _enable_wal(conn)
        table_existed = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions'").fetchone()
            is not None
        )
        old_columns = (
            {str(row[1]) for row in conn.execute("PRAGMA table_info(transactions)")}
            if table_existed
            else set()
        )
        _report_progress(progress, "Создание и проверка таблиц", 1, 23)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                lane_id TEXT NOT NULL,
                transaction_ts TEXT NOT NULL,
                transaction_count TEXT NOT NULL DEFAULT '',
                vehicleuuid TEXT NOT NULL,
                mop_number TEXT NOT NULL DEFAULT '',
                recognized_plate TEXT NOT NULL DEFAULT '',
                effective_plate TEXT NOT NULL DEFAULT '',
                lane_mode TEXT NOT NULL DEFAULT '',
                mop_type TEXT NOT NULL DEFAULT '',
                mop_observ_code TEXT NOT NULL DEFAULT '',
                pasage_observ_code TEXT NOT NULL DEFAULT '',
                vehicle_class TEXT NOT NULL DEFAULT '',
                device_add_vehicle TEXT NOT NULL DEFAULT '',
                device_set_class TEXT NOT NULL DEFAULT '',
                device_delete_vehicle TEXT NOT NULL DEFAULT '',
                antenna_code TEXT NOT NULL,
                plate_status TEXT NOT NULL,
                plate_success INTEGER NOT NULL DEFAULT 0,
                stored_plate TEXT NOT NULL DEFAULT '',
                plate_source TEXT NOT NULL DEFAULT '',
                pre_class TEXT NOT NULL DEFAULT '',
                post_class TEXT NOT NULL DEFAULT '',
                classifier_code TEXT NOT NULL,
                classifier_status TEXT NOT NULL,
                loop_code TEXT NOT NULL DEFAULT 'none',
                loop_entry_count INTEGER NOT NULL DEFAULT 0,
                loop_payment_count INTEGER NOT NULL DEFAULT 0,
                loop_exit_count INTEGER NOT NULL DEFAULT 0,
                loop_entry_duration_ms INTEGER,
                loop_payment_duration_ms INTEGER,
                loop_exit_duration_ms INTEGER,
                loop_anomaly_count INTEGER NOT NULL DEFAULT 0,
                loop_payload TEXT NOT NULL DEFAULT '',
                loop_excerpt TEXT NOT NULL DEFAULT '',
                transaction_line TEXT NOT NULL DEFAULT '',
                entry_line TEXT NOT NULL DEFAULT '',
                exit_line TEXT NOT NULL DEFAULT '',
                plate_line TEXT NOT NULL DEFAULT '',
                pre_line TEXT NOT NULL DEFAULT '',
                post_line TEXT NOT NULL DEFAULT '',
                mariadb_found INTEGER NOT NULL DEFAULT 0,
                mariadb_status TEXT NOT NULL DEFAULT '',
                mariadb_id TEXT NOT NULL DEFAULT '',
                mariadb_uuid TEXT NOT NULL DEFAULT '',
                mariadb_dt TEXT NOT NULL DEFAULT '',
                mariadb_insertl1_dt TEXT NOT NULL DEFAULT '',
                mariadb_mismatches TEXT NOT NULL DEFAULT '',
                mariadb_enriched_fields TEXT NOT NULL DEFAULT '',
                mariadb_payload TEXT NOT NULL DEFAULT '',
                mariadb_synced_at TEXT NOT NULL DEFAULT '',
                collected_at TEXT NOT NULL,
                PRIMARY KEY (lane_id, transaction_ts, vehicleuuid, transaction_count)
            );

            CREATE TABLE IF NOT EXISTS log_events (
                lane_id TEXT NOT NULL,
                event_key TEXT NOT NULL,
                event_ts TEXT NOT NULL,
                level TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                raw_line TEXT NOT NULL DEFAULT '',
                collected_at TEXT NOT NULL,
                PRIMARY KEY (lane_id, event_key)
            );

            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS collection_state (
                lane_id TEXT PRIMARY KEY,
                last_success_at TEXT,
                last_window_start TEXT,
                last_window_end TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                rows_upserted INTEGER NOT NULL DEFAULT 0,
                backfill_complete INTEGER NOT NULL DEFAULT 0,
                backfill_started_at TEXT,
                backfill_completed_at TEXT,
                archive_start TEXT,
                archive_end TEXT,
                backfill_next_start TEXT,
                backfill_rows INTEGER NOT NULL DEFAULT 0,
                collection_mode TEXT NOT NULL DEFAULT '',
                mariadb_last_success_at TEXT,
                mariadb_last_error TEXT NOT NULL DEFAULT '',
                mariadb_rows_matched INTEGER NOT NULL DEFAULT 0,
                mariadb_rows_missing INTEGER NOT NULL DEFAULT 0,
                mariadb_rows_mismatch INTEGER NOT NULL DEFAULT 0
            );
            """
        )

        _report_progress(progress, "Проверка столбцов схемы", 2, 23)
        for column, definition in transaction_columns.items():
            _ensure_column(conn, "transactions", column, definition)

        _ensure_column(conn, "collection_state", "backfill_complete", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "collection_state", "backfill_started_at", "TEXT")
        _ensure_column(conn, "collection_state", "backfill_completed_at", "TEXT")
        _ensure_column(conn, "collection_state", "archive_start", "TEXT")
        _ensure_column(conn, "collection_state", "archive_end", "TEXT")
        _ensure_column(conn, "collection_state", "backfill_next_start", "TEXT")
        _ensure_column(conn, "collection_state", "backfill_rows", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "collection_state", "collection_mode", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "collection_state", "mariadb_last_success_at", "TEXT")
        _ensure_column(conn, "collection_state", "mariadb_last_error", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "collection_state", "mariadb_rows_matched", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "collection_state", "mariadb_rows_missing", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "collection_state", "mariadb_rows_mismatch", "INTEGER NOT NULL DEFAULT 0")

        # Индексы создаются по одному с отдельным commit. Это уменьшает
        # длительность единой блокировки на больших рабочих базах.
        indexes = [
            (
                "idx_transactions_time",
                "CREATE INDEX IF NOT EXISTS idx_transactions_time ON transactions(transaction_ts)",
            ),
            (
                "idx_transactions_vehicleuuid",
                "CREATE INDEX IF NOT EXISTS idx_transactions_vehicleuuid ON transactions(vehicleuuid)",
            ),
            (
                "idx_transactions_lane_time",
                "CREATE INDEX IF NOT EXISTS idx_transactions_lane_time ON transactions(lane_id, transaction_ts)",
            ),
            (
                "idx_transactions_observ",
                "CREATE INDEX IF NOT EXISTS idx_transactions_observ ON transactions(pasage_observ_code, transaction_ts)",
            ),
            (
                "idx_transactions_mop_observ",
                "CREATE INDEX IF NOT EXISTS idx_transactions_mop_observ ON transactions(mop_observ_code, transaction_ts)",
            ),
            (
                "idx_transactions_lane_mode",
                "CREATE INDEX IF NOT EXISTS idx_transactions_lane_mode ON transactions(lane_mode, transaction_ts)",
            ),
            (
                "idx_transactions_mop_type",
                "CREATE INDEX IF NOT EXISTS idx_transactions_mop_type ON transactions(mop_type, transaction_ts)",
            ),
            (
                "idx_transactions_vehicle_class",
                "CREATE INDEX IF NOT EXISTS idx_transactions_vehicle_class ON transactions(vehicle_class, transaction_ts)",
            ),
            (
                "idx_transactions_device_add",
                "CREATE INDEX IF NOT EXISTS idx_transactions_device_add ON transactions(device_add_vehicle, transaction_ts)",
            ),
            (
                "idx_transactions_device_set",
                "CREATE INDEX IF NOT EXISTS idx_transactions_device_set ON transactions(device_set_class, transaction_ts)",
            ),
            (
                "idx_transactions_device_delete",
                "CREATE INDEX IF NOT EXISTS idx_transactions_device_delete ON transactions(device_delete_vehicle, transaction_ts)",
            ),
            (
                "idx_transactions_mariadb_status",
                "CREATE INDEX IF NOT EXISTS idx_transactions_mariadb_status ON transactions(mariadb_status, transaction_ts)",
            ),
            (
                "idx_transactions_antenna",
                "CREATE INDEX IF NOT EXISTS idx_transactions_antenna ON transactions(antenna_code, transaction_ts)",
            ),
            (
                "idx_transactions_classifier",
                "CREATE INDEX IF NOT EXISTS idx_transactions_classifier ON transactions(classifier_code, transaction_ts)",
            ),
            (
                "idx_transactions_loop",
                "CREATE INDEX IF NOT EXISTS idx_transactions_loop ON transactions(loop_code, transaction_ts)",
            ),
            (
                "idx_transactions_plate_presence",
                "CREATE INDEX IF NOT EXISTS idx_transactions_plate_presence ON transactions(effective_plate, transaction_ts)",
            ),
            (
                "idx_transactions_plate_success",
                "CREATE INDEX IF NOT EXISTS idx_transactions_plate_success ON transactions(plate_success, transaction_ts)",
            ),
            ("idx_log_events_time", "CREATE INDEX IF NOT EXISTS idx_log_events_time ON log_events(event_ts)"),
            (
                "idx_log_events_lane_time",
                "CREATE INDEX IF NOT EXISTS idx_log_events_lane_time ON log_events(lane_id, event_ts)",
            ),
            (
                "idx_log_events_level_time",
                "CREATE INDEX IF NOT EXISTS idx_log_events_level_time ON log_events(level, event_ts)",
            ),
        ]
        conn.commit()
        total_indexes = len(indexes)
        for index_number, (index_name, statement) in enumerate(indexes, start=1):
            _report_progress(
                progress,
                f"Создание индекса {index_name}",
                index_number + 1,
                total_indexes + 3,
            )
            conn.execute(statement)
            conn.commit()
            _report_progress(
                progress,
                f"Индекс {index_name} готов",
                index_number + 2,
                total_indexes + 3,
            )

        _report_progress(progress, "Схема SQLite готова", 23, 23)

        missing_before_upgrade = set(transaction_columns) - old_columns if table_existed else set()
        if missing_before_upgrade:
            conn.execute(
                """
                UPDATE collection_state SET
                    backfill_complete=0,
                    backfill_started_at=NULL,
                    backfill_completed_at=NULL,
                    backfill_next_start=NULL,
                    backfill_rows=0,
                    last_error='',
                    collection_mode='schema-backfill'
                """
            )


def ensure_collection_profile(path: Path, *, parser_version: str, retention_days: int) -> bool:
    """Проверить профиль сборщика и при изменении назначить полный backfill.

    Возвращает ``True``, если состояние полос было сброшено. Это необходимо
    после изменения парсера или увеличения глубины хранения, чтобы архивные
    записи получили новые поля и события ERROR/WARNING.
    """
    desired = f"parser={parser_version};retention_days={int(retention_days)}"
    now = datetime.now().isoformat(timespec="seconds")
    with connect(path) as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key='collection_profile'").fetchone()
        current = str(row[0]) if row else ""
        if current == desired:
            return False
        conn.execute(
            """
            UPDATE collection_state SET
                backfill_complete=0, backfill_started_at=NULL, backfill_completed_at=NULL,
                archive_start=NULL, archive_end=NULL,
                backfill_next_start=NULL, backfill_rows=0, last_error='',
                collection_mode='profile-backfill'
            """
        )
        conn.execute(
            """INSERT INTO app_meta(key,value,updated_at) VALUES('collection_profile',?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (desired, now),
        )
    return True


def get_meta(path: Path, key: str, default: str = "") -> str:
    """Получить служебное значение базы без запуска миграции."""
    if not path.exists():
        return default
    with connect_readonly(path) as conn:
        try:
            row = conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return default
    return str(row[0]) if row else default


def upsert_rows(
    path: Path,
    lane_id: str,
    rows: Iterable[MatchResult],
    *,
    connection: sqlite3.Connection | None = None,
) -> int:
    """Сохранить транзакции, сохранив последнюю сверку при отказе MariaDB.

    Если новую сверку выполнить нельзя, уже проверенную запись оставляем
    целиком: её вычисляемые поля зависят и от журнала, и от ответа MariaDB.
    """
    import json

    collected_at = datetime.now().isoformat(timespec="seconds")
    payload = []
    for row in rows:
        tx = row.transaction
        db_record = row.mariadb_record or {}
        mariadb_synced_at = collected_at if row.mariadb_status in {"matched", "mismatch", "not_found"} else ""
        payload.append(
            (
                str(lane_id),
                tx.timestamp.isoformat(timespec="milliseconds"),
                tx.transaction_count,
                tx.vehicleuuid,
                row.transaction_value("mop_number"),
                tx.recognized_plate,
                row.effective_plate,
                row.transaction_value("lane_mode"),
                row.transaction_value("mop_type"),
                row.transaction_value("mop_observ_code"),
                row.transaction_value("pasage_observ_code"),
                row.transaction_value("vehicle_class"),
                row.transaction_value("device_add_vehicle"),
                row.transaction_value("device_set_class"),
                row.transaction_value("device_delete_vehicle"),
                row.antenna_code,
                row.effective_plate_status,
                1 if row.plate_success else 0,
                row.plate_event.plate if row.plate_event else "",
                row.plate_event.source if row.plate_event else "",
                row.pre_event.vehicle_class if row.pre_event else "",
                row.post_event.vehicle_class if row.post_event else "",
                row.classifier_code,
                row.classifier_status,
                row.loop_code,
                row.loop_count("entry"),
                row.loop_count("payment"),
                row.loop_count("exit"),
                row.loop_duration_ms("entry"),
                row.loop_duration_ms("payment"),
                row.loop_duration_ms("exit"),
                row.loop_match.anomaly_count,
                json.dumps(row.loop_match.to_payload(), ensure_ascii=False, sort_keys=True),
                row.loop_match.excerpt,
                tx.line,
                row.entry_event.line if row.entry_event else "",
                row.exit_event.line if row.exit_event else "",
                row.plate_event.line if row.plate_event else "",
                row.pre_event.line if row.pre_event else "",
                row.post_event.line if row.post_event else "",
                1 if db_record else 0,
                row.mariadb_status,
                str(db_record.get("id") or ""),
                str(db_record.get("UUID") or ""),
                str(db_record.get("dt") or ""),
                str(db_record.get("insertl1_dt") or ""),
                json.dumps(list(row.mariadb_mismatches), ensure_ascii=False),
                json.dumps(list(row.mariadb_enriched_fields), ensure_ascii=False),
                json.dumps(db_record, ensure_ascii=False, sort_keys=True, default=str),
                mariadb_synced_at,
                collected_at,
            )
        )
    if not payload:
        return 0
    with _writer(path, connection) as conn:
        cursor = conn.executemany(
            """
            INSERT INTO transactions (
                lane_id, transaction_ts, transaction_count, vehicleuuid, mop_number,
                recognized_plate, effective_plate, lane_mode, mop_type, mop_observ_code,
                pasage_observ_code, vehicle_class, device_add_vehicle, device_set_class,
                device_delete_vehicle, antenna_code, plate_status, plate_success,
                stored_plate, plate_source, pre_class, post_class, classifier_code,
                classifier_status, loop_code, loop_entry_count, loop_payment_count, loop_exit_count,
                loop_entry_duration_ms, loop_payment_duration_ms, loop_exit_duration_ms,
                loop_anomaly_count, loop_payload, loop_excerpt, transaction_line, entry_line, exit_line, plate_line,
                pre_line, post_line, mariadb_found, mariadb_status, mariadb_id,
                mariadb_uuid, mariadb_dt, mariadb_insertl1_dt, mariadb_mismatches,
                mariadb_enriched_fields, mariadb_payload, mariadb_synced_at, collected_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(lane_id, transaction_ts, vehicleuuid, transaction_count) DO UPDATE SET
                mop_number=excluded.mop_number,
                recognized_plate=excluded.recognized_plate,
                effective_plate=excluded.effective_plate,
                lane_mode=excluded.lane_mode,
                mop_type=excluded.mop_type,
                mop_observ_code=excluded.mop_observ_code,
                pasage_observ_code=excluded.pasage_observ_code,
                vehicle_class=excluded.vehicle_class,
                device_add_vehicle=excluded.device_add_vehicle,
                device_set_class=excluded.device_set_class,
                device_delete_vehicle=excluded.device_delete_vehicle,
                antenna_code=excluded.antenna_code,
                plate_status=excluded.plate_status,
                plate_success=excluded.plate_success,
                stored_plate=excluded.stored_plate,
                plate_source=excluded.plate_source,
                pre_class=excluded.pre_class,
                post_class=excluded.post_class,
                classifier_code=excluded.classifier_code,
                classifier_status=excluded.classifier_status,
                loop_code=excluded.loop_code,
                loop_entry_count=excluded.loop_entry_count,
                loop_payment_count=excluded.loop_payment_count,
                loop_exit_count=excluded.loop_exit_count,
                loop_entry_duration_ms=excluded.loop_entry_duration_ms,
                loop_payment_duration_ms=excluded.loop_payment_duration_ms,
                loop_exit_duration_ms=excluded.loop_exit_duration_ms,
                loop_anomaly_count=excluded.loop_anomaly_count,
                loop_payload=excluded.loop_payload,
                loop_excerpt=excluded.loop_excerpt,
                transaction_line=excluded.transaction_line,
                entry_line=excluded.entry_line,
                exit_line=excluded.exit_line,
                plate_line=excluded.plate_line,
                pre_line=excluded.pre_line,
                post_line=excluded.post_line,
                mariadb_found=excluded.mariadb_found,
                mariadb_status=excluded.mariadb_status,
                mariadb_id=excluded.mariadb_id,
                mariadb_uuid=excluded.mariadb_uuid,
                mariadb_dt=excluded.mariadb_dt,
                mariadb_insertl1_dt=excluded.mariadb_insertl1_dt,
                mariadb_mismatches=excluded.mariadb_mismatches,
                mariadb_enriched_fields=excluded.mariadb_enriched_fields,
                mariadb_payload=excluded.mariadb_payload,
                mariadb_synced_at=excluded.mariadb_synced_at,
                collected_at=excluded.collected_at
            WHERE NOT (
                excluded.mariadb_status IN ('error','not_configured')
                AND transactions.mariadb_status IN ('matched','mismatch','not_found')
            )
            """,
            payload,
        )
        return cursor.rowcount


def update_collection_state(
    path: Path,
    lane_id: str,
    window_start: datetime,
    window_end: datetime,
    rows_upserted: int,
    error: str = "",
    collection_mode: str = "incremental",
    *,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Обновить последнее успешное окно без отката границ при досборе."""
    success_at = datetime.now().isoformat(timespec="seconds") if not error else None
    with _writer(path, connection) as conn:
        conn.execute(
            """
            INSERT INTO collection_state (
                lane_id, last_success_at, last_window_start, last_window_end,
                last_error, rows_upserted, collection_mode
            ) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(lane_id) DO UPDATE SET
                last_success_at=CASE
                    WHEN excluded.last_error='' THEN excluded.last_success_at
                    ELSE collection_state.last_success_at
                END,
                last_window_start=CASE WHEN excluded.last_error=''
                    AND excluded.last_window_end >= COALESCE(collection_state.last_window_end,'')
                    THEN excluded.last_window_start ELSE collection_state.last_window_start END,
                last_window_end=CASE WHEN excluded.last_error=''
                    THEN MAX(COALESCE(collection_state.last_window_end,''), excluded.last_window_end)
                    ELSE collection_state.last_window_end END,
                last_error=excluded.last_error,
                rows_upserted=CASE WHEN excluded.last_error=''
                    AND excluded.last_window_end >= COALESCE(collection_state.last_window_end,'')
                    THEN excluded.rows_upserted ELSE collection_state.rows_upserted END,
                collection_mode=excluded.collection_mode
            """,
            (
                str(lane_id),
                success_at,
                None if error else window_start.isoformat(timespec="seconds"),
                None if error else window_end.isoformat(timespec="seconds"),
                error[:4000],
                int(rows_upserted),
                str(collection_mode),
            ),
        )


def update_mariadb_state(
    path: Path,
    lane_id: str,
    status: Any,
    *,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Сохранить итог последней сверки полосы с MariaDB."""
    connected = bool(getattr(status, "connected", False))
    success_at = datetime.now().isoformat(timespec="seconds") if connected else None
    error = str(getattr(status, "error", "") or "")[:4000]
    with _writer(path, connection) as conn:
        current = conn.execute(
            "SELECT mariadb_last_success_at, backfill_complete FROM collection_state WHERE lane_id=?",
            (str(lane_id),),
        ).fetchone()
        schedule_backfill = bool(
            connected
            and current is not None
            and not current["mariadb_last_success_at"]
            and int(current["backfill_complete"] or 0) == 1
        )
        conn.execute(
            """
            INSERT INTO collection_state (
                lane_id, mariadb_last_success_at, mariadb_last_error,
                mariadb_rows_matched, mariadb_rows_missing, mariadb_rows_mismatch
            ) VALUES (?,?,?,?,?,?)
            ON CONFLICT(lane_id) DO UPDATE SET
                mariadb_last_success_at=CASE
                    WHEN excluded.mariadb_last_error='' AND excluded.mariadb_last_success_at IS NOT NULL
                    THEN excluded.mariadb_last_success_at
                    ELSE collection_state.mariadb_last_success_at
                END,
                mariadb_last_error=excluded.mariadb_last_error,
                mariadb_rows_matched=excluded.mariadb_rows_matched,
                mariadb_rows_missing=excluded.mariadb_rows_missing,
                mariadb_rows_mismatch=excluded.mariadb_rows_mismatch
            """,
            (
                str(lane_id),
                success_at,
                error,
                int(getattr(status, "matched_rows", 0)),
                int(getattr(status, "missing_rows", 0)),
                int(getattr(status, "mismatch_rows", 0)),
            ),
        )
        if schedule_backfill:
            conn.execute(
                """
                UPDATE collection_state SET
                    backfill_complete=0,
                    backfill_started_at=NULL,
                    backfill_completed_at=NULL,
                    backfill_next_start=NULL,
                    backfill_rows=0,
                    collection_mode='mariadb-backfill-pending'
                WHERE lane_id=?
                """,
                (str(lane_id),),
            )


def begin_backfill(
    path: Path,
    lane_id: str,
    archive_start: datetime,
    archive_end: datetime,
    next_start: datetime,
    reset_progress: bool = False,
) -> None:
    """Зафиксировать начало или продолжение архивного прохода."""
    started_at = datetime.now().isoformat(timespec="seconds")
    with connect(path) as conn:
        if reset_progress:
            conn.execute(
                """
                INSERT INTO collection_state (
                    lane_id, backfill_complete, backfill_started_at,
                    backfill_completed_at, archive_start, archive_end,
                    backfill_next_start, backfill_rows, last_error, collection_mode
                ) VALUES (?,0,?,NULL,?,?,?,0,'','backfill')
                ON CONFLICT(lane_id) DO UPDATE SET
                    backfill_complete=0,
                    backfill_started_at=excluded.backfill_started_at,
                    backfill_completed_at=NULL,
                    archive_start=excluded.archive_start,
                    archive_end=excluded.archive_end,
                    backfill_next_start=excluded.backfill_next_start,
                    backfill_rows=0,
                    last_error='',
                    collection_mode='backfill'
                """,
                (
                    str(lane_id),
                    started_at,
                    archive_start.isoformat(timespec="seconds"),
                    archive_end.isoformat(timespec="seconds"),
                    next_start.isoformat(timespec="seconds"),
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO collection_state (
                    lane_id, backfill_complete, backfill_started_at,
                    archive_start, archive_end, backfill_next_start,
                    backfill_rows, last_error, collection_mode
                ) VALUES (?,0,?,?,?,?,0,'','backfill')
                ON CONFLICT(lane_id) DO UPDATE SET
                    backfill_complete=0,
                    backfill_started_at=COALESCE(collection_state.backfill_started_at, excluded.backfill_started_at),
                    archive_start=excluded.archive_start,
                    archive_end=excluded.archive_end,
                    backfill_next_start=COALESCE(collection_state.backfill_next_start, excluded.backfill_next_start),
                    last_error='',
                    collection_mode='backfill'
                """,
                (
                    str(lane_id),
                    started_at,
                    archive_start.isoformat(timespec="seconds"),
                    archive_end.isoformat(timespec="seconds"),
                    next_start.isoformat(timespec="seconds"),
                ),
            )


def update_backfill_progress(
    path: Path,
    lane_id: str,
    window_start: datetime,
    window_end: datetime,
    next_start: datetime,
    rows_upserted: int,
    error: str = "",
    *,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Сохранить продвижение архивного прохода."""
    success_at = datetime.now().isoformat(timespec="seconds") if not error else None
    with _writer(path, connection) as conn:
        conn.execute(
            """
            INSERT INTO collection_state (
                lane_id, last_success_at, last_window_start, last_window_end,
                last_error, rows_upserted, backfill_complete,
                backfill_next_start, backfill_rows, collection_mode
            ) VALUES (?,?,?,?,?,?,0,?,?, 'backfill')
            ON CONFLICT(lane_id) DO UPDATE SET
                last_success_at=CASE
                    WHEN excluded.last_error='' THEN excluded.last_success_at
                    ELSE collection_state.last_success_at
                END,
                last_window_start=COALESCE(collection_state.last_window_start, excluded.last_window_start),
                last_window_end=COALESCE(collection_state.last_window_end, excluded.last_window_end),
                last_error=excluded.last_error,
                backfill_next_start=CASE
                    WHEN excluded.last_error='' THEN excluded.backfill_next_start
                    ELSE collection_state.backfill_next_start
                END,
                backfill_rows=CASE
                    WHEN excluded.last_error='' THEN collection_state.backfill_rows + excluded.rows_upserted
                    ELSE collection_state.backfill_rows
                END,
                collection_mode='backfill'
            """,
            (
                str(lane_id),
                success_at,
                window_start.isoformat(timespec="seconds"),
                window_end.isoformat(timespec="seconds"),
                error[:4000],
                int(rows_upserted),
                next_start.isoformat(timespec="seconds"),
                int(rows_upserted),
            ),
        )


def complete_backfill(
    path: Path,
    lane_id: str,
    archive_start: datetime,
    archive_end: datetime,
) -> None:
    """Отметить архивный проход полосы завершённым."""
    now = datetime.now().isoformat(timespec="seconds")
    with connect(path) as conn:
        conn.execute(
            """
            INSERT INTO collection_state (
                lane_id, last_success_at, last_error, backfill_complete,
                backfill_started_at, backfill_completed_at, archive_start,
                archive_end, backfill_next_start, collection_mode
            ) VALUES (?,?,'',1,?,?,?,?,?,'incremental')
            ON CONFLICT(lane_id) DO UPDATE SET
                last_success_at=excluded.last_success_at,
                last_error='',
                backfill_complete=1,
                backfill_started_at=COALESCE(collection_state.backfill_started_at, excluded.backfill_started_at),
                backfill_completed_at=excluded.backfill_completed_at,
                archive_start=excluded.archive_start,
                archive_end=excluded.archive_end,
                backfill_next_start=excluded.backfill_next_start,
                collection_mode='incremental'
            """,
            (
                str(lane_id),
                now,
                now,
                now,
                archive_start.isoformat(timespec="seconds"),
                archive_end.isoformat(timespec="seconds"),
                archive_end.isoformat(timespec="seconds"),
            ),
        )


def mark_backfill_error(path: Path, lane_id: str, error: str) -> None:
    """Сохранить ошибку архивного прохода без потери прогресса."""
    with connect(path) as conn:
        conn.execute(
            """
            INSERT INTO collection_state (lane_id, last_error, backfill_complete, collection_mode)
            VALUES (?, ?, 0, 'backfill')
            ON CONFLICT(lane_id) DO UPDATE SET
                last_error=excluded.last_error,
                backfill_complete=0,
                collection_mode='backfill'
            """,
            (str(lane_id), error[:4000]),
        )


def _state_progress(item: dict[str, Any]) -> dict[str, Any]:
    item["backfill_percent"] = 0.0
    if int(item.get("backfill_complete") or 0):
        item["backfill_percent"] = 100.0
        return item
    try:
        start = datetime.fromisoformat(str(item.get("archive_start") or ""))
        end = datetime.fromisoformat(str(item.get("archive_end") or ""))
        current = datetime.fromisoformat(str(item.get("backfill_next_start") or ""))
        total = max((end - start).total_seconds(), 1.0)
        done = min(max((current - start).total_seconds(), 0.0), total)
        item["backfill_percent"] = round(done * 100.0 / total, 1)
    except (ValueError, TypeError):
        pass
    return item


def get_collection_states(path: Path) -> list[dict[str, Any]]:
    """Получить состояние сборщика без миграции базы из веб-процесса."""
    if not path.exists():
        return []
    with connect_readonly(path) as conn:
        rows = conn.execute(
            """
            SELECT lane_id, last_success_at, last_window_start, last_window_end,
                   last_error, rows_upserted, backfill_complete,
                   backfill_started_at, backfill_completed_at, archive_start,
                   archive_end, backfill_next_start, backfill_rows, collection_mode,
                   mariadb_last_success_at, mariadb_last_error, mariadb_rows_matched,
                   mariadb_rows_missing, mariadb_rows_mismatch
            FROM collection_state
            ORDER BY CAST(lane_id AS INTEGER) DESC
            """
        ).fetchall()
    return [_state_progress(dict(row)) for row in rows]


def database_health(path: Path) -> dict[str, Any]:
    """Быстро проверить наличие схемы без полного сканирования таблиц."""
    if not path.exists():
        return {
            "ok": False,
            "ready": False,
            "path": str(path),
            "error": "База статистики ещё не создана сборщиком.",
        }
    try:
        with connect_readonly(path) as conn:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('transactions','collection_state','log_events')"
                )
            }
            if {"transactions", "collection_state", "log_events"} - tables:
                return {
                    "ok": False,
                    "ready": False,
                    "path": str(path),
                    "error": "Схема статистики ещё не инициализирована.",
                }
            last = conn.execute("SELECT MAX(last_success_at) FROM collection_state").fetchone()[0]
            state = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN backfill_complete=1 THEN 1 ELSE 0 END) FROM collection_state"
            ).fetchone()
        return {
            "ok": True,
            "ready": True,
            "path": str(path),
            "last_collected_at": last,
            "lanes_with_state": int(state[0] or 0),
            "lanes_backfilled": int(state[1] or 0),
        }
    except (sqlite3.Error, OSError) as exc:
        return {"ok": False, "ready": False, "path": str(path), "error": str(exc)}


def upsert_log_events(
    path: Path,
    lane_id: str,
    events: Iterable[ParsedLogEvent],
    *,
    connection: sqlite3.Connection | None = None,
) -> int:
    """Сохранить ERROR/WARNING без дублирования одинаковых строк."""
    collected_at = datetime.now().isoformat(timespec="seconds")
    payload = [
        (
            str(lane_id),
            item.event_key,
            item.event_ts.isoformat(timespec="milliseconds"),
            item.level,
            item.source,
            item.message,
            item.raw_line,
            collected_at,
        )
        for item in events
    ]
    if not payload:
        return 0
    with _writer(path, connection) as conn:
        conn.executemany(
            """INSERT INTO log_events
            (lane_id,event_key,event_ts,level,source,message,raw_line,collected_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(lane_id,event_key) DO UPDATE SET
                event_ts=excluded.event_ts, level=excluded.level, source=excluded.source,
                message=excluded.message, raw_line=excluded.raw_line, collected_at=excluded.collected_at""",
            payload,
        )
    return len(payload)


def query_log_events(
    path: Path,
    start: datetime,
    end: datetime,
    *,
    lane_ids: list[str] | None = None,
    levels: list[str] | None = None,
    sources: list[str] | None = None,
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    """Получить страницу ошибок и предупреждений с корректной сводкой."""
    where = ["event_ts>=?", "event_ts<?"]
    params: list[Any] = [start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds")]
    if lane_ids:
        placeholders = ",".join("?" for _ in lane_ids)
        where.append(f"lane_id IN ({placeholders})")
        params.extend(str(value) for value in lane_ids)
    normalized_levels = [
        str(value).upper() for value in (levels or []) if str(value).upper() in {"ERROR", "WARNING"}
    ]
    if normalized_levels:
        placeholders = ",".join("?" for _ in normalized_levels)
        where.append(f"level IN ({placeholders})")
        params.extend(normalized_levels)
    normalized_sources = [str(value) for value in (sources or []) if str(value)]
    if normalized_sources:
        placeholders = ",".join("?" for _ in normalized_sources)
        where.append(f"source IN ({placeholders})")
        params.extend(normalized_sources)
    safe_limit = max(1, min(int(limit), 50000))
    safe_offset = max(0, int(offset))
    condition = " AND ".join(where)
    with connect_readonly(path) as conn:
        summary_row = conn.execute(
            f"SELECT COUNT(*) total, SUM(level='ERROR') errors, SUM(level='WARNING') warnings FROM log_events WHERE {condition}",
            params,
        ).fetchone()
        rows = conn.execute(
            f"SELECT lane_id,event_ts,level,source,message,raw_line FROM log_events WHERE {condition} "
            "ORDER BY event_ts DESC, lane_id DESC LIMIT ? OFFSET ?",
            [*params, safe_limit, safe_offset],
        ).fetchall()
    summary = add_percentages(
        {
            "total": int(summary_row["total"] or 0),
            "error": int(summary_row["errors"] or 0),
            "warning": int(summary_row["warnings"] or 0),
        }
    )
    return {
        "summary": summary,
        "rows": [dict(row) for row in rows],
        "limit": safe_limit,
        "offset": safe_offset,
    }


def query_log_event_groups(
    path: Path,
    start: datetime,
    end: datetime,
    *,
    lane_ids: list[str] | None = None,
    levels: list[str] | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Сгруппировать ERROR/WARNING по полосе и источнику сообщения."""
    where = ["event_ts>=?", "event_ts<?"]
    params: list[Any] = [start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds")]
    if lane_ids:
        placeholders = ",".join("?" for _ in lane_ids)
        where.append(f"lane_id IN ({placeholders})")
        params.extend(str(value) for value in lane_ids)
    normalized_levels = [
        str(value).upper() for value in (levels or []) if str(value).upper() in {"ERROR", "WARNING"}
    ]
    if normalized_levels:
        placeholders = ",".join("?" for _ in normalized_levels)
        where.append(f"level IN ({placeholders})")
        params.extend(normalized_levels)
    condition = " AND ".join(where)
    safe_limit = max(1, min(int(limit), 5000))
    with connect_readonly(path) as conn:
        summary_row = conn.execute(
            f"SELECT COUNT(*) total, SUM(level='ERROR') errors, "
            f"SUM(level='WARNING') warnings FROM log_events WHERE {condition}",
            params,
        ).fetchone()
        rows = conn.execute(
            f"""
            WITH filtered AS (
                SELECT lane_id,event_ts,level,source,message,
                       ROW_NUMBER() OVER (
                           PARTITION BY lane_id,source ORDER BY event_ts DESC,event_key DESC
                       ) AS row_number
                FROM log_events WHERE {condition}
            )
            SELECT lane_id,source,COUNT(*) AS total,
                   SUM(level='ERROR') AS errors,
                   SUM(level='WARNING') AS warnings,
                   MIN(event_ts) AS first_event_ts,
                   MAX(event_ts) AS last_event_ts,
                   MAX(CASE WHEN row_number=1 THEN message ELSE '' END) AS latest_message
            FROM filtered
            GROUP BY lane_id,source
            ORDER BY last_event_ts DESC,CAST(lane_id AS INTEGER) DESC,source
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    summary = add_percentages(
        {
            "total": int(summary_row["total"] or 0),
            "error": int(summary_row["errors"] or 0),
            "warning": int(summary_row["warnings"] or 0),
        }
    )
    groups: list[dict[str, Any]] = []
    all_events = max(0, int(summary.get("total", 0)))
    for row in rows:
        item = dict(row)
        group_total = int(item.get("total") or 0)
        errors = int(item.get("errors") or 0)
        warnings = int(item.get("warnings") or 0)
        item["total_pct"] = round(group_total * 100.0 / all_events, 2) if all_events else 0.0
        item["error_pct"] = round(errors * 100.0 / group_total, 2) if group_total else 0.0
        item["warning_pct"] = round(warnings * 100.0 / group_total, 2) if group_total else 0.0
        groups.append(item)
    return {"summary": summary, "groups": groups, "limit": safe_limit}


def optimize_database(path: Path) -> None:
    """Обновить статистику планировщика SQLite после массовой загрузки."""
    with connect(path) as conn:
        conn.execute("PRAGMA optimize")
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def cleanup_retention(path: Path, cutoff: datetime) -> dict[str, int]:
    """Удалить транзакции и события старше настроенной глубины хранения."""
    cutoff_value = cutoff.isoformat(timespec="milliseconds")
    with connect(path) as conn:
        tx = conn.execute("DELETE FROM transactions WHERE transaction_ts < ?", (cutoff_value,)).rowcount
        events = conn.execute("DELETE FROM log_events WHERE event_ts < ?", (cutoff_value,)).rowcount
    with connect(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    return {"transactions": max(0, tx), "log_events": max(0, events)}
