"""Tests for deterministic deadline extraction. Fully offline.

Run: python -m unittest discover -s tests -v
"""

import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import deadlines

TODAY = date(2026, 11, 28)


class TestExtract(unittest.TestCase):
    def test_iso_date_with_keyword(self):
        records = deadlines.extract(
            "Reading group meets soon. Deadline: submit notes by 2026-12-05.",
            today=TODAY,
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].due_date, "2026-12-05")
        self.assertFalse(records[0].ambiguous)

    def test_bare_date_without_keyword_is_not_a_deadline(self):
        records = deadlines.extract(
            "The paper was published on 2026-11-27 and cited widely.",
            today=TODAY,
        )
        self.assertEqual(records, [])

    def test_english_month_name_formats(self):
        for text in (
            "The deadline is 5 December 2026 for everyone.",
            "Submissions close December 5, 2026 at noon.",
        ):
            records = deadlines.extract(text, today=TODAY)
            self.assertEqual(len(records), 1, text)
            self.assertEqual(records[0].due_date, "2026-12-05")
            self.assertFalse(records[0].ambiguous)

    def test_indonesian_month_and_keywords(self):
        records = deadlines.extract(
            "Tenggat pengumpulan tugas: 3 Desember 2026.", today=TODAY
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].due_date, "2026-12-03")
        self.assertEqual(records[0].keyword, "tenggat")

    def test_numeric_date_day_first_unambiguous(self):
        records = deadlines.extract(
            "Paling lambat 25/12/2026 ya.", today=TODAY
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].due_date, "2026-12-25")
        self.assertFalse(records[0].ambiguous)

    def test_numeric_date_ambiguous_order_flagged(self):
        records = deadlines.extract(
            "Registration closes 05/06/2026 — don't miss it.", today=TODAY
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].due_date, "2026-06-05")  # day-first
        self.assertTrue(records[0].ambiguous)

    def test_keyword_without_date_is_ambiguous_record(self):
        records = deadlines.extract(
            "The deadline is next Friday, so hurry.", today=TODAY
        )
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0].due_date)
        self.assertTrue(records[0].ambiguous)

    def test_by_before_date_counts_as_keyword(self):
        records = deadlines.extract(
            "Please hand in the summary by 2026-12-03.", today=TODAY
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].due_date, "2026-12-03")

    def test_deep_pass_resolves_yearless_date(self):
        text = "The submission deadline is 5 December."
        shallow = deadlines.extract(text, today=TODAY)
        self.assertEqual(len(shallow), 1)
        self.assertIsNone(shallow[0].due_date)  # keyword-only record
        deep = deadlines.extract(text, today=TODAY, deep=True)
        dated = [r for r in deep if r.due_date is not None]
        self.assertEqual(len(dated), 1)
        self.assertEqual(dated[0].due_date, "2026-12-05")
        self.assertTrue(dated[0].ambiguous)

    def test_deep_pass_rolls_yearless_date_forward(self):
        records = deadlines.extract(
            "The deadline is 10 January.", today=TODAY, deep=True
        )
        dated = [r for r in records if r.due_date is not None]
        self.assertEqual(dated[0].due_date, "2027-01-10")

    def test_invalid_date_is_ignored(self):
        records = deadlines.extract(
            "Deadline 2026-13-40 is not a real date.", today=TODAY
        )
        dated = [r for r in records if r.due_date is not None]
        self.assertEqual(dated, [])

    def test_duplicates_deduped(self):
        records = deadlines.extract(
            "Deadline: 2026-12-05. Again, the deadline is 2026-12-05.",
            today=TODAY,
        )
        self.assertEqual(len(records), 1)


if __name__ == "__main__":
    unittest.main()
