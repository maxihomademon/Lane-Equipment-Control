#!/usr/bin/env python3
"""Ручная инициализация и диагностика рабочей SQLite."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config_loader import load_config
from app.statistics_db import database_path, init_database


def _arguments() -> argparse.Namespace:
    """Разобрать параметры диагностической команды."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick-check",
        action="store_true",
        help="после миграции просканировать всю базу через PRAGMA quick_check",
    )
    return parser.parse_args()


def main() -> None:
    """Подготовить схему и при запросе проверить целостность всей базы."""
    args = _arguments()
    config = load_config()
    path = database_path(config)
    started = time.monotonic()

    def progress(message: str, current: int, total: int) -> None:
        percent = 100.0 if total <= 0 else current * 100.0 / total
        print(
            f"[sqlite] {percent:6.2f}% {message} ({current}/{total})",
            flush=True,
        )

    print(f"[sqlite] база: {path}", flush=True)
    init_database(path, progress=progress)

    with sqlite3.connect(path, timeout=60) as conn:
        conn.execute("PRAGMA busy_timeout=60000")
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if args.quick_check:
            print("[sqlite] запуск полного PRAGMA quick_check", flush=True)
            integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
            if integrity != "ok":
                raise SystemExit(f"Ошибка проверки SQLite: {integrity}")
        else:
            integrity = "не выполнялся; используйте --quick-check"

    duration = time.monotonic() - started
    print(
        f"OK: SQLite={path}, journal_mode={mode}, quick_check={integrity}, duration={duration:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
