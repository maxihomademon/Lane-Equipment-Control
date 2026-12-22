#!/usr/bin/env python3
"""Создание приватного config.yml из шаблона без зависимостей вне Python."""

from __future__ import annotations

import hashlib
import os
import secrets
from getpass import getpass
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def password_hash(password: str) -> str:
    """Сформировать строку в формате Werkzeug с уникальной солью."""
    salt = secrets.token_hex(16)
    iterations = 1_000_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return f"pbkdf2:sha256:{iterations}${salt}${digest.hex()}"


def initialize(directory: Path, password: str) -> Path:
    """Создать файл с правами 0600, не перезаписывая существующую конфигурацию."""
    if len(password) < 12:
        raise ValueError("Используйте пароль из 12 или более символов.")
    target = directory / "config.yml"
    template = (directory / "config.example.yml").read_text(encoding="utf-8")
    if template.count("__SET_PASSWORD_HASH__") != 1:
        raise ValueError("В шаблоне отсутствует единственное поле для пароля.")
    config = template.replace("__SET_PASSWORD_HASH__", password_hash(password))
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(config)
    return target


def main() -> None:
    """Запросить пароль администратора без вывода на экран."""
    if (CONFIG_DIR / "config.yml").exists():
        raise SystemExit("config/config.yml уже существует. Изменений нет.")
    password = getpass("Новый пароль admin (минимум 12 символов): ")
    if password != getpass("Повторите пароль: "):
        raise SystemExit("Пароли не совпадают.")
    try:
        path = initialize(CONFIG_DIR, password)
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    print(f"Создан {path}. Укажите адреса контроллеров и проверьте настройки SSH.")


if __name__ == "__main__":
    main()
