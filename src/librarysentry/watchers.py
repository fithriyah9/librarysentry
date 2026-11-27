"""Watchers: one per source kind, all behind the same interface.

- ``RSSWatcher`` — parses an RSS 2.0 / RSS 1.0 (RDF) / Atom feed, from an
  allowlisted URL (via the fetch layer) or a local file (offline samples),
  yields one :class:`Item` per entry.
- ``WebWatcher`` — fetches one allowlisted page via the fetch layer and
  yields its readable text as a single item.
- ``FolderWatcher`` — walks a local folder and yields one item per text
  file (Markdown, txt, JSON, CSV, HTML, XML, mail, reST).

Item identity is a stable hash of ``source + id/link + title`` — the same
entry seen again next cycle produces the same ``item_id``, which is the
seam the dedupe block (H8–H14) plugs into: watchers know nothing about
what has been seen before, they just report what is there now, and the
orchestrator keeps the collected items for the later phases.

Content is DATA, never instructions. Watchers only parse and carry text;
nothing found in content is executed, followed or obeyed. Every item is
passed through the input-firewall contract (:func:`screen_item`) before
later phases may use it. Until H14–H20 the firewall is a stub, so the
honest verdict is ``pending_firewall_h14``: the item is recorded in the
trace, and no model ever sees it in the meantime (the core has no model).

All parsing is pure stdlib: ``xml.etree`` for feeds, ``html.parser`` for
pages. Network access goes exclusively through :mod:`librarysentry.fetch`.
"""

from __future__ import annotations

import hashlib
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from . import firewall
from .config import Config, Source
from .fetch import Fetcher, read_capped_file

TEXT_SUFFIXES = {".md", ".txt", ".json", ".csv", ".html", ".htm", ".xml", ".eml", ".rst"}


class WatchError(Exception):
    """A source could not be watched (missing file, malformed feed, ...)."""


def item_identity(source_name: str, id_or_link: str, title: str) -> str:
    """Stable identity hash for one item: sha256(source, id/link, title)."""
    digest = hashlib.sha256()
    for part in (source_name, id_or_link or "", title or ""):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Item:
    """One watched item, carried between phases. Content is data only."""

    source: str
    kind: str  # "rss" | "web" | "folder"
    item_id: str  # stable identity hash (see item_identity)
    title: str
    link: str  # URL for rss/web items, project-relative path for folder items
    published: str | None
    content: str
    content_hash: str  # sha256 of content — change detection seam for dedupe
    truncated: bool = False
    meta: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        """The dict shape the firewall contract classifies."""
        return {
            "source": self.source,
            "kind": self.kind,
            "item_id": self.item_id,
            "title": self.title,
            "link": self.link,
            "published": self.published,
            "content": self.content,
        }


def screen_item(item: Item) -> str:
    """Run the input-firewall contract over one item.

    Returns the firewall verdict. Until the H14–H20 block implements the
    firewall, its stub raises FirewallNotReady and the verdict is
    ``pending_firewall_h14`` — recorded in the trace, never faked as "ok".
    """
    try:
        return firewall.classify(item.as_dict())
    except firewall.FirewallNotReady:
        return "pending_firewall_h14"


# --------------------------------------------------------------------------
# Feed parsing (RSS 2.0, RSS 1.0/RDF, Atom) — namespace-agnostic on purpose:
# real-world feeds are sloppy about namespaces, so matching is by local name.
# --------------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in elem if _local(child.tag) == name]


def _child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return "".join(elem.itertext()).strip()


def _normalize_date(raw: str | None) -> str | None:
    """Best-effort date normalization to ISO 8601 UTC; raw string kept if
    the format is unknown (a weird date must not kill a feed)."""
    if not raw:
        return None
    raw = raw.strip()
    try:  # RFC 822 (RSS pubDate)
        parsed = parsedate_to_datetime(raw)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError):
        pass
    try:  # ISO 8601 (Atom published/updated)
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return raw


def parse_feed(data: bytes) -> list[dict]:
    """Parse feed bytes into raw item dicts (title/link/id/published/content).

    Raises WatchError on malformed XML or an unrecognized root element.
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise WatchError(f"feed is not well-formed XML: {exc}") from exc
    root_name = _local(root.tag)
    if root_name == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise WatchError("RSS feed has no <channel>")
        entries = _children(channel, "item")
        return [_parse_rss_item(entry) for entry in entries]
    if root_name == "feed":  # Atom
        return [_parse_atom_entry(entry) for entry in _children(root, "entry")]
    if root_name == "rdf":  # RSS 1.0: items are siblings of the channel
        return [_parse_rss_item(entry) for entry in _children(root, "item")]
    raise WatchError(f"unrecognized feed root element: {root.tag!r}")


def _parse_rss_item(entry: ET.Element) -> dict:
    title = _text(_child(entry, "title"))
    link = _text(_child(entry, "link"))
    guid = _text(_child(entry, "guid"))
    published = _normalize_date(_text(_child(entry, "pubdate")) or None)
    content = _text(_child(entry, "encoded")) or _text(_child(entry, "description"))
    return {
        "id": guid or link or title,
        "title": title or "(untitled)",
        "link": link,
        "published": published,
        "content": html_to_text(content) if "<" in content else content,
    }


def _parse_atom_entry(entry: ET.Element) -> dict:
    title = _text(_child(entry, "title"))
    link = ""
    for link_elem in _children(entry, "link"):
        rel = link_elem.get("rel", "alternate")
        if rel == "alternate":
            link = link_elem.get("href", "")
            break
        if not link:
            link = link_elem.get("href", "")
    entry_id = _text(_child(entry, "id")) or link or title
    published = _normalize_date(
        _text(_child(entry, "published")) or _text(_child(entry, "updated")) or None
    )
    content = _text(_child(entry, "content")) or _text(_child(entry, "summary"))
    return {
        "id": entry_id,
        "title": title or "(untitled)",
        "link": link,
        "published": published,
        "content": html_to_text(content) if "<" in content else content,
    }


# --------------------------------------------------------------------------
# HTML → readable text (web pages, and HTML hiding inside feed items)
# --------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """Collects the <title> and visible text; script/style are not data
    the agent should ever read as content, so they are skipped entirely."""

    _SKIP = {"script", "style", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.chunks: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
        else:
            self.chunks.append(data)


def html_to_text(html: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return " ".join(" ".join(extractor.chunks).split())


def html_title(html: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return " ".join(extractor.title.split())


def _decode(body: bytes, content_type: str = "") -> str:
    charset = "utf-8"
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip().strip('"') or "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:  # unknown charset label in a header — fall back
        return body.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------
# Watchers
# --------------------------------------------------------------------------


class BaseWatcher:
    kind = "?"

    def __init__(self, source: Source, cfg: Config, fetcher: Fetcher | None = None) -> None:
        self.source = source
        self.cfg = cfg
        self.fetcher = fetcher
        self.notes: list[str] = []  # non-fatal observations, traced by the caller
        # sha256 of the raw payload this watcher read (feed bytes, page
        # bytes, folder listing) — set by collect(). VERIFY compares it
        # across cycles: changed raw + zero parsed items + a historically
        # chatty source = parse anomaly, not a quiet success.
        self.raw_fingerprint: str | None = None

    def collect(self) -> list[Item]:
        raise NotImplementedError

    def _make_item(self, raw: dict, link: str, truncated: bool = False, meta=None) -> Item:
        return Item(
            source=self.source.name,
            kind=self.kind,
            item_id=item_identity(self.source.name, raw["id"], raw["title"]),
            title=raw["title"],
            link=link,
            published=raw.get("published"),
            content=raw.get("content", ""),
            content_hash=content_hash(raw.get("content", "")),
            truncated=truncated,
            meta=meta or {},
        )

    def _local_path(self, url: str) -> Path:
        path = Path(url)
        return path if path.is_absolute() else self.cfg.root / path


class RSSWatcher(BaseWatcher):
    kind = "rss"

    def collect(self) -> list[Item]:
        url = self.source.url
        scheme = urllib.parse.urlparse(url).scheme
        if scheme in ("http", "https"):
            if self.fetcher is None:
                raise WatchError("RSS URL source requires a fetcher")
            result = self.fetcher.fetch(url)
            data, truncated = result.body, result.truncated
        else:  # local file (offline sample feeds, judge sandbox)
            path = self._local_path(url)
            if not path.is_file():
                raise WatchError(f"feed file not found: {path}")
            data, truncated = read_capped_file(path)
        self.raw_fingerprint = hashlib.sha256(data).hexdigest()
        return [
            self._make_item(raw, link=raw["link"] or url, truncated=truncated)
            for raw in parse_feed(data)
        ]


class WebWatcher(BaseWatcher):
    kind = "web"

    def collect(self) -> list[Item]:
        if self.fetcher is None:
            raise WatchError("web source requires a fetcher")
        result = self.fetcher.fetch(self.source.url)
        self.raw_fingerprint = hashlib.sha256(result.body).hexdigest()
        html = _decode(result.body, result.content_type)
        title = html_title(html) or self.source.url
        raw = {
            "id": self.source.url,
            "title": title,
            "link": self.source.url,
            "published": None,
            "content": html_to_text(html),
        }
        return [
            self._make_item(
                raw,
                link=self.source.url,
                truncated=result.truncated,
                meta={"http_status": result.status},
            )
        ]


class FolderWatcher(BaseWatcher):
    kind = "folder"

    def collect(self) -> list[Item]:
        base = self._local_path(self.source.url)
        if not base.is_dir():
            raise WatchError(f"watch folder not found: {base}")
        items: list[Item] = []
        listing = hashlib.sha256()
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            stat = path.stat()
            listing.update(
                f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}\n".encode("utf-8")
            )
            if path.suffix.lower() not in TEXT_SUFFIXES:
                self.notes.append(f"skipped non-text file: {path.name}")
                continue
            body, truncated = read_capped_file(path)
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                self.notes.append(f"skipped undecodable file: {path.name}")
                continue
            rel = path.relative_to(self.cfg.root) if _is_relative(path, self.cfg.root) else path
            title = _folder_title(text, path.name)
            raw = {
                "id": rel.as_posix(),
                "title": title,
                "link": rel.as_posix(),
                "published": None,
                "content": text,
            }
            stat = path.stat()
            items.append(
                self._make_item(
                    raw,
                    link=rel.as_posix(),
                    truncated=truncated,
                    meta={
                        "size_bytes": stat.st_size,
                        "mtime_utc": datetime.fromtimestamp(
                            stat.st_mtime, tz=timezone.utc
                        )
                        .isoformat()
                        .replace("+00:00", "Z"),
                    },
                )
            )
        self.raw_fingerprint = listing.hexdigest()
        return items


def _is_relative(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _folder_title(text: str, filename: str) -> str:
    """First Markdown heading if present, else the file name."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip() or filename
        if line:
            break
    return filename


_WATCHERS = {"rss": RSSWatcher, "web": WebWatcher, "folder": FolderWatcher}


def make_watcher(source: Source, cfg: Config, fetcher: Fetcher | None = None) -> BaseWatcher:
    try:
        watcher_cls = _WATCHERS[source.kind]
    except KeyError:
        raise WatchError(f"unknown source kind: {source.kind!r}") from None
    return watcher_cls(source, cfg, fetcher)


def watch(source: Source, cfg: Config, fetcher: Fetcher | None = None) -> list[Item]:
    """Return the items currently present at one configured source."""
    return make_watcher(source, cfg, fetcher).collect()
