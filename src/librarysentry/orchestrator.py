"""Orchestrator: the run loop.

One run = ordered phases. The loop is deliberately boring:

1. Before EVERY phase, check the kill switch.
2. Before EVERY tool call, register it as pending, check the switch again,
   then execute. If the switch engages mid-run, pending calls are cancelled
   and the trace says so — they are never finished "just to be tidy".
3. Every observation, decision, tool call and result goes to the trace.

Phase implementations land in later build blocks (watchers H2–H8, dedupe /
archive / brief H8–H14, firewall H14–H20). Until then each phase traces
``phase_pending`` with the block that owns it, so a trace never pretends
work happened that did not. The loop, the switch checks and the trace are
real from block H0–H2; the phases fill in around them.
"""

from __future__ import annotations

import time
from pathlib import Path

from .config import Config, load_config
from .killswitch import (
    KillSwitch,
    KillSwitchEngaged,
    PendingCallRegistry,
)
from .trace import TraceLogger

PHASES = ("watch", "firewall", "fetch", "dedupe", "file", "brief")
PHASE_OWNER = {
    "watch": "H2-H8",
    "firewall": "H14-H20",
    "fetch": "H2-H8",
    "dedupe": "H8-H14",
    "file": "H8-H14",
    "brief": "H8-H14",
}


class Orchestrator:
    def __init__(
        self,
        cfg: Config,
        trace: TraceLogger,
        switch: KillSwitch,
        demo_slow_seconds: float = 0.0,
    ) -> None:
        self.cfg = cfg
        self.trace = trace
        self.switch = switch
        self.registry = PendingCallRegistry(switch)
        self.demo_slow_seconds = demo_slow_seconds
        self.items_seen = 0

    def _tool_call(self, name: str, args: dict, fn, *fargs, **fkwargs):
        """Execute one tool call under the kill switch, with full tracing."""
        call = self.registry.register(name, args)
        self.trace.log("tool_call", {"tool": name, "args": args})
        try:
            call.check()  # last check immediately before executing
            call.mark_running()
            result = fn(*fargs, **fkwargs)
        except KillSwitchEngaged:
            call.mark_cancelled()
            self.trace.log("tool_cancelled", {"tool": name, "args": args})
            raise
        call.mark_done()
        self.trace.log("tool_result", {"tool": name, "result": result})
        return result

    def _phase(self, name: str) -> None:
        self.switch.check()
        self.trace.log("phase_start", {"phase": name})
        if self.demo_slow_seconds > 0 and name == "watch":
            self._demo_slow_work()
        # Phase bodies land in their build blocks; until then the trace
        # records the phase as pending so nothing is faked.
        self.trace.log(
            "phase_pending",
            {"phase": name, "owner_block": PHASE_OWNER[name]},
        )
        self.trace.log("phase_end", {"phase": name})

    def _demo_slow_work(self) -> None:
        """Test harness only: slow, interruptible work to prove the switch.

        Sleeps in 0.1s slices and checks the switch each slice, so a STOP
        issued mid-run lands here. Never used by a real run; enabled only
        with --demo-slow. It exists so the kill switch can be demonstrated
        and tested before the real watchers exist.
        """
        remaining = self.demo_slow_seconds
        while remaining > 0:
            self.switch.check()
            step = min(0.1, remaining)
            time.sleep(step)
            remaining -= step
        self.trace.log("demo_slow_done", {"seconds": self.demo_slow_seconds})

    def run(self) -> str:
        """Run all phases. Returns the outcome string for run_end."""
        if self.switch.is_stopped():
            meta = self.switch.read_stop_meta() or {}
            self.trace.log(
                "stopped",
                {"at": "run_start", "reason": meta.get("reason"), "source": meta.get("source")},
            )
            return "refused: STOP is set"
        self.trace.log(
            "run_config",
            {
                "max_items_per_run": self.cfg.max_items_per_run,
                "fetch_timeout_seconds": self.cfg.fetch_timeout_seconds,
                "llm_enabled": self.cfg.llm_enabled,
                "sources": [s.name for s in self.cfg.sources if s.enabled],
                "allowlist_hosts": self.cfg.allowlist_hosts,
            },
        )
        try:
            for phase in PHASES:
                self._phase(phase)
        except KillSwitchEngaged as exc:
            cancelled = self.registry.cancel_pending()
            self.trace.log(
                "stopped",
                {"at": "mid_run", "reason": str(exc), "cancelled_pending": cancelled},
            )
            return "stopped"
        self.trace.log("run_summary", {"items_seen": self.items_seen})
        return "completed"


def run_once(
    config_path: str | Path | None = None,
    demo_slow_seconds: float = 0.0,
    root: str | Path = ".",
) -> int:
    """Load config, run once, close the trace. Exit code 0/2/3."""
    root = Path(root)
    cfg = load_config(config_path)
    switch = KillSwitch(root)
    trace = TraceLogger(cfg.trace_dir)
    try:
        outcome = Orchestrator(cfg, trace, switch, demo_slow_seconds).run()
    except Exception:
        trace.close("failed")
        raise
    trace.close(outcome)
    print(f"run {outcome} — trace: {trace.path}")
    return {"completed": 0, "stopped": 2}.get(outcome, 3)
