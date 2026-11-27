"""Tests for the operator STOP surface (H14–H20): `halt` / `resume`,
the env trigger, and a multi-cycle loop halted mid-run from outside.

Run: python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.__main__ import main as cli_main
from librarysentry.agent.loop import AutonomyLoop
from librarysentry.config import Config, Source
from librarysentry.killswitch import KillSwitch


class TestHaltResumeCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._cwd = os.getcwd()
        os.chdir(self.root)

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def test_halt_writes_stop_with_reason_and_timestamp(self):
        self.assertEqual(cli_main(["halt", "--reason", "demo halt"]), 0)
        switch = KillSwitch(self.root)
        self.assertTrue(switch.is_stopped())
        meta = switch.read_stop_meta()
        self.assertEqual(meta["reason"], "demo halt")
        self.assertEqual(meta["source"], "cli-halt")
        self.assertIn("ts", meta)

    def test_resume_clears_the_halt(self):
        cli_main(["halt", "--reason", "x"])
        self.assertEqual(cli_main(["resume"]), 0)
        self.assertFalse(KillSwitch(self.root).is_stopped())
        # Resuming with nothing set is a no-op success, not an error.
        self.assertEqual(cli_main(["resume"]), 0)

    def test_env_trigger_engages_the_switch(self):
        switch = KillSwitch(self.root)
        self.assertFalse(switch.is_stopped())
        with mock.patch.dict(os.environ, {"LIBRARYSENTRY_KILL_SWITCH": "1"}):
            self.assertTrue(switch.is_stopped())
            self.assertTrue(switch.env_engaged())
        self.assertFalse(switch.is_stopped())


class TestLoopHalt(unittest.TestCase):
    def _cfg(self, root: Path) -> Config:
        docs = root / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "a.md").write_text("# A\n\nCalm content.\n", encoding="utf-8")
        return Config(
            trace_dir=root / "traces",
            library_dir=root / "library",
            sources=[Source(name="docs", kind="folder", url=str(docs))],
        )

    def test_loop_refuses_to_start_while_halted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            KillSwitch(root).request_stop("halted by operator",
                                          source="cli-halt")
            loop = AutonomyLoop(cfg, root=root, network_probe=lambda: True)
            summary = loop.run_cycles(2, interval=0)
            self.assertEqual(summary["outcome"], "refused: STOP is set")
            self.assertEqual(summary["cycles"], [])

    def test_loop_halts_mid_run_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            outcome = []

            def work():
                # The loop (and its SQLite store) lives entirely in
                # this thread, as in a production process.
                loop = AutonomyLoop(cfg, root=root,
                                    network_probe=lambda: True)
                outcome.append(loop.run_cycles(5, interval=30))

            thread = threading.Thread(target=work)
            thread.start()
            time.sleep(1.0)  # first cycle done, loop is waiting 30s
            # The operator halts from "another process": fresh KillSwitch
            # on the same root, exactly what `librarysentry halt` does.
            KillSwitch(root).request_stop("halt from test", source="cli-halt")
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "loop did not stop promptly")
            self.assertEqual(outcome[0]["outcome"], "stopped")
            events = [
                json.loads(line)
                for line in Path(outcome[0]["trace"])
                .read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("stopped", [e["event"] for e in events])
            # After resume, a fresh loop may start again.
            KillSwitch(root).clear()
            loop2 = AutonomyLoop(cfg, root=root, network_probe=lambda: True)
            summary2 = loop2.run_cycles(1, interval=0)
            self.assertEqual(summary2["outcome"], "completed")


if __name__ == "__main__":
    unittest.main()
