#!/usr/bin/env python3
"""Generate traces/autonomy_multicycle.jsonl — the autonomy proof artifact.

Runs the real AutonomyLoop for 3 cycles over the fixtures in
data/multicycle/ (10 sources: one with a year-less deadline, two
always-empty feeds, one malformed feed, six routine feeds) in a temp
workspace, then copies the single trace into traces/.

The loop runs on a VIRTUAL clock (declared as time_source="injected" in
the trace's loop_config): the demo planner config uses second-scale
intervals (base 3s, backoff base 3s) and the clock advances +4s / +5s
between cycles, so schedule-driven decisions that would take minutes of
wall time happen in seconds. All decision, dedupe, archive and trace
code paths are the production ones; only the clock and the planner's
time constants are demo-scaled.

Expected decision story (asserted below):
- cycle 1: everything checks; the cycle budget (8) defers routine-5/6;
  amb-feed files an item with an ambiguous (year-less) deadline;
  flaky-feed fails and backs off 3s.
- cycle 2 (+4s): amb-feed ESCALATES ahead of schedule; the deep pass
  resolves its deadline to an explicit date; the empty feeds
  WAIT_SCHEDULE (their AIMD interval widened to 4.5s); flaky-feed fails
  again and its backoff doubles to 6s.
- cycle 3 (+9s): amb-feed's now-explicit deadline is inside the 48h
  window -> PRIORITY_BOOST ranked first; 9 candidates for 8 fetch slots
  -> routine-4 (checked in cycles 1 and 2) is DEFER_BUDGET;
  flaky-feed is still backing off.

Usage: python3 scripts/multicycle_demo.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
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
] + [(f"routine-{n}", f"feed-routine-{n}.xml") for n in range(1, 7)]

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

[allowlist]
hosts = []
"""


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
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "fixtures").mkdir()
        for _name, filename in SOURCES:
            shutil.copy(fixtures / filename, ws / "fixtures" / filename)
        sources_toml = "\n".join(
            f'[[sources]]\nname = "{name}"\nkind = "rss"\n'
            f'url = "fixtures/{filename}"\nenabled = true\n'
            for name, filename in SOURCES
        )
        (ws / "config.toml").write_text(
            CONFIG.format(sources=sources_toml), encoding="utf-8"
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
        target = REPO / "traces" / "autonomy_multicycle.jsonl"
        shutil.copy(produced, target)

    print(f"outcome: {summary['outcome']}")
    matrix = []
    for cycle in summary["cycles"]:
        row = {d["source"]: d["action"] for d in cycle["decisions"]}
        matrix.append(row)
        print(f"cycle {cycle['cycle']}: {row}")
    assert matrix[0]["amb-feed"] == "check"
    assert matrix[0]["routine-6"] == "defer_budget"
    assert matrix[1]["amb-feed"] == "escalate"
    assert matrix[1]["empty-feed"] == "wait_schedule"
    assert matrix[1]["flaky-feed"] == "check"  # retried, fails, backoff x2
    assert matrix[2]["amb-feed"] == "check_priority"
    assert matrix[2]["routine-4"] == "defer_budget"
    assert matrix[2]["flaky-feed"] == "skip_backoff"
    print(f"pivot verified — artifact: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
