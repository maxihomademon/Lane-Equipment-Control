#!/usr/bin/env python3
"""Локальная проверка структуры проекта без запуска внешних сервисов."""

from __future__ import annotations

import ast
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]


def check_python() -> list[str]:
    """Проверить синтаксис, кодировку и модульные описания Python-файлов."""
    errors: list[str] = []
    for path in sorted((ROOT / "app").glob("*.py")) + sorted((ROOT / "scripts").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            errors.append(f"{path.relative_to(ROOT)}: {exc}")
            continue
        if path.parent.name == "app" and not ast.get_docstring(tree):
            errors.append(f"{path.relative_to(ROOT)}: отсутствует описание модуля")
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.name.startswith("_"):
                continue
            if not ast.get_docstring(node):
                errors.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}: нет краткого русского описания {node.name}"
                )
        for number, line in enumerate(text.splitlines(), start=1):
            if line.rstrip() != line:
                errors.append(f"{path.relative_to(ROOT)}:{number}: пробелы в конце строки")
            if "\t" in line:
                errors.append(f"{path.relative_to(ROOT)}:{number}: символ табуляции")
    return errors


def check_templates() -> list[str]:
    """Полностью скомпилировать Jinja-шаблоны и выявить служебные имена."""
    errors: list[str] = []
    template_root = ROOT / "app" / "templates"
    environment = Environment(loader=FileSystemLoader(str(template_root)))

    # Пользовательские фильтры не выполняются при компиляции, но должны быть объявлены.
    environment.filters.setdefault("ru_datetime", lambda value, **kwargs: value)
    environment.filters.setdefault("metric_text", lambda value, **kwargs: value)

    for path in sorted(template_root.glob("*.html")):
        try:
            environment.get_template(path.name)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path.relative_to(ROOT)}: {exc}")
    return errors


def main() -> int:
    """Запустить все статические проверки и вернуть код результата."""
    errors = [*check_python(), *check_templates()]
    if errors:
        print("Проверка качества завершилась ошибками:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("OK: Python-модули и Jinja-шаблоны прошли проверку качества")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
