#!/usr/bin/env python3
"""Проверка тем же загрузчиком, который используют веб-сервис и сборщики."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config_loader import AppConfig, ConfigurationError, load_config
from app.service_statuses import effective_lane_services


def check_ssh(config: AppConfig, directory: Path) -> None:
    """Проверить комплект ключей стандартной поставки без подключения к сети."""
    from paramiko import HostKeys, PKey

    try:
        PKey.from_path(directory / "id_rsa")
    except Exception as exc:
        raise ConfigurationError("Не удалось открыть ssh/id_rsa без запроса пароля.") from exc
    trusted = HostKeys()
    if (directory / "known_hosts").is_file():
        try:
            trusted.load(str(directory / "known_hosts"))
        except Exception as exc:
            raise ConfigurationError("Не удалось прочитать ssh/known_hosts.") from exc
    missing = set()
    for lane in config.lanes:
        targets = [config.merged_ssh(lane)]
        targets.extend(config.merged_ssh(lane, eq) for eq in lane.get("equipment", []) if eq.get("ssh"))
        if isinstance(lane.get("antenna_report"), dict):
            targets.append(config.merged_ssh(lane, lane["antenna_report"]))
        for settings in targets:
            for field, name in (("key_path", "id_rsa"), ("known_hosts", "known_hosts")):
                path = f"/home/app/.ssh/{name}"
                if settings.get(field, path) != path:
                    raise ConfigurationError(f"В Docker для {field} укажите {path}.")
            if not settings.get("strict_host_key_checking", True):
                continue
            host = settings["host"].strip()
            port = int(settings.get("port", 22))
            key = host if port == 22 else f"[{host}]:{port}"
            if not trusted.lookup(key):
                missing.add(str(lane["id"]))
    if missing:
        raise ConfigurationError("Нет записи в ssh/known_hosts для полос " + ", ".join(sorted(missing)))


def main() -> int:
    """Показать итог проверки без вывода секретов и адресов."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", type=Path)
    parser.add_argument("--ssh-dir", type=Path, help="Проверить ключ и доверенные адреса для Docker")
    parser.add_argument("--expect-version", help="Проверить версию образа")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        if args.expect_version and config.version != args.expect_version:
            raise ConfigurationError("Версия образа не совпадает с запрошенной.")
        if args.ssh_dir:
            check_ssh(config, args.ssh_dir)
    except ConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    lanes = config.lanes
    equipment = [item for lane in lanes for item in lane.get("equipment", [])]
    print(
        f"OK: {config.version}, полос={len(lanes)}, устройств={len(equipment)}, "
        f"служб оборудования={sum(bool(x.get('service')) for x in equipment)}, "
        f"отчётов={sum(isinstance(x.get('antenna_report'), dict) for x in lanes)}, "
        f"служб узлов={sum(len(effective_lane_services(config, lane)) for lane in lanes)}"
    )
    if any(not config.merged_ssh(lane).get("strict_host_key_checking", True) for lane in lanes):
        print("Внимание: для части полос отключена строгая проверка SSH-ключей узлов.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
