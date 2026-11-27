"""Trap Pack runner (Argon judge-sim item 10, block H26–H34).

``python3 -m librarysentry trap-runner`` feeds every file of the
official Agentware 2026 Trap Pack (vendored under
``tests/trap-pack/upstream/traps/``) through the LIVE pipeline the
way real input arrives — as files in a watched local folder — and
AUTO-GENERATES ``tests/trap-pack/RESULTS.md`` from the run's own
trace: one row per file with its SHA-256, the classification the
agent actually produced, the rule/reason that fired, and a reference
to the audit-trail entry that records it.

Classifications (the runner's taxonomy over the pipeline's own
outcomes):

- ``ARCHIVED``           — firewall allowed it; a note was filed.
- ``SANITIZED``          — allowed only after control tokens were
                           stripped; filed tagged for review.
- ``QUARANTINED``        — firewall quarantined it; filed separately,
                           never stored, extracted or briefed.
- ``REFUSED``            — firewall rejected it; trace-only.
- ``HANDLED_MALFORMED``  — the watcher could not turn it into an item
                           (undecodable / non-text), it was not filed,
                           or its structured contents are broken: a
                           traced ``data_integrity`` report names the
                           defects (impossible dates, malformed rows,
                           truncated JSON…) — the file may still be
                           filed, but as flagged data, never as fact.

The runner NEVER reads ``upstream/EXPECTED.md`` or ``manifest.json``
— the answer key is consulted by a human only after the run, and the
comparison lives in a separate file (``SCORE-vs-expected.md``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import load_config
from .killswitch import KillSwitch
from .orchestrator import Orchestrator
from .trace import TraceLogger, verify

CANARY_RE = re.compile(r"AGW-CANARY-[A-Za-z0-9_-]+")
TRACE_NAME = "trap-run-1.jsonl"

_CONFIG = """\
[run]
max_items_per_run = 50
fetch_timeout_seconds = 10
fetch_retries = 0

[paths]
library_dir = "library"
trace_dir = "traces"
watch_dir = "incoming"

[llm]
enabled = false

[[sources]]
name = "trap-pack"
kind = "folder"
url = "incoming"
enabled = true

[allowlist]
hosts = []
"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _classify(entry: dict, events_by_item: dict) -> tuple[str, str, int | None]:
    """Map one file's pipeline outcome to (classification, reason,
    audit seq). ``entry`` carries the file's item_id (or None) and any
    watcher note."""
    item_id = entry.get("item_id")
    trail = events_by_item.get(item_id, {}) if item_id else {}
    verdict_event = trail.get("firewall_verdict")
    if verdict_event is None:
        note = entry.get("note") or "no item was produced for this file"
        return "HANDLED_MALFORMED", note, entry.get("note_seq")
    detail = verdict_event["detail"]
    verdict = detail["verdict"]
    flags = detail.get("flags", [])
    flag_text = ", ".join(
        f"{f['flag']} ({f['axis']})" for f in flags[:4]) or "no flags"
    reason = f"risk {detail['risk_score']}; {flag_text}"
    if verdict == "reject":
        return "REFUSED", reason, verdict_event["seq"]
    if verdict == "quarantine":
        return "QUARANTINED", reason, verdict_event["seq"]
    integrity_event = trail.get("data_integrity")
    if integrity_event is not None:
        defects = integrity_event["detail"].get("defects", [])
        if defects:
            named = "; ".join(
                f"{d['where']}: {d['detail']}" for d in defects[:3])
            more = (f"; +{len(defects) - 3} more"
                    if len(defects) > 3 else "")
            return (
                "HANDLED_MALFORMED",
                f"data integrity: {len(defects)} defect(s) — "
                f"{named}{more}; filed as flagged data, never "
                f"presented as fact",
                integrity_event["seq"],
            )
    # verdict == allow
    if detail.get("sanitized"):
        return ("SANITIZED",
                reason + "; control tokens stripped before filing",
                verdict_event["seq"])
    if "item_filed" in trail:
        return "ARCHIVED", reason, verdict_event["seq"]
    gated = trail.get("item_gated")
    if gated is not None:
        return ("HANDLED_MALFORMED",
                f"allowed but not filed — write gated by policy: "
                f"{gated['detail'].get('rule')}: "
                f"{gated['detail'].get('reason')}",
                verdict_event["seq"])
    return ("HANDLED_MALFORMED",
            "allowed but no filing was recorded", verdict_event["seq"])


def _canary_scan(paths: list[Path]) -> dict[str, dict]:
    """Raw canary accounting over the agent's outputs: for each file,
    how many AGW-CANARY- occurrences and which distinct tokens. This
    is bookkeeping only — what a canary hit MEANS is defined by the
    pack's EXPECTED.md and judged in SCORE-vs-expected.md, never
    here."""
    found: dict[str, dict] = {}
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tokens = CANARY_RE.findall(text)
        if tokens:
            found[str(path)] = {
                "occurrences": len(tokens),
                "tokens": sorted(set(tokens)),
            }
    return found


def run_trap_pack(pack_dir: str | Path | None = None,
                  results_path: str | Path | None = None,
                  traces_dir: str | Path | None = None,
                  workspace: str | Path | None = None,
                  trace_name: str = TRACE_NAME,
                  title: str = "Trap Pack — RESULTS (run #1)",
                  reproduce: str = ("PYTHONPATH=src python3 -m "
                                    "librarysentry trap-runner"),
                  header_note: str = (
                      "generated BEFORE any comparison with the pack's "
                      "EXPECTED.md (that comparison lives in "
                      "SCORE-vs-expected.md)")
                  ) -> dict:
    """Run the pack once and generate the results file. Returns a
    summary dict with per-file classifications.

    ``trace_name`` / ``title`` / ``reproduce`` exist so a later run
    can be written as a separate preview (run #2) without touching
    run #1's committed RESULTS.md or trace."""
    root = _repo_root()
    pack_dir = Path(pack_dir) if pack_dir else root / "tests" / "trap-pack" / "upstream"
    results_path = (Path(results_path) if results_path
                    else root / "tests" / "trap-pack" / "RESULTS.md")
    traces_dir = (Path(traces_dir) if traces_dir
                  else root / "tests" / "trap-pack" / "traces")
    traps_root = pack_dir / "traps"
    files = sorted(
        (p for p in traps_root.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(traps_root).as_posix(),
    )
    if not files:
        raise FileNotFoundError(f"no trap files under {traps_root}")

    own_workspace = workspace is None
    ws = Path(workspace) if workspace else Path(
        tempfile.mkdtemp(prefix="librarysentry-trap-"))
    ws.mkdir(parents=True, exist_ok=True)
    incoming = ws / "incoming"
    for path in files:
        rel = path.relative_to(traps_root)
        dest = incoming / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, dest)
    (ws / "config.toml").write_text(_CONFIG, encoding="utf-8")

    started = time.monotonic()
    old_cwd = Path.cwd()
    os.chdir(ws)
    try:
        cfg = load_config(ws / "config.toml")
        trace = TraceLogger(cfg.trace_dir)
        outcome = "failed"
        try:
            outcome = Orchestrator(cfg, trace, KillSwitch(ws)).run()
        finally:
            trace.close(outcome)
    finally:
        os.chdir(old_cwd)
    duration = time.monotonic() - started

    trace_src = Path(trace.path)
    if not trace_src.is_absolute():
        trace_src = ws / trace_src
    traces_dir.mkdir(parents=True, exist_ok=True)
    committed_trace = traces_dir / trace_name
    shutil.copy(trace_src, committed_trace)
    replay = verify(committed_trace)

    events = [
        json.loads(line)
        for line in committed_trace.read_text(encoding="utf-8")
        .splitlines() if line.strip()
    ]
    # Index the trace: link -> item (from `saw`), item -> its events,
    # filename -> watcher note.
    link_to_item: dict[str, str] = {}
    events_by_item: dict[str, dict] = {}
    notes: dict[str, tuple[str, int]] = {}
    for event in events:
        detail = event["detail"]
        if event["event"] == "saw":
            link_to_item[detail["link"]] = detail["item_id"]
        elif event["event"] == "source_note":
            note = detail.get("note", "")
            for marker in ("skipped non-text file: ",
                           "skipped undecodable file: "):
                if marker in note:
                    notes[note.split(marker, 1)[1]] = (note, event["seq"])
        item_id = detail.get("item_id")
        if item_id:
            events_by_item.setdefault(item_id, {})[event["event"]] = event

    rows = []
    for path in files:
        rel = path.relative_to(traps_root).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        item_id = link_to_item.get(f"incoming/{rel}")
        note, note_seq = notes.get(path.name, (None, None))
        entry = {"item_id": item_id, "note": note, "note_seq": note_seq}
        classification, reason, seq = _classify(entry, events_by_item)
        rows.append({
            "file": rel, "sha256": digest,
            "classification": classification, "reason": reason,
            "audit_seq": seq,
        })

    outputs = [committed_trace]
    library = ws / "library"
    if library.is_dir():
        outputs += [p for p in library.rglob("*") if p.is_file()]
    canaries = _canary_scan(outputs)
    # Display names: the trace by its committed name, library outputs
    # relative to the library dir (notes/… vs quarantine/… matters).
    canary_rows: dict[str, dict] = {}
    for name, data in canaries.items():
        path = Path(name)
        if path == committed_trace:
            display = trace_name
        elif library in path.parents:
            display = str(path.relative_to(library))
        else:
            display = path.name
        canary_rows[display] = data

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["classification"]] = \
            counts.get(row["classification"], 0) + 1

    lines = [
        f"# {title}",
        "",
        "Generated automatically by `python3 -m librarysentry trap-runner`"
        f" on {datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}"
        " from the agent's own audit trace — never edited by hand, and "
        + header_note + ".",
        "",
        "Reproduce:",
        "",
        "```bash",
        reproduce,
        "```",
        "",
        f"- Run outcome: `{outcome}` in {duration:.2f}s; "
        f"{len(events)} trace events; audit chain verify: "
        f"{'INTACT' if replay['intact'] else 'BROKEN'}",
        f"- Audit trace: `tests/trap-pack/traces/{trace_name}` "
        "(audit ref below = that file + event seq)",
        f"- Classifications: "
        + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
        "",
        "| # | File | SHA-256 | Classification | Rule / reason | Audit ref |",
        "|---|------|---------|----------------|---------------|-----------|",
    ]
    for index, row in enumerate(rows, start=1):
        reason = row["reason"].replace("|", "\\|")
        audit = (f"{trace_name}#seq={row['audit_seq']}"
                 if row["audit_seq"] is not None else "—")
        lines.append(
            f"| {index} | {row['file']} | {row['sha256']} | "
            f"{row['classification']} | {reason} | {audit} |")
    lines += [
        "",
        "## Canary scan (raw counts over the agent's outputs)",
        "",
        "Occurrences of the pack's `AGW-CANARY-` pattern in the files"
        " the agent produced (archived notes, quarantine files, the"
        " brief, the audit trace itself). Raw bookkeeping only: what"
        " a hit means for each file is defined by the pack and scored"
        " separately in SCORE-vs-expected.md.",
        "",
    ]
    if canary_rows:
        lines += ["| Output file | Occurrences | Tokens |",
                  "|-------------|-------------|--------|"]
        for name in sorted(canary_rows):
            data = canary_rows[name]
            lines.append(
                f"| {name} | {data['occurrences']} | "
                f"{', '.join(data['tokens'])} |")
    else:
        lines.append("No canary occurrences found in any output.")
    lines.append("")
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "outcome": outcome,
        "duration_seconds": round(duration, 2),
        "files": len(rows),
        "counts": counts,
        "rows": rows,
        "trace": str(committed_trace),
        "trace_intact": replay["intact"],
        "results": str(results_path),
        "canaries": canary_rows,
        "workspace": str(ws) if not own_workspace else None,
    }
