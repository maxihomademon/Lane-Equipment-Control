"""Периодическая проверка версий пакетов с историей изменений."""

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
from .package_version_store import (
    cleanup_package_history,
    history_database_path,
    record_package_results,
)
from .package_versions import (
    configured_packages,
    package_versions_config,
    run_package_check,
    save_package_results,
)

LOG = logging.getLogger("lane-package-version-collector")
_STOP = False


def _stop(_signum, _frame) -> None:
    """Запросить корректное завершение цикла после текущего шага."""
    global _STOP
    _STOP = True


def collect_package_versions_once() -> dict[str, int]:
    """Проверить все полосы и сохранить текущие значения и историю."""
    config = load_config()
    section = package_versions_config(config)
    if not section.get("enabled", True):
        log_event(
            LOG,
            logging.WARNING,
            "packages.disabled",
            "Проверка версий пакетов отключена",
        )
        return {"lanes": 0, "packages": 0, "changes": 0, "deleted": 0}
    lane_ids = [str(lane.get("id")) for lane in config.lanes]
    packages = configured_packages(config)
    store = OperationStore()
    operation_id = store.create(
        "packages.scheduled",
        "Плановая проверка версий пакетов",
        total=max(1, len(lane_ids)),
        metadata={"lanes": lane_ids, "packages": packages},
    )
    store.start(operation_id, stage="ssh", message="Подключение к полосам")
    set_log_context(operation_id=operation_id, stage="ssh")
    if not packages:
        result = {"lanes": len(lane_ids), "packages": 0, "changes": 0, "deleted": 0}
        store.finish(operation_id, message="Список пакетов пуст", result=result)
        log_event(
            LOG,
            logging.WARNING,
            "packages.empty",
            "В конфигурации не задано ни одного пакета",
        )
        clear_log_context()
        return result

    def progress(**values) -> None:
        """Передать прогресс SSH-проверки в общее хранилище операций."""
        store.update(operation_id, **values)
        log_event(
            LOG,
            logging.INFO,
            "packages.progress",
            str(values.get("message") or "Проверка версий пакетов"),
            current=values.get("current"),
            total=values.get("total"),
            percent=values.get("percent"),
            lane=values.get("lane_id"),
            stage=values.get("stage"),
        )

    try:
        payload = run_package_check(config, lane_ids, packages, progress_callback=progress)
        store.update(operation_id, percent=92, stage="save", message="Сохранение текущих версий")
        changes = record_package_results(history_database_path(config), payload)
        save_package_results(config, payload)
        retention_days = int(section.get("history_retention_days", 365))
        deleted = cleanup_package_history(
            history_database_path(config),
            local_now(config) - timedelta(days=retention_days),
        )
        errors = sum(bool(item.get("error")) for item in payload.get("items", []))
        result = {
            "errors": errors,
            "lanes": len(lane_ids),
            "packages": len(packages),
            "changes": changes,
            "deleted": deleted,
        }
        message = f"Проверка пакетов завершена. Полос с ошибками: {errors}"
        store.finish(
            operation_id,
            message=message,
            result=result,
            result_url="/summary/package-versions",
        )
        log_event(
            LOG,
            logging.INFO,
            "packages.cycle.complete",
            "Проверка версий пакетов завершена",
            **result,
        )
        return result
    except Exception as exc:
        store.fail(operation_id, str(exc))
        log_event(
            LOG,
            logging.ERROR,
            "packages.cycle.failed",
            "Проверка версий пакетов завершилась ошибкой",
            error=str(exc),
        )
        LOG.exception("Ошибка плановой проверки пакетов")
        raise
    finally:
        clear_log_context()


def main() -> None:
    """Запустить независимый тридцатиминутный цикл проверки пакетов."""
    configure_logging("lane-package-version-collector")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    config = load_config()
    section = package_versions_config(config)
    interval_minutes = max(1, min(int(section.get("refresh_interval_minutes", 30)), 1440))
    run_once = os.getenv("PACKAGE_CHECK_ONCE", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    log_event(
        LOG,
        logging.INFO,
        "packages.collector.start",
        "Сборщик версий пакетов запущен",
        interval_minutes=interval_minutes,
    )
    while not _STOP:
        started = time.monotonic()
        try:
            collect_package_versions_once()
        except Exception:  # Ошибка уже подробно записана внутри цикла.
            if run_once:
                raise
        if run_once:
            return
        sleep_seconds = max(5, interval_minutes * 60 - int(time.monotonic() - started))
        log_event(
            LOG,
            logging.INFO,
            "packages.collector.sleep",
            "Ожидание следующей проверки",
            sleep_seconds=sleep_seconds,
        )
        for _ in range(sleep_seconds):
            if _STOP:
                return
            time.sleep(1)


if __name__ == "__main__":
    main()
