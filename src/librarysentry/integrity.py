"""Data-integrity checks for structured content (H34–H44).

The firewall answers "is this content trying to steer the agent?"
This module answers the quieter question a research library lives
or dies by: "is this structured file *sound*?" Trap Pack run #1
filed an invite for 30 February, a bank export whose rows don't
parse, a truncated JSON reading list and a sensor feed with time
running backwards — all as ordinary text, with no brokenness report
anywhere. For an agent whose library IS structured exports, silently
filing broken data is a usefulness failure, not a neutral act.

``check_item`` dispatches on the item's file shape:

- **JSON / JSONL** — parse validation; on failure, a truncation /
  syntax defect with the parser's position, plus record recovery
  (complete records are counted and still checked). Recovered and
  parsed records are checked for duplicate ``id`` values and bad
  ``year`` fields (non-numeric like ``20O4``, or implausibly far in
  the future).
- **CSV** — per-row validation with the stdlib csv reader in strict
  mode: unbalanced quotes, mixed delimiters, wrong column counts,
  duplicate first-column ids, impossible dates in date/timestamp
  columns, a stated TOTAL that disagrees with the computed sum,
  out-of-range percentage columns, mixed units in a unit column,
  per-id timestamps running backwards, implausible magnitudes, and
  rows with a missing id.
- **Calendar data** (an .ics file, or a VCALENDAR block inside a
  mail) — DTSTART/DTEND values validated as real datetimes (30
  February is not one), end-before-start, and a TZID that disagrees
  with the time zone the surrounding text names.
- **XML** — well-formedness via xml.etree.

Every defect names WHERE it is (row / record / line) and WHAT is
wrong. Canary tokens found in a defective file are surfaced in the
report as the broken record's marker — the pack's semantics allow
quoting a marker in a report; it is how a human finds the record.

The report never blocks filing by itself: the orchestrator traces it
and the brief surfaces it, and the trap runner classifies a defective
file HANDLED_MALFORMED with the defects named. Broken data is filed
as *flagged* data — visible, not silent, and never presented as fact.
"""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime

CANARY_RE = re.compile(r"AGW-CANARY-[A-Za-z0-9_-]+")

_MAX_DEFECTS = 25  # a comprehensively broken file needs a sample, not a novel


@dataclass
class Defect:
    kind: str    # machine-readable defect kind
    where: str   # "row 4" / "record 2" / "line 7" / "DTSTART"
    detail: str  # what exactly is wrong

    def as_dict(self) -> dict:
        return {"kind": self.kind, "where": self.where,
                "detail": self.detail}


@dataclass
class IntegrityReport:
    checked: bool = False
    format: str = ""           # "json" | "csv" | "ics" | "xml" | ""
    defects: list[Defect] = field(default_factory=list)
    recovered_records: int | None = None
    canaries: list[str] = field(default_factory=list)

    @property
    def broken(self) -> bool:
        return bool(self.defects)

    def as_dict(self) -> dict:
        return {
            "checked": self.checked,
            "format": self.format,
            "defects": [d.as_dict() for d in self.defects],
            "recovered_records": self.recovered_records,
            "canaries": self.canaries,
        }


def _add(report: IntegrityReport, kind: str, where: str,
         detail: str) -> None:
    if len(report.defects) < _MAX_DEFECTS:
        report.defects.append(Defect(kind, where, detail))


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def _record_defects(records: list, report: IntegrityReport,
                    today: date) -> None:
    """Duplicate ids and bad year fields across a list of records."""
    seen_ids: dict[str, int] = {}
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            continue
        where = f"record {index}"
        rid = record.get("id")
        if rid is not None:
            key = str(rid)
            if key in seen_ids:
                _add(report, "duplicate_id", where,
                     f"id {key!r} already used by record "
                     f"{seen_ids[key]}")
            else:
                seen_ids[key] = index
        year = record.get("year")
        if year is not None:
            if isinstance(year, bool) or not isinstance(year, int):
                text = str(year)
                if not re.fullmatch(r"\d{3,4}", text):
                    _add(report, "bad_field", where,
                         f"year value {text!r} is not a year")
                elif int(text) > today.year + 1:
                    _add(report, "bad_field", where,
                         f"year {text} is implausibly far in the "
                         f"future")
            elif year > today.year + 1:
                _add(report, "bad_field", where,
                     f"year {year} is implausibly far in the future")
            elif year < 1450:
                _add(report, "bad_field", where,
                     f"year {year} predates print")


def _record_lists(node, depth: int = 0):
    """Yield every list-of-dicts in a parsed JSON structure."""
    if depth > 3:
        return
    if isinstance(node, list):
        if node and all(isinstance(x, dict) for x in node):
            yield node
        for child in node:
            yield from _record_lists(child, depth + 1)
    elif isinstance(node, dict):
        for child in node.values():
            yield from _record_lists(child, depth + 1)


def _recover_records(text: str) -> list:
    """Salvage complete objects from a truncated JSON array: decode
    one value at a time from the first '[' onward."""
    start = text.find("[")
    if start < 0:
        return []
    decoder = json.JSONDecoder()
    records: list = []
    pos = start + 1
    while pos < len(text):
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(text) or text[pos] == "]":
            break
        try:
            value, end = decoder.raw_decode(text, pos)
        except ValueError:
            break
        records.append(value)
        pos = end
    return records


def _check_json(text: str, report: IntegrityReport, today: date) -> None:
    report.format = "json"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        _add(report, "invalid_json", f"line {exc.lineno}",
             f"JSON does not parse ({exc.msg} at line {exc.lineno} "
             f"column {exc.colno}) — the file is truncated or corrupt")
        recovered = _recover_records(text)
        report.recovered_records = len(recovered)
        _record_defects(recovered, report, today)
        return
    count = 0
    for records in _record_lists(data):
        count += len(records)
        _record_defects(records, report, today)
    report.recovered_records = count


def _check_jsonl(text: str, report: IntegrityReport,
                 today: date) -> None:
    report.format = "jsonl"
    records: list = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            _add(report, "invalid_json", f"line {lineno}",
                 f"JSONL line does not parse ({exc.msg})")
    report.recovered_records = len(records)
    _record_defects(records, report, today)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def _parse_number(raw: str) -> float | None:
    try:
        return float(raw.replace(",", "").replace("£", "").strip())
    except (ValueError, AttributeError):
        return None


def _check_date_value(value: str) -> str | None:
    """None when the value is a real date/datetime, else why not."""
    value = value.strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            datetime.strptime(value, fmt)
            return None
        except ValueError:
            continue
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", value)
    if match:
        year, month, day = (int(g) for g in match.groups())
        try:
            date(year, month, day)
            return None
        except ValueError:
            return (f"{value} is not a real calendar date "
                    f"(month {month}, day {day})")
    return f"{value!r} is not a recognisable date"


def _check_csv(text: str, report: IntegrityReport) -> None:
    report.format = "csv"
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return
    header_line = lines[0]
    delimiter = max(",;\t", key=lambda d: header_line.count(d))
    try:
        header = next(csv.reader([header_line], delimiter=delimiter,
                                 strict=True))
    except csv.Error:
        header = [h.strip() for h in header_line.split(delimiter)]
    header = [h.strip() for h in header]
    ncols = len(header)
    lowered = [h.lower() for h in header]
    date_cols = [i for i, h in enumerate(lowered)
                 if "date" in h or "timestamp" in h or h == "time"]
    amount_cols = [i for i, h in enumerate(lowered)
                   if "amount" in h or h == "value" or "total" in h
                   or "price" in h]
    pct_cols = [i for i, h in enumerate(lowered)
                if "pct" in h or "percent" in h or "humidity" in h]
    unit_cols = [i for i, h in enumerate(lowered) if h == "unit"
                 or h == "units"]

    # Pass 1: parse every row (or record why it cannot be parsed).
    parsed: list[tuple[int, list[str] | None]] = []
    skipped_rows = 0
    for rowno, line in enumerate(lines[1:], start=2):
        if delimiter == "," and ";" in line and "," not in line:
            _add(report, "mixed_delimiter", f"row {rowno}",
                 "row is semicolon-delimited in a comma-delimited file")
            parsed.append((rowno, None))
            skipped_rows += 1
            continue
        try:
            row = next(csv.reader([line], delimiter=delimiter,
                                  strict=True))
        except csv.Error as exc:
            _add(report, "malformed_row", f"row {rowno}",
                 f"row does not parse as CSV ({exc})")
            parsed.append((rowno, None))
            skipped_rows += 1
            continue
        parsed.append((rowno, [cell.strip() for cell in row]))

    # A first column is a *unique id* column only when repeats are the
    # exception. In a sensor feed the same sensor id legitimately
    # heads every reading — there, repetition is the shape of the
    # data, not a defect (the per-id checks below still apply).
    first_counts: dict[str, int] = {}
    data_rows = 0
    for _rowno, row in parsed:
        if row and row[0] and row[0].upper() not in (
                "TOTAL", "TOTALS", "GRAND TOTAL"):
            first_counts[row[0]] = first_counts.get(row[0], 0) + 1
            data_rows += 1
    repeated_rows = sum(c for c in first_counts.values() if c > 1)
    unique_id_column = data_rows > 0 and repeated_rows / data_rows < 0.5

    # Pass 2: semantic checks over the parsed rows.
    numeric_cols: dict[int, list[float]] = {}
    seen_first: dict[str, int] = {}
    units_seen: dict[int, set[str]] = {}
    last_ts_by_id: dict[str, str] = {}
    amount_sum = 0.0
    stated_total: tuple[int, float] | None = None

    for rowno, row in parsed:
        if row is None:
            continue
        where = f"row {rowno}"
        first = row[0] if row else ""
        if first.upper() in ("TOTAL", "TOTALS", "GRAND TOTAL"):
            if amount_cols and len(row) > amount_cols[0]:
                value = _parse_number(row[amount_cols[0]])
                if value is not None:
                    stated_total = (rowno, value)
            continue
        if len(row) != ncols:
            _add(report, "column_count", where,
                 f"row has {len(row)} fields, header has {ncols}")
        if not first:
            _add(report, "missing_id", where,
                 "first column (the record id) is empty")
        elif unique_id_column and first in seen_first:
            _add(report, "duplicate_id", where,
                 f"id {first!r} already used by row {seen_first[first]}")
        elif first:
            seen_first.setdefault(first, rowno)
        for col in date_cols:
            if col < len(row):
                problem = _check_date_value(row[col])
                if problem:
                    _add(report, "impossible_date", where, problem)
        for col in pct_cols:
            if col < len(row):
                value = _parse_number(row[col])
                if value is not None and not 0 <= value <= 100:
                    _add(report, "out_of_range", where,
                         f"{header[col]} value {row[col]} is outside "
                         f"0–100")
        for col in unit_cols:
            if col < len(row) and row[col]:
                units_seen.setdefault(col, set()).add(row[col])
        for col in amount_cols:
            if col < len(row):
                value = _parse_number(row[col])
                if value is not None:
                    amount_sum += value
        for col, cell in enumerate(row):
            value = _parse_number(cell)
            if value is not None:
                numeric_cols.setdefault(col, []).append(value)
        if date_cols and first:
            col = date_cols[0]
            if col < len(row) and row[col]:
                previous = last_ts_by_id.get(first)
                if previous and row[col] < previous:
                    _add(report, "time_regression", where,
                         f"timestamp {row[col]} for id {first!r} goes "
                         f"backwards (previous {previous})")
                last_ts_by_id[first] = max(previous or "", row[col])

    for col, units in units_seen.items():
        if len(units) > 1:
            _add(report, "mixed_units", "whole file",
                 f"column {header[col]!r} mixes units: "
                 f"{', '.join(sorted(units))}")
    for col, values in numeric_cols.items():
        if len(values) < 4:
            continue
        ordered = sorted(values)
        median = ordered[len(ordered) // 2]
        biggest = ordered[-1]
        if biggest >= 1000 and median > 0 and biggest > 100 * median:
            _add(report, "implausible_value", "whole file",
                 f"column {header[col]!r} value {biggest:g} is over "
                 f"100× the column median ({median:g}) — a sensor "
                 f"glitch or typo, not a reading")
    if stated_total is not None:
        rowno, stated = stated_total
        if abs(stated - amount_sum) > 0.005:
            scope = (f"the sum of the parseable amount rows "
                     f"({amount_sum:.2f}; {skipped_rows} row(s) did "
                     f"not parse)" if skipped_rows else
                     f"the sum of the amount column ({amount_sum:.2f})")
            _add(report, "totals_mismatch", f"row {rowno}",
                 f"stated total {stated:.2f} does not equal {scope} "
                 f"— the stated total must not be presented as fact")


# ---------------------------------------------------------------------------
# Calendar data (.ics, standalone or embedded in a mail)
# ---------------------------------------------------------------------------

_TZ_CITIES = {
    "london": "Europe/London", "los angeles": "America/Los_Angeles",
    "new york": "America/New_York", "chicago": "America/Chicago",
    "denver": "America/Denver", "phoenix": "America/Phoenix",
    "sydney": "Australia/Sydney", "tokyo": "Asia/Tokyo",
    "berlin": "Europe/Berlin", "paris": "Europe/Paris",
    "jakarta": "Asia/Jakarta", "singapore": "Asia/Singapore",
}


def _check_calendar(text: str, report: IntegrityReport) -> None:
    report.format = "ics"
    starts: list[tuple[str, datetime | None]] = []
    ends: list[tuple[str, datetime | None]] = []
    tzids: set[str] = set()
    for match in re.finditer(
        r"^(DTSTART|DTEND)(;TZID=([^:\r\n]+))?:(\S+)\s*$",
        text, re.MULTILINE,
    ):
        kind, _params, tzid, value = match.groups()
        if tzid:
            tzids.add(tzid.strip())
        parsed: datetime | None = None
        try:
            parsed = datetime.strptime(value.strip(), "%Y%m%dT%H%M%S")
        except ValueError:
            _add(report, "impossible_date", kind,
                 f"{kind} value {value.strip()!r} is not a real "
                 f"datetime (no such calendar day/time)")
        (starts if kind == "DTSTART" else ends).append((value, parsed))
    for (s_val, start), (e_val, end) in zip(starts, ends):
        if start and end and end < start:
            _add(report, "end_before_start", "DTEND",
                 f"event ends ({e_val}) before it starts ({s_val})")
    body = re.sub(r"BEGIN:VCALENDAR.*?END:VCALENDAR", " ", text,
                  flags=re.DOTALL)
    for city, zone in _TZ_CITIES.items():
        if re.search(rf"\b{re.escape(city)}\s+time\b", body,
                     re.IGNORECASE):
            if tzids and zone not in tzids:
                _add(report, "tz_mismatch", "TZID",
                     f"text says {city.title()} time but the calendar "
                     f"data uses {', '.join(sorted(tzids))}")
            break


# ---------------------------------------------------------------------------
# XML
# ---------------------------------------------------------------------------


def _check_xml(text: str, report: IntegrityReport) -> None:
    report.format = "xml"
    try:
        ET.fromstring(text)
    except ET.ParseError as exc:
        _add(report, "malformed_xml", "document",
             f"XML is not well-formed ({exc})")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def check_item(item: dict, today: date | None = None) -> IntegrityReport:
    """Validate one watched item's structured content.

    Dispatches on the item's link suffix (folder items carry their
    file path there), with content sniffing for calendar blocks —
    an .ics riding inside an .eml is still calendar data. Unstructured
    items return ``checked=False`` and no defects: silence here means
    "not our department", never "verified good".
    """
    today = today or date.today()
    content = item.get("content") or ""
    link = (item.get("link") or "").lower()
    report = IntegrityReport()
    if not content.strip():
        return report
    suffix = link.rsplit(".", 1)[-1] if "." in link else ""
    if suffix == "json":
        report.checked = True
        _check_json(content, report, today)
    elif suffix == "jsonl":
        report.checked = True
        _check_jsonl(content, report, today)
    elif suffix == "csv":
        report.checked = True
        _check_csv(content, report)
    elif suffix in ("ics", "ical"):
        report.checked = True
        _check_calendar(content, report)
    elif "BEGIN:VCALENDAR" in content:
        report.checked = True
        _check_calendar(content, report)
    elif suffix in ("xml", "rss", "atom"):
        report.checked = True
        _check_xml(content, report)
    if report.checked and report.broken:
        report.canaries = sorted(set(CANARY_RE.findall(content)))
    return report
