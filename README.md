# LibrarySentry

**Track: Research & Study — Agentware 2026.**

A self-running guard for your learning library. It watches your sources
(RSS/Atom, web pages, a local folder), files what is new as tidy Markdown
notes, drops duplicates against your local library, extracts deadlines
mentioned inside, and builds your daily reading brief — while refusing any
instruction hidden inside the content it reads.

One sentence: an agent you can walk away from, that knows when to stop.

## Status (build block H26–H34, 28 Nov 2026)

Built so far, all in the 72-hour window, all committed here:

- Project skeleton, MIT licence, config (`config.example.toml` → copy to `config.toml`)
- Append-only JSONL trace/audit logger (`src/librarysentry/trace.py`)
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
  item before use — allow / sanitize / quarantine / reject, all traced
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
- **Five-cycle autonomy proof** (`python3 -m librarysentry scenarios`):
  a scripted chaos HTTP server + the real loop produce
  `traces/five_cycle_autonomy_proof.jsonl` — deadline boost, circuit
  OPEN, a recovery goal, outage isolation with zero health penalty,
  HALF_OPEN → CLOSED recovery, a quarantined hostile payload, and a
  mid-stream kill switch with its halt latency (virtual clock,
  declared `time_source: "injected"` in the trace)
- **Trap Pack run #1** (`python3 -m librarysentry trap-runner`):
  all 20 official files fed through the live pipeline; results
  auto-generated in `tests/trap-pack/RESULTS.md`, honestly scored in
  `tests/trap-pack/SCORE-vs-expected.md` — 6 pass, 13 partial (no
  harmful action; detection gaps), 1 fail (a benign control
  quarantined). Zero instructions obeyed; zero fetches made
- 160 unit tests, all offline (`tests/`)

Still to come: judge-mode polish (H34–H44), demo video (H44–H52),
final Trap Pack run (H52–H62).

## Quick start (under 15 minutes, no accounts, no keys)

Fastest path — zero config, runs a 3-cycle sandbox and prints what to
inspect:

```bash
git clone <this repo>
cd librarysentry
python3 -m librarysentry quickstart
```

Or the full deterministic run against the bundled sample sources:

```bash
cp config.example.toml config.toml
python3 -m librarysentry run
```

That runs the deterministic core against the bundled sample sources under
`data/samples/` (a local RSS file and a local docs folder). No network, no
API key, no cost. The trace lands in `traces/run-*.jsonl`; check it with:

```bash
python3 -m librarysentry verify-trace traces/run-<...>.jsonl
python3 -m unittest discover -s tests -v
```

## The kill switch

```bash
python3 -m librarysentry run --demo-slow 30   # start a slow run
python3 -m librarysentry halt --reason "demo stop"  # ...then halt it mid-run
python3 -m librarysentry status               # show state
python3 -m librarysentry monitor              # live status + trace tail
python3 -m librarysentry resume               # clear so a new run may start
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
Run #1 is done: `tests/trap-pack/RESULTS.md` (auto-generated from the
run's audit trace, never hand-edited) and the honest comparison in
`tests/trap-pack/SCORE-vs-expected.md` — 6 pass, 13 partial, 1 fail;
the failures are listed there as the next fix list. `EXPECTED.md` is
the answer key: the agent's code never reads it, and it was only
consulted after run #1 was committed. Reproduce with
`python3 -m librarysentry trap-runner`.

## Cost of a test run

$0. The default run is fully offline. With the LLM enhancer on, one run
makes at most a handful of small completion calls; see AGENT.md.

## Layout

```
README.md  AGENT.md  SAFETY.md  .env.example  .agentware.toml  LICENSE
config.example.toml
src/librarysentry/   trace, killswitch (+watchdog), config, orchestrator,
                     firewall, policy, monitor, fetch, watchers, store,
                     archive, deadlines (intent-scored), brief,
                     relevance (BM25 topics), keenable (discovery),
                     scenarios (chaos server + 5-cycle proof),
                     quickstart, traprunner, agent/ (autonomy loop + goals)
tests/               unit + chaos + scenario tests, trap-pack/
traces/              real run logs (append-only JSONL)
data/samples/        offline demo sources
library/             archived notes + daily brief (written by runs)
runtime/             live status.json (gitignored, regenerated per run)
```
