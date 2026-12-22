"""Тесты настройки и разбора статусов независимых systemd-служб."""

from __future__ import annotations

import unittest
from pathlib import Path

from app.config_loader import AppConfig
from app.service_statuses import (
    effective_lane_services,
    parse_service_status_output,
    service_status_command,
)


class ServiceStatusesTests(unittest.TestCase):
    """Проверить переопределения полосы и стабильный протокол systemctl."""

    def _config(self) -> AppConfig:
        return AppConfig(
            raw={
                "service_monitor": {
                    "enabled": True,
                    "services": [
                        {"id": "nginx", "name": "Nginx", "unit": "nginx.service"},
                        {"id": "redis", "name": "Redis", "unit": "redis-server.service"},
                    ],
                },
                "lanes": [],
            },
            path=Path("/tmp/test.yml"),
        )

    def test_lane_override_adds_and_excludes_services(self):
        config = self._config()
        lane = {
            "id": "23",
            "service_monitor": {
                "add_services": [{"id": "rabbitmq", "name": "RabbitMQ", "unit": "rabbitmq-server.service"}],
                "exclude_services": ["redis"],
            },
        }
        services = effective_lane_services(config, lane)
        self.assertEqual([item["id"] for item in services], ["nginx", "rabbitmq"])

    def test_command_quotes_units_and_parser_uses_marker(self):
        services = effective_lane_services(self._config(), {"id": "23"})
        command = service_status_command(services)
        self.assertIn("nginx.service", command)
        self.assertIn("__LANE_SERVICE_STATUS__", command)
        output = (
            "noise from login shell\n"
            "__LANE_SERVICE_STATUS__\tnginx.service\tloaded\tactive\trunning\tenabled\n"
            "__LANE_SERVICE_STATUS__\tredis-server.service\tnot-found\tinactive\tdead\tunknown\n"
        )
        parsed = parse_service_status_output(output, services)
        self.assertEqual(parsed["nginx"]["status"], "active")
        self.assertEqual(parsed["redis"]["status"], "not_found")


if __name__ == "__main__":
    unittest.main()
