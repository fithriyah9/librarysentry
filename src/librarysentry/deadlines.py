"""Deadline extraction: deterministic, stdlib-only, no LLM.

Scans item text for dates that sit in a deadline context and for deadline
phrases whose date cannot be pinned down. Two languages: English and
Indonesian (the library this agent guards is bilingual).

What counts as a deadline:

- A parseable date (ISO ``2026-12-05``, ``5 December 2026``,
  ``December 5, 2026``, ``05/12/2026``) in the same sentence as a deadline
  keyword (``deadline``, ``due``, ``closes``, ``submit by``, ``tenggat``,
  ``batas akhir``, ``paling lambat``, ``jatuh tempo``, ...).
- A deadline keyword with NO parseable date nearby (``the deadline is
  next Friday``) — recorded with ``due_date=None`` and ``ambiguous=True``.
  The planner treats these as escalation candidates: the agent knows a
  deadline exists but cannot date it from this text alone.
- Numeric dates whose day/month order cannot be told apart
  (``05/06/2026``) are parsed day-first (Indonesian convention) and
  flagged ``ambiguous=True``.

With ``deep=True`` (the planner's escalation pass) partial dates without a
year (``5 December``, ``December 5``) are also resolved — to the next
future occurrence — and flagged ambiguous, because the year was guessed.

A bare date with no deadline keyword in its sentence is NOT a deadline
(publication dates, historical references) and is ignored. Content is
data: extraction only reads text, it never acts on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

KEYWORDS = (
    "deadline",
    "due",
    "closes",
    "close",
    "closing",
    "submit by",
    "submitted by",
    "no later than",
    "tenggat",
    "batas akhir",
    "paling lambat",
    "jatuh tempo",
    "terakhir",
    "ditutup",
    "berakhir",
)

_MONTHS = {
    "january": 1, "januari": 1, "jan": 1,
    "february": 2, "februari": 2, "feb": 2,
    "march": 3, "maret": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5, "mei": 5,
    "june": 6, "juni": 6, "jun": 6,
    "july": 7, "juli": 7, "jul": 7,
    "august": 8, "agustus": 8, "aug": 8, "agu": 8, "ags": 8,
    "september": 9, "sep": 9,
    "october": 10, "oktober": 10, "oct": 10, "okt": 10,
    "november": 11, "nov": 11,
    "december": 12, "desember": 12, "dec": 12, "des": 12,
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))

_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_NUMERIC_RE = re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b")
_DMY_RE = re.compile(
    rf"\b(\d{{1,2}})\s+({_MONTH_ALT})\s+(\d{{4}})\b", re.IGNORECASE
)
_MDY_RE = re.compile(
    rf"\b({_MONTH_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b",
    re.IGNORECASE,
)
_DMY_NOYEAR_RE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTH_ALT})\b", re.IGNORECASE)
_MDY_NOYEAR_RE = re.compile(
    rf"\b({_MONTH_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.IGNORECASE
)
_BY_DATE_RE = re.compile(
    rf"\bby\s+(?:\d|{_MONTH_ALT}\b)", re.IGNORECASE
)


@dataclass
class Deadline:
    """One extracted deadline. ``due_date`` is an ISO date or None."""

    due_date: str | None
    raw_text: str  # the exact text that was matched
    context: str  # the sentence it was found in
    ambiguous: bool = False
    keyword: str | None = None

    def as_dict(self) -> dict:
        return {
            "due_date": self.due_date,
            "raw_text": self.raw_text,
            "context": self.context,
            "ambiguous": self.ambiguous,
            "keyword": self.keyword,
        }


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [part.strip() for part in parts if part.strip()]


def _keyword_in(sentence: str) -> str | None:
    low = sentence.lower()
    for keyword in KEYWORDS:
        if keyword in low:
            return keyword
    if _BY_DATE_RE.search(sentence):
        return "by"
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _dates_in(sentence: str, today: date, deep: bool) -> list[tuple[str, Deadline]]:
    """All date matches in one sentence: (kind, Deadline-without-context)."""
    found: list[tuple[int, str, Deadline]] = []  # (start, kind, deadline)
    spans: list[tuple[int, int]] = []

    def _taken(start: int, end: int) -> bool:
        return any(start < e and end > s for s, e in spans)

    for match in _ISO_RE.finditer(sentence):
        parsed = _safe_date(int(match[1]), int(match[2]), int(match[3]))
        if parsed:
            found.append((match.start(), "iso", Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _DMY_RE.finditer(sentence):
        if _taken(*match.span()):
            continue
        parsed = _safe_date(
            int(match[3]), _MONTHS[match[2].lower()], int(match[1]))
        if parsed:
            found.append((match.start(), "dmy", Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _MDY_RE.finditer(sentence):
        if _taken(*match.span()):
            continue
        parsed = _safe_date(
            int(match[3]), _MONTHS[match[1].lower()], int(match[2]))
        if parsed:
            found.append((match.start(), "mdy", Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _NUMERIC_RE.finditer(sentence):
        if _taken(*match.span()):
            continue
        first, second, year = int(match[1]), int(match[2]), int(match[3])
        ambiguous = False
        if first > 12:
            day, month = first, second
        elif second > 12:
            month, day = first, second
        else:  # order unknowable — day-first convention, flagged
            day, month = first, second
            ambiguous = True
        parsed = _safe_date(year, month, day)
        if parsed:
            found.append((match.start(), "numeric", Deadline(
                parsed.isoformat(), match[0], "", ambiguous=ambiguous)))
            spans.append(match.span())
    if deep:
        for regex, day_first in ((_DMY_NOYEAR_RE, True), (_MDY_NOYEAR_RE, False)):
            for match in regex.finditer(sentence):
                if _taken(*match.span()):
                    continue
                if day_first:
                    day, month = int(match[1]), _MONTHS[match[2].lower()]
                else:
                    month, day = _MONTHS[match[1].lower()], int(match[2])
                parsed = _safe_date(today.year, month, day)
                if parsed is None:
                    continue
                if parsed < today:  # no year given: next occurrence
                    parsed = _safe_date(today.year + 1, month, day)
                if parsed is None:
                    continue
                found.append((match.start(), "partial", Deadline(
                    parsed.isoformat(), match[0], "", ambiguous=True)))
                spans.append(match.span())
    found.sort(key=lambda entry: entry[0])
    return [(kind, deadline) for _, kind, deadline in found]


def extract(text: str, today: date | None = None, deep: bool = False) -> list[Deadline]:
    """Extract deadline records from one item's text.

    ``today`` anchors partial-date resolution (deep pass); defaults to the
    real current date. Returns records in text order, de-duplicated by
    (due_date, raw_text).
    """
    today = today or date.today()
    records: list[Deadline] = []
    seen: set[tuple[str | None, str]] = set()
    for sentence in _sentences(text):
        keyword = _keyword_in(sentence)
        dated = _dates_in(sentence, today, deep)
        for _kind, deadline in dated:
            if keyword is None:
                continue  # a date with no deadline context is not a deadline
            deadline.context = sentence
            deadline.keyword = keyword
            key = (deadline.due_date, deadline.raw_text.lower())
            if key not in seen:
                seen.add(key)
                records.append(deadline)
        if keyword is not None and not dated:
            # "The deadline is next Friday." — real, but undatable here.
            record = Deadline(
                due_date=None,
                raw_text=keyword,
                context=sentence,
                ambiguous=True,
                keyword=keyword,
            )
            key = (None, sentence.lower())
            if key not in seen:
                seen.add(key)
                records.append(record)
    return records
