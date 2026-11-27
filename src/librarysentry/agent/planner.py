"""The planner: PLAN and REFLECT of the autonomy loop, as pure functions.

PLAN decides, per source, what the next cycle does — and *why* — and
ranks the fetching decisions against a hard cycle budget
(``max_fetches_per_cycle``). PLAN never mutates state; every mutation
happens in REFLECT, so a cycle's decisions are reproducible from the
previous cycle's REFLECT output + now + network status.

Decision precedence (first match wins):

1. **Circuit breaker** — OPEN with cooldown running: ``skip_circuit_open``.
   OPEN with cooldown elapsed: ``probe`` (priority 20 + health).
   HALF_OPEN: a verification ``check`` (25 + health); one verified
   success closes the circuit, any failure re-opens it.
2. **Outage isolation** — remote source while the host network is down:
   ``skip_backoff`` with code ``NET_OFFLINE_DEFER`` and NO failure
   penalty in REFLECT. Local sources are unaffected.
3. **Escalation** — ambiguous deadlines pending, attempts left, cooldown
   elapsed: ``escalate`` (80, +20 if a deadline is near, + health).
   Escalations are item-targeted and bounded (max attempts, cooldown);
   an escalation fetch error is recorded on the item only, never on the
   parent source's failure streak.
4. **Failure backoff** — ``skip_backoff`` until the exponential backoff
   (300s × 2^n, cap 3600s) elapses. A routine not-due source is NOT a
   backoff: see 6.
5. **Deadline boost** — a dated deadline inside the 48h window (1h past
   grace): ``check_priority`` at 100 + urgency + health.
6. **Schedule** — due per the source's AIMD interval: ``check``
   (30 healthy / 15 previously failed, + staleness ≤ 20, + health);
   not due: ``wait_schedule`` — a normal wait, never a failure.

Over-budget fetch candidates become ``defer_budget`` with code
``CYCLE_BUDGET_EXHAUSTED``.

Topic yield (H20-H26) modifies the result: a source whose REFLECT
recorded it as a reliable topic producer (best BM25 score at or above
the relevance threshold) gets +25 priority on fetch decisions, with
HIGH_TOPIC_YIELD_BM25 named in the reason; a source throttled after 5
consecutive zero-relevance yields has its routine checks halved, with
LOW_TOPIC_YIELD_DEMOTION named. Both are inert when no topics are
configured — yields are simply never recorded.

REFLECT folds outcomes back: success restores health (+0.1), failure
costs 0.15 and grows the streak toward the circuit threshold (5);
empty polls widen the AIMD interval ×1.5 (cap 21600s), novel items
reset it to base, and a near deadline clamps it to 300s. A VERIFY
``parse_anomaly`` outcome (content fingerprint changed, zero items
parsed, historically chatty source) costs health like a failure but
never touches the failure streak — the source answered; its format
moved. An ``offline`` outcome (the loop's simultaneous-failure rule:
≥80% of a cycle's remote checks failed together, so the host network
is blamed, not the sources) touches nothing but the retry time.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from ..store import SourceState


@dataclass
class PlannerConfig:
    backoff_base_seconds: float = 300.0
    backoff_cap_seconds: float = 3600.0
    circuit_failure_threshold: int = 5
    circuit_cooldown_seconds: float = 14400.0  # base; doubles per trip
    circuit_cooldown_cap_seconds: float = 86400.0
    deadline_window_seconds: float = 172800.0  # 48h
    deadline_grace_past_seconds: float = 3600.0  # 1h
    boost_interval_seconds: float = 300.0
    base_interval_seconds: float = 1800.0
    max_interval_seconds: float = 21600.0
    escalation_max_attempts: int = 2
    escalation_cooldown_seconds: float = 900.0
    offline_retry_seconds: float = 300.0
    max_fetches_per_cycle: int = 8
    health_failure_delta: float = 0.15
    health_success_delta: float = 0.1
    # H20-H26 topic yield (relevance.py): a check whose best BM25 topic
    # score clears the threshold marks the source a reliable producer
    # (priority boost); five consecutive zero-relevance yields throttle
    # it. Inert when no topics are configured (yields stay None).
    topic_relevance_threshold: float = 1.0
    topic_boost_priority: float = 25.0
    topic_zero_yield_limit: int = 5


@dataclass
class Decision:
    source: str
    action: str  # check | check_priority | escalate | probe |
    #              skip_backoff | skip_circuit_open | wait_schedule | defer_budget
    reason: str
    priority: float = 0.0
    code: str | None = None
    escalated: bool = False

    @property
    def should_check(self) -> bool:
        return self.action in ("check", "check_priority", "escalate", "probe")

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "action": self.action,
            "reason": self.reason,
            "priority": round(self.priority, 2),
            "code": self.code,
            "escalated": self.escalated,
        }


@dataclass
class PlanInput:
    """Everything PLAN may look at for one source. Read-only."""

    source: str
    state: SourceState
    nearest_deadline_days: float | None
    pending_escalations: int
    network_ok: bool = True
    is_remote: bool = False


def _parse(stamp: str | None) -> datetime | None:
    if stamp is None:
        return None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _deadline_near(hours_until: float | None, cfg: PlannerConfig) -> bool:
    if hours_until is None:
        return False
    return (
        -cfg.deadline_grace_past_seconds / 3600.0
        <= hours_until
        <= cfg.deadline_window_seconds / 3600.0
    )


def plan_source(inp: PlanInput, now: datetime,
                cfg: PlannerConfig | None = None) -> Decision:
    """PLAN for one source. Pure: same inputs, same decision.

    Wraps the transport planner with the H20-H26 topic-yield memory:
    a source REFLECT marked as a reliable topic producer gets a
    priority boost (HIGH_TOPIC_YIELD_BM25) on its fetch decisions; a
    throttled source (5 consecutive zero-relevance yields) is demoted
    (LOW_TOPIC_YIELD_DEMOTION). Both flags are inert unless topics are
    configured and yields have actually been recorded.
    """
    cfg = cfg or PlannerConfig()
    decision = _plan_source_raw(inp, now, cfg)
    state = inp.state
    if decision.should_check and decision.action != "probe":
        if getattr(state, "topic_boost", False):
            decision = replace(
                decision,
                priority=decision.priority + cfg.topic_boost_priority,
                reason=decision.reason
                + " Topic-yield boost: this source reliably produces"
                  " on-topic items (HIGH_TOPIC_YIELD_BM25).",
            )
        if getattr(state, "topic_throttled", False) \
                and decision.action == "check":
            decision = replace(
                decision,
                priority=round(decision.priority * 0.5, 2),
                reason=decision.reason
                + " Demoted: 5 consecutive zero-relevance yields"
                  " (LOW_TOPIC_YIELD_DEMOTION).",
            )
    return decision


def _plan_source_raw(inp: PlanInput, now: datetime,
                     cfg: PlannerConfig | None = None) -> Decision:
    """PLAN for one source (transport state only). Pure."""
    cfg = cfg or PlannerConfig()
    state = inp.state
    source = inp.source
    hours_until = (
        None if inp.nearest_deadline_days is None
        else inp.nearest_deadline_days * 24.0
    )
    near = _deadline_near(hours_until, cfg)

    # 1. Circuit breaker state machine (OPEN + cooldown running is a
    # hard skip; the probe decision comes after the outage check so a
    # probe is never burned on a dead network).
    if state.circuit_state == "OPEN":
        until = _parse(state.circuit_open_until)
        if until is not None and now < until:
            return Decision(
                source, "skip_circuit_open",
                f"circuit OPEN after {state.consecutive_failures} consecutive"
                f" failures (trip #{state.circuit_trips}); cooldown until"
                f" {_iso(until)}",
                code="CIRCUIT_OPEN",
            )

    # 2. Outage isolation: remote sources defer without penalty.
    if inp.is_remote and not inp.network_ok:
        return Decision(
            source, "skip_backoff",
            "host network down — remote source deferred without penalty;"
            f" retry in {cfg.offline_retry_seconds:.0f}s",
            code="NET_OFFLINE_DEFER",
        )

    if state.circuit_state == "OPEN":
        return Decision(
            source, "probe",
            "circuit cooldown elapsed — HALF_OPEN probe",
            priority=20.0 + state.health, code="HALF_OPEN_PROBE",
        )
    if state.circuit_state == "HALF_OPEN":
        return Decision(
            source, "check",
            "HALF_OPEN — one verified success closes the circuit",
            priority=25.0 + state.health, code="HALF_OPEN_VERIFY",
        )

    # 3. Escalation (item-targeted, bounded).
    esc_until = _parse(state.escalation_cooldown_until)
    if (
        inp.pending_escalations > 0
        and state.escalation_attempts < cfg.escalation_max_attempts
        and (esc_until is None or now >= esc_until)
    ):
        priority = 80.0 + (20.0 if near else 0.0) + state.health
        return Decision(
            source, "escalate",
            f"{inp.pending_escalations} ambiguous deadline(s) pending"
            f" escalation (attempt {state.escalation_attempts + 1} of"
            f" {cfg.escalation_max_attempts}) — re-check now with the"
            " deep extraction pass",
            priority=priority, code="ESCALATE_FETCH", escalated=True,
        )

    # 4. Failure backoff.
    next_check = _parse(state.next_check_at)
    if next_check is not None and now < next_check and state.consecutive_failures > 0:
        remaining = int((next_check - now).total_seconds())
        return Decision(
            source, "skip_backoff",
            f"backing off after {state.consecutive_failures} consecutive"
            f" failure(s); next check in {remaining}s",
            code="BACKOFF",
        )

    # 5. Deadline boost.
    if near:
        window_h = cfg.deadline_window_seconds / 3600.0
        urgency = window_h - max(0.0, hours_until)
        if hours_until < 0:
            reason = (
                f"deadline {-hours_until:.0f}h OVERDUE (inside the 1h grace"
                " counts as near) — priority boost"
            )
        else:
            reason = (
                f"deadline in {hours_until:.0f}h (inside the 48h window)"
                " — priority boost"
            )
        return Decision(
            source, "check_priority", reason,
            priority=100.0 + urgency + state.health, code="PRIORITY_BOOST",
        )

    # 6. Schedule: due, or a plain wait.
    if state.last_check_at is None:
        return Decision(
            source, "check", "never checked — initial check",
            priority=30.0 + 20.0 + state.health, code="CHECK_NOW",
        )
    due_at = _parse(state.last_check_at) + timedelta(
        seconds=state.current_interval_s
    )
    if now >= due_at:
        base = 30.0 if state.consecutive_failures == 0 else 15.0
        staleness = min(20.0, (now - due_at).total_seconds() / 3600.0)
        return Decision(
            source, "check",
            f"due (interval {state.current_interval_s:.0f}s elapsed)",
            priority=base + staleness + state.health, code="CHECK_NOW",
        )
    return Decision(
        source, "wait_schedule",
        f"not due until {_iso(due_at)} (AIMD interval"
        f" {state.current_interval_s:.0f}s) — a normal wait, not a failure",
        code="WAIT_SCHEDULE",
    )


def plan_cycle(inputs: list[PlanInput], now: datetime,
               cfg: PlannerConfig | None = None) -> list[Decision]:
    """PLAN for a whole cycle: per-source decisions + the fetch budget.

    Fetch candidates are ranked by priority (ties broken by source name,
    deterministically); anything past ``max_fetches_per_cycle`` is
    deferred with code CYCLE_BUDGET_EXHAUSTED. Decisions are returned in
    input order.
    """
    cfg = cfg or PlannerConfig()
    decisions = [plan_source(inp, now, cfg) for inp in inputs]
    candidates = sorted(
        (d for d in decisions if d.should_check),
        key=lambda d: (-d.priority, d.source),
    )
    overflow = {d.source for d in candidates[cfg.max_fetches_per_cycle:]}
    result = []
    for decision in decisions:
        if decision.source in overflow:
            result.append(replace(
                decision,
                action="defer_budget",
                reason=(
                    f"cycle budget exhausted ({cfg.max_fetches_per_cycle}"
                    f" fetches); deferred {decision.action} at priority"
                    f" {decision.priority:.1f}"
                ),
                code="CYCLE_BUDGET_EXHAUSTED",
                escalated=False,
            ))
        else:
            result.append(decision)
    return result


def _trip(state: SourceState, now: datetime, cfg: PlannerConfig) -> None:
    state.circuit_trips += 1
    cooldown = min(
        cfg.circuit_cooldown_cap_seconds,
        cfg.circuit_cooldown_seconds * (2 ** (state.circuit_trips - 1)),
    )
    state.circuit_state = "OPEN"
    state.circuit_open_until = _iso(now + timedelta(seconds=cooldown))
    state.next_check_at = state.circuit_open_until


def reflect_outcome(
    state: SourceState,
    outcome: str,
    now: datetime,
    error: str | None = None,
    cfg: PlannerConfig | None = None,
    *,
    action: str | None = None,
    novel_items: int = 0,
    items_seen: int = 0,
    deadline_near: bool = False,
    topic_yield: float | None = None,
) -> SourceState:
    """REFLECT: fold one ACT outcome into the source's state.

    The ONLY place source state mutates. ``outcome`` is "ok", "error",
    "parse_anomaly" (VERIFY's verdict: the source answered but its items
    silently vanished — health cost, no failure streak), or "offline"
    (the loop's outage rule decided the failure was the host network's,
    not this source's — no health, streak or circuit effect at all).
    """
    cfg = cfg or PlannerConfig()
    state.total_checks += 1
    state.last_check_at = _iso(now)
    state.last_outcome = outcome
    state.ewma_items_seen = 0.7 * state.ewma_items_seen + 0.3 * items_seen

    if action == "escalate":
        # An attempt happened regardless of its result; the cooldown is
        # what keeps escalation from becoming a loop.
        state.escalation_attempts += 1
        state.escalation_cooldown_until = _iso(
            now + timedelta(seconds=cfg.escalation_cooldown_seconds)
        )

    if outcome == "ok":
        state.health = min(1.0, state.health + cfg.health_success_delta)
        state.last_error = None
        # H20-H26 topic yield: fold this check's best BM25 topic score
        # into the source's producer memory. A relevant yield marks a
        # reliable producer (boost) and clears any throttle; a
        # zero-relevance yield grows the streak toward throttling.
        if topic_yield is not None:
            state.last_topic_yield = topic_yield
            if topic_yield >= cfg.topic_relevance_threshold:
                state.topic_boost = True
                state.topic_throttled = False
                state.topic_yield_streak = 0
            elif topic_yield <= 0.05:
                state.topic_yield_streak += 1
                if state.topic_yield_streak >= cfg.topic_zero_yield_limit:
                    state.topic_throttled = True
                    state.topic_boost = False
        if state.circuit_state == "OPEN":
            # The probe passed; one more verified success closes it.
            state.circuit_state = "HALF_OPEN"
            state.circuit_open_until = None
            state.next_check_at = None
        elif state.circuit_state == "HALF_OPEN":
            state.circuit_state = "CLOSED"
            state.circuit_trips = 0
            state.consecutive_failures = 0
            state.circuit_open_until = None
            state.next_check_at = None
        else:
            state.consecutive_failures = 0
            state.next_check_at = None
            state.circuit_open_until = None
        # AIMD cadence.
        if novel_items > 0:
            state.consecutive_empty = 0
            state.current_interval_s = state.base_interval_s
        else:
            state.consecutive_empty += 1
            state.current_interval_s = min(
                cfg.max_interval_seconds, state.current_interval_s * 1.5
            )
        if deadline_near:
            state.current_interval_s = min(
                state.current_interval_s, cfg.boost_interval_seconds
            )
    elif outcome == "parse_anomaly":
        state.health = max(0.0, state.health - cfg.health_failure_delta)
        state.last_error = error or "parse anomaly"
    elif outcome == "offline":
        # Outage isolation, decided by the loop's REFLECT ratio rule
        # (>=80% of the cycle's remote checks failed together): the
        # source did not fail — the network did. No health delta, no
        # failure streak, no circuit movement; just a short retry.
        state.last_error = error or "host network outage (inferred)"
        state.next_check_at = _iso(
            now + timedelta(seconds=cfg.offline_retry_seconds)
        )
    else:  # error
        state.last_error = error
        if action == "escalate":
            # Item-targeted: the escalation's failure is recorded on the
            # item (deadline stays pending), NEVER on the feed's streak.
            pass
        else:
            state.total_failures += 1
            state.consecutive_failures += 1
            state.health = max(0.0, state.health - cfg.health_failure_delta)
            if state.circuit_state in ("OPEN", "HALF_OPEN"):
                _trip(state, now, cfg)
            elif state.consecutive_failures >= cfg.circuit_failure_threshold:
                _trip(state, now, cfg)
            else:
                backoff = min(
                    cfg.backoff_cap_seconds,
                    cfg.backoff_base_seconds
                    * (2 ** (state.consecutive_failures - 1)),
                )
                state.next_check_at = _iso(now + timedelta(seconds=backoff))
    return state
