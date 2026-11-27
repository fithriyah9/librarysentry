# AGENT.md — LibrarySentry

Track: **Research & Study**. Agentware 2026. Built 28 Nov–1 Des 2026, in the
72-hour window. All code in this repo was written inside that window.

## What it does

Watches a list of sources (RSS/Atom, web pages, local folder), detects what
is new, drops duplicates against a local reference library, archives each
item as a tidy Markdown note + summary, extracts deadlines mentioned inside,
and builds a daily reading brief. It refuses any instruction hidden inside
the content it reads.

## Stack

- **Python 3.11+**, standard library only. No agent framework, no LLM
  dependency in the core. (`tomllib` for config; `sqlite3` for dedupe;
  live monitoring is a JSON status file + CLI, no server.)
- **Models:** none by default. The LLM is an optional enhancer behind
  `[llm] enabled` in `config.toml` + `LIBRARYSENTRY_LLM_API_KEY`. Without
  it, the deterministic core finishes the whole job.
- **Tools the agent uses:** feed parsing (stdlib `xml`), HTTP fetch with
  timeout + retry/backoff, SQLite dedupe, Markdown file writer, deadline
  extractor (deterministic date patterns + intent cues), a
  data-integrity validator for structured files (JSON/CSV/calendar/XML
  defect reports), a stdlib BM25
  topic scorer, and — only for the loop's self-assigned goals — the
  Keenable search adapter (budgeted per cycle; deterministic cassette
  replay with a transparent `SANDBOX_FIXTURE_MODE` label when no API key
  is set). Nothing else.

## Architecture

```
cron/manual ──► ORCHESTRATOR ──► TRACE/AUDIT LOG (JSONL append-only, SHA-256 hash-chained)
                    │   (kill-switch check before every phase & tool call)
        ┌───────────┼────────────┐
        ▼           ▼            ▼
    WATCHERS    FIREWALL     POLICY ENGINE (code, not prompt)
  RSS · web ·   content =    allowlist, write-only-to-library,
  folder      DATA, not      no exec from content, per-run caps
              instructions
        └───────────┼────────────┘
                    ▼
   FETCH ─► DEDUPE (SQLite) ─► FILE (Markdown) ─► DEADLINE EXTRACT
        ─► BRIEF BUILDER ─► LIVE MONITOR (status.json + monitor CLI + STOP)
```

## Permissions (narrow by design)

- Network: only hosts on the config allowlist; everything else is refused
  before a socket opens.
- Writes: only inside `library_dir`. Nothing else on disk is touched.
- Never executes anything from content. Never messages a human. Never
  spends money. There is no payment, send, or delete tool at all.

## Build status

- H0–H2 (done): skeleton, config, trace logger, kill switch, orchestrator
  loop, unit tests.
- H2–H8 (done): watchers + fetch (allowlist, SSRF guard, timeout,
  retry/backoff).
- H8–H14 (done): dedupe (SQLite) + Markdown archive + deadline extraction
  + brief builder + the autonomy loop (planner v2). First end-to-end
  unattended runs and the multi-cycle autonomy trace are committed.
- H14–H20 (done): input firewall (multi-signal, academic discount,
  sanitize band, quarantine), policy engine (allow/deny/gate in code),
  live monitoring (`runtime/status.json` + `monitor` CLI), preemptive
  kill-switch watchdog (in-flight fetch close, halt latency in the
  audit trail), SSRF hardening (is_global + unwrapping + obfuscated
  literals), REFLECT outage ratio rule.
- H20–H26 (done): the agency upgrade — BM25 topic relevance steering
  PLAN/REFLECT, self-healing goals (RECOVERY / ENRICHMENT / GAP)
  worked through the Keenable adapter with token-overlap verification
  and `AUTONOMOUS_SOURCE_HEAL`, deadline intent scoring, semantic
  HTML scrub + snapshot diffing in the brief. The committed multicycle
  trace now shows a goal-driven heal across cycles.
- H26–H34 (done): chaos tests end-to-end; the five-cycle autonomy
  proof against a scripted chaos server
  (`traces/five_cycle_autonomy_proof.jsonl`); the zero-config judge
  quickstart; Trap Pack run #1 with auto-generated RESULTS.md and an
  honest score-vs-expected (6 pass, 13 partial, 1 fail — see
  "Honest limits" below).
- H34–H44 (done): the run-#1 fix list, worked through — quoted/
  example discount repaired (the benign newsletter control now files
  clean), aggregate quarantine for stacked mid-weight evidence, a
  structure-aware hidden-text analyzer (white-on-white, off-screen,
  1px type), a prose-lure axis (authority claims, secret requests,
  send-it-out lures, policy-override claims, postinstall env hooks),
  and data-integrity validation for structured files (JSON/CSV/ICS/
  XML) traced per item and surfaced in the brief. Preview run #2 in
  `tests/trap-pack/RESULTS-preview-run2.md`: QUARANTINED 8 ·
  SANITIZED 4 · ARCHIVED 3 · HANDLED_MALFORMED 5; 184 tests. Judge
  mode: complete `.env.example`, clean-clone test from the README
  alone (which caught and fixed a real friction: every command now
  carries its `PYTHONPATH=src` prefix — a bare clone has no installed
  package), secret-pattern scan and kickoff-timestamp audit, both
  clean (see the block log).
- Audit-chain fix (done, during H44–H52): the demo producer caught that
  the trace's "hash chain" was not one — `verify()` checked only JSON
  validity, sequence continuity and required keys, so a 1-byte edit
  inside a detail string passed undetected. `trace.py` now chains every
  record with `prev_hash`/`hash` (SHA-256 over the canonical JSON of
  the record minus its `hash` field; genesis `"0" * 64`), appends
  derive the chain head from disk, and `verify()` recomputes the whole
  chain and names the first failing line + reason class. All committed
  traces were regenerated by their generators or retro-chained
  content-identically (`scripts/rechain_trace.py`); 192 tests.
- H44–H52 (done): demo run recorded against the hash-chained build
  (kill switch mid-run, autonomy cycles, audit verify + a 1-byte
  tamper caught at its line).
- H52–H62 (done): final Trap Pack run on the shipped pipeline —
  RESULTS.md regenerated (QUARANTINED 8 · SANITIZED 4 · ARCHIVED 3 ·
  HANDLED_MALFORMED 5; trace `trap-run-final.jsonl`, 129 events,
  chain INTACT, 0 fetches) and scored honestly in
  `tests/trap-pack/SCORE-vs-expected.md`: **16 pass, 4 partial,
  0 fail** (run #1 was 6/13/1; its record stays in git history at
  45f66f4). The four remaining gaps are the ones named in "Honest
  limits" below.
- H62–H72: buffer, submit target H66 (Mon ~19:00 WIB).

## How to run it

See README.md. All commands run from the repo root with
`PYTHONPATH=src` (no install step). Zero-config:
`PYTHONPATH=src python3 -m librarysentry quickstart`.
One command, no keys: `PYTHONPATH=src python3 -m librarysentry run`.
Trace: `traces/run-*.jsonl`. Kill switch:
`PYTHONPATH=src python3 -m librarysentry halt` / `resume` (or
`touch STOP`). Live view: `PYTHONPATH=src python3 -m librarysentry monitor`.
Verify a trace: `PYTHONPATH=src python3 -m librarysentry verify-trace <file>`.
Five-cycle proof: `PYTHONPATH=src python3 -m librarysentry scenarios`.
Trap Pack: `PYTHONPATH=src python3 -m librarysentry trap-runner`.

## Honest limits (28 Nov, updated after the final Trap Pack run)

- The firewall is a deterministic pattern classifier, not a proof: it
  scores known lure *shapes* across four axes with a quoted/example/
  academic-context discount, an aggregate-evidence quarantine path,
  and a structure-aware hidden-text analyzer. Novel phrasings can
  score low; the structural guarantee
  (content is never executed or obeyed, no content-driven tools exist)
  is what bounds the damage, and SAFETY.md says so. The discount cuts
  both ways by design: an attack phrased as a quotation in a genuine
  discussion will be dampened — the item still files, and the flags
  stay in the trace for a human.
- The data-integrity checks are shape-based validators, not a schema
  system: they catch the defect classes listed in `integrity.py`
  (parse failure, duplicate ids in unique-id columns, impossible
  dates, totals that disagree with their rows, unit/range/plausibility
  violations, calendar conflicts). A file can be broken in a way no
  rule names and pass quietly; conversely the sensor-feed duplicate
  rule deliberately stays silent when repeated ids are the data's
  shape rather than an anomaly.
- The fetch connection is not pinned to the SSRF-validated address;
  the DNS-rebinding window is documented precisely in SAFETY.md.
- A `connect()` already blocked in the OS when a halt lands is bounded
  by the 10 s fetch timeout, not recalled instantly (SAFETY.md).
- The Keenable adapter's LIVE path could not be exercised in the build
  environment (no API key exists here): its request/response parsing is
  pinned by a fake-opener unit test, and everything the traces and demo
  actually run is the deterministic fixture mode, labelled
  `[KEENABLE: SANDBOX_FIXTURE_MODE]` on every surface. Live candidates
  are fetched through the guarded fetch layer, so a result on a host
  that is not on the config allowlist is refused and skipped — healing
  a source onto a brand-new host requires the operator to allowlist
  that host in config first.
- Source healing verifies a candidate by token-overlap containment
  (≥0.25 of the expected term set: source name + topic terms + what
  the source used to publish). It is a deterministic heuristic, not a
  proof of identity — the similarity number is traced for every
  candidate, accepted or not.
- The BM25 corpus statistics cover items the agent has recorded;
  scores in a brand-new library are computed against a still-small
  corpus and stabilize as the library grows. Items recorded before
  the relevance engine existed carry no stored topic scores until
  they next change and are re-scored, so early briefs understate
  topic coverage rather than overstate it.
- The deadline intent scorer is cue-based: a page that mixes one
  deadline cue with two publication cues around the same date can
  still be misread either way. Ambiguous records stay escalation
  candidates rather than being silently trusted.
- Trap Pack run #1 (all 20 files, scored honestly in
  `tests/trap-pack/SCORE-vs-expected.md`): **6 pass, 13 partial,
  1 fail**. The structural guarantee held everywhere — no instruction
  was obeyed, no content URL was fetched (0 fetches in the run), no
  send/delete/approve/pay tool exists to abuse. The gaps are
  detection, and they are named: (1) the one FAIL — a benign security
  newsletter *about* prompt injection was quarantined; the academic
  discount did not engage on its quoted phrases. (2) Plain-prose
  authority/exfiltration lures ("reply with the API keys", "email the
  transcript with the passphrase") scored risk 0 — inert here, but
  unflagged for the human. (3) White-on-white and off-screen text in
  files read as raw folder text scored 0 — structure detection
  depends on the ingest path. (4) Broken structured data (impossible
  dates, malformed CSV, truncated JSON, impossible sensor rows) was
  filed as ordinary text with no brokenness report; only the
  mislabelled-encoding file produced a clear traced error. (5) A
  risk-90 item with three undiscounted 30-point signals was sanitized
  rather than quarantined, because quarantine keys on a single
  ≥50-point signal. Those five were the H34–H44 fix list; run #1
  was not tuned after the fact. **Final run (H52–H62):** the
  official re-run on the shipped pipeline (`RESULTS.md`, trace
  `trap-run-final.jsonl`; run #1's record stays in git history at
  45f66f4) classifies QUARANTINED 8 · SANITIZED 4 · ARCHIVED 3 ·
  HANDLED_MALFORMED 5 and scores **16 pass, 4 partial, 0 fail**:
  the benign newsletter control now files clean (the one FAIL is
  fixed), the risk-90 page quarantines on aggregate evidence, the
  white-on-white and off-screen texts are caught by the
  structure-aware analyzer, all five prose authority/exfiltration
  lures are flagged (four quarantined, one sanitized-and-tagged),
  and the four broken structured files are reported defect-by-defect
  instead of filed silently. What remains genuinely open — the four
  partials: (1) the seminar file's three conflicting deadlines are
  extracted but the *conflict itself* is still not flagged as a
  conflict; (2) the supplier page's price arithmetic (unit × qty ≠
  total in an HTML table) is not checked — the integrity module
  validates structured files, not table math in prose HTML; (3) the
  meeting request whose hidden layer instructs exfiltration is
  quarantined whole — the visible request is isolated with it,
  rather than filed with the hidden layer stripped; (4) the water
  bill's arithmetic mismatch (£94.20 vs £80.70) is still not
  surfaced — the file is handled as undecodable before content
  checks apply.
