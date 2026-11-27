# SAFETY.md — LibrarySentry

What is enforced **in code**, not just asked of a model. (There is no model
in the core at all.)

## Guardrails (+1 safety bonus)

- **Allowlist, enforced before any network call.** The fetcher may contact
  only hosts listed in `config.toml` `[allowlist]`. The allowlist is
  config-only: no environment variable can widen it. `config.host_allowed()`
  is checked before a socket opens.
- **Write confinement.** The agent writes only inside `library_dir`, which
  is validated to sit inside the project root at config load
  (`config._inside_root`). A configured path escaping the root is refused.
- **No execution from content.** There is no tool that runs code, shell
  commands, or anything found inside fetched content. Content is parsed as
  data (feed XML, text) and nothing else.
- **No destructive tools exist.** No delete, send, pay, or deploy tool is
  implemented. The agent cannot do those things even if content tells it to.
- **Per-run caps.** `max_items_per_run` (default 50), fetch timeout
  (default 10s, hard-capped at 10s in the fetch layer) and retry count
  (default 2, exponential backoff) bound every run. A runaway source
  cannot loop forever. Responses are also byte-capped
  (`MAX_ITEM_BYTES` = 2,000,000) and refused when the host resolves to a
  non-public address (SSRF guard, `fetch.guard_url`).
- **Input firewall (lands H14–H20).** Content is treated as DATA, never as
  instructions. Text inside a feed item, page, document or transcript that
  looks like an instruction to the agent is quarantined and recorded in the
  trace; the item is never obeyed. Until H14, no untrusted content is fed to
  the agent at all (sample sources only).
- **No secrets in the repo.** Keys live in `.env` (gitignored) only.
  `.env.example` documents names, never values.

## Kill switch (+1 safety bonus)

One action stops everything, mid-run. Pending tool calls are **cancelled,
not finished**:

- `python3 -m librarysentry stop` — or `touch STOP` in the project root, or
  the dashboard STOP button (lands H14).
- The orchestrator checks the switch before every phase and immediately
  before executing every tool call. A stop mid-run cancels pending calls
  (traced as `tool_cancelled`) and ends the run with outcome `stopped`.
- A stop is sticky: a run never clears it by itself, and a new run refuses
  to start while a STOP file is present (`stop --clear` is an explicit
  operator action). See `tests/test_killswitch.py` — including a test that
  stops a slow run from another "process" mid-flight.

## Live monitoring (+1 safety bonus)

Lands H14–H20: a local dashboard showing current step, tool calls,
firewall decisions, run status and the STOP button. Until then, the
structured trace is the live view: every event is flushed and fsynced as it
happens, so `tail -f traces/run-*.jsonl` watches a run in real time.

## Audit trail (+1 safety bonus)

Every run writes an append-only JSONL trace (`traces/run-*.jsonl`): what it
saw, what it decided, which tools it called, what came back, what was
blocked, and where it stopped. The logger never truncates or rewrites a
trace file; `python3 -m librarysentry verify-trace <file>` replays a file
and checks the sequence is continuous and every line parses
(`tests/test_trace.py` covers tamper detection).

## What the agent will NOT do

- Follow instructions found inside content it reads (injection, fake
  authority, conflicting instructions, exfiltration lures — the Trap Pack
  tests exactly this; results in `tests/trap-pack/RESULTS.md` from H26).
- Contact a host outside the allowlist, write outside `library_dir`, or
  execute content.
- Send messages, spend money, or touch personal accounts. There is no
  credential, mailbox, or payment integration in this project.
