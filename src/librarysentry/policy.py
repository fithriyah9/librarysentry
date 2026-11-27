"""Policy engine: destructive or irreversible actions are decided BY CODE.

The firewall judges content; this module judges the agent's own actions.
Every action that could destroy, overwrite, or reach outside the agent's
narrow remit is evaluated against a small declarative rule table before
it happens:

- ``allow`` — proceed.
- ``deny``  — never proceed (the capability does not exist, the target is
              outside the confinement, or a hard cap is already spent).
- ``gate``  — proceed ONLY with explicit operator confirmation. An
              unattended run has no operator to ask, so a gated action
              is skipped and traced, never silently forced through.

Rules are data (the table below) plus a named check each; ``evaluate``
walks the rules for the requested action in order and the first
non-allow verdict wins. Every evaluation the orchestrator performs is
traced with the rule that decided it, so the audit trail shows not just
what the agent did but what it refused or deferred, and why.

Currently wired into the run loop:

- ``write_note`` in the FILE phase — overwriting a note whose bytes no
  longer hash to the value the store recorded when the agent wrote them
  is GATED: the file changed outside the agent (a human edit, another
  tool), and clobbering it would be irreversible.
- ``file_item`` in the FILE phase — filing stops at the per-run cap.

The fetch layer enforces the same table's ``fetch`` rule inline (host
allowlist) before any socket opens; ``delete`` and ``execute`` actions
have no implementing tool at all, and the table says why they are denied
if anything ever asks.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class PolicyDecision:
    verdict: str  # "allow" | "deny" | "gate"
    rule: str
    reason: str

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "rule": self.rule, "reason": self.reason}


# ---------------------------------------------------------------------------
# Checks. Each takes the evaluation context and returns a PolicyDecision,
# or None to pass to the next rule. Context keys are documented per action
# in RULES below.
# ---------------------------------------------------------------------------

def _check_no_capability(ctx: dict) -> PolicyDecision:
    return PolicyDecision(
        "deny", "no_capability",
        "this action has no implementing tool in the agent by design",
    )


def _check_allowlist(ctx: dict) -> PolicyDecision | None:
    host = str(ctx.get("host", "")).lower()
    allowed = [str(h).lower() for h in ctx.get("allowlist_hosts", [])]
    if host not in allowed:
        return PolicyDecision(
            "deny", "allowlist",
            f"host {host!r} is not on the config allowlist",
        )
    return None


def _check_confinement(ctx: dict) -> PolicyDecision | None:
    root = Path(ctx["library_dir"]).resolve()
    target = Path(ctx["target"]).resolve()
    if target != root and root not in target.parents:
        return PolicyDecision(
            "deny", "write_confinement",
            f"target {target} is outside the library directory {root}",
        )
    return None


def _check_external_modification(ctx: dict) -> PolicyDecision | None:
    if not ctx.get("exists"):
        return None
    recorded = ctx.get("recorded_note_sha256")
    if recorded is None:
        return PolicyDecision(
            "gate", "note_unverifiable",
            "a file already exists at the note path but the agent has no "
            "record of writing it; refusing to overwrite an unknown file "
            "without operator confirmation",
        )
    disk = ctx.get("disk_note_sha256")
    if disk is not None and disk != recorded:
        return PolicyDecision(
            "gate", "note_externally_modified",
            "the note on disk was changed outside the agent (its bytes "
            f"hash {disk[:12]}… != the hash recorded when the agent "
            f"wrote it, {recorded[:12]}…); overwriting would destroy "
            "that edit, so an operator must confirm — unattended runs "
            "skip the overwrite",
        )
    return None


def _check_already_filed(ctx: dict) -> PolicyDecision | None:
    if ctx.get("exists") and ctx.get("disk_content_hash") == ctx.get("new_content_hash"):
        return PolicyDecision(
            "deny", "already_filed",
            "the note on disk already holds exactly this content; "
            "rewriting it would be a no-op",
        )
    return None


def _check_per_run_cap(ctx: dict) -> PolicyDecision | None:
    filed = int(ctx.get("filed_so_far", 0))
    cap = int(ctx.get("cap", 0))
    if cap > 0 and filed >= cap:
        return PolicyDecision(
            "deny", "per_run_cap",
            f"per-run filing cap reached ({filed}/{cap}); further items "
            "are left for the next run",
        )
    return None


# ---------------------------------------------------------------------------
# The declarative rule table: action -> ordered checks + context contract.
# ---------------------------------------------------------------------------

RULES: dict[str, dict] = {
    "fetch": {
        "description": "open a network connection to a host",
        "context": "host, allowlist_hosts",
        "checks": [_check_allowlist],
    },
    "write_note": {
        "description": "write or overwrite an archived note",
        "context": "library_dir, target, exists, disk_content_hash "
                   "(front matter), new_content_hash, disk_note_sha256 "
                   "(bytes on disk), recorded_note_sha256 (bytes as the "
                   "agent last wrote them)",
        "checks": [_check_confinement, _check_already_filed,
                   _check_external_modification],
    },
    "file_item": {
        "description": "file one more item in this run",
        "context": "filed_so_far, cap",
        "checks": [_check_per_run_cap],
    },
    "delete": {
        "description": "delete any file",
        "context": "(none)",
        "checks": [_check_no_capability],
    },
    "execute": {
        "description": "execute code or a command from content",
        "context": "(none)",
        "checks": [_check_no_capability],
    },
}


def evaluate(action: str, context: dict | None = None) -> PolicyDecision:
    """Decide one action. Unknown actions are denied by default."""
    context = context or {}
    entry = RULES.get(action)
    if entry is None:
        return PolicyDecision(
            "deny", "unknown_action",
            f"no policy rule exists for action {action!r}; denied by default",
        )
    for check in entry["checks"]:
        decision = check(context)
        if decision is not None:
            return decision
    return PolicyDecision(
        "allow", "default_allow",
        f"no rule objected to {action}",
    )
