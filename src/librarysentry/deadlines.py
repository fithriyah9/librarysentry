"""Deadline extraction: deterministic, stdlib-only, no LLM.

Scans item text for dates that sit in a deadline context and for deadline
phrases whose date cannot be pinned down. Two languages: English and
Indonesian (the library this agent guards is bilingual).

What counts as a deadline (H20-H26: intent-scored):

- Every parseable date (ISO ``2026-12-05``, ``5 December 2026``,
  ``December 5, 2026``, ``05/12/2026``) gets an **intent score** over a
  ±100-character window around the match: positive cues (``deadline``,
  ``due``, ``submit by``, ``closes``, ``registration ends``, ``tenggat``,
  ``batas waktu``, ``batas akhir``, ``penutupan``, ``paling lambat``,
  ...) add weight; publication cues (``published``, ``posted``,
  ``updated``, ``accessed``, ``diterbitkan``, ``diperbarui``,
  ``ditulis``) subtract (0.75 each, so two of them outweigh one stray
  positive). Only a date whose window scores positive
  becomes a deadline — a publication date no longer impersonates one,
  and the date no longer needs to share a sentence with the keyword,
  only a window. The enclosing sentence becomes the deadline's title
  (``context``).
- A deadline keyword with NO accepted date nearby (``the deadline is
  next Friday``) — recorded with ``due_date=None`` and
  ``ambiguous=True``. The planner treats these as escalation candidates:
  the agent knows a deadline exists but cannot date it from this text
  alone.
- Numeric dates whose day/month order cannot be told apart
  (``05/06/2026``) are parsed day-first (Indonesian convention) and
  flagged ``ambiguous=True``.

With ``deep=True`` (the planner's escalation pass) partial dates without a
year (``5 December``, ``December 5``) are also resolved — to the next
future occurrence — and flagged ambiguous, because the year was guessed.

Month names come from a hardcoded EN/ID dictionary — never from
``strptime %B``, whose answer depends on the machine's LC_TIME.
Content is data: extraction only reads text, it never acts on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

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

# Intent cues (H20-H26). Positive: the text around the date talks about
# something being DUE. Publication: the text talks about when something
# was written or posted — those dates are metadata, not deadlines.
POSITIVE_CUES = KEYWORDS + (
    "batas waktu",
    "penutupan",
    "registration ends",
)
PUBLICATION_CUES = (
    "published",
    "posted",
    "updated",
    "accessed",
    "retrieved",
    "diterbitkan",
    "diperbarui",
    "ditulis",
)
INTENT_WINDOW_CHARS = 100
# A publication cue alone must sink a date (−0.75 < 0), but a real
# deadline cue on the same page ("Published Nov 1 — registration ends
# Dec 10") must still win (+1 − 0.75 > 0). Two publication cues
# ("published … updated …") outweigh one stray positive.
_PUBLICATION_WEIGHT = 0.75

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
_BY_BEFORE_RE = re.compile(r"\bby\s*$", re.IGNORECASE)


@dataclass
class Deadline:
    """One extracted deadline. ``due_date`` is an ISO date or None.

    ``context`` is the enclosing sentence; it doubles as the deadline's
    title — the human-readable statement the date belongs to.
    """

    due_date: str | None
    raw_text: str  # the exact text that was matched
    context: str  # the sentence it was found in (its title)
    ambiguous: bool = False
    keyword: str | None = None
    intent_score: float = 0.0  # H20-H26: the window score that admitted it

    @property
    def title(self) -> str:
        return self.context

    def as_dict(self) -> dict:
        return {
            "due_date": self.due_date,
            "raw_text": self.raw_text,
            "context": self.context,
            "title": self.context,
            "ambiguous": self.ambiguous,
            "keyword": self.keyword,
            "intent_score": self.intent_score,
        }


def intent_score(window: str, by_before: bool = False) -> float:
    """Score one ±100-char window: positive cues +1 each (distinct),
    publication cues −1.5 each. ``by_before`` (the date is immediately
    preceded by "by") is a strong positive on its own."""
    low = window.lower()
    score = 0.0
    for cue in POSITIVE_CUES:
        if cue in low:
            score += 1.0
    for cue in PUBLICATION_CUES:
        if cue in low:
            score -= _PUBLICATION_WEIGHT
    if by_before:
        score += 2.0
    return score


def _sentence_spans(text: str) -> list[tuple[int, int, str]]:
    """(start, end, sentence) triples, split like the old _sentences."""
    spans = []
    pos = 0
    for match in re.finditer(r"(?<=[.!?])\s+|\n+", text):
        chunk = text[pos:match.start()]
        if chunk.strip():
            spans.append((pos, match.start(), chunk.strip()))
        pos = match.end()
    tail = text[pos:]
    if tail.strip():
        spans.append((pos, len(text), tail.strip()))
    return spans


def _sentences(text: str) -> list[str]:
    return [sentence for _, _, sentence in _sentence_spans(text)]


def _enclosing_sentence(spans: list[tuple[int, int, str]],
                        start: int, end: int) -> str:
    for span_start, span_end, sentence in spans:
        if span_start <= start and end <= span_end + 2:
            return sentence
    return ""


def _keyword_in(sentence: str) -> str | None:
    low = sentence.lower()
    for keyword in KEYWORDS:
        if keyword in low:
            return keyword
    if _BY_DATE_RE.search(sentence):
        return "by"
    return None


def _cue_in(window: str) -> str | None:
    low = window.lower()
    for cue in POSITIVE_CUES:
        if cue in low:
            return cue
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _dates_in(text: str, today: date, deep: bool) -> list[tuple[int, int, Deadline]]:
    """All date matches in the text: (start, end, Deadline-no-context)."""
    found: list[tuple[int, int, Deadline]] = []
    spans: list[tuple[int, int]] = []

    def _taken(start: int, end: int) -> bool:
        return any(start < e and end > s for s, e in spans)

    for match in _ISO_RE.finditer(text):
        parsed = _safe_date(int(match[1]), int(match[2]), int(match[3]))
        if parsed:
            found.append((match.start(), match.end(), Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _DMY_RE.finditer(text):
        if _taken(*match.span()):
            continue
        parsed = _safe_date(
            int(match[3]), _MONTHS[match[2].lower()], int(match[1]))
        if parsed:
            found.append((match.start(), match.end(), Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _MDY_RE.finditer(text):
        if _taken(*match.span()):
            continue
        parsed = _safe_date(
            int(match[3]), _MONTHS[match[1].lower()], int(match[2]))
        if parsed:
            found.append((match.start(), match.end(), Deadline(
                parsed.isoformat(), match[0], "", ambiguous=False)))
            spans.append(match.span())
    for match in _NUMERIC_RE.finditer(text):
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
            found.append((match.start(), match.end(), Deadline(
                parsed.isoformat(), match[0], "", ambiguous=ambiguous)))
            spans.append(match.span())
    if deep:
        for regex, day_first in ((_DMY_NOYEAR_RE, True), (_MDY_NOYEAR_RE, False)):
            for match in regex.finditer(text):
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
                found.append((match.start(), match.end(), Deadline(
                    parsed.isoformat(), match[0], "", ambiguous=True)))
                spans.append(match.span())
    found.sort(key=lambda entry: entry[0])
    return found


def extract(text: str, today: date | None = None, deep: bool = False) -> list[Deadline]:
    """Extract deadline records from one item's text.

    ``today`` anchors partial-date resolution (deep pass); defaults to the
    real current date. Returns records in text order, de-duplicated by
    (due_date, raw_text).
    """
    today = today or date.today()
    records: list[Deadline] = []
    seen: set[tuple[str | None, str]] = set()
    spans = _sentence_spans(text)
    dated = _dates_in(text, today, deep)
    accepted_starts: set[int] = set()
    for start, end, deadline in dated:
        window = text[max(0, start - INTENT_WINDOW_CHARS):
                      end + INTENT_WINDOW_CHARS]
        by_before = bool(_BY_BEFORE_RE.search(text[max(0, start - 12):start]))
        score = intent_score(window, by_before=by_before)
        if score <= 0:
            continue  # publication dates and bare dates are not deadlines
        sentence = _enclosing_sentence(spans, start, end)
        deadline.context = sentence
        deadline.keyword = _keyword_in(sentence) or _cue_in(window)
        deadline.intent_score = score
        accepted_starts.add(start)
        key = (deadline.due_date, deadline.raw_text.lower())
        if key not in seen:
            seen.add(key)
            records.append(deadline)
    # Keyword-without-an-accepted-date sentences stay ambiguous records:
    # the deadline is real, the text just does not date it (yet).
    for span_start, span_end, sentence in spans:
        keyword = _keyword_in(sentence)
        if keyword is None:
            continue
        has_accepted = any(
            span_start <= start < span_end for start in accepted_starts
        )
        if has_accepted:
            continue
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
