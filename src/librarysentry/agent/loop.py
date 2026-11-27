"""The autonomy loop: OBSERVE → PLAN → ACT → VERIFY → REFLECT, in code.

A single ``run`` (the orchestrator) is a worker: it checks every source
it is told to check. The loop is the agent around it:

- **OBSERVE** — read each source's stored state and what the library
  knows about its deadlines (nearest dated deadline; ambiguous deadlines
  awaiting escalation), and probe the host network once: if it is down,
  remote sources defer without penalty while local sources still run.
- **PLAN** — :mod:`librarysentry.agent.planner` decides per source
  (check / priority boost / escalate / probe / backoff / wait / defer),
  ranked against the cycle's fetch budget. Every decision is traced
  WITH its reason and priority. PLAN is read-only.
- **ACT** — one orchestrator run over exactly the sources PLAN chose,
  with escalated sources marked for the deep extraction pass.
- **VERIFY** — the cycle's own receipts are checked: the trace replays
  intact, the items filed match the items dedupe called new or updated,
  and per source a PARSE_ANOMALY is raised when the raw content changed
  but zero items parsed out of a historically chatty source.
- **REFLECT** — the only place state mutates: each checked source's
  outcome is folded into its stored state (health, failure streak,
  circuit breaker, AIMD interval, escalation bookkeeping), the nearest
  deadline and content fingerprint are materialized onto the state, and
  everything is traced per source. Skipped sources keep their state —
  that memory is what makes the next cycle decide differently, and any
  cycle's decisions can be replayed from the previous cycle's REFLECT
  output alone. REFLECT also applies the outage ratio rule: when ≥80%
  of the cycle's remote checks (≥3) failed together, those failures are
  reclassified ``offline`` — the network is blamed, not the sources.
  The OBSERVE DNS probe remains as the cheap pre-cycle check; the two
  are complementary (the probe sees a dead network before any fetch is
  spent, the ratio rule sees one that dies mid-cycle or resolves DNS
  while connections fail).

Cycles repeat ``--cycles N`` times, ``--interval S`` seconds apart; the
kill switch is honoured before every cycle and during the wait. The
whole loop writes ONE trace file, so a multi-cycle run is a single
auditable artifact (see ``traces/autonomy_multicycle.jsonl``).
"""

from __future__ import annotations

import socket
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config, Source
from ..killswitch import KillSwitch, KillSwitchEngaged
from ..monitor import StatusWriter, runtime_dir_for
from ..orchestrator import Orchestrator
from ..store import Store
from ..trace import TraceLogger, verify
from .planner import PlanInput, PlannerConfig, plan_cycle, reflect_outcome

CHECK_ACTIONS = ("check", "check_priority", "escalate", "probe")

# Outage rule (REFLECT): when at least OUTAGE_MIN_SOURCES remote sources
# were checked in one cycle and at least OUTAGE_FAILURE_RATIO of them
# failed, the failures are blamed on the host network, not the sources —
# their outcomes become "offline" (no health/streak/circuit effect).
# This complements the OBSERVE DNS probe: the probe catches a network
# that is already dead before the cycle starts; the ratio rule catches
# one that dies (or whose DNS still resolves while connections fail)
# mid-cycle, from the cycle's own receipts.
OUTAGE_MIN_SOURCES = 3
OUTAGE_FAILURE_RATIO = 0.8


def _is_remote(source: Source) -> bool:
    if source.kind not in ("rss", "web"):
        return False
    return urllib.parse.urlparse(source.url).scheme in ("http", "https")


def default_network_probe(cfg: Config) -> bool:
    """True unless a remote source exists and its host won't resolve.

    Local-only configurations (the offline samples, judge sandboxes)
    have nothing to probe and are always "online". One DNS lookup,
    2s timeout; the probe never fetches content.
    """
    for source in cfg.sources:
        if not source.enabled or not _is_remote(source):
            continue
        host = urllib.parse.urlparse(source.url).hostname
        if host is None:
            continue
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            return True
        except OSError:
            return False
    return True


class AutonomyLoop:
    def __init__(
        self,
        cfg: Config,
        root: str | Path = ".",
        planner_cfg: PlannerConfig | None = None,
        sleeper=None,
        trace_filename: str | None = None,
        network_probe=None,
        now_fn=None,
    ) -> None:
        self.cfg = cfg
        self.root = Path(root)
        self.planner_cfg = planner_cfg or PlannerConfig()
        self.sleeper = sleeper or self._sleep
        self.trace_filename = trace_filename
        self.network_probe = network_probe or (
            lambda: default_network_probe(self.cfg)
        )
        # Injectable clock: the demo harness runs a virtual clock so a
        # 3-cycle trace spanning minutes of schedule time is produced in
        # seconds; production runs use the wall clock. loop_config in
        # the trace says which was used.
        self._now_fn = now_fn
        self.switch = KillSwitch(self.root)
        self.store = Store(cfg.library_dir)
        # Set by run_cycles (one StatusWriter per loop run, shared with
        # each cycle's orchestrator); None outside a loop run.
        self.monitor: StatusWriter | None = None

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        return datetime.now(timezone.utc)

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
        self.monitor = StatusWriter(
            runtime_dir_for(self.cfg.trace_dir),
            run_id=trace.run_id,
            switch=self.switch,
        )
        summary = {"cycles": [], "outcome": "completed", "trace": str(trace.path)}
        try:
            if self.switch.is_stopped():
                trace.log("stopped", {"at": "loop_start"})
                summary["outcome"] = "refused: STOP is set"
                self.monitor.update(state="HALTED")
                return summary
            trace.log(
                "loop_config",
                {
                    "cycles": cycles,
                    "interval_seconds": interval,
                    "time_source": "injected" if self._now_fn else "wall_clock",
                    "planner": {
                        "backoff_base_seconds": self.planner_cfg.backoff_base_seconds,
                        "backoff_cap_seconds": self.planner_cfg.backoff_cap_seconds,
                        "circuit_failure_threshold": self.planner_cfg.circuit_failure_threshold,
                        "circuit_cooldown_seconds": self.planner_cfg.circuit_cooldown_seconds,
                        "deadline_window_seconds": self.planner_cfg.deadline_window_seconds,
                        "base_interval_seconds": self.planner_cfg.base_interval_seconds,
                        "max_fetches_per_cycle": self.planner_cfg.max_fetches_per_cycle,
                        "escalation_max_attempts": self.planner_cfg.escalation_max_attempts,
                    },
                },
            )
            for cycle in range(1, cycles + 1):
                self.switch.check()
                self.monitor.update(state="running", cycle=cycle)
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
            self.monitor.update(
                state="HALTED" if summary["outcome"] == "stopped"
                else summary["outcome"])
            trace.close(summary["outcome"])
        return summary

    def _run_cycle(self, trace: TraceLogger, cycle: int) -> dict:
        now = self._now()
        today = now.date()
        trace.log("cycle_start", {"cycle": cycle})

        # OBSERVE --------------------------------------------------------
        network_ok = bool(self.network_probe())
        trace.log("observe", {"cycle": cycle, "network_ok": network_ok})
        inputs: list[PlanInput] = []
        states = {}
        for source in self.cfg.sources:
            if not source.enabled:
                continue
            state = self.store.get_source_state(source.name)
            if state.last_check_at is None:
                # First sight of this source: seed its AIMD cadence from
                # the planner config (afterwards the state owns it).
                state.base_interval_s = self.planner_cfg.base_interval_seconds
                state.current_interval_s = self.planner_cfg.base_interval_seconds
            states[source.name] = state
            inputs.append(PlanInput(
                source=source.name,
                state=state,
                nearest_deadline_days=self.store.nearest_deadline_days(
                    source.name, today
                ),
                pending_escalations=self.store.pending_escalation_count(
                    source.name
                ),
                network_ok=network_ok,
                is_remote=_is_remote(source),
            ))

        # PLAN -----------------------------------------------------------
        decisions = plan_cycle(inputs, now, self.planner_cfg)
        for decision in decisions:
            trace.log("plan_decision", {"cycle": cycle, **decision.as_dict()})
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
                monitor=self.monitor,
            )
            outcome = orch.run()
        else:
            trace.log("act_skipped", {"cycle": cycle, "reason": "no source due"})

        # VERIFY ---------------------------------------------------------
        checks = self._verify(trace, orch, states)
        trace.log("verify_result", {"cycle": cycle, **checks})
        anomalies = set(checks.get("parse_anomalies", []))

        # REFLECT --------------------------------------------------------
        # Fold every checked source's raw outcome first (VERIFY's
        # parse-anomaly verdict included), then apply the outage rule
        # before any state mutates: if >=80% of this cycle's remote
        # checks failed together (and at least 3 were checked), those
        # failures are the host network's, not the sources'.
        outcomes: dict[str, str] = {}
        for decision in decisions:
            if decision.source not in to_check:
                continue
            raw = (
                orch.source_outcomes.get(decision.source, "error")
                if orch is not None
                else "error"
            )
            if raw == "ok" and decision.source in anomalies:
                raw = "parse_anomaly"
            outcomes[decision.source] = raw
        remote_by_name = {
            s.name: _is_remote(s) for s in self.cfg.sources if s.enabled
        }
        remote_checked = [
            name for name, oc in outcomes.items()
            if remote_by_name.get(name)
        ]
        remote_failed = [
            name for name in remote_checked if outcomes[name] == "error"
        ]
        if (
            len(remote_checked) >= OUTAGE_MIN_SOURCES
            and len(remote_failed) / len(remote_checked) >= OUTAGE_FAILURE_RATIO
        ):
            trace.log(
                "outage_detected",
                {
                    "cycle": cycle,
                    "remote_checked": len(remote_checked),
                    "remote_failed": len(remote_failed),
                    "ratio": round(
                        len(remote_failed) / len(remote_checked), 3),
                    "rule": (
                        f">={OUTAGE_FAILURE_RATIO:.0%} of "
                        f">={OUTAGE_MIN_SOURCES} remote checks failed "
                        "together — failures reclassified as offline "
                        "(no health/streak penalty)"
                    ),
                    "sources": remote_failed,
                },
            )
            for name in remote_failed:
                outcomes[name] = "offline"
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
            source_outcome = outcomes[decision.source]
            seen = (
                sum(1 for item in orch.items if item.source == decision.source)
                if orch is not None
                else 0
            )
            novel = orch.fresh_by_source.get(decision.source, 0) if orch else 0
            nearest_days = self.store.nearest_deadline_days(
                decision.source, self._now().date()
            )
            state = reflect_outcome(
                states[decision.source],
                source_outcome,
                self._now(),
                error=(orch.source_errors.get(decision.source)
                       if orch is not None else None),
                cfg=self.planner_cfg,
                action=decision.action,
                novel_items=novel,
                items_seen=seen,
                deadline_near=(
                    nearest_days is not None
                    and -self.planner_cfg.deadline_grace_past_seconds / 3600.0
                    <= nearest_days * 24.0
                    <= self.planner_cfg.deadline_window_seconds / 3600.0
                ),
            )
            # Materialize what the next cycle's PLAN will read.
            state.nearest_deadline_at = self.store.nearest_deadline_iso(
                decision.source
            )
            state.pending_escalations = self.store.pending_escalation_count(
                decision.source
            )
            if orch is not None and decision.source in orch.source_fingerprints:
                state.content_fingerprint = orch.source_fingerprints[
                    decision.source
                ]
            self.store.save_source_state(state, self._now())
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

    def _verify(self, trace: TraceLogger, orch: Orchestrator | None,
                states: dict) -> dict:
        """VERIFY: check the cycle's receipts before trusting them."""
        replay = verify(trace.path)
        if orch is None:
            return {
                "trace_intact": replay["intact"],
                "items_fresh": 0,
                "items_filed": 0,
                "filed_matches_fresh": True,
                "parse_anomalies": [],
                "ok": replay["intact"],
            }
        # A policy-gated write is a completed filing decision, not a
        # missing file: the note was deliberately not overwritten.
        filed_matches = (orch.items_filed + orch.items_gated) == (
            orch.items_new + orch.items_updated
        )
        anomalies = []
        for source, fingerprint in orch.source_fingerprints.items():
            state = states.get(source)
            if state is None:
                continue
            seen = sum(1 for item in orch.items if item.source == source)
            if (
                state.content_fingerprint is not None
                and fingerprint != state.content_fingerprint
                and seen == 0
                and state.ewma_items_seen >= 2.0
            ):
                anomalies.append(source)
        return {
            "trace_intact": replay["intact"],
            "items_fresh": orch.items_new + orch.items_updated,
            "items_filed": orch.items_filed,
            "filed_matches_fresh": filed_matches,
            "fetch_reported": orch.fetch_stats is not None,
            "parse_anomalies": anomalies,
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
