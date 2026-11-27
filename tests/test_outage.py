"""Tests for the REFLECT outage ratio rule (H14–H20): when >=80% of a
cycle's remote checks (>=3) fail together, the failures are blamed on
the host network — reclassified "offline" with no health, streak or
circuit penalty. The OBSERVE DNS probe stays as the pre-cycle check;
these tests cover what the probe cannot see (DNS resolves, fetches
fail), by injecting network_probe=True while every remote fetch is
refused before a socket opens (hosts not on the allowlist).

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.agent.loop import AutonomyLoop
from librarysentry.agent.planner import PlannerConfig, reflect_outcome
from librarysentry.config import Config, Source
from librarysentry.store import SourceState


class TestOfflineOutcome(unittest.TestCase):
    def test_offline_outcome_costs_nothing(self):
        state = SourceState(source="feed")
        before_health = state.health
        reflect_outcome(
            state, "offline", datetime.now(timezone.utc),
            error="boom", cfg=PlannerConfig(),
        )
        self.assertEqual(state.health, before_health)
        self.assertEqual(state.consecutive_failures, 0)
        self.assertEqual(state.total_failures, 0)
        self.assertEqual(state.circuit_state, "CLOSED")
        self.assertEqual(state.last_outcome, "offline")
        self.assertIsNotNone(state.next_check_at)  # a retry is scheduled


class TestOutageRuleEndToEnd(unittest.TestCase):
    def test_simultaneous_remote_failures_become_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (docs / "a.md").write_text("# A\n\nCalm content.\n",
                                       encoding="utf-8")
            # Four remote sources, all refused by the allowlist before
            # any socket opens: a simultaneous 4/4 failure.
            sources = [
                Source(name=f"remote-{n}", kind="rss",
                       url=f"http://127.0.0.1:9/feed{n}.xml")
                for n in range(4)
            ]
            sources.append(
                Source(name="docs", kind="folder", url=str(docs)))
            cfg = Config(
                trace_dir=root / "traces",
                library_dir=root / "library",
                sources=sources,
                fetch_retries=0,
            )
            loop = AutonomyLoop(cfg, root=root, network_probe=lambda: True)
            summary = loop.run_cycles(1, interval=0)
            self.assertEqual(summary["outcome"], "completed")
            events = [
                json.loads(line)
                for line in Path(summary["trace"])
                .read_text(encoding="utf-8").splitlines()
            ]
            outage = [e for e in events if e["event"] == "outage_detected"]
            self.assertEqual(len(outage), 1)
            self.assertEqual(outage[0]["detail"]["remote_failed"], 4)
            # No remote source was punished for the network's failure.
            for n in range(4):
                state = loop.store.get_source_state(f"remote-{n}")
                self.assertEqual(state.last_outcome, "offline")
                self.assertEqual(state.consecutive_failures, 0)
                self.assertEqual(state.total_failures, 0)
                self.assertEqual(state.health, 1.0)
            # The local source ran normally.
            local = loop.store.get_source_state("docs")
            self.assertEqual(local.last_outcome, "ok")

    def test_a_single_remote_failure_is_not_an_outage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                trace_dir=root / "traces",
                library_dir=root / "library",
                sources=[
                    Source(name="only-remote", kind="rss",
                           url="http://127.0.0.1:9/feed.xml"),
                ],
                fetch_retries=0,
            )
            loop = AutonomyLoop(cfg, root=root, network_probe=lambda: True)
            summary = loop.run_cycles(1, interval=0)
            state = loop.store.get_source_state("only-remote")
            # Below the >=3-source floor, a failure is a real failure.
            self.assertEqual(state.last_outcome, "error")
            self.assertEqual(state.consecutive_failures, 1)
            events = [
                json.loads(line)
                for line in Path(summary["trace"])
                .read_text(encoding="utf-8").splitlines()
            ]
            self.assertNotIn("outage_detected",
                             [e["event"] for e in events])


if __name__ == "__main__":
    unittest.main()
