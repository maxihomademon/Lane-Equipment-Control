"""Загрузка, нормализация и проверка YAML-конфигурации."""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_SERVICE_RE = re.compile(r"^(?!-)[A-Za-z0-9_.@:-]+$")


_BUILD_VERSION = (Path(__file__).resolve().parents[1] / "BUILD_VERSION").read_text(encoding="utf-8").strip()


class ConfigurationError(RuntimeError):
    """Ошибка структуры или значений config.yml."""

    pass


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


@dataclass(frozen=True)
class AppConfig:
    """Проверенная конфигурация приложения с удобными методами доступа."""

    raw: dict[str, Any]
    path: Path

    @property
    def title(self) -> str:
        return str(self.raw.get("app", {}).get("title", "Статистика и управление сервисами полос"))

    @property
    def version(self) -> str:
        return _BUILD_VERSION

    @property
    def users(self) -> list[dict[str, str]]:
        users = self.raw.get("auth", {}).get("users", [])
        return users if isinstance(users, list) else []

    @property
    def ssh_defaults(self) -> dict[str, Any]:
        defaults = self.raw.get("ssh_defaults", {})
        return defaults if isinstance(defaults, dict) else {}

    @property
    def equipment_defaults(self) -> list[dict[str, Any]]:
        defaults = self.raw.get("equipment_defaults", [])
        return defaults if isinstance(defaults, list) else []

    @property
    def antenna_report_defaults(self) -> dict[str, Any]:
        defaults = self.raw.get("antenna_report_defaults", {})
        return defaults if isinstance(defaults, dict) else {}

    @property
    def package_versions(self) -> dict[str, Any]:
        value = self.raw.get("package_versions", {})
        return value if isinstance(value, dict) else {}

    @property
    def lanes(self) -> list[dict[str, Any]]:
        raw_lanes = self.raw.get("lanes", [])
        if not isinstance(raw_lanes, list):
            return []

        resolved: list[dict[str, Any]] = []
        for raw_lane in raw_lanes:
            lane = copy.deepcopy(raw_lane)
            if "equipment" not in lane and self.equipment_defaults:
                lane["equipment"] = copy.deepcopy(self.equipment_defaults)
            if self.antenna_report_defaults:
                own_report = lane.get("antenna_report")
                if own_report is False:
                    lane.pop("antenna_report", None)
                elif isinstance(own_report, dict):
                    lane["antenna_report"] = _deep_merge(self.antenna_report_defaults, own_report)
                elif own_report is None:
                    lane["antenna_report"] = copy.deepcopy(self.antenna_report_defaults)
            resolved.append(lane)
        return resolved

    def get_lane(self, lane_id: str) -> dict[str, Any]:
        for lane in self.lanes:
            if str(lane.get("id")) == lane_id:
                return lane
        raise KeyError(lane_id)

    def get_equipment(self, lane_id: str, equipment_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        lane = self.get_lane(lane_id)
        equipment = lane.get("equipment", [])
        if not isinstance(equipment, list):
            raise KeyError(equipment_id)
        for item in equipment:
            if str(item.get("id")) == equipment_id:
                return lane, item
        raise KeyError(equipment_id)

    def merged_ssh(self, lane: dict[str, Any], equipment: dict[str, Any] | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {}
        result.update(self.ssh_defaults)
        if isinstance(lane.get("ssh"), dict):
            result.update(lane["ssh"])
        if equipment and isinstance(equipment.get("ssh"), dict):
            result.update(equipment["ssh"])
        return result


def local_now(config: AppConfig) -> datetime:
    """Вернуть локальное время в часовом поясе отчётов без смещения для SQLite."""
    zone = (config.raw.get("statistics") or {}).get("timezone", "Europe/Moscow")
    try:
        tz = ZoneInfo(str(zone))
    except (ValueError, ZoneInfoNotFoundError):
        tz = ZoneInfo("UTC")
    return datetime.now(tz).replace(tzinfo=None)


def _booleans(section: dict, label: str, *keys: str) -> None:
    for key in keys:
        if key in section and not isinstance(section[key], bool):
            raise ConfigurationError(f"{label}.{key} должен быть true или false без кавычек.")


def _positive(section: dict, label: str, key: str, maximum: int | None = None) -> None:
    if key not in section:
        return
    value = section[key]
    if not re.fullmatch(r"[0-9]{1,10}", str(value)) or int(value) < 1 or (maximum and int(value) > maximum):
        upper = f" до {maximum}" if maximum else ""
        raise ConfigurationError(f"{label}.{key} должен быть целым числом от 1{upper}.")


def _validate_ssh(cfg: Any, label: str) -> None:
    if not isinstance(cfg, dict):
        raise ConfigurationError(f"{label} должен быть YAML-объектом.")
    _booleans(cfg, label, "strict_host_key_checking")
    _positive(cfg, label, "port", 65535)
    for key in ("connect_timeout", "command_timeout", "max_output_bytes"):
        _positive(cfg, label, key)
    for key in ("host", "user", "known_hosts", "key_path"):
        if key in cfg and (not isinstance(cfg[key], str) or not cfg[key].strip()):
            raise ConfigurationError(f"В {label} пустое или недопустимое поле {key}.")


def _validate_log(item: dict, label: str, default_source: str) -> None:
    _booleans(item, label, "restart_use_sudo")
    if "log" not in item:
        return
    log = item["log"]
    if not isinstance(log, dict):
        raise ConfigurationError(f"{label}.log должен быть YAML-объектом.")
    _booleans(log, label + ".log", "use_sudo")
    _positive(log, label + ".log", "lines", 5000)
    source = log.get("source", default_source)
    if source == "file":
        if not str(log.get("path", "")).startswith("/"):
            raise ConfigurationError(f"{label}.log.path должен быть абсолютным путём.")
    elif source == "journal":
        unit = log.get("service") or item.get("unit") or item.get("service")
        if not unit or not _SERVICE_RE.fullmatch(str(unit)):
            raise ConfigurationError(f"{label}.log требует допустимое имя службы.")
    else:
        raise ConfigurationError(f"{label}.log.source должен быть file или journal.")


def _validate_equipment(equipment: list[Any], lane_label: str) -> None:
    equipment_ids: set[str] = set()
    for item in equipment:
        if not isinstance(item, dict):
            raise ConfigurationError(f"Элемент equipment {lane_label} должен быть YAML-объектом.")
        item_id = str(item.get("id", ""))
        if not _ID_RE.fullmatch(item_id):
            raise ConfigurationError(f"Недопустимый id оборудования: {item_id!r}")
        if item_id in equipment_ids:
            raise ConfigurationError(f"Повторяющийся id оборудования {item_id} {lane_label}")
        equipment_ids.add(item_id)

        service = item.get("service")
        if service and not _SERVICE_RE.fullmatch(str(service)):
            raise ConfigurationError(f"Недопустимое имя службы: {service!r}")

        label = f"{lane_label}, оборудование {item_id}"
        _validate_log(item, label, "file")
        if "ssh" in item:
            _validate_ssh(item["ssh"], label + ".ssh")
        web = item.get("web")
        if web is not None:
            if not isinstance(web, dict) or web.get("scheme", "http") not in ("http", "https"):
                raise ConfigurationError(f"{label}.web должен содержать HTTP или HTTPS.")
            _booleans(web, label + ".web", "use_lane_ssh_host")
            _positive(web, label + ".web", "port", 65535)
            if not web.get("host") and not web.get("use_lane_ssh_host"):
                raise ConfigurationError(f"{label}.web требует host или use_lane_ssh_host.")
        if not (web or service or item.get("log")):
            raise ConfigurationError(f"{label} требует web, service или log.")


def _validate_report(report: Any, label: str) -> None:
    if report is None or report is False:
        return
    if not isinstance(report, dict):
        raise ConfigurationError(f"{label} должен быть YAML-объектом.")
    log_cfg = report.get("log", {})
    if not isinstance(log_cfg, dict):
        raise ConfigurationError(f"{label}.log должен быть YAML-объектом.")
    if "ssh" in report:
        _validate_ssh(report["ssh"], label + ".ssh")
    _booleans(log_cfg, label + ".log", "use_sudo")
    for option in ("time_delta_minutes", "max_output_bytes", "command_timeout"):
        _positive(report, label, option)
    if "path" in log_cfg and not str(log_cfg["path"]).startswith("/"):
        raise ConfigurationError(f"{label}.log.path должен быть абсолютным путём.")
    directory = str(log_cfg.get("directory", "")).strip()
    filename_pattern = str(log_cfg.get("filename_pattern", "")).strip()
    if directory or filename_pattern:
        if not directory.startswith("/"):
            raise ConfigurationError(f"{label}.log.directory должен быть абсолютным путём: {directory!r}")
        if not filename_pattern:
            raise ConfigurationError(f"Для {label}.log должен быть задан filename_pattern.")
        if "/" in filename_pattern or "\x00" in filename_pattern:
            raise ConfigurationError(
                f"{label}.log.filename_pattern должен быть шаблоном имени файла без каталога."
            )

    paths = log_cfg.get("paths", [])
    if not isinstance(paths, list):
        raise ConfigurationError(f"{label}.log.paths должен быть списком.")
    for path in paths:
        if not str(path).startswith("/"):
            raise ConfigurationError(f"Путь к логу отчёта должен быть абсолютным: {path!r}")

    if not directory and not paths and not log_cfg.get("path"):
        raise ConfigurationError(f"Для {label}.log задайте directory + filename_pattern либо paths.")


def _validate_service_list(values: Any, label: str) -> None:
    """Проверить отдельный список systemd-служб."""
    if not isinstance(values, list):
        raise ConfigurationError(f"{label} должен быть списком.")
    ids: set[str] = set()
    for index, raw in enumerate(values, start=1):
        if isinstance(raw, str):
            service_id = raw.removesuffix(".service")
            unit = raw
        elif isinstance(raw, dict):
            unit = str(raw.get("unit") or raw.get("service") or "").strip()
            service_id = str(raw.get("id") or unit.removesuffix(".service")).strip()
        else:
            raise ConfigurationError(f"{label}[{index}] должен быть строкой или YAML-объектом.")
        if not _ID_RE.fullmatch(service_id):
            raise ConfigurationError(f"Недопустимый id службы в {label}: {service_id!r}")
        if not _SERVICE_RE.fullmatch(unit):
            raise ConfigurationError(f"Недопустимое имя systemd-службы в {label}: {unit!r}")
        if service_id in ids:
            raise ConfigurationError(f"Повторяющийся id службы {service_id} в {label}")
        ids.add(service_id)
        if isinstance(raw, dict):
            _validate_log(raw, f"{label}[{index}]", "journal")


def _validate_service_monitor(cfg: Any, label: str) -> None:
    """Проверить настройки независимого контроля служб."""
    if cfg is None or cfg is False:
        return
    if not isinstance(cfg, dict):
        raise ConfigurationError(f"{label} должен быть YAML-объектом.")
    if "services" in cfg:
        _validate_service_list(cfg.get("services"), f"{label}.services")
    if "add_services" in cfg:
        _validate_service_list(cfg.get("add_services"), f"{label}.add_services")
    if "exclude_services" in cfg and not isinstance(cfg.get("exclude_services"), list):
        raise ConfigurationError(f"{label}.exclude_services должен быть списком.")
    _booleans(cfg, label, "enabled")
    _positive(cfg, label, "workers", 64)
    for key in ("command_timeout", "refresh_interval_minutes", "history_retention_days"):
        _positive(cfg, label, key)
    if "database_path" in cfg and not str(cfg["database_path"]).startswith("/"):
        raise ConfigurationError(f"{label}.database_path должен быть абсолютным путём.")


def _validate_package_versions(cfg: Any, label: str) -> None:
    if cfg is None or cfg is False:
        return
    if not isinstance(cfg, dict):
        raise ConfigurationError(f"{label} должен быть YAML-объектом.")
    _booleans(cfg, label, "enabled")
    _positive(cfg, label, "workers", 64)
    for key in ("command_timeout", "max_output_bytes", "refresh_interval_minutes", "history_retention_days"):
        _positive(cfg, label, key)
    if "cache_path" in cfg and not str(cfg.get("cache_path", "")).startswith("/"):
        raise ConfigurationError(f"{label}.cache_path должен быть абсолютным путём.")
    for list_key in ("packages", "add_packages", "exclude_packages"):
        if list_key not in cfg:
            continue
        values = cfg[list_key]
        if not isinstance(values, list):
            raise ConfigurationError(f"{label}.{list_key} должен быть списком.")
        for package in values:
            value = str(package).strip()
            if not value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._:-]*", value):
                raise ConfigurationError(f"{label}.{list_key} содержит недопустимое имя пакета: {package!r}")


def _validate_mariadb(cfg: Any, label: str) -> None:
    if cfg is None or cfg is False:
        return
    if not isinstance(cfg, dict):
        raise ConfigurationError(f"{label} должен быть YAML-объектом.")
    _booleans(cfg, label, "enabled", "required", "host_from_lane_ssh")
    _positive(cfg, label, "port", 65535)
    for key in ("connect_timeout", "read_timeout", "write_timeout", "batch_size"):
        _positive(cfg, label, key)
    photos = cfg.get("photos", {})
    if photos is not False:
        if not isinstance(photos, dict):
            raise ConfigurationError(f"{label}.photos должен быть YAML-объектом.")
        _booleans(photos, label + ".photos", "enabled", "allow_count_only")
        if not re.fullmatch("[a-zA-Z0-9_]+", str(photos.get("table", "photos"))):
            raise ConfigurationError(f"{label}.photos.table содержит недопустимые символы.")
        columns = photos.get("match_columns", {})
        if not isinstance(columns, dict) or any(not isinstance(v, list) or not v for v in columns.values()):
            raise ConfigurationError(f"{label}.photos.match_columns должен содержать списки имён полей.")
    for key in ("database", "table"):
        if key in cfg and not re.fullmatch(r"[A-Za-z0-9_]+", str(cfg[key])):
            raise ConfigurationError(f"{label}.{key} содержит недопустимые символы.")


def _validate(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise ConfigurationError("Корень config.yml должен быть объектом YAML.")

    for key in ("app", "auth"):
        if not isinstance(config.get(key, {}), dict):
            raise ConfigurationError(f"{key} должен быть YAML-объектом.")
    _validate_ssh(config.get("ssh_defaults", {}), "ssh_defaults")
    stats = config.get("statistics", {})
    if not isinstance(stats, dict):
        raise ConfigurationError("statistics должен быть YAML-объектом.")
    if isinstance(stats, dict):
        _booleans(stats, "statistics", "enabled", "full_archive_backfill")
        try:
            ZoneInfo(str(stats.get("timezone", "Europe/Moscow")))
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ConfigurationError("Неизвестный часовой пояс statistics.timezone.") from exc
        loops = stats.get("loop_analysis", {})
        if not isinstance(loops, dict):
            raise ConfigurationError("statistics.loop_analysis должен быть YAML-объектом.")
        _booleans(loops, "statistics.loop_analysis", "enabled")
        db_path = str(stats.get("database_path", "/data/statistics.db"))
        if not db_path.startswith("/"):
            raise ConfigurationError("statistics.database_path должен быть абсолютным путём.")
        for key in (
            "refresh_interval_minutes",
            "retention_days",
            "startup_rescan_days",
            "backfill_chunk_days",
            "backfill_command_timeout",
            "backfill_max_output_bytes",
            "refresh_overlap_hours",
            "command_timeout",
        ):
            _positive(stats, "statistics", key)

    _validate_mariadb(config.get("mariadb_defaults"), "mariadb_defaults")
    _validate_package_versions(config.get("package_versions"), "package_versions")
    _validate_service_monitor(config.get("service_monitor"), "service_monitor")

    users = config.get("auth", {}).get("users", [])
    if not isinstance(users, list) or not users:
        raise ConfigurationError("В config.yml должен быть хотя бы один пользователь auth.users.")
    names = set()
    for user in users:
        if not isinstance(user, dict) or not user.get("username") or not user.get("password_hash"):
            raise ConfigurationError("У каждого пользователя должны быть username и password_hash.")

        name = str(user["username"]).strip()
        if not name or name in names or name != str(user["username"]):
            raise ConfigurationError("Пустое, повторяющееся или некорректное имя пользователя.")
        names.add(name)
        if user["password_hash"] == "__SET_PASSWORD_HASH__":
            raise ConfigurationError("Задайте пароль через scripts/init_config.py.")

    defaults = config.get("equipment_defaults", [])
    if defaults:
        if not isinstance(defaults, list):
            raise ConfigurationError("equipment_defaults должен быть списком.")
        _validate_equipment(defaults, "в equipment_defaults")

    _validate_report(config.get("antenna_report_defaults"), "antenna_report_defaults")

    lanes = config.get("lanes", [])
    if not isinstance(lanes, list) or not lanes:
        raise ConfigurationError("Параметр lanes должен быть непустым списком.")

    lane_ids: set[str] = set()
    for lane in lanes:
        if not isinstance(lane, dict):
            raise ConfigurationError("Каждая полоса должна быть YAML-объектом.")
        lane_id = str(lane.get("id", ""))
        if not _ID_RE.fullmatch(lane_id) or lane_id in {"all", "__empty__", "__nonempty__", ".", ".."}:
            raise ConfigurationError(f"Недопустимый id полосы: {lane_id!r}")
        if lane_id in lane_ids:
            raise ConfigurationError(f"Повторяющийся id полосы: {lane_id}")
        lane_ids.add(lane_id)
        ssh = lane.get("ssh", {})
        _validate_ssh(ssh, f"Полоса {lane_id}.ssh")
        if not ssh.get("host", config.get("ssh_defaults", {}).get("host")):
            raise ConfigurationError(f"Не задан ssh.host для полосы {lane_id}.")

        _validate_service_monitor(lane.get("service_monitor"), f"service_monitor полосы {lane_id}")

        equipment = lane.get("equipment")
        if equipment is not None:
            if not isinstance(equipment, list):
                raise ConfigurationError(f"equipment полосы {lane_id} должен быть списком.")
            _validate_equipment(equipment, f"в полосе {lane_id}")
        elif not defaults:
            raise ConfigurationError(
                f"Для полосы {lane_id} не задан equipment и отсутствует equipment_defaults."
            )

        report = lane.get("antenna_report")
        if isinstance(report, dict) and isinstance(config.get("antenna_report_defaults"), dict):
            report = _deep_merge(config["antenna_report_defaults"], report)
        _validate_report(report, f"antenna_report полосы {lane_id}")
        _validate_mariadb(lane.get("mariadb"), f"mariadb полосы {lane_id}")
        _validate_package_versions(lane.get("package_versions"), f"package_versions полосы {lane_id}")


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node)
            if not isinstance(key, (str, int, float)):
                raise ConfigurationError(f"Некорректный ключ YAML в строке {key_node.start_mark.line + 1}.")
            if key in seen:
                raise ConfigurationError(f"Повторный ключ YAML в строке {key_node.start_mark.line + 1}.")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_config(path: Path | None = None) -> AppConfig:
    """Проверить YAML по единым правилам для приложения и командной строки."""
    if path is None:
        path = Path(os.getenv("CONFIG_PATH", str(Path(__file__).resolve().parents[1] / "config/config.yml")))
    try:
        with path.open(encoding="utf-8") as file:
            raw = yaml.load(file, Loader=_UniqueLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = f" в строке {mark.line + 1}" if mark else ""
        raise ConfigurationError(f"Ошибка YAML{line} в {path}.") from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"Не удалось прочитать конфигурацию {path}: {exc}") from exc
    _validate(raw)
    return AppConfig(raw=raw, path=path)
