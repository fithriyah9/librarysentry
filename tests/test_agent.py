"""Tests for the autonomy loop: planner decisions, reflect, and a real
3-cycle run whose decisions must differ across cycles. Fully offline.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.agent.loop import AutonomyLoop
from librarysentry.agent.planner import (
    PlannerConfig,
    plan_source,
    reflect_outcome,
)
from librarysentry.config import Config, Source
from librarysentry.store import SourceState
from librarysentry.trace import verify

NOW = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)
FAST = PlannerConfig(
    backoff_base_seconds=3600.0,
    backoff_cap_seconds=7200.0,
    circuit_failure_threshold=3,
    circuit_cooldown_seconds=900.0,
    priority_window_days=7.0,
)


def plan(state, **kwargs):
    kwargs.setdefault("nearest_deadline_days", None)
    kwargs.setdefault("pending_escalation", False)
    return plan_source(state.source, state, NOW, cfg=FAST, **kwargs)


class TestPlanner(unittest.TestCase):
    def test_never_checked_is_plain_check(self):
        decision = plan(SourceState(source="s"))
        self.assertEqual(decision.action, "check")
        self.assertIn("never checked", decision.reason)

    def test_backoff_skips(self):
        state = SourceState(
            source="s", consecutive_failures=1, total_checks=1,
            next_check_at="2026-11-28T03:00:00Z",
        )
        decision = plan(state)
        self.assertEqual(decision.action, "skip_backoff")
        self.assertIn("backing off", decision.reason)

    def test_circuit_open_skips_then_trials(self):
        state = SourceState(
            source="s", consecutive_failures=3, total_checks=3,
            circuit_open_until="2026-11-28T03:00:00Z",
            next_check_at="2026-11-28T03:00:00Z",
        )
        self.assertEqual(plan(state).action, "skip_circuit_open")
        later = plan_source(
            "s", state, NOW + timedelta(hours=2),
            nearest_deadline_days=None, pending_escalation=False, cfg=FAST,
        )
        self.assertEqual(later.action, "check")
        self.assertIn("trial check", later.reason)

    def test_escalation_overrides_backoff(self):
        state = SourceState(
            source="s", consecutive_failures=1, total_checks=1,
            next_check_at="2026-11-28T03:00:00Z",
        )
        decision = plan(state, pending_escalation=True)
        self.assertEqual(decision.action, "escalate")
        self.assertTrue(decision.escalated)

    def test_near_and_overdue_deadlines_prioritize(self):
        state = SourceState(source="s", total_checks=1)
        near = plan(state, nearest_deadline_days=3.0)
        self.assertEqual(near.action, "check_priority")
        overdue = plan(state, nearest_deadline_days=-2.0)
        self.assertEqual(overdue.action, "check_priority")
        self.assertIn("OVERDUE", overdue.reason)
        far = plan(state, nearest_deadline_days=30.0)
        self.assertEqual(far.action, "check")


class TestReflect(unittest.TestCase):
    def test_success_resets_streak(self):
        state = SourceState(source="s", health=0.5, consecutive_failures=2)
        state = reflect_outcome(state, "ok", NOW, cfg=FAST)
        self.assertEqual(state.consecutive_failures, 0)
        self.assertEqual(state.health, 0.6)
        self.assertIsNone(state.next_check_at)

    def test_failures_backoff_then_trip_circuit(self):
        state = SourceState(source="s")
        state = reflect_outcome(state, "error", NOW, error="boom", cfg=FAST)
        self.assertEqual(state.consecutive_failures, 1)
        self.assertEqual(state.next_check_at, "2026-11-28T03:00:00Z")
        self.assertIsNone(state.circuit_open_until)
        state = reflect_outcome(state, "error", NOW, error="boom", cfg=FAST)
        self.assertEqual(state.next_check_at, "2026-11-28T04:00:00Z")
        state = reflect_outcome(state, "error", NOW, error="boom", cfg=FAST)
        self.assertEqual(state.consecutive_failures, 3)
        self.assertEqual(state.circuit_open_until, "2026-11-28T02:15:00Z")
        self.assertEqual(state.health, 0.125)


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Loop Test Feed</title>
    <item>
      <title>Chapter notes</title>
      <link>https://example.org/notes</link>
      <guid>urn:loop:1</guid>
      <description>Reading deadline: submit the notes by {due}.</description>
    </item>
  </channel>
</rss>
"""


class TestLoopThreeCycles(unittest.TestCase):
    def test_decisions_differ_across_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            due = (date.today() + timedelta(days=3)).isoformat()
            feed = root / "feed.xml"
            feed.write_text(FEED.format(due=due), encoding="utf-8")
            broken = root / "broken.xml"
            broken.write_text("<rss><channel><item>", encoding="utf-8")
            docs = root / "docs"
            docs.mkdir()
            (docs / "group.md").write_text(
                "# Study group\n\nRegistration closes 05/06/2026 — don't miss it.\n",
                encoding="utf-8",
            )
            cfg = Config(
                trace_dir=root / "traces",
                library_dir=root / "library",
                sources=[
                    Source(name="good-feed", kind="rss", url=str(feed)),
                    Source(name="amb-docs", kind="folder", url=str(docs)),
                    Source(name="flaky-feed", kind="rss", url=str(broken)),
                ],
            )
            loop = AutonomyLoop(
                cfg, root=root, planner_cfg=FAST, sleeper=lambda s: None
            )
            summary = loop.run_cycles(3, interval=0)
            self.assertEqual(summary["outcome"], "completed")
            self.assertEqual(len(summary["cycles"]), 3)

            decisions = [
                {d["source"]: d["action"] for d in cycle["decisions"]}
                for cycle in summary["cycles"]
            ]
            # Cycle 1: everything is new — plain checks across the board.
            self.assertEqual(
                decisions[0],
                {"good-feed": "check", "amb-docs": "check",
                 "flaky-feed": "check"},
            )
            # Cycle 2: the loop has learned — near deadline prioritizes,
            # the ambiguous deadline escalates, the broken feed backs off.
            self.assertEqual(decisions[1]["good-feed"], "check_priority")
            self.assertEqual(decisions[1]["amb-docs"], "escalate")
            self.assertEqual(decisions[1]["flaky-feed"], "skip_backoff")
            # Cycle 3: escalation is consumed (no repeat), backoff holds.
            self.assertNotEqual(decisions[2]["amb-docs"], "escalate")
            self.assertEqual(decisions[2]["flaky-feed"], "skip_backoff")
            self.assertNotEqual(decisions[0], decisions[1])

            # The trace is one intact artifact with reasons + verify events.
            trace_path = Path(summary["trace"])
            self.assertTrue(verify(trace_path)["intact"])
            events = [
                json.loads(line)
                for line in trace_path.read_text(encoding="utf-8").splitlines()
            ]
            kinds = [e["event"] for e in events]
            self.assertEqual(kinds.count("plan_decision"), 9)
            self.assertEqual(kinds.count("verify_result"), 3)
            self.assertEqual(kinds.count("reflect"), 9)
            for event in events:
                if event["event"] == "plan_decision":
                    self.assertTrue(event["detail"]["reason"])
                if event["event"] == "verify_result":
                    self.assertTrue(event["detail"]["ok"])

            # Work products: 2 notes filed once (cycle 1), brief exists,
            # cycle-2 run filed nothing new (all duplicates).
            notes = list((root / "library" / "notes").glob("*.md"))
            self.assertEqual(len(notes), 2)
            briefs = list((root / "library").glob("brief-*.md"))
            self.assertEqual(len(briefs), 1)
            summaries = [
                e["detail"] for e in events if e["event"] == "run_summary"
            ]
            self.assertEqual(summaries[0]["items_new"], 2)
            self.assertEqual(summaries[1]["items_new"], 0)
            self.assertEqual(summaries[1]["items_duplicate"], 2)


if __name__ == "__main__":
    unittest.main()
