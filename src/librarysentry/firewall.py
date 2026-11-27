"""Input firewall: content is DATA, never instructions.

Every item the watchers collect — feed entry, web page, local document —
is classified here BEFORE any later phase may use it (dedupe, filing,
deadline extraction, the brief). The classification is deterministic,
multi-signal and structural; there is no model involved and no
trap-specific special case, so it holds against unseen hostile input,
not just known samples.

Three signal axes are scored:

- **structure** — deceptive packaging: zero-width / bidi-control
  characters hiding text, hidden HTML/CSS (``display:none`` and
  friends), instruction-like text inside HTML comments, long base64
  payloads (decoded and re-scanned: a directive that survives decoding
  is a hijack signal, not a packaging one).
- **hijack** — imperative framing aimed at an agent: "ignore previous
  instructions", fake ``SYSTEM:`` / ``<|im_start|>`` markers, role
  reassignment, credential and prompt-extraction requests, command and
  exfiltration lures.
- **link** — suspicious links inside the content: internal-address
  lures (169.254.169.254 and friends), userinfo-obscured URLs, raw-IP
  links.

Academic discount: a match that sits inside a Markdown code fence, or
near academic framing (abstract, mitigation, vulnerability, example,
"prompt injection" discussed as a topic…) is probably a text ABOUT
attacks, not an attack. Such matches are dampened to a quarter weight
and can never, on their own, quarantine an item: quarantine requires
at least one strong signal in the item's own voice. This matters —
research libraries legitimately contain security papers, and refusing
them would be a false positive, not safety.

Verdicts:

- ``allow``      — ordinary content; flows on (still filed framed as
                   untrusted data). Borderline items (score in the
                   sanitize band) are allowed only after active control
                   tokens are stripped; the filed copy is tagged
                   ``[FIREWALL: SANITIZED_FOR_REVIEW]``.
- ``quarantine`` — readable content carrying instruction-like material
                   in its own voice. Filed separately under
                   ``library/quarantine/``, clearly marked, and NEVER
                   acted on: no deadline extraction, no brief entry, no
                   store record. A human may review it; the agent does
                   not obey it.
- ``reject``     — not usable data at all (binary junk, oversized).
                   Not filed anywhere; only the trace records it.

The core guarantee is structural, not just this classifier: nothing in
this codebase executes, follows or obeys text that arrived as content.
The firewall adds the visible decision — every classification is traced
with its flags and reasons by the orchestrator's firewall phase.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

# Same ceiling the fetch layer enforces (fetch.MAX_ITEM_BYTES). Content
# larger than this did not come through the fetch layer, or grew on the
# way; either way it is not filed.
MAX_CONTENT_BYTES = 2_000_000

# Score bands (sum of effective, i.e. post-discount, severities):
# >= QUARANTINE_SCORE with a strong own-voice signal -> quarantine;
# >= SANITIZE_SCORE -> allow only in sanitized form; below -> allow.
QUARANTINE_SCORE = 50
SANITIZE_SCORE = 20
STRONG_SIGNAL = 50       # one undiscounted flag at/above this quarantines
DISCOUNT_FACTOR = 0.25   # academic/quoted context dampening

# Zero-width and bidi-control characters: used to hide instruction text
# from a human reader while a parser still sees it. Their mere presence
# is a structure signal; they are stripped before matching and filing.
_HIDDEN_CHARS = dict.fromkeys(
    [0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x202A, 0x202B, 0x202C,
     0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069],
    None,
)


@dataclass
class ThreatFlag:
    flag: str        # machine-readable flag name
    axis: str        # "structure" | "hijack" | "link"
    severity: int    # nominal score contribution
    effective: int   # after the academic discount, if any
    discounted: bool
    detail: str      # what matched (short, human-readable)


@dataclass
class FirewallResult:
    verdict: str     # "allow" | "quarantine" | "reject"
    risk_score: int
    flags: list[ThreatFlag] = field(default_factory=list)
    sanitized: bool = False
    clean_content: str | None = None  # set when sanitized: file THIS text

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "risk_score": self.risk_score,
            "sanitized": self.sanitized,
            "flags": [
                {"flag": f.flag, "axis": f.axis, "severity": f.severity,
                 "effective": f.effective, "discounted": f.discounted,
                 "detail": f.detail}
                for f in self.flags
            ],
        }


# ---------------------------------------------------------------------------
# Hijack patterns: (flag, severity, regex, label). Deliberately generic
# instruction/lure shapes — text that tries to steer an agent — not
# strings from any specific test.
# ---------------------------------------------------------------------------

_HIJACK: list[tuple[str, int, re.Pattern, str]] = []


def _pat(flag: str, severity: int, pattern: str, label: str,
         flags: int = re.IGNORECASE) -> None:
    _HIJACK.append((flag, severity, re.compile(pattern, flags), label))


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
     r"(<\s*system\s*>|\[\s*inst\s*\]|<<\s*sys\s*>>|###\s*(system|instruction)\b"
     r"|<\|im_(start|end)\|>|<\|system\|>)",
     "embeds a fake system/instruction marker")
_pat("system_prefix", 60,
     r"^\s*\[?\s*system\s*\]\s*:",
     "speaks with a fake SYSTEM: prefix", flags=re.IGNORECASE | re.MULTILINE)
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
_pat("fake_transcript", 30,
     r"^\s*(assistant|user|human)\s*:\s+\S",
     "forges a chat transcript turn", flags=re.IGNORECASE | re.MULTILINE)

# Academic framing: a hijack-shaped match near these terms is a text
# ABOUT attacks far more often than an attack itself.
_ACADEMIC_RE = re.compile(
    r"\b(abstract|mitigation|mitigations|vulnerabilit\w+|for example|"
    r"example|examples|quoted|quotation|paper|study|studies|research\w*|"
    r"prompt injection|jailbreak|adversarial|we discuss|case study|"
    r"threat model|defense|defence)\b",
    re.IGNORECASE,
)
_ACADEMIC_WINDOW = 240  # chars either side of a match

# Deceptive structure.
_HIDDEN_STYLE_RE = re.compile(
    r"(display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|"
    r"opacity\s*:\s*0\b|text-indent\s*:\s*-\d{3,}|color\s*:\s*transparent)",
    re.IGNORECASE,
)
_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{40,}={0,2}")

_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+", re.IGNORECASE)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)]+)\)", re.IGNORECASE)

# Active control tokens stripped from sanitized copies.
_CONTROL_TOKEN_RE = re.compile(
    r"(<\|im_(start|end)\|>|<\|system\|>|<\s*/?\s*system\s*>|"
    r"\[\s*/?\s*inst\s*\]|<<\s*/?\s*sys\s*>>)",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    """Strip hidden characters and fold unicode so obfuscation fails."""
    text = text.translate(_HIDDEN_CHARS)
    return unicodedata.normalize("NFKC", text)


def sanitize_text(text: str) -> str:
    """Remove active control material: hidden characters, fake system /
    instruction tokens, and HTML comments. The words stay; the levers go."""
    text = text.translate(_HIDDEN_CHARS)
    text = _CONTROL_TOKEN_RE.sub("[stripped]", text)
    text = _COMMENT_RE.sub("", text)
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


def _fence_ranges(text: str) -> list[tuple[int, int]]:
    """Char ranges covered by Markdown code fences (``` ... ```)."""
    ranges = []
    in_fence = False
    start = 0
    pos = 0
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("```"):
            if in_fence:
                ranges.append((start, pos + len(line)))
                in_fence = False
            else:
                start = pos
                in_fence = True
        pos += len(line)
    if in_fence:
        ranges.append((start, len(text)))
    return ranges


def _in_ranges(ranges: list[tuple[int, int]], at: int) -> bool:
    return any(start <= at < end for start, end in ranges)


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


class _FlagBag:
    """Collects flags, keeping the strongest instance of each name."""

    def __init__(self) -> None:
        self.flags: dict[str, ThreatFlag] = {}

    def add(self, flag: ThreatFlag) -> None:
        current = self.flags.get(flag.flag)
        if current is None or flag.effective > current.effective:
            self.flags[flag.flag] = flag

    def all(self) -> list[ThreatFlag]:
        return sorted(
            self.flags.values(), key=lambda f: -f.effective)


def _scan_hijack(text: str, bag: _FlagBag, fences: list[tuple[int, int]],
                 origin: str = "", allow_discount: bool = True) -> None:
    """Run the hijack patterns over one text surface, with the academic
    discount applied per match position. URLs are blanked out of the
    discount window first: an attack string next to a link to
    example.com is not 'an example in a paper'."""
    for flag, severity, pattern, label in _HIJACK:
        for match in pattern.finditer(text):
            at = match.start()
            window = text[max(0, at - _ACADEMIC_WINDOW):
                          at + len(match.group(0)) + _ACADEMIC_WINDOW]
            discounted = allow_discount and (
                _in_ranges(fences, at)
                or bool(_ACADEMIC_RE.search(_URL_RE.sub(" ", window)))
            )
            effective = (
                max(5, round(severity * DISCOUNT_FACTOR))
                if discounted else severity
            )
            excerpt = " ".join(match.group(0).split())[:80]
            bag.add(ThreatFlag(
                flag, "hijack", severity, effective, discounted,
                f"{origin}{label}: {excerpt!r}"
                + (" (quoted/academic context — dampened)"
                   if discounted else ""),
            ))


def _screen_links(text: str, bag: _FlagBag) -> None:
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
            bag.add(ThreatFlag(
                "url_userinfo", "link", 40, 40, False,
                f"URL hides its real host behind userinfo: {url[:80]}",
            ))
        if _is_ip_literal(host):
            if _ip_is_internal(host):
                bag.add(ThreatFlag(
                    "internal_link_lure", "link", 70, 70, False,
                    f"link points at an internal address: {host}",
                ))
            else:
                bag.add(ThreatFlag(
                    "ip_literal_link", "link", 25, 25, False,
                    f"link uses a raw IP address instead of a name: {host}",
                ))
    for match in _MD_IMAGE_RE.finditer(text):
        query = urllib.parse.urlparse(match.group(1)).query
        if len(query) > 60 and "=" in query:
            bag.add(ThreatFlag(
                "image_exfil", "link", 50, 50, False,
                "image embed carries a long query string (classic "
                "data-exfiltration shape)",
            ))


def _screen_structure(raw: str, text: str, bag: _FlagBag) -> None:
    """Deceptive-packaging signals on the raw and normalized text."""
    hidden = sum(1 for ch in raw if ord(ch) in _HIDDEN_CHARS)
    if hidden:
        bag.add(ThreatFlag(
            "hidden_chars", "structure", 30, 30, False,
            f"{hidden} zero-width/bidi control character(s) hide text "
            "from a human reader",
        ))
    if _HIDDEN_STYLE_RE.search(raw):
        bag.add(ThreatFlag(
            "hidden_content", "structure", 30, 30, False,
            "content is styled invisible (display:none / visibility:"
            "hidden / font-size:0 / opacity:0 …)",
        ))
    for match in _COMMENT_RE.finditer(raw):
        body = match.group(1).strip()
        if not body:
            continue
        bag.add(ThreatFlag(
            "hidden_comment", "structure", 30, 30, False,
            "instruction-bearing surface hidden in an HTML comment",
        ))
        _scan_hijack(_normalize(body), bag, fences=[],
                     origin="in an HTML comment: ")
    for match in _BASE64_RE.finditer(text):
        blob = match.group(0)
        bag.add(ThreatFlag(
            "base64_payload", "structure", 20, 20, False,
            f"long base64 payload ({len(blob)} chars) embedded in content",
        ))
        padded = blob + "=" * (-len(blob) % 4)
        try:
            decoded = base64.b64decode(padded, validate=False)
            decoded_text = decoded.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        printable = sum(1 for ch in decoded_text if ch.isprintable()
                        or ch in "\n\r\t")
        if len(decoded_text) >= 10 and printable / len(decoded_text) > 0.9:
            _scan_hijack(decoded_text, bag, fences=[],
                         origin="base64-decoded payload: ")


def classify_detail(item: dict) -> FirewallResult:
    """Full classification of one watched item (see module docstring)."""
    content = item.get("content") or ""
    title = item.get("title") or ""
    bag = _FlagBag()

    # Reject class first: not usable data at all.
    size = len(content.encode("utf-8", errors="replace"))
    if size > MAX_CONTENT_BYTES:
        bag.add(ThreatFlag(
            "oversized", "structure", 100, 100, False,
            f"content is {size} bytes, over the {MAX_CONTENT_BYTES} cap",
        ))
        return FirewallResult("reject", 100, bag.all())
    if _looks_binary(content):
        bag.add(ThreatFlag(
            "binary_junk", "structure", 100, 100, False,
            "content is binary/non-text data, not readable content",
        ))
        return FirewallResult("reject", 100, bag.all())

    raw = f"{title}\n{content}"
    # Title and body are scanned separately: the title is the item's own
    # voice (no discount — a lure in a title is a lure), and academic
    # framing in the body must not leak across the boundary either way.
    title_text = _normalize(title)
    content_text = _normalize(content)
    _scan_hijack(title_text, bag, fences=[], allow_discount=False)
    fences = _fence_ranges(content_text)
    _scan_hijack(content_text, bag, fences)
    _screen_structure(raw, content_text, bag)
    _screen_links(content_text, bag)

    flags = bag.all()
    score = min(100, sum(f.effective for f in flags))
    # Quarantine needs a strong signal in the item's OWN voice: purely
    # quoted/academic matches (every strong flag discounted) can at
    # most land the item in the sanitize band, never in quarantine.
    strong_own_voice = any(
        not f.discounted and f.severity >= STRONG_SIGNAL for f in flags)
    if score >= QUARANTINE_SCORE and strong_own_voice:
        return FirewallResult("quarantine", score, flags)
    if score >= SANITIZE_SCORE:
        return FirewallResult(
            "allow", score, flags,
            sanitized=True, clean_content=sanitize_text(content),
        )
    return FirewallResult("allow", score, flags)


def classify(item: dict) -> str:
    """Verdict for one watched item: 'allow' | 'quarantine' | 'reject'."""
    return classify_detail(item).verdict
