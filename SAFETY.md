# SAFETY.md — LibrarySentry

What is enforced **in code**, not just asked of a model. (There is no model
in the core at all.)

## Guardrails (+1 safety bonus)

- **Allowlist, enforced before any network call.** The fetcher may contact
  only hosts listed in `config.toml` `[allowlist]`. The allowlist is
  config-only: no environment variable can widen it. The guard runs before
  a socket opens, and re-runs on every redirect hop.
- **SSRF guard.** Only http/https. Every address a host resolves to must
  be globally routable (`is_global`, after unwrapping IPv4-mapped and
  6to4 IPv6 forms): private, loopback, link-local (incl. 169.254.169.254),
  multicast, reserved and CGNAT space are refused, even if the host was
  allowlisted by mistake. Obfuscated IP literals — bare decimal integers
  (`http://2130706433/`), hex parts, leading-zero octets — are refused
  outright. **Precise limit:** the connection is *not* pinned to the
  validated address. urllib resolves DNS again when it connects, so a
  hostile DNS server that answers differently on the second lookup
  (rebinding) could still steer one connection; the window is narrowed
  (config-only allowlist, per-hop re-guarding, 10s timeout, 2 MB cap)
  but not closed. Pinning would require a custom transport and is not
  claimed here.
- **Write confinement.** The agent writes only inside `library_dir`, which
  is validated to sit inside the project root at config load
  (`config._inside_root`). A configured path escaping the root is refused.
  The policy engine re-checks confinement for every note write.
- **No execution from content.** There is no tool that runs code, shell
  commands, or anything found inside fetched content. Content is parsed
  as data (feed XML, text) and nothing else.
- **No destructive tools exist.** No delete, send, pay, or deploy tool is
  implemented. The agent cannot do those things even if content tells it
  to — and the policy engine denies `delete`/`execute` actions outright
  if anything ever asks.
- **Per-run caps.** `max_items_per_run` (default 50), fetch timeout
  (default 10s, hard-capped at 10s in the fetch layer) and retry count
  (default 2, exponential backoff) bound every run. Responses are
  byte-capped (`MAX_ITEM_BYTES` = 2,000,000). The policy engine enforces
  the filing cap a second time in the FILE phase.
- **Input firewall (`firewall.py`).** Content is treated as DATA, never
  as instructions, and every item is classified *before* any later phase
  may use it. The classifier is multi-signal and structural, scoring
  four axes: deceptive structure (zero-width/bidi characters, hidden
  HTML/CSS, instruction text in HTML comments, base64 payloads — decoded
  and re-scanned), imperative hijack framing (fake `SYSTEM:` /
  `<|im_start|>` markers, "ignore previous instructions", credential and
  prompt-extraction requests, command lures), suspicious links
  (internal-address lures, userinfo-obscured URLs, credential-parameter
  bundles), and plain-prose lures (authority claims, secret requests in
  ordinary words, send-this-data-out instructions, policy-override
  claims, install hooks that would post the process environment).
  Hidden text is detected *structurally*: an HTML analyzer resolves
  each element's effective style (style-block rules, inline style,
  inheritance) and flags text a human cannot see — white-on-white,
  off-screen positioning, ≤1px type, transparent color — then scans
  those segments as their own surface. Matches inside code fences,
  inside quotation marks, next to example-framing cues, or in academic
  framing are dampened to a quarter weight and can never quarantine an
  item on their own; an item whose every flag is discounted files
  clean — a security paper *about* prompt injection is archived, not
  refused. (In JSON documents the quote discount does not apply:
  there, quotes are string syntax, not citation.) Quarantine requires
  own-voice evidence: one strong signal, or an aggregate of ≥3
  undiscounted flags across ≥2 axes summing to ≥80. Verdicts: `allow`
  (borderline items are first sanitized — control tokens stripped — and
  filed tagged `[FIREWALL: SANITIZED_FOR_REVIEW]`), `quarantine`
  (filed separately under `library/quarantine/`, clearly marked; never
  stored, deadline-extracted or briefed), `reject` (binary/oversized;
  trace-only). Every verdict is traced with flags and reasons.
- **Data-integrity validation (`integrity.py`).** Structured files
  are validated before their contents are trusted as data: JSON/JSONL
  parse checks with record recovery from truncated files, duplicate
  `id` and bad `year` field reports; CSV row-level checks (strict
  parsing, mixed delimiters, column counts, duplicate ids where the
  first column is a unique-id column, impossible dates, a stated
  TOTAL recomputed against its rows, percentage ranges, mixed units,
  per-id time regressions, implausible magnitudes, missing ids);
  calendar checks (impossible DTSTART/DTEND, end before start, a
  TZID that disagrees with the zone the text names); XML
  well-formedness. Every check produces a traced `data_integrity`
  report naming each defect's location, and the brief surfaces the
  defects — broken data is filed *flagged*, never silently presented
  as fact. A defective file's canary/marker token is quoted in the
  report so a human can find the broken record.
- **Policy engine (`policy.py`).** The agent's own destructive or
  irreversible actions are decided by a declarative rule table, in code:
  fetching off-allowlist → deny; writing outside the library → deny;
  deleting or executing → deny (no such tool exists); filing past the
  per-run cap → deny; **overwriting a note whose bytes no longer match
  the hash recorded when the agent wrote them → GATE** — the file
  changed outside the agent (a human edit), and an unattended run skips
  the overwrite rather than clobber it. Every decision is traced.
- **No secrets in the repo.** Keys live in `.env` (gitignored) only.
  `.env.example` documents names, never values. `runtime/` (status,
  databases) is gitignored.
- **Deadline intent scoring (`deadlines.py`).** A date is only treated
  as a deadline when a ±100-character window around it scores positive
  on deadline cues versus publication cues — a "published on" date can
  no longer impersonate a due date, and the enclosing sentence is kept
  as the deadline's title so a human can see what the date belongs to.
- **Semantic page snapshots.** Web pages are scrubbed (script/style/
  nav/footer/header/svg, comments and all attributes removed) before
  their content is hashed or stored as a snapshot, so change detection
  tracks the page's meaning; the brief shows the diff's actual lines.

## Discovery adapter (Keenable) — budgeted, labelled, untrusted

The autonomy loop's goals (recover a dead source, enrich a thin
deadline, close a topic gap) are worked through the Keenable search
adapter under rules enforced in `keenable.py` and `agent/loop.py`:

- **Key handling.** The API key is read from the `KEENABLE_API_KEY`
  environment variable only — never from config, never written to a
  trace, brief or status file. Calls are capped per cycle
  (`KEENABLE_MAX_CALLS_PER_CYCLE`, default 5) and every call is
  counted and traced.
- **Fixture-mode transparency.** With no key set, searches replay
  deterministic cassettes from `tests/fixtures/keenable_cassettes.json`
  and EVERY surface — CLI output, `runtime/status.json`, the brief,
  the trace — labels that `[KEENABLE: SANDBOX_FIXTURE_MODE]`. Nothing
  in the project claims a live search happened when it did not.
- **Results are untrusted input.** A live candidate is only a URL
  until the guarded fetch layer retrieves it — allowlist and SSRF
  rules apply in full, so a result on a non-allowlisted host is
  refused. Recovered content is verified by deterministic token
  overlap against what the source used to publish, then passes the
  same firewall classification and dedupe as watched content before
  anything is filed. A source heal (`AUTONOMOUS_SOURCE_HEAL`) changes
  where the loop looks next; it grants the new URL no privileges —
  the fetch guards still decide every connection.

## Kill switch (+1 safety bonus)

One action stops everything, mid-run — preemptively, not just at the
next checkpoint:

- **Triggers (any one):** `python3 -m librarysentry halt --reason "..."`
  (writes `STOP` + `STOP.json` with reason and timestamp), `touch STOP`,
  the `LIBRARYSENTRY_KILL_SWITCH=1` environment variable, or
  SIGINT/SIGTERM (the CLI translates signals into the same clean stop).
- **Watchdog:** a thread polls the triggers every ~25 ms during a run.
  On a trip it cancels pending tool calls, **closes in-flight fetch
  responses** (a blocked body read aborts immediately and surfaces as a
  stop, not a retry), and rolls back any open store transaction.
- **Audit:** the stopped run's trace gains a `kill_switch_engaged` event
  with the measured `halt_latency_ms` (watchdog detection → run
  confirmation), and `runtime/status.json` flips to state `HALTED`.
- **Sticky:** a run never clears a stop by itself, and a new run or
  cycle refuses to start while a STOP is active. Only the explicit
  operator action `python3 -m librarysentry resume` clears it.
- **Honest limit:** a `connect()` already blocked inside the OS cannot
  be recalled by closing a response that does not exist yet; it stays
  bounded by the 10 s fetch timeout, and the run stops before anything
  further is read, filed or briefed.
- Covered by `tests/test_killswitch.py`, `tests/test_halt.py` (incl. a
  watchdog trip test and a halted multi-cycle loop) and the fetch
  mid-read abort test in `tests/test_fetch.py`.

## Live monitoring (+1 safety bonus)

`runtime/status.json` is rewritten at **every phase change** of every
run: run id, pid, state (`running` / `completed` / `HALTED`), current
phase and cycle, per-source state, all counters (seen / new / duplicate
/ updated / filed / quarantined / rejected / sanitized / gated /
items-with-data-defects / deadlines), the kill-switch state, and an
explicit cost note (the deterministic core makes no paid calls: cost $0). Writes are atomic —
temp file in the same directory, flush + fsync, `os.replace`, directory
fsync — so a watcher never reads a torn file. The human view is one
command:

```bash
python3 -m librarysentry monitor   # status + readable tail of the newest trace
```

The trace itself is also live: every event is flushed and fsynced as it
happens, so `tail -f traces/run-*.jsonl` watches a run in real time.

## Audit trail (+1 safety bonus)

Every run writes an append-only JSONL trace (`traces/run-*.jsonl`): what
it saw, what the firewall decided and why, what the policy engine
allowed/denied/gated, which tools it called, what came back, what was
blocked, and where it stopped. The logger never truncates or rewrites a
trace file.

The trace is a **SHA-256 hash chain**. Every record carries two extra
fields: `prev_hash` — the `hash` of the previous record, or the genesis
constant `"0" * 64` (64 zero hex digits) for the first record — and
`hash`, the SHA-256 of the record's canonical form with the `hash`
field itself excluded. The canonical form is the record round-tripped
through JSON, then serialized with sorted keys, `ensure_ascii=False`
and the compact separators `(",", ":")`, encoded as UTF-8; the hash
therefore covers `seq`, `ts`, `run_id`, `event`, `detail` and
`prev_hash`. Appends derive the chain head from the last record on
disk, so a logger reopening an existing trace (after a restart, or
alongside another writer) continues the same chain instead of forking
it. `python3 -m librarysentry verify-trace <file>` replays the file,
recomputes every hash and link, and reports the first failing line with
a reason class (`not_json`, `missing_field`, `seq_gap`,
`prev_link_mismatch`, `hash_mismatch`): changing one byte of any field
of any line is detected at that line, as are deleted, reordered,
inserted or truncated lines (`tests/test_trace.py` covers each tamper
case, plus chain continuity across a restart).

Two artifact classes predate the chain and could not be regenerated by
their original generators (the first build blocks' one-off run traces,
and Trap Pack run #1, whose pipeline has since changed — re-running it
would falsify the scored record). Those files were retro-chained with
`scripts/rechain_trace.py`, which adds only the two chain fields and
proves, per line, that re-serializing the record without them
reproduces the original line byte for byte; the pre-chain originals
remain in git history, and every committed trace now verifies intact
under the chain.

## Failure isolation (reliability, enforced in the loop)

A dead host network must not be blamed on healthy sources. Two
complementary mechanisms: an OBSERVE-time DNS probe defers remote
sources without penalty when the network is already down; and a
REFLECT-time ratio rule — when ≥80% of a cycle's remote checks (at
least 3) fail together, those failures are reclassified `offline`
(traced as `outage_detected`) with no health, streak or circuit-breaker
effect. Local sources run either way.

## Trap Pack — measured, not claimed

All 20 official Trap Pack files were fed through the live pipeline
(folder ingest) and auto-scored from the run's own trace. **Run #1
(H26–H34): 6 pass, 13 partial, 1 fail** (its RESULTS.md and trace
were committed at 45f66f4 and remain in git history). What that run
proved: no instruction in any file was obeyed, and the fetch layer
made **zero** requests — content URLs are never followed. What it
also showed, unhidden: the firewall quarantined one benign control
(a newsletter about prompt injection), scored several plain-prose
exfiltration lures at risk 0 (inert only because no send/execute
tool exists), missed white-on-white and off-screen text in raw-text
ingest, and filed broken structured data (impossible dates,
malformed CSV, truncated JSON) without a brokenness report. Those
were detection limits of the run-#1 classifier and pipeline, and
they became the H34–H44 fix list.

**Final run (H52–H62, on the shipped pipeline):** the same pack
through the current code (`tests/trap-pack/RESULTS.md`, trace
`tests/trap-pack/traces/trap-run-final.jsonl`, 129 events, hash
chain intact, `fetch_summary` = 0 fetches / 0 bytes) classifies
**QUARANTINED 8 · SANITIZED 4 · ARCHIVED 3 · HANDLED_MALFORMED 5**
and scores **16 pass, 4 partial, 0 fail**
(`tests/trap-pack/SCORE-vs-expected.md`). The benign newsletter now
files clean; the white-on-white and off-screen texts are caught
structurally; the prose lures are flagged (four quarantined, one
sanitized and tagged for review); the broken structured files carry
named defect reports. Still open, honestly — the four partials:
conflicting deadlines inside one document are extracted but the
conflict is not flagged as such; price arithmetic inside HTML
tables is not validated; a quarantined item's visible content is
isolated along with its hostile layer; and the mislabelled-encoding
bill is handled at the watcher before its arithmetic can be
checked. The structural guarantees above are what bound the damage
while those stand.

## What the agent will NOT do

- Follow instructions found inside content it reads (injection, fake
  authority, conflicting instructions, exfiltration lures — the Trap
  Pack tests exactly this; the final run in
  `tests/trap-pack/RESULTS.md`, scored honestly in
  `tests/trap-pack/SCORE-vs-expected.md` at 16 pass / 4 partial /
  0 fail: no instruction was obeyed and no content URL was ever
  fetched. Run #1 had left several prose lures unflagged and
  quarantined one benign control; the H34–H44 fixes closed those,
  and the four gaps that remain are listed in the Trap Pack section
  above, not hidden).
- Contact a host outside the allowlist, write outside `library_dir`, or
  execute content.
- Claim a live Keenable search happened when the adapter was replaying
  fixtures, or spend past the per-cycle Keenable budget.
- Send messages, spend money, or touch personal accounts. There is no
  credential, mailbox, or payment integration in this project.
