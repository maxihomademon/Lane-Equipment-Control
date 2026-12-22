"""Запуск пользовательских операций в фоновых потоках Gunicorn-воркера."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .logging_setup import clear_log_context, log_event, set_log_context
from .operation_store import ActiveOperation, OperationStore

LOG = logging.getLogger("lane-background-tasks")
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lane-task")

ProgressCallback = Callable[..., None]
TaskFunction = Callable[[ProgressCallback], dict[str, Any] | None]


def submit_task(
    *,
    kind: str,
    title: str,
    task: TaskFunction,
    total: int = 0,
    lane_id: str = "",
    metadata: dict[str, Any] | None = None,
    result_url: str = "",
    resource: str = "",
    store: OperationStore | None = None,
) -> str:
    """Создать операцию и выполнить функцию в фоне с общим хранилищем прогресса."""
    store = store or operation_store()
    try:
        operation_id = store.create(
            kind, title, total=total, lane_id=lane_id, metadata=metadata, resource=resource
        )
    except ActiveOperation as active:
        return active.operation_id

    def runner() -> None:
        started = time.monotonic()
        set_log_context(operation_id=operation_id, lane_id=lane_id, stage="start")

        def progress(
            *,
            current: int | None = None,
            total: int | None = None,
            percent: float | None = None,
            stage: str | None = None,
            message: str | None = None,
            lane_id: str | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> None:
            store.update(
                operation_id,
                current=current,
                total=total,
                percent=percent,
                stage=stage,
                message=message,
                lane_id=lane_id,
                metadata=metadata,
            )
            if stage is not None:
                set_log_context(stage=stage)
            log_event(
                LOG,
                logging.INFO,
                "operation.progress",
                message or "Прогресс операции",
                current=current,
                total=total,
                percent=percent,
                stage=stage,
            )

        try:
            store.start(operation_id)
            log_event(LOG, logging.INFO, "operation.start", title, kind=kind, total=total)
            result = task(progress) or {}
            duration_ms = int((time.monotonic() - started) * 1000)
            code = result.get("exit_code", 0)
            if code != 0:
                store.fail(operation_id, f"Команда завершилась с кодом {code}", result=result)
                log_event(
                    LOG,
                    logging.WARNING,
                    "operation.command_failed",
                    title,
                    duration_ms=duration_ms,
                    exit_code=code,
                )
            else:
                store.finish(operation_id, result=result, result_url=result_url)
                log_event(LOG, logging.INFO, "operation.complete", title, duration_ms=duration_ms)
        except Exception as exc:  # noqa: BLE001
            duration_ms = int((time.monotonic() - started) * 1000)
            store.fail(operation_id, str(exc))
            log_event(LOG, logging.ERROR, "operation.failed", title, duration_ms=duration_ms, error=str(exc))
            LOG.exception("Фоновая операция завершилась ошибкой")
        finally:
            clear_log_context()

    try:
        _EXECUTOR.submit(runner)
    except RuntimeError as exc:
        store.fail(operation_id, str(exc))
        raise
    return operation_id


def operation_store() -> OperationStore:
    """Вернуть общее хранилище прогресса для API и шаблонов."""
    return OperationStore()
