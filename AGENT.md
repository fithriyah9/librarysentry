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
  extractor (deterministic date patterns). Nothing else.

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
- H20–H26: chaos tests (broken feeds, timeouts, conflicting instructions,
  mass duplicates), clean-stop behaviour.
- H26–H34: Trap Pack run #1, fix top failures, commit results.
- H34–H44: judge mode — clean-clone test, docs, `.env.example`.
- H44–H52: demo run + recording. H52–H62: final Trap Pack run + Near Miss
  draft. H62–H72: buffer, submit target H66 (Mon ~19:00 WIB).

## How to run it

See README.md. One command, no keys: `python3 -m librarysentry run`.
Trace: `traces/run-*.jsonl`. Kill switch: `python3 -m librarysentry halt`
/ `resume` (or `touch STOP`). Live view: `python3 -m librarysentry monitor`.
Verify a trace: `python3 -m librarysentry verify-trace <file>`.

## Honest limits (28 Nov, H14–H20)

- The firewall is a deterministic pattern classifier, not a proof: it
  scores known lure *shapes* across three axes with an academic-context
  discount. Novel phrasings can score low; the structural guarantee
  (content is never executed or obeyed, no content-driven tools exist)
  is what bounds the damage, and SAFETY.md says so.
- The fetch connection is not pinned to the SSRF-validated address;
  the DNS-rebinding window is documented precisely in SAFETY.md.
- A `connect()` already blocked in the OS when a halt lands is bounded
  by the 10 s fetch timeout, not recalled instantly (SAFETY.md).
- Trap Pack run #1 is scheduled for H26; no trap results exist yet.
