"""Единая настройка структурированных журналов приложения.

Формат ориентирован на чтение через ``docker compose logs`` и grep. Каждая
запись содержит компонент, событие и дополнительные поля ``key=value``.
"""

from __future__ import annotations

import logging
import os
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

_OPERATION_ID: ContextVar[str] = ContextVar("operation_id", default="-")
_LANE_ID: ContextVar[str] = ContextVar("lane_id", default="-")
_STAGE: ContextVar[str] = ContextVar("stage", default="-")


def set_log_context(
    *, operation_id: str | None = None, lane_id: str | None = None, stage: str | None = None
) -> None:
    """Установить контекст, автоматически добавляемый в последующие записи."""
    if operation_id is not None:
        _OPERATION_ID.set(operation_id or "-")
    if lane_id is not None:
        _LANE_ID.set(lane_id or "-")
    if stage is not None:
        _STAGE.set(stage or "-")


def clear_log_context() -> None:
    """Сбросить контекст после завершения запроса или фоновой операции."""
    _OPERATION_ID.set("-")
    _LANE_ID.set("-")
    _STAGE.set("-")


def _safe(value: Any) -> str:
    text = str(value).replace("\n", "\\n").replace("\r", "\\r")
    if any(char.isspace() for char in text) or '"' in text:
        return '"' + text.replace('"', '\\"') + '"'
    return text


class DiagnosticFormatter(logging.Formatter):
    """Форматировать запись как человекочитаемый набор диагностических полей."""

    def format(self, record: logging.LogRecord) -> str:
        timestamp = (
            datetime.fromtimestamp(record.created, UTC).astimezone().isoformat(timespec="milliseconds")
        )
        fields: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "operation": getattr(record, "operation_id", _OPERATION_ID.get()),
            "lane": getattr(record, "lane_id", _LANE_ID.get()),
            "stage": getattr(record, "stage", _STAGE.get()),
            "event": getattr(record, "event", "message"),
        }
        extras = getattr(record, "fields", None)
        if isinstance(extras, dict):
            fields.update(extras)
        prefix = " ".join(
            f"{key}={_safe(value)}" for key, value in fields.items() if value not in (None, "", "-")
        )
        message = record.getMessage()
        output = f"{timestamp} {prefix} msg={_safe(message)}"
        if record.exc_info:
            output += "\n" + self.formatException(record.exc_info)
        return output


def configure_logging(component: str) -> None:
    """Настроить root-логгер один раз для веб-приложения или сборщика."""
    root = logging.getLogger()
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root.setLevel(level)
    if not any(getattr(handler, "_lane_diagnostic", False) for handler in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._lane_diagnostic = True  # type: ignore[attr-defined]
        handler.setFormatter(DiagnosticFormatter())
        root.handlers.clear()
        root.addHandler(handler)
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger(component).info(
        "Логирование настроено",
        extra={"event": "logging.ready", "fields": {"component": component, "level": level_name}},
    )


def log_event(logger: logging.Logger, level: int, event: str, message: str, **fields: Any) -> None:
    """Записать структурированное событие с произвольными диагностическими полями."""
    logger.log(level, message, extra={"event": event, "fields": fields})
