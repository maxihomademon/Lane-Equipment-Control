"""Проверка математических инвариантов статистики."""

import unittest

from app.statistics_metrics import Metric, add_percentages, validate_aggregate, validate_partition


class MetricTests(unittest.TestCase):
    def test_metric_formats_count_and_percent(self):
        self.assertEqual(Metric(25, 100).text(), "25 (25.00%)")
        self.assertEqual(Metric(0, 0).text(), "0 (0.00%)")

    def test_percentages_use_one_denominator(self):
        values = add_percentages({"total": 8, "ok": 6, "bad": 2})
        self.assertEqual(values["total_metric"], "8 (100.00%)")
        self.assertEqual(values["ok_metric"], "6 (75.00%)")
        self.assertEqual(values["bad_metric"], "2 (25.00%)")

    def test_invalid_partition_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_partition({"total": 5, "a": 2, "b": 2}, "a", "b")

    def test_full_aggregate_partitions(self):
        values = {
            "total": 4,
            "with_plate": 2,
            "without_plate": 2,
            "both": 1,
            "entry_only": 1,
            "exit_only": 1,
            "neither": 1,
            "classifier_ok": 1,
            "classifier_pre_missing": 1,
            "classifier_post_missing": 0,
            "classifier_both_missing": 1,
            "classifier_mismatch": 1,
            "classifier_unknown": 0,
            "loop_complete": 1,
            "loop_partial": 1,
            "loop_none": 1,
            "loop_anomaly": 1,
            "loop_entry_detected": 2,
            "loop_entry_missing": 2,
            "loop_payment_detected": 3,
            "loop_payment_missing": 1,
            "loop_exit_detected": 1,
            "loop_exit_missing": 3,
        }
        validate_aggregate(values)


if __name__ == "__main__":
    unittest.main()
