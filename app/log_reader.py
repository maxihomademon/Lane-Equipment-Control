"""Общий путь чтения и разбора журналов для фонового и ручного сбора."""

from __future__ import annotations

from datetime import datetime

from .antenna_report import build_remote_log_window_command, parse_log_window
from .config_loader import AppConfig
from .ssh_client import SSHExecutionError, SSHExecutor


def report_ssh(config: AppConfig, lane: dict, report_cfg: dict, timeout: int) -> dict:
    """Объединить параметры подключения и тайм-аут текущего окна."""
    ssh_cfg = config.merged_ssh(lane)
    if isinstance(report_cfg.get("ssh"), dict):
        ssh_cfg.update(report_cfg["ssh"])
    ssh_cfg["command_timeout"] = timeout
    return ssh_cfg


def parse_rows(
    report_cfg: dict,
    text: str,
    start: datetime,
    end: datetime,
    global_loop_cfg: dict | None = None,
):
    """Применить одинаковые настройки парсера для отчёта и планового сбора."""
    loop_cfg = dict(global_loop_cfg or {})
    lane_loop_cfg = report_cfg.get("loop_analysis", {})
    if isinstance(lane_loop_cfg, dict):
        loop_cfg.update(lane_loop_cfg)
    return parse_log_window(
        text=text,
        start=start,
        end=end,
        transaction_marker=str(
            report_cfg.get(
                "transaction_marker",
                "write_transaction | write_transaction_query sql=INSERT INTO transactions SET",
            )
        ),
        entry_sources=[str(value) for value in report_cfg.get("entry_sources", ["entry_antenna"])],
        exit_sources=[str(value) for value in report_cfg.get("exit_sources", ["payment_antenna"])],
        time_delta_minutes=int(report_cfg.get("time_delta_minutes", 10)),
        loop_short_pulse_ms=int(loop_cfg.get("short_pulse_ms", 300)),
        loop_chatter_gap_ms=int(loop_cfg.get("chatter_gap_ms", 300)),
        loop_enabled=bool(loop_cfg.get("enabled", True)),
    )


def check_log_reader(exit_code: int, stderr: str) -> None:
    """Ненулевой код читателя означает неполное окно. Не раскрываем stdout."""
    if exit_code != 0:
        raise SSHExecutionError(f"Ошибка чтения логов по SSH (код {exit_code}): {stderr.strip()[:500]}")


def read_window(ssh_cfg: dict, report_cfg: dict, start: datetime, end: datetime, max_output_bytes: int):
    """Получить полное окно или прервать операцию без частичного результата."""
    effective_cfg = dict(report_cfg)
    effective_cfg["max_output_bytes"] = max_output_bytes
    command = build_remote_log_window_command(effective_cfg, start, end)
    result = SSHExecutor(ssh_cfg).run(
        command,
        max_output_bytes=min(max_output_bytes + 1024 * 1024, 512 * 1024 * 1024),
    )
    check_log_reader(result.exit_code, result.stderr)
    size = len(result.stdout.encode("utf-8", errors="replace"))
    if size >= max_output_bytes:
        raise SSHExecutionError(
            "LOG_OUTPUT_LIMIT: объём журнала достиг лимита; уменьшите период или увеличьте max_output_bytes."
        )
    return result
