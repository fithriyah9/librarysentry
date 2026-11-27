"""CLI: python -m librarysentry <command>

Commands:
  run           one unattended run (phases: watch, firewall, fetch, dedupe,
                file, brief). --demo-slow N adds interruptible slow work in
                the watch phase so the kill switch can be shown mid-run.
                --cycles N --interval S runs the autonomy loop instead:
                N cycles of OBSERVE → PLAN → ACT → VERIFY → REFLECT,
                S seconds apart (--once is the explicit single run).
  stop          engage the kill switch (creates STOP + STOP.json).
  stop --clear  clear a stop so a new run may start.
  status        show kill switch state.
  verify-trace  replay a trace file and check its integrity.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from librarysentry import __version__  # noqa: E402
from librarysentry.agent.loop import run_cycles  # noqa: E402
from librarysentry.config import load_config  # noqa: E402
from librarysentry.killswitch import KillSwitch, main as stop_main  # noqa: E402
from librarysentry.orchestrator import run_once  # noqa: E402
from librarysentry.trace import verify  # noqa: E402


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

    p_stop = sub.add_parser("stop", help="engage the kill switch")
    p_stop.add_argument("--reason", default="operator stop")
    p_stop.add_argument("--source", default="cli")
    p_stop.add_argument("--clear", action="store_true", help="clear a stop instead")

    sub.add_parser("status", help="show kill switch state")

    p_verify = sub.add_parser("verify-trace", help="check a trace file's integrity")
    p_verify.add_argument("path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        if args.cycles > 1:
            cfg = load_config(args.config)
            summary = run_cycles(cfg, args.cycles, args.interval)
            print(
                f"autonomy loop {summary['outcome']} — "
                f"{len(summary['cycles'])} cycle(s), trace: {summary['trace']}"
            )
            return {"completed": 0, "stopped": 2}.get(summary["outcome"], 3)
        return run_once(args.config, demo_slow_seconds=args.demo_slow)
    if args.command == "stop":
        if args.clear:
            switch = KillSwitch()
            print("STOP cleared" if switch.clear() else "no STOP was set")
            return 0
        return stop_main(["stop", "--reason", args.reason, "--source", args.source])
    if args.command == "status":
        print(json.dumps(KillSwitch().status(), indent=2))
        return 0 if not KillSwitch().is_stopped() else 2
    if args.command == "verify-trace":
        result = verify(args.path)
        print(json.dumps(result, indent=2))
        return 0 if result["intact"] else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
