"""Tests for the append-only JSONL trace logger.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.trace import TraceLogger, verify


class TestTraceLogger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_events_append_with_continuous_sequence(self):
        with TraceLogger(self.dir, run_id="test123") as log:
            log.log("saw", {"item": "a"})
            log.log("decided", {"verdict": "ok"})
        lines = (self.dir / log.path.name).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4)  # run_start + 2 events + run_end
        records = [json.loads(line) for line in lines]
        self.assertEqual([r["seq"] for r in records], [1, 2, 3, 4])
        self.assertTrue(all(r["run_id"] == "test123" for r in records))
        self.assertEqual(records[1]["event"], "saw")

    def test_verify_passes_on_intact_trace(self):
        with TraceLogger(self.dir, run_id="abc") as log:
            log.log("saw", {})
        result = verify(log.path)
        self.assertTrue(result["intact"], result["problems"])
        self.assertEqual(result["events"], 3)

    def test_verify_fails_on_tampered_trace(self):
        with TraceLogger(self.dir, run_id="abc") as log:
            log.log("saw", {})
        path = log.path
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[1] = '{"seq": 99, "ts": "x", "run_id": "abc", "event": "saw", "detail": {}}'
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = verify(path)
        self.assertFalse(result["intact"])
        self.assertTrue(result["problems"])

    def test_logger_never_truncates_on_reopen(self):
        with TraceLogger(self.dir, run_id="abc") as log:
            log.log("saw", {})
        first = log.path.read_text(encoding="utf-8")
        with TraceLogger(self.dir, run_id="def") as log2:
            log2.log("saw", {})
        # The first file is untouched by the second logger.
        self.assertEqual(log.path.read_text(encoding="utf-8"), first)


if __name__ == "__main__":
    unittest.main()
