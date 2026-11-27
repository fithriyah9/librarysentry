"""Append-only, hash-chained JSONL trace / audit logger.

Every run writes one JSON object per line to traces/run-<UTC timestamp>-<run id>.jsonl.
The file is opened in append mode, every event is flushed and fsynced, and
the module never truncates, rewrites or deletes a trace file: the trace is
the audit receipt the judges read, so its integrity is a feature, not a
housekeeping chore.

Each event carries: seq (monotonic per file), ts (UTC ISO 8601), run_id,
event (run_start, saw, decided, tool_call, tool_result, blocked, stopped,
run_end, ...), a free-form detail dict, and two chain fields:

- ``prev_hash``: the ``hash`` of the previous record in the file, or
  ``GENESIS_HASH`` (64 zero hex digits) for the first record.
- ``hash``: SHA-256 over the canonical form of the record *without* the
  ``hash`` field itself. The canonical form is the record round-tripped
  through JSON (so tuples/sets become their JSON equivalents), then
  serialized with sorted keys, ``ensure_ascii=False`` and the compact
  separators ``(",", ":")``, encoded as UTF-8.

Because every record commits to its predecessor, changing any byte of any
field of any line breaks that line's hash, and deleting, reordering or
inserting a line breaks the sequence/link checks at that point.

Appends derive the chain head from the last record **on disk** (at open
time, and again whenever the file size changed under us), so a logger
that reopens an existing trace — after a restart, or alongside another
writer — continues the same chain instead of forking it.

``verify(path)`` replays a trace file, recomputes the whole chain and
reports whether it is intact; on failure it names the first failing line
and a reason class: ``not_json``, ``missing_field``, ``seq_gap``,
``prev_link_mismatch`` or ``hash_mismatch``.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

#: prev_hash of the first record in every trace file.
GENESIS_HASH = "0" * 64

#: Fields every chained record must carry (``hash`` checked separately).
_REQUIRED_FIELDS = ("seq", "ts", "run_id", "event", "detail", "prev_hash")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _chain_hash(record: dict) -> str:
    """SHA-256 of the canonical form of ``record`` minus its ``hash``.

    The record is round-tripped through JSON first, so the value hashed
    at write time is exactly the value ``verify`` reconstructs from the
    parsed line — non-JSON-native values (tuples, int keys) cannot make
    the two sides disagree.
    """
    body = {key: value for key, value in record.items() if key != "hash"}
    payload = json.loads(json.dumps(body, ensure_ascii=False))
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _tail_state(path: Path) -> tuple[int, str]:
    """(last seq, last hash) read from the file on disk.

    Falls back to (line count, GENESIS_HASH) when the tail line does not
    parse or carries no hash (a legacy or truncated file): new appends
    still continue the sequence, and ``verify`` will report the seam.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return 0, GENESIS_HASH
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return 0, GENESIS_HASH
    try:
        last = json.loads(lines[-1])
        seq = int(last["seq"])
        prev = last.get("hash") or GENESIS_HASH
        return seq, prev
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return len(lines), GENESIS_HASH


class TraceLogger:
    """One logger per run. Append-only, fsync per event, hash-chained."""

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
        # Chain head comes from disk, not from memory: reopening an
        # existing trace continues its sequence and its chain.
        self._seq, self._prev_hash = _tail_state(self.path)
        self._handle = open(self.path, "a", encoding="utf-8")
        self._size = os.fstat(self._handle.fileno()).st_size
        self.log("run_start", {"trace_file": self.path.name})

    def _resync_if_grown(self) -> None:
        """Re-read the chain head if another writer appended since."""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size != self._size:
            self._seq, self._prev_hash = _tail_state(self.path)
            self._size = size

    def log(self, event: str, detail: dict | None = None) -> dict:
        """Append one event. Returns the event dict that was written."""
        self._resync_if_grown()
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": _utcnow(),
            "run_id": self.run_id,
            "event": event,
            "detail": detail or {},
            "prev_hash": self._prev_hash,
        }
        record["hash"] = _chain_hash(record)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        self._handle.write(line + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._prev_hash = record["hash"]
        self._size += len((line + "\n").encode("utf-8"))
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
    """Replay a trace file and recompute its hash chain.

    Returns counts, whether the file is intact, a human-readable
    ``problems`` list, and ``first_failure`` — ``{"line", "reason",
    "detail"}`` for the first problem found, or ``None``. Reason
    classes: ``not_json`` (unparseable or blank line), ``missing_field``,
    ``seq_gap`` (sequence not continuous), ``prev_link_mismatch`` (a
    record does not commit to its predecessor's hash) and
    ``hash_mismatch`` (a record's content does not match its own hash —
    the 1-byte-tamper case).
    """
    path = Path(path)
    result = {
        "path": str(path),
        "lines": 0,
        "events": 0,
        "intact": True,
        "problems": [],
        "first_failure": None,
    }

    def fail(lineno: int, reason: str, message: str) -> None:
        result["intact"] = False
        result["problems"].append(f"line {lineno}: {message}")
        if result["first_failure"] is None:
            result["first_failure"] = {
                "line": lineno,
                "reason": reason,
                "detail": message,
            }

    expected_seq = 1
    expected_prev = GENESIS_HASH
    prev_known = True  # False right after a record whose hash is missing.
    try:
        with open(path, encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                result["lines"] += 1
                line = line.strip()
                if not line:
                    fail(lineno, "not_json", "blank line")
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as exc:
                    fail(lineno, "not_json", f"not JSON ({exc})")
                    prev_known = False
                    continue
                if not isinstance(record, dict):
                    fail(lineno, "not_json", "not a JSON object")
                    prev_known = False
                    continue
                result["events"] += 1
                missing = [
                    key for key in _REQUIRED_FIELDS + ("hash",)
                    if key not in record
                ]
                if missing:
                    fail(
                        lineno,
                        "missing_field",
                        f"missing {', '.join(missing)}",
                    )
                else:
                    if record["seq"] != expected_seq:
                        fail(
                            lineno,
                            "seq_gap",
                            f"seq {record['seq']} != expected {expected_seq}",
                        )
                    if prev_known and record["prev_hash"] != expected_prev:
                        fail(
                            lineno,
                            "prev_link_mismatch",
                            "prev_hash does not match the previous "
                            "record's hash",
                        )
                    if _chain_hash(record) != record["hash"]:
                        fail(
                            lineno,
                            "hash_mismatch",
                            "record content does not match its hash",
                        )
                expected_seq += 1
                if "hash" in record:
                    expected_prev = record["hash"]
                    prev_known = True
                else:
                    prev_known = False
    except FileNotFoundError:
        result["intact"] = False
        result["problems"].append("file not found")
    return result
