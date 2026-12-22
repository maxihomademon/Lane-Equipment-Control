"""Единая запись таблиц для отчётов и выгрузок из журнала."""

import csv
import io
from collections.abc import Iterable


def _cell(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


class CsvReport:
    """Записывать CSV для электронных таблиц, экранируя текст с признаками формул."""

    def __init__(self) -> None:
        self._stream = io.StringIO(newline="")
        self._writer = csv.writer(self._stream, delimiter=";")

    def writerow(self, values: Iterable[object]) -> None:
        """Сохранить строку без преобразования числовых полей в текст."""
        self._writer.writerow(_cell(value) for value in values)

    def content(self) -> str:
        """Вернуть CSV с меткой UTF-8 для распознавания кириллицы."""
        return "\ufeff" + self._stream.getvalue()
