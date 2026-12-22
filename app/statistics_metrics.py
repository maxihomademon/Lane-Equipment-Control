"""Единые правила подсчёта количества и процентного соотношения."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Metric:
    """Количество и доля относительно одной явно заданной базы."""

    count: int
    total: int

    @property
    def percent(self) -> float:
        return round(self.count * 100.0 / self.total, 2) if self.total else 0.0

    def text(self) -> str:
        return f"{self.count} ({self.percent:.2f}%)"


def add_percentages(values: dict[str, Any]) -> dict[str, Any]:
    """Добавить ``*_pct`` и ``*_metric`` для каждого числового показателя."""
    result = dict(values)
    total = int(values.get("total", 0) or 0)
    result["total_pct"] = 100.0 if total else 0.0
    result["total_metric"] = Metric(total, total).text()
    for key, value in values.items():
        if key == "total" or not isinstance(value, int):
            continue
        metric = Metric(int(value), total)
        result[f"{key}_pct"] = metric.percent
        result[f"{key}_metric"] = metric.text()
    return result


def validate_partition(values: dict[str, Any], *keys: str) -> None:
    """Проверить, что взаимоисключающие категории полностью покрывают итог."""
    total = int(values.get("total", 0) or 0)
    actual = sum(int(values.get(key, 0) or 0) for key in keys)
    if actual != total:
        raise ValueError(f"Нарушена целостность статистики: {' + '.join(keys)}={actual}, total={total}")


def validate_aggregate(values: dict[str, Any]) -> None:
    """Проверить ключевые инварианты отчёта до передачи в интерфейс."""
    validate_partition(values, "with_plate", "without_plate")
    validate_partition(values, "both", "entry_only", "exit_only", "neither")
    validate_partition(
        values,
        "classifier_ok",
        "classifier_pre_missing",
        "classifier_post_missing",
        "classifier_both_missing",
        "classifier_mismatch",
        "classifier_unknown",
    )
    validate_partition(values, "loop_complete", "loop_partial", "loop_none", "loop_anomaly")
    validate_partition(values, "loop_entry_detected", "loop_entry_missing")
    validate_partition(values, "loop_payment_detected", "loop_payment_missing")
    validate_partition(values, "loop_exit_detected", "loop_exit_missing")
