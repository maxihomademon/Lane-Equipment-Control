"""Безопасное выполнение разрешённых диагностических команд по SSH."""

from __future__ import annotations

import logging
import os
import re
import shlex
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import paramiko

from .errors import SSHExecutionError
from .logging_setup import log_event

LOG = logging.getLogger("lane-ssh")
_UNIT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*")


def checked_unit(unit: str) -> str:
    """Разрешить только конкретное имя службы без шаблонов и аргументов CLI."""
    if not _UNIT.fullmatch(unit):
        raise SSHExecutionError("Недопустимое имя systemd-службы.")
    return shlex.quote(unit)


@dataclass(frozen=True)
class SSHResult:
    """Результат выполнения одной удалённой команды."""

    command: str
    stdout: str
    stderr: str
    exit_code: int


class SSHExecutor:
    """Создавать SSH-соединение и ограниченно выполнять команды."""

    def __init__(self, settings: dict[str, Any]):
        self.settings = settings

    def _connect(self) -> paramiko.SSHClient:
        host = str(self.settings.get("host") or "").strip()
        if not host:
            raise SSHExecutionError("В конфигурации не указан SSH host.")

        try:
            port = int(self.settings.get("port", 22))
            connect_timeout = int(self.settings.get("connect_timeout", 8))
        except (TypeError, ValueError) as exc:
            raise SSHExecutionError("Некорректный SSH-порт или тайм-аут подключения.") from exc

        if not 1 <= port <= 65535 or connect_timeout < 1:
            raise SSHExecutionError("Некорректный SSH-порт или тайм-аут подключения.")

        username = str(self.settings.get("user", "support"))
        key_path = str(self.settings.get("key_path", "/home/app/.ssh/id_rsa"))
        known_hosts = str(self.settings.get("known_hosts", "/home/app/.ssh/known_hosts"))
        strict = self.settings.get("strict_host_key_checking", True)
        if not isinstance(strict, bool):
            raise SSHExecutionError("strict_host_key_checking должен быть true или false.")

        try:
            key = Path(key_path)
            if not key.is_file():
                raise SSHExecutionError(f"SSH-ключ не найден в контейнере: {key_path}")
            if not os.access(key_path, os.R_OK):
                raise SSHExecutionError(f"SSH-ключ недоступен для чтения в контейнере: {key_path}")
        except PermissionError as exc:
            raise SSHExecutionError(
                f"Нет прав на чтение SSH-ключа {key_path}. "
                "Пересоберите контейнер с новой версией entrypoint или проверьте монтирование каталога ssh."
            ) from exc
        except OSError as exc:
            raise SSHExecutionError(f"Не удалось проверить SSH-ключ {key_path}: {exc}") from exc

        client = paramiko.SSHClient()
        try:
            # Принимаем ключи только из настроенного файла. В случае ошибки
            # чтения нельзя незаметно переходить к доверию неизвестному узлу.
            if Path(known_hosts).is_file():
                client.load_host_keys(known_hosts)
            elif strict:
                raise SSHExecutionError(f"Файл доверенных SSH-узлов не найден: {known_hosts}")
            policy = paramiko.RejectPolicy() if strict else paramiko.AutoAddPolicy()
            client.set_missing_host_key_policy(policy)
            client.connect(
                hostname=host,
                port=port,
                username=username,
                key_filename=key_path,
                timeout=connect_timeout,
                banner_timeout=connect_timeout,
                auth_timeout=connect_timeout,
                allow_agent=False,
                look_for_keys=False,
            )
        except Exception as exc:
            client.close()
            raise SSHExecutionError(f"Ошибка SSH-подключения к {username}@{host}:{port}: {exc}") from exc
        return client

    def run(self, command: str, max_output_bytes: int | None = None) -> SSHResult:
        try:
            timeout = max(1, int(self.settings.get("command_timeout", 20)))
            output_limit = int(max_output_bytes or self.settings.get("max_output_bytes", 8 * 1024 * 1024))
        except (TypeError, ValueError) as exc:
            raise SSHExecutionError("Некорректный тайм-аут или лимит вывода SSH-команды.") from exc

        output_limit = max(1024, min(output_limit, 256 * 1024 * 1024))
        host = str(self.settings.get("host", ""))
        started = time.monotonic()
        log_event(
            LOG,
            logging.INFO,
            "ssh.command.start",
            "Запуск SSH-команды",
            host=host,
            timeout=timeout,
            output_limit=output_limit,
        )
        client = self._connect()
        channel = None
        try:
            transport = client.get_transport()
            if transport is None or not transport.is_active():
                raise SSHExecutionError("SSH-транспорт неактивен.")

            deadline = time.monotonic() + timeout
            channel = transport.open_session(timeout=timeout)
            # У Paramiko подтверждение exec_command не ограничено settimeout.
            # Закрытие канала разблокирует ожидание даже без ответа сервера.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SSHExecutionError(f"SSH-команда не завершилась за {timeout} секунд.")
            channel.settimeout(remaining)
            guard = threading.Timer(remaining, channel.close)
            guard.daemon = True
            guard.start()
            try:
                channel.exec_command(command)
            except Exception as exc:
                if time.monotonic() >= deadline:
                    raise SSHExecutionError(f"SSH-команда не завершилась за {timeout} секунд.") from exc
                raise
            finally:
                guard.cancel()

            stdout, stderr = bytearray(), bytearray()
            streams = (
                (channel.recv_ready, channel.recv, stdout),
                (channel.recv_stderr_ready, channel.recv_stderr, stderr),
            )
            while True:
                if time.monotonic() >= deadline:
                    raise SSHExecutionError(f"SSH-команда не завершилась за {timeout} секунд.")
                progressed = False
                # Читаем оба потока по очереди, даже если stdout непрерывен.
                for ready, receive, target in streams:
                    if not ready():
                        continue
                    chunk = receive(65536)
                    if len(stdout) + len(stderr) + len(chunk) > output_limit:
                        raise SSHExecutionError(
                            f"Вывод SSH-команды превысил лимит {output_limit} байт. "
                            "Уменьшите диапазон логов или увеличьте max_output_bytes."
                        )
                    if chunk:
                        target.extend(chunk)
                        progressed = True

                if (
                    channel.exit_status_ready()
                    and not channel.recv_ready()
                    and not channel.recv_stderr_ready()
                ):
                    break
                if not progressed:
                    time.sleep(0.03)

            exit_code = channel.recv_exit_status()
            if exit_code < 0:
                raise SSHExecutionError("SSH-канал закрыт без кода завершения команды.")
            total = len(stdout) + len(stderr)
            duration_ms = int((time.monotonic() - started) * 1000)
            log_event(
                LOG,
                logging.INFO if exit_code == 0 else logging.WARNING,
                "ssh.command.complete",
                "SSH-команда завершена",
                host=host,
                exit_code=exit_code,
                bytes=total,
                duration_ms=duration_ms,
            )
            return SSHResult(
                command=command,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
                exit_code=exit_code,
            )
        except SSHExecutionError as exc:
            log_event(
                LOG,
                logging.ERROR,
                "ssh.command.failed",
                "Ошибка SSH-команды",
                host=host,
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            log_event(
                LOG,
                logging.ERROR,
                "ssh.command.failed",
                "Необработанная ошибка SSH",
                host=host,
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise SSHExecutionError(f"Ошибка выполнения SSH-команды: {exc}") from exc
        finally:
            try:
                if channel is not None:
                    channel.close()
            finally:
                client.close()


def service_status_command(service: str) -> str:
    """Сформировать команду чтения состояния systemd-службы."""
    quoted = checked_unit(service)
    return f"systemctl status --no-pager --full {quoted}; printf '\\nActiveState: '; systemctl is-active {quoted}"


def service_restart_command(service: str, use_sudo: bool = True) -> str:
    """Сформировать команду безопасного перезапуска systemd-службы."""
    quoted = checked_unit(service)
    prefix = "sudo -n " if use_sudo else ""
    return f"{prefix}systemctl restart {quoted} && systemctl status --no-pager --full {quoted}"


def log_command(log_cfg: dict[str, Any], service: str | None = None) -> str:
    """Сформировать команду чтения настроенного источника журнала."""
    source = str(log_cfg.get("source", "file"))
    lines = max(1, min(int(log_cfg.get("lines", 300)), 5000))
    use_sudo = bool(log_cfg.get("use_sudo", False))
    prefix = "sudo -n " if use_sudo else ""

    if source == "journal":
        unit = str(log_cfg.get("service") or service or "")
        if not unit:
            raise SSHExecutionError("Для journal-лога не задано имя службы.")
        return f"{prefix}journalctl -u {checked_unit(unit)} -n {lines} --no-pager -o short-iso"

    path = str(log_cfg.get("path", ""))
    if not path.startswith("/"):
        raise SSHExecutionError("В конфигурации не задан абсолютный путь к лог-файлу.")
    return f"{prefix}tail -n {lines} -- {shlex.quote(path)}"
