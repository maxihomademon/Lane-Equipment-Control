"""Проверка закрытия соединений и параллельного доступа SQLite."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.statistics_db import connect, connect_readonly, init_database


class SQLiteConcurrencyTests(unittest.TestCase):
    def test_many_short_connections_do_not_lock_database(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "statistics.db"
            init_database(path)

            def write(index: int) -> None:
                with connect(path) as conn:
                    conn.execute(
                        "INSERT INTO app_meta(key,value,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"key-{index}", str(index), "now"),
                    )

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(write, range(100)))

            with connect_readonly(path) as conn:
                count = conn.execute("SELECT COUNT(*) FROM app_meta WHERE key LIKE 'key-%'").fetchone()[0]
            self.assertEqual(count, 100)


if __name__ == "__main__":
    unittest.main()
