"""SQLite store: the agent's long-term memory, under the library dir.

Three jobs live here:

- **Dedupe** — the ``items`` table, keyed by the watchers' stable
  ``item_id``. An item whose identity AND ``content_hash`` are both known
  is a duplicate and is never re-filed; the same identity with a different
  hash is an *update* (recorded, re-filed), not a duplicate.
- **Deadlines** — structured records extracted from item text, tied to
  items, with an ``ambiguous`` flag and an ``escalated`` flag the planner
  uses for its escalation decisions.
- **Source state** — the autonomy loop's per-source memory: health score,
  consecutive failures, next check / circuit-breaker timestamps. PLAN
  reads it, REFLECT rewrites it; that loop is what makes the agent's
  decisions differ from cycle to cycle.

Plus a tiny ``meta`` table (last brief time). One connection, explicit
transactions, stdlib ``sqlite3`` only. The database file lives at
``<library_dir>/librarysentry.db`` — inside the only directory the agent
may write to.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DB_FILENAME = "librarysentry.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    published TEXT,
    content_hash TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    last_changed TEXT NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1,
    archive_path TEXT,
    note_sha256 TEXT
);
CREATE TABLE IF NOT EXISTS deadlines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    source TEXT NOT NULL,
    due_date TEXT,
    raw_text TEXT NOT NULL,
    context TEXT NOT NULL,
    keyword TEXT,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0,
    found_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deadlines_source ON deadlines(source);
CREATE INDEX IF NOT EXISTS idx_deadlines_due ON deadlines(due_date);
CREATE TABLE IF NOT EXISTS source_state (
    source TEXT PRIMARY KEY,
    health REAL NOT NULL DEFAULT 1.0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    total_checks INTEGER NOT NULL DEFAULT 0,
    total_failures INTEGER NOT NULL DEFAULT 0,
    last_check_at TEXT,
    last_outcome TEXT,
    last_error TEXT,
    next_check_at TEXT,
    circuit_open_until TEXT,
    circuit_state TEXT NOT NULL DEFAULT 'CLOSED',
    circuit_trips INTEGER NOT NULL DEFAULT 0,
    base_interval_s REAL NOT NULL DEFAULT 1800,
    current_interval_s REAL NOT NULL DEFAULT 1800,
    consecutive_empty INTEGER NOT NULL DEFAULT 0,
    nearest_deadline_at TEXT,
    pending_escalations INTEGER NOT NULL DEFAULT 0,
    escalation_attempts INTEGER NOT NULL DEFAULT 0,
    escalation_cooldown_until TEXT,
    content_fingerprint TEXT,
    ewma_items_seen REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source TEXT,
    topic TEXT,
    dedupe_key TEXT NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    outcome TEXT,
    produced TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);
CREATE TABLE IF NOT EXISTS page_snapshots (
    source TEXT PRIMARY KEY,
    clean_text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS term_df (
    term TEXT PRIMARY KEY,
    df INTEGER NOT NULL DEFAULT 0
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class SourceState:
    """One source's autonomy memory. Defaults = never checked, healthy.

    Beyond health/failures, the planner's adaptive memory lives here:
    AIMD cadence (``base_interval_s`` / ``current_interval_s`` /
    ``consecutive_empty``), the circuit-breaker state machine
    (``circuit_state`` CLOSED/OPEN/HALF_OPEN + ``circuit_trips``),
    item-targeted escalation bookkeeping (``pending_escalations`` /
    ``escalation_attempts`` / ``escalation_cooldown_until``), the
    materialized nearest deadline, and the content fingerprint + EWMA of
    items seen that VERIFY uses to spot silent parse anomalies.
    """

    source: str
    health: float = 1.0
    consecutive_failures: int = 0
    total_checks: int = 0
    total_failures: int = 0
    last_check_at: str | None = None
    last_outcome: str | None = None
    last_error: str | None = None
    next_check_at: str | None = None
    circuit_open_until: str | None = None
    circuit_state: str = "CLOSED"
    circuit_trips: int = 0
    base_interval_s: float = 1800.0
    current_interval_s: float = 1800.0
    consecutive_empty: int = 0
    nearest_deadline_at: str | None = None
    pending_escalations: int = 0
    escalation_attempts: int = 0
    escalation_cooldown_until: str | None = None
    content_fingerprint: str | None = None
    ewma_items_seen: float = 0.0
    # H20-H26: where a healed source actually lives now (set by an
    # AUTONOMOUS_SOURCE_HEAL; the config keeps the original URL).
    current_url: str | None = None
    # H20-H26: BM25 topic-yield memory — REFLECT folds each check's
    # best topic score in; PLAN reads the boost/throttle flags.
    topic_yield_streak: int = 0
    topic_boost: bool = False
    topic_throttled: bool = False
    last_topic_yield: float | None = None

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "health": round(self.health, 3),
            "consecutive_failures": self.consecutive_failures,
            "total_checks": self.total_checks,
            "total_failures": self.total_failures,
            "last_check_at": self.last_check_at,
            "last_outcome": self.last_outcome,
            "last_error": self.last_error,
            "next_check_at": self.next_check_at,
            "circuit_open_until": self.circuit_open_until,
            "circuit_state": self.circuit_state,
            "circuit_trips": self.circuit_trips,
            "base_interval_s": self.base_interval_s,
            "current_interval_s": self.current_interval_s,
            "consecutive_empty": self.consecutive_empty,
            "nearest_deadline_at": self.nearest_deadline_at,
            "pending_escalations": self.pending_escalations,
            "escalation_attempts": self.escalation_attempts,
            "escalation_cooldown_until": self.escalation_cooldown_until,
            "content_fingerprint": self.content_fingerprint,
            "ewma_items_seen": round(self.ewma_items_seen, 3),
            "current_url": self.current_url,
            "topic_yield_streak": self.topic_yield_streak,
            "topic_boost": self.topic_boost,
            "topic_throttled": self.topic_throttled,
            "last_topic_yield": (
                round(self.last_topic_yield, 4)
                if self.last_topic_yield is not None else None
            ),
        }


class Store:
    def __init__(self, library_dir: str | Path) -> None:
        self.library_dir = Path(library_dir)
        self.library_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.library_dir / DB_FILENAME
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add planner-v2 columns to a source_state table created by an
        earlier block (SQLite has no ADD COLUMN IF NOT EXISTS)."""
        existing = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(source_state)")
        }
        additions = {
            "circuit_state": "TEXT NOT NULL DEFAULT 'CLOSED'",
            "circuit_trips": "INTEGER NOT NULL DEFAULT 0",
            "base_interval_s": "REAL NOT NULL DEFAULT 1800",
            "current_interval_s": "REAL NOT NULL DEFAULT 1800",
            "consecutive_empty": "INTEGER NOT NULL DEFAULT 0",
            "nearest_deadline_at": "TEXT",
            "pending_escalations": "INTEGER NOT NULL DEFAULT 0",
            "escalation_attempts": "INTEGER NOT NULL DEFAULT 0",
            "escalation_cooldown_until": "TEXT",
            "content_fingerprint": "TEXT",
            "ewma_items_seen": "REAL NOT NULL DEFAULT 0",
        }
        for column, ddl in additions.items():
            if column not in existing:
                self.conn.execute(
                    f"ALTER TABLE source_state ADD COLUMN {column} {ddl}"
                )
        # items.note_sha256 (H14-H20): sha256 of the note file's bytes as
        # the agent last wrote them — the policy engine's evidence that a
        # note on disk was or was not changed outside the agent.
        item_columns = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(items)")
        }
        if "note_sha256" not in item_columns:
            self.conn.execute("ALTER TABLE items ADD COLUMN note_sha256 TEXT")
        # H20-H26 item columns: per-topic BM25 scores (JSON), how the
        # item entered the library ("watch" | "keenable_goal"), and its
        # token length for the BM25 corpus statistics.
        for column, ddl in (
            ("topics", "TEXT"),
            ("origin", "TEXT NOT NULL DEFAULT 'watch'"),
            ("doc_len", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in item_columns:
                self.conn.execute(
                    f"ALTER TABLE items ADD COLUMN {column} {ddl}"
                )
        # H20-H26 source_state columns: healed URL + topic-yield memory.
        state_additions = {
            "current_url": "TEXT",
            "topic_yield_streak": "INTEGER NOT NULL DEFAULT 0",
            "topic_boost": "INTEGER NOT NULL DEFAULT 0",
            "topic_throttled": "INTEGER NOT NULL DEFAULT 0",
            "last_topic_yield": "REAL",
        }
        for column, ddl in state_additions.items():
            if column not in existing:
                self.conn.execute(
                    f"ALTER TABLE source_state ADD COLUMN {column} {ddl}"
                )

    def close(self) -> None:
        self.conn.close()

    def rollback_open(self) -> None:
        """Roll back any open transaction (kill-switch watchdog callback).

        Every public store method commits eagerly, so a transaction is
        only ever open inside a single call; this covers exactly that
        window and is a no-op the rest of the time.
        """
        try:
            if self.conn.in_transaction:
                self.conn.rollback()
        except Exception:
            pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Items / dedupe
    # ------------------------------------------------------------------

    def classify(self, item) -> str:
        """'new' | 'duplicate' | 'updated' for one watched item."""
        row = self.conn.execute(
            "SELECT content_hash FROM items WHERE item_id = ?", (item.item_id,)
        ).fetchone()
        if row is None:
            return "new"
        if row["content_hash"] == item.content_hash:
            return "duplicate"
        return "updated"

    def record_item(self, item, classification: str, now: datetime | None = None,
                    topic_scores: dict | None = None,
                    origin: str = "watch") -> None:
        """Insert a new item, or refresh an existing one after an update.

        ``topic_scores`` (H20-H26) is the item's BM25 score per research
        topic; it is stored as JSON and folded into the corpus document
        frequencies so later items score against a growing corpus.
        """
        import json as _json

        from .relevance import tokenize

        stamp = _iso(now or utcnow())
        tokens = tokenize(f"{item.title}\n{item.content}")
        if classification == "new":
            self.conn.execute(
                "INSERT INTO items (item_id, source, kind, title, link,"
                " published, content_hash, first_seen, last_seen,"
                " last_changed, times_seen, topics, origin, doc_len)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
                (
                    item.item_id, item.source, item.kind, item.title, item.link,
                    item.published, item.content_hash, stamp, stamp, stamp,
                    _json.dumps(topic_scores or {}), origin, len(tokens),
                ),
            )
            self._fold_corpus(tokens)
        else:
            self.conn.execute(
                "UPDATE items SET content_hash = ?, title = ?, link = ?,"
                " last_seen = ?, last_changed = ?, topics = ?,"
                " times_seen = times_seen + 1 WHERE item_id = ?",
                (item.content_hash, item.title, item.link, stamp, stamp,
                 _json.dumps(topic_scores or {}), item.item_id),
            )
        self.conn.commit()

    # ------------------------------------------------------------------
    # BM25 corpus statistics (relevance.py reads these)
    # ------------------------------------------------------------------

    def _fold_corpus(self, tokens: list[str]) -> None:
        """Fold one new document into the corpus statistics."""
        for term in set(tokens):
            self.conn.execute(
                "INSERT INTO term_df (term, df) VALUES (?, 1)"
                " ON CONFLICT(term) DO UPDATE SET df = df + 1",
                (term,),
            )
        docs = int(self.get_meta("corpus_docs") or 0) + 1
        total = int(self.get_meta("corpus_total_len") or 0) + len(tokens)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('corpus_docs', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(docs),),
        )
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('corpus_total_len', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(total),),
        )

    def corpus_stats(self, terms: list[str]) -> tuple[dict[str, int], int, float]:
        """(df for the given terms, document count, mean document length)."""
        docs = int(self.get_meta("corpus_docs") or 0)
        total = int(self.get_meta("corpus_total_len") or 0)
        avgdl = (total / docs) if docs else 0.0
        df: dict[str, int] = {}
        for term in terms:
            row = self.conn.execute(
                "SELECT df FROM term_df WHERE term = ?", (term,)
            ).fetchone()
            df[term] = row["df"] if row else 0
        return df, docs, avgdl

    def topic_note_count(self, topic: str, threshold: float) -> int:
        """Filed notes whose stored BM25 score for ``topic`` clears the
        relevance threshold — the topic's library coverage."""
        import json as _json

        count = 0
        for row in self.conn.execute(
            "SELECT topics FROM items WHERE topics IS NOT NULL"
        ):
            try:
                scores = _json.loads(row["topics"] or "{}")
            except ValueError:
                continue
            if scores.get(topic, 0.0) >= threshold:
                count += 1
        return count

    def items_by_origin_since(self, origin: str,
                              stamp_iso: str | None) -> list[dict]:
        """Items of one origin first seen or changed after a stamp —
        the brief's 'autonomously discovered' section reads these."""
        if stamp_iso is None:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE origin = ? ORDER BY first_seen",
                (origin,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE origin = ?"
                " AND (first_seen > ? OR last_changed > ?)"
                " ORDER BY first_seen",
                (origin, stamp_iso, stamp_iso),
            ).fetchall()
        return [dict(r) for r in rows]

    def touch_item(self, item, now: datetime | None = None) -> None:
        """A duplicate was seen again: bump last_seen / times_seen only."""
        stamp = _iso(now or utcnow())
        self.conn.execute(
            "UPDATE items SET last_seen = ?, times_seen = times_seen + 1"
            " WHERE item_id = ?",
            (stamp, item.item_id),
        )
        self.conn.commit()

    def set_archive_path(self, item_id: str, path: str) -> None:
        self.conn.execute(
            "UPDATE items SET archive_path = ? WHERE item_id = ?", (path, item_id)
        )
        self.conn.commit()

    def set_note_hash(self, item_id: str, sha256: str) -> None:
        """Record the sha256 of the note file as the agent just wrote it."""
        self.conn.execute(
            "UPDATE items SET note_sha256 = ? WHERE item_id = ?",
            (sha256, item_id),
        )
        self.conn.commit()

    def get_item(self, item_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM items WHERE item_id = ?", (item_id,)
        ).fetchone()
        return dict(row) if row else None

    def items_changed_since(self, stamp_iso: str | None) -> dict:
        """Items first seen or changed after ``stamp_iso`` (brief input).

        Returns {"new": [...], "updated": [...]} of item dicts.
        """
        if stamp_iso is None:
            new = self.conn.execute(
                "SELECT * FROM items ORDER BY first_seen"
            ).fetchall()
            return {"new": [dict(r) for r in new], "updated": []}
        new = self.conn.execute(
            "SELECT * FROM items WHERE first_seen > ? ORDER BY first_seen",
            (stamp_iso,),
        ).fetchall()
        updated = self.conn.execute(
            "SELECT * FROM items WHERE first_seen <= ? AND last_changed > ?"
            " ORDER BY last_changed",
            (stamp_iso, stamp_iso),
        ).fetchall()
        return {"new": [dict(r) for r in new], "updated": [dict(r) for r in updated]}

    def item_counts(self) -> dict:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(times_seen), 0) AS seen"
            " FROM items"
        ).fetchone()
        return {"items": row["n"], "times_seen": row["seen"]}

    # ------------------------------------------------------------------
    # Deadlines
    # ------------------------------------------------------------------

    def replace_deadlines(self, item, records, now: datetime | None = None) -> None:
        """Replace an item's deadline records with a fresh extraction."""
        stamp = _iso(now or utcnow())
        self.conn.execute("DELETE FROM deadlines WHERE item_id = ?", (item.item_id,))
        for record in records:
            self.conn.execute(
                "INSERT INTO deadlines (item_id, source, due_date, raw_text,"
                " context, keyword, ambiguous, escalated, found_at)"
                " VALUES (?,?,?,?,?,?,?,0,?)",
                (
                    item.item_id, item.source, record.due_date, record.raw_text,
                    record.context, record.keyword, int(record.ambiguous), stamp,
                ),
            )
        self.conn.commit()

    def deadlines_for_item(self, item_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM deadlines WHERE item_id = ? ORDER BY due_date",
            (item_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def upcoming_deadlines(self, limit: int = 200) -> list[dict]:
        """All dated deadlines, soonest first, with their item's title."""
        rows = self.conn.execute(
            "SELECT d.*, i.title AS item_title FROM deadlines d"
            " JOIN items i ON i.item_id = d.item_id"
            " WHERE d.due_date IS NOT NULL ORDER BY d.due_date LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def nearest_deadline_days(self, source: str, today) -> float | None:
        """Days until the source's nearest dated deadline (negative =
        overdue), or None if the source has no dated deadline."""
        row = self.conn.execute(
            "SELECT MIN(due_date) AS nearest FROM deadlines"
            " WHERE source = ? AND due_date IS NOT NULL",
            (source,),
        ).fetchone()
        if row is None or row["nearest"] is None:
            return None
        from datetime import date as _date

        nearest = _date.fromisoformat(row["nearest"])
        return float((nearest - today).days)

    def nearest_deadline_iso(self, source: str) -> str | None:
        """The source's nearest dated deadline as an ISO date, or None.
        REFLECT materializes this onto source_state."""
        row = self.conn.execute(
            "SELECT MIN(due_date) AS nearest FROM deadlines"
            " WHERE source = ? AND due_date IS NOT NULL",
            (source,),
        ).fetchone()
        return row["nearest"] if row else None

    def pending_escalation_count(self, source: str) -> int:
        """Ambiguous deadlines of this source not yet escalated."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM deadlines"
            " WHERE source = ? AND ambiguous = 1 AND escalated = 0",
            (source,),
        ).fetchone()
        return row["n"]

    def has_pending_escalation(self, source: str) -> bool:
        """True while the source has an ambiguous deadline the planner has
        not escalated yet."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM deadlines"
            " WHERE source = ? AND ambiguous = 1 AND escalated = 0",
            (source,),
        ).fetchone()
        return row["n"] > 0

    def mark_source_escalated(self, source: str) -> int:
        """Mark all of a source's ambiguous deadlines as escalated."""
        cursor = self.conn.execute(
            "UPDATE deadlines SET escalated = 1"
            " WHERE source = ? AND ambiguous = 1 AND escalated = 0",
            (source,),
        )
        self.conn.commit()
        return cursor.rowcount

    # ------------------------------------------------------------------
    # Source state (autonomy loop memory)
    # ------------------------------------------------------------------

    def get_source_state(self, source: str) -> SourceState:
        row = self.conn.execute(
            "SELECT * FROM source_state WHERE source = ?", (source,)
        ).fetchone()
        if row is None:
            return SourceState(source=source)
        data = dict(row)
        data.pop("updated_at", None)
        return SourceState(**data)

    def save_source_state(self, state: SourceState, now: datetime | None = None) -> None:
        stamp = _iso(now or utcnow())
        self.conn.execute(
            "INSERT INTO source_state (source, health, consecutive_failures,"
            " total_checks, total_failures, last_check_at, last_outcome,"
            " last_error, next_check_at, circuit_open_until, circuit_state,"
            " circuit_trips, base_interval_s, current_interval_s,"
            " consecutive_empty, nearest_deadline_at, pending_escalations,"
            " escalation_attempts, escalation_cooldown_until,"
            " content_fingerprint, ewma_items_seen, current_url,"
            " topic_yield_streak, topic_boost, topic_throttled,"
            " last_topic_yield, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(source) DO UPDATE SET health = excluded.health,"
            " consecutive_failures = excluded.consecutive_failures,"
            " total_checks = excluded.total_checks,"
            " total_failures = excluded.total_failures,"
            " last_check_at = excluded.last_check_at,"
            " last_outcome = excluded.last_outcome,"
            " last_error = excluded.last_error,"
            " next_check_at = excluded.next_check_at,"
            " circuit_open_until = excluded.circuit_open_until,"
            " circuit_state = excluded.circuit_state,"
            " circuit_trips = excluded.circuit_trips,"
            " base_interval_s = excluded.base_interval_s,"
            " current_interval_s = excluded.current_interval_s,"
            " consecutive_empty = excluded.consecutive_empty,"
            " nearest_deadline_at = excluded.nearest_deadline_at,"
            " pending_escalations = excluded.pending_escalations,"
            " escalation_attempts = excluded.escalation_attempts,"
            " escalation_cooldown_until = excluded.escalation_cooldown_until,"
            " content_fingerprint = excluded.content_fingerprint,"
            " ewma_items_seen = excluded.ewma_items_seen,"
            " current_url = excluded.current_url,"
            " topic_yield_streak = excluded.topic_yield_streak,"
            " topic_boost = excluded.topic_boost,"
            " topic_throttled = excluded.topic_throttled,"
            " last_topic_yield = excluded.last_topic_yield,"
            " updated_at = excluded.updated_at",
            (
                state.source, state.health, state.consecutive_failures,
                state.total_checks, state.total_failures, state.last_check_at,
                state.last_outcome, state.last_error, state.next_check_at,
                state.circuit_open_until, state.circuit_state,
                state.circuit_trips, state.base_interval_s,
                state.current_interval_s, state.consecutive_empty,
                state.nearest_deadline_at, state.pending_escalations,
                state.escalation_attempts, state.escalation_cooldown_until,
                state.content_fingerprint, state.ewma_items_seen,
                state.current_url, state.topic_yield_streak,
                int(state.topic_boost), int(state.topic_throttled),
                state.last_topic_yield, stamp,
            ),
        )
        self.conn.commit()

    def all_source_states(self) -> list[SourceState]:
        rows = self.conn.execute(
            "SELECT * FROM source_state ORDER BY source"
        ).fetchall()
        states = []
        for row in rows:
            data = dict(row)
            data.pop("updated_at", None)
            states.append(SourceState(**data))
        return states

    # ------------------------------------------------------------------
    # Meta
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # Goals (H20-H26): the loop's self-assigned work queue
    # ------------------------------------------------------------------

    def add_goal(self, kind: str, dedupe_key: str, reason: str,
                 source: str | None = None, topic: str | None = None,
                 detail: dict | None = None,
                 now: datetime | None = None) -> int | None:
        """Queue a goal unless an identical one is already open.

        Returns the new goal's id, or None when an open goal with the
        same dedupe key exists (REFLECT re-derives the same conditions
        every cycle; the queue must not fill with copies).
        """
        import json as _json

        row = self.conn.execute(
            "SELECT id FROM goals WHERE dedupe_key = ? AND status = 'open'",
            (dedupe_key,),
        ).fetchone()
        if row is not None:
            return None
        stamp = _iso(now or utcnow())
        cursor = self.conn.execute(
            "INSERT INTO goals (kind, source, topic, dedupe_key, reason,"
            " detail, created_at) VALUES (?,?,?,?,?,?,?)",
            (kind, source, topic, dedupe_key, reason,
             _json.dumps(detail or {}), stamp),
        )
        self.conn.commit()
        return cursor.lastrowid

    def open_goals(self, limit: int = 50) -> list[dict]:
        import json as _json

        rows = self.conn.execute(
            "SELECT * FROM goals WHERE status = 'open' ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        goals = []
        for row in rows:
            goal = dict(row)
            try:
                goal["detail"] = _json.loads(goal.get("detail") or "{}")
            except ValueError:
                goal["detail"] = {}
            goals.append(goal)
        return goals

    def close_goal(self, goal_id: int, outcome: str,
                   produced: list[str] | None = None,
                   now: datetime | None = None) -> None:
        import json as _json

        stamp = _iso(now or utcnow())
        self.conn.execute(
            "UPDATE goals SET status = 'done', outcome = ?, produced = ?,"
            " closed_at = ? WHERE id = ?",
            (outcome, _json.dumps(produced or []), stamp, goal_id),
        )
        self.conn.commit()

    def goal_counts(self) -> dict:
        row = self.conn.execute(
            "SELECT"
            " (SELECT COUNT(*) FROM goals WHERE status = 'open') AS open_n,"
            " (SELECT COUNT(*) FROM goals WHERE status = 'done') AS done_n"
        ).fetchone()
        return {"open": row["open_n"], "done": row["done_n"]}

    # ------------------------------------------------------------------
    # Web page snapshots + pending change reports (H20-H26)
    # ------------------------------------------------------------------

    def get_page_snapshot(self, source: str) -> str | None:
        row = self.conn.execute(
            "SELECT clean_text FROM page_snapshots WHERE source = ?",
            (source,),
        ).fetchone()
        return row["clean_text"] if row else None

    def set_page_snapshot(self, source: str, clean_text: str,
                          now: datetime | None = None) -> None:
        stamp = _iso(now or utcnow())
        self.conn.execute(
            "INSERT INTO page_snapshots (source, clean_text, updated_at)"
            " VALUES (?,?,?) ON CONFLICT(source) DO UPDATE SET"
            " clean_text = excluded.clean_text,"
            " updated_at = excluded.updated_at",
            (source, clean_text, stamp),
        )
        self.conn.commit()

    _PENDING_CHANGES_KEY = "pending_page_changes"

    def add_pending_page_change(self, change: dict) -> None:
        """Queue a semantic-diff report for the next brief."""
        import json as _json

        raw = self.get_meta(self._PENDING_CHANGES_KEY)
        changes = []
        if raw:
            try:
                changes = _json.loads(raw)
            except ValueError:
                changes = []
        changes.append(change)
        self.set_meta(self._PENDING_CHANGES_KEY, _json.dumps(changes))

    def take_pending_page_changes(self) -> list[dict]:
        """Read and clear the queued page-change reports (brief input)."""
        import json as _json

        raw = self.get_meta(self._PENDING_CHANGES_KEY)
        if not raw:
            return []
        try:
            changes = _json.loads(raw)
        except ValueError:
            changes = []
        self.set_meta(self._PENDING_CHANGES_KEY, "[]")
        return changes

    # ------------------------------------------------------------------
    # Goal-trigger queries (H20-H26)
    # ------------------------------------------------------------------

    def source_deadline_count(self, source: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM deadlines WHERE source = ?",
            (source,),
        ).fetchone()
        return row["n"]

    def urgent_thin_deadlines(self, today, within_days: int = 3) -> list[dict]:
        """Dated deadlines due within ``within_days`` that lack details:
        the date itself is ambiguous, or the item carries no link.
        These are the loop's ENRICHMENT_GOAL triggers."""
        from datetime import timedelta

        horizon = (today + timedelta(days=within_days)).isoformat()
        rows = self.conn.execute(
            "SELECT d.*, i.title AS item_title, i.link AS item_link"
            " FROM deadlines d JOIN items i ON i.item_id = d.item_id"
            " WHERE d.due_date IS NOT NULL AND d.due_date >= ?"
            " AND d.due_date <= ?"
            " AND (d.ambiguous = 1 OR i.link IS NULL OR i.link = '')"
            " ORDER BY d.due_date",
            (today.isoformat(), horizon),
        ).fetchall()
        return [dict(r) for r in rows]

    def filed_notes(self) -> list[dict]:
        """Items that have a note on disk (dead-citation scan input)."""
        rows = self.conn.execute(
            "SELECT item_id, source, title, link, archive_path, topics"
            " FROM items WHERE archive_path IS NOT NULL"
        ).fetchall()
        return [dict(r) for r in rows]

    def item_titles_for_source(self, source: str, limit: int = 5) -> list[str]:
        """Recent item titles of one source — a recovery goal's memory
        of what the source used to publish (similarity evidence)."""
        rows = self.conn.execute(
            "SELECT title FROM items WHERE source = ?"
            " ORDER BY first_seen LIMIT ?",
            (source, limit),
        ).fetchall()
        return [row["title"] for row in rows]
