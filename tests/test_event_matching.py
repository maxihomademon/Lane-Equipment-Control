"""Регрессии на границах сопоставления и экспорта записей Driveway."""

import csv
import io
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.csv_export import CsvReport
from app.loop_analysis import LoopInterval, correlate_loops

START = datetime(2026, 8, 3, 10)


def transaction(seconds, uuid):
    return SimpleNamespace(timestamp=START + timedelta(seconds=seconds), vehicleuuid=uuid)


def pulse(seconds=0, uuid=""):
    at = START + timedelta(seconds=seconds)
    return LoopInterval(
        "payment", at - timedelta(seconds=1), at, 1000, uuid, "unassigned", "forward", "normal", "on", "off"
    )


class EventMatchingTests(unittest.TestCase):
    def test_explicit_foreign_uuid_cannot_be_reassigned(self):
        matches = correlate_loops([transaction(1, "a")], [pulse(1, "b")], max_delta_seconds=10)
        self.assertFalse(matches[0].intervals)

    def test_nearest_vehicle_wins_independently_of_input_order(self):
        first, second = transaction(1, "a"), transaction(8, "b")
        for order in [[first, second], [second, first]]:
            result = correlate_loops(order, [pulse(7)], max_delta_seconds=10)
            self.assertEqual(result[order.index(second)].count("payment"), 1)
            self.assertFalse(result[order.index(first)].intervals)

    def test_ties_on_either_side_remain_unassigned(self):
        for transactions, intervals in [
            ([transaction(2, "a")], [pulse(1), pulse(3)]),
            ([transaction(1, "a"), transaction(3, "b")], [pulse(2)]),
        ]:
            result = correlate_loops(transactions, intervals, max_delta_seconds=10)
            self.assertFalse(any(row.intervals for row in result.values()))

    def test_csv_quotes_formula_text_and_keeps_real_numbers(self):
        report = CsvReport()
        report.writerow(["=1+1", "  @x", "\t+1", "-1", -1, "Кириллица;\nтекст"])
        parsed = next(csv.reader(io.StringIO(report.content().removeprefix("\ufeff")), delimiter=";"))
        self.assertEqual(parsed, ["'=1+1", "'  @x", "'\t+1", "'-1", "-1", "Кириллица;\nтекст"])
