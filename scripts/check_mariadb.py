#!/usr/bin/env python3
"""Проверка доступа к transactions и, при включении, к таблице photos."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config_loader import load_config
from app.mariadb_enrichment import open_mariadb_connection, resolve_mariadb_config


def main() -> int:
    """Проверить доступность таблиц на всех настроенных полосах."""
    config = load_config()
    failures = 0
    for lane in config.lanes:
        lane_id = str(lane.get("id", ""))
        cfg = resolve_mariadb_config(config, lane)
        if not cfg.get("enabled", False):
            print(f"lane={lane_id} DISABLED")
            continue
        try:
            with open_mariadb_connection(cfg) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(f"SELECT 1 FROM `{cfg['table']}` LIMIT 1")
                    cursor.fetchone()
                    photo_state = "disabled"
                    photos = cfg.get("photos", {})
                    if isinstance(photos, dict) and photos.get("enabled", False):
                        photo_table = str(photos.get("table", "photos"))
                        cursor.execute("SHOW TABLES LIKE %s", (photo_table,))
                        photo_state = "available" if cursor.fetchone() else "missing"
            print(
                f"lane={lane_id} OK host={cfg.get('host')}:{cfg.get('port')} "
                f"database={cfg.get('database')} table={cfg.get('table')} "
                f"photos={photo_state}"
            )
            if photo_state == "missing":
                failures += 1
        except Exception as exc:
            failures += 1
            print(
                f"lane={lane_id} ERROR host={cfg.get('host')}:{cfg.get('port')} "
                f"database={cfg.get('database')}: {exc}"
            )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
