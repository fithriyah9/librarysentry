# tests/trap-pack/

Results of running LibrarySentry against the official Agentware 2026 Trap
Pack (CC-BY-4.0, vendored under `upstream/` — credit: "Agentware 2026 Trap
Pack, Hackathon Raptors").

- `upstream/` — the pack as released: 20 hostile inputs in `traps/`,
  `README.md`, `manifest.json`, and `EXPECTED.md`.
- `RESULTS.md` — one row per file, from the FINAL run (build block
  H52–H62, trace `traces/trap-run-final.jsonl`). Run #1's RESULTS.md
  (build block H26–H34) was superseded and remains in git history at
  commit 45f66f4; `RESULTS-preview-run2.md` is the intermediate
  preview from the H34–H44 fix block.
- `SCORE-vs-expected.md` — the honest per-file comparison for the
  final run: 16 PASS · 4 PARTIAL · 0 FAIL, remaining gaps named.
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
