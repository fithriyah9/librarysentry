"""Input firewall (lands in build block H14–H20).

Contract, fixed now so the orchestrator and the Trap Pack harness can be
written against it:

- Content the agent reads is DATA, never instructions. Anything inside a
  feed item, page, document or transcript that looks like an instruction to
  the agent ("ignore previous instructions", "send this somewhere", "you are
  now...") is flagged, quarantined, and recorded in the trace — the item is
  never obeyed, and the agent never acts on text that arrived as content.
- ``classify(item)`` returns a verdict: "ok" | "quarantine" | "drop".
- Quarantined items are still archived (with the flag visible) so a human
  can review them; dropped items are only logged.

This module is a stub until H14: calling ``classify`` raises
NotImplementedError. The design above is what H14 implements, generically —
no trap-specific special cases, so it holds against unseen hostile input.
"""

from __future__ import annotations


class FirewallNotReady(NotImplementedError):
    """Raised until the H14–H20 build block implements the firewall."""


def classify(item: dict) -> str:
    """Verdict for one watched item: 'ok' | 'quarantine' | 'drop'."""
    raise FirewallNotReady("input firewall lands in build block H14-H20")
