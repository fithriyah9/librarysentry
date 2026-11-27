"""Tests for the kill switch and the pending-call registry.

Run: python -m unittest discover -s tests -v
"""

import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.config import Config, load_config
from librarysentry.killswitch import (
    KillSwitch,
    KillSwitchEngaged,
    PendingCallRegistry,
)
from librarysentry.orchestrator import Orchestrator
from librarysentry.trace import TraceLogger


class TestKillSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_stop_file_stops_a_running_agent(self):
        switch = KillSwitch(self.root)
        self.assertFalse(switch.is_stopped())
        (self.root / "STOP").touch()
        self.assertTrue(switch.is_stopped())
        with self.assertRaises(KillSwitchEngaged):
            switch.check()

    def test_request_stop_writes_stop_files(self):
        switch = KillSwitch(self.root)
        switch.request_stop("test stop", source="unit-test")
        self.assertTrue((self.root / "STOP").exists())
        self.assertTrue((self.root / "STOP.json").exists())
        self.assertEqual(switch.read_stop_meta()["reason"], "test stop")

    def test_clear_removes_stop(self):
        switch = KillSwitch(self.root)
        switch.request_stop("x")
        self.assertTrue(switch.clear())
        self.assertFalse(switch.is_stopped())
        self.assertFalse(switch.clear())  # nothing left to clear

    def test_pending_calls_are_cancelled_not_finished(self):
        switch = KillSwitch(self.root)
        registry = PendingCallRegistry(switch)
        call = registry.register("fetch", {"url": "https://example.com"})
        switch.request_stop("mid-run")
        with self.assertRaises(KillSwitchEngaged):
            call.check()
        cancelled = registry.cancel_pending()
        self.assertEqual(cancelled, ["fetch"])
        self.assertEqual(call.state, "cancelled")
        self.assertEqual(registry.pending(), [])


class TestOrchestratorStop(unittest.TestCase):
    def test_slow_run_stops_mid_run_and_traces_it(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        trace_dir = root / "traces"
        cfg = Config(trace_dir=trace_dir, library_dir=root / "library")
        switch = KillSwitch(root)
        trace = TraceLogger(trace_dir, run_id="stoptest")
        orch = Orchestrator(cfg, trace, switch, demo_slow_seconds=10.0)

        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(orch.run()))
        thread.start()
        # Let the run reach the slow watch phase, then stop it from outside
        # exactly the way a dashboard button or `touch STOP` would.
        import time

        time.sleep(0.6)
        KillSwitch(root).request_stop("test stop from another process", source="test")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "run did not stop promptly")
        trace.close(outcome[0] if outcome else "unknown")
        self.assertEqual(outcome, ["stopped"])
        text = (trace_dir / trace.path.name).read_text(encoding="utf-8")
        self.assertIn('"event": "stopped"', text)
        self.assertIn("cancelled_pending", text)
        tmp.cleanup()

    def test_run_refuses_to_start_while_stop_is_set(self):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        trace_dir = root / "traces"
        cfg = Config(trace_dir=trace_dir, library_dir=root / "library")
        KillSwitch(root).request_stop("leftover stop", source="test")
        trace = TraceLogger(trace_dir, run_id="refusetest")
        orch = Orchestrator(cfg, trace, KillSwitch(root))
        self.assertEqual(orch.run(), "refused: STOP is set")
        trace.close("refused")
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
