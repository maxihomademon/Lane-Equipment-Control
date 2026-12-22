"""Проверка установленных версий пакетов на контроллерах полос."""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .config_loader import AppConfig, local_now
from .errors import SSHExecutionError
from .package_version_store import history_database_path, lane_package_current
from .ssh_client import SSHExecutor
from .statistics_metrics import add_percentages

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:-]*$")
_CACHE_VERSION = 1


def _clean_packages(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        package = str(raw).strip()
        if not package or package in seen or not _PACKAGE_RE.fullmatch(package):
            continue
        seen.add(package)
        result.append(package)
    return result


def package_versions_config(config: AppConfig) -> dict[str, Any]:
    """Вернуть проверенные настройки проверки пакетов."""
    raw = config.raw.get("package_versions")
    section = dict(raw) if isinstance(raw, dict) else {}
    section.setdefault("enabled", isinstance(raw, dict) and bool(raw))
    section.setdefault("workers", 10)
    section.setdefault("command_timeout", 45)
    section.setdefault("max_output_bytes", 2 * 1024 * 1024)
    section.setdefault("cache_path", "/data/package_versions.json")
    section.setdefault("history_db_path", "/data/package_versions.db")
    section.setdefault("refresh_interval_minutes", 30)
    section.setdefault("history_retention_days", 365)
    section["packages"] = _clean_packages(section.get("packages", []))
    section["workers"] = max(1, min(int(section.get("workers", 10)), 64))
    section["command_timeout"] = max(1, int(section.get("command_timeout", 45)))
    section["max_output_bytes"] = max(
        4096,
        min(int(section.get("max_output_bytes", 2 * 1024 * 1024)), 64 * 1024 * 1024),
    )
    section["refresh_interval_minutes"] = max(1, min(int(section.get("refresh_interval_minutes", 30)), 1440))
    section["history_retention_days"] = max(1, min(int(section.get("history_retention_days", 365)), 3650))
    return section


def effective_lane_packages(config: AppConfig, lane: dict[str, Any]) -> list[str]:
    """Рассчитать итоговый список пакетов конкретной полосы."""
    global_cfg = package_versions_config(config)
    packages = list(global_cfg["packages"])
    override = lane.get("package_versions")
    if override is False or (isinstance(override, dict) and override.get("enabled") is False):
        return []
    if not isinstance(override, dict):
        return packages
    if "packages" in override:
        packages = _clean_packages(override.get("packages"))
    for package in _clean_packages(override.get("add_packages", [])):
        if package not in packages:
            packages.append(package)
    excluded = set(_clean_packages(override.get("exclude_packages", [])))
    return [package for package in packages if package not in excluded]


def configured_packages(config: AppConfig) -> list[str]:
    """Вернуть объединённый список настраиваемых пакетов."""
    result: list[str] = []
    seen: set[str] = set()
    for package in package_versions_config(config)["packages"]:
        if package not in seen:
            seen.add(package)
            result.append(package)
    for lane in config.lanes:
        for package in effective_lane_packages(config, lane):
            if package not in seen:
                seen.add(package)
                result.append(package)
    return result


def cache_path(config: AppConfig) -> Path:
    """Определить путь хранения последнего результата проверки."""
    override = os.getenv("PACKAGE_VERSION_CACHE_PATH", "").strip()
    return Path(override or str(package_versions_config(config)["cache_path"]))


def package_command(packages: list[str]) -> str:
    """Сформировать удалённую команду определения версий пакетов."""
    if any(not _PACKAGE_RE.fullmatch(package) for package in packages):
        raise ValueError("Недопустимое имя пакета.")
    quoted = " ".join(shlex.quote(package) for package in packages)
    return rf"""if command -v dpkg-query >/dev/null 2>&1; then pm=dpkg
elif command -v rpm >/dev/null 2>&1; then pm=rpm
else pm=none; fi
for pkg in {quoted}; do
    status=unknown
    version=-
    if [ "$pm" = dpkg ]; then
        if data=$(dpkg-query -W -f='${{db:Status-Status}} ${{Version}}' -- "$pkg" 2>/dev/null); then
            case "$data" in
                "installed "*) status=installed; version=${{data#* }} ;;
                *) status=not_installed ;;
            esac
        elif [ "$?" = 1 ]; then
            status=not_installed
        fi
    elif [ "$pm" = rpm ]; then
        if data=$(rpm -q --qf '%{{EPOCHNUM}}:%{{VERSION}}-%{{RELEASE}}.%{{ARCH}}' -- "$pkg" 2>/dev/null); then
            status=installed
            version=$data
        elif [ "$?" = 1 ]; then
            status=not_installed
        fi
    else
        status=unsupported
    fi
    printf '%s\t%s\t%s\n' "$pkg" "$status" "$version"
done"""


def _base_package_map(packages: list[str], allowed: set[str]) -> dict[str, dict[str, str | None]]:
    return {
        package: {
            "status": "unknown" if package in allowed else "not_applicable",
            "version": None,
        }
        for package in packages
    }


def check_lane_packages(
    config: AppConfig,
    lane: dict[str, Any],
    requested_packages: list[str],
) -> dict[str, Any]:
    """Проверить выбранные пакеты на одной полосе."""
    section = package_versions_config(config)
    lane_packages = effective_lane_packages(config, lane)
    allowed = set(lane_packages)
    packages_to_check = [package for package in requested_packages if package in allowed]
    ssh = config.merged_ssh(lane)
    ssh["command_timeout"] = int(section["command_timeout"])
    lane_id = str(lane.get("id", ""))
    result: dict[str, Any] = {
        "lane_id": lane_id,
        "lane_name": str(lane.get("name", lane_id)),
        "host": str(ssh.get("host", "")),
        "user": str(ssh.get("user", "support")),
        "port": ssh.get("port", 22),
        "reachable": False,
        "error": None,
        "packages": _base_package_map(requested_packages, allowed),
    }
    if not packages_to_check:
        result["reachable"] = None
        return result

    try:
        ssh_result = SSHExecutor(ssh).run(
            package_command(packages_to_check),
            max_output_bytes=int(section["max_output_bytes"]),
        )
    except SSHExecutionError as exc:
        result["error"] = str(exc)
        return result

    result["reachable"] = True
    if ssh_result.exit_code != 0:
        error = ssh_result.stderr.strip()[:4000] or f"Ошибка проверки пакетов (код {ssh_result.exit_code})."
        result["error"] = error
        for package in packages_to_check:
            result["packages"][package]["error"] = error
        return result

    for line in ssh_result.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        package, status, version = parts
        if package not in result["packages"] or package not in allowed:
            continue
        if status not in {"installed", "not_installed", "unsupported"}:
            continue
        if status == "installed" and version in {"", "-"}:
            continue
        result["packages"][package] = {
            "status": status,
            "version": None if version in {"", "-"} else version,
        }
    for package in packages_to_check:
        if result["packages"][package]["status"] == "unknown":
            error = "Не удалось получить ответ пакетного менеджера."
            result["packages"][package]["error"] = error
            result["error"] = error
    return result


def run_package_check(
    config: AppConfig,
    lane_ids: list[str],
    package_names: list[str],
    progress_callback: Callable[..., None] | None = None,
) -> dict[str, Any]:
    """Параллельно проверить пакеты на выбранных полосах."""
    section = package_versions_config(config)
    if not section.get("enabled", True):
        raise ValueError("Проверка версий пакетов отключена в config.yml.")

    lane_by_id = {str(lane.get("id")): lane for lane in config.lanes}
    requested_lane_ids = list(dict.fromkeys(str(value).strip() for value in lane_ids if str(value).strip()))
    unknown_lanes = [lane_id for lane_id in requested_lane_ids if lane_id not in lane_by_id]
    if unknown_lanes:
        raise ValueError(f"Неизвестные полосы: {', '.join(unknown_lanes)}")
    if not requested_lane_ids:
        raise ValueError("Не выбрана ни одна полоса.")

    known_packages = configured_packages(config)
    known_set = set(known_packages)
    requested_packages = list(
        dict.fromkeys(str(value).strip() for value in package_names if str(value).strip())
    )
    unknown_packages = [package for package in requested_packages if package not in known_set]
    if unknown_packages:
        raise ValueError(f"Неизвестные пакеты: {', '.join(unknown_packages)}")
    if not requested_packages:
        raise ValueError("Не выбран ни один пакет.")

    checked_at = local_now(config).isoformat()
    items_by_lane: dict[str, dict[str, Any]] = {}
    selected_lanes = [lane_by_id[lane_id] for lane_id in requested_lane_ids]
    if progress_callback:
        progress_callback(
            current=0,
            total=len(selected_lanes),
            stage="ssh",
            message="Подключение к полосам",
        )
    with ThreadPoolExecutor(max_workers=min(int(section["workers"]), len(selected_lanes))) as executor:
        futures = {
            executor.submit(check_lane_packages, config, lane, requested_packages): str(lane.get("id"))
            for lane in selected_lanes
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            lane_id = futures[future]
            try:
                items_by_lane[lane_id] = future.result()
            except Exception as exc:  # noqa: BLE001
                lane = lane_by_id[lane_id]
                ssh = config.merged_ssh(lane)
                items_by_lane[lane_id] = {
                    "lane_id": lane_id,
                    "lane_name": str(lane.get("name", lane_id)),
                    "host": str(ssh.get("host", "")),
                    "user": str(ssh.get("user", "support")),
                    "port": ssh.get("port", 22),
                    "reachable": False,
                    "error": str(exc),
                    "packages": _base_package_map(
                        requested_packages, set(effective_lane_packages(config, lane))
                    ),
                }
            if progress_callback:
                progress_callback(
                    current=completed,
                    total=len(selected_lanes),
                    lane_id=lane_id,
                    stage="ssh",
                    message=f"Проверена полоса {lane_id}",
                )

    return {
        "schema_version": _CACHE_VERSION,
        "checked_at": checked_at,
        "lane_ids": requested_lane_ids,
        "packages": requested_packages,
        "items": [items_by_lane[lane_id] for lane_id in requested_lane_ids],
    }


def save_package_results(config: AppConfig, payload: dict[str, Any]) -> Path:
    """Атомарно сохранить последний результат проверки."""
    path = cache_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Плановый сбор и запрос оператора могут выполняться одновременно.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".package-") as directory:
        temporary = Path(directory) / path.name
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)
    return path


def _current_results(config: AppConfig, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Собрать согласованную сводку из всех актуальных строк SQLite."""
    packages = configured_packages(config)
    by_lane: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        by_lane.setdefault(row["lane_id"], {})[row["package_name"]] = row
    items: list[dict[str, Any]] = []
    for lane in config.lanes:
        lane_id = str(lane["id"])
        allowed = set(effective_lane_packages(config, lane))
        current = {
            name: row
            for name, row in by_lane.get(lane_id, {}).items()
            if name in allowed and row["status"] != "not_applicable"
        }
        if not current:
            continue
        latest = max(current.values(), key=lambda row: row["checked_at"])
        info = _base_package_map(packages, allowed)
        for name, row in current.items():
            info[name] = {
                "status": row["status"],
                "version": row["version"] or None,
                "checked_at": row["checked_at"],
                "error": row["error"] or None,
            }
        ssh = config.merged_ssh(lane)
        items.append(
            {
                "lane_id": lane_id,
                "lane_name": str(lane.get("name", lane_id)),
                "host": str(ssh.get("host", "")),
                "user": str(ssh.get("user", "support")),
                "port": ssh.get("port", 22),
                "checked_at": latest["checked_at"],
                "reachable": bool(latest["reachable"]),
                "error": next(
                    (
                        row["error"]
                        for row in current.values()
                        if row["checked_at"] == latest["checked_at"] and row["error"]
                    ),
                    None,
                ),
                "packages": info,
            }
        )
    if not items:
        return None
    return {
        "schema_version": _CACHE_VERSION,
        "checked_at": max(item["checked_at"] for item in items),
        "lane_ids": [item["lane_id"] for item in items],
        "packages": packages,
        "items": items,
    }


def load_package_results(config: AppConfig) -> dict[str, Any] | None:
    """Загрузить текущие версии всех полос либо JSON прежней установки."""
    db = history_database_path(config)
    if db.exists():
        return _current_results(config, lane_package_current(db))
    path = cache_path(config)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != _CACHE_VERSION:
        return None
    if not isinstance(payload.get("items"), list) or not isinstance(payload.get("packages"), list):
        return None
    return payload


def summarize_package_results(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Сгруппировать полосы по версиям каждого пакета."""
    if not payload:
        values = add_percentages(
            {
                "total": 0,
                "lanes": 0,
                "reachable": 0,
                "errors": 0,
                "installed": 0,
                "missing": 0,
                "unsupported": 0,
            }
        )
        return {"checked_at": None, **values, "packages": []}
    items = payload.get("items", [])
    package_names = payload.get("packages", [])
    installed = missing = unsupported = errors = reachable = 0
    package_summary: list[dict[str, Any]] = []
    for item in items:
        if item.get("reachable"):
            reachable += 1
        if item.get("error"):
            errors += 1
        for info in item.get("packages", {}).values():
            status = info.get("status")
            if status == "installed":
                installed += 1
            elif status == "not_installed":
                missing += 1
            elif status == "unsupported":
                unsupported += 1
    for package in package_names:
        versions: dict[str, int] = {}
        package_missing = 0
        package_errors = 0
        package_total_lanes = 0
        for item in items:
            info = item.get("packages", {}).get(package, {})
            if info.get("status") == "not_applicable":
                continue
            package_total_lanes += 1
            if info.get("error") or (
                item.get("error") and not item.get("reachable") and "checked_at" not in info
            ):
                package_errors += 1
            if info.get("status") == "installed":
                version = str(info.get("version") or "не указана")
                versions[version] = versions.get(version, 0) + 1
            elif info.get("status") == "not_installed":
                package_missing += 1
        package_summary.append(
            {
                "name": package,
                "versions": versions,
                "version_metrics": {
                    version: f"{count} ({(count * 100.0 / package_total_lanes if package_total_lanes else 0.0):.2f}%)"
                    for version, count in versions.items()
                },
                "version_count": len(versions),
                "total": package_total_lanes,
                "missing": package_missing,
                "missing_pct": round(package_missing * 100.0 / package_total_lanes, 2)
                if package_total_lanes
                else 0.0,
                "errors": package_errors,
                "errors_pct": round(package_errors * 100.0 / package_total_lanes, 2)
                if package_total_lanes
                else 0.0,
            }
        )
    lane_metrics = add_percentages(
        {
            "total": len(items),
            "lanes": len(items),
            "reachable": reachable,
            "errors": errors,
        }
    )
    package_total = max(0, installed + missing + unsupported)
    package_metrics = add_percentages(
        {
            "total": package_total,
            "installed": installed,
            "missing": missing,
            "unsupported": unsupported,
        }
    )
    return {
        "checked_at": payload.get("checked_at"),
        **lane_metrics,
        "installed": package_metrics["installed"],
        "installed_pct": package_metrics["installed_pct"],
        "missing": package_metrics["missing"],
        "missing_pct": package_metrics["missing_pct"],
        "unsupported": package_metrics["unsupported"],
        "unsupported_pct": package_metrics["unsupported_pct"],
        "packages": package_summary,
    }
