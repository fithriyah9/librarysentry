"""Kill switch: one action stops everything, mid-run.

Three signals, any one stops a run:

1. In-process: :meth:`KillSwitch.request_stop` sets an event. Used by the
   dashboard STOP button, the CLI, and the orchestrator itself.
2. On disk: a ``STOP`` file in the project root. Any process, human or
   dashboard, can create it — even ``touch STOP`` from another terminal —
   and a running agent notices it on its next check, which happens before
   every phase and before every single tool call. ``librarysentry halt``
   writes it (with ``STOP.json`` carrying the reason and timestamp);
   ``librarysentry resume`` clears it.
3. Environment: ``LIBRARYSENTRY_KILL_SWITCH=1`` in the process
   environment engages the switch for as long as it is set. The CLI also
   translates SIGINT/SIGTERM into a STOP file, so an operator's Ctrl+C
   produces the same clean stop instead of a hard kill.

A stop is sticky: a run never clears it by itself. A new run refuses to
start while a STOP file is present and tells the operator to clear it
explicitly (``librarysentry stop --clear``). That way a stop can never be
silently forgotten by the next run.

Pending tool calls are cancelled, not finished: the orchestrator registers
every planned call in :class:`PendingCallRegistry` before executing it, and
checks the switch again immediately before executing. When the switch is
engaged, registered calls are marked ``cancelled`` in the trace and never run.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

STOP_FILENAME = "STOP"
STOP_META_FILENAME = "STOP.json"
ENV_KILL_SWITCH = "LIBRARYSENTRY_KILL_SWITCH"


class KillSwitchEngaged(Exception):
    """Raised when code runs past a stop check while the switch is engaged."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class KillSwitch:
    """The single stop signal for a run. Cheap to check, safe to share."""

    def __init__(self, root: str | Path = ".") -> None:
        self.root = Path(root)
        self._event = threading.Event()
        self._reason: str | None = None
        self._source: str | None = None

    @property
    def stop_file(self) -> Path:
        return self.root / STOP_FILENAME

    @property
    def stop_meta_file(self) -> Path:
        return self.root / STOP_META_FILENAME

    def request_stop(self, reason: str = "operator stop", source: str = "api") -> None:
        """Engage the switch: in-memory event + STOP files on disk."""
        self._reason = reason
        self._source = source
        self._event.set()
        meta = {"reason": reason, "source": source, "ts": _utcnow()}
        tmp = self.stop_meta_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(tmp, self.stop_meta_file)
        self.stop_file.touch(exist_ok=True)

    def clear(self) -> bool:
        """Clear a stop. Only an explicit operator action calls this."""
        removed = False
        for path in (self.stop_file, self.stop_meta_file):
            if path.exists():
                path.unlink()
                removed = True
        self._event.clear()
        self._reason = None
        self._source = None
        return removed

    def read_stop_meta(self) -> dict | None:
        if not self.stop_meta_file.exists():
            return None
        try:
            return json.loads(self.stop_meta_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"reason": "unparsable STOP.json", "source": "disk"}

    def env_engaged(self) -> bool:
        """True while LIBRARYSENTRY_KILL_SWITCH is set in the environment."""
        return os.environ.get(ENV_KILL_SWITCH, "").lower() in ("1", "true", "yes")

    def is_stopped(self) -> bool:
        """True if the event is set, the env trigger is on, OR a STOP
        file exists on disk."""
        if self._event.is_set():
            return True
        if self.env_engaged():
            self._reason = self._reason or "LIBRARYSENTRY_KILL_SWITCH set"
            self._source = self._source or "env"
            return True
        if self.stop_file.exists():
            meta = self.read_stop_meta()
            if meta:
                self._reason = meta.get("reason", self._reason)
                self._source = meta.get("source", self._source)
            return True
        return False

    def check(self) -> None:
        """Raise if stopped. Call before every phase and every tool call."""
        if self.is_stopped():
            raise KillSwitchEngaged(
                f"kill switch engaged (reason={self._reason!r}, source={self._source!r})"
            )

    def status(self) -> dict:
        return {
            "stopped": self.is_stopped(),
            "reason": self._reason,
            "source": self._source,
            "stop_file": str(self.stop_file),
            "meta": self.read_stop_meta(),
        }


class PendingCall:
    """One planned tool call. Executes only if the switch is still clear."""

    def __init__(self, registry: "PendingCallRegistry", name: str, args: dict) -> None:
        self.registry = registry
        self.name = name
        self.args = args
        self.state = "pending"  # pending -> running -> done | cancelled

    def check(self) -> None:
        """Last check immediately before executing. Raises if stopped."""
        self.registry.switch.check()

    def mark_running(self) -> None:
        self.state = "running"

    def mark_done(self) -> None:
        self.state = "done"
        self.registry._forget(self)

    def mark_cancelled(self) -> None:
        self.state = "cancelled"
        self.registry._forget(self)


class PendingCallRegistry:
    """Tracks planned tool calls so a stop cancels them instead of finishing them."""

    def __init__(self, switch: KillSwitch) -> None:
        self.switch = switch
        self._pending: list[PendingCall] = []
        self._lock = threading.Lock()

    def register(self, name: str, args: dict | None = None) -> PendingCall:
        call = PendingCall(self, name, args or {})
        with self._lock:
            self._pending.append(call)
        return call

    def _forget(self, call: PendingCall) -> None:
        with self._lock:
            if call in self._pending:
                self._pending.remove(call)

    def pending(self) -> list[PendingCall]:
        with self._lock:
            return list(self._pending)

    def cancel_pending(self) -> list[str]:
        """Cancel every pending call. Returns the cancelled call names."""
        cancelled = []
        for call in self.pending():
            call.mark_cancelled()
            cancelled.append(call.name)
        return cancelled


class KillWatchdog:
    """Preemptive trip: polls the triggers every ~25 ms so a halt lands
    WHILE work is in flight, not only at the next cooperative checkpoint.

    On the first poll that sees the switch engaged, the watchdog stamps
    ``tripped_at`` and fires its callbacks — cancel pending calls, close
    in-flight fetch responses, roll back an open store transaction.
    The run's own checkpoints still decide the final outcome and write
    the audit events; the watchdog makes the stop immediate and measures
    the halt latency (``latency_ms`` at the moment the run confirms the
    stop). A connect() already blocked inside the OS cannot be recalled
    this way; it remains bounded by the fetch timeout (10s ceiling) and
    the run stops before anything further is read or filed.
    """

    def __init__(
        self,
        switch: KillSwitch,
        callbacks=(),
        poll_seconds: float = 0.025,
    ) -> None:
        self.switch = switch
        self.callbacks = list(callbacks)
        self.poll_seconds = poll_seconds
        self.tripped_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._watch, name="kill-watchdog", daemon=True
        )
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            if self.switch.is_stopped():
                self.tripped_at = time.monotonic()
                for callback in self.callbacks:
                    try:
                        callback()
                    except Exception:
                        pass  # a failing callback must not save the run
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def latency_ms(self) -> float | None:
        """Milliseconds since the watchdog saw the trip, or None."""
        if self.tripped_at is None:
            return None
        return round((time.monotonic() - self.tripped_at) * 1000, 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="librarysentry-stop")
    sub = parser.add_subparsers(dest="command", required=True)
    p_stop = sub.add_parser("stop", help="engage the kill switch")
    p_stop.add_argument("--reason", default="operator stop")
    p_stop.add_argument("--source", default="cli")
    sub.add_parser("status", help="show kill switch state")
    sub.add_parser("clear", help="clear a stop so a new run may start")
    args = parser.parse_args(argv)

    switch = KillSwitch()
    if args.command == "stop":
        switch.request_stop(args.reason, args.source)
        print(f"STOP engaged: {args.reason} (source={args.source})")
        return 0
    if args.command == "status":
        print(json.dumps(switch.status(), indent=2))
        return 0 if not switch.is_stopped() else 2
    if args.command == "clear":
        print("STOP cleared" if switch.clear() else "no STOP was set")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
