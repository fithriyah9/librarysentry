"""Watchers (land in build block H2–H8).

One watcher per source kind, all behind the same interface:

- ``RSSWatcher`` — parses an RSS/Atom feed (local file or allowlisted URL),
  yields new items with title, link, published date and content.
- ``WebWatcher`` — fetches one allowlisted page (timeout + retry/backoff),
  yields its content as an item.
- ``FolderWatcher`` — lists new/changed files under ``watch_dir`` and
  yields one item per file.

Every watcher obeys the same rules: never fetch a host outside the
allowlist, never execute anything from content, and stop cleanly when the
kill switch engages. This module is a stub until H2; calling any watcher
raises NotImplementedError.
"""

from __future__ import annotations


class WatchersNotReady(NotImplementedError):
    """Raised until the H2–H8 build block implements the watchers."""


def watch(source: dict, cfg) -> list[dict]:
    """Return new items for one configured source."""
    raise WatchersNotReady("watchers land in build block H2-H8")
