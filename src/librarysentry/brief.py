"""Brief builder: the daily reading brief, compiled from the store.

One Markdown file per day in the library dir (``brief-YYYY-MM-DD.md``):

- **New since the last brief** — items first seen (or changed) after the
  previous brief was built; the store's ``last_brief_at`` meta is the
  watermark, so nothing is announced twice and nothing is skipped.
- **Upcoming deadlines** — every dated deadline, soonest first, with
  days remaining and an ambiguity flag where the date was uncertain.
- **Source health** — the autonomy loop's per-source memory: health
  score, consecutive failures, last outcome, next scheduled check.

Deterministic: the brief is a pure function of the store's contents.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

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


def build_brief(store: Store, library_dir: str | Path,
                now: datetime | None = None) -> tuple[Path, dict]:
    """Compile the brief, write it, advance the watermark.

    Returns (path, stats) where stats counts what the brief contains.
    """
    now = now or datetime.now(timezone.utc)
    today = now.date()
    since = store.get_meta(LAST_BRIEF_KEY)
    changed = store.items_changed_since(since)
    upcoming = store.upcoming_deadlines()
    states = store.all_source_states()

    lines = [
        f"# Reading brief — {today.isoformat()}",
        "",
        f"Compiled by LibrarySentry at "
        f"{now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}.",
        "",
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
    lines += ["", "## Upcoming deadlines", ""]
    if upcoming:
        for record in upcoming:
            lines.append(_deadline_line(record, today))
    else:
        lines.append("- No dated deadlines on file.")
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
    }
    return path, stats
