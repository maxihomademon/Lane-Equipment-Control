"""Разбор сработок въездной, платёжной и выездной петель Driveway.

Модуль использует конечный автомат и очереди зон PRE/PAY/EXIT. Прямые
сообщения с ``vehicleuuid`` имеют приоритет; оставшиеся интервалы могут быть
сопоставлены с ближайшей транзакцией в допустимом временном окне.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

_TS_RE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
_LOOP_RE = re.compile(r"--->\s+(ENTRY|PAYMENT|EXIT) LOOP TOGGLED \((true|false)\)", re.I)
_ADD_PRE_RE = re.compile(r"a vehicle was added in PRE zone:\s*([0-9a-f-]{36})", re.I)
_MUGSHOT_RE = re.compile(r"mugshot request was sent for vehicle \(uuid:\s*([0-9a-f-]{36})\)", re.I)
_HEAD_RE = re.compile(
    r"head vehicle:\s*(?P<head>no|[0-9a-f-]{36})\s+vehicle under payment:\s*(?P<pay>no|[0-9a-f-]{36})",
    re.I,
)
_LANE_STATE_RE = re.compile(
    r"lane state:\s*(?P<pre_state>\d+)\s*,\s*(?P<pay_state>\d+)\s*,\s*(?P<exit_state>\d+)"
    r"\s+vehicles:\s*(?P<pre_count>\d+)\s*,\s*(?P<pay_count>\d+)\s*,\s*(?P<exit_count>\d+)\s*,\s*(?P<history_count>\d+)",
    re.I,
)
_EXIT_PRESCRIBED_RE = re.compile(r"EXIT_LOOP_OFF was prescribed to vehicle \(uuid:\s*([0-9a-f-]{36})\)", re.I)
_PUSH_HISTORY_RE = re.compile(r"push vehicle in history \(uuid:\s*([0-9a-f-]{36})\)", re.I)
_BUILTIN_EXIT_DURATION_RE = re.compile(r"exit loop on duration:\s*(\d+)\s*ms", re.I)
_DIRECTION_RE = re.compile(r"GetStatus\.lane_direction\s*:\s*(forward|reverse)", re.I)

LOOP_NAMES = ("entry", "payment", "exit")
LOOP_TITLES = {
    "entry": "Въездная петля",
    "payment": "Петля оплаты",
    "exit": "Выездная петля",
}


def _parse_timestamp(line: str) -> datetime | None:
    """Извлечь временную метку из строки Driveway."""
    match = _TS_RE.match(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S,%f")
    except ValueError:
        return None


def _milliseconds(start: datetime, end: datetime) -> int:
    """Вернуть неотрицательную длительность интервала в миллисекундах."""
    return max(0, int(round((end - start).total_seconds() * 1000)))


@dataclass
class _OpenLoop:
    """Изменяемое состояние физически зажатой петли."""

    name: str
    on_ts: datetime
    on_line: str
    vehicleuuid: str = ""
    confidence: str = "unassigned"
    direction: str = "unknown"
    evidence_lines: list[str] = field(default_factory=list)
    previous_uuid: str = ""
    rapid_gap_ms: int | None = None


@dataclass(frozen=True)
class LoopInterval:
    """Завершённая или оставшаяся зажатой сработка одной петли."""

    loop_name: str
    on_ts: datetime
    off_ts: datetime | None
    duration_ms: int | None
    vehicleuuid: str
    confidence: str
    direction: str
    classification: str
    on_line: str
    off_line: str
    evidence_lines: tuple[str, ...] = ()
    builtin_duration_ms: int | None = None

    @property
    def is_anomaly(self) -> bool:
        """Указать, содержит ли интервал признаки дребезга или ошибки."""
        return self.classification not in {"normal", "open"}

    def to_dict(self) -> dict[str, Any]:
        """Преобразовать интервал в JSON-совместимый словарь."""
        return {
            "loop_name": self.loop_name,
            "title": LOOP_TITLES.get(self.loop_name, self.loop_name),
            "on_ts": self.on_ts.isoformat(timespec="milliseconds"),
            "off_ts": self.off_ts.isoformat(timespec="milliseconds") if self.off_ts else "",
            "duration_ms": self.duration_ms,
            "vehicleuuid": self.vehicleuuid,
            "confidence": self.confidence,
            "direction": self.direction,
            "classification": self.classification,
            "on_line": self.on_line,
            "off_line": self.off_line,
            "evidence_lines": list(self.evidence_lines),
            "builtin_duration_ms": self.builtin_duration_ms,
        }


@dataclass(frozen=True)
class LoopMatch:
    """Все интервалы петель, сопоставленные одному проезду."""

    intervals: tuple[LoopInterval, ...] = ()

    def for_loop(self, loop_name: str) -> tuple[LoopInterval, ...]:
        """Вернуть интервалы заданной петли в хронологическом порядке."""
        return tuple(item for item in self.intervals if item.loop_name == loop_name)

    def count(self, loop_name: str) -> int:
        """Вернуть число сработок заданной петли."""
        return len(self.for_loop(loop_name))

    def main_duration_ms(self, loop_name: str) -> int | None:
        """Вернуть длительность основной сработки петли."""
        items = self.for_loop(loop_name)
        preferred = next((item for item in items if item.classification == "normal"), None)
        selected = preferred or (items[0] if items else None)
        return selected.duration_ms if selected else None

    @property
    def anomaly_count(self) -> int:
        """Посчитать повторные, короткие и незавершённые интервалы."""
        count = sum(1 for item in self.intervals if item.is_anomaly or item.off_ts is None)
        count += sum(max(0, self.count(name) - 1) for name in LOOP_NAMES)
        return count

    @property
    def code(self) -> str:
        """Классифицировать полноту цепочки ENTRY→PAYMENT→EXIT."""
        counts = [self.count(name) for name in LOOP_NAMES]
        if self.anomaly_count:
            return "anomaly"
        if counts == [1, 1, 1]:
            return "complete"
        if counts == [0, 0, 0]:
            return "none"
        return "partial"

    @property
    def excerpt(self) -> str:
        """Сформировать компактный фрагмент исходного журнала."""
        lines: list[tuple[datetime, str]] = []
        for item in self.intervals:
            lines.append((item.on_ts, item.on_line))
            if item.off_ts and item.off_line:
                lines.append((item.off_ts, item.off_line))
            for line in item.evidence_lines:
                timestamp = _parse_timestamp(line) or item.on_ts
                lines.append((timestamp, line))
        unique: list[str] = []
        seen: set[str] = set()
        for _timestamp, line in sorted(lines, key=lambda value: (value[0], value[1])):
            if line and line not in seen:
                seen.add(line)
                unique.append(line)
        return "\n".join(unique)

    def to_payload(self) -> list[dict[str, Any]]:
        """Вернуть интервалы для сохранения в SQLite."""
        return [item.to_dict() for item in self.intervals]


class LoopCorrelator:
    """Сопоставить физические интервалы петель с UUID транспортных средств."""

    def __init__(self, *, short_pulse_ms: int = 300, chatter_gap_ms: int = 300) -> None:
        self.short_pulse_ms = max(1, int(short_pulse_ms))
        self.chatter_gap_ms = max(0, int(chatter_gap_ms))
        self.open_loops: dict[str, _OpenLoop] = {}
        self.intervals: list[LoopInterval] = []
        self.pre: deque[str] = deque()
        self.pay: deque[str] = deque()
        self.exit: deque[str] = deque()
        self.current_head = ""
        self.under_payment = ""
        self.last_direction = "forward"
        self.last_off_ts: dict[str, datetime] = {}
        self.last_off_uuid: dict[str, str] = {}
        self.last_closed_exit_index: int | None = None

    @staticmethod
    def _append_once(queue: deque[str], vehicleuuid: str, *, left: bool = False) -> None:
        """Добавить UUID в очередь без дублирования."""
        if not vehicleuuid or vehicleuuid in queue:
            return
        queue.appendleft(vehicleuuid) if left else queue.append(vehicleuuid)

    @staticmethod
    def _remove(queue: deque[str], vehicleuuid: str) -> None:
        """Удалить UUID из очереди, если он присутствует."""
        try:
            queue.remove(vehicleuuid)
        except ValueError:
            pass

    def _assign(
        self, loop_name: str, vehicleuuid: str, confidence: str, direction: str, evidence: str = ""
    ) -> None:
        """Назначить UUID текущему открытому интервалу."""
        runtime = self.open_loops.get(loop_name)
        if runtime is None or not vehicleuuid:
            return
        runtime.vehicleuuid = vehicleuuid
        runtime.confidence = confidence
        runtime.direction = direction
        if evidence and evidence not in runtime.evidence_lines:
            runtime.evidence_lines.append(evidence)

    def _open(self, loop_name: str, timestamp: datetime, line: str) -> None:
        """Открыть новый интервал, корректно закрыв дублирующий ON."""
        if loop_name in self.open_loops:
            self._close(loop_name, timestamp, line, forced_classification="forced_duplicate_close")
        previous_off = self.last_off_ts.get(loop_name)
        gap_ms = _milliseconds(previous_off, timestamp) if previous_off else None
        runtime = _OpenLoop(
            name=loop_name,
            on_ts=timestamp,
            on_line=line,
            previous_uuid=self.last_off_uuid.get(loop_name, ""),
            rapid_gap_ms=gap_ms if gap_ms is not None and gap_ms <= self.chatter_gap_ms else None,
        )
        self.open_loops[loop_name] = runtime
        if loop_name == "payment":
            candidate = self.under_payment or self.current_head or (self.pay[0] if self.pay else "")
            self._assign(loop_name, candidate, "medium", "forward")
        elif loop_name == "exit":
            candidate = self.exit[0] if self.exit else (self.pay[0] if self.pay else "")
            self._assign(loop_name, candidate, "medium", "forward")
            if candidate:
                self._remove(self.pay, candidate)
                self._append_once(self.exit, candidate)

    def _close(
        self,
        loop_name: str,
        timestamp: datetime,
        line: str,
        *,
        forced_classification: str = "",
    ) -> None:
        """Закрыть интервал и обновить очереди движения."""
        runtime = self.open_loops.pop(loop_name, None)
        if runtime is None:
            self.intervals.append(
                LoopInterval(
                    loop_name=loop_name,
                    on_ts=timestamp,
                    off_ts=timestamp,
                    duration_ms=0,
                    vehicleuuid="",
                    confidence="unassigned",
                    direction="unknown",
                    classification="orphan_off",
                    on_line="",
                    off_line=line,
                )
            )
            return
        duration_ms = _milliseconds(runtime.on_ts, timestamp)
        classification = forced_classification or "normal"
        if not forced_classification and duration_ms < self.short_pulse_ms:
            classification = "short_pulse"
        elif not forced_classification and runtime.rapid_gap_ms is not None:
            if runtime.vehicleuuid and runtime.previous_uuid == runtime.vehicleuuid:
                classification = "rapid_repeat"
            elif not runtime.vehicleuuid or not runtime.previous_uuid:
                classification = "rapid_repeat_unconfirmed"

        interval = LoopInterval(
            loop_name=loop_name,
            on_ts=runtime.on_ts,
            off_ts=timestamp,
            duration_ms=duration_ms,
            vehicleuuid=runtime.vehicleuuid,
            confidence=runtime.confidence,
            direction=runtime.direction,
            classification=classification,
            on_line=runtime.on_line,
            off_line=line,
            evidence_lines=tuple(runtime.evidence_lines),
        )
        self.intervals.append(interval)
        index = len(self.intervals) - 1
        self.last_off_ts[loop_name] = timestamp
        self.last_off_uuid[loop_name] = runtime.vehicleuuid

        vehicleuuid = runtime.vehicleuuid
        if loop_name == "entry" and vehicleuuid:
            if runtime.direction == "reverse":
                self._remove(self.pre, vehicleuuid)
            else:
                self._remove(self.pre, vehicleuuid)
                self._append_once(self.pay, vehicleuuid)
        elif loop_name == "exit" and vehicleuuid:
            self._remove(self.pay, vehicleuuid)
            self._remove(self.exit, vehicleuuid)
            self.last_closed_exit_index = index

    def _replace_interval(self, index: int, **changes: Any) -> None:
        """Заменить неизменяемый интервал уточнёнными значениями."""
        source = self.intervals[index]
        values = source.to_dict()
        values.update(changes)
        self.intervals[index] = LoopInterval(
            loop_name=str(values["loop_name"]),
            on_ts=datetime.fromisoformat(str(values["on_ts"])),
            off_ts=datetime.fromisoformat(str(values["off_ts"])) if values.get("off_ts") else None,
            duration_ms=values.get("duration_ms"),
            vehicleuuid=str(values.get("vehicleuuid") or ""),
            confidence=str(values.get("confidence") or "unassigned"),
            direction=str(values.get("direction") or "unknown"),
            classification=str(values.get("classification") or "normal"),
            on_line=str(values.get("on_line") or ""),
            off_line=str(values.get("off_line") or ""),
            evidence_lines=tuple(values.get("evidence_lines") or ()),
            builtin_duration_ms=values.get("builtin_duration_ms"),
        )

    def process(self, timestamp: datetime, line: str) -> None:
        """Обработать одну хронологически отсортированную строку журнала."""
        loop_match = _LOOP_RE.search(line)
        if loop_match:
            loop_name = loop_match.group(1).lower()
            if loop_match.group(2).lower() == "true":
                self._open(loop_name, timestamp, line)
            else:
                self._close(loop_name, timestamp, line)
            return

        match = _ADD_PRE_RE.search(line)
        if match:
            vehicleuuid = match.group(1)
            self._append_once(self.pre, vehicleuuid)
            self._assign("entry", vehicleuuid, "high", "forward", line)
            return

        match = _MUGSHOT_RE.search(line)
        if match:
            vehicleuuid = match.group(1)
            self._append_once(self.pay, vehicleuuid, left=True)
            self._assign("payment", vehicleuuid, "high", "forward", line)
            return

        match = _HEAD_RE.search(line)
        if match:
            self.current_head = "" if match.group("head").lower() == "no" else match.group("head")
            self.under_payment = "" if match.group("pay").lower() == "no" else match.group("pay")
            self._assign("payment", self.under_payment, "high", "forward", line)
            return

        match = _LANE_STATE_RE.search(line)
        if match:
            # Снимок состояния подтверждает физическую занятость петли и
            # сохраняется рядом с исходными ON/OFF строками для диагностики.
            states = {
                "entry": int(match.group("pre_state")),
                "payment": int(match.group("pay_state")),
                "exit": int(match.group("exit_state")),
            }
            for loop_name, runtime in self.open_loops.items():
                if states.get(loop_name, 0) > 0 and line not in runtime.evidence_lines:
                    runtime.evidence_lines.append(line)
            return

        match = _EXIT_PRESCRIBED_RE.search(line)
        if match:
            vehicleuuid = match.group(1)
            self._assign("exit", vehicleuuid, "high", "forward", line)
            if self.last_closed_exit_index is not None:
                interval = self.intervals[self.last_closed_exit_index]
                if interval.off_ts and _milliseconds(interval.off_ts, timestamp) <= 1500:
                    evidence = list(interval.evidence_lines)
                    if line not in evidence:
                        evidence.append(line)
                    self._replace_interval(
                        self.last_closed_exit_index,
                        vehicleuuid=vehicleuuid,
                        confidence="high",
                        direction="forward",
                        evidence_lines=evidence,
                    )
            return

        match = _PUSH_HISTORY_RE.search(line)
        if match:
            vehicleuuid = match.group(1)
            for loop_name in LOOP_NAMES:
                runtime = self.open_loops.get(loop_name)
                if runtime and runtime.vehicleuuid == vehicleuuid and line not in runtime.evidence_lines:
                    runtime.evidence_lines.append(line)
            if self.last_closed_exit_index is not None:
                interval = self.intervals[self.last_closed_exit_index]
                reference = interval.off_ts or interval.on_ts
                if _milliseconds(reference, timestamp) <= 2000:
                    evidence = list(interval.evidence_lines)
                    if line not in evidence:
                        evidence.append(line)
                    self._replace_interval(
                        self.last_closed_exit_index,
                        vehicleuuid=interval.vehicleuuid or vehicleuuid,
                        confidence="high",
                        evidence_lines=evidence,
                    )
            self._remove(self.pre, vehicleuuid)
            self._remove(self.pay, vehicleuuid)
            self._remove(self.exit, vehicleuuid)
            return

        match = _BUILTIN_EXIT_DURATION_RE.search(line)
        if match and self.last_closed_exit_index is not None:
            interval = self.intervals[self.last_closed_exit_index]
            if interval.off_ts and _milliseconds(interval.off_ts, timestamp) <= 1000:
                evidence = list(interval.evidence_lines)
                if line not in evidence:
                    evidence.append(line)
                self._replace_interval(
                    self.last_closed_exit_index,
                    builtin_duration_ms=int(match.group(1)),
                    evidence_lines=evidence,
                )
            return

        match = _DIRECTION_RE.search(line)
        if match:
            self.last_direction = match.group(1).lower()

    def finalize(self, end: datetime) -> list[LoopInterval]:
        """Сохранить незакрытые интервалы как диагностические записи."""
        for loop_name, runtime in list(self.open_loops.items()):
            self.intervals.append(
                LoopInterval(
                    loop_name=loop_name,
                    on_ts=runtime.on_ts,
                    off_ts=None,
                    duration_ms=_milliseconds(runtime.on_ts, end),
                    vehicleuuid=runtime.vehicleuuid,
                    confidence=runtime.confidence,
                    direction=runtime.direction,
                    classification="open",
                    on_line=runtime.on_line,
                    off_line="",
                    evidence_lines=tuple(runtime.evidence_lines),
                )
            )
        self.open_loops.clear()
        return sorted(self.intervals, key=lambda item: (item.on_ts, item.loop_name))


def parse_loop_intervals(
    text: str,
    *,
    end: datetime,
    short_pulse_ms: int = 300,
    chatter_gap_ms: int = 300,
) -> list[LoopInterval]:
    """Разобрать все сработки петель из набора строк журнала."""
    parsed: list[tuple[datetime, int, str]] = []
    seen: set[str] = set()
    for line_number, line in enumerate(text.splitlines()):
        if line in seen:
            continue
        seen.add(line)
        timestamp = _parse_timestamp(line)
        if timestamp is not None:
            parsed.append((timestamp, line_number, line))
    correlator = LoopCorrelator(short_pulse_ms=short_pulse_ms, chatter_gap_ms=chatter_gap_ms)
    for timestamp, _line_number, line in sorted(parsed, key=lambda value: (value[0], value[1])):
        correlator.process(timestamp, line)
    return correlator.finalize(end)


def _fallback_score(loop_name: str, interval: LoopInterval, transaction_ts: datetime) -> float:
    """Оценить временную правдоподобность непрямого сопоставления."""
    reference = interval.off_ts or interval.on_ts
    delta = abs((reference - transaction_ts).total_seconds())
    if loop_name == "entry" and reference > transaction_ts:
        delta += 3600
    elif loop_name == "exit" and interval.on_ts > transaction_ts:
        # Запись транзакции обычно появляется после освобождения EXIT.
        # Сработка после записи менее правдоподобна и получает штраф.
        delta += 1800
    return delta


def _record_nearest(
    matches: dict[int, tuple[float, int | None]], key: int, candidate: int, score: float
) -> None:
    previous = matches.get(key)
    if previous is None or score < previous[0]:
        matches[key] = (score, candidate)
    elif score == previous[0]:
        matches[key] = (score, None)


def correlate_loops(
    transactions: Iterable[Any],
    intervals: list[LoopInterval],
    *,
    max_delta_seconds: int,
) -> dict[int, LoopMatch]:
    """Сопоставить интервалы с транзакциями по UUID и времени."""
    tx_list = list(transactions)
    result: dict[int, list[LoopInterval]] = {index: [] for index in range(len(tx_list))}
    by_uuid = defaultdict(list)
    unassigned = {name: [] for name in LOOP_NAMES}
    for index, interval in enumerate(intervals):
        if interval.vehicleuuid:
            by_uuid[interval.vehicleuuid.lower()].append(interval)
        elif interval.loop_name in unassigned:
            unassigned[interval.loop_name].append((interval.off_ts or interval.on_ts, index, interval))

    # Явная связь с другим UUID никогда не заменяется близостью во времени.
    for tx_index, transaction in enumerate(tx_list):
        key = transaction.vehicleuuid.lower()
        candidates = by_uuid.get(key, [])
        for interval in candidates[:]:
            if abs((interval.on_ts - transaction.timestamp).total_seconds()) <= max_delta_seconds:
                result[tx_index].append(interval)
                candidates.remove(interval)

    # Для анонимной сработки требуем однозначный выбор с обеих сторон.
    # Иначе результат зависит от порядка транзакций в исходном журнале.
    window = timedelta(seconds=max_delta_seconds)
    for name, indexed in unassigned.items():
        indexed.sort()
        times = [entry[0] for entry in indexed]
        if not times:
            continue
        nearest_tx: dict[int, tuple[float, int | None]] = {}
        nearest_loop: dict[int, tuple[float, int | None]] = {}
        for tx_index, transaction in enumerate(tx_list):
            if any(item.loop_name == name for item in result[tx_index]):
                continue
            timestamp = transaction.timestamp
            left = bisect_left(times, timestamp - window)
            right = bisect_right(times, timestamp + window)
            for _, index, interval in indexed[left:right]:
                score = _fallback_score(name, interval, timestamp)
                if score <= max_delta_seconds:
                    _record_nearest(nearest_tx, index, tx_index, score)
                    _record_nearest(nearest_loop, tx_index, index, score)
        for tx_index, (_, index) in nearest_loop.items():
            if index is None or nearest_tx[index][1] != tx_index:
                continue
            result[tx_index].append(
                replace(
                    intervals[index], vehicleuuid=tx_list[tx_index].vehicleuuid, confidence="time_inferred"
                )
            )

    return {
        index: LoopMatch(tuple(sorted(items, key=lambda item: (item.on_ts, item.loop_name))))
        for index, items in result.items()
    }
