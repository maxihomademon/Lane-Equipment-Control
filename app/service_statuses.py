"""Проверка состояния произвольных systemd-служб на контроллерах полос."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from .config_loader import AppConfig, local_now
from .errors import SSHExecutionError
from .ssh_client import SSHExecutor, checked_unit

_SERVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_LOG = logging.getLogger("lane-services")
_STATUS_MARKER = "__LANE_SERVICE_STATUS__"

SERVICE_STATUS_NAMES = {
    "active": "активна",
    "inactive": "неактивна",
    "failed": "ошибка",
    "activating": "запускается",
    "deactivating": "останавливается",
    "reloading": "перезагружается",
    "not_found": "не найдена",
    "ssh_error": "ошибка SSH",
    "not_checked": "не проверена",
    "unknown": "неизвестно",
}


def _clean_service(raw: Any) -> dict[str, Any] | None:
    """Нормализовать одну службу и отбросить небезопасные значения."""
    if isinstance(raw, str):
        unit = raw.strip()
        service_id = unit.removesuffix(".service")
        raw = {"id": service_id, "name": service_id, "unit": unit}
    if not isinstance(raw, dict):
        return None

    unit = str(raw.get("unit") or raw.get("service") or "").strip()
    service_id = str(raw.get("id") or unit.removesuffix(".service")).strip()
    name = str(raw.get("name") or service_id or unit).strip()
    try:
        checked_unit(unit)
    except SSHExecutionError:
        return None
    if not service_id or not _SERVICE_ID_RE.fullmatch(service_id):
        return None

    log_cfg = raw.get("log")
    if not isinstance(log_cfg, dict):
        log_cfg = {"source": "journal", "service": unit, "lines": 300}
    else:
        log_cfg = dict(log_cfg)
        log_cfg.setdefault("source", "journal")
        log_cfg.setdefault("service", unit)
        log_cfg.setdefault("lines", 300)

    return {
        "id": service_id,
        "name": name,
        "unit": unit,
        "description": str(raw.get("description") or "").strip(),
        "log": log_cfg,
        "restart_use_sudo": bool(raw.get("restart_use_sudo", True)),
    }


def _clean_services(values: Any) -> list[dict[str, Any]]:
    """Вернуть уникальный список корректно описанных служб."""
    if not isinstance(values, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in values:
        item = _clean_service(raw)
        if item is None or item["id"] in seen:
            continue
        seen.add(item["id"])
        result.append(item)
    return result


def service_monitor_config(config: AppConfig) -> dict[str, Any]:
    """Вернуть нормализованные глобальные настройки контроля служб."""
    raw = config.raw.get("service_monitor")
    section = dict(raw) if isinstance(raw, dict) else {}
    section.setdefault("enabled", isinstance(raw, dict) and bool(raw))
    section.setdefault("workers", 8)
    section.setdefault("command_timeout", 45)
    section.setdefault("refresh_interval_minutes", 30)
    section.setdefault("history_retention_days", 365)
    section.setdefault("database_path", "/data/service_statuses.db")
    section["services"] = _clean_services(section.get("services", []))
    section["workers"] = max(1, min(int(section.get("workers", 8)), 64))
    section["command_timeout"] = max(1, min(int(section.get("command_timeout", 45)), 600))
    section["refresh_interval_minutes"] = max(1, min(int(section.get("refresh_interval_minutes", 30)), 1440))
    section["history_retention_days"] = max(1, min(int(section.get("history_retention_days", 365)), 3650))
    return section


def effective_lane_services(config: AppConfig, lane: dict[str, Any]) -> list[dict[str, Any]]:
    """Рассчитать независимый от оборудования список служб одной полосы."""
    section = service_monitor_config(config)
    if not section["enabled"]:
        return []
    services = list(section["services"])
    override = lane.get("service_monitor")
    if override is False or (isinstance(override, dict) and override.get("enabled") is False):
        return []
    if not isinstance(override, dict):
        return services

    if "services" in override:
        services = _clean_services(override.get("services"))

    by_id = {item["id"]: item for item in services}
    order = [item["id"] for item in services]
    for item in _clean_services(override.get("add_services", [])):
        if item["id"] not in by_id:
            order.append(item["id"])
        by_id[item["id"]] = item

    excluded = {str(value).strip() for value in override.get("exclude_services", [])}
    return [by_id[item_id] for item_id in order if item_id not in excluded]


def get_lane_service(
    config: AppConfig, lane_id: str, service_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Найти полосу и службу из независимого списка контроля."""
    lane = config.get_lane(lane_id)
    for item in effective_lane_services(config, lane):
        if str(item.get("id")) == service_id:
            return lane, item
    raise KeyError(service_id)


def service_status_command(services: list[dict[str, Any]]) -> str:
    """Сформировать одну безопасную SSH-команду проверки нескольких служб."""
    units = " ".join(dict.fromkeys(checked_unit(str(item["unit"])) for item in services))
    if not units:
        return "true"
    # Четыре свойства — один снимок состояния. Порядок полей systemd не важен.
    return f"""for unit in {units}; do
    load= active= sub= enabled=
    properties=$(systemctl show --no-pager -p LoadState -p ActiveState -p SubState -p UnitFileState -- "$unit")
    while IFS='=' read -r name value; do
        case "$name" in
            LoadState) load=$value ;;
            ActiveState) active=$value ;;
            SubState) sub=$value ;;
            UnitFileState) enabled=$value ;;
        esac
    done <<END_PROPERTIES
$properties
END_PROPERTIES
    printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' {_STATUS_MARKER} "$unit" "${{load:-unknown}}" "${{active:-unknown}}" "${{sub:-unknown}}" "${{enabled:-unknown}}"
done"""


def _public_status(load_state: str, active_state: str) -> str:
    """Преобразовать systemd-состояния в компактный статус интерфейса."""
    if load_state == "not-found":
        return "not_found"
    if active_state == "active":
        return "active"
    if active_state == "failed":
        return "failed"
    if active_state in {"inactive", "activating", "deactivating", "reloading"}:
        return active_state
    return "unknown"


def parse_service_status_output(
    stdout: str,
    services: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Разобрать маркированный вывод systemctl без зависимости от локали ОС."""
    states: dict[str, tuple[str, str, str, str]] = {}
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 6 or parts[0] != _STATUS_MARKER:
            continue
        _, unit, load, active, sub, enabled = parts
        states[unit] = (load, active, sub, enabled)

    result: dict[str, dict[str, Any]] = {}
    for definition in services:
        unit = str(definition["unit"])
        load, active, sub, enabled = states.get(unit, ("", "", "", ""))
        status = _public_status(load, active)
        error = ""
        if unit not in states:
            error = "Служба отсутствует в ответе удалённой команды."
        elif status == "unknown":
            error = "Не удалось определить состояние службы через systemctl."
        result[str(definition["id"])] = {
            **definition,
            "load_state": load or "unknown",
            "active_state": active or "unknown",
            "sub_state": sub or "unknown",
            "unit_file_state": enabled or "unknown",
            "status": status,
            "error": error,
        }
    return result


def _failed_lane(lane_id: str, services: list[dict[str, Any]], error: str) -> dict[str, Any]:
    """Сохранить ошибку опроса полосы, не теряя остальные результаты."""
    return {
        "lane_id": lane_id,
        "reachable": False,
        "error": error,
        "services": {
            str(item["id"]): {
                **item,
                "load_state": "unknown",
                "active_state": "unknown",
                "sub_state": "unknown",
                "unit_file_state": "unknown",
                "status": "ssh_error",
                "error": error,
            }
            for item in services
        },
    }


def check_lane_services(config: AppConfig, lane: dict[str, Any]) -> dict[str, Any]:
    """Проверить все настроенные службы одной полосы одним SSH-подключением."""
    services = effective_lane_services(config, lane)
    lane_id = str(lane.get("id") or "")
    if not services:
        return {"lane_id": lane_id, "reachable": None, "error": "", "services": {}}

    settings = config.merged_ssh(lane)
    settings["command_timeout"] = service_monitor_config(config)["command_timeout"]
    try:
        result = SSHExecutor(settings).run(service_status_command(services), max_output_bytes=1024 * 1024)
    except SSHExecutionError as exc:
        return _failed_lane(lane_id, services, str(exc))

    parsed = parse_service_status_output(result.stdout, services)
    diagnostic = result.stderr.strip()[:4000]
    if result.exit_code != 0:
        diagnostic = diagnostic or f"systemctl завершился с кодом {result.exit_code}"
    failures = [item for item in parsed.values() if item["error"]]
    if diagnostic:
        for item in failures:
            item["error"] = diagnostic
    return {
        "lane_id": lane_id,
        "reachable": True,
        "error": diagnostic or (failures[0]["error"] if failures else ""),
        "services": parsed,
    }


def run_service_check(
    config: AppConfig,
    lane_ids: list[str] | None = None,
    *,
    progress_callback: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Параллельно проверить службы выбранных полос и вернуть общий снимок."""
    section = service_monitor_config(config)
    selected = {str(value) for value in lane_ids or []}
    lanes = [lane for lane in config.lanes if lane_ids is None or str(lane.get("id")) in selected]
    unknown = selected.difference(str(lane.get("id")) for lane in lanes)
    if unknown:
        raise ValueError(f"Неизвестные полосы: {', '.join(sorted(unknown))}")
    checked_at = local_now(config).isoformat()
    total = len(lanes)
    items: list[dict[str, Any]] = []

    if progress_callback:
        progress_callback(
            current=0,
            total=max(1, total),
            percent=0,
            stage="ssh",
            message="Подготовка проверки служб",
        )

    with ThreadPoolExecutor(max_workers=min(section["workers"], max(1, total))) as executor:
        futures = {executor.submit(check_lane_services, config, lane): lane for lane in lanes}
        for completed, future in enumerate(as_completed(futures), start=1):
            lane = futures[future]
            lane_id = str(lane.get("id"))
            try:
                item = future.result()
            except Exception as exc:  # noqa: BLE001 — ошибка одной полосы не отменяет опрос других
                _LOG.exception("Ошибка проверки служб полосы %s", lane_id)
                item = _failed_lane(lane_id, effective_lane_services(config, lane), str(exc))
            items.append(item)
            outcome = "ошибка проверки" if item.get("error") else "статусы служб получены"
            if progress_callback:
                progress_callback(
                    current=completed,
                    total=max(1, total),
                    percent=completed * 88.0 / max(1, total),
                    stage="ssh",
                    lane_id=str(lane.get("id") or ""),
                    message=f"Полоса {lane_id}: {outcome}",
                )

    order = {str(lane.get("id")): index for index, lane in enumerate(lanes)}
    items.sort(key=lambda item: order.get(str(item.get("lane_id")), 99999))
    return {
        "checked_at": checked_at,
        "items": items,
    }
