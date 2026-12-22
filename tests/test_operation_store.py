"""Проверка общего хранилища прогресса операций."""

import tempfile
import unittest
from pathlib import Path

from app.operation_store import OperationStore


class OperationStoreTests(unittest.TestCase):
    def test_operation_lifecycle(self):
        with tempfile.TemporaryDirectory() as directory:
            store = OperationStore(Path(directory) / "runtime.db")
            operation_id = store.create("test", "Тест", total=4)
            store.start(operation_id, stage="read", message="Чтение")
            store.update(operation_id, current=2, stage="parse", message="Разбор")
            item = store.get(operation_id)
            self.assertEqual(item.status, "running")
            self.assertEqual(item.percent, 50.0)
            store.finish(operation_id, result={"rows": 10})
            completed = store.get(operation_id)
            self.assertEqual(completed.status, "completed")
            self.assertEqual(completed.percent, 100.0)
            self.assertEqual(completed.result["rows"], 10)


if __name__ == "__main__":
    unittest.main()
