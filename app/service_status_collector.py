"""Периодический сбор состояний независимых systemd-служб полос."""

from __future__ import annotations

import logging
import os
import signal
import time
from datetime import timedelta

from .config_loader import load_config, local_now
from .logging_setup import (
    clear_log_context,
    configure_logging,
    log_event,
    set_log_context,
)
from .operation_store import OperationStore
from .service_status_store import (
    cleanup_service_history,
    record_service_results,
    status_database_path,
)
from .service_statuses import run_service_check, service_monitor_config

LOG = logging.getLogger("lane-service-status-collector")
_STOP = False


def _stop(_signum, _frame) -> None:
    """Запросить корректное завершение после текущего цикла."""
    global _STOP
    _STOP = True


def collect_service_statuses_once() -> dict[str, int]:
    """Проверить все полосы и сохранить текущие состояния служб."""
    config = load_config()
    section = service_monitor_config(config)
    if not section.get("enabled", True):
        log_event(LOG, logging.WARNING, "services.disabled", "Контроль служб отключён")
        return {"lanes": 0, "services": 0, "changes": 0, "deleted": 0}

    lane_ids = [str(lane.get("id")) for lane in config.lanes]
    store = OperationStore()
    operation_id = store.create(
        "services.scheduled",
        "Плановая проверка служб полос",
        total=max(1, len(lane_ids)),
        metadata={"lanes": lane_ids},
    )
    store.start(operation_id, stage="ssh", message="Подключение к полосам")
    set_log_context(operation_id=operation_id, stage="ssh")

    def progress(**values) -> None:
        """Записать прогресс проверки в общую панель операций."""
        store.update(operation_id, **values)
        log_event(
            LOG,
            logging.INFO,
            "services.progress",
            str(values.get("message") or "Проверка служб"),
            current=values.get("current"),
            total=values.get("total"),
            percent=values.get("percent"),
            lane=values.get("lane_id"),
            stage=values.get("stage"),
        )

    try:
        payload = run_service_check(config, lane_ids, progress_callback=progress)
        store.update(operation_id, percent=92, stage="save", message="Сохранение статусов служб")
        changes = record_service_results(status_database_path(config), payload)
        retention_days = int(section.get("history_retention_days", 365))
        deleted = cleanup_service_history(
            status_database_path(config),
            local_now(config) - timedelta(days=retention_days),
        )
        services = sum(len(item.get("services", {})) for item in payload.get("items", []))
        errors = sum(bool(item.get("error")) for item in payload.get("items", []))
        result = {
            "errors": errors,
            "lanes": len(lane_ids),
            "services": services,
            "changes": changes,
            "deleted": deleted,
        }
        message = f"Проверка служб завершена. Полос с ошибками: {errors}"
        store.finish(operation_id, message=message, result=result)
        log_event(
            LOG,
            logging.INFO,
            "services.cycle.complete",
            "Проверка служб завершена",
            **result,
        )
        return result
    except Exception as exc:
        store.fail(operation_id, str(exc))
        log_event(
            LOG,
            logging.ERROR,
            "services.cycle.failed",
            "Проверка служб завершилась ошибкой",
            error=str(exc),
        )
        LOG.exception("Ошибка плановой проверки служб")
        raise
    finally:
        clear_log_context()


def main() -> None:
    """Запустить независимый цикл контроля служб."""
    configure_logging("lane-service-status-collector")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    config = load_config()
    section = service_monitor_config(config)
    interval_minutes = int(section.get("refresh_interval_minutes", 30))
    run_once = os.getenv("SERVICE_STATUS_CHECK_ONCE", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    log_event(
        LOG,
        logging.INFO,
        "services.collector.start",
        "Сборщик статусов служб запущен",
        interval_minutes=interval_minutes,
    )
    while not _STOP:
        started = time.monotonic()
        try:
            collect_service_statuses_once()
        except Exception:  # Подробная ошибка уже записана внутри цикла.
            if run_once:
                raise
        if run_once:
            return
        sleep_seconds = max(5, interval_minutes * 60 - int(time.monotonic() - started))
        log_event(
            LOG,
            logging.INFO,
            "services.collector.sleep",
            "Ожидание следующей проверки служб",
            sleep_seconds=sleep_seconds,
        )
        for _ in range(sleep_seconds):
            if _STOP:
                return
            time.sleep(1)


if __name__ == "__main__":
    main()
