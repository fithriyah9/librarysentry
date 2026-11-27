"""The autonomy loop: OBSERVE → PLAN → ACT → VERIFY → REFLECT, in code.

A single ``run`` (the orchestrator) is a worker: it checks every source
it is told to check. The loop is the agent around it:

- **OBSERVE** — read each source's stored state and what the library
  knows about its deadlines (nearest dated deadline; ambiguous deadlines
  awaiting escalation).
- **PLAN** — :mod:`librarysentry.agent.planner` decides per source:
  check / check with priority / escalate / skip (backoff) / skip
  (circuit open). Every decision is traced WITH its reason.
- **ACT** — one orchestrator run over exactly the sources PLAN chose,
  with escalated sources marked for the deep extraction pass.
- **VERIFY** — the cycle's own receipts are checked: the trace replays
  intact, the items filed match the items the dedupe phase called new
  or updated, the fetch layer reported.
- **REFLECT** — each checked source's outcome is folded back into its
  stored state (health, failure streak, next check, circuit breaker),
  traced per source. Skipped sources keep their state — that memory is
  what makes the next cycle decide differently.

Cycles repeat ``--cycles N`` times, ``--interval S`` seconds apart; the
kill switch is honoured before every cycle and during the wait. The
whole loop writes ONE trace file, so a multi-cycle run is a single
auditable artifact (see ``traces/autonomy_multicycle.jsonl``).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config
from ..killswitch import KillSwitch, KillSwitchEngaged
from ..orchestrator import Orchestrator
from ..store import Store
from ..trace import TraceLogger, verify
from .planner import PlannerConfig, plan_source, reflect_outcome

CHECK_ACTIONS = ("check", "check_priority", "escalate")


class AutonomyLoop:
    def __init__(
        self,
        cfg: Config,
        root: str | Path = ".",
        planner_cfg: PlannerConfig | None = None,
        sleeper=None,
        trace_filename: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.root = Path(root)
        self.planner_cfg = planner_cfg or PlannerConfig()
        self.sleeper = sleeper or self._sleep
        self.trace_filename = trace_filename
        self.switch = KillSwitch(self.root)
        self.store = Store(cfg.library_dir)

    def _sleep(self, seconds: float) -> None:
        """Interruptible wait between cycles (kill-switch checked)."""
        remaining = seconds
        while remaining > 0:
            self.switch.check()
            step = min(0.1, remaining)
            time.sleep(step)
            remaining -= step

    def run_cycles(self, cycles: int, interval: float = 0.0) -> dict:
        """Run ``cycles`` autonomy cycles. Returns a summary dict."""
        trace = TraceLogger(self.cfg.trace_dir, filename=self.trace_filename)
        summary = {"cycles": [], "outcome": "completed", "trace": str(trace.path)}
        try:
            if self.switch.is_stopped():
                trace.log("stopped", {"at": "loop_start"})
                summary["outcome"] = "refused: STOP is set"
                return summary
            trace.log(
                "loop_config",
                {
                    "cycles": cycles,
                    "interval_seconds": interval,
                    "planner": {
                        "backoff_base_seconds": self.planner_cfg.backoff_base_seconds,
                        "backoff_cap_seconds": self.planner_cfg.backoff_cap_seconds,
                        "circuit_failure_threshold": self.planner_cfg.circuit_failure_threshold,
                        "circuit_cooldown_seconds": self.planner_cfg.circuit_cooldown_seconds,
                        "priority_window_days": self.planner_cfg.priority_window_days,
                    },
                },
            )
            for cycle in range(1, cycles + 1):
                self.switch.check()
                result = self._run_cycle(trace, cycle)
                summary["cycles"].append(result)
                if result["outcome"] == "stopped":
                    summary["outcome"] = "stopped"
                    break
                if cycle < cycles and interval > 0:
                    trace.log(
                        "cycle_wait", {"cycle": cycle, "seconds": interval}
                    )
                    self.sleeper(interval)
        except KillSwitchEngaged:
            trace.log("stopped", {"at": "between_cycles"})
            summary["outcome"] = "stopped"
        finally:
            trace.close(summary["outcome"])
        return summary

    def _run_cycle(self, trace: TraceLogger, cycle: int) -> dict:
        now = datetime.now(timezone.utc)
        today = now.date()
        trace.log("cycle_start", {"cycle": cycle})

        # OBSERVE + PLAN -------------------------------------------------
        decisions = []
        for source in self.cfg.sources:
            if not source.enabled:
                continue
            state = self.store.get_source_state(source.name)
            decision = plan_source(
                source.name,
                state,
                now,
                nearest_deadline_days=self.store.nearest_deadline_days(
                    source.name, today
                ),
                pending_escalation=self.store.has_pending_escalation(source.name),
                cfg=self.planner_cfg,
            )
            decisions.append(decision)
            trace.log(
                "plan_decision",
                {"cycle": cycle, **decision.as_dict()},
            )
        to_check = {d.source for d in decisions if d.action in CHECK_ACTIONS}
        escalated = {d.source for d in decisions if d.escalated}

        # ACT ------------------------------------------------------------
        orch = None
        outcome = "completed"
        if to_check:
            orch = Orchestrator(
                self.cfg,
                trace,
                self.switch,
                store=self.store,
                source_filter=to_check,
                escalated_sources=escalated,
            )
            outcome = orch.run()
        else:
            trace.log("act_skipped", {"cycle": cycle, "reason": "no source due"})

        # VERIFY ---------------------------------------------------------
        checks = self._verify(trace, orch)
        trace.log("verify_result", {"cycle": cycle, **checks})

        # REFLECT --------------------------------------------------------
        for decision in decisions:
            if decision.source not in to_check:
                trace.log(
                    "reflect",
                    {
                        "cycle": cycle,
                        "source": decision.source,
                        "outcome": "skipped",
                        "action": decision.action,
                    },
                )
                continue
            source_outcome = (
                orch.source_outcomes.get(decision.source, "error")
                if orch is not None
                else "error"
            )
            state = self.store.get_source_state(decision.source)
            state = reflect_outcome(
                state,
                source_outcome,
                datetime.now(timezone.utc),
                error=(orch.source_errors.get(decision.source)
                       if orch is not None else None),
                cfg=self.planner_cfg,
            )
            self.store.save_source_state(state)
            trace.log(
                "reflect",
                {
                    "cycle": cycle,
                    "source": decision.source,
                    "outcome": source_outcome,
                    "state": state.as_dict(),
                },
            )
        trace.log("cycle_end", {"cycle": cycle, "outcome": outcome})
        return {
            "cycle": cycle,
            "outcome": outcome,
            "decisions": [d.as_dict() for d in decisions],
            "verify": checks,
        }

    def _verify(self, trace: TraceLogger, orch: Orchestrator | None) -> dict:
        """VERIFY: check the cycle's receipts before trusting them."""
        replay = verify(trace.path)
        if orch is None:
            return {
                "trace_intact": replay["intact"],
                "items_fresh": 0,
                "items_filed": 0,
                "filed_matches_fresh": True,
                "ok": replay["intact"],
            }
        filed_matches = orch.items_filed == (
            orch.items_new + orch.items_updated
        )
        return {
            "trace_intact": replay["intact"],
            "items_fresh": orch.items_new + orch.items_updated,
            "items_filed": orch.items_filed,
            "filed_matches_fresh": filed_matches,
            "fetch_reported": orch.fetch_stats is not None,
            "ok": replay["intact"] and filed_matches,
        }


def run_cycles(
    cfg: Config,
    cycles: int,
    interval: float = 0.0,
    root: str | Path = ".",
    planner_cfg: PlannerConfig | None = None,
    trace_filename: str | None = None,
) -> dict:
    """Convenience wrapper used by the CLI and the demo script."""
    loop = AutonomyLoop(
        cfg,
        root=root,
        planner_cfg=planner_cfg,
        trace_filename=trace_filename,
    )
    return loop.run_cycles(cycles, interval)
