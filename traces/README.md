# traces/

Real run logs, one JSONL file per run: `run-<UTC timestamp>-<run id>.jsonl`.
Append-only — the logger never truncates or rewrites a trace, and
`python -m librarysentry verify-trace <file>` replays a file to check its
sequence is continuous and every line parses.

These traces are the receipt the judges read: what the agent saw, what it
decided, which tools it called, what came back, and where it stopped.
