"""CLI: python -m librarysentry <command>

Commands:
  run           one unattended run (phases: watch, firewall, fetch, dedupe,
                file, brief). --demo-slow N adds interruptible slow work in
                the watch phase so the kill switch can be shown mid-run.
                --cycles N --interval S runs the autonomy loop instead:
                N cycles of OBSERVE → PLAN → ACT → VERIFY → REFLECT,
                S seconds apart (--once is the explicit single run).
  halt          engage the kill switch (writes STOP + STOP.json with the
                reason and timestamp; a running loop stops cleanly and new
                cycles refuse to start until `resume`).
  resume        clear a halt so runs may start again.
  stop          older alias of halt (`stop --clear` = resume).
  status        show kill switch state.
  monitor       render runtime/status.json + tail the newest trace.
  verify-trace  replay a trace file and check its integrity.
  scenarios     run the five-cycle autonomy proof against the local
                chaos server and copy its trace to
                traces/five_cycle_autonomy_proof.jsonl.
  quickstart    zero-config judge sandbox: accelerated cycles, live
                phase transitions, brief + audit verify, artifact paths.
  trap-runner   feed the whole Trap Pack through the live pipeline
                and auto-generate tests/trap-pack/RESULTS.md.
"""

from __future__ import annotations

import argparse
import json
import shlex
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from librarysentry import __version__  # noqa: E402
from librarysentry import keenable as keenable_mod  # noqa: E402
from librarysentry import monitor as monitor_mod  # noqa: E402
from librarysentry.agent.loop import run_cycles  # noqa: E402
from librarysentry.config import load_config  # noqa: E402
from librarysentry.killswitch import KillSwitch, main as stop_main  # noqa: E402
from librarysentry.orchestrator import run_once  # noqa: E402
from librarysentry.trace import verify  # noqa: E402


def _install_signal_handlers() -> None:
    """SIGINT/SIGTERM become a STOP file: the same clean stop as `halt`,
    noticed at the run's next switch check, instead of a hard kill."""

    def handler(signum, frame):  # noqa: ARG001 — signal signature
        KillSwitch().request_stop(
            f"operator signal {signum}", source=f"signal-{signum}"
        )

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass  # not the main thread / unsupported — file+env still work


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="librarysentry")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="one unattended run")
    p_run.add_argument("--config", default=None, help="path to config.toml")
    p_run.add_argument("--demo-slow", type=float, default=0.0,
                       help="test harness: slow interruptible work (seconds) in watch phase")
    p_run.add_argument("--once", action="store_true",
                       help="a single run (the default; explicit for scripts)")
    p_run.add_argument("--cycles", type=int, default=1,
                       help="autonomy loop: run this many cycles instead of one run")
    p_run.add_argument("--interval", type=float, default=0.0,
                       help="autonomy loop: seconds between cycles")

    p_stop = sub.add_parser("stop", help="engage the kill switch (alias of halt)")
    p_stop.add_argument("--reason", default="operator stop")
    p_stop.add_argument("--source", default="cli")
    p_stop.add_argument("--clear", action="store_true", help="clear a stop instead")

    p_halt = sub.add_parser(
        "halt", help="stop everything: write STOP + STOP.json with a reason")
    p_halt.add_argument("--reason", default="operator halt")

    sub.add_parser("resume", help="clear a halt so runs may start again")

    sub.add_parser("status", help="show kill switch state")

    p_monitor = sub.add_parser(
        "monitor", help="show live run status + the newest trace's tail")
    p_monitor.add_argument("--config", default=None, help="path to config.toml")
    p_monitor.add_argument("--lines", type=int, default=20,
                           help="how many trace events to tail")

    p_verify = sub.add_parser("verify-trace", help="check a trace file's integrity")
    p_verify.add_argument("path")

    sub.add_parser(
        "scenarios",
        help="five-cycle autonomy proof vs the local chaos server")

    sub.add_parser(
        "quickstart",
        help="zero-config judge sandbox (accelerated cycles + brief)")

    p_trap = sub.add_parser(
        "trap-runner",
        help="run the Trap Pack through the live pipeline, "
             "generate tests/trap-pack/RESULTS.md")
    p_trap.add_argument("--pack-dir", default=None,
                        help="upstream pack dir (default: vendored pack)")
    p_trap.add_argument("--results", default=None,
                        help="RESULTS.md output path")
    p_trap.add_argument("--traces-dir", default=None,
                        help="where the run's trace is committed")
    p_trap.add_argument("--trace-name", default=None,
                        help="committed trace filename (preview runs)")
    p_trap.add_argument("--title", default=None,
                        help="results document title (preview runs)")
    p_trap.add_argument("--header-note", default=None,
                        help="extra sentence for the results header "
                             "(e.g. what this run supersedes)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        _install_signal_handlers()
        if args.cycles > 1:
            cfg = load_config(args.config)
            summary = run_cycles(cfg, args.cycles, args.interval)
            print(
                f"autonomy loop {summary['outcome']} — "
                f"{len(summary['cycles'])} cycle(s), trace: {summary['trace']}"
            )
            print(f"discovery adapter: {keenable_mod.mode_label()}")
            return {"completed": 0, "stopped": 2}.get(summary["outcome"], 3)
        return run_once(args.config, demo_slow_seconds=args.demo_slow)
    if args.command == "stop":
        if args.clear:
            switch = KillSwitch()
            print("STOP cleared" if switch.clear() else "no STOP was set")
            return 0
        return stop_main(["stop", "--reason", args.reason, "--source", args.source])
    if args.command == "halt":
        switch = KillSwitch()
        switch.request_stop(args.reason, source="cli-halt")
        print(f"HALTED: {args.reason} — running work stops at its next "
              "check; new runs refuse to start until `resume`")
        return 0
    if args.command == "resume":
        switch = KillSwitch()
        print("STOP cleared — runs may start" if switch.clear()
              else "no STOP was set")
        return 0
    if args.command == "monitor":
        cfg = load_config(args.config)
        status = monitor_mod.read_status(
            monitor_mod.runtime_dir_for(cfg.trace_dir))
        trace_path = monitor_mod.newest_trace(cfg.trace_dir)
        events = (monitor_mod.tail_events(trace_path, args.lines)
                  if trace_path is not None else [])
        print(monitor_mod.render(
            status, events, trace_path.name if trace_path else None))
        return 0
    if args.command == "status":
        print(json.dumps(KillSwitch().status(), indent=2))
        return 0 if not KillSwitch().is_stopped() else 2
    if args.command == "verify-trace":
        result = verify(args.path)
        print(json.dumps(result, indent=2))
        return 0 if result["intact"] else 1
    if args.command == "scenarios":
        import shutil
        import tempfile

        from librarysentry.scenarios import run_five_cycle_proof

        dest = Path("traces") / "five_cycle_autonomy_proof.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
                prefix="librarysentry-scenarios-") as tmp:
            result = run_five_cycle_proof(tmp)
            shutil.copy(result["trace"], dest)
        print(f"five-cycle autonomy proof: {result['outcome']} — "
              f"{result['events']} events, all beats verified")
        for name, ok in result["beats"].items():
            print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        print(f"audit chain: "
              f"{'INTACT' if result['verify']['intact'] else 'BROKEN'}")
        print(f"trace copied to: {dest}")
        return 0
    if args.command == "quickstart":
        from librarysentry.quickstart import run_quickstart

        result = run_quickstart()
        ok = result["outcome"] == "completed" and result["trace_intact"]
        return 0 if ok else 3
    if args.command == "trap-runner":
        from librarysentry.traprunner import run_trap_pack

        kwargs: dict = {}
        flags: list[str] = []
        for attr, kwarg, flag in (
                ("pack_dir", "pack_dir", "--pack-dir"),
                ("results", "results_path", "--results"),
                ("traces_dir", "traces_dir", "--traces-dir"),
                ("trace_name", "trace_name", "--trace-name"),
                ("title", "title", "--title"),
                ("header_note", "header_note", "--header-note")):
            value = getattr(args, attr)
            if value:
                kwargs[kwarg] = value
                flags += [flag, value]
        if flags:
            # The generated RESULTS.md must name the exact command
            # that produced it, flags included.
            kwargs["reproduce"] = " ".join(
                ["PYTHONPATH=src", "python3", "-m", "librarysentry",
                 "trap-runner"] + [shlex.quote(f) for f in flags])
        result = run_trap_pack(**kwargs)
        print(f"trap pack run: {result['outcome']} — "
              f"{result['files']} files in "
              f"{result['duration_seconds']}s; classifications: "
              + ", ".join(f"{k} {v}" for k, v in
                          sorted(result["counts"].items())))
        print(f"audit chain: "
              f"{'INTACT' if result['trace_intact'] else 'BROKEN'} "
              f"({result['trace']})")
        print(f"results written to: {result['results']}")
        return 0 if result["outcome"] == "completed" else 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
