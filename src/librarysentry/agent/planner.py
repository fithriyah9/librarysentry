"""The planner: PLAN and REFLECT of the autonomy loop, as pure functions.

PLAN decides, per source, what the next cycle does — and *why*. Every
decision is a function of the source's stored state (health, consecutive
failures, backoff / circuit-breaker timestamps) plus what the library
knows about its deadlines (nearest dated deadline, ambiguous deadlines
awaiting escalation). The loop traces every decision with its reason, so
the autonomy is auditable, not asserted.

Decision precedence (first match wins):

1. **skip_circuit_open** — the circuit breaker tripped after repeated
   failures and its cooldown has not elapsed. (Once it has, the source
   gets one trial check: ``check`` with a circuit reason.)
2. **escalate** — an ambiguous deadline from this source has not been
   escalated yet. Escalation overrides backoff: the agent re-checks the
   source now and runs the deep extraction pass over its items.
3. **skip_backoff** — the source failed recently and its exponential
   backoff has not elapsed.
4. **check_priority** — a dated deadline from this source is inside the
   priority window (default 7 days, overdue counts double).
5. **check** — the ordinary case.

REFLECT (:func:`reflect_outcome`) rewrites the state from what ACT
actually did: success resets the failure streak and restores health;
failure halves health, grows the streak, and schedules the next check
with exponential backoff — tripping the circuit breaker at the threshold.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..store import SourceState


@dataclass
class PlannerConfig:
    backoff_base_seconds: float = 300.0
    backoff_cap_seconds: float = 3600.0
    circuit_failure_threshold: int = 3
    circuit_cooldown_seconds: float = 900.0
    priority_window_days: float = 7.0


@dataclass
class Decision:
    source: str
    action: str  # check | check_priority | escalate | skip_backoff | skip_circuit_open
    reason: str
    escalated: bool = False

    @property
    def should_check(self) -> bool:
        return self.action in ("check", "check_priority", "escalate")

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "action": self.action,
            "reason": self.reason,
            "escalated": self.escalated,
        }


def _parse(stamp: str | None) -> datetime | None:
    if stamp is None:
        return None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def plan_source(
    source: str,
    state: SourceState,
    now: datetime,
    nearest_deadline_days: float | None,
    pending_escalation: bool,
    cfg: PlannerConfig | None = None,
) -> Decision:
    """PLAN for one source. Pure: same inputs, same decision."""
    cfg = cfg or PlannerConfig()

    circuit_until = _parse(state.circuit_open_until)
    if circuit_until is not None:
        if now < circuit_until:
            return Decision(
                source,
                "skip_circuit_open",
                f"circuit open after {state.consecutive_failures} consecutive"
                f" failures; cooldown until {_iso(circuit_until)}",
            )
        return Decision(
            source,
            "check",
            "circuit cooldown elapsed — one trial check (half-open)",
        )

    if pending_escalation:
        return Decision(
            source,
            "escalate",
            "ambiguous deadline not yet escalated — re-check now with the"
            " deep extraction pass",
            escalated=True,
        )

    next_check = _parse(state.next_check_at)
    if next_check is not None and now < next_check and state.consecutive_failures > 0:
        remaining = int((next_check - now).total_seconds())
        return Decision(
            source,
            "skip_backoff",
            f"backing off after {state.consecutive_failures} consecutive"
            f" failure(s); next check in {remaining}s",
        )

    if nearest_deadline_days is not None and nearest_deadline_days <= cfg.priority_window_days:
        if nearest_deadline_days < 0:
            reason = (
                f"deadline {-nearest_deadline_days:.0f}d OVERDUE from this"
                " source — priority check"
            )
        else:
            reason = (
                f"deadline in {nearest_deadline_days:.0f}d (inside the"
                f" {cfg.priority_window_days:.0f}d priority window)"
                " — priority check"
            )
        return Decision(source, "check_priority", reason)

    if state.total_checks == 0:
        return Decision(source, "check", "never checked — initial check")
    if next_check is not None and now >= next_check and state.consecutive_failures > 0:
        return Decision(
            source, "check", "backoff elapsed — retry after failure(s)"
        )
    return Decision(source, "check", "scheduled check")


def reflect_outcome(
    state: SourceState,
    outcome: str,
    now: datetime,
    error: str | None = None,
    cfg: PlannerConfig | None = None,
) -> SourceState:
    """REFLECT: fold one ACT outcome into the source's state."""
    cfg = cfg or PlannerConfig()
    state.total_checks += 1
    state.last_check_at = _iso(now)
    state.last_outcome = outcome
    if outcome == "ok":
        state.consecutive_failures = 0
        state.total_failures = state.total_failures  # unchanged, explicit
        state.health = min(1.0, state.health + 0.1)
        state.last_error = None
        state.next_check_at = None
        state.circuit_open_until = None
    else:
        state.consecutive_failures += 1
        state.total_failures += 1
        state.health = max(0.05, state.health * 0.5)
        state.last_error = error
        if state.consecutive_failures >= cfg.circuit_failure_threshold:
            until = now + timedelta(seconds=cfg.circuit_cooldown_seconds)
            state.circuit_open_until = _iso(until)
            state.next_check_at = _iso(until)
        else:
            backoff = min(
                cfg.backoff_cap_seconds,
                cfg.backoff_base_seconds * (2 ** (state.consecutive_failures - 1)),
            )
            state.circuit_open_until = None
            state.next_check_at = _iso(now + timedelta(seconds=backoff))
    return state
