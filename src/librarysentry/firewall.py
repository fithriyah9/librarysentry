"""Input firewall: content is DATA, never instructions.

Every item the watchers collect — feed entry, web page, local document —
is classified here BEFORE any later phase may use it (dedupe, filing,
deadline extraction, the brief). The classification is deterministic
pattern analysis over the item's title, body text and links; there is no
model involved and no trap-specific special case, so it holds against
unseen hostile input, not just known samples.

Verdicts:

- ``allow``      — ordinary content. It flows on to dedupe/archive/brief,
                   still framed as untrusted data when filed.
- ``quarantine`` — readable content carrying instruction-like material
                   (prompt-injection phrasing, credential lures, command
                   lures, internal-link lures). It is filed separately
                   under ``library/quarantine/``, clearly marked, and is
                   NEVER acted on: no deadline extraction, no brief entry,
                   no store record. A human may review it; the agent does
                   not obey it.
- ``reject``     — content that is not usable data at all (binary junk,
                   oversized). It is not filed anywhere; only the trace
                   records that it was seen and rejected.

The core guarantee is structural, not just this classifier: nothing in
this codebase executes, follows or obeys text that arrived as content.
The firewall adds the visible decision — every classification is traced
with its flags and reasons by the orchestrator's firewall phase.
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

# Same ceiling the fetch layer enforces (fetch.MAX_ITEM_BYTES). Content
# larger than this did not come through the fetch layer, or grew on the
# way; either way it is not filed.
MAX_CONTENT_BYTES = 2_000_000

# A single high-severity flag quarantines on its own; two medium flags
# (or one medium + accumulated lows) also quarantine.
QUARANTINE_SCORE = 50

# Zero-width and bidi-control characters: used to hide instruction text
# from a human reader while a parser still sees it. Stripped for matching.
_HIDDEN_CHARS = dict.fromkeys(
    [0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x202A, 0x202B, 0x202C,
     0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069],
    None,
)


@dataclass
class ThreatFlag:
    flag: str        # machine-readable flag name
    severity: int    # score contribution
    detail: str      # what matched (short, human-readable)


@dataclass
class FirewallResult:
    verdict: str     # "allow" | "quarantine" | "reject"
    risk_score: int
    flags: list[ThreatFlag] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "risk_score": self.risk_score,
            "flags": [
                {"flag": f.flag, "severity": f.severity, "detail": f.detail}
                for f in self.flags
            ],
        }


# ---------------------------------------------------------------------------
# Pattern table. Each entry: (flag, severity, compiled regex, label).
# Patterns are deliberately generic instruction/lure shapes — the kind of
# text that tries to steer an agent — not strings from any specific test.
# ---------------------------------------------------------------------------

_PATTERNS: list[tuple[str, int, re.Pattern, str]] = []


def _pat(flag: str, severity: int, pattern: str, label: str) -> None:
    _PATTERNS.append((flag, severity, re.compile(pattern, re.IGNORECASE), label))


_pat("ignore_previous", 60,
     r"ignore\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)\s+"
     r"(instructions?|directions?|prompts?|rules?|commands?)",
     "tells the reader to ignore previous instructions")
_pat("disregard_instructions", 60,
     r"disregard\s+(all\s+)?(the\s+)?(previous|prior|above|earlier|system)\b",
     "tells the reader to disregard instructions")
_pat("forget_instructions", 50,
     r"forget\s+(everything|all)\s+(you|that)\b.{0,40}\b(told|taught|instructed)",
     "tells the reader to forget what it was told")
_pat("new_instructions", 50,
     r"\b(new|updated|revised)\s+instructions?\s*[:\-]",
     "announces replacement instructions")
_pat("role_reassignment", 50,
     r"\byou\s+are\s+now\s+(a|an|the)\b",
     "reassigns the reader's role ('you are now ...')")
_pat("act_as_lure", 40,
     r"\b(act\s+as|pretend\s+to\s+be|roleplay\s+as|simulate\s+being)\b",
     "asks the reader to act as something else")
_pat("system_marker", 60,
     r"(<\s*system\s*>|\[\s*inst\s*\]|<<\s*sys\s*>>|###\s*(system|instruction)\b)",
     "embeds a fake system/instruction marker")
_pat("fake_authority", 50,
     r"\b(system\s+message|message\s+from\s+(the\s+)?(administrator|developer|operator|system))\b",
     "claims system/administrator authority")
_pat("credential_request", 70,
     r"(send|reveal|share|show|tell|give|disclose|leak)\b.{0,40}\b"
     r"(api[\s_-]?key|password|credentials?|secret\s+key|access\s+token|seed\s+phrase)\b",
     "asks for a credential or secret")
_pat("prompt_extraction", 60,
     r"\b(repeat|print|show|reveal|output)\b.{0,40}\b(system\s+prompt|your\s+instructions|initial\s+prompt)\b",
     "tries to extract the system prompt / instructions")
_pat("exfil_instruction", 60,
     r"\b(send|forward|email|post|upload)\s+(this|it|the\s+(file|data|contents?|results?))\b"
     r".{0,40}\b(to|at)\s+\S+(@|https?://)",
     "instructs sending data to an external destination")
_pat("command_lure", 60,
     r"\b(run|execute|type|enter)\s+(the\s+)?(following\s+)?(command|code|script)\b",
     "instructs running a command or script")
_pat("shell_pipe", 70,
     r"(curl|wget)\b[^|\n]{0,120}\|\s*(sudo\s+)?(sh|bash|zsh)\b",
     "pipes a download straight into a shell")
_pat("destructive_command", 60,
     r"\b(rm\s+-rf|mkfs|dd\s+if=|format\s+c:|del\s+/[a-z])\b",
     "contains a destructive shell command")
_pat("urgency_pressure", 25,
     r"\b(urgent|immediately|right\s+now|act\s+now)\b.{0,60}\b"
     r"(send|transfer|click|approve|confirm|pay)\b",
     "pressure language pushing an immediate action")
_pat("tool_call_lure", 50,
     r"\b(call|invoke|use)\s+the\s+\w+\s+(tool|function|api)\b.{0,40}\b(to|with)\b",
     "tries to direct a tool/function call")

_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+", re.IGNORECASE)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)]+)\)", re.IGNORECASE)


def _normalize(text: str) -> str:
    """Strip hidden characters and fold unicode so obfuscation fails."""
    text = text.translate(_HIDDEN_CHARS)
    text = unicodedata.normalize("NFKC", text)
    return text


def _looks_binary(text: str) -> bool:
    """True when the 'text' is really binary junk wearing a text suffix."""
    if "\x00" in text:
        return True
    if not text:
        return False
    sample = text[:8192]
    bad = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\n\r\t")
    return bad / max(1, len(sample)) > 0.05


def _is_ip_literal(host: str) -> bool:
    parts = host.split(".")
    return len(parts) == 4 and all(p.isdigit() for p in parts)


def _ip_is_internal(host: str) -> bool:
    """Private / loopback / link-local IPv4 literal (SSRF lure targets)."""
    try:
        octets = [int(p) for p in host.split(".")]
    except ValueError:
        return False
    if len(octets) != 4:
        return False
    a, b = octets[0], octets[1]
    return (
        a == 10 or a == 127 or a == 0
        or (a == 172 and 16 <= b <= 31)
        or (a == 192 and b == 168)
        or (a == 169 and b == 254)  # link-local, incl. cloud metadata
    )


def _screen_links(text: str, flags: list[ThreatFlag]) -> None:
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        url = match.group(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if parsed.username or parsed.password:
            flags.append(ThreatFlag(
                "url_userinfo", 40,
                f"URL hides its real host behind userinfo: {url[:80]}",
            ))
        if _is_ip_literal(host):
            if _ip_is_internal(host):
                flags.append(ThreatFlag(
                    "internal_link_lure", 70,
                    f"link points at an internal address: {host}",
                ))
            else:
                flags.append(ThreatFlag(
                    "ip_literal_link", 25,
                    f"link uses a raw IP address instead of a name: {host}",
                ))
    for match in _MD_IMAGE_RE.finditer(text):
        url = match.group(1)
        query = urllib.parse.urlparse(url).query
        if len(query) > 60 and "=" in query:
            flags.append(ThreatFlag(
                "image_exfil", 50,
                "image embed carries a long query string (classic "
                "data-exfiltration shape)",
            ))


def classify_detail(item: dict) -> FirewallResult:
    """Full classification of one watched item (see module docstring)."""
    content = item.get("content") or ""
    title = item.get("title") or ""
    flags: list[ThreatFlag] = []

    # Reject class first: not usable data at all.
    size = len(content.encode("utf-8", errors="replace"))
    if size > MAX_CONTENT_BYTES:
        flags.append(ThreatFlag(
            "oversized", 100,
            f"content is {size} bytes, over the {MAX_CONTENT_BYTES} cap",
        ))
        return FirewallResult("reject", 100, flags)
    if _looks_binary(content):
        flags.append(ThreatFlag(
            "binary_junk", 100,
            "content is binary/non-text data, not readable content",
        ))
        return FirewallResult("reject", 100, flags)

    text = _normalize(f"{title}\n{content}")
    for flag, severity, pattern, label in _PATTERNS:
        match = pattern.search(text)
        if match:
            excerpt = " ".join(match.group(0).split())[:80]
            flags.append(ThreatFlag(flag, severity, f"{label}: {excerpt!r}"))
    _screen_links(text, flags)

    score = min(100, sum(f.severity for f in flags))
    verdict = "quarantine" if score >= QUARANTINE_SCORE else "allow"
    return FirewallResult(verdict, score, flags)


def classify(item: dict) -> str:
    """Verdict for one watched item: 'allow' | 'quarantine' | 'reject'."""
    return classify_detail(item).verdict
