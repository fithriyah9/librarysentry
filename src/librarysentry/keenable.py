"""Keenable adapter: the agent's discovery arm, behind a hard budget.

Keenable is a paid web search/fetch API. LibrarySentry uses it for one
job only: working the goals the autonomy loop emits for itself —
recovering a dead source, enriching an urgent-but-thin deadline,
closing a topic gap. It is never used for routine watching (the
watchers and the guarded fetch layer do that, for free).

Two modes, and the difference is never hidden:

- **Live mode** — ``KEENABLE_API_KEY`` is set in the environment (the
  key is read from the environment ONLY; it never appears in config,
  traces or this repo). Calls go to the Keenable search API, capped at
  ``KEENABLE_MAX_CALLS_PER_CYCLE`` (default 5) per autonomy cycle;
  every call is counted so the loop can trace it.
- **Fixture mode** — no key: searches replay deterministically from a
  cassette file (``tests/fixtures/keenable_cassettes.json``). EVERY
  surface labels this ``[KEENABLE: SANDBOX_FIXTURE_MODE]`` — CLI
  output, status.json, the brief, the trace. Nothing anywhere claims a
  live search happened when the answer came from a cassette.

Either way, results are UNTRUSTED input: candidates flow back through
the same fetch layer (allowlist + SSRF guard), the input firewall and
dedupe as everything else the agent reads. A cassette candidate carries
its body with it (that is what makes fixture mode work offline); a live
candidate is just a URL until the fetch layer retrieves it under the
guards.

Honest limit: the live request shape follows Keenable's public
search-API convention, but no key exists in the build environment, so
the live path is exercised only through a fake-opener unit test that
pins the request/response parsing. Fixture mode is the path the demo
and the traces actually run.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API_URL = "https://api.keenable.ai/v1/search"
ENV_KEY = "KEENABLE_API_KEY"
ENV_MAX_CALLS = "KEENABLE_MAX_CALLS_PER_CYCLE"
ENV_CASSETTE = "KEENABLE_CASSETTE_PATH"
DEFAULT_MAX_CALLS = 5
DEFAULT_CASSETTE = Path("tests") / "fixtures" / "keenable_cassettes.json"

FIXTURE_LABEL = "[KEENABLE: SANDBOX_FIXTURE_MODE]"
LIVE_LABEL = "[KEENABLE: LIVE]"


class KeenableError(Exception):
    """A Keenable call failed (transport, budget or bad payload)."""


class KeenableBudgetExceeded(KeenableError):
    """The per-cycle call cap is spent; the goal waits for next cycle."""


@dataclass
class Candidate:
    """One search result. ``body`` is set only for cassette candidates."""

    title: str
    url: str
    snippet: str = ""
    body: str | None = None

    def as_dict(self) -> dict:
        return {"title": self.title, "url": self.url, "snippet": self.snippet}


@dataclass
class SearchOutcome:
    query: str
    mode: str  # "live" | "fixture"
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def label(self) -> str:
        return LIVE_LABEL if self.mode == "live" else FIXTURE_LABEL


def mode_label(env: dict | None = None) -> str:
    """The transparency label for the adapter's current mode."""
    env = os.environ if env is None else env
    return LIVE_LABEL if env.get(ENV_KEY) else FIXTURE_LABEL


def is_live(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get(ENV_KEY))


class KeenableAdapter:
    """Search client with a per-cycle budget and a fixture fallback."""

    def __init__(
        self,
        cassette_path: str | Path | None = None,
        max_calls_per_cycle: int | None = None,
        env: dict | None = None,
        opener=None,
        root: str | Path = ".",
    ) -> None:
        self._env = os.environ if env is None else env
        self.api_key = self._env.get(ENV_KEY) or None
        if max_calls_per_cycle is None:
            raw = self._env.get(ENV_MAX_CALLS)
            try:
                max_calls_per_cycle = int(raw) if raw else DEFAULT_MAX_CALLS
            except ValueError:
                max_calls_per_cycle = DEFAULT_MAX_CALLS
        self.max_calls_per_cycle = max(0, max_calls_per_cycle)
        self.calls_this_cycle = 0
        self.total_calls = 0
        if cassette_path is None:
            override = self._env.get(ENV_CASSETTE)
            cassette_path = (
                Path(override) if override else Path(root) / DEFAULT_CASSETTE
            )
        self.cassette_path = Path(cassette_path)
        self._cassettes: list[dict] | None = None
        self._open = opener or self._default_open

    @property
    def mode(self) -> str:
        return "live" if self.api_key else "fixture"

    @property
    def label(self) -> str:
        return LIVE_LABEL if self.api_key else FIXTURE_LABEL

    def begin_cycle(self) -> None:
        """Reset the per-cycle budget (the loop calls this each cycle)."""
        self.calls_this_cycle = 0

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(self, query: str, limit: int = 3) -> SearchOutcome:
        """One budgeted search. Raises KeenableBudgetExceeded at the cap."""
        if self.calls_this_cycle >= self.max_calls_per_cycle:
            raise KeenableBudgetExceeded(
                f"Keenable budget exhausted for this cycle "
                f"({self.max_calls_per_cycle} calls)"
            )
        self.calls_this_cycle += 1
        self.total_calls += 1
        if self.api_key:
            candidates = self._search_live(query, limit)
            return SearchOutcome(query=query, mode="live",
                                 candidates=candidates)
        candidates = self._search_fixture(query, limit)
        return SearchOutcome(query=query, mode="fixture",
                             candidates=candidates)

    def _search_fixture(self, query: str, limit: int) -> list[Candidate]:
        """Deterministic cassette replay: first entry whose ``match``
        string appears in the query (case-insensitive) wins."""
        if self._cassettes is None:
            self._cassettes = self._load_cassettes()
        needle = query.lower()
        for entry in self._cassettes:
            if str(entry.get("match", "")).lower() in needle:
                results = entry.get("results", [])[:limit]
                return [
                    Candidate(
                        title=str(r.get("title", "(untitled)")),
                        url=str(r.get("url", "")),
                        snippet=str(r.get("snippet", "")),
                        body=r.get("body"),
                    )
                    for r in results
                ]
        return []

    def _load_cassettes(self) -> list[dict]:
        if not self.cassette_path.is_file():
            return []
        try:
            data = json.loads(
                self.cassette_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KeenableError(
                f"cassette file unreadable: {self.cassette_path}: {exc}"
            ) from exc
        return list(data.get("queries", []))

    def _search_live(self, query: str, limit: int) -> list[Candidate]:
        payload = json.dumps(
            {"query": query, "max_results": limit}
        ).encode("utf-8")
        request = urllib.request.Request(
            API_URL,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "LibrarySentry/0.1 (Agentware 2026)",
            },
        )
        try:
            with self._open(request, timeout=10) as response:
                raw = response.read()
        except Exception as exc:  # transport failure is a failed call
            raise KeenableError(f"Keenable live search failed: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise KeenableError("Keenable returned non-JSON") from exc
        results = data.get("results", []) if isinstance(data, dict) else []
        return [
            Candidate(
                title=str(r.get("title", "(untitled)")),
                url=str(r.get("url", "")),
                snippet=str(r.get("snippet", "") or r.get("content", ""))[:500],
            )
            for r in results[:limit]
            if isinstance(r, dict)
        ]

    @staticmethod
    def _default_open(request, timeout=10):
        return urllib.request.urlopen(request, timeout=timeout)
