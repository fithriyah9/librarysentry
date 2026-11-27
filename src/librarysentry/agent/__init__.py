"""The agent layer: the autonomy loop around the orchestrator.

``planner`` holds the PLAN/REFLECT decisions as pure functions;
``loop`` runs OBSERVE → PLAN → ACT → VERIFY → REFLECT per cycle.
"""

from .loop import AutonomyLoop, run_cycles
from .planner import (
    Decision,
    PlanInput,
    PlannerConfig,
    plan_cycle,
    plan_source,
    reflect_outcome,
)

__all__ = [
    "AutonomyLoop",
    "run_cycles",
    "Decision",
    "PlanInput",
    "PlannerConfig",
    "plan_cycle",
    "plan_source",
    "reflect_outcome",
]
