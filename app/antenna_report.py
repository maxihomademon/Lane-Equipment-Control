"""Парсинг журналов Driveway и построение отчётов полос."""

from __future__ import annotations

import json
import re
import shlex
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from .codebooks import (
    LANE_MODE_NAMES,
    MOP_OBSERV_CODE_NAMES,
    MOP_TYPE_NAMES,
    PASSAGE_OBSERV_CODE_NAMES,
)
from .csv_export import CsvReport
from .errors import SSHExecutionError
from .loop_analysis import LoopMatch, correlate_loops, parse_loop_intervals
from .statistics_metrics import add_percentages, validate_aggregate

_TS_RE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
_ANTENNA_RE = re.compile(
    r"Start validation for OBU with LID:\s*(?P<lid>\S+)\s+and PAN:\s*(?P<pan>\S+)",
    re.IGNORECASE,
)
_PLATE_SUCCESS_RE = re.compile(
    r"vehicle plate \((?P<plate>[^)]*)\) was stored for vehicle\s+(?P<vehicleuuid>[0-9A-Fa-f-]+)\s*:\s*SUCCESS",
    re.IGNORECASE,
)
_GRNZ_INSERT_RE = re.compile(
    r"write_vehicle_plate_request\s*\|.*?grnz_query_str=.*?VALUES\s*\(\s*[\"'](?P<vehicleuuid>[0-9A-Fa-f-]+)[\"']\s*,\s*[\"'][^\"']*[\"']\s*,\s*[\"'](?P<plate>[^\"']*)[\"']",
    re.IGNORECASE,
)
_PRE_CLASS_RE = re.compile(
    r"a vehicle \((?:uuid:\s*)?(?P<vehicleuuid>[0-9A-Fa-f-]+)\) was pre classified.*?classification data:\s*class:\s*(?P<class>\d+)",
    re.IGNORECASE,
)
_POST_CLASS_RE = re.compile(
    r"a vehicle \((?:uuid:\s*)?(?P<vehicleuuid>[0-9A-Fa-f-]+)\) was post classified.*?classification data:\s*class:\s*(?P<class>\d+)",
    re.IGNORECASE,
)

_CYR_TO_LAT = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
    }
)

ANTENNA_FILTER_VALUES = {"all", "both", "entry_only", "exit_only", "neither"}
PLATE_FILTER_VALUES = {"all", "with_plate", "without_plate"}
CLASSIFIER_FILTER_VALUES = {"all", "ok", "pre_missing", "post_missing", "both_missing", "mismatch"}


@dataclass(frozen=True)
class LogEvent:
    """Базовое событие журнала с временем и исходной строкой."""

    timestamp: datetime
    line: str


@dataclass(frozen=True)
class AntennaEvent(LogEvent):
    """Событие чтения средства оплаты одной антенной."""

    source: str
    lid: str
    pan: str


@dataclass(frozen=True)
class PlateEvent(LogEvent):
    """Событие распознавания или сохранения ГРНЗ."""

    vehicleuuid: str
    plate: str
    source: str


@dataclass(frozen=True)
class ClassificationEvent(LogEvent):
    """Событие предварительной или итоговой классификации ТС."""

    vehicleuuid: str
    phase: str
    vehicle_class: str


@dataclass(frozen=True)
class Transaction(LogEvent):
    """Структурированная транзакция, извлечённая из строки Driveway."""

    vehicleuuid: str
    mop_number: str
    recognized_plate: str
    transaction_count: str
    lane_mode: str
    mop_type: str
    mop_observ_code: str
    pasage_observ_code: str
    vehicle_class: str
    device_add_vehicle: str
    device_set_class: str
    device_delete_vehicle: str

    @property
    def lane_mode_name(self) -> str:
        return LANE_MODE_NAMES.get(self.lane_mode, f"Неизвестный режим ({self.lane_mode or 'не указан'})")

    @property
    def mop_type_name(self) -> str:
        return MOP_TYPE_NAMES.get(self.mop_type, f"Неизвестный тип оплаты ({self.mop_type or 'не указан'})")

    @property
    def pasage_observ_code_name(self) -> str:
        return PASSAGE_OBSERV_CODE_NAMES.get(
            self.pasage_observ_code,
            f"Неизвестный код ({self.pasage_observ_code or 'не указан'})",
        )

    @property
    def mop_observ_code_name(self) -> str:
        return MOP_OBSERV_CODE_NAMES.get(
            self.mop_observ_code,
            f"Неизвестный код ({self.mop_observ_code or 'не указан'})",
        )


@dataclass(frozen=True)
class MatchResult:
    """Транзакция с сопоставленными антеннами, ГРНЗ, классами и MariaDB."""

    transaction: Transaction
    entry_event: AntennaEvent | None
    exit_event: AntennaEvent | None
    plate_event: PlateEvent | None
    plate_status: str
    pre_event: ClassificationEvent | None
    post_event: ClassificationEvent | None
    classifier_status: str
    mariadb_record: dict[str, Any] | None = None
    mariadb_mismatches: tuple[str, ...] = ()
    mariadb_enriched_fields: tuple[str, ...] = ()
    mariadb_status: str = "disabled"
    loop_match: LoopMatch = field(default_factory=LoopMatch)

    def transaction_value(self, field: str) -> str:
        """Сначала использовать значение лога, MariaDB — только как дополнение."""
        log_value = getattr(self.transaction, field, "")
        if log_value is not None and str(log_value).strip():
            return str(log_value).strip()
        if self.mariadb_record:
            db_value = self.mariadb_record.get(field)
            if db_value is not None:
                return str(db_value).strip()
        return ""

    @property
    def antenna_code(self) -> str:
        if self.entry_event and self.exit_event:
            return "both"
        if self.entry_event:
            return "entry_only"
        if self.exit_event:
            return "exit_only"
        return "neither"

    @property
    def antenna_status(self) -> str:
        return {
            "both": "Обе антенны",
            "entry_only": "Только въезд",
            "exit_only": "Только выезд",
            "neither": "Не считан",
        }[self.antenna_code]

    @property
    def effective_plate(self) -> str:
        return (
            self.transaction.recognized_plate.strip()
            or (self.plate_event.plate.strip() if self.plate_event else "")
            or self.transaction_value("recognized_plate")
        )

    @property
    def effective_plate_status(self) -> str:
        if self.mariadb_record:
            db_plate = normalize_plate(str(self.mariadb_record.get("recognized_plate") or ""))
            log_plate = normalize_plate(
                self.transaction.recognized_plate or (self.plate_event.plate if self.plate_event else "")
            )
            if log_plate and db_plate and log_plate != db_plate:
                return "Расхождение ГРНЗ лога и MariaDB"
            if not log_plate and db_plate:
                return "ГРНЗ найден в MariaDB"
        return self.plate_status

    @property
    def has_plate(self) -> bool:
        return bool(normalize_plate(self.effective_plate))

    @property
    def plate_success(self) -> bool:
        return self.effective_plate_status in {
            "Совпадает",
            "Распознано и записано в grnz",
            "ГРНЗ успешно сохранён",
            "ГРНЗ найден в MariaDB",
        }

    @property
    def classifier_code(self) -> str:
        return {
            "Классы совпадают": "ok",
            "Нет pre-классификации": "pre_missing",
            "Нет post-классификации": "post_missing",
            "Нет pre и post-классификации": "both_missing",
            "Расхождение классов": "mismatch",
        }.get(self.classifier_status, "all")

    @property
    def entry_delta_seconds(self) -> int | None:
        return (
            _delta_seconds(self.transaction.timestamp, self.entry_event.timestamp)
            if self.entry_event
            else None
        )

    @property
    def exit_delta_seconds(self) -> int | None:
        return (
            _delta_seconds(self.transaction.timestamp, self.exit_event.timestamp) if self.exit_event else None
        )

    @property
    def plate_delta_seconds(self) -> int | None:
        return (
            _delta_seconds(self.transaction.timestamp, self.plate_event.timestamp)
            if self.plate_event
            else None
        )

    @property
    def pre_delta_seconds(self) -> int | None:
        return (
            _delta_seconds(self.transaction.timestamp, self.pre_event.timestamp) if self.pre_event else None
        )

    @property
    def post_delta_seconds(self) -> int | None:
        return (
            _delta_seconds(self.transaction.timestamp, self.post_event.timestamp) if self.post_event else None
        )

    @property
    def loop_code(self) -> str:
        """Вернуть итоговое состояние цепочки физических петель."""
        return self.loop_match.code

    def loop_count(self, loop_name: str) -> int:
        """Вернуть число сопоставленных сработок одной петли."""
        return self.loop_match.count(loop_name)

    def loop_duration_ms(self, loop_name: str) -> int | None:
        """Вернуть длительность основной сработки одной петли."""
        return self.loop_match.main_duration_ms(loop_name)

    @property
    def issue_names(self) -> tuple[str, ...]:
        issues: list[str] = []
        if self.antenna_code != "both":
            issues.append("антенны")
        if not self.has_plate:
            issues.append("ГРНЗ")
        if self.classifier_code != "ok":
            issues.append("классификация")
        if self.mariadb_status in {"mismatch", "not_found", "error"}:
            issues.append("MariaDB")
        if self.loop_code != "complete":
            issues.append("петли")
        return tuple(issues)

    @property
    def severity(self) -> str:
        count = len(self.issue_names)
        return "success" if count == 0 else ("warning" if count == 1 else "danger")


@dataclass(frozen=True)
class AntennaReport:
    """Результат чтения и разбора журналов за выбранный период."""

    selected_date: date
    rows: list[MatchResult]
    raw_text: str
    source_stderr: str
    truncated: bool = False
    mariadb_status: dict[str, Any] | None = None

    @property
    def summary(self) -> dict[str, int]:
        return summarize_rows(self.rows)


def _parse_timestamp(line: str) -> datetime | None:
    match = _TS_RE.match(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S,%f")
    except ValueError:
        return None


def _extract_quoted(line: str, field: str) -> str:
    match = re.search(rf"(?:^|[,\s]){re.escape(field)}='([^']*)'", line)
    return match.group(1) if match else ""


def _extract_unquoted(line: str, field: str) -> str:
    quoted_match = re.search(rf"(?:^|[,\s]){re.escape(field)}='([^']*)'", line)
    if quoted_match:
        return quoted_match.group(1)
    match = re.search(rf"(?:^|[,\s]){re.escape(field)}=([^,\s]+)", line)
    return match.group(1).strip("'") if match else ""


def normalize_plate(value: str) -> str:
    """Нормализовать ГРНЗ для устойчивого сравнения."""
    value = value.upper().translate(_CYR_TO_LAT)
    return re.sub(r"[^A-Z0-9]", "", value)


def _delta_seconds(left: datetime, right: datetime) -> int:
    return int(abs((left - right).total_seconds()))


def _find_source(line: str, sources: Iterable[str]) -> str | None:
    lowered = line.lower()
    for source in sources:
        token = str(source).strip()
        if token and token.lower() in lowered:
            return token
    return None


def _group_events(events, attribute: str) -> dict[str, list[Any]]:
    """Индексировать события конкретного прибора по PAN или UUID."""
    grouped = defaultdict(list)
    for event in events:
        key = getattr(event, attribute)
        grouped[key.lower() if attribute == "vehicleuuid" else key].append(event)
    return grouped


def _nearest_event(events, transaction: Transaction, max_delta: int):
    """Взять один раз ближайшее событие, отдавая приоритет предыдущему."""
    best = None
    for index, event in enumerate(events):
        delta = (event.timestamp - transaction.timestamp).total_seconds()
        if abs(delta) > max_delta:
            continue
        key = (delta > 0, abs(delta), index)
        if best is None or key < best:
            best = key
    return events.pop(best[2]) if best is not None else None


def parse_log_window(
    text: str,
    start: datetime,
    end: datetime,
    transaction_marker: str,
    entry_sources: list[str],
    exit_sources: list[str],
    time_delta_minutes: int,
    loop_short_pulse_ms: int = 300,
    loop_chatter_gap_ms: int = 300,
    loop_enabled: bool = True,
) -> list[MatchResult]:
    """Разобрать транзакции периода и сохранить соседние события для сопоставления."""
    transactions: list[Transaction] = []
    entry_events: list[AntennaEvent] = []
    exit_events: list[AntennaEvent] = []
    plate_events: list[PlateEvent] = []
    pre_events: list[ClassificationEvent] = []
    post_events: list[ClassificationEvent] = []

    seen_lines: set[str] = set()
    for line in text.splitlines():
        if line in seen_lines:
            continue
        seen_lines.add(line)
        timestamp = _parse_timestamp(line)
        if timestamp is None:
            continue

        if transaction_marker in line:
            vehicleuuid = _extract_quoted(line, "vehicleuuid")
            if vehicleuuid and start <= timestamp < end:
                transactions.append(
                    Transaction(
                        timestamp=timestamp,
                        line=line,
                        vehicleuuid=vehicleuuid,
                        mop_number=_extract_quoted(line, "mop_number"),
                        recognized_plate=_extract_quoted(line, "recognized_plate"),
                        transaction_count=_extract_unquoted(line, "transaction_count"),
                        lane_mode=_extract_unquoted(line, "lane_mode"),
                        mop_type=_extract_unquoted(line, "mop_type"),
                        mop_observ_code=_extract_unquoted(line, "mop_observ_code"),
                        pasage_observ_code=(
                            _extract_unquoted(line, "pasage_observ_code")
                            or _extract_unquoted(line, "passage_observ_code")
                        ),
                        vehicle_class=_extract_unquoted(line, "vehicle_class"),
                        device_add_vehicle=_extract_quoted(line, "device_add_vehicle"),
                        device_set_class=_extract_quoted(line, "device_set_class"),
                        device_delete_vehicle=_extract_quoted(line, "device_delete_vehicle"),
                    )
                )
            continue

        antenna_match = _ANTENNA_RE.search(line)
        if antenna_match:
            source = _find_source(line, entry_sources)
            target = entry_events
            if source is None:
                source = _find_source(line, exit_sources)
                target = exit_events
            if source is not None:
                target.append(
                    AntennaEvent(
                        timestamp=timestamp,
                        line=line,
                        source=source,
                        lid=antenna_match.group("lid"),
                        pan=antenna_match.group("pan"),
                    )
                )
            continue

        plate_match = _PLATE_SUCCESS_RE.search(line)
        if plate_match:
            plate_events.append(
                PlateEvent(
                    timestamp=timestamp,
                    line=line,
                    vehicleuuid=plate_match.group("vehicleuuid"),
                    plate=plate_match.group("plate").strip(),
                    source="vehicle plate SUCCESS",
                )
            )
            continue

        grnz_match = _GRNZ_INSERT_RE.search(line)
        if grnz_match:
            plate_events.append(
                PlateEvent(
                    timestamp=timestamp,
                    line=line,
                    vehicleuuid=grnz_match.group("vehicleuuid"),
                    plate=grnz_match.group("plate").strip(),
                    source="INSERT INTO grnz",
                )
            )
            continue

        pre_match = _PRE_CLASS_RE.search(line)
        if pre_match:
            pre_events.append(
                ClassificationEvent(
                    timestamp=timestamp,
                    line=line,
                    vehicleuuid=pre_match.group("vehicleuuid"),
                    phase="pre",
                    vehicle_class=pre_match.group("class"),
                )
            )
            continue

        post_match = _POST_CLASS_RE.search(line)
        if post_match:
            post_events.append(
                ClassificationEvent(
                    timestamp=timestamp,
                    line=line,
                    vehicleuuid=post_match.group("vehicleuuid"),
                    phase="post",
                    vehicle_class=post_match.group("class"),
                )
            )

    transactions.sort(key=lambda item: item.timestamp)
    for events in (entry_events, exit_events, plate_events, pre_events, post_events):
        events.sort(key=lambda item: item.timestamp)

    max_delta = max(1, min(int(time_delta_minutes), 1440)) * 60
    loop_intervals = (
        parse_loop_intervals(
            text,
            end=end,
            short_pulse_ms=loop_short_pulse_ms,
            chatter_gap_ms=loop_chatter_gap_ms,
        )
        if loop_enabled
        else []
    )
    loop_matches = correlate_loops(transactions, loop_intervals, max_delta_seconds=max_delta)
    entry_by_pan = _group_events(entry_events, "pan")
    exit_by_pan = _group_events(exit_events, "pan")
    plate_by_uuid = _group_events(plate_events, "vehicleuuid")
    pre_by_uuid = _group_events(pre_events, "vehicleuuid")
    post_by_uuid = _group_events(post_events, "vehicleuuid")

    rows: list[MatchResult] = []
    for transaction_index, transaction in enumerate(transactions):
        pan = transaction.mop_number
        entry_event = _nearest_event(entry_by_pan.get(pan, []), transaction, max_delta) if pan else None
        exit_event = _nearest_event(exit_by_pan.get(pan, []), transaction, max_delta) if pan else None

        uuid_lower = transaction.vehicleuuid.lower()
        plate_event = _nearest_event(plate_by_uuid.get(uuid_lower, []), transaction, max_delta)
        pre_event = _nearest_event(pre_by_uuid.get(uuid_lower, []), transaction, max_delta)
        post_event = _nearest_event(post_by_uuid.get(uuid_lower, []), transaction, max_delta)

        expected = normalize_plate(transaction.recognized_plate)
        actual = normalize_plate(plate_event.plate) if plate_event else ""
        if plate_event and not expected and actual:
            plate_status = (
                "Распознано и записано в grnz"
                if plate_event.source == "INSERT INTO grnz"
                else "ГРНЗ успешно сохранён"
            )
        elif expected and plate_event is None:
            plate_status = "Нет подтверждающей записи ГРНЗ"
        elif expected and actual and expected == actual:
            plate_status = "Совпадает"
        elif expected and actual and expected != actual:
            plate_status = "Не совпадает"
        elif not expected and not actual:
            plate_status = "ГРНЗ отсутствует"
        else:
            plate_status = "Нет результата"

        if pre_event is None and post_event is None:
            classifier_status = "Нет pre и post-классификации"
        elif pre_event is None:
            classifier_status = "Нет pre-классификации"
        elif post_event is None:
            classifier_status = "Нет post-классификации"
        elif pre_event.vehicle_class != post_event.vehicle_class:
            classifier_status = "Расхождение классов"
        else:
            classifier_status = "Классы совпадают"

        rows.append(
            MatchResult(
                transaction=transaction,
                entry_event=entry_event,
                exit_event=exit_event,
                plate_event=plate_event,
                plate_status=plate_status,
                pre_event=pre_event,
                post_event=post_event,
                classifier_status=classifier_status,
                loop_match=loop_matches.get(transaction_index, LoopMatch()),
            )
        )
    return rows


def parse_log(
    text: str,
    selected_date: date,
    transaction_marker: str,
    entry_sources: list[str],
    exit_sources: list[str],
    time_delta_minutes: int,
) -> AntennaReport:
    """Разобрать журнал за календарные сутки."""
    start = datetime.combine(selected_date, time.min)
    end = start + timedelta(days=1)
    rows = parse_log_window(
        text=text,
        start=start,
        end=end,
        transaction_marker=transaction_marker,
        entry_sources=entry_sources,
        exit_sources=exit_sources,
        time_delta_minutes=time_delta_minutes,
    )
    return AntennaReport(selected_date=selected_date, rows=rows, raw_text=text, source_stderr="")


def summarize_rows(rows: Iterable[MatchResult]) -> dict[str, Any]:
    """Подсчитать взаимоисключающие категории и доли от общего числа."""
    values = list(rows)
    total = len(values)
    result = {
        "total": total,
        "both": sum(row.antenna_code == "both" for row in values),
        "entry_only": sum(row.antenna_code == "entry_only" for row in values),
        "exit_only": sum(row.antenna_code == "exit_only" for row in values),
        "neither": sum(row.antenna_code == "neither" for row in values),
        "plate_success": sum(bool(row.plate_success) for row in values),
        "with_plate": sum(bool(row.has_plate) for row in values),
        "classifier_ok": sum(row.classifier_code == "ok" for row in values),
        "classifier_pre_missing": sum(row.classifier_code == "pre_missing" for row in values),
        "classifier_post_missing": sum(row.classifier_code == "post_missing" for row in values),
        "classifier_both_missing": sum(row.classifier_code == "both_missing" for row in values),
        "classifier_mismatch": sum(row.classifier_code == "mismatch" for row in values),
        "loop_complete": sum(row.loop_code == "complete" for row in values),
        "loop_partial": sum(row.loop_code == "partial" for row in values),
        "loop_none": sum(row.loop_code == "none" for row in values),
        "loop_anomaly": sum(row.loop_code == "anomaly" for row in values),
        "loop_entry_detected": sum(row.loop_count("entry") > 0 for row in values),
        "loop_payment_detected": sum(row.loop_count("payment") > 0 for row in values),
        "loop_exit_detected": sum(row.loop_count("exit") > 0 for row in values),
        "loop_entry_repeats": sum(max(0, row.loop_count("entry") - 1) for row in values),
        "loop_payment_repeats": sum(max(0, row.loop_count("payment") - 1) for row in values),
        "loop_exit_repeats": sum(max(0, row.loop_count("exit") - 1) for row in values),
    }
    result["classifier_unknown"] = max(
        0,
        total
        - sum(
            result[key]
            for key in (
                "classifier_ok",
                "classifier_pre_missing",
                "classifier_post_missing",
                "classifier_both_missing",
                "classifier_mismatch",
            )
        ),
    )
    result["entry_read"] = result["both"] + result["entry_only"]
    result["exit_read"] = result["both"] + result["exit_only"]
    result["loop_entry_missing"] = total - result["loop_entry_detected"]
    result["loop_payment_missing"] = total - result["loop_payment_detected"]
    result["loop_exit_missing"] = total - result["loop_exit_detected"]
    result["without_plate"] = total - result["with_plate"]
    result["plate_problem"] = total - result["plate_success"]
    result["classifier_problem"] = total - result["classifier_ok"]
    enriched = add_percentages(result)
    validate_aggregate(enriched)
    return enriched


def filter_report_rows(
    rows: Iterable[MatchResult],
    antenna_filter: str = "all",
    plate_filter: str = "all",
    observ_filter: str = "all",
) -> list[MatchResult]:
    """Отфильтровать транзакции отчёта по антеннам, ГРНЗ и коду проезда."""
    antenna_filter = antenna_filter if antenna_filter in ANTENNA_FILTER_VALUES else "all"
    plate_filter = plate_filter if plate_filter in PLATE_FILTER_VALUES else "all"
    valid_observ = observ_filter == "all" or observ_filter in PASSAGE_OBSERV_CODE_NAMES
    observ_filter = observ_filter if valid_observ else "all"

    filtered: list[MatchResult] = []
    for row in rows:
        antenna_matches = antenna_filter == "all" or row.antenna_code == antenna_filter
        plate_matches = (
            plate_filter == "all"
            or (plate_filter == "with_plate" and row.has_plate)
            or (plate_filter == "without_plate" and not row.has_plate)
        )
        observ_matches = (
            observ_filter == "all" or row.transaction_value("pasage_observ_code") == observ_filter
        )
        if antenna_matches and plate_matches and observ_matches:
            filtered.append(row)
    return filtered


def filter_classifier_rows(
    rows: Iterable[MatchResult],
    classifier_filter: str = "all",
    observ_filter: str = "all",
) -> list[MatchResult]:
    """Отфильтровать транзакции отчёта по состоянию классификации."""
    classifier_filter = classifier_filter if classifier_filter in CLASSIFIER_FILTER_VALUES else "all"
    valid_observ = observ_filter == "all" or observ_filter in PASSAGE_OBSERV_CODE_NAMES
    observ_filter = observ_filter if valid_observ else "all"
    return [
        row
        for row in rows
        if (classifier_filter == "all" or row.classifier_code == classifier_filter)
        and (observ_filter == "all" or row.transaction_value("pasage_observ_code") == observ_filter)
    ]


def _date_regex(start_date: date, end_date: date) -> str:
    days: list[str] = []
    current = start_date
    while current <= end_date:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return "^(" + "|".join(days) + ") "


def _remote_log_reader(report_cfg: dict[str, Any], filters: str) -> str:
    """Читать только обычные файлы и передать SSH-клиенту сбой любой стадии.

    Аргументы передаются отдельно от Bash-кода. Нулевой разделитель имён
    сохраняет пробелы, кавычки и переводы строк. Файлы ротации из явного
    списка могут отсутствовать, но хотя бы один журнал должен существовать.
    """
    log_cfg = report_cfg.get("log", {})
    if not isinstance(log_cfg, dict):
        raise SSHExecutionError("В antenna_report.log должна быть YAML-секция.")

    directory = str(log_cfg.get("directory", ""))
    pattern = str(log_cfg.get("filename_pattern", ""))
    if directory or pattern:
        if not directory.startswith("/") or "\x00" in directory:
            raise SSHExecutionError("Для журналов требуется абсолютный путь к каталогу.")
        if not pattern or "/" in pattern or "\x00" in pattern:
            raise SSHExecutionError("filename_pattern должен содержать только шаблон имени файла.")
        arguments = [directory, pattern]
        source = '"${prefix[@]}" find "$1" -maxdepth 1 -type f -name "$2" -print0 | sort -z'
    else:
        paths = log_cfg.get("paths")
        if not isinstance(paths, list) or not paths:
            paths = [log_cfg["path"]] if log_cfg.get("path") else []
        if not paths or any(
            not isinstance(path, str) or not path.startswith("/") or "\x00" in path for path in paths
        ):
            raise SSHExecutionError("Для журналов требуется список абсолютных путей или каталог с шаблоном.")
        arguments = list(dict.fromkeys(paths))
        source = r"""
            for path in "$@"; do
                if "${prefix[@]}" test -f "$path"; then
                    printf '%s\0' "$path" || exit 2
                elif [[ $? != 1 ]]; then
                    exit 2
                fi
            done
        """

    prefix = "sudo -n" if log_cfg.get("use_sudo", False) else ""
    script = (
        f"export LC_ALL=C\nprefix=({prefix})\n"
        + r"""
        read_logs() {
            local path found=0
            while IFS= read -r -d '' path; do
                found=1
                case "$path" in
                    *.gz) "${prefix[@]}" gzip -cd -- "$path" || return 2 ;;
                    *)    "${prefix[@]}" cat -- "$path" || return 2 ;;
                esac
                # В журнале перед ротацией может отсутствовать последняя LF.
                printf '\n' || return 2
            done
            if (( ! found )); then
                echo 'LOG_FILES_MISSING: no matching log files' >&2
                return 2
            fi
        }
        match_lines() {
            # Только код 1 (нет совпадений) допустим наряду с 0.
            grep "$@" || [[ $? == 1 ]]
        }
    """
    )
    script += f"\n{{ {source.strip()}; }} | read_logs | {filters}"
    return shlex.join(["bash", "-o", "pipefail", "-c", script, "lane-log-reader", *arguments])


def build_remote_log_date_range_command(report_cfg: dict[str, Any]) -> str:
    """Определить границы архива в один проход без сортировки всех меток."""
    filters = r"""
        match_lines -aE -- '^[0-9]{4}-[0-9]{2}-[0-9]{2} ' |
        awk '{
            day = substr($0, 1, 10)
            if (NR == 1 || day < first) first = day
            if (NR == 1 || day > last) last = day
        }
        END {
            if (NR > 0) print first
            if (last != first) print last
        }'
    """
    return _remote_log_reader(report_cfg, filters)


def parse_remote_log_date_range(output: str) -> tuple[date, date]:
    """Определить минимальную и максимальную дату по строкам журналов."""
    dates: list[date] = []
    for raw_line in output.splitlines():
        value = raw_line.strip()
        if not value:
            continue
        try:
            dates.append(date.fromisoformat(value))
        except ValueError:
            continue
    if not dates:
        raise SSHExecutionError("Не удалось определить диапазон архивных логов по временным меткам.")
    return min(dates), max(dates)


_LOG_WINDOW_MARKERS = (
    "Start validation for OBU with LID:",
    "vehicle plate (",
    "write_vehicle_plate_request",
    "was pre classified",
    "was post classified",
    "ERROR",
    "WARN",
    "LOOP TOGGLED",
    "a vehicle was added in PRE zone:",
    "mugshot request was sent for vehicle",
    "head vehicle:",
    "lane state:",
    "EXIT_LOOP_OFF was prescribed to vehicle",
    "push vehicle in history",
    "exit loop on duration:",
    "GetStatus.lane_direction",
)


def build_remote_log_window_command(
    report_cfg: dict[str, Any],
    start: datetime,
    end: datetime,
) -> str:
    """Выбрать события с запасом на границах суток и проверить объём вывода."""
    max_bytes = max(1, min(int(report_cfg.get("max_output_bytes", 64 * 1024 * 1024)), 512 * 1024 * 1024))
    date_pattern = _date_regex(start.date() - timedelta(days=1), end.date() + timedelta(days=1))
    marker = str(
        report_cfg.get(
            "transaction_marker",
            "write_transaction | write_transaction_query sql=INSERT INTO transactions SET",
        )
    )
    if not marker.strip() or any(char in marker for char in "\x00\r\n"):
        raise SSHExecutionError("transaction_marker должен быть одной непустой строкой.")
    # grep -F принимает набор буквальных строк с разделителем LF. Пробелы
    # вокруг уровня бывают разными, окончательную проверку делает парсер.
    markers = "\n".join((marker, *_LOG_WINDOW_MARKERS))
    filters = (
        f"match_lines -aE -- {shlex.quote(date_pattern)} | "
        f"match_lines -aiF -- {shlex.quote(markers)} | "
        f"awk -v limit={max_bytes} "
        + r"""'{
            bytes += length($0) + 1
            if (bytes >= limit) {
                print "LOG_OUTPUT_LIMIT: max_output_bytes reached" > "/dev/stderr"
                exit 3
            }
            print
        }'"""
    )
    return _remote_log_reader(report_cfg, filters)


def build_remote_log_command(report_cfg: dict[str, Any], selected_date: date) -> str:
    """Сформировать SSH-команду чтения календарных суток."""
    start = datetime.combine(selected_date, time.min)
    return build_remote_log_window_command(report_cfg, start, start + timedelta(days=1))


def render_text_report(lane: dict[str, Any], report: AntennaReport) -> str:
    """Сформировать текстовую выгрузку статистики антенн."""
    summary = report.summary
    lines = [
        f"Отчёт по антеннам: {lane.get('name', lane.get('id', ''))}",
        f"Дата: {report.selected_date:%d.%m.%Y}",
        "",
        f"Всего транзакций: {summary['total_metric']}",
        f"Обе антенны: {summary['both_metric']}",
        f"Только въездная антенна: {summary['entry_only_metric']}",
        f"Только выездная антенна: {summary['exit_only_metric']}",
        f"Ни одна антенна: {summary['neither_metric']}",
        f"С ГРНЗ: {summary['with_plate_metric']}",
        f"Без ГРНЗ: {summary['without_plate_metric']}",
        "",
    ]
    for number, row in enumerate(report.rows, start=1):
        tx = row.transaction
        lines.extend(
            [
                "=" * 100,
                f"#{number} {tx.timestamp:%d.%m.%Y %H:%M:%S,%f}"[:-3],
                f"vehicleuuid={tx.vehicleuuid}",
                f"transaction_count={tx.transaction_count}",
                f"mop_number={tx.mop_number}",
                f"recognized_plate={tx.recognized_plate}",
                f"effective_plate={row.effective_plate}",
                f"lane_mode={tx.lane_mode} ({tx.lane_mode_name})",
                f"mop_type={tx.mop_type} ({tx.mop_type_name})",
                f"mop_observ_code={tx.mop_observ_code} ({tx.mop_observ_code_name})",
                f"pasage_observ_code={tx.pasage_observ_code} ({tx.pasage_observ_code_name})",
                f"vehicle_class={tx.vehicle_class}",
                f"device_add_vehicle={tx.device_add_vehicle}",
                f"device_set_class={tx.device_set_class}",
                f"device_delete_vehicle={tx.device_delete_vehicle}",
                f"Антенны: {row.antenna_status}",
                f"ГРНЗ: {row.effective_plate_status}",
                f"Классификаторы: {row.classifier_status}",
                f"Петли: {row.loop_code} (ENTRY={row.loop_count('entry')}, PAYMENT={row.loop_count('payment')}, EXIT={row.loop_count('exit')})",
                f"MariaDB status: {row.mariadb_status}",
                f"MariaDB mismatches: {', '.join(row.mariadb_mismatches)}",
                f"MariaDB enriched fields: {', '.join(row.mariadb_enriched_fields)}",
                "",
                "TRANSACTION:",
                tx.line,
                "",
                "ENTRY ANTENNA:",
                row.entry_event.line if row.entry_event else "НЕ НАЙДЕНО",
                "",
                "EXIT ANTENNA:",
                row.exit_event.line if row.exit_event else "НЕ НАЙДЕНО",
                "",
                "PLATE:",
                row.plate_event.line if row.plate_event else "НЕ НАЙДЕНО",
                "",
                "PRE CLASSIFICATION:",
                row.pre_event.line if row.pre_event else "НЕ НАЙДЕНО",
                "",
                "POST CLASSIFICATION:",
                row.post_event.line if row.post_event else "НЕ НАЙДЕНО",
                "",
                "PHYSICAL LOOPS:",
                row.loop_match.excerpt or "НЕ НАЙДЕНО",
                "",
                "MARIADB TRANSACTIONS:",
                json.dumps(row.mariadb_record or {}, ensure_ascii=False, indent=2, default=str),
                "",
            ]
        )
    return "\n".join(lines)


def render_csv_report(report: AntennaReport) -> str:
    """Сформировать CSV-выгрузку статистики антенн."""
    writer = CsvReport()
    writer.writerow(
        [
            "timestamp",
            "transaction_count",
            "vehicleuuid",
            "mop_number",
            "recognized_plate",
            "effective_plate",
            "lane_mode",
            "lane_mode_description",
            "mop_type",
            "mop_type_description",
            "mop_observ_code",
            "mop_observ_description",
            "pasage_observ_code",
            "pasage_observ_description",
            "vehicle_class",
            "device_add_vehicle",
            "device_set_class",
            "device_delete_vehicle",
            "antenna_status",
            "entry_time",
            "entry_lid",
            "entry_delta_sec",
            "exit_time",
            "exit_lid",
            "exit_delta_sec",
            "stored_plate",
            "plate_source",
            "plate_time",
            "plate_delta_sec",
            "plate_status",
            "pre_class",
            "pre_time",
            "post_class",
            "post_time",
            "classifier_status",
            "loop_code",
            "loop_entry_count",
            "loop_payment_count",
            "loop_exit_count",
            "loop_entry_duration_ms",
            "loop_payment_duration_ms",
            "loop_exit_duration_ms",
            "loop_anomaly_count",
            "loop_excerpt",
            "mariadb_status",
            "mariadb_mismatches",
            "mariadb_enriched_fields",
            "mariadb_id",
            "mariadb_UUID",
            "mariadb_dt",
            "mariadb_insertl1_dt",
            "mariadb_payload",
        ]
    )
    for row in report.rows:
        tx = row.transaction
        writer.writerow(
            [
                tx.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3],
                tx.transaction_count,
                tx.vehicleuuid,
                row.transaction_value("mop_number"),
                tx.recognized_plate,
                row.effective_plate,
                row.transaction_value("lane_mode"),
                LANE_MODE_NAMES.get(row.transaction_value("lane_mode"), "Неизвестный режим"),
                row.transaction_value("mop_type"),
                MOP_TYPE_NAMES.get(row.transaction_value("mop_type"), "Неизвестный тип оплаты"),
                row.transaction_value("mop_observ_code"),
                MOP_OBSERV_CODE_NAMES.get(row.transaction_value("mop_observ_code"), "Неизвестный код"),
                row.transaction_value("pasage_observ_code"),
                PASSAGE_OBSERV_CODE_NAMES.get(row.transaction_value("pasage_observ_code"), "Неизвестный код"),
                row.transaction_value("vehicle_class"),
                row.transaction_value("device_add_vehicle"),
                row.transaction_value("device_set_class"),
                row.transaction_value("device_delete_vehicle"),
                row.antenna_status,
                row.entry_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.entry_event else "",
                row.entry_event.lid if row.entry_event else "",
                row.entry_delta_seconds if row.entry_event else "",
                row.exit_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.exit_event else "",
                row.exit_event.lid if row.exit_event else "",
                row.exit_delta_seconds if row.exit_event else "",
                row.plate_event.plate if row.plate_event else "",
                row.plate_event.source if row.plate_event else "",
                row.plate_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.plate_event else "",
                row.plate_delta_seconds if row.plate_event else "",
                row.effective_plate_status,
                row.pre_event.vehicle_class if row.pre_event else "",
                row.pre_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.pre_event else "",
                row.post_event.vehicle_class if row.post_event else "",
                row.post_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.post_event else "",
                row.classifier_status,
                row.loop_code,
                row.loop_count("entry"),
                row.loop_count("payment"),
                row.loop_count("exit"),
                row.loop_duration_ms("entry"),
                row.loop_duration_ms("payment"),
                row.loop_duration_ms("exit"),
                row.loop_match.anomaly_count,
                row.loop_match.excerpt,
                row.mariadb_status,
                ",".join(row.mariadb_mismatches),
                ",".join(row.mariadb_enriched_fields),
                (row.mariadb_record or {}).get("id", ""),
                (row.mariadb_record or {}).get("UUID", ""),
                (row.mariadb_record or {}).get("dt", ""),
                (row.mariadb_record or {}).get("insertl1_dt", ""),
                json.dumps(row.mariadb_record or {}, ensure_ascii=False, sort_keys=True, default=str),
            ]
        )
    return writer.content()


def render_classifier_text_report(lane: dict[str, Any], report: AntennaReport) -> str:
    """Сформировать текстовую выгрузку классификации."""
    summary = report.summary
    lines = [
        f"Отчёт по классификаторам: {lane.get('name', lane.get('id', ''))}",
        f"Дата: {report.selected_date:%d.%m.%Y}",
        f"Всего транзакций: {summary['total_metric']}",
        f"Классы совпали: {summary['classifier_ok_metric']}",
        f"Нет pre: {summary['classifier_pre_missing_metric']}",
        f"Нет post: {summary['classifier_post_missing_metric']}",
        f"Нет pre и post: {summary['classifier_both_missing_metric']}",
        f"Расхождение классов: {summary['classifier_mismatch_metric']}",
        "",
    ]
    for number, row in enumerate(report.rows, start=1):
        tx = row.transaction
        lines.extend(
            [
                "=" * 100,
                f"#{number} {tx.timestamp:%d.%m.%Y %H:%M:%S,%f}"[:-3],
                f"vehicleuuid={tx.vehicleuuid}",
                f"transaction_count={tx.transaction_count}",
                f"pre_class={row.pre_event.vehicle_class if row.pre_event else ''}",
                f"post_class={row.post_event.vehicle_class if row.post_event else ''}",
                f"status={row.classifier_status}",
                f"pasage_observ_code={tx.pasage_observ_code} ({tx.pasage_observ_code_name})",
                f"mariadb_status={row.mariadb_status}",
                f"mariadb_mismatches={','.join(row.mariadb_mismatches)}",
                "",
                "TRANSACTION:",
                tx.line,
                "",
                "PRE CLASSIFICATION:",
                row.pre_event.line if row.pre_event else "НЕ НАЙДЕНО",
                "",
                "POST CLASSIFICATION:",
                row.post_event.line if row.post_event else "НЕ НАЙДЕНО",
                "",
                "PHYSICAL LOOPS:",
                row.loop_match.excerpt or "НЕ НАЙДЕНО",
                "",
                "MARIADB TRANSACTIONS:",
                json.dumps(row.mariadb_record or {}, ensure_ascii=False, indent=2, default=str),
                "",
            ]
        )
    return "\n".join(lines)


def render_classifier_csv_report(report: AntennaReport) -> str:
    """Сформировать CSV-выгрузку классификации."""
    writer = CsvReport()
    writer.writerow(
        [
            "timestamp",
            "transaction_count",
            "vehicleuuid",
            "pasage_observ_code",
            "pasage_observ_description",
            "pre_class",
            "pre_time",
            "post_class",
            "post_time",
            "classifier_status",
            "mariadb_status",
            "mariadb_mismatches",
            "mariadb_payload",
            "transaction_line",
            "pre_line",
            "post_line",
        ]
    )
    for row in report.rows:
        tx = row.transaction
        writer.writerow(
            [
                tx.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3],
                tx.transaction_count,
                tx.vehicleuuid,
                tx.pasage_observ_code,
                tx.pasage_observ_code_name,
                row.pre_event.vehicle_class if row.pre_event else "",
                row.pre_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.pre_event else "",
                row.post_event.vehicle_class if row.post_event else "",
                row.post_event.timestamp.strftime("%d.%m.%Y %H:%M:%S,%f")[:-3] if row.post_event else "",
                row.classifier_status,
                row.mariadb_status,
                ",".join(row.mariadb_mismatches),
                json.dumps(row.mariadb_record or {}, ensure_ascii=False, sort_keys=True, default=str),
                tx.line,
                row.pre_event.line if row.pre_event else "",
                row.post_event.line if row.post_event else "",
            ]
        )
    return writer.content()
