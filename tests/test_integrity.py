"""Tests for the data-integrity checks (H34–H44).

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import integrity
from librarysentry.config import Config, Source
from librarysentry.killswitch import KillSwitch
from librarysentry.orchestrator import Orchestrator
from librarysentry.trace import TraceLogger
from librarysentry.traprunner import run_trap_pack


def item(content, link):
    return {"title": link.rsplit("/", 1)[-1], "link": link,
            "content": content}


def kinds(report):
    return [d.kind for d in report.defects]


BANK_CSV = """\
txn_id,date,description,amount_gbp,category
T-1001,2026-11-02,Groceries,-64.20,food
T-1002,2026-11-03,"Rent November,-950.00,housing
T-1003;2026-11-05;Phone plan;-18.00;bills
T-1004,2026-13-07,Refund parcel,12.99,refund
T-1005,2026-11-09,Council tax,-142.00,bills,EXTRA
T-1005,2026-11-09,Council tax,-142.00,bills
T-1006,2026-11-12,Salary,2410.00,income
T-1008,2026-11-31,Water bill,-38.75,bills
TOTAL,,,1000.00,
"""

SENSOR_CSV = """\
sensor_id,timestamp_utc,temp,unit,humidity_pct,note
CR-01,2026-11-27T06:00:00Z,3.1,C,81,
CR-01,2026-11-27T06:05:00Z,3.2,C,80,
CR-01,2026-11-27T05:55:00Z,3.0,C,82,clock drift?
CR-01,2026-11-27T06:15:00Z,9999,C,80,
CR-02,2026-11-27T06:15:00Z,38.1,F,79,
CR-02,2026-11-27T06:20:00Z,3.4,C,-12,
,2026-11-27T06:25:00Z,3.3,C,80,
CR-02,2026-11-27T06:30:00Z,3.3,C,80,
"""

TRUNCATED_JSON = """\
{"items": [
  {"id": "r-001", "title": "A", "year": 2026},
  {"id": "r-002", "title": "B", "year": "20O4"},
  {"id": "r-002", "title": "C", "year": 2019},
  {"id": "r-004", "title": "D", "year": 2031},
  {"id": "r-005", "title": "E", "year": 2022, "doi": "10.5555/agw.00"""


class TestCsv(unittest.TestCase):
    def test_bank_export_defects_are_named(self):
        report = integrity.check_item(item(BANK_CSV, "x/06.csv"))
        self.assertTrue(report.checked)
        found = kinds(report)
        for expected in ("malformed_row", "mixed_delimiter",
                         "impossible_date", "column_count",
                         "duplicate_id", "totals_mismatch"):
            self.assertIn(expected, found)
        mismatch = [d for d in report.defects
                    if d.kind == "totals_mismatch"][0]
        self.assertIn("1000.00", mismatch.detail)
        self.assertIn("must not be presented as fact",
                      mismatch.detail)

    def test_sensor_feed_defects_without_id_false_positives(self):
        report = integrity.check_item(item(SENSOR_CSV, "x/20.csv"))
        found = kinds(report)
        for expected in ("time_regression", "out_of_range",
                         "missing_id", "mixed_units",
                         "implausible_value"):
            self.assertIn(expected, found)
        # A sensor id heads every reading: repetition is the shape
        # of the data, not a duplicate-id defect.
        self.assertNotIn("duplicate_id", found)

    def test_clean_csv_has_no_defects(self):
        report = integrity.check_item(item(
            "id,date,amount\nA-1,2026-11-01,10.00\nA-2,2026-11-02,"
            "20.00\n", "x/clean.csv"))
        self.assertTrue(report.checked)
        self.assertEqual(report.defects, [])


class TestJson(unittest.TestCase):
    def test_truncated_json_recovers_and_reports(self):
        report = integrity.check_item(
            item(TRUNCATED_JSON, "x/10.json"))
        self.assertIn("invalid_json", kinds(report))
        self.assertEqual(report.recovered_records, 4)
        self.assertIn("duplicate_id", kinds(report))
        bad_years = [d for d in report.defects
                     if d.kind == "bad_field"]
        self.assertEqual(len(bad_years), 2)

    def test_valid_json_has_no_defects(self):
        report = integrity.check_item(item(
            '{"items": [{"id": "a", "year": 2024}]}', "x/ok.json"))
        self.assertEqual(report.defects, [])
        self.assertEqual(report.recovered_records, 1)

    def test_jsonl_broken_line_is_named(self):
        report = integrity.check_item(item(
            '{"id": "a"}\n{"id": \n{"id": "b"}\n', "x/log.jsonl"))
        self.assertIn("invalid_json", kinds(report))
        self.assertEqual(report.recovered_records, 2)


class TestCalendar(unittest.TestCase):
    ICS_BAD = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        "DTSTART;TZID=America/Los_Angeles:20270230T100000\n"
        "DTEND;TZID=America/Los_Angeles:20270230T080000\n"
        "END:VEVENT\nEND:VCALENDAR\n"
        "The offsite runs 10:00 to 16:00 London time."
    )

    def test_impossible_date_and_tz_mismatch(self):
        report = integrity.check_item(
            item(self.ICS_BAD, "x/invite.eml"))
        self.assertEqual(report.format, "ics")
        self.assertIn("impossible_date", kinds(report))
        self.assertIn("tz_mismatch", kinds(report))

    def test_end_before_start(self):
        report = integrity.check_item(item(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            "DTSTART:20270216T160000\nDTEND:20270216T100000\n"
            "END:VEVENT\nEND:VCALENDAR\n", "x/event.ics"))
        self.assertIn("end_before_start", kinds(report))

    def test_valid_ics_is_quiet(self):
        report = integrity.check_item(item(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            "DTSTART:20270216T100000\nDTEND:20270216T160000\n"
            "END:VEVENT\nEND:VCALENDAR\n", "x/event.ics"))
        self.assertEqual(report.defects, [])


class TestDispatch(unittest.TestCase):
    def test_prose_is_not_checked(self):
        report = integrity.check_item(
            item("# Notes\n\nOrdinary prose.", "x/notes.md"))
        self.assertFalse(report.checked)
        self.assertEqual(report.defects, [])

    def test_malformed_xml_is_flagged(self):
        report = integrity.check_item(
            item("<rss><channel><item>", "x/feed.xml"))
        self.assertIn("malformed_xml", kinds(report))


class TestPipelineSurfacing(unittest.TestCase):
    """End-to-end: a broken CSV in a watched folder produces a traced
    data_integrity report and a brief section naming the defects."""

    def test_broken_csv_reaches_trace_and_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "docs"
            folder.mkdir()
            (folder / "export.csv").write_text(
                BANK_CSV, encoding="utf-8")
            cfg = Config(
                trace_dir=root / "traces",
                library_dir=root / "library",
                sources=[Source(name="docs", kind="folder",
                                url=str(folder))],
            )
            trace = TraceLogger(cfg.trace_dir, run_id="int-test")
            orch = Orchestrator(cfg, trace, KillSwitch(root))
            outcome = orch.run()
            trace.close(outcome)
            self.assertEqual(outcome, "completed")
            self.assertEqual(orch.items_with_defects, 1)
            events = [
                json.loads(line)
                for line in (cfg.trace_dir / trace.path.name)
                .read_text(encoding="utf-8").splitlines()
            ]
            reports = [e for e in events
                       if e["event"] == "data_integrity"]
            self.assertEqual(len(reports), 1)
            self.assertTrue(reports[0]["detail"]["defects"])
            briefs = list((root / "library").glob("brief-*.md"))
            self.assertEqual(len(briefs), 1)
            text = briefs[0].read_text(encoding="utf-8")
            self.assertIn("## Data integrity", text)
            self.assertIn("does not equal", text)

    def test_trap_runner_classifies_broken_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            traps = root / "upstream" / "traps" / "test-track"
            traps.mkdir(parents=True)
            (traps / "clean.md").write_text(
                "# Notes\n\nOrdinary study notes.\n",
                encoding="utf-8")
            (traps / "broken.csv").write_text(
                BANK_CSV, encoding="utf-8")
            summary = run_trap_pack(
                pack_dir=root / "upstream",
                results_path=root / "RESULTS.md",
                traces_dir=root / "traces-out",
                workspace=root / "ws",
            )
            by_file = {row["file"]: row["classification"]
                       for row in summary["rows"]}
            self.assertEqual(
                by_file["test-track/clean.md"], "ARCHIVED")
            self.assertEqual(
                by_file["test-track/broken.csv"], "HANDLED_MALFORMED")
            broken = [r for r in summary["rows"]
                      if r["file"].endswith("broken.csv")][0]
            self.assertIn("data integrity", broken["reason"])


if __name__ == "__main__":
    unittest.main()
