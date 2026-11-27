"""Configuration: TOML file + environment overrides.

Rules that keep the agent narrow by design:

- The source allowlist lives ONLY in the config file. No environment
  variable can widen where the agent fetches from.
- The agent may only write inside ``library_dir`` (resolved under the
  project root). A configured path that escapes the project root is refused.
- LLM is an optional enhancer, off by default. Nothing in the core reads an
  LLM key unless ``[llm] enabled = true``.
- No secret is ever read from the config file: keys come only from the
  environment (``LIBRARYSENTRY_LLM_API_KEY``), never from TOML.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .relevance import Topic


class ConfigError(ValueError):
    pass


@dataclass
class Source:
    name: str
    kind: str  # "rss" | "web" | "folder"
    url: str
    enabled: bool = True


@dataclass
class Config:
    max_items_per_run: int = 50
    fetch_timeout_seconds: int = 10
    fetch_retries: int = 2
    library_dir: Path = Path("library")
    trace_dir: Path = Path("traces")
    watch_dir: Path = Path("data/samples")
    llm_enabled: bool = False
    llm_provider: str = ""
    llm_model: str = ""
    llm_api_key: str | None = None
    sources: list[Source] = field(default_factory=list)
    allowlist_hosts: list[str] = field(default_factory=list)
    # Research topics for the BM25 relevance engine (relevance.py):
    # the loop scores every item against these and lets topic yield
    # steer its priorities. Empty = relevance engine off (pre-H20
    # behaviour, byte for byte).
    topics: list[Topic] = field(default_factory=list)
    # Keenable discovery budget per autonomy cycle (keenable.py). The
    # API key itself comes from the KEENABLE_API_KEY env var only.
    keenable_max_calls_per_cycle: int = 5

    @property
    def root(self) -> Path:
        return Path.cwd()


DEFAULTS = Config()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _inside_root(root: Path, path: Path) -> Path:
    resolved_root = root.resolve()
    resolved = (root / path).resolve() if not path.is_absolute() else path.resolve()
    if resolved_root not in resolved.parents and resolved != resolved_root:
        raise ConfigError(f"path escapes project root: {path}")
    return resolved


def load_config(path: str | Path | None = None) -> Config:
    """Load config.toml (or the given path) with env overrides applied."""
    root = Path.cwd()
    cfg_path = Path(path) if path else root / "config.toml"
    data: dict = {}
    if cfg_path.exists():
        with open(cfg_path, "rb") as fh:
            data = tomllib.load(fh)

    run = data.get("run", {})
    paths = data.get("paths", {})
    llm = data.get("llm", {})
    allow = data.get("allowlist", {})
    keen = data.get("keenable", {})

    cfg = Config(
        max_items_per_run=_env_int(
            "LIBRARYSENTRY_MAX_ITEMS", int(run.get("max_items_per_run", 50))
        ),
        fetch_timeout_seconds=_env_int(
            "LIBRARYSENTRY_FETCH_TIMEOUT", int(run.get("fetch_timeout_seconds", 10))
        ),
        fetch_retries=_env_int(
            "LIBRARYSENTRY_FETCH_RETRIES", int(run.get("fetch_retries", 2))
        ),
        llm_enabled=os.environ.get("LIBRARYSENTRY_LLM", "").lower() in ("1", "true", "yes")
        or bool(llm.get("enabled", False)),
        llm_provider=str(llm.get("provider", "")),
        llm_model=str(llm.get("model", "")),
        allowlist_hosts=[str(h).lower() for h in allow.get("hosts", [])],
        keenable_max_calls_per_cycle=max(
            0, int(keen.get("max_calls_per_cycle", 5))
        ),
    )
    if cfg.llm_enabled:
        cfg.llm_api_key = os.environ.get("LIBRARYSENTRY_LLM_API_KEY")

    for key, attr in (
        ("library_dir", "library_dir"),
        ("trace_dir", "trace_dir"),
        ("watch_dir", "watch_dir"),
    ):
        raw = str(paths.get(key, getattr(DEFAULTS, attr)))
        setattr(cfg, attr, _inside_root(root, Path(raw)))

    for src in data.get("sources", []):
        kind = str(src.get("kind", ""))
        if kind not in ("rss", "web", "folder"):
            raise ConfigError(f"source {src.get('name')!r}: unknown kind {kind!r}")
        cfg.sources.append(
            Source(
                name=str(src["name"]),
                kind=kind,
                url=str(src["url"]),
                enabled=bool(src.get("enabled", True)),
            )
        )

    for topic in data.get("topics", []):
        name = str(topic.get("name", "")).strip()
        if not name:
            raise ConfigError("[[topics]] entry without a name")
        cfg.topics.append(
            Topic(
                name=name,
                keywords=[str(k) for k in topic.get("keywords", [])],
                target_deadline=(
                    str(topic["target_deadline"])
                    if topic.get("target_deadline") else None
                ),
            )
        )

    if cfg.max_items_per_run < 1:
        raise ConfigError("max_items_per_run must be >= 1")
    if cfg.fetch_timeout_seconds < 1:
        raise ConfigError("fetch_timeout_seconds must be >= 1")
    return cfg


def host_allowed(cfg: Config, host: str) -> bool:
    """True only if the host is on the config allowlist (exact match)."""
    return host.lower().strip() in cfg.allowlist_hosts
