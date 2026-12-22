"""Проверка полноты пользовательских справочников кодов."""

import unittest

from app.codebooks import LOOP_CODE_NAMES, MOP_OBSERV_CODE_NAMES, MOP_TYPE_NAMES, code_label


class CodebookTests(unittest.TestCase):
    def test_mop_observ_codes_are_complete(self):
        expected = {
            "0",
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "10",
            "12",
            "13",
            "14",
            "20",
            "21",
            "22",
            "24",
            "25",
            "26",
            "29",
            "30",
            "33",
            "40",
            "41",
            "42",
            "48",
            "61",
            "62",
            "68",
            "100",
            "101",
            "102",
            "103",
            "105",
            "106",
        }
        self.assertEqual(set(MOP_OBSERV_CODE_NAMES), expected)

    def test_payment_types_are_complete(self):
        self.assertEqual(
            set(MOP_TYPE_NAMES), {"0", "1", "7", "8", "10", "12", "15", "16", "19", "40", "50", "58"}
        )

    def test_loop_codes_are_explicit(self):
        self.assertEqual(set(LOOP_CODE_NAMES), {"complete", "partial", "none", "anomaly"})

    def test_unknown_code_is_explicit(self):
        self.assertIn("неизвестное или служебное", code_label("7201", MOP_OBSERV_CODE_NAMES))


if __name__ == "__main__":
    unittest.main()
