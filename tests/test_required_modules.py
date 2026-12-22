"""Проверка обязательных модулей, которые должны попадать в Docker-образ."""

from __future__ import annotations

import importlib
import unittest


class RequiredModuleTests(unittest.TestCase):
    """Проверить импорт функциональных модулей независимых сборщиков."""

    def test_service_monitor_modules_are_importable(self) -> None:
        """Все модули мониторинга служб должны присутствовать в поставке."""
        for module_name in (
            "app.service_status_collector",
            "app.service_status_store",
            "app.service_statuses",
        ):
            with self.subTest(module=module_name):
                importlib.import_module(module_name)


if __name__ == "__main__":
    unittest.main()
