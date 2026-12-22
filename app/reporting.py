"""Оптимизированные запросы статистики и детализации транзакций.

Модуль не изменяет SQLite. Все выборки открываются в read-only режиме,
используют единые фильтры и один набор правил расчёта процентов.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .codebooks import (
    ANTENNA_CODE_NAMES,
    CLASSIFIER_CODE_NAMES,
    FILTER_CODEBOOKS,
    FILTER_TITLES,
    LANE_MODE_NAMES,
    LOOP_CODE_NAMES,
    MARIADB_STATUS_NAMES,
    MOP_OBSERV_CODE_NAMES,
    MOP_TYPE_NAMES,
    PASSAGE_OBSERV_CODE_NAMES,
    PLATE_PRESENCE_NAMES,
    PLATE_RESULT_NAMES,
    code_label,
)
from .statistics_db import connect_readonly, get_collection_states
from .statistics_metrics import Metric, add_percentages, validate_aggregate


@dataclass(frozen=True)
class FilterSpec:
    """Описание SQL-фильтра и его отображения в интерфейсе."""

    key: str
    expression: str
    title: str
    allow_nonempty: bool = False
    fixed_values: tuple[str, ...] = ()


FILTER_SPECS: tuple[FilterSpec, ...] = (
    FilterSpec("lane_id", "lane_id", FILTER_TITLES["lane_id"]),
    FilterSpec(
        "pasage_observ_code",
        "pasage_observ_code",
        FILTER_TITLES["pasage_observ_code"],
        fixed_values=tuple(PASSAGE_OBSERV_CODE_NAMES),
    ),
    FilterSpec(
        "mop_observ_code",
        "mop_observ_code",
        FILTER_TITLES["mop_observ_code"],
        fixed_values=tuple(MOP_OBSERV_CODE_NAMES),
    ),
    FilterSpec("lane_mode", "lane_mode", FILTER_TITLES["lane_mode"], fixed_values=tuple(LANE_MODE_NAMES)),
    FilterSpec("mop_type", "mop_type", FILTER_TITLES["mop_type"], fixed_values=tuple(MOP_TYPE_NAMES)),
    FilterSpec("vehicle_class", "vehicle_class", FILTER_TITLES["vehicle_class"]),
    FilterSpec(
        "device_add_vehicle", "device_add_vehicle", FILTER_TITLES["device_add_vehicle"], allow_nonempty=True
    ),
    FilterSpec(
        "device_set_class", "device_set_class", FILTER_TITLES["device_set_class"], allow_nonempty=True
    ),
    FilterSpec(
        "device_delete_vehicle",
        "device_delete_vehicle",
        FILTER_TITLES["device_delete_vehicle"],
        allow_nonempty=True,
    ),
    FilterSpec(
        "antenna_code", "antenna_code", FILTER_TITLES["antenna_code"], fixed_values=tuple(ANTENNA_CODE_NAMES)
    ),
    FilterSpec(
        "classifier_code",
        "classifier_code",
        FILTER_TITLES["classifier_code"],
        fixed_values=tuple(CLASSIFIER_CODE_NAMES),
    ),
    FilterSpec("loop_code", "loop_code", FILTER_TITLES["loop_code"], fixed_values=tuple(LOOP_CODE_NAMES)),
    FilterSpec(
        "plate_presence",
        "__plate_presence__",
        FILTER_TITLES["plate_presence"],
        fixed_values=tuple(PLATE_PRESENCE_NAMES),
    ),
    FilterSpec(
        "plate_result",
        "__plate_result__",
        FILTER_TITLES["plate_result"],
        fixed_values=tuple(PLATE_RESULT_NAMES),
    ),
    FilterSpec(
        "mariadb_status",
        "mariadb_status",
        FILTER_TITLES["mariadb_status"],
        fixed_values=tuple(MARIADB_STATUS_NAMES),
    ),
)

SUMMARY_FILTER_FIELDS: dict[str, str] = {item.key: item.expression for item in FILTER_SPECS}
SUMMARY_FILTER_FIELDS["vehicleuuid"] = "__vehicleuuid_search__"
FILTER_SPEC_BY_KEY = {item.key: item for item in FILTER_SPECS}

_FILTER_CACHE_LOCK = threading.Lock()
_FILTER_CACHE: dict[
    tuple[str, tuple[str, ...], str, str], tuple[float, dict[str, list[str]], dict[str, dict[str, str]]]
] = {}
_FILTER_CACHE_TTL_SECONDS = 60.0

AGGREGATE_SELECT = """
    COUNT(*) AS total,
    SUM(CASE WHEN effective_plate <> '' THEN 1 ELSE 0 END) AS with_plate,
    SUM(CASE WHEN effective_plate = '' THEN 1 ELSE 0 END) AS without_plate,
    SUM(CASE WHEN antenna_code = 'both' THEN 1 ELSE 0 END) AS both,
    SUM(CASE WHEN antenna_code = 'entry_only' THEN 1 ELSE 0 END) AS entry_only,
    SUM(CASE WHEN antenna_code = 'exit_only' THEN 1 ELSE 0 END) AS exit_only,
    SUM(CASE WHEN antenna_code = 'neither' THEN 1 ELSE 0 END) AS neither,
    SUM(CASE WHEN antenna_code IN ('both', 'entry_only') THEN 1 ELSE 0 END) AS entry_read,
    SUM(CASE WHEN antenna_code IN ('both', 'exit_only') THEN 1 ELSE 0 END) AS exit_read,
    SUM(CASE WHEN mop_observ_code = '68' THEN 1 ELSE 0 END) AS barcode_68,
    SUM(CASE WHEN plate_success = 1 THEN 1 ELSE 0 END) AS plate_success,
    SUM(CASE WHEN classifier_code = 'ok' THEN 1 ELSE 0 END) AS classifier_ok,
    SUM(CASE WHEN classifier_code = 'pre_missing' THEN 1 ELSE 0 END) AS classifier_pre_missing,
    SUM(CASE WHEN classifier_code = 'post_missing' THEN 1 ELSE 0 END) AS classifier_post_missing,
    SUM(CASE WHEN classifier_code = 'both_missing' THEN 1 ELSE 0 END) AS classifier_both_missing,
    SUM(CASE WHEN classifier_code = 'mismatch' THEN 1 ELSE 0 END) AS classifier_mismatch,
    SUM(CASE WHEN classifier_code NOT IN ('ok','pre_missing','post_missing','both_missing','mismatch') THEN 1 ELSE 0 END) AS classifier_unknown,
    SUM(CASE WHEN loop_code = 'complete' THEN 1 ELSE 0 END) AS loop_complete,
    SUM(CASE WHEN loop_code = 'partial' THEN 1 ELSE 0 END) AS loop_partial,
    SUM(CASE WHEN loop_code = 'none' OR loop_code = '' OR loop_code IS NULL THEN 1 ELSE 0 END) AS loop_none,
    SUM(CASE WHEN loop_code = 'anomaly' THEN 1 ELSE 0 END) AS loop_anomaly,
    SUM(CASE WHEN loop_entry_count > 0 THEN 1 ELSE 0 END) AS loop_entry_detected,
    SUM(CASE WHEN loop_entry_count = 0 OR loop_entry_count IS NULL THEN 1 ELSE 0 END) AS loop_entry_missing,
    SUM(CASE WHEN loop_payment_count > 0 THEN 1 ELSE 0 END) AS loop_payment_detected,
    SUM(CASE WHEN loop_payment_count = 0 OR loop_payment_count IS NULL THEN 1 ELSE 0 END) AS loop_payment_missing,
    SUM(CASE WHEN loop_exit_count > 0 THEN 1 ELSE 0 END) AS loop_exit_detected,
    SUM(CASE WHEN loop_exit_count = 0 OR loop_exit_count IS NULL THEN 1 ELSE 0 END) AS loop_exit_missing,
    SUM(CASE WHEN loop_entry_count > 1 THEN 1 ELSE 0 END) AS loop_entry_repeat,
    SUM(CASE WHEN loop_payment_count > 1 THEN 1 ELSE 0 END) AS loop_payment_repeat,
    SUM(CASE WHEN loop_exit_count > 1 THEN 1 ELSE 0 END) AS loop_exit_repeat,
    AVG(CASE WHEN loop_entry_duration_ms IS NOT NULL THEN loop_entry_duration_ms END) AS loop_entry_avg_ms,
    AVG(CASE WHEN loop_payment_duration_ms IS NOT NULL THEN loop_payment_duration_ms END) AS loop_payment_avg_ms,
    AVG(CASE WHEN loop_exit_duration_ms IS NOT NULL THEN loop_exit_duration_ms END) AS loop_exit_avg_ms,
    SUM(CASE WHEN mariadb_status IN ('matched', 'mismatch') THEN 1 ELSE 0 END) AS mariadb_found,
    SUM(CASE WHEN mariadb_status = 'matched' THEN 1 ELSE 0 END) AS mariadb_matched,
    SUM(CASE WHEN mariadb_status = 'mismatch' THEN 1 ELSE 0 END) AS mariadb_mismatch,
    SUM(CASE WHEN mariadb_status = 'not_found' THEN 1 ELSE 0 END) AS mariadb_not_found
"""

ZERO_METRICS: dict[str, int] = {
    "total": 0,
    "with_plate": 0,
    "without_plate": 0,
    "both": 0,
    "entry_only": 0,
    "exit_only": 0,
    "neither": 0,
    "entry_read": 0,
    "exit_read": 0,
    "barcode_68": 0,
    "plate_success": 0,
    "plate_problem": 0,
    "classifier_ok": 0,
    "classifier_pre_missing": 0,
    "classifier_post_missing": 0,
    "classifier_both_missing": 0,
    "classifier_mismatch": 0,
    "classifier_unknown": 0,
    "classifier_problem": 0,
    "loop_complete": 0,
    "loop_partial": 0,
    "loop_none": 0,
    "loop_anomaly": 0,
    "loop_entry_detected": 0,
    "loop_entry_missing": 0,
    "loop_payment_detected": 0,
    "loop_payment_missing": 0,
    "loop_exit_detected": 0,
    "loop_exit_missing": 0,
    "loop_entry_repeat": 0,
    "loop_payment_repeat": 0,
    "loop_exit_repeat": 0,
    "mariadb_found": 0,
    "mariadb_matched": 0,
    "mariadb_mismatch": 0,
    "mariadb_not_found": 0,
}


def _normalize_filter_values(value: Any) -> list[str]:
    """Нормализовать одиночное или множественное значение фильтра."""
    if value is None:
        return []
    source = value if isinstance(value, (list, tuple, set)) else [value]
    result: list[str] = []
    for item in source:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result


def normalize_filters(filters: dict[str, Any] | None) -> dict[str, list[str]]:
    """Оставить только поддерживаемые фильтры в каноническом формате."""
    return {key: _normalize_filter_values((filters or {}).get(key)) for key in SUMMARY_FILTER_FIELDS}


def _special_filter_clause(key: str, values: list[str]) -> tuple[list[str], list[Any]]:
    """Построить SQL для вычисляемых признаков без дублирования столбцов."""
    if key == "plate_presence":
        mapping = {
            "with_plate": "effective_plate <> ''",
            "without_plate": "effective_plate = ''",
        }
    elif key == "plate_result":
        mapping = {
            "success": "plate_success = 1",
            "problem": "plate_success <> 1",
        }
    else:
        return [], []
    clauses = [mapping[value] for value in values if value in mapping]
    return clauses, []


def apply_filters(where: list[str], params: list[Any], filters: dict[str, Any] | None) -> None:
    """Добавить фильтры в SQL; значения одного поля объединяются через OR."""
    normalized = normalize_filters(filters)
    vehicleuuid_query = next(iter(normalized.get("vehicleuuid", [])), "").strip()
    if vehicleuuid_query:
        if len(vehicleuuid_query) == 36 and vehicleuuid_query.count("-") == 4:
            where.append("vehicleuuid = ?")
            params.append(vehicleuuid_query)
        else:
            escaped = vehicleuuid_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("vehicleuuid LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
    for spec in FILTER_SPECS:
        values = normalized.get(spec.key, [])
        if not values or "all" in values:
            continue
        if spec.expression.startswith("__"):
            clauses, special_params = _special_filter_clause(spec.key, values)
            if clauses:
                where.append(clauses[0] if len(clauses) == 1 else f"({' OR '.join(clauses)})")
                params.extend(special_params)
            continue

        include_empty = "__empty__" in values
        include_nonempty = "__nonempty__" in values
        concrete = [value for value in values if value not in {"__empty__", "__nonempty__"}]
        if include_empty and include_nonempty:
            continue
        clauses: list[str] = []
        if include_empty:
            clauses.append(f"{spec.expression} = ''")
        if include_nonempty:
            clauses.append(f"{spec.expression} <> ''")
        elif concrete:
            placeholders = ",".join("?" for _ in concrete)
            clauses.append(f"{spec.expression} IN ({placeholders})")
            params.extend(concrete)
        if clauses:
            where.append(clauses[0] if len(clauses) == 1 else f"({' OR '.join(clauses)})")


def _base_condition(
    start: datetime, end: datetime, filters: dict[str, Any] | None
) -> tuple[list[str], list[Any]]:
    where = ["transaction_ts >= ?", "transaction_ts < ?"]
    params: list[Any] = [start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds")]
    apply_filters(where, params, filters)
    return where, params


def _finalize_counts(values: dict[str, int]) -> dict[str, int]:
    result = dict(ZERO_METRICS)
    result.update({key: int(value or 0) for key, value in values.items() if key in result})
    result["plate_problem"] = max(0, result["total"] - result["plate_success"])
    result["classifier_problem"] = max(0, result["total"] - result["classifier_ok"])
    validate_aggregate(result)
    return result


def _metrics_from_row(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any]:
    source = dict(row) if row is not None else {}
    result = add_percentages(_finalize_counts({key: source.get(key, 0) for key in ZERO_METRICS}))
    for key in ("loop_entry_avg_ms", "loop_payment_avg_ms", "loop_exit_avg_ms"):
        raw_value = source.get(key)
        result[key] = round(float(raw_value), 1) if raw_value is not None else 0.0
    return result


def _query_aggregate(
    conn: sqlite3.Connection, start: datetime, end: datetime, filters: dict[str, Any] | None
) -> dict[str, Any]:
    where, params = _base_condition(start, end, filters)
    row = conn.execute(
        f"SELECT {AGGREGATE_SELECT} FROM transactions WHERE {' AND '.join(where)}", params
    ).fetchone()
    return _metrics_from_row(row)


def _query_by_lane(
    conn: sqlite3.Connection, start: datetime, end: datetime, filters: dict[str, Any] | None
) -> list[dict[str, Any]]:
    where, params = _base_condition(start, end, filters)
    rows = conn.execute(
        f"SELECT lane_id, {AGGREGATE_SELECT} FROM transactions WHERE {' AND '.join(where)} "
        "GROUP BY lane_id ORDER BY CAST(lane_id AS INTEGER) DESC",
        params,
    ).fetchall()
    return [{"lane_id": str(row["lane_id"]), "all": _metrics_from_row(row)} for row in rows]


def _natural_code_sort(value: str) -> tuple[int, int, str]:
    return (1 if value == "" else 0, int(value) if value.isdigit() else 10**9, value)


def _distinct_values(
    conn: sqlite3.Connection, expression: str, start: datetime, end: datetime, lanes: tuple[str, ...]
) -> list[str]:
    rows = conn.execute(
        f"SELECT DISTINCT {expression} AS value FROM transactions "
        f"WHERE transaction_ts>=? AND transaction_ts<? AND lane_id IN ({','.join('?' for _ in lanes)})",
        (start.isoformat(timespec="milliseconds"), end.isoformat(timespec="milliseconds"), *lanes),
    ).fetchall()
    return sorted({str(row["value"] or "") for row in rows}, key=_natural_code_sort)


def _unknown_code_sources(
    conn: sqlite3.Connection,
    field: str,
    known: dict[str, str],
    start: datetime,
    end: datetime,
    lanes: tuple[str, ...],
) -> dict[str, str]:
    """Подписать неизвестные коды и показать источник их появления."""
    rows = conn.execute(
        f"""
        SELECT {field} AS value,
               COUNT(*) AS total,
               SUM(CASE WHEN instr(mariadb_enriched_fields, ?) > 0 THEN 1 ELSE 0 END) AS from_db
        FROM transactions
        WHERE transaction_ts>=? AND transaction_ts<? AND {field}<>''
        AND lane_id IN ({",".join("?" for _ in lanes)})
        GROUP BY {field}
        """,
        (
            f'"{field}"',
            start.isoformat(timespec="milliseconds"),
            end.isoformat(timespec="milliseconds"),
            *lanes,
        ),
    ).fetchall()
    labels: dict[str, str] = {}
    for row in rows:
        value = str(row["value"])
        if value in known:
            continue
        total = int(row["total"] or 0)
        from_db = int(row["from_db"] or 0)
        from_log = max(0, total - from_db)
        labels[value] = (
            f"{value} — неизвестное или служебное значение "
            f"(из логов: {from_log}, дополнено MariaDB: {from_db})"
        )
    return labels


def _filter_metadata_uncached(
    conn: sqlite3.Connection, start: datetime, end: datetime, lanes: tuple[str, ...]
) -> tuple[dict[str, list[str]], dict[str, dict[str, str]]]:
    """Прочитать значения фильтров непосредственно из SQLite."""
    options: dict[str, list[str]] = {}
    labels: dict[str, dict[str, str]] = {}
    for spec in FILTER_SPECS:
        if spec.expression.startswith("__"):
            values = list(spec.fixed_values)
        else:
            values = _distinct_values(conn, spec.expression, start, end, lanes)
            values = sorted(set(values) | set(spec.fixed_values), key=_natural_code_sort)
        options[spec.key] = values
        names = FILTER_CODEBOOKS.get(spec.key)
        labels[spec.key] = {value: code_label(value, names) for value in values}

    for field, known in (
        ("pasage_observ_code", PASSAGE_OBSERV_CODE_NAMES),
        ("mop_observ_code", MOP_OBSERV_CODE_NAMES),
    ):
        labels[field].update(_unknown_code_sources(conn, field, known, start, end, lanes))
    return options, labels


def _filter_metadata(
    path: Path, conn: sqlite3.Connection, start: datetime, end: datetime, lanes: tuple[str, ...]
) -> tuple[dict[str, list[str]], dict[str, dict[str, str]]]:
    """Кэшировать справочники на минуту, не задерживая каждое открытие отчёта."""
    key = (
        str(path.resolve()),
        lanes,
        start.replace(second=0, microsecond=0).isoformat(),
        end.replace(second=0, microsecond=0).isoformat(),
    )
    now = time.monotonic()
    with _FILTER_CACHE_LOCK:
        cached = _FILTER_CACHE.get(key)
        if cached and cached[0] > now:
            return copy.deepcopy(cached[1]), copy.deepcopy(cached[2])
    options, labels = _filter_metadata_uncached(conn, start, end, lanes)
    with _FILTER_CACHE_LOCK:
        _FILTER_CACHE[key] = (now + _FILTER_CACHE_TTL_SECONDS, copy.deepcopy(options), copy.deepcopy(labels))
        if len(_FILTER_CACHE) > 128:
            expired = [cache_key for cache_key, value in _FILTER_CACHE.items() if value[0] <= now]
            for cache_key in expired:
                _FILTER_CACHE.pop(cache_key, None)
            while len(_FILTER_CACHE) > 128:
                _FILTER_CACHE.pop(next(iter(_FILTER_CACHE)))
    return options, labels


def _payment_breakdown(
    conn: sqlite3.Connection, start: datetime, end: datetime, filters: dict[str, Any] | None
) -> list[dict[str, Any]]:
    where, params = _base_condition(start, end, filters)
    rows = conn.execute(
        f"""
        SELECT mop_type, {AGGREGATE_SELECT}
        FROM transactions
        WHERE {" AND ".join(where)}
        GROUP BY mop_type
        ORDER BY COUNT(*) DESC, CAST(mop_type AS INTEGER), mop_type
        """,
        params,
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        metrics = _metrics_from_row(row)
        metrics["mop_type"] = str(row["mop_type"] or "")
        result.append(metrics)
    return result


def _grouped_metrics(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None,
    expression: str,
) -> dict[str, dict[str, Any]]:
    where, params = _base_condition(start, end, filters)
    rows = conn.execute(
        f"SELECT {expression} AS bucket, {AGGREGATE_SELECT} FROM transactions "
        f"WHERE {' AND '.join(where)} GROUP BY bucket ORDER BY bucket",
        params,
    ).fetchall()
    return {str(row["bucket"]): _metrics_from_row(row) for row in rows}


def _add_period_share(metrics: dict[str, Any], period_total: int) -> dict[str, Any]:
    result = dict(metrics)
    count = int(result.get("total", 0) or 0)
    share = Metric(count, period_total)
    result["period_share_pct"] = share.percent
    result["period_share_metric"] = share.text()
    return result


def _hour_floor(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def _daily_timeline(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None,
    period_total: int,
) -> list[dict[str, Any]]:
    grouped = _grouped_metrics(conn, start, end, filters, "substr(transaction_ts,1,10)")
    cursor = datetime.combine(start.date(), datetime.min.time())
    stop = datetime.combine((end - timedelta(microseconds=1)).date(), datetime.min.time())
    result: list[dict[str, Any]] = []
    while cursor <= stop:
        key = cursor.strftime("%Y-%m-%d")
        metrics = grouped.get(key, add_percentages(dict(ZERO_METRICS)))
        result.append(
            {"key": key, "label": cursor.strftime("%d.%m.%Y"), **_add_period_share(metrics, period_total)}
        )
        cursor += timedelta(days=1)
    return result


def _hourly_timeline(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None,
    period_total: int,
) -> list[dict[str, Any]]:
    grouped = _grouped_metrics(conn, start, end, filters, "substr(transaction_ts,1,13)")
    cursor = _hour_floor(start)
    stop = _hour_floor(end - timedelta(microseconds=1))
    result: list[dict[str, Any]] = []
    while cursor <= stop:
        key = cursor.strftime("%Y-%m-%dT%H")
        metrics = grouped.get(key, add_percentages(dict(ZERO_METRICS)))
        result.append(
            {
                "key": key,
                "label": cursor.strftime("%d.%m.%Y %H:00"),
                **_add_period_share(metrics, period_total),
            }
        )
        cursor += timedelta(hours=1)
    return result


def _hourly_profile(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None,
    period_total: int,
) -> list[dict[str, Any]]:
    grouped = _grouped_metrics(conn, start, end, filters, "substr(transaction_ts,12,2)")
    result: list[dict[str, Any]] = []
    for hour in range(24):
        key = f"{hour:02d}"
        metrics = grouped.get(key, add_percentages(dict(ZERO_METRICS)))
        result.append(
            {"key": key, "label": f"{hour:02d}:00–{hour:02d}:59", **_add_period_share(metrics, period_total)}
        )
    return result


def _time_breakdown(
    conn: sqlite3.Connection, start: datetime, end: datetime, filters: dict[str, Any] | None, total: int
) -> dict[str, Any]:
    duration = end - start
    if duration <= timedelta(days=1):
        return {
            "mode": "single_day",
            "hourly_title": "По часам выбранного периода",
            "hourly": _hourly_timeline(conn, start, end, filters, total),
            "daily": [],
        }
    return {
        "mode": "multi_day",
        "hourly_title": "Распределение по часам суток за весь период",
        "hourly": _hourly_profile(conn, start, end, filters, total),
        "daily": _daily_timeline(conn, start, end, filters, total),
    }


def _scope_lanes(normalized: dict[str, list[str]], lane_ids: list[str]) -> list[str]:
    """Ограничить выборку настроенными полосами, включая пустое пересечение."""
    selected = set(normalized.get("lane_id", []))
    all_lanes = not selected or bool(selected & {"all", "__nonempty__"})
    return [lane for lane in lane_ids if all_lanes or lane in selected]


def query_dashboard(
    path: Path, start: datetime, end: datetime, lane_ids: list[str], filters: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Построить сводную, временные срезы и справочники фильтров."""
    normalized = normalize_filters(filters)
    all_lane_ids = [str(value) for value in lane_ids]
    visible_lane_ids = _scope_lanes(normalized, all_lane_ids)
    # Пустой список означал бы «все полосы». Восклицательный знак запрещён в id.
    scoped = {**normalized, "lane_id": visible_lane_ids or ["!"]}

    with connect_readonly(path) as conn:
        conn.execute("BEGIN")
        overall = _query_aggregate(conn, start, end, scoped)
        lane_rows = _query_by_lane(conn, start, end, scoped)
        lane_map = {item["lane_id"]: item for item in lane_rows}
        zero = add_percentages(dict(ZERO_METRICS))
        lanes = [lane_map.get(lane_id, {"lane_id": lane_id, "all": zero}) for lane_id in visible_lane_ids]
        filter_options, filter_labels = _filter_metadata(path, conn, start, end, tuple(all_lane_ids))
        filter_options["lane_id"] = all_lane_ids
        filter_labels["lane_id"] = {lane_id: f"Полоса {lane_id}" for lane_id in all_lane_ids}
        payment_breakdown = _payment_breakdown(conn, start, end, scoped)
        timeline = _time_breakdown(conn, start, end, scoped, int(overall.get("total", 0)))

    return {
        "start": start,
        "end": end,
        "filters": normalized,
        "filter_options": filter_options,
        "filter_labels": filter_labels,
        "filter_specs": [
            {
                "key": spec.key,
                "title": spec.title,
                "allow_nonempty": spec.allow_nonempty,
            }
            for spec in FILTER_SPECS
        ],
        "overall_all": overall,
        "overall_normal": overall,
        "payment_breakdown": payment_breakdown,
        "payment_breakdown_normal": payment_breakdown,
        "lanes": lanes,
        "timeline": timeline,
        "states": [row for row in get_collection_states(path) if str(row["lane_id"]) in visible_lane_ids],
    }


TRANSACTION_LIST_COLUMNS = (
    "lane_id",
    "transaction_ts",
    "transaction_count",
    "vehicleuuid",
    "mop_number",
    "effective_plate",
    "lane_mode",
    "mop_type",
    "mop_observ_code",
    "pasage_observ_code",
    "vehicle_class",
    "device_add_vehicle",
    "device_set_class",
    "device_delete_vehicle",
    "antenna_code",
    "plate_status",
    "plate_success",
    "pre_class",
    "post_class",
    "classifier_code",
    "classifier_status",
    "loop_code",
    "loop_entry_count",
    "loop_payment_count",
    "loop_exit_count",
    "loop_anomaly_count",
    "mariadb_status",
    "mariadb_mismatches",
    "mariadb_enriched_fields",
    "collected_at",
)

TRANSACTION_DETAIL_COLUMNS = (
    "lane_id",
    "transaction_ts",
    "transaction_count",
    "vehicleuuid",
    "mop_number",
    "recognized_plate",
    "effective_plate",
    "lane_mode",
    "mop_type",
    "mop_observ_code",
    "pasage_observ_code",
    "vehicle_class",
    "device_add_vehicle",
    "device_set_class",
    "device_delete_vehicle",
    "antenna_code",
    "plate_status",
    "plate_success",
    "stored_plate",
    "plate_source",
    "pre_class",
    "post_class",
    "classifier_code",
    "classifier_status",
    "loop_code",
    "loop_entry_count",
    "loop_payment_count",
    "loop_exit_count",
    "loop_entry_duration_ms",
    "loop_payment_duration_ms",
    "loop_exit_duration_ms",
    "loop_anomaly_count",
    "loop_payload",
    "loop_excerpt",
    "transaction_line",
    "entry_line",
    "exit_line",
    "plate_line",
    "pre_line",
    "post_line",
    "mariadb_found",
    "mariadb_status",
    "mariadb_id",
    "mariadb_uuid",
    "mariadb_dt",
    "mariadb_insertl1_dt",
    "mariadb_mismatches",
    "mariadb_enriched_fields",
    "mariadb_payload",
    "mariadb_synced_at",
    "collected_at",
)


def _transaction_severity(item: dict[str, Any]) -> tuple[str, int, list[str]]:
    issues: list[str] = []
    if str(item.get("antenna_code") or "") != "both":
        issues.append("антенны")
    if not str(item.get("effective_plate") or "").strip():
        issues.append("ГРНЗ")
    if str(item.get("classifier_code") or "") != "ok":
        issues.append("классификация")
    if str(item.get("mariadb_status") or "") in {"mismatch", "not_found", "error"}:
        issues.append("MariaDB")
    if str(item.get("loop_code") or "none") != "complete":
        issues.append("петли")
    severity = "success" if not issues else ("warning" if len(issues) == 1 else "danger")
    return severity, len(issues), issues


ISSUE_COUNT_SQL = """(
    CASE WHEN antenna_code <> 'both' THEN 1 ELSE 0 END +
    CASE WHEN effective_plate = '' THEN 1 ELSE 0 END +
    CASE WHEN classifier_code <> 'ok' THEN 1 ELSE 0 END +
    CASE WHEN mariadb_status IN ('mismatch','not_found','error') THEN 1 ELSE 0 END +
    CASE WHEN COALESCE(loop_code,'none') <> 'complete' THEN 1 ELSE 0 END
)"""

SORT_EXPRESSIONS: dict[str, str] = {
    "latest": "transaction_ts DESC, lane_id DESC",
    "oldest": "transaction_ts ASC, lane_id ASC",
    "problems_first": f"{ISSUE_COUNT_SQL} DESC, transaction_ts DESC",
    "antenna_missing": "CASE antenna_code WHEN 'neither' THEN 0 WHEN 'entry_only' THEN 1 WHEN 'exit_only' THEN 2 ELSE 3 END, transaction_ts DESC",
    "classifier_mismatch": "CASE classifier_code WHEN 'mismatch' THEN 0 WHEN 'both_missing' THEN 1 WHEN 'pre_missing' THEN 2 WHEN 'post_missing' THEN 3 ELSE 4 END, transaction_ts DESC",
    "plate_missing": "CASE WHEN effective_plate='' THEN 0 ELSE 1 END, transaction_ts DESC",
    "mariadb_problem": "CASE mariadb_status WHEN 'mismatch' THEN 0 WHEN 'not_found' THEN 1 WHEN 'error' THEN 2 ELSE 3 END, transaction_ts DESC",
    "loop_problem": "CASE COALESCE(loop_code,'none') WHEN 'anomaly' THEN 0 WHEN 'none' THEN 1 WHEN 'partial' THEN 2 ELSE 3 END, loop_anomaly_count DESC, transaction_ts DESC",
}

SORT_NAMES: dict[str, str] = {
    "latest": "Сначала новые",
    "oldest": "Сначала старые",
    "problems_first": "Сначала транзакции с наибольшим числом проблем",
    "antenna_missing": "Сначала проблемы антенн",
    "classifier_mismatch": "Сначала несовпадение или отсутствие классов",
    "plate_missing": "Сначала транзакции без ГРНЗ",
    "mariadb_problem": "Сначала расхождения с MariaDB",
    "loop_problem": "Сначала проблемы физических петель",
}


def query_transactions(
    path: Path,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None = None,
    *,
    lane_id: str | None = None,
    allowed_lanes: list[str] | None = None,
    limit: int = 2000,
    offset: int = 0,
    include_payload: bool = False,
    sort: str = "latest",
) -> dict[str, Any]:
    """Получить транзакции с фильтрацией и безопасной сортировкой проблем."""
    normalized = normalize_filters(filters)
    if allowed_lanes is not None:
        normalized["lane_id"] = _scope_lanes(normalized, allowed_lanes) or ["!"]
    where, params = _base_condition(start, end, normalized)
    if lane_id is not None:
        where.append("lane_id=?")
        params.append(str(lane_id))
    safe_limit = max(1, min(int(limit), 10000))
    safe_offset = max(0, int(offset))
    columns = ", ".join(TRANSACTION_DETAIL_COLUMNS if include_payload else TRANSACTION_LIST_COLUMNS)
    selected_sort = sort if sort in SORT_EXPRESSIONS else "latest"
    with connect_readonly(path) as conn:
        conn.execute("BEGIN")
        total = int(
            conn.execute(f"SELECT COUNT(*) FROM transactions WHERE {' AND '.join(where)}", params).fetchone()[
                0
            ]
        )
        rows = conn.execute(
            f"SELECT {columns} FROM transactions WHERE {' AND '.join(where)} "
            f"ORDER BY {SORT_EXPRESSIONS[selected_sort]}, lane_id, vehicleuuid, transaction_count LIMIT ? OFFSET ?",
            [*params, safe_limit, safe_offset],
        ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        severity, issue_count, issues = _transaction_severity(item)
        item.update(severity=severity, issue_count=issue_count, issues=issues)
        result.append(item)
    return {
        "rows": result,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "sort": selected_sort,
        "sort_names": SORT_NAMES,
    }


def query_transaction(
    path: Path, lane_id: str, transaction_ts: str, vehicleuuid: str, transaction_count: str = ""
) -> dict[str, Any] | None:
    """Получить одну транзакцию со всеми исходными строками и JSON MariaDB."""
    where = ["lane_id=?", "transaction_ts=?", "vehicleuuid=?"]
    params: list[Any] = [str(lane_id), str(transaction_ts), str(vehicleuuid)]
    if transaction_count:
        where.append("transaction_count=?")
        params.append(str(transaction_count))
    with connect_readonly(path) as conn:
        row = conn.execute(
            f"SELECT {', '.join(TRANSACTION_DETAIL_COLUMNS)} FROM transactions "
            f"WHERE {' AND '.join(where)} LIMIT 1",
            params,
        ).fetchone()
    if row is None:
        return None
    item = dict(row)
    severity, issue_count, issues = _transaction_severity(item)
    try:
        enriched_fields = json.loads(str(item.get("mariadb_enriched_fields") or "[]"))
        if not isinstance(enriched_fields, list):
            enriched_fields = []
    except (TypeError, ValueError, json.JSONDecodeError):
        enriched_fields = []
    try:
        loop_intervals = json.loads(str(item.get("loop_payload") or "[]"))
        if not isinstance(loop_intervals, list):
            loop_intervals = []
    except (TypeError, ValueError, json.JSONDecodeError):
        loop_intervals = []
    item.update(
        severity=severity,
        issue_count=issue_count,
        issues=issues,
        loop_intervals=loop_intervals,
        mariadb_enriched_fields_list=[str(value) for value in enriched_fields],
        field_sources={
            field: ("MariaDB" if field in enriched_fields else "Лог Driveway")
            for field in (
                "pasage_observ_code",
                "mop_observ_code",
                "mop_type",
                "lane_mode",
                "vehicle_class",
                "device_add_vehicle",
                "device_set_class",
                "device_delete_vehicle",
                "recognized_plate",
            )
        },
    )
    return item
