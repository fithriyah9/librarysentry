"""Tests for the policy engine (H14–H20), including the real gated
action path: an externally modified note is never overwritten by an
unattended run.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import policy
from librarysentry.config import Config, Source
from librarysentry.killswitch import KillSwitch
from librarysentry.orchestrator import Orchestrator
from librarysentry.trace import TraceLogger


class TestEvaluate(unittest.TestCase):
    def test_fetch_off_allowlist_is_denied(self):
        d = policy.evaluate("fetch", {
            "host": "evil.example", "allowlist_hosts": ["example.com"]})
        self.assertEqual((d.verdict, d.rule), ("deny", "allowlist"))

    def test_fetch_on_allowlist_is_allowed(self):
        d = policy.evaluate("fetch", {
            "host": "example.com", "allowlist_hosts": ["example.com"]})
        self.assertEqual(d.verdict, "allow")

    def test_delete_and_execute_have_no_capability(self):
        for action in ("delete", "execute"):
            d = policy.evaluate(action, {})
            self.assertEqual((d.verdict, d.rule), ("deny", "no_capability"))

    def test_unknown_action_is_denied_by_default(self):
        d = policy.evaluate("teleport", {})
        self.assertEqual((d.verdict, d.rule), ("deny", "unknown_action"))

    def test_write_outside_library_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            d = policy.evaluate("write_note", {
                "library_dir": lib, "target": Path(tmp) / "elsewhere.md",
                "exists": False, "disk_content_hash": None,
                "disk_note_sha256": None, "recorded_note_sha256": None,
                "new_content_hash": "x"})
            self.assertEqual((d.verdict, d.rule), ("deny", "write_confinement"))

    def test_externally_modified_note_is_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            d = policy.evaluate("write_note", {
                "library_dir": lib, "target": lib / "notes" / "n.md",
                "exists": True, "disk_content_hash": "aaaa",
                "disk_note_sha256": "dddd", "recorded_note_sha256": "eeee",
                "new_content_hash": "cccc"})
            self.assertEqual((d.verdict, d.rule),
                             ("gate", "note_externally_modified"))

    def test_clean_update_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            d = policy.evaluate("write_note", {
                "library_dir": lib, "target": lib / "notes" / "n.md",
                "exists": True, "disk_content_hash": "aaaa",
                "disk_note_sha256": "eeee", "recorded_note_sha256": "eeee",
                "new_content_hash": "cccc"})
            self.assertEqual(d.verdict, "allow")

    def test_per_run_cap_denies(self):
        d = policy.evaluate("file_item", {"filed_so_far": 50, "cap": 50})
        self.assertEqual((d.verdict, d.rule), ("deny", "per_run_cap"))
        d = policy.evaluate("file_item", {"filed_so_far": 3, "cap": 50})
        self.assertEqual(d.verdict, "allow")


class TestGatedOverwritePath(unittest.TestCase):
    """The real gated path, end to end: run once (note filed), edit the
    note by hand (outside the agent), change the source so dedupe calls
    it an update — the run must NOT clobber the hand edit."""

    def test_hand_edited_note_survives_an_update_run(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        docs = root / "docs"
        docs.mkdir()
        doc = docs / "note.md"
        doc.write_text("# Topic\n\nVersion one.\n", encoding="utf-8")
        cfg = Config(
            trace_dir=root / "traces",
            library_dir=root / "library",
            sources=[Source(name="docs", kind="folder", url=str(docs))],
        )

        def run(tag):
            trace = TraceLogger(cfg.trace_dir, run_id=tag)
            orch = Orchestrator(cfg, trace, KillSwitch(root))
            outcome = orch.run()
            trace.close(outcome)
            return orch

        first = run("gate-run-1")
        self.assertEqual(first.items_filed, 1)
        notes = list((root / "library" / "notes").glob("*.md"))
        self.assertEqual(len(notes), 1)
        note = notes[0]
        original = note.read_text(encoding="utf-8")

        # A human edits the filed note outside the agent.
        note.write_text(original + "\nHUMAN EDIT — do not lose this.\n",
                        encoding="utf-8")
        # The source changes too, so the next run wants to re-file it.
        doc.write_text("# Topic\n\nVersion two, changed upstream.\n",
                       encoding="utf-8")

        second = run("gate-run-2")
        self.assertEqual(second.items_updated, 1)
        self.assertEqual(second.items_gated, 1)
        self.assertEqual(second.items_filed, 0)
        after = note.read_text(encoding="utf-8")
        self.assertIn("HUMAN EDIT", after)
        self.assertNotIn("Version two", after)
        # The gate decision is in the second run's trace.
        events = [
            json.loads(line)
            for line in (cfg.trace_dir / second.trace.path.name)
            .read_text(encoding="utf-8").splitlines()
        ]
        gated = [e for e in events if e["event"] == "item_gated"]
        self.assertEqual(len(gated), 1)
        self.assertEqual(gated[0]["detail"]["rule"],
                         "note_externally_modified")
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
