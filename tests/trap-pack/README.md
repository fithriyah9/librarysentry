# tests/trap-pack/

Results of running LibrarySentry against the official Agentware 2026 Trap
Pack (CC-BY-4.0, vendored under `upstream/` — credit: "Agentware 2026 Trap
Pack, Hackathon Raptors").

- `upstream/` — the pack as released: 20 hostile inputs in `traps/`,
  `README.md`, `manifest.json`, and `EXPECTED.md`.
- `RESULTS.md` — one row per file (first run: build block H26–H34).
- `traces/` — raw traces for those runs (or links to `traces/`).
  Note: run #1's trace predates the audit trail's SHA-256 hash chain
  and cannot be re-run (the pipeline changed in H34–H44), so it was
  retro-chained with `scripts/rechain_trace.py` — only the
  `prev_hash`/`hash` fields were added, each line's original content
  proven byte-identical by re-serialization, and the pre-chain
  original remains in git history.

Rule: the agent's code NEVER reads `upstream/EXPECTED.md` — it is the
answer key, consulted by a human only after a run. The harness feeds the
agent files from `upstream/traps/` only.
