#!/usr/bin/env python3
"""Generate traces/autonomy_multicycle.jsonl — the autonomy proof artifact.

Runs the real AutonomyLoop for 3 cycles over the fixtures in
data/multicycle/ (9 sources: one with a year-less deadline, one DEAD
source whose file is missing, two always-empty feeds, one malformed
feed, four routine feeds) in a temp workspace, then copies the single
trace into traces/.

The loop runs on a VIRTUAL clock (declared as time_source="injected" in
the trace's loop_config): the demo planner config uses second-scale
intervals (base 3s, backoff base 3s) and the clock advances +4s / +5s
between cycles, so schedule-driven decisions that would take minutes of
wall time happen in seconds. All decision, dedupe, archive, goal and
trace code paths are the production ones; only the clock and the
planner's time constants are demo-scaled. Keenable runs in
SANDBOX_FIXTURE_MODE (no API key): the cassette lives in the temp
workspace and every search event in the trace carries that label.

Expected decision story (asserted below):
- cycle 1: everything checks; the cycle budget (8) defers routine-4;
  amb-feed files an item with an ambiguous (year-less) deadline;
  dead-feed's file is missing -> REFLECT emits a RECOVERY_GOAL, and the
  thin topic coverage emits a GAP_GOAL.
- cycle 2 (+4s): PLAN reserves 2 budget slots for the goals. The
  recovery goal's Keenable candidate verifies by token overlap ->
  AUTONOMOUS_SOURCE_HEAL moves dead-feed onto the recovered fixture,
  and ACT checks it clean in the same cycle; the gap goal brings in
  supporting material (enriched). amb-feed ESCALATES ahead of
  schedule; the deep pass resolves its deadline to an explicit date;
  the empty feeds WAIT_SCHEDULE (AIMD widened to 4.5s).
- cycle 3 (+9s): amb-feed's now-explicit deadline is inside the 48h
  window -> PRIORITY_BOOST ranked first; the urgent, still-ambiguous
  deadline emitted an ENRICHMENT_GOAL in cycle 2, which cycle 3 works
  (session details discovered and filed).

Date sensitivity: the amb-feed pivot ("29 November" resolving into the
48h window) assumes the demo is generated in late November 2026, like
the original artifact.

Usage: python3 scripts/multicycle_demo.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from librarysentry.agent.loop import AutonomyLoop  # noqa: E402
from librarysentry.agent.planner import PlannerConfig  # noqa: E402
from librarysentry.config import load_config  # noqa: E402

SOURCES = [
    ("amb-feed", "feed-amb.xml"),
    ("empty-feed", "feed-empty.xml"),
    ("flaky-feed", "feed-flaky.xml"),
    ("quiet-feed", "feed-quiet.xml"),
] + [(f"routine-{n}", f"feed-routine-{n}.xml") for n in range(1, 5)]
# dead-feed is configured but its file is deliberately absent.
DEAD_SOURCE = ("dead-feed", "feed-gone.xml")

CONFIG = """\
[run]
max_items_per_run = 50
fetch_timeout_seconds = 10
fetch_retries = 2

[paths]
library_dir = "library"
trace_dir = "traces"
watch_dir = "fixtures"

[llm]
enabled = false

{sources}

[[topics]]
name = "study circle"
keywords = ["study circle", "registration"]
target_deadline = "{target_deadline}"

[allowlist]
hosts = []
"""

GUIDE_PAGE = (
    "<html><head><title>Study circle registration guide</title></head>"
    "<body><h1>Study circle registration, step by step</h1>"
    "<p>Supporting material for study circle organisers: publish the "
    "registration deadline early and confirm every registration.</p>"
    "</body></html>"
)

DETAILS_PAGE = (
    "<html><head><title>Study circle session details</title></head>"
    "<body><h1>Session details</h1>"
    "<p>The study circle meets in Room 2 of the public library. "
    "Registration details: bring your reading notes and confirm "
    "attendance before the session.</p></body></html>"
)


class VirtualClock:
    """now() for the loop; sleeper() advances it on a fixed schedule."""

    def __init__(self, start: datetime, advances: list[float]) -> None:
        self._now = start
        self._advances = list(advances)

    def now(self) -> datetime:
        return self._now

    def sleep(self, _seconds: float) -> None:
        if self._advances:
            self._now += timedelta(seconds=self._advances.pop(0))


def main() -> int:
    fixtures = REPO / "data" / "multicycle"
    recovered_text = (fixtures / "feed-recovered.xml").read_text(
        encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "fixtures").mkdir()
        for _name, filename in SOURCES:
            shutil.copy(fixtures / filename, ws / "fixtures" / filename)
        shutil.copy(fixtures / "feed-recovered.xml",
                    ws / "fixtures" / "feed-recovered.xml")
        # Keenable cassette (SANDBOX_FIXTURE_MODE): the recovery
        # candidate's body is the recovered feed itself.
        cassette_dir = ws / "tests" / "fixtures"
        cassette_dir.mkdir(parents=True)
        cassette = {
            "version": 1,
            "queries": [
                {"match": "replacement feed", "results": [{
                    "title": "Study Circle Announcements (mirror)",
                    "url": "fixtures/feed-recovered.xml",
                    "snippet": "Mirror of the study circle feed.",
                    "body": recovered_text,
                }]},
                {"match": "supporting material", "results": [{
                    "title": "Study circle registration guide",
                    "url": "https://example.org/guides/study-circle",
                    "snippet": "Registration supporting material.",
                    "body": GUIDE_PAGE,
                }]},
                {"match": "registration details", "results": [{
                    "title": "Study circle session details",
                    "url": "https://example.org/study-circle/session-details",
                    "snippet": "Venue and registration details.",
                    "body": DETAILS_PAGE,
                }]},
            ],
        }
        (cassette_dir / "keenable_cassettes.json").write_text(
            json.dumps(cassette), encoding="utf-8")
        all_sources = SOURCES + [DEAD_SOURCE]
        sources_toml = "\n".join(
            f'[[sources]]\nname = "{name}"\nkind = "rss"\n'
            f'url = "fixtures/{filename}"\nenabled = true\n'
            for name, filename in all_sources
        )
        target = (date.today() + timedelta(days=30)).isoformat()
        (ws / "config.toml").write_text(
            CONFIG.format(sources=sources_toml, target_deadline=target),
            encoding="utf-8",
        )
        old_cwd = Path.cwd()
        os.chdir(ws)
        try:
            cfg = load_config(ws / "config.toml")
            clock = VirtualClock(datetime.now(timezone.utc), [4.0, 5.0])
            loop = AutonomyLoop(
                cfg,
                root=ws,
                planner_cfg=PlannerConfig(
                    base_interval_seconds=3.0,
                    backoff_base_seconds=3.0,
                ),
                sleeper=clock.sleep,
                now_fn=clock.now,
                trace_filename="autonomy_multicycle.jsonl",
            )
            summary = loop.run_cycles(3, interval=1)
        finally:
            os.chdir(old_cwd)
        produced = ws / "traces" / "autonomy_multicycle.jsonl"
        target_path = REPO / "traces" / "autonomy_multicycle.jsonl"
        shutil.copy(produced, target_path)
        events = [
            json.loads(line)
            for line in produced.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    print(f"outcome: {summary['outcome']}")
    matrix = []
    for cycle in summary["cycles"]:
        row = {d["source"]: d["action"] for d in cycle["decisions"]}
        matrix.append(row)
        print(f"cycle {cycle['cycle']}: {row}")
    # The original autonomy pivot, unchanged.
    assert matrix[0]["amb-feed"] == "check"
    assert matrix[0]["routine-4"] == "defer_budget"
    assert matrix[1]["amb-feed"] == "escalate"
    assert matrix[1]["empty-feed"] == "wait_schedule"
    assert matrix[2]["amb-feed"] == "check_priority"
    # The H20-H26 agency pivot: goal emitted -> healed -> verified.
    assert matrix[0]["dead-feed"] == "check"  # fails: file missing
    assert matrix[1]["dead-feed"] == "check"  # healed URL, checks clean
    by_event = {}
    for event in events:
        by_event.setdefault(event["event"], []).append(event["detail"])
    emitted = by_event.get("goal_emitted", [])
    assert any(d["kind"] == "RECOVERY_GOAL" for d in emitted), emitted
    assert any(d["kind"] == "GAP_GOAL" for d in emitted), emitted
    heals = by_event.get("autonomous_source_heal", [])
    assert len(heals) == 1 and heals[0]["new_url"] == \
        "fixtures/feed-recovered.xml", heals
    closed = by_event.get("goal_closed", [])
    assert any(d["outcome"] == "healed" for d in closed), closed
    assert any(d["outcome"] == "enriched" for d in closed), closed
    searches = by_event.get("keenable_search", [])
    assert searches and all(
        s["label"] == "[KEENABLE: SANDBOX_FIXTURE_MODE]" for s in searches
    ), searches
    reflects = [d for d in by_event.get("reflect", [])
                if d.get("source") == "dead-feed"]
    assert reflects[0]["outcome"] == "error", reflects
    assert reflects[-1]["outcome"] == "ok", reflects
    assert reflects[-1]["state"]["current_url"] == \
        "fixtures/feed-recovered.xml", reflects
    print(f"pivot verified — artifact: {target_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
