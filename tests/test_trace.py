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


class TestHashChain(unittest.TestCase):
    """The chain itself: linkage, genesis, continuity across restarts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _records(self, path):
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def test_records_are_chained_from_genesis(self):
        with TraceLogger(self.dir, run_id="abc") as log:
            log.log("saw", {"item": "a"})
        records = self._records(log.path)
        self.assertEqual(records[0]["prev_hash"], "0" * 64)
        for prev, cur in zip(records, records[1:]):
            self.assertEqual(cur["prev_hash"], prev["hash"])
        for record in records:
            self.assertEqual(len(record["hash"]), 64)
            int(record["hash"], 16)  # valid hex

    def test_chain_continues_across_reopen(self):
        # First "process": two events plus run_start/run_end.
        with TraceLogger(self.dir, run_id="one", filename="audit.jsonl") as log:
            log.log("saw", {"item": "a"})
        first = self._records(log.path)
        # Second "process": a fresh logger on the same file must extend
        # the same chain, not restart seq at 1 or fork prev_hash.
        with TraceLogger(self.dir, run_id="two", filename="audit.jsonl") as log2:
            log2.log("saw", {"item": "b"})
        records = self._records(log2.path)
        self.assertEqual(
            [r["seq"] for r in records],
            list(range(1, len(records) + 1)),
        )
        seam = len(first)
        self.assertEqual(records[seam]["prev_hash"], first[-1]["hash"])
        result = verify(log2.path)
        self.assertTrue(result["intact"], result["problems"])
        self.assertIsNone(result["first_failure"])


class TestTamperDetection(unittest.TestCase):
    """verify() must catch a 1-byte change anywhere in the file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        with TraceLogger(self.dir, run_id="abc") as log:
            log.log("saw", {"item": "alpha"})
            log.log("decided", {"verdict": "ok"})
            log.log("filed", {"item": "alpha"})
        self.path = log.path
        self.lines = self.path.read_text(encoding="utf-8").splitlines()
        # Sanity: the untouched trace verifies intact.
        self.assertTrue(verify(self.path)["intact"])

    def tearDown(self):
        self.tmp.cleanup()

    def _rewrite(self, lines):
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return verify(self.path)

    def test_detail_byte_flip_is_hash_mismatch_at_that_line(self):
        lines = list(self.lines)
        # One byte inside a detail string on line 2; JSON stays valid,
        # seq and links stay plausible — only the hash can catch this.
        self.assertIn('"alpha"', lines[1])
        lines[1] = lines[1].replace('"alpha"', '"alphx"', 1)
        result = self._rewrite(lines)
        self.assertFalse(result["intact"])
        self.assertEqual(result["first_failure"]["line"], 2)
        self.assertEqual(result["first_failure"]["reason"], "hash_mismatch")

    def test_seq_digit_flip_is_detected(self):
        lines = list(self.lines)
        record = json.loads(lines[2])
        record["seq"] = 9
        lines[2] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        result = self._rewrite(lines)
        self.assertFalse(result["intact"])
        self.assertEqual(result["first_failure"]["line"], 3)
        self.assertIn(
            result["first_failure"]["reason"], ("seq_gap", "hash_mismatch")
        )

    def test_deleted_middle_line_is_detected(self):
        lines = list(self.lines)
        del lines[2]
        result = self._rewrite(lines)
        self.assertFalse(result["intact"])
        self.assertEqual(result["first_failure"]["line"], 3)
        self.assertIn(
            result["first_failure"]["reason"],
            ("seq_gap", "prev_link_mismatch"),
        )

    def test_reordered_lines_are_detected(self):
        lines = list(self.lines)
        lines[1], lines[2] = lines[2], lines[1]
        result = self._rewrite(lines)
        self.assertFalse(result["intact"])
        self.assertEqual(result["first_failure"]["line"], 2)

    def test_truncated_midline_is_detected(self):
        raw = self.path.read_text(encoding="utf-8")
        self.path.write_text(raw[:-10], encoding="utf-8")  # cut mid-line
        result = verify(self.path)
        self.assertFalse(result["intact"])
        self.assertEqual(
            result["first_failure"]["line"], len(self.lines)
        )
        self.assertEqual(result["first_failure"]["reason"], "not_json")

    def test_missing_chain_field_is_detected(self):
        lines = list(self.lines)
        record = json.loads(lines[1])
        del record["hash"]
        lines[1] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        result = self._rewrite(lines)
        self.assertFalse(result["intact"])
        self.assertEqual(result["first_failure"]["line"], 2)
        self.assertEqual(result["first_failure"]["reason"], "missing_field")


if __name__ == "__main__":
    unittest.main()
