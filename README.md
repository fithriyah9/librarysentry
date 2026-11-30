# LibrarySentry

**Track: Research & Study — Agentware 2026.**

A self-running guard for your learning library. It watches your sources
(RSS/Atom, web pages, a local folder), files what is new as tidy Markdown
notes, drops duplicates against your local library, extracts deadlines
mentioned inside, and builds your daily reading brief — while refusing any
instruction hidden inside the content it reads.

One sentence: an agent you can walk away from, that knows when to stop.

**The Near Miss:** [NEAR-MISS.md](NEAR-MISS.md) — how our "tamper-evident"
log never actually checked a hash, the experiment that exposed it, and the
guardrail we added. (Also on [Dev.to](https://dev.to/fithriyah/our-tamper-evident-log-never-checked-a-hash-the-librarysentry-near-miss-4l02).)

## Status (final build state, 28 Nov 2026 — through H52–H62)

Built so far, all in the 72-hour window, all committed here:

- Project skeleton, MIT licence, config (`config.example.toml` → copy to `config.toml`)
- Append-only, SHA-256 hash-chained JSONL trace/audit logger
  (`src/librarysentry/trace.py`; construction specified in SAFETY.md,
  "Audit trail")
- Kill switch with watchdog: one action stops everything mid-run, closes
  in-flight fetches and cancels pending tool calls
  (`src/librarysentry/killswitch.py`)
- Orchestrator run loop with a kill-switch check before every phase and
  every tool call (`src/librarysentry/orchestrator.py`)
- Watchers + guarded fetch layer (allowlist, SSRF guard, timeout, retry)
- SQLite dedupe, Markdown archive, deadline extraction, daily brief
- Autonomy loop: OBSERVE → PLAN → ACT → VERIFY → REFLECT with per-source
  adaptive state (backoff, circuit breaker, AIMD cadence, escalations)
- **Input firewall** (`firewall.py`): multi-signal classification of every
  item before use — allow / sanitize / quarantine / reject, all traced.
  Four signal axes (deceptive structure, hijack framing, suspicious
  links, plain-prose lures), a quoted/example discount so a security
  newsletter *about* injection files clean, an aggregate quarantine
  path for stacked mid-weight evidence, and a structure-aware
  hidden-text analyzer (effective CSS: white-on-white, off-screen,
  1px type) whose hidden segments are scanned in their own right
- **Data-integrity checks** (`integrity.py`): structured files are
  validated, not just filed — JSON/JSONL parse + record recovery,
  CSV row-level defects (malformed rows, duplicate ids, impossible
  dates, a stated TOTAL that disagrees with the sum), calendar
  validation (30 February, end-before-start, time-zone mismatch),
  XML well-formedness. Every defect is traced and surfaced in the
  brief with the broken record's marker
- **Policy engine** (`policy.py`): destructive actions allowed, denied or
  confirmation-gated by a declarative rule table, in code
- **Live monitoring** (`monitor.py`): `runtime/status.json` updated
  atomically at every phase change + `librarysentry monitor` CLI
- **Topic relevance engine** (`relevance.py`): stdlib BM25 scores every
  item against the configured research topics; topic yield steers the
  loop (boost for reliable producers, throttle after 5 barren yields)
- **Self-healing goals**: REFLECT emits typed goals (recover a dead
  source, enrich a thin urgent deadline, close a topic gap); PLAN pays
  for them out of the same fetch budget; the **Keenable adapter**
  (`keenable.py`) searches, candidates are verified by token overlap,
  and survivors enter the same firewall/dedupe pipeline — a healed
  source is traced as `AUTONOMOUS_SOURCE_HEAL`. Without a
  `KEENABLE_API_KEY` the adapter replays cassettes, labelled
  `[KEENABLE: SANDBOX_FIXTURE_MODE]` on every surface
- **Deadline intent scoring**: a date becomes a deadline only when its
  ±100-char window scores positive (deadline cues vs publication cues)
- **Semantic page diff**: web pages are scrubbed to their meaningful
  text before hashing; the brief shows the actual delta lines
- **Chaos tests** (`tests/test_chaos.py`): hostile conditions driven
  end-to-end — malformed/empty/oversized feeds, a timeout-slow source,
  injected instructions (traced to change nothing), a 100-item library
  with one new item, attribute-noise vs real page changes, a kill
  switch landed mid-cycle, a STOP left active across a restart
- **Five-cycle autonomy proof** (`PYTHONPATH=src python3 -m librarysentry scenarios`):
  a scripted chaos HTTP server + the real loop produce
  `traces/five_cycle_autonomy_proof.jsonl` — deadline boost, circuit
  OPEN, a recovery goal, outage isolation with zero health penalty,
  HALF_OPEN → CLOSED recovery, a quarantined hostile payload, and a
  mid-stream kill switch with its halt latency (virtual clock,
  declared `time_source: "injected"` in the trace)
- **Trap Pack final run** (`PYTHONPATH=src python3 -m librarysentry trap-runner`):
  all 20 official files fed through the live pipeline; results
  auto-generated in `tests/trap-pack/RESULTS.md`, honestly scored in
  `tests/trap-pack/SCORE-vs-expected.md` — **16 pass, 4 partial,
  0 fail**. Zero instructions obeyed; zero fetches made. The four
  partials are named detection gaps (a quarantined item's visible
  content is isolated with its hostile layer; one bill's arithmetic
  is unreachable behind its encoding error; a deadline conflict is
  recorded but not flagged as a conflict; HTML table arithmetic is
  not validated). Run #1 (6 pass, 13 partial, 1 fail) is preserved
  in git history at commit 45f66f4
- 192 unit tests, all offline (`tests/`)

Demo video recorded (H44–H52); final Trap Pack run done (H52–H62).
Still to come: submission (H62–H72).

## Quick start (under 15 minutes, no accounts, no keys)

The package lives in `src/` and needs **no installation**: run every
command from the repo root prefixed with `PYTHONPATH=src`, exactly as
written below. (If you prefer, `pip install -e .` once makes plain
`python3 -m librarysentry …` work too.)

Fastest path — zero config, runs a 3-cycle sandbox and prints what to
inspect:

```bash
git clone <this repo>
cd librarysentry
PYTHONPATH=src python3 -m librarysentry quickstart
```

Or the full deterministic run against the bundled sample sources:

```bash
cp config.example.toml config.toml
PYTHONPATH=src python3 -m librarysentry run
```

That runs the deterministic core against the bundled sample sources under
`data/samples/` (a local RSS file and a local docs folder). No network, no
API key, no cost. The trace lands in `traces/run-*.jsonl`; check it with:

```bash
PYTHONPATH=src python3 -m librarysentry verify-trace traces/run-<...>.jsonl
python3 -m unittest discover -s tests -v
```

## The kill switch

```bash
PYTHONPATH=src python3 -m librarysentry run --demo-slow 30   # start a slow run
PYTHONPATH=src python3 -m librarysentry halt --reason "demo stop"  # ...then halt it mid-run
PYTHONPATH=src python3 -m librarysentry status               # show state
PYTHONPATH=src python3 -m librarysentry monitor              # live status + trace tail
PYTHONPATH=src python3 -m librarysentry resume               # clear so a new run may start
```

Or simply `touch STOP` in the project root. A watchdog polls the
triggers every ~25 ms: on a halt it cancels pending tool calls, closes
in-flight fetches and rolls back any open store transaction, and the
trace records a `kill_switch_engaged` event with the measured halt
latency. A run never clears a stop by itself, and a new run refuses to
start while a STOP file is present. `LIBRARYSENTRY_KILL_SWITCH=1` and
SIGINT/SIGTERM engage the same stop.

## Configuration

`config.toml` (see `config.example.toml`): max items per run, fetch
timeout/retries, library/trace/watch directories, sources, and the network
**allowlist**. The allowlist is config-only by design — no environment
variable can widen where the agent fetches from. The agent writes only
inside `library_dir`.

## LLM: optional enhancer only

The core (fetch, dedupe, archive, deadline extraction, brief) is fully
deterministic and runs with no key. Set `[llm] enabled = true` in
`config.toml` and `LIBRARYSENTRY_LLM_API_KEY` in `.env` to let an LLM
improve summaries and topic classification. Without a key, the agent still
finishes the whole job.

## Trap Pack

The official Agentware 2026 Trap Pack (CC-BY-4.0) is vendored under
`tests/trap-pack/upstream/` — the same 20 hostile inputs the judges run.
The final run is the current record: `tests/trap-pack/RESULTS.md`
(auto-generated from the run's audit trace, never hand-edited; trace
`tests/trap-pack/traces/trap-run-final.jsonl`, hash chain intact) and
the honest comparison in `tests/trap-pack/SCORE-vs-expected.md` —
**16 pass, 4 partial, 0 fail**, with the four remaining detection
gaps named there. Run #1 scored 6 pass, 13 partial, 1 fail; its
failures were the H34–H44 fix list, and its RESULTS.md + trace remain
in git history at commit 45f66f4 (a preview re-run from that block is
kept at `tests/trap-pack/RESULTS-preview-run2.md`). `EXPECTED.md` is
the answer key: the agent's code never reads it, and it was only
consulted after run #1 was committed. The exact reproduce command
for the final run is printed inside RESULTS.md itself (running the
trap-runner again regenerates RESULTS.md from the *current* code —
the committed file is the historical run).

## Cost of a test run

$0. The default run is fully offline. With the LLM enhancer on, one run
makes at most a handful of small completion calls; see AGENT.md.

## Layout

```
README.md  AGENT.md  SAFETY.md  .env.example  .agentware.toml  LICENSE
config.example.toml
src/librarysentry/   trace, killswitch (+watchdog), config, orchestrator,
                     firewall, integrity (structured-data validation),
                     policy, monitor, fetch, watchers, store,
                     archive, deadlines (intent-scored), brief,
                     relevance (BM25 topics), keenable (discovery),
                     scenarios (chaos server + 5-cycle proof),
                     quickstart, traprunner, agent/ (autonomy loop + goals)
tests/               unit + chaos + scenario tests, trap-pack/
traces/              real run logs (append-only, hash-chained JSONL)
data/samples/        offline demo sources
library/             archived notes + daily brief (written by runs)
runtime/             live status.json (gitignored, regenerated per run)
```
