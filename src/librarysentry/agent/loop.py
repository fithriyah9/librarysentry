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
- **GOALS (H20-H26)** — REFLECT also re-derives the loop's own work
  queue from the cycle's receipts: a source that 404s (or loses its
  deadline section) becomes a RECOVERY_GOAL, an urgent deadline that
  lacks details an ENRICHMENT_GOAL, a topic with thin coverage, an
  imminent target deadline or a dead citation a GAP_GOAL. The next
  cycle's PLAN pays for up to two open goals out of the same fetch
  budget (traced as ``goal_allocation``); goals are worked through the
  Keenable adapter between PLAN and ACT — candidates verified by
  token-overlap similarity, a verified recovery traced as
  ``AUTONOMOUS_SOURCE_HEAL`` — and everything they bring in enters
  ACT's pipeline as ordinary (untrusted, firewalled) items.

Cycles repeat ``--cycles N`` times, ``--interval S`` seconds apart; the
kill switch is honoured before every cycle and during the wait. The
whole loop writes ONE trace file, so a multi-cycle run is a single
auditable artifact (see ``traces/autonomy_multicycle.jsonl``).
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.parse
from dataclasses import replace as _replace
from datetime import datetime, timezone
from pathlib import Path

from .. import relevance as relevance_mod
from .. import watchers as watchers_mod
from ..config import Config, Source
from ..fetch import FetchError, Fetcher
from ..keenable import (
    KeenableAdapter,
    KeenableBudgetExceeded,
    KeenableError,
)
from ..killswitch import KillSwitch, KillSwitchEngaged
from ..monitor import StatusWriter, runtime_dir_for
from ..orchestrator import Orchestrator
from ..store import Store
from ..trace import TraceLogger, verify
from .planner import PlanInput, PlannerConfig, plan_cycle, reflect_outcome

CHECK_ACTIONS = ("check", "check_priority", "escalate", "probe")

# H20-H26 goal machinery: at most this many open goals are worked per
# cycle, and their Keenable calls + candidate fetches are paid out of
# the same cycle fetch budget PLAN gives the sources.
GOAL_MAX_PER_CYCLE = 2
# A recovery candidate must contain at least this share of the
# expected term set before the loop trusts it as the source reborn.
SIMILARITY_MIN = 0.25
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")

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
        keenable_adapter: KeenableAdapter | None = None,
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
        # H20-H26: the discovery adapter for goal work. Fixture mode
        # unless KEENABLE_API_KEY is set; the label is traced so no
        # surface can mistake a cassette replay for a live search.
        self.keenable = keenable_adapter or KeenableAdapter(
            max_calls_per_cycle=cfg.keenable_max_calls_per_cycle,
            root=root,
        )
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
                    "topics": [t.name for t in self.cfg.topics],
                    "keenable_mode": self.keenable.mode,
                    "keenable_label": self.keenable.label,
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
        self.keenable.begin_cycle()

        # OBSERVE --------------------------------------------------------
        network_ok = bool(self.network_probe())
        trace.log("observe", {"cycle": cycle, "network_ok": network_ok})
        inputs: list[PlanInput] = []
        states = {}
        prev_deadline_counts: dict[str, int] = {}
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
            prev_deadline_counts[source.name] = (
                self.store.source_deadline_count(source.name)
            )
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
        # Open goals compete for the same fetch budget as the sources:
        # each worked goal reserves one slot, and PLAN plans the
        # sources against what remains.
        open_goals = self.store.open_goals()
        goal_slots = min(
            len(open_goals),
            GOAL_MAX_PER_CYCLE,
            max(0, self.planner_cfg.max_fetches_per_cycle - 1),
        )
        effective_cfg = self.planner_cfg
        if goal_slots:
            effective_cfg = _replace(
                self.planner_cfg,
                max_fetches_per_cycle=max(
                    1, self.planner_cfg.max_fetches_per_cycle - goal_slots
                ),
            )
            trace.log(
                "goal_allocation",
                {
                    "cycle": cycle,
                    "goal_ids": [g["id"] for g in open_goals[:goal_slots]],
                    "slots": goal_slots,
                    "source_fetch_budget": effective_cfg.max_fetches_per_cycle,
                    "budget_total": self.planner_cfg.max_fetches_per_cycle,
                },
            )
        decisions = plan_cycle(inputs, now, effective_cfg)
        for decision in decisions:
            trace.log("plan_decision", {"cycle": cycle, **decision.as_dict()})
        to_check = {d.source for d in decisions if d.action in CHECK_ACTIONS}
        escalated = {d.source for d in decisions if d.escalated}

        # GOALS (the agency step between PLAN and ACT): work the
        # allocated goals through the Keenable adapter. Survivors are
        # Items entering ACT's pipeline like anything the watchers
        # found; a healed source's new URL is already in the config
        # when ACT reads it.
        discovered_items: list = []
        if goal_slots:
            goal_fetcher = Fetcher(self.cfg, switch=self.switch)
            for goal in open_goals[:goal_slots]:
                discovered_items.extend(
                    self._work_goal(trace, cycle, goal, states, goal_fetcher)
                )

        # ACT ------------------------------------------------------------
        orch = None
        outcome = "completed"
        if to_check or discovered_items:
            orch = Orchestrator(
                self.cfg,
                trace,
                self.switch,
                store=self.store,
                source_filter=to_check,
                escalated_sources=escalated,
                monitor=self.monitor,
                extra_items=discovered_items,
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
            topic_yield = (
                orch.topic_yield_by_source.get(decision.source)
                if orch is not None else None
            )
            was_boost = bool(states[decision.source].topic_boost)
            was_throttled = bool(states[decision.source].topic_throttled)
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
                topic_yield=topic_yield,
            )
            if topic_yield is not None:
                code = None
                if state.topic_boost and not was_boost:
                    code = "HIGH_TOPIC_YIELD_BM25"
                elif state.topic_throttled and not was_throttled:
                    code = "LOW_TOPIC_YIELD_DEMOTION"
                trace.log(
                    "topic_yield",
                    {
                        "cycle": cycle,
                        "source": decision.source,
                        "yield": topic_yield,
                        "zero_streak": state.topic_yield_streak,
                        "boost": bool(state.topic_boost),
                        "throttled": bool(state.topic_throttled),
                        "code": code,
                    },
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
        # REFLECT (goals): re-derive the loop's own work queue from
        # this cycle's receipts — dead sources, thin urgent deadlines,
        # topic gaps. Emitted goals are worked by a later cycle's PLAN.
        self._emit_goals(
            trace, cycle, decisions, outcomes, orch, states,
            prev_deadline_counts, today,
        )
        trace.log("cycle_end", {"cycle": cycle, "outcome": outcome})
        return {
            "cycle": cycle,
            "outcome": outcome,
            "decisions": [d.as_dict() for d in decisions],
            "verify": checks,
        }

    # ------------------------------------------------------------------
    # Goals: working them (Keenable) and emitting them (REFLECT)
    # ------------------------------------------------------------------

    def _work_goal(self, trace: TraceLogger, cycle: int, goal: dict,
                   states: dict, fetcher: Fetcher) -> list:
        """Work one open goal. Returns Items for ACT's pipeline.

        Every outcome is traced and the goal is closed with it —
        healed / enriched / not_found — except a budget refusal, which
        leaves the goal open for the next cycle.
        """
        detail = goal.get("detail") or {}
        query = detail.get("query") or self._default_query(goal)
        try:
            outcome = self.keenable.search(query)
        except KeenableBudgetExceeded as exc:
            trace.log("goal_deferred", {
                "cycle": cycle, "goal_id": goal["id"], "reason": str(exc)})
            return []
        except KeenableError as exc:
            trace.log("goal_error", {
                "cycle": cycle, "goal_id": goal["id"], "error": str(exc),
                "keenable_mode": self.keenable.mode})
            return []
        trace.log("keenable_search", {
            "cycle": cycle,
            "goal_id": goal["id"],
            "goal_kind": goal["kind"],
            "query": query,
            "mode": outcome.mode,
            "label": outcome.label,
            "calls_this_cycle": self.keenable.calls_this_cycle,
            "candidates": [c.as_dict() for c in outcome.candidates],
        })
        if goal["kind"] == "RECOVERY_GOAL":
            return self._work_recovery_goal(
                trace, cycle, goal, outcome.candidates, states, fetcher)
        # ENRICHMENT_GOAL / GAP_GOAL: bring in supporting material.
        items: list = []
        for candidate in outcome.candidates[:2]:
            body = self._candidate_body(trace, goal, candidate, fetcher)
            if body is None:
                continue
            items.extend(self._candidate_items(goal, candidate, body))
        if items:
            self.store.close_goal(
                goal["id"], "enriched",
                produced=[i.item_id for i in items], now=self._now())
            trace.log("goal_closed", {
                "cycle": cycle, "goal_id": goal["id"],
                "kind": goal["kind"], "outcome": "enriched",
                "produced": len(items)})
        else:
            self.store.close_goal(goal["id"], "not_found", now=self._now())
            trace.log("goal_closed", {
                "cycle": cycle, "goal_id": goal["id"],
                "kind": goal["kind"], "outcome": "not_found"})
        return items

    def _work_recovery_goal(self, trace: TraceLogger, cycle: int,
                            goal: dict, candidates: list, states: dict,
                            fetcher: Fetcher) -> list:
        detail = goal.get("detail") or {}
        expected = detail.get("expected_terms") or []
        source_name = goal.get("source")
        for candidate in candidates:
            body = self._candidate_body(trace, goal, candidate, fetcher)
            if body is None:
                continue
            ratio = relevance_mod.token_overlap_ratio(
                expected,
                f"{candidate.title} {candidate.snippet} {body[:4000]}",
            )
            trace.log("goal_candidate", {
                "cycle": cycle, "goal_id": goal["id"],
                "url": candidate.url, "similarity": ratio,
                "threshold": SIMILARITY_MIN})
            if ratio < SIMILARITY_MIN:
                continue
            items = self._candidate_items(goal, candidate, body)
            if not items:
                continue
            # The heal: the source's live URL moves (config for this
            # process, source_state for the record), traced as the
            # autonomous decision it is.
            old_url = detail.get("old_url")
            for source in self.cfg.sources:
                if source.name == source_name:
                    old_url = old_url or source.url
                    source.url = candidate.url
            if source_name in states:
                states[source_name].current_url = candidate.url
            trace.log("autonomous_source_heal", {
                "cycle": cycle,
                "code": "AUTONOMOUS_SOURCE_HEAL",
                "source": source_name,
                "old_url": old_url,
                "new_url": candidate.url,
                "similarity": ratio,
                "goal_id": goal["id"],
            })
            self.store.close_goal(
                goal["id"], "healed",
                produced=[i.item_id for i in items], now=self._now())
            trace.log("goal_closed", {
                "cycle": cycle, "goal_id": goal["id"],
                "kind": goal["kind"], "outcome": "healed",
                "produced": len(items)})
            return items
        self.store.close_goal(goal["id"], "not_found", now=self._now())
        trace.log("goal_closed", {
            "cycle": cycle, "goal_id": goal["id"],
            "kind": goal["kind"], "outcome": "not_found"})
        return []

    def _candidate_body(self, trace: TraceLogger, goal: dict, candidate,
                        fetcher: Fetcher) -> str | None:
        """The candidate's content: cassette bodies travel with the
        result; live candidates are fetched through the SAME guarded
        fetch layer as everything else (allowlist + SSRF apply — a
        result on a non-allowlisted host is refused and skipped)."""
        if candidate.body is not None:
            return candidate.body
        try:
            result = fetcher.fetch(candidate.url)
        except FetchError as exc:
            trace.log("goal_candidate_refused", {
                "goal_id": goal["id"], "url": candidate.url,
                "error": f"{type(exc).__name__}: {exc}"})
            return None
        return result.body.decode("utf-8", errors="replace")

    def _candidate_items(self, goal: dict, candidate, body: str) -> list:
        """Parse a verified candidate into Items for the pipeline.

        A recovered RSS source's candidate parses as a feed; anything
        else becomes one web item over the semantic scrub. Items are
        attributed to the goal's source (or its topic) and marked
        origin=keenable_goal so the brief can credit the discovery.
        """
        source_name = goal.get("source") or (
            f"topic:{goal['topic']}" if goal.get("topic") else "keenable"
        )
        meta = {"origin": "keenable_goal", "via_goal": goal["id"]}
        source_kind = (goal.get("detail") or {}).get("source_kind")
        if goal["kind"] == "RECOVERY_GOAL" and source_kind == "rss":
            try:
                raws = watchers_mod.parse_feed(body.encode("utf-8"))
            except watchers_mod.WatchError:
                raws = []
            items = []
            for raw in raws:
                items.append(watchers_mod.Item(
                    source=source_name,
                    kind="rss",
                    item_id=watchers_mod.item_identity(
                        source_name, raw["id"], raw["title"]),
                    title=raw["title"],
                    link=raw["link"] or candidate.url,
                    published=raw.get("published"),
                    content=raw.get("content", ""),
                    content_hash=watchers_mod.content_hash(
                        raw.get("content", "")),
                    meta=dict(meta),
                ))
            if items:
                return items
        if "<" in body and ">" in body:
            title, clean = watchers_mod.scrub_html(body)
        else:
            title, clean = candidate.title, body
        content = clean.strip()
        if not content:
            return []
        return [watchers_mod.Item(
            source=source_name,
            kind="web",
            item_id=watchers_mod.item_identity(
                source_name, candidate.url, title or candidate.title),
            title=title or candidate.title,
            link=candidate.url,
            published=None,
            content=content,
            content_hash=watchers_mod.content_hash(content),
            meta=dict(meta),
        )]

    def _default_query(self, goal: dict) -> str:
        bits = [goal.get("source") or "", goal.get("topic") or "",
                goal["kind"].replace("_GOAL", "").lower()]
        return " ".join(bit for bit in bits if bit).strip() or "library"

    def _expected_terms(self, source: Source) -> list[str]:
        """What a reborn source should look like: its name, the
        configured topic terms, and what it used to publish."""
        terms: list[str] = []
        terms += relevance_mod.tokenize(source.name.replace("-", " "))
        for topic in self.cfg.topics:
            terms += topic.terms()
        for title in self.store.item_titles_for_source(source.name):
            terms += relevance_mod.tokenize(title)
        return sorted(set(terms))

    def _emit_goals(self, trace: TraceLogger, cycle: int, decisions: list,
                    outcomes: dict, orch, states: dict,
                    prev_deadline_counts: dict, today) -> None:
        """REFLECT's goal derivation: turn this cycle's receipts into
        typed goals (deduplicated by the store while open)."""
        by_name = {s.name: s for s in self.cfg.sources if s.enabled}

        def emit(kind, key, reason, source=None, topic=None, detail=None):
            goal_id = self.store.add_goal(
                kind, key, reason, source=source, topic=topic,
                detail=detail, now=self._now())
            if goal_id is not None:
                trace.log("goal_emitted", {
                    "cycle": cycle, "goal_id": goal_id, "kind": kind,
                    "key": key, "source": source, "topic": topic,
                    "reason": reason})

        failed_urls: set[str] = set()
        for decision in decisions:
            name = decision.source
            outcome = outcomes.get(name)
            source = by_name.get(name)
            if source is None:
                continue
            if outcome == "error":
                error = (orch.source_errors.get(name) if orch else "") or ""
                low = error.lower()
                if "404" in error or "410" in error or "not found" in low:
                    failed_urls.add(source.url)
                    emit(
                        "RECOVERY_GOAL", f"recovery:{name}",
                        f"source failed ({error}); find a replacement URL",
                        source=name,
                        detail={
                            "old_url": source.url,
                            "source_kind": source.kind,
                            "query": f"{name} {source.url} replacement feed",
                            "expected_terms": self._expected_terms(source),
                        },
                    )
            if outcome in ("ok", "parse_anomaly"):
                prev = prev_deadline_counts.get(name, 0)
                if prev > 0 and self.store.source_deadline_count(name) == 0:
                    emit(
                        "RECOVERY_GOAL", f"recovery-section:{name}",
                        f"source lost its deadline section"
                        f" ({prev} deadline(s) on file before, 0 now)",
                        source=name,
                        detail={
                            "old_url": source.url,
                            "source_kind": source.kind,
                            "query": f"{name} deadlines announcements",
                            "expected_terms": self._expected_terms(source),
                        },
                    )
        for row in self.store.urgent_thin_deadlines(today, within_days=3):
            emit(
                "ENRICHMENT_GOAL", f"enrich:{row['item_id']}",
                f"deadline {row['due_date']} is inside 72h and lacks"
                f" details (ambiguous={bool(row['ambiguous'])},"
                f" link={'present' if row['item_link'] else 'missing'})",
                source=row["source"],
                detail={
                    "item_id": row["item_id"],
                    "due_date": row["due_date"],
                    "query": f"{row['item_title']} {row['due_date']}"
                             " registration details",
                    "expected_terms": self._expected_terms(
                        by_name[row["source"]]) if row["source"] in by_name
                    else [],
                },
            )
        for topic in self.cfg.topics:
            coverage = self.store.topic_note_count(
                topic.name, relevance_mod.RELEVANCE_THRESHOLD)
            days = None
            if topic.target_deadline:
                try:
                    from datetime import date as _date

                    days = (
                        _date.fromisoformat(topic.target_deadline) - today
                    ).days
                except ValueError:
                    days = None
            if (days is not None and 0 <= days < 7) or coverage < 3:
                emit(
                    "GAP_GOAL", f"gap:{topic.name}",
                    f"topic coverage is {coverage} relevant note(s)"
                    + (f"; target deadline in {days}d"
                       if days is not None else ""),
                    topic=topic.name,
                    detail={
                        "query": " ".join(topic.keywords)
                        + " supporting material",
                        "expected_terms": topic.terms(),
                    },
                )
            # Dead citation: a topic-relevant filed note citing a URL
            # that failed (404/410/not found) in this very cycle.
            if failed_urls:
                for note in self.store.filed_notes():
                    try:
                        scores = json.loads(note.get("topics") or "{}")
                    except ValueError:
                        continue
                    if scores.get(topic.name, 0.0) < \
                            relevance_mod.RELEVANCE_THRESHOLD:
                        continue
                    path = note.get("archive_path")
                    if not path:
                        continue
                    try:
                        text = Path(path).read_text(encoding="utf-8")
                    except OSError:
                        continue
                    dead = [u for u in _URL_RE.findall(text)
                            if u in failed_urls]
                    if dead:
                        emit(
                            "GAP_GOAL", f"gap-cite:{topic.name}:{dead[0]}",
                            f"filed note '{note['title']}' cites"
                            f" {dead[0]}, which failed this cycle",
                            source=note["source"], topic=topic.name,
                            detail={
                                "query": " ".join(topic.keywords)
                                + " replacement source",
                                "expected_terms": topic.terms(),
                                "dead_url": dead[0],
                            },
                        )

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
