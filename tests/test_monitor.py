"""Tests for live monitoring (H14–H20): runtime/status.json is written
atomically at phase changes, and the monitor rendering reads it back.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import monitor
from librarysentry.config import Config, Source
from librarysentry.killswitch import KillSwitch
from librarysentry.orchestrator import Orchestrator
from librarysentry.trace import TraceLogger


class TestStatusWriter(unittest.TestCase):
    def test_atomic_updates_and_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "runtime"
            writer = monitor.StatusWriter(rdir, run_id="run-1")
            writer.update(state="running", phase="watch")
            writer.update(phase=None, counts={"items_seen": 3})
            status = monitor.read_status(rdir)
            self.assertEqual(status["run_id"], "run-1")
            self.assertEqual(status["state"], "running")
            self.assertEqual(status["counts"]["items_seen"], 3)
            self.assertIn("cost_usd: 0", status["cost_note"])
            # No temp file is left behind by the atomic replace.
            self.assertEqual(
                [p.name for p in rdir.iterdir()], ["status.json"])

    def test_kill_switch_state_is_mirrored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            switch = KillSwitch(root)
            writer = monitor.StatusWriter(
                root / "runtime", run_id="run-2", switch=switch)
            switch.request_stop("monitor test", source="test")
            status = writer.update(state="stopped")
            self.assertTrue(status["kill_switch"]["stopped"])
            self.assertEqual(status["kill_switch"]["reason"], "monitor test")

    def test_render_and_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = TraceLogger(root / "traces", run_id="run-3")
            trace.log("phase_start", {"phase": "watch"})
            trace.close("completed")
            events = monitor.tail_events(trace.path, 10)
            text = monitor.render(
                {"run_id": "run-3", "state": "completed", "phase": None,
                 "cycle": None, "pid": 1, "counts": {}, "sources": {},
                 "kill_switch": {"stopped": False}, "updated_at": "now",
                 "cost_note": monitor.COST_NOTE},
                events, trace.path.name)
            self.assertIn("run-3", text)
            self.assertIn("phase_start", text)
            self.assertEqual(
                monitor.newest_trace(root / "traces"), trace.path)


class TestRunWritesStatus(unittest.TestCase):
    def test_orchestrator_run_updates_status_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (docs / "a.md").write_text("# A\n\nCalm content.\n",
                                       encoding="utf-8")
            cfg = Config(
                trace_dir=root / "traces",
                library_dir=root / "library",
                sources=[Source(name="docs", kind="folder", url=str(docs))],
            )
            trace = TraceLogger(cfg.trace_dir, run_id="status-run")
            orch = Orchestrator(cfg, trace, KillSwitch(root))
            outcome = orch.run()
            trace.close(outcome)
            status = monitor.read_status(root / "runtime")
            self.assertIsNotNone(status)
            self.assertEqual(status["run_id"], "status-run")
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["counts"]["items_filed"], 1)
            self.assertEqual(status["sources"]["docs"], "ok")
            self.assertFalse(status["kill_switch"]["stopped"])


if __name__ == "__main__":
    unittest.main()
