"""Orchestrator: the run loop.

One run = ordered phases. The loop is deliberately boring:

1. Before EVERY phase, check the kill switch.
2. Before EVERY tool call, register it as pending, check the switch again,
   then execute. If the switch engages mid-run, pending calls are cancelled
   and the trace says so — they are never finished "just to be tidy".
3. Every observation, decision, tool call and result goes to the trace.

Phase status: ``watch`` (OBSERVE) and ``fetch`` landed in H2–H8;
``dedupe`` / ``file`` / ``brief`` land here in H8–H14 — dedupe classifies
every item against the SQLite store (new / duplicate / updated), extracts
deadlines, files new and updated items as Markdown notes, and compiles
the reading brief. ``firewall`` lands in H14–H20; until then it traces
``phase_pending`` with the block that owns it, so a trace never pretends
work happened that did not. The loop, the switch checks and the trace
are real; the phases fill in around them.

The orchestrator is also the autonomy loop's ACT step: the loop may pass
a ``source_filter`` (only these sources are watched this cycle),
``escalated_sources`` (sources whose items get the deep deadline pass),
and a shared ``store``. Per-source outcomes land in ``source_outcomes``
for the loop's REFLECT step.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from . import archive as archive_mod
from . import brief as brief_mod
from . import deadlines as deadlines_mod
from . import watchers as watchers_mod
from .config import Config, load_config
from .fetch import MAX_ITEMS_PER_CYCLE, Fetcher
from .killswitch import (
    KillSwitch,
    KillSwitchEngaged,
    PendingCallRegistry,
)
from .store import Store
from .trace import TraceLogger

PHASES = ("watch", "firewall", "fetch", "dedupe", "file", "brief")
PHASE_OWNER = {
    "firewall": "H14-H20",
}


class Orchestrator:
    def __init__(
        self,
        cfg: Config,
        trace: TraceLogger,
        switch: KillSwitch,
        demo_slow_seconds: float = 0.0,
        store: Store | None = None,
        source_filter: set[str] | None = None,
        escalated_sources: set[str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.trace = trace
        self.switch = switch
        self.registry = PendingCallRegistry(switch)
        self.demo_slow_seconds = demo_slow_seconds
        self.items_seen = 0
        # Collected items, kept for the dedupe/file/brief phases.
        # Watchers report what exists now; deciding what is new is dedupe's
        # job, plugged in against item.item_id / item.content_hash.
        self.items: list[watchers_mod.Item] = []
        self.sources_checked = 0
        self.sources_failed = 0
        self._fetcher: Fetcher | None = None
        # H8-H14: dedupe / file / brief state.
        self.store = store if store is not None else Store(cfg.library_dir)
        self.source_filter = source_filter
        self.escalated_sources = escalated_sources or set()
        self.source_outcomes: dict[str, str] = {}
        self.source_errors: dict[str, str] = {}
        self.fresh_items: list[watchers_mod.Item] = []
        self.items_new = 0
        self.items_duplicate = 0
        self.items_updated = 0
        self.items_filed = 0
        self.deadlines_found = 0
        self.fetch_stats: dict | None = None
        self.brief_path: str | None = None
        self.brief_stats: dict | None = None
        # Per-source raw-content fingerprints + fresh-item counts, read by
        # the autonomy loop's VERIFY (parse anomalies) and REFLECT (AIMD).
        self.source_fingerprints: dict[str, str] = {}
        self.fresh_by_source: dict[str, int] = {}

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
        impl = {
            "watch": self._phase_watch,
            "fetch": self._phase_fetch,
            "dedupe": self._phase_dedupe,
            "file": self._phase_file,
            "brief": self._phase_brief,
        }.get(name)
        if impl is not None:
            impl()
        else:
            # Phases that land in later blocks record themselves as pending
            # so the trace never pretends work happened that did not.
            self.trace.log(
                "phase_pending",
                {"phase": name, "owner_block": PHASE_OWNER[name]},
            )
        self.trace.log("phase_end", {"phase": name})

    def _phase_watch(self) -> None:
        """OBSERVE: check every enabled source, trace every item seen."""
        if self.demo_slow_seconds > 0:
            self._demo_slow_work()
        fetcher = Fetcher(self.cfg, switch=self.switch, registry=self.registry)
        self._fetcher = fetcher
        cap = min(self.cfg.max_items_per_run, MAX_ITEMS_PER_CYCLE)
        cap_reached = False
        for source in self.cfg.sources:
            if cap_reached:
                break
            if not source.enabled:
                continue
            if self.source_filter is not None and source.name not in self.source_filter:
                # The autonomy loop's PLAN did not choose this source for
                # this cycle; its plan_decision event is the record.
                continue
            self.switch.check()
            self.trace.log(
                "source_check",
                {"source": source.name, "kind": source.kind, "url": source.url},
            )
            watcher = watchers_mod.make_watcher(source, self.cfg, fetcher)
            collected: list[watchers_mod.Item] = []

            def _collect(watcher=watcher, collected=collected) -> dict:
                found = watcher.collect()
                collected.extend(found)
                return {"items_found": len(found)}

            try:
                self._tool_call(
                    "watch_source",
                    {"source": source.name, "kind": source.kind},
                    _collect,
                )
            except KillSwitchEngaged:
                raise
            except Exception as exc:  # one bad source must not kill the run
                self.sources_failed += 1
                self.source_outcomes[source.name] = "error"
                self.source_errors[source.name] = f"{type(exc).__name__}: {exc}"
                self.trace.log(
                    "source_error",
                    {
                        "source": source.name,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
                continue
            self.sources_checked += 1
            self.source_outcomes[source.name] = "ok"
            if watcher.raw_fingerprint is not None:
                self.source_fingerprints[source.name] = watcher.raw_fingerprint
            for note in watcher.notes:
                self.trace.log("source_note", {"source": source.name, "note": note})
            for item in collected:
                if self.items_seen >= cap:
                    cap_reached = True
                    self.trace.log(
                        "item_cap_reached",
                        {"cap": cap, "source": source.name},
                    )
                    break
                self.items_seen += 1
                self.items.append(item)
                self.trace.log(
                    "saw",
                    {
                        "source": item.source,
                        "item_id": item.item_id,
                        "title": item.title,
                        "link": item.link,
                        "published": item.published,
                        "content_bytes": len(item.content.encode("utf-8")),
                        "truncated": item.truncated,
                    },
                )
                verdict = watchers_mod.screen_item(item)
                self.trace.log(
                    "item_screened",
                    {"item_id": item.item_id, "verdict": verdict},
                )

    def _phase_fetch(self) -> None:
        """FETCH: fetching happens inside the watchers, through the fetch
        layer; this phase reports what that layer actually did this run."""
        stats = (
            dict(self._fetcher.stats)
            if self._fetcher is not None
            else {"fetches": 0, "failures": 0, "refusals": 0, "bytes": 0}
        )
        stats["timeout_seconds"] = (
            self._fetcher.timeout if self._fetcher is not None else None
        )
        self.fetch_stats = stats
        self.trace.log("fetch_summary", stats)

    def _phase_dedupe(self) -> None:
        """DEDUPE: classify every item against the store; extract deadlines.

        New and updated items are recorded and queued for filing.
        Duplicates only refresh their last-seen stamp — they are never
        re-filed. Escalated sources (the planner's call) get the deep
        extraction pass over ALL their items, duplicates included, and
        their pending ambiguous deadlines are marked escalated.
        """
        now = datetime.now(timezone.utc)
        today = now.date()
        escalated_seen: set[str] = set()
        for item in self.items:
            self.switch.check()
            escalated = item.source in self.escalated_sources
            if escalated:
                escalated_seen.add(item.source)
            classification = self.store.classify(item)
            self.trace.log(
                f"item_{classification}",
                {
                    "item_id": item.item_id,
                    "source": item.source,
                    "title": item.title,
                    "content_hash": item.content_hash,
                },
            )
            if classification == "duplicate":
                self.items_duplicate += 1
                self.store.touch_item(item, now)
                if not escalated:
                    continue
            else:
                if classification == "new":
                    self.items_new += 1
                else:
                    self.items_updated += 1
                self.fresh_by_source[item.source] = (
                    self.fresh_by_source.get(item.source, 0) + 1
                )
                self.store.record_item(item, classification, now)
                self.fresh_items.append(item)
            records = deadlines_mod.extract(
                item.content, today=today, deep=escalated
            )
            self.store.replace_deadlines(item, records, now)
            for record in records:
                self.deadlines_found += 1
                self.trace.log(
                    "deadline_found",
                    {
                        "item_id": item.item_id,
                        "source": item.source,
                        **record.as_dict(),
                        "deep": escalated,
                    },
                )
        for source in escalated_seen:
            marked = self.store.mark_source_escalated(source)
            self.trace.log(
                "escalation_done",
                {"source": source, "deadlines_marked": marked},
            )

    def _phase_file(self) -> None:
        """FILE: archive each fresh item as a Markdown note."""
        now = datetime.now(timezone.utc)
        stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        for item in self.fresh_items:
            self.switch.check()
            stored = self.store.get_item(item.item_id) or {}
            first_seen = stored.get("first_seen", stamp)
            updated = stamp if stored.get("last_changed") != first_seen else None
            path = archive_mod.file_item(
                item, self.cfg.library_dir, first_seen, updated
            )
            self.store.set_archive_path(item.item_id, str(path))
            self.items_filed += 1
            self.trace.log(
                "item_filed",
                {"item_id": item.item_id, "path": str(path)},
            )

    def _phase_brief(self) -> None:
        """BRIEF: compile the daily reading brief from the store."""
        path, stats = brief_mod.build_brief(
            self.store, self.cfg.library_dir, datetime.now(timezone.utc)
        )
        self.brief_path = str(path)
        self.brief_stats = stats
        self.trace.log("brief_built", {"path": str(path), **stats})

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
        self.trace.log(
            "run_summary",
            {
                "items_seen": self.items_seen,
                "sources_checked": self.sources_checked,
                "sources_failed": self.sources_failed,
                "items_new": self.items_new,
                "items_duplicate": self.items_duplicate,
                "items_updated": self.items_updated,
                "items_filed": self.items_filed,
                "deadlines_found": self.deadlines_found,
                "brief_path": self.brief_path,
            },
        )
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
