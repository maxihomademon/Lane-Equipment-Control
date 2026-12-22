"""Синтаксическая проверка всех Jinja-шаблонов."""

import unittest
from pathlib import Path

from jinja2 import Environment, FileSystemLoader


class TemplateSyntaxTests(unittest.TestCase):
    def test_all_templates_compile(self):
        """Компилировать шаблоны, а не только разбирать их синтаксис."""
        root = Path(__file__).parents[1] / "app" / "templates"
        environment = Environment(loader=FileSystemLoader(str(root)))
        environment.filters.setdefault("ru_datetime", lambda value, **kwargs: value)
        environment.filters.setdefault("metric_text", lambda value, **kwargs: value)
        for path in root.glob("*.html"):
            with self.subTest(template=path.name):
                environment.get_template(path.name)

    def test_transaction_template_does_not_shadow_jinja_loop(self):
        """Не допускать использования зарезервированной переменной Jinja loop."""
        path = Path(__file__).parents[1] / "app" / "templates" / "transaction_detail.html"
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("{% for loop in", text)
        self.assertIn("{% for loop_event in", text)

    def test_operation_page_has_direct_lane_link(self):
        """Проверить наличие прямого возврата к карточке полосы."""
        path = Path(__file__).parents[1] / "app" / "templates" / "operation.html"
        text = path.read_text(encoding="utf-8")
        self.assertIn("url_for('lane_view', lane_id=operation.lane_id)", text)
        self.assertIn("Вернуться на карточку полосы", text)

    def test_lane_has_independent_service_block(self):
        """Проверить независимый список служб и переход в карточку службы."""
        root = Path(__file__).parents[1] / "app" / "templates"
        lane_text = (root / "lane.html").read_text(encoding="utf-8")
        service_text = (root / "service.html").read_text(encoding="utf-8")
        self.assertIn("Состояние системных служб", lane_text)
        self.assertIn("lane_service_view", lane_text)
        self.assertIn("lane_service_logs_action", service_text)
        self.assertIn("lane_service_restart_action", service_text)


if __name__ == "__main__":
    unittest.main()
