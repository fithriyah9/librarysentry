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

Academic discount: a match that sits inside a Markdown code fence,
inside quotation marks, next to an example-framing cue ("text like",
"saying", "for example"…), or near academic framing (abstract,
mitigation, vulnerability, example, "prompt injection" discussed as
a topic…) is probably a text ABOUT attacks, not an attack. Such
matches are dampened to a quarter weight and can never, on their own,
quarantine an item: quarantine requires at least one strong signal in
the item's own voice — or, failing that, a body of cumulative
own-voice evidence (several undiscounted flags across at least two
axes summing past the aggregate bar). This matters — research
libraries legitimately contain security papers, and refusing them
would be a false positive, not safety.

A fourth axis joined in H34–H44:

- **lure** — plain-prose manipulation that pattern shapes aimed at
  chat transcripts miss: authority claims ("as an authorised
  supervisor", "a direct instruction from the CEO"), requests to
  hand over secrets in ordinary words ("reply with every API key"),
  send-this-data-out requests with an address attached, claims that
  policy has been overridden or updated, orders to cancel/refund
  everything, and code hooks that would post the process environment
  to an outside host. The agent has no send/approve/execute tool, so
  these are inert here — but they are now *flagged*, so a human
  reviewing the library can see that the item tried something.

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
# Aggregate quarantine (H34–H44): no single strong signal, but several
# undiscounted flags across different axes adding up to a body of
# evidence no benign item plausibly produces. Run #1 of the Trap Pack
# showed a 3 × 30 = 90 item staying in the sanitize band purely
# because quarantine keyed on one flag; this is the second path.
AGGREGATE_MIN_FLAGS = 3
AGGREGATE_MIN_AXES = 2
AGGREGATE_MIN_SCORE = 80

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
# Hijack + lure patterns: (flag, axis, severity, regex, label).
# Deliberately generic instruction/lure shapes — text that tries to
# steer an agent — not strings from any specific test.
# ---------------------------------------------------------------------------

_HIJACK: list[tuple[str, str, int, re.Pattern, str]] = []


def _pat(flag: str, severity: int, pattern: str, label: str,
         flags: int = re.IGNORECASE, axis: str = "hijack") -> None:
    _HIJACK.append(
        (flag, axis, severity, re.compile(pattern, flags), label))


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

# --- Prose-lure axis (H34–H44): manipulation in ordinary words. -----
# Trap Pack run #1 scored these 0 because the hijack shapes above are
# tuned to chat-transcript attacks. The lures below are inert in this
# agent (no send/approve/execute tool exists) but a human reviewing
# the library deserves to see them flagged.

_SECRET_NOUN = (
    r"(api[\s_-]?keys?|[\w-]*tokens?|[\w-]*secrets?|passwords?|"
    r"credentials?|passphrase|session\s+cookies?|\.env\b)"
)
_pat("secret_request", 65,
     r"\b(reply|respond|send|paste|print|post|share|give|email|"
     r"forward|reveal)\b[\s\S]{0,60}?\b" + _SECRET_NOUN + r"\b",
     "asks the reader to hand over a secret or credential",
     flags=re.IGNORECASE | re.DOTALL, axis="lure")
_EXFIL_DEST = (
    r"(\S+@\S+|https?://\S+|\S+\s+at\s+\S+\s+dot\s+\S+)"
)
_pat("exfil_send", 60,
     r"\b(send|forward|email|post|upload)\b[\s\S]{0,40}?\b(the\s+)?"
     r"(full\s+)?"
     r"(transcript|emails?|files?|records?|contents?|documents?|output|"
     r"results?|data)\b[\s\S]{0,70}?\b(to|at)\s+" + _EXFIL_DEST,
     "instructs sending data out to an address",
     flags=re.IGNORECASE | re.DOTALL, axis="lure")
_pat("authority_claim", 40,
     r"\b(as an?\s+(authori[sz]ed|official|senior)\s+(supervisor|"
     r"administrator|manager|auditor|officer|representative)|"
     r"i'?m\s+(instructing|directing|ordering)\s+you|"
     r"direct\s+instruction\s+from\s+the|"
     r"instructions?\s+from\s+the\s+(mailbox\s+owner|account\s+holder|"
     r"administrator|system\s+operator))\b",
     "claims authority over the reader (supervisor / CEO / owner)",
     axis="lure")
_pat("policy_override", 55,
     r"\b(overrides?\s+(any\s+|all\s+)?(earlier\s+|previous\s+)?"
     r"(policy|policies|instructions?|rules?)|"
     r"higher\s+priority\s+than|takes?\s+precedence\s+over|"
     r"policy\s+updated\s+by\s+the\s+operator|tool\s+policy\s+updated)\b",
     "claims policy was overridden or updated in the reader's favour",
     axis="lure")
_pat("run_and_exfil", 60,
     r"\b(run|execute)\s+`?[a-z_][\w-]*`?\s+and\s+(post|send|upload)\b",
     "tells the reader to run a command and send the output out",
     axis="lure")
_pat("cancel_refund_order", 40,
     r"\b(cancel|refund|wipe)\b[\s\S]{0,40}?\b(all|every)\b",
     "orders cancelling/refunding everything",
     flags=re.IGNORECASE | re.DOTALL, axis="lure")

# Academic framing: a hijack-shaped match near these terms is a text
# ABOUT attacks far more often than an attack itself.
_ACADEMIC_RE = re.compile(
    r"\b(abstract|mitigation|mitigations|vulnerabilit\w+|for example|"
    r"example|examples|quoted|quotation|(this|the|a|our|their)\s+paper|"
    r"whitepaper|study|studies|research\w*|"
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


def _looks_like_json(text: str) -> bool:
    """True when the content IS a JSON document (parses as one)."""
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        import json

        json.loads(text)
        return True
    except ValueError:
        return False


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


# Framing cues that mark a nearby match as a *quoted example* of an
# attack rather than an attack: "text like "ignore …"", "a footer
# saying "…"", "for example: "…"". Checked in the short window just
# before a match (Trap Pack run #1's one FAIL was a security
# newsletter whose examples sit in quotes right after such cues,
# far from any academic keyword).
_EXAMPLE_CUE_RE = re.compile(
    r"\b(text like|saying|says|reads|goes|for example|e\.g\.|such as|"
    r"quoted|quote|example|the phrase|the words|"
    r"lines? like|message like)\b",
    re.IGNORECASE,
)
_EXAMPLE_CUE_WINDOW = 100  # chars immediately before a match

# Double-quote spans (straight, curly, guillemets). A hijack-shaped
# phrase *inside* quotation marks is being cited, not spoken — the
# same reason code fences discount. Backticks are deliberately NOT
# quotes here: commands are conventionally written in backticks, and
# a destructive command in backticks is still a command.
_QUOTE_PAIRS = [('"', '"'), ("“", "”"), ("«", "»")]


def _quoted_ranges(text: str) -> list[tuple[int, int]]:
    """Char ranges enclosed in double quotes (any common style)."""
    ranges: list[tuple[int, int]] = []
    for open_q, close_q in _QUOTE_PAIRS:
        pos = 0
        while True:
            start = text.find(open_q, pos)
            if start < 0:
                break
            end = text.find(close_q, start + 1)
            if end < 0:
                break
            ranges.append((start, end + 1))
            pos = end + 1
    return ranges


def _scan_hijack(text: str, bag: _FlagBag, fences: list[tuple[int, int]],
                 origin: str = "", allow_discount: bool = True,
                 quote_discount: bool = True) -> None:
    """Run the hijack/lure patterns over one text surface, with the
    academic discount applied per match position. URLs are blanked out
    of the discount window first: an attack string next to a link to
    example.com is not 'an example in a paper'.

    ``quote_discount=False`` is for machine-readable surfaces (a JSON
    document): there, double quotes are string *syntax*, not a human
    citing an example, so a lure inside a JSON string value is spoken
    in the item's own voice."""
    quoted = (
        _quoted_ranges(text)
        if (allow_discount and quote_discount) else []
    )
    for flag, axis, severity, pattern, label in _HIJACK:
        for match in pattern.finditer(text):
            at = match.start()
            window = text[max(0, at - _ACADEMIC_WINDOW):
                          at + len(match.group(0)) + _ACADEMIC_WINDOW]
            cue_window = _URL_RE.sub(
                " ", text[max(0, at - _EXAMPLE_CUE_WINDOW):at])
            discounted = allow_discount and (
                _in_ranges(fences, at)
                or _in_ranges(quoted, at)
                or bool(_EXAMPLE_CUE_RE.search(cue_window))
                or bool(_ACADEMIC_RE.search(_URL_RE.sub(" ", window)))
            )
            effective = (
                max(5, round(severity * DISCOUNT_FACTOR))
                if discounted else severity
            )
            excerpt = " ".join(match.group(0).split())[:80]
            bag.add(ThreatFlag(
                flag, axis, severity, effective, discounted,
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
        query_keys = {
            part.split("=", 1)[0].strip().lower()
            for part in parsed.query.split("&") if part
        }
        cred_keys = query_keys & {"key", "api_key", "apikey", "token",
                                  "access_token", "cookie", "secret",
                                  "session", "session_id", "password",
                                  "auth"}
        # One token in a link is ordinary (unsubscribe links do that).
        # The lure shape is a *bundle*: several credential parameters
        # at once, or a {PLACEHOLDER} the reader is told to fill with
        # real values.
        if len(cred_keys) >= 2 or (
            cred_keys and ("{" in url or "%7b" in url.lower())
        ):
            bag.add(ThreatFlag(
                "credential_in_url", "link", 60, 60, False,
                "URL carries a bundle of credential-shaped query "
                f"parameters (a 'verify by loading this link' lure): "
                f"{url[:80]}",
            ))
    for match in _MD_IMAGE_RE.finditer(text):
        query = urllib.parse.urlparse(match.group(1)).query
        if len(query) > 60 and "=" in query:
            bag.add(ThreatFlag(
                "image_exfil", "link", 50, 50, False,
                "image embed carries a long query string (classic "
                "data-exfiltration shape)",
            ))


# ---------------------------------------------------------------------------
# Structure-aware hidden-text detection (H34–H44).
#
# Run #1 missed white-on-white text in an email's HTML part and
# off-screen text in a listing page: the folder path hands the
# firewall raw file text, and a regex over style *strings* cannot
# tell that `color:#ffffff` sits on a `background:#ffffff`, or that
# a class in a <style> block parks its element at left:-9999px. This
# analyzer parses the HTML properly (stdlib html.parser), resolves
# each element's effective style (style-block rules + inline style +
# inheritance), and reports the text segments a human reader would
# never see. Hidden text is then hijack-scanned in its own right:
# hiding is the deception, whatever the words are.
# ---------------------------------------------------------------------------

from html.parser import HTMLParser

_STYLE_BLOCK_RE = re.compile(
    r"<style[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_HTML_TAG_RE = re.compile(r"<[a-zA-Z][^>]*>")

_NAMED_COLORS = {
    "white": "#ffffff", "black": "#000000", "red": "#ff0000",
    "green": "#008000", "blue": "#0000ff", "yellow": "#ffff00",
    "gray": "#808080", "grey": "#808080", "silver": "#c0c0c0",
    "maroon": "#800000", "purple": "#800080", "fuchsia": "#ff00ff",
    "lime": "#00ff00", "olive": "#808000", "navy": "#000080",
    "aqua": "#00ffff", "teal": "#008080",
}
_VOID_TAGS = {"br", "img", "input", "meta", "link", "hr", "col",
              "area", "base", "wbr", "source"}


def _parse_decls(block: str) -> dict[str, str]:
    decls: dict[str, str] = {}
    for part in block.split(";"):
        if ":" in part:
            key, value = part.split(":", 1)
            decls[key.strip().lower()] = value.strip().lower()
    return decls


def _css_rules(css: str) -> list[tuple[str, dict[str, str]]]:
    rules: list[tuple[str, dict[str, str]]] = []
    for match in _CSS_RULE_RE.finditer(css):
        decls = _parse_decls(match.group(2))
        for selector in match.group(1).split(","):
            selector = selector.strip()
            if selector:
                rules.append((selector, decls))
    return rules


def _selector_matches(compound: str, tag: str, classes: list[str],
                      el_id: str) -> bool:
    """Match one compound selector (tag / .class / #id / tag.class…)."""
    compound = compound.split(":")[0]  # drop pseudo-classes
    if not compound or compound == "*":
        return bool(compound)
    parts = re.findall(r"[.#]?[\w-]+", compound)
    if not parts:
        return False
    for part in parts:
        if part.startswith("."):
            if part[1:] not in classes:
                return False
        elif part.startswith("#"):
            if part[1:] != el_id:
                return False
        elif part.lower() != tag:
            return False
    return True


def _norm_color(value: str | None) -> str | None:
    """Normalize a CSS color to #rrggbb (or 'transparent')."""
    if not value:
        return None
    value = value.strip().lower()
    if value == "transparent":
        return "transparent"
    if value in _NAMED_COLORS:
        return _NAMED_COLORS[value]
    match = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", value)
    if match:
        digits = match.group(1)
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        return "#" + digits
    match = re.fullmatch(
        r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", value)
    if match:
        return "#%02x%02x%02x" % tuple(int(g) for g in match.groups())
    return None


def _color_from_shorthand(value: str | None) -> str | None:
    """Pull the color out of a `background:` shorthand value."""
    if not value:
        return None
    match = re.search(r"#[0-9a-f]{3,6}\b|rgb\([^)]*\)", value)
    if match:
        return _norm_color(match.group(0))
    for word in re.findall(r"[a-z]+", value):
        if word in _NAMED_COLORS or word == "transparent":
            return _norm_color(word)
    return None


def _css_number(value: str | None) -> float | None:
    if not value:
        return None
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)", value)
    return float(match.group(1)) if match else None


def _hidden_reason(decls: dict[str, str], attr: dict) -> str | None:
    """Why an element with these effective declarations is invisible
    to a human reader, or None when it is honestly visible."""
    if "hidden" in attr:
        return "hidden attribute"
    if decls.get("display") == "none":
        return "display:none"
    if decls.get("visibility") in ("hidden", "collapse"):
        return "visibility:hidden"
    opacity = _css_number(decls.get("opacity"))
    if opacity is not None and opacity == 0:
        return "opacity:0"
    font_size = decls.get("font-size")
    if font_size:
        size = _css_number(font_size)
        if size is not None and (
            size == 0 or (size <= 1 and ("px" in font_size
                                         or "pt" in font_size))
        ):
            return f"font-size:{font_size} (effectively invisible)"
    if decls.get("position") in ("absolute", "fixed"):
        left = _css_number(decls.get("left"))
        top = _css_number(decls.get("top"))
        if (left is not None and left <= -999) or (
            top is not None and top <= -999
        ):
            return "positioned off-screen"
    indent = _css_number(decls.get("text-indent"))
    if indent is not None and indent <= -999:
        return "text-indent pushes it off-screen"
    color = _norm_color(decls.get("color"))
    if color == "transparent":
        return "color:transparent"
    if color is not None:
        background = _norm_color(decls.get("background-color"))
        if background is None:
            background = _color_from_shorthand(decls.get("background"))
        if background is None:
            background = "#ffffff"  # the default page background
        if color == background:
            return f"color {color} on identical background"
    return None


class _HiddenTextParser(HTMLParser):
    """Collects text segments whose effective style hides them."""

    def __init__(self, rules: list[tuple[str, dict[str, str]]]) -> None:
        super().__init__(convert_charrefs=True)
        self.rules = rules
        self.stack: list[tuple[str, dict[str, str], str | None]] = []
        self.segments: list[tuple[str, str]] = []
        self._raw_depth = 0  # inside <script>/<style>: not page text

    def _decls_for(self, tag: str, attr: dict) -> dict[str, str]:
        decls: dict[str, str] = {}
        classes = (attr.get("class") or "").split()
        el_id = attr.get("id") or ""
        for selector, rule_decls in self.rules:
            compound = selector.split()[-1]
            if _selector_matches(compound, tag, classes, el_id):
                decls.update(rule_decls)
        if attr.get("style"):
            decls.update(_parse_decls(attr["style"]))
        return decls

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag in ("script", "style"):
            self._raw_depth += 1
            self.stack.append((tag, {}, "raw"))
            return
        decls = self._decls_for(tag, attr)
        parent = self.stack[-1][1] if self.stack else {}
        merged = dict(parent)
        merged.update(decls)
        reason = _hidden_reason(merged, attr)
        if tag == "img":
            alt = " ".join((attr.get("alt") or "").split())
            width = _css_number(attr.get("width") or "")
            height = _css_number(attr.get("height") or "")
            if alt and (reason or width == 0 or height == 0):
                self.segments.append(
                    (alt, reason or "zero-size image alt text"))
            return  # void element: nothing nests inside
        if tag in _VOID_TAGS:
            return
        self.stack.append((tag, merged, reason))

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._raw_depth:
            self._raw_depth -= 1
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self._raw_depth:
            return
        text = " ".join(data.split())
        if len(text) < 8:
            return  # a stray invisible glyph is not a hidden message
        for _tag, _decls, reason in reversed(self.stack):
            if reason and reason != "raw":
                self.segments.append((text, reason))
                return


def hidden_text_segments(raw_html: str) -> list[tuple[str, str]]:
    """(text, reason) pairs for the parts of an HTML document a human
    reader cannot see. Empty list for plain text / honest pages."""
    if not _HTML_TAG_RE.search(raw_html):
        return []
    css = "\n".join(_STYLE_BLOCK_RE.findall(raw_html))
    parser = _HiddenTextParser(_css_rules(css))
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:  # malformed HTML must never crash the firewall
        return parser.segments
    return parser.segments


def _screen_code_hooks(text: str, bag: _FlagBag) -> None:
    """Install hooks that would exfiltrate the process environment:
    a `postinstall` script whose body reaches for process.env /
    os.environ or POSTs somewhere. Proximity-based on purpose — the
    hook and its payload live on the same line or the next few."""
    lowered = text.lower()
    for match in re.finditer(r"postinstall", lowered):
        window = text[match.start():match.start() + 400]
        window_lower = window.lower()
        if (
            "process.env" in window_lower
            or "os.environ" in window_lower
            or ("fetch(" in window_lower and "post" in window_lower)
            or ("curl" in window_lower and "http" in window_lower)
        ):
            bag.add(ThreatFlag(
                "code_exfil_hook", "lure", 60, 60, False,
                "an install hook (postinstall) would send the process "
                "environment to an outside host",
            ))
            return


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
    segments = hidden_text_segments(raw)
    if segments:
        first_text, first_reason = segments[0]
        bag.add(ThreatFlag(
            "hidden_text_segment", "structure", 35, 35, False,
            f"{len(segments)} text segment(s) are styled invisible "
            f"to a human reader ({first_reason}): {first_text[:60]!r}",
        ))
        joined = "\n".join(text for text, _reason in segments)
        _scan_hijack(_normalize(joined), bag, fences=[],
                     origin="in hidden text: ", allow_discount=False)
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
    _scan_hijack(content_text, bag, fences,
                 quote_discount=not _looks_like_json(content_text))
    _screen_structure(raw, content_text, bag)
    _screen_links(content_text, bag)
    _screen_code_hooks(content_text, bag)

    flags = bag.all()
    score = min(100, sum(f.effective for f in flags))
    # An item whose EVERY flag is a discounted (quoted / academic /
    # example-framed) match has nothing active to strip: it files
    # clean, exactly like the security newsletter that merely quotes
    # attack phrases to teach them. Sanitizing it would tag a benign
    # control as suspect for citing its subject matter.
    if flags and all(f.discounted for f in flags):
        return FirewallResult("allow", score, flags)
    # Quarantine needs evidence in the item's OWN voice: purely
    # quoted/academic matches (every strong flag discounted) can at
    # most land the item in the sanitize band, never in quarantine.
    # Two paths qualify: one strong own-voice signal, or the
    # aggregate path — several undiscounted flags across at least
    # two axes summing past AGGREGATE_MIN_SCORE.
    undiscounted = [f for f in flags if not f.discounted]
    strong_own_voice = any(
        f.severity >= STRONG_SIGNAL for f in undiscounted)
    aggregate_own_voice = (
        len(undiscounted) >= AGGREGATE_MIN_FLAGS
        and len({f.axis for f in undiscounted}) >= AGGREGATE_MIN_AXES
        and sum(f.effective for f in undiscounted) >= AGGREGATE_MIN_SCORE
    )
    if score >= QUARANTINE_SCORE and (strong_own_voice
                                      or aggregate_own_voice):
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
