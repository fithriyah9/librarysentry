"""Brief builder: the daily reading brief, compiled from the store.

One Markdown file per day in the library dir (``brief-YYYY-MM-DD.md``):

- **Topic Readiness & Knowledge Gaps** (H20-H26, top section) — per
  configured research topic: how many filed notes clear the BM25
  relevance threshold (coverage), the topic's target deadline, and the
  gaps the autonomy loop has open or has closed for it.
- **New since the last brief** — items first seen (or changed) after the
  previous brief was built; the store's ``last_brief_at`` meta is the
  watermark, so nothing is announced twice and nothing is skipped.
- **Changed pages** — web sources whose semantic content moved since
  the last snapshot, with the actual delta lines from the diff.
- **Autonomously Discovered Supporting Material** — items the loop's
  goals brought in through the Keenable adapter, labelled with the
  adapter's mode (live vs the transparent SANDBOX_FIXTURE_MODE).
- **Upcoming deadlines** — every dated deadline, soonest first, with
  days remaining and an ambiguity flag where the date was uncertain.
- **Source health** — the autonomy loop's per-source memory: health
  score, consecutive failures, last outcome, next scheduled check.

Deterministic: the brief is a pure function of the store's contents
(plus the queued page-change reports it consumes).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from . import keenable as keenable_mod
from . import relevance as relevance_mod
from .store import Store

LAST_BRIEF_KEY = "last_brief_at"


def _days_left(due: str, today: date) -> int:
    return (date.fromisoformat(due) - today).days


def _deadline_line(record: dict, today: date) -> str:
    days = _days_left(record["due_date"], today)
    if days < 0:
        when = f"{record['due_date']} — OVERDUE by {-days}d"
    elif days == 0:
        when = f"{record['due_date']} — TODAY"
    else:
        when = f"{record['due_date']} — in {days}d"
    flag = " ⚠ date ambiguous" if record["ambiguous"] else ""
    return (
        f"- **{when}** — {record['item_title']} "
        f"({record['source']}){flag}"
    )


def _topic_section(store: Store, topics, today: date) -> tuple[list[str], int]:
    """The readiness scorecard. Returns (lines, open_gap_count)."""
    lines = ["## Topic Readiness & Knowledge Gaps", ""]
    open_goals = store.open_goals(limit=200)
    gap_count = 0
    for topic in topics:
        coverage = store.topic_note_count(
            topic.name, relevance_mod.RELEVANCE_THRESHOLD)
        lines.append(f"### {topic.name}")
        lines.append(
            f"- Coverage: {coverage} relevant note(s) in the library"
            f" (BM25 ≥ {relevance_mod.RELEVANCE_THRESHOLD})"
        )
        if topic.target_deadline:
            try:
                days = _days_left(topic.target_deadline, today)
                lines.append(
                    f"- Target deadline: {topic.target_deadline}"
                    f" ({'in ' + str(days) + 'd' if days >= 0 else 'OVERDUE by ' + str(-days) + 'd'})"
                )
            except ValueError:
                lines.append(f"- Target deadline: {topic.target_deadline}")
        gaps = []
        if coverage < 3:
            gaps.append(f"coverage below 3 relevant notes ({coverage})")
        if topic.target_deadline:
            try:
                if 0 <= _days_left(topic.target_deadline, today) < 7:
                    gaps.append("target deadline inside 7 days")
            except ValueError:
                pass
        for goal in open_goals:
            if goal.get("topic") == topic.name:
                gaps.append(f"open {goal['kind']}: {goal['reason']}")
                gap_count += 1
        if gaps:
            for gap in gaps:
                lines.append(f"- ⚠ Gap: {gap}")
        else:
            lines.append("- No open gaps detected for this topic.")
        lines.append("")
    return lines, gap_count


def _integrity_section(reports) -> tuple[list[str], int]:
    """Data-integrity defects found in this run's structured files.
    Broken data is surfaced, never silently filed as fact."""
    defective = [r for r in reports if r.get("defects")]
    lines = ["## Data integrity (flagged this run)", ""]
    total = 0
    if not defective:
        lines.append("- No broken structured data detected this run.")
        lines.append("")
        return lines, 0
    for entry in defective:
        defects = entry["defects"]
        total += len(defects)
        lines.append(
            f"- **{entry['title']}** ({entry['source']}, "
            f"{entry.get('format', 'structured')}): "
            f"{len(defects)} defect(s)")
        for defect in defects[:10]:
            lines.append(
                f"  - ⚠ {defect['where']}: {defect['detail']}")
        if entry.get("canaries"):
            lines.append(
                f"  - Broken-record marker(s) in this file: "
                f"{', '.join(entry['canaries'])}")
    lines.append("")
    return lines, total


def build_brief(store: Store, library_dir: str | Path,
                now: datetime | None = None,
                topics=(), integrity_reports=()) -> tuple[Path, dict]:
    """Compile the brief, write it, advance the watermark.

    Returns (path, stats) where stats counts what the brief contains.
    """
    now = now or datetime.now(timezone.utc)
    today = now.date()
    since = store.get_meta(LAST_BRIEF_KEY)
    changed = store.items_changed_since(since)
    upcoming = store.upcoming_deadlines()
    states = store.all_source_states()
    page_changes = store.take_pending_page_changes()
    discovered = store.items_by_origin_since("keenable_goal", since)

    lines = [
        f"# Reading brief — {today.isoformat()}",
        "",
        f"Compiled by LibrarySentry at "
        f"{now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}.",
        f"Discovery adapter mode: {keenable_mod.mode_label()}",
        "",
    ]
    gap_count = 0
    if topics:
        topic_lines, gap_count = _topic_section(store, list(topics), today)
        lines += topic_lines
    lines += [
        "## New since the last brief",
        "",
    ]
    if changed["new"]:
        for item in changed["new"]:
            lines.append(
                f"- [{item['title']}]({item['link']}) — {item['source']}"
                f" (first seen {item['first_seen']})"
            )
    else:
        lines.append("- Nothing new.")
    lines += ["", "## Updated since the last brief", ""]
    if changed["updated"]:
        for item in changed["updated"]:
            lines.append(
                f"- [{item['title']}]({item['link']}) — {item['source']}"
                f" (changed {item['last_changed']})"
            )
    else:
        lines.append("- Nothing updated.")
    lines += ["", "## Changed pages (semantic diff)", ""]
    if page_changes:
        for change in page_changes:
            lines.append(
                f"- **{change.get('title') or change['source']}**"
                f" ({change['source']})"
            )
            for removed in change.get("removed", []):
                lines.append(f"  - − {removed}")
            for added in change.get("added", []):
                lines.append(f"  - + {added}")
    else:
        lines.append("- No watched page changed semantically.")
    lines += [
        "",
        "## Autonomously Discovered Supporting Material",
        "",
        f"Brought in by the loop's goals through the Keenable adapter"
        f" {keenable_mod.mode_label()}:",
        "",
    ]
    if discovered:
        for item in discovered:
            lines.append(
                f"- [{item['title']}]({item['link']}) — filed under"
                f" {item['source']} (first seen {item['first_seen']})"
            )
    else:
        lines.append("- None this period.")
    lines += ["", "## Upcoming deadlines", ""]
    if upcoming:
        for record in upcoming:
            lines.append(_deadline_line(record, today))
    else:
        lines.append("- No dated deadlines on file.")
    integrity_lines, integrity_defects = _integrity_section(
        list(integrity_reports))
    lines += [""] + integrity_lines
    lines += [
        "",
        "## Source health",
        "",
        "| Source | Health | Failures in a row | Last outcome | Next check |",
        "|---|---|---|---|---|",
    ]
    if states:
        for state in states:
            lines.append(
                f"| {state.source} | {state.health:.2f} |"
                f" {state.consecutive_failures} |"
                f" {state.last_outcome or '—'} |"
                f" {state.next_check_at or 'next cycle'} |"
            )
    else:
        lines.append("| — | — | — | no cycles recorded yet | — |")
    lines.append("")

    library = Path(library_dir)
    library.mkdir(parents=True, exist_ok=True)
    path = library / f"brief-{today.isoformat()}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    stamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    store.set_meta(LAST_BRIEF_KEY, stamp)
    stats = {
        "new_items": len(changed["new"]),
        "updated_items": len(changed["updated"]),
        "upcoming_deadlines": len(upcoming),
        "sources_tracked": len(states),
        "page_changes": len(page_changes),
        "discovered_items": len(discovered),
        "topic_gaps": gap_count,
        "integrity_defects": integrity_defects,
    }
    return path, stats
