"""Фоновый сбор статистики, предупреждений и ошибок с контроллеров полос.

В начале каждого цикла читается актуальное окно каждой полосы, затем часть
архива с сохранённой позиции. Данные и позиция пишутся в одной транзакции.
"""

from __future__ import annotations

import logging
import os
import signal
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from datetime import time as dt_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .antenna_report import (
    build_remote_log_date_range_command,
    parse_remote_log_date_range,
)
from .config_loader import AppConfig, load_config
from .log_events import parse_log_events
from .log_reader import check_log_reader, parse_rows, report_ssh
from .log_reader import read_window as _read_window
from .logging_setup import (
    clear_log_context,
    configure_logging,
    log_event,
    set_log_context,
)
from .mariadb_enrichment import enrich_rows
from .operation_store import OperationStore
from .ssh_client import SSHExecutor
from .statistics_db import (
    begin_backfill,
    cleanup_retention,
    complete_backfill,
    connect,
    database_path,
    ensure_collection_profile,
    get_collection_states,
    init_database,
    mark_backfill_error,
    optimize_database,
    update_backfill_progress,
    update_collection_state,
    update_mariadb_state,
    upsert_log_events,
    upsert_rows,
)

LOG = logging.getLogger("lane-statistics-collector")
# Версия меняется только при изменении разбора логов или схемы данных.
# Изменение отчётов не должно запускать повторный годовой backfill.
PARSER_VERSION = "lane-loop-v2"
_STOP = False


@dataclass(frozen=True)
class LaneWindow:
    """Окно свежих данных либо партия архивных суток.

    Если границы архива неизвестны, start и end задают допустимый диапазон.
    Уточнение по SSH выполняется только при обработке самой партии.
    """

    lane: dict
    start: datetime
    end: datetime
    full_backfill: bool
    archive_start: datetime | None = None
    archive_end: datetime | None = None


@dataclass
class CycleTotals:
    """Счётчики одного цикла сбора."""

    lanes: int = 0
    windows: int = 0
    transactions: int = 0
    log_events: int = 0
    errors: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "lanes": self.lanes,
            "windows": self.windows,
            "transactions": self.transactions,
            "log_events": self.log_events,
            "errors": self.errors,
        }


def _stop(_signum, _frame) -> None:
    global _STOP
    _STOP = True


def _bool_env(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _local_now(timezone_name: str) -> datetime:
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        timezone = ZoneInfo("UTC")
    return datetime.now(timezone).replace(tzinfo=None)


def _state_datetime(state: dict | None, key: str) -> datetime | None:
    value = state.get(key) if state else None
    if not value:
        return None
    try:
        value = datetime.fromisoformat(str(value))
        return value if value.tzinfo is None else None
    except ValueError:
        return None


def _discover_archive_range(
    config: AppConfig, lane: dict, report_cfg: dict, now: datetime, retention_cutoff: datetime, timeout: int
) -> tuple[datetime, datetime]:
    ssh_cfg = report_ssh(config, lane, report_cfg, timeout)
    result = SSHExecutor(ssh_cfg).run(
        build_remote_log_date_range_command(report_cfg), max_output_bytes=1024 * 1024
    )
    check_log_reader(result.exit_code, result.stderr)
    first_date, last_date = parse_remote_log_date_range(result.stdout)
    start = max(datetime.combine(first_date, dt_time.min), retention_cutoff)
    end = min(datetime.combine(last_date + timedelta(days=1), dt_time.min), now + timedelta(minutes=1))
    if end <= start:
        start = max(now - timedelta(days=1), retention_cutoff)
        end = now + timedelta(minutes=1)
    return start, end


def _split_by_day(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Разбить период по границам суток, сохранив неполные крайние интервалы."""
    result: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        next_midnight = datetime.combine(cursor.date() + timedelta(days=1), dt_time.min)
        chunk_end = min(next_midnight, end)
        result.append((cursor, chunk_end))
        cursor = chunk_end
    return result


def _prepare_windows(
    config: AppConfig,
    stats_cfg: dict,
    states: dict[str, dict],
    now: datetime,
    startup: bool,
    force_full: bool,
    progress: OperationStore,
    operation_id: str,
) -> list[LaneWindow]:
    """Сначала подготовить актуальные окна, затем ограниченную часть архива.

    Актуальные данные каждой полосы всегда читаются раньше исторического
    backfill. Это не позволяет длительному годовому проходу блокировать
    30-минутное обновление статистики.
    """
    retention_days = max(1, min(int(stats_cfg.get("retention_days", 365)), 3650))
    retention_cutoff = now - timedelta(days=retention_days)
    startup_rescan_days = max(1, min(int(stats_cfg.get("startup_rescan_days", 2)), 31))
    overlap_hours = max(1, min(int(stats_cfg.get("refresh_overlap_hours", 26)), 168))
    chunk_days = max(1, min(int(stats_cfg.get("backfill_chunk_days", 1)), 31))
    archive_enabled = bool(stats_cfg.get("full_archive_backfill", True))

    urgent_windows: list[LaneWindow] = []
    startup_catchup_windows: list[LaneWindow] = []
    archive_windows: list[LaneWindow] = []
    lanes = [lane for lane in config.lanes if isinstance(lane.get("antenna_report"), dict)]
    progress.update(
        operation_id,
        current=0,
        total=max(1, len(lanes)),
        percent=5,
        stage="discover",
        message="Подготовка актуальных и архивных диапазонов",
    )

    for index, lane in enumerate(lanes, start=1):
        if _STOP:
            break
        lane_id = str(lane.get("id", ""))
        set_log_context(operation_id=operation_id, lane_id=lane_id, stage="discover")
        progress.update(
            operation_id,
            current=index - 1,
            total=len(lanes),
            percent=5,
            lane_id=lane_id,
            stage="discover",
            message=f"Полоса {lane_id}: подготовка актуального окна",
        )

        # Сначала для каждой полосы читается одно актуальное окно. Оно не
        # дробится по суткам: удалённая команда сама просматривает все файлы
        # ротации и фильтрует строки по их фактической метке времени.
        urgent_start = max(now - timedelta(hours=overlap_hours), retention_cutoff)
        recent_end = now + timedelta(minutes=1)
        urgent_windows.append(LaneWindow(lane, urgent_start, recent_end, False))

        # После перезапуска дополнительно дочитывается часть периода, которая
        # старше обычного overlap, но входит в startup_rescan_days.
        if startup:
            startup_start = max(now - timedelta(days=startup_rescan_days), retention_cutoff)
            if startup_start < urgent_start:
                for window_start, window_end in _split_by_day(startup_start, urgent_start):
                    startup_catchup_windows.append(LaneWindow(lane, window_start, window_end, False))

        state = states.get(lane_id)
        needs_backfill = bool(
            archive_enabled and (force_full or not state or not int(state.get("backfill_complete") or 0))
        )
        if needs_backfill:
            archive_start = None if force_full else _state_datetime(state, "archive_start")
            archive_end = None if force_full else _state_datetime(state, "archive_end")
            if not archive_start or not archive_end or archive_end <= max(archive_start, retention_cutoff):
                # Только планируем поиск. Чтение всего архива здесь задерживало
                # получение свежих данных даже на других, исправных полосах.
                archive_windows.append(LaneWindow(lane, retention_cutoff, recent_end, True))
            else:
                archive_start = max(archive_start, retention_cutoff)
                archive_end = min(archive_end, recent_end)
                cursor = _state_datetime(state, "backfill_next_start")
                if cursor is None or not archive_start <= cursor <= archive_end:
                    cursor = archive_start
                batch_end = min(cursor + timedelta(days=chunk_days), archive_end)
                archive_windows.append(LaneWindow(lane, cursor, batch_end, True, archive_start, archive_end))

        progress.update(
            operation_id,
            current=index,
            total=len(lanes),
            percent=5,
            lane_id=lane_id,
        )

    log_event(
        LOG,
        logging.INFO,
        "collector.windows.prepared",
        "Диапазоны подготовлены: сначала актуальные, затем архивные",
        urgent_windows=len(urgent_windows),
        startup_catchup_windows=len(startup_catchup_windows),
        archive_windows=len(archive_windows),
        backfill_chunk_days=chunk_days,
    )
    return urgent_windows + startup_catchup_windows + archive_windows


def _resolve_batch(config: AppConfig, stats_cfg: dict, item: LaneWindow) -> list[LaneWindow]:
    """Уточнить архивный диапазон и разделить его на хронологические окна."""
    if not item.full_backfill:
        return [item]
    if item.archive_start is None:
        timeout = max(60, min(int(stats_cfg.get("backfill_command_timeout", 1800)), 86400))
        start, end = _discover_archive_range(
            config,
            item.lane,
            item.lane["antenna_report"],
            item.end - timedelta(minutes=1),
            item.start,
            timeout,
        )
        chunk_days = max(1, min(int(stats_cfg.get("backfill_chunk_days", 1)), 31))
        item = replace(
            item,
            start=start,
            end=min(start + timedelta(days=chunk_days), end),
            archive_start=start,
            archive_end=end,
        )
    return [replace(item, start=start, end=end) for start, end in _split_by_day(item.start, item.end)]


def _collect_window(
    config: AppConfig,
    stats_cfg: dict,
    db_path,
    item: LaneWindow,
    operation_id: str,
    progress: OperationStore,
    step: int,
    total_steps: int,
    part: int = 0,
    parts: int = 1,
) -> tuple[int, int]:
    lane = item.lane
    lane_id = str(lane.get("id", ""))
    report_cfg = lane["antenna_report"]
    timeout = max(
        30, min(int(stats_cfg.get("command_timeout", report_cfg.get("command_timeout", 600))), 24 * 60 * 60)
    )
    if item.full_backfill:
        timeout = max(60, min(int(stats_cfg.get("backfill_command_timeout", 1800)), 86400))
    max_output_bytes = max(
        8 * 1024 * 1024,
        min(
            int(
                stats_cfg.get(
                    "backfill_max_output_bytes", report_cfg.get("max_output_bytes", 64 * 1024 * 1024)
                )
            ),
            512 * 1024 * 1024,
        ),
    )
    ssh_cfg = report_ssh(config, lane, report_cfg, timeout)
    period_text = f"{item.start:%d.%m.%Y %H:%M}–{item.end:%d.%m.%Y %H:%M}"
    started = time.monotonic()

    def stage(offset: int, name: str, message: str) -> None:
        set_log_context(operation_id=operation_id, lane_id=lane_id, stage=name)
        position = step + (part * 4 + offset) / parts
        progress.update(
            operation_id,
            current=int(position),
            total=total_steps,
            percent=round(5.0 + position * 94.0 / max(total_steps, 1), 2),
            lane_id=lane_id,
            stage=name,
            message=message,
        )
        log_event(
            LOG,
            logging.INFO,
            f"collector.{name}",
            message,
            window_start=item.start.isoformat(),
            window_end=item.end.isoformat(),
        )

    stage(0, "read", f"Полоса {lane_id}: чтение логов {period_text}")
    result = _read_window(ssh_cfg, report_cfg, item.start, item.end, max_output_bytes)

    stage(1, "parse", f"Полоса {lane_id}: структурирование данных")
    rows = parse_rows(
        report_cfg,
        result.stdout,
        item.start,
        item.end,
        stats_cfg.get("loop_analysis", {}) if isinstance(stats_cfg.get("loop_analysis"), dict) else {},
    )
    events = parse_log_events(result.stdout, item.start, item.end)

    stage(2, "mariadb", f"Полоса {lane_id}: сопоставление с MariaDB")
    rows, mariadb_status = enrich_rows(config, lane, rows)

    stage(3, "save", f"Полоса {lane_id}: запись в SQLite")
    # Публикуем результат целиком: читатели не должны видеть частичное окно,
    # а курсор нельзя перемещать до успешной записи всех событий и транзакций.
    with connect(db_path) as connection:
        transaction_count = upsert_rows(db_path, lane_id, rows, connection=connection)
        event_count = upsert_log_events(db_path, lane_id, events, connection=connection)
        if rows or mariadb_status.error:
            update_mariadb_state(db_path, lane_id, mariadb_status, connection=connection)
        if item.full_backfill:
            update_backfill_progress(
                db_path,
                lane_id,
                item.start,
                item.end,
                item.end,
                transaction_count,
                connection=connection,
            )
        else:
            update_collection_state(
                db_path,
                lane_id,
                item.start,
                item.end,
                transaction_count,
                connection=connection,
            )

    log_event(
        LOG,
        logging.INFO,
        "collector.window.complete",
        "Диапазон обработан",
        transactions=transaction_count,
        log_events=event_count,
        stdout_bytes=len(result.stdout.encode("utf-8", errors="replace")),
        duration_ms=int((time.monotonic() - started) * 1000),
        stderr=(result.stderr or "")[:300],
    )
    return transaction_count, event_count


def collect_once(*, startup: bool, force_full: bool = False) -> CycleTotals:
    """Выполнить один полный цикл и сохранить подробный прогресс."""
    config = load_config()
    stats_cfg = config.raw.get("statistics", {})
    if not isinstance(stats_cfg, dict) or not stats_cfg.get("enabled", True):
        log_event(LOG, logging.WARNING, "collector.disabled", "Сбор статистики отключён")
        return CycleTotals()

    db_path = database_path(config)
    retention_days = max(1, min(int(stats_cfg.get("retention_days", 365)), 3650))
    timezone_name = str(stats_cfg.get("timezone", "Europe/Moscow"))
    now = _local_now(timezone_name)
    store = OperationStore()
    title = "Первичный сбор журналов" if startup else "Плановое обновление статистики"
    operation_id = store.create(
        "collector.startup" if startup else "collector.refresh",
        title,
        total=max(1, len(config.lanes)),
        metadata={"started_for": now.isoformat(timespec="seconds"), "force_full": force_full},
    )
    store.start(operation_id, stage="database", message="Подготовка структуры SQLite")
    set_log_context(operation_id=operation_id, stage="database")
    totals = CycleTotals()
    started = time.monotonic()

    try:

        def database_progress(message: str, current: int, total: int) -> None:
            """Передать прогресс миграции SQLite в общий диспетчер операций."""
            ratio = 0.0 if total <= 0 else current / total
            percent = min(5.0, max(0.0, ratio * 5.0))
            store.update(
                operation_id,
                current=current,
                total=total,
                percent=percent,
                stage="database",
                message=message,
            )
            log_event(
                LOG,
                logging.INFO,
                "collector.database.progress",
                message,
                current=current,
                total=total,
                percent=round(percent, 2),
            )

        init_database(db_path, progress=database_progress)
        store.update(
            operation_id,
            percent=5,
            stage="profile",
            message="Проверка профиля и состояния сбора",
        )
        profile_reset = ensure_collection_profile(
            db_path,
            parser_version=PARSER_VERSION,
            retention_days=retention_days,
        )
        if profile_reset:
            log_event(
                LOG,
                logging.INFO,
                "collector.profile.changed",
                "Изменился профиль данных; назначен повторный полный проход архивов",
                parser_version=PARSER_VERSION,
                retention_days=retention_days,
            )
        states = {str(item["lane_id"]): item for item in get_collection_states(db_path)}
        store.update(
            operation_id,
            percent=5,
            stage="discover",
            message="Подготовка списка полос и временных диапазонов",
        )
        windows = _prepare_windows(config, stats_cfg, states, now, startup, force_full, store, operation_id)
        total_steps = max(1, len(windows) * 4)
        store.update(
            operation_id,
            current=0,
            total=total_steps,
            percent=5,
            stage="read",
            message="Начало чтения журналов",
        )
        failed_lanes: set[str] = set()
        attempted_lanes: set[str] = set()
        for window_index, item in enumerate(windows):
            if _STOP:
                break
            lane_id = str(item.lane.get("id", ""))
            # Не затираем ошибку свежего окна и не пропускаем сбойные
            # архивные сутки. Остальные полосы продолжают сбор независимо.
            if lane_id in failed_lanes:
                continue
            attempted_lanes.add(lane_id)
            step = window_index * 4
            try:
                if item.full_backfill and item.archive_start is None:
                    set_log_context(operation_id=operation_id, lane_id=lane_id, stage="discover")
                    store.update(
                        operation_id,
                        lane_id=lane_id,
                        stage="discover",
                        message=f"Полоса {lane_id}: определение диапазона архивов",
                    )
                batch = _resolve_batch(config, stats_cfg, item)
                if item.full_backfill and batch:
                    first = batch[0]
                    begin_backfill(
                        db_path,
                        lane_id,
                        first.archive_start,
                        first.archive_end,
                        first.start,
                        reset_progress=force_full,
                    )
                for part, window in enumerate(batch):
                    if _STOP:
                        break
                    tx_count, event_count = _collect_window(
                        config,
                        stats_cfg,
                        db_path,
                        window,
                        operation_id,
                        store,
                        step,
                        total_steps,
                        part,
                        len(batch),
                    )
                    totals.transactions += tx_count
                    totals.log_events += event_count
                    totals.windows += 1
                else:
                    # Пустая партия означает, что предыдущий запуск записал
                    # последнее окно, но был остановлен до фиксации завершения.
                    last = batch[-1] if batch else item
                    if last.full_backfill and last.archive_end and last.end >= last.archive_end:
                        complete_backfill(db_path, lane_id, last.archive_start, last.archive_end)
            except Exception as exc:
                totals.errors += 1
                failed_lanes.add(lane_id)
                if item.full_backfill:
                    mark_backfill_error(db_path, lane_id, str(exc))
                else:
                    update_collection_state(db_path, lane_id, item.start, item.end, 0, str(exc))
                LOG.exception("Ошибка обработки полосы %s", lane_id)
            finally:
                completed_steps = min(total_steps, step + 4)
                store.update(
                    operation_id,
                    current=completed_steps,
                    total=total_steps,
                    percent=round(5.0 + completed_steps * 94.0 / total_steps, 2),
                )

        totals.lanes = len(attempted_lanes)
        if _STOP:
            store.fail(operation_id, "Получен сигнал остановки", message="Сбор прерван")
            return totals
        store.update(
            operation_id,
            percent=99,
            stage="cleanup",
            message=f"Удаление данных старше {retention_days} суток и оптимизация SQLite",
        )
        set_log_context(operation_id=operation_id, stage="cleanup")
        deleted = cleanup_retention(db_path, now - timedelta(days=retention_days))
        optimize_database(db_path)
        if failed_lanes:
            store.fail(
                operation_id,
                "Ошибки на полосах: " + ", ".join(sorted(failed_lanes)),
                message=f"Сбор завершён с ошибками. Успешных окон: {totals.windows}",
            )
        else:
            store.finish(
                operation_id,
                message="Сбор статистики завершён",
                result={
                    **totals.to_dict(),
                    "deleted": deleted,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
                result_url="/summary",
            )
        log_event(
            LOG,
            logging.INFO,
            "collector.cycle.complete",
            "Цикл сбора завершён",
            **totals.to_dict(),
            deleted=deleted,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return totals
    except Exception as exc:
        store.fail(operation_id, str(exc))
        log_event(
            LOG, logging.ERROR, "collector.cycle.failed", "Цикл сбора завершился ошибкой", error=str(exc)
        )
        raise
    finally:
        clear_log_context()


def main() -> None:
    """Запустить непрерывный цикл фонового сбора статистики."""
    configure_logging("lane-statistics-collector")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    config = load_config()
    stats_cfg = config.raw.get("statistics", {}) if isinstance(config.raw.get("statistics", {}), dict) else {}
    interval_minutes = max(1, min(int(stats_cfg.get("refresh_interval_minutes", 30)), 1440))
    run_once = _bool_env("COLLECT_ONCE", False)
    force_full = _bool_env("FORCE_FULL_BACKFILL", False)
    startup = True
    log_event(
        LOG,
        logging.INFO,
        "collector.start",
        "Сборщик статистики запущен",
        interval_minutes=interval_minutes,
        retention_days=int(stats_cfg.get("retention_days", 365)),
        force_full=force_full,
    )

    while not _STOP:
        cycle_started = time.monotonic()
        try:
            totals = collect_once(startup=startup, force_full=force_full)
            if run_once and (totals.errors or _STOP):
                raise SystemExit(1)
        except (sqlite3.OperationalError, TimeoutError) as exc:
            log_event(
                LOG,
                logging.ERROR,
                "collector.sqlite.unavailable",
                "SQLite временно недоступна",
                error=str(exc),
            )
            if run_once:
                raise
        except Exception as exc:
            log_event(
                LOG, logging.ERROR, "collector.unhandled", "Необработанная ошибка цикла", error=str(exc)
            )
            LOG.exception("Необработанная ошибка сборщика")
            if run_once:
                raise
        else:
            startup = False
            force_full = False
        if run_once:
            return
        sleep_seconds = max(5, interval_minutes * 60 - int(time.monotonic() - cycle_started))
        log_event(
            LOG, logging.INFO, "collector.sleep", "Ожидание следующего цикла", sleep_seconds=sleep_seconds
        )
        for _ in range(sleep_seconds):
            if _STOP:
                return
            time.sleep(1)


if __name__ == "__main__":
    main()
