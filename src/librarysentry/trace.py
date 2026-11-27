"""Append-only JSONL trace / audit logger.

Every run writes one JSON object per line to traces/run-<UTC timestamp>-<run id>.jsonl.
The file is opened in append mode, every event is flushed and fsynced, and
the module never truncates, rewrites or deletes a trace file: the trace is
the audit receipt the judges read, so its integrity is a feature, not a
housekeeping chore.

Each event carries: seq (monotonic per file), ts (UTC ISO 8601), run_id,
event (run_start, saw, decided, tool_call, tool_result, blocked, stopped,
run_end, ...), plus a free-form detail dict.

``verify(path)`` replays a trace file and reports whether the sequence is
continuous and every line parses — the check the audit trail must pass.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TraceLogger:
    """One logger per run. Append-only, fsync per event."""

    def __init__(
        self,
        trace_dir: str | Path,
        run_id: str | None = None,
        filename: str | None = None,
    ) -> None:
        self.trace_dir = Path(trace_dir)
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or uuid.uuid4().hex[:12]
        if filename is not None:
            # Explicit name (e.g. the autonomy loop's multi-cycle artifact).
            # The file is still append-only; a fresh name keeps seq honest.
            self.path = self.trace_dir / filename
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            self.path = self.trace_dir / f"run-{stamp}-{self.run_id}.jsonl"
        self._seq = 0
        self._handle = open(self.path, "a", encoding="utf-8")
        self.log("run_start", {"trace_file": self.path.name})

    def log(self, event: str, detail: dict | None = None) -> dict:
        """Append one event. Returns the event dict that was written."""
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": _utcnow(),
            "run_id": self.run_id,
            "event": event,
            "detail": detail or {},
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        self._handle.write(line + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())
        return record

    def close(self, outcome: str = "completed") -> dict:
        """Write run_end and close. Safe to call twice."""
        if self._handle.closed:
            return {"run_id": self.run_id, "outcome": outcome, "already_closed": True}
        record = self.log("run_end", {"outcome": outcome})
        self._handle.close()
        return record

    def __enter__(self) -> "TraceLogger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close("failed" if exc_type is not None else "completed")


def verify(path: str | Path) -> dict:
    """Replay a trace file. Returns counts and whether it is intact."""
    path = Path(path)
    result = {"path": str(path), "lines": 0, "events": 0, "intact": True, "problems": []}
    expected_seq = 1
    try:
        with open(path, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                result["lines"] += 1
                line = line.strip()
                if not line:
                    result["problems"].append(f"line {lineno}: blank line")
                    result["intact"] = False
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    result["problems"].append(f"line {lineno}: not JSON ({exc})")
                    result["intact"] = False
                    continue
                result["events"] += 1
                if record.get("seq") != expected_seq:
                    result["problems"].append(
                        f"line {lineno}: seq {record.get('seq')} != expected {expected_seq}"
                    )
                    result["intact"] = False
                expected_seq += 1
                for key in ("ts", "run_id", "event"):
                    if key not in record:
                        result["problems"].append(f"line {lineno}: missing {key}")
                        result["intact"] = False
    except FileNotFoundError:
        result["intact"] = False
        result["problems"].append("file not found")
    return result
