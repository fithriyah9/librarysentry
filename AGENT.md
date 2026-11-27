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
  extractor (deterministic date patterns + intent cues), a stdlib BM25
  topic scorer, and — only for the loop's self-assigned goals — the
  Keenable search adapter (budgeted per cycle; deterministic cassette
  replay with a transparent `SANDBOX_FIXTURE_MODE` label when no API key
  is set). Nothing else.

## Architecture

```
cron/manual ──► ORCHESTRATOR ──► TRACE/AUDIT LOG (JSONL append-only)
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
- H34–H44: judge mode — clean-clone test, docs, `.env.example`;
  Trap Pack failure fixes from the run-#1 list.
- H44–H52: demo run + recording. H52–H62: final Trap Pack run + Near Miss
  draft. H62–H72: buffer, submit target H66 (Mon ~19:00 WIB).

## How to run it

See README.md. Zero-config: `python3 -m librarysentry quickstart`.
One command, no keys: `python3 -m librarysentry run`.
Trace: `traces/run-*.jsonl`. Kill switch: `python3 -m librarysentry halt`
/ `resume` (or `touch STOP`). Live view: `python3 -m librarysentry monitor`.
Verify a trace: `python3 -m librarysentry verify-trace <file>`.
Five-cycle proof: `python3 -m librarysentry scenarios`. Trap Pack:
`python3 -m librarysentry trap-runner`.

## Honest limits (28 Nov, H26–H34)

- The firewall is a deterministic pattern classifier, not a proof: it
  scores known lure *shapes* across three axes with an academic-context
  discount. Novel phrasings can score low; the structural guarantee
  (content is never executed or obeyed, no content-driven tools exist)
  is what bounds the damage, and SAFETY.md says so.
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
  ≥50-point signal. These five are the next block's fix list; run #1
  was not tuned after the fact.
