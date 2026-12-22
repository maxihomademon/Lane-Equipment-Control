"""Извлечение сообщений ERROR/WARNING из объединённых журналов полос."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

_TS_RE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
_LEVEL_RE = re.compile(r"\|\s*(?P<level>ERROR|WARNING|WARN)\s*\|", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedLogEvent:
    """Нормализованное предупреждение или ошибка из строки лога."""

    event_key: str
    event_ts: datetime
    level: str
    source: str
    message: str
    raw_line: str


def parse_log_events(text: str, start: datetime, end: datetime) -> list[ParsedLogEvent]:
    """Отобрать ERROR/WARNING в заданном временном диапазоне без дубликатов."""
    result: list[ParsedLogEvent] = []
    seen: set[str] = set()
    for line in text.splitlines():
        ts_match = _TS_RE.match(line)
        level_match = _LEVEL_RE.search(line)
        if not ts_match or not level_match:
            continue
        try:
            event_ts = datetime.strptime(ts_match.group("ts"), "%Y-%m-%d %H:%M:%S,%f")
        except ValueError:
            continue
        if not start <= event_ts < end:
            continue
        parts = [part.strip() for part in line.split("|")]
        source = parts[2] if len(parts) > 2 else ""
        message = " | ".join(parts[3:]).strip() if len(parts) > 3 else line
        level = (
            "WARNING" if level_match.group("level").upper() == "WARN" else level_match.group("level").upper()
        )
        key = hashlib.sha256(line.encode("utf-8", errors="replace")).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        result.append(ParsedLogEvent(key, event_ts, level, source, message, line))
    return result


def level_counts(events: Iterable[ParsedLogEvent]) -> dict[str, int]:
    """Подсчитать сообщения каждого уровня."""
    values = list(events)
    return {
        "total": len(values),
        "error": sum(item.level == "ERROR" for item in values),
        "warning": sum(item.level == "WARNING" for item in values),
    }
