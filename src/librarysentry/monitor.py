"""Live monitoring: runtime/status.json + the `librarysentry monitor` CLI.

While a run is live, a :class:`StatusWriter` keeps
``runtime/status.json`` current: it is rewritten **atomically** (temp
file in the same directory + ``os.replace``) at every phase change, so a
reader never sees a half-written file. The status carries the run id,
the current phase and cycle, per-source state, the run's counters, the
kill-switch state, and an explicit cost note — the deterministic core
makes no paid calls, so cost is 0 unless the optional LLM enhancer is
enabled.

``librarysentry monitor`` renders that file readably and tails the
newest trace: the same events the audit trail keeps, formatted for a
human watching the run happen. Everything here is stdlib-only and reads
files the run already writes; the monitor never touches the agent's
state.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import keenable as keenable_mod

STATUS_FILENAME = "status.json"

COST_NOTE = "cost_usd: 0 — deterministic core, no LLM calls"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def runtime_dir_for(trace_dir: str | Path) -> Path:
    """The runtime/ directory sits beside traces/ under the project root."""
    return Path(trace_dir).parent / "runtime"


class StatusWriter:
    """Keeps runtime/status.json atomically updated for one run."""

    def __init__(
        self,
        runtime_dir: str | Path,
        run_id: str,
        switch=None,
        pid: int | None = None,
    ) -> None:
        self.dir = Path(runtime_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / STATUS_FILENAME
        self.switch = switch
        self.state: dict = {
            "run_id": run_id,
            "pid": pid if pid is not None else os.getpid(),
            "state": "starting",
            "phase": None,
            "cycle": None,
            "sources": {},
            "counts": {},
            "kill_switch": {"stopped": False},
            "cost_note": COST_NOTE,
            "keenable": keenable_mod.mode_label(),
            "started_at": _utcnow(),
            "updated_at": _utcnow(),
        }
        self.write()

    def update(self, **fields) -> dict:
        """Merge fields into the status and rewrite the file atomically."""
        for key, value in fields.items():
            if key in ("sources", "counts") and isinstance(value, dict):
                self.state[key] = {**self.state.get(key, {}), **value}
            else:
                self.state[key] = value
        if self.switch is not None:
            status = self.switch.status()
            self.state["kill_switch"] = {
                "stopped": status["stopped"],
                "reason": status["reason"],
                "source": status["source"],
            }
        self.state["updated_at"] = _utcnow()
        self.write()
        return dict(self.state)

    def write(self) -> None:
        # Atomic publish: temp file IN THE SAME DIRECTORY (a /tmp temp
        # could live on another filesystem, making the rename a copy —
        # or a crash window), flushed + fsynced before os.replace, and
        # the directory fsynced after, so a power loss cannot resurrect
        # a half-written status.
        tmp = self.path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(self.state, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        try:
            dir_fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass  # directory fsync is best-effort (not portable)

    def snapshot(self) -> dict:
        return dict(self.state)


def read_status(runtime_dir: str | Path) -> dict | None:
    path = Path(runtime_dir) / STATUS_FILENAME
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def newest_trace(trace_dir: str | Path) -> Path | None:
    trace_dir = Path(trace_dir)
    if not trace_dir.is_dir():
        return None
    candidates = sorted(
        trace_dir.glob("run-*.jsonl"), key=lambda p: p.stat().st_mtime
    )
    return candidates[-1] if candidates else None


def tail_events(trace_path: str | Path, limit: int = 20) -> list[dict]:
    """The last ``limit`` events of a trace file, parsed."""
    lines = Path(trace_path).read_text(encoding="utf-8").splitlines()
    events = []
    for line in lines[-limit:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def format_event(event: dict) -> str:
    detail = event.get("detail") or {}
    bits = []
    for key in ("phase", "source", "tool", "item_id", "verdict", "action",
                "outcome", "reason", "rule"):
        if key in detail and detail[key] is not None:
            bits.append(f"{key}={detail[key]}")
    suffix = ("  " + " ".join(bits)) if bits else ""
    return f"#{event.get('seq', '?'):>4} {event.get('ts', '')} {event.get('event', '?')}{suffix}"


def render(status: dict | None, events: list[dict],
           trace_name: str | None = None) -> str:
    """The `librarysentry monitor` output: status block + trace tail."""
    lines: list[str] = []
    if status is None:
        lines.append("LibrarySentry monitor — no runtime/status.json found "
                     "(no run has written one yet).")
    else:
        ks = status.get("kill_switch") or {}
        lines.append(f"LibrarySentry monitor — run {status.get('run_id')}")
        lines.append(
            f"  state: {status.get('state')}   phase: {status.get('phase')}"
            f"   cycle: {status.get('cycle')}   pid: {status.get('pid')}"
        )
        lines.append(
            f"  kill switch: {'ENGAGED' if ks.get('stopped') else 'clear'}"
            + (f" (reason={ks.get('reason')!r})" if ks.get("stopped") else "")
        )
        lines.append(f"  {status.get('cost_note', COST_NOTE)}")
        if status.get("keenable"):
            lines.append(f"  keenable: {status['keenable']}")
        lines.append(f"  updated: {status.get('updated_at')}")
        counts = status.get("counts") or {}
        if counts:
            lines.append("  counts: " + ", ".join(
                f"{k}={v}" for k, v in sorted(counts.items())))
        sources = status.get("sources") or {}
        if sources:
            lines.append("  sources:")
            for name, info in sorted(sources.items()):
                lines.append(f"    - {name}: {info}")
    if events:
        lines.append(f"  latest trace events ({trace_name or 'trace'}):")
        lines.extend("    " + format_event(e) for e in events)
    return "\n".join(lines)
