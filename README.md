# LibrarySentry

**Track: Research & Study — Agentware 2026.**

A self-running guard for your learning library. It watches your sources
(RSS/Atom, web pages, a local folder), files what is new as tidy Markdown
notes, drops duplicates against your local library, extracts deadlines
mentioned inside, and builds your daily reading brief — while refusing any
instruction hidden inside the content it reads.

One sentence: an agent you can walk away from, that knows when to stop.

## Status (build block H0–H2, 28 Nov 2026 ~01:00–03:00 WIB)

Built so far, all in the 72-hour window, all committed here:

- Project skeleton, MIT licence, config (`config.example.toml` → copy to `config.toml`)
- Append-only JSONL trace/audit logger (`src/librarysentry/trace.py`)
- Core kill switch: one action stops everything mid-run and cancels pending
  tool calls (`src/librarysentry/killswitch.py`)
- Orchestrator run loop with a kill-switch check before every phase and
  every tool call (`src/librarysentry/orchestrator.py`)
- Unit tests for the logger and the kill switch (`tests/`)

Still to come (see the plan in the repo history / AGENT.md): watchers
(H2–H8), dedupe + archive + deadline extraction + brief builder (H8–H14),
input firewall + policy engine (H14–H20), live monitoring dashboard,
Trap Pack run #1 (H26–H34), demo video.

## Quick start (under 15 minutes, no accounts, no keys)

```bash
git clone <this repo>
cd librarysentry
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
python3 -m librarysentry stop --reason "demo stop"   # ...then stop it mid-run
python3 -m librarysentry status                # show state
python3 -m librarysentry stop --clear           # clear so a new run may start
```

Or simply `touch STOP` in the project root: a running agent notices it on
its next check and stops cleanly, cancelling pending tool calls instead of
finishing them. A run never clears a stop by itself, and a new run refuses
to start while a STOP file is present.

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
Results go in `tests/trap-pack/RESULTS.md` (first run: build block H26–H34).
`EXPECTED.md` is the answer key: the agent's code never reads it, and it is
only consulted by a human after a run.

## Cost of a test run

$0. The default run is fully offline. With the LLM enhancer on, one run
makes at most a handful of small completion calls; see AGENT.md.

## Layout

```
README.md  AGENT.md  SAFETY.md  .env.example  .agentware.toml  LICENSE
config.example.toml
src/librarysentry/   trace, killswitch, config, orchestrator, firewall (H14), watchers (H2)
tests/               unit tests + trap-pack/
traces/              real run logs (append-only JSONL)
data/samples/        offline demo sources
library/             archived notes + daily brief (written by runs)
```
