"""Fetch layer: the ONLY way anything in LibrarySentry touches the network.

Rules, enforced here in code (red-team addendum, block H2–H8):

- **Allowlist first.** The URL's host must be on the config allowlist
  (config-only; no env var can widen it) or the fetch is refused before
  any socket opens.
- **SSRF guard.** Only http/https. The host is resolved and EVERY
  address it resolves to must be globally routable (``is_global`` after
  unwrapping IPv4-mapped/6to4 IPv6 forms): private, loopback, link-local
  (including 169.254.169.254), multicast, reserved, CGNAT and
  unspecified addresses are refused — even if the host was allowlisted
  by mistake. IP-literal URLs are checked directly, and obfuscated
  literals (bare decimal integers, hex parts, leading-zero octets) are
  refused outright. Redirects are re-guarded hop by hop — scheme,
  allowlist and every resolved address — so an allowlisted page cannot
  bounce the fetcher somewhere private. (Known limit, stated precisely
  in SAFETY.md: the connection is NOT pinned to the validated address —
  urllib resolves DNS a second time when connecting, so a hostile DNS
  answer that changes between the two lookups (rebinding) is a residual
  window the guard narrows but does not close.)
- **Timeout.** One attempt never exceeds MAX_TIMEOUT_SECONDS (10s),
  whatever the config asks for.
- **Retry with bounded exponential backoff** (1s, 2s, 4s, … capped) for
  transient failures only: connection errors, timeouts, HTTP 5xx. Policy
  refusals and HTTP 4xx are never retried.
- **Byte cap.** A response body is read up to MAX_ITEM_BYTES and no more;
  the result is flagged ``truncated`` instead of swallowing a whole
  archive by accident.
- **Kill switch.** The switch is checked before every attempt and around
  every backoff sleep, and each attempt is registered in the pending-call
  registry, so a halt cancels in-flight work instead of letting it finish.

Everything here is pure stdlib (urllib). The opener, resolver and sleeper
are injectable so the whole layer is testable offline.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import Config, host_allowed
from .killswitch import KillSwitch, KillSwitchEngaged, PendingCallRegistry

MAX_ITEM_BYTES = 2_000_000
MAX_ITEMS_PER_CYCLE = 50
MAX_TIMEOUT_SECONDS = 10
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 30.0
_READ_CHUNK = 64 * 1024
_USER_AGENT = "LibrarySentry/0.1 (Agentware 2026; deterministic fetcher)"


class FetchError(Exception):
    """A fetch failed (after any retries)."""


class FetchRefused(FetchError):
    """A fetch was refused by policy (scheme / allowlist / SSRF). Never retried."""


@dataclass
class FetchResult:
    url: str
    status: int | None
    body: bytes
    content_type: str = ""
    attempts: int = 0
    truncated: bool = False

    @property
    def size(self) -> int:
        return len(self.body)


def _unwrap(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address"):
    """Unwrap transitional IPv6 forms to the IPv4 address they carry,
    so ::ffff:127.0.0.1 is judged as 127.0.0.1, not as a 'public' v6."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip.sixtofour is not None:
            return ip.sixtofour
    return ip


def _ip_is_forbidden(ip_text: str) -> bool:
    """True for any address that is not a globally routable unicast
    address. The single criterion is ``is_global`` (after unwrapping):
    private, loopback, link-local (incl. 169.254.169.254), multicast,
    reserved, shared/CGNAT and unspecified space are all non-global."""
    try:
        ip = _unwrap(ipaddress.ip_address(ip_text))
    except ValueError:
        return True  # unparseable resolver output is not trusted
    return not ip.is_global


def _obfuscated_ip_literal(host: str) -> bool:
    """True when the host is an IP literal in a non-canonical encoding
    — a bare decimal integer (http://2130706433/), hex parts
    (http://0x7f.0.0.1/), or leading-zero octets (http://0177.0.0.1/).
    Browsers and resolvers accept these as addresses; a canonical-text
    check would wave them through, so they are refused outright."""
    if host.isdigit():
        return True  # one decimal integer = the whole address
    parts = host.split(".")
    if len(parts) == 4 and all(
        p.isdigit() or p.lower().startswith("0x") for p in parts
    ):
        for part in parts:
            if part.lower().startswith("0x"):
                return True
            if len(part) > 1 and part.startswith("0"):
                return True  # leading zero: octal to some resolvers
    return False


def _default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def guard_url(cfg: Config, url: str, resolver=None) -> urllib.parse.ParseResult:
    """Validate a URL against scheme + allowlist + SSRF rules.

    Raises FetchRefused on any policy violation, FetchError if the host
    cannot be resolved at all. Returns the parsed URL on success.
    """
    resolver = resolver or _default_resolver
    parts = urllib.parse.urlparse(url)
    if parts.scheme not in ("http", "https"):
        raise FetchRefused(f"scheme not allowed: {parts.scheme!r} (http/https only)")
    host = parts.hostname
    if not host:
        raise FetchRefused(f"URL has no host: {url!r}")
    host = host.lower()
    if _obfuscated_ip_literal(host):
        raise FetchRefused(
            f"SSRF guard: obfuscated IP literal refused: {host}"
        )
    if not host_allowed(cfg, host):
        raise FetchRefused(f"host not on allowlist: {host}")
    # IP literal: check the address itself, no DNS involved.
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False
    if is_literal:
        if _ip_is_forbidden(host):
            raise FetchRefused(f"SSRF guard: {host} is not a public address")
        return parts
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = resolver(host, port)
    except OSError as exc:
        raise FetchError(f"DNS resolution failed for {host}: {exc}") from exc
    if not addresses:
        raise FetchError(f"DNS resolution returned no addresses for {host}")
    for address in addresses:
        if _ip_is_forbidden(address):
            raise FetchRefused(
                f"SSRF guard: {host} resolves to non-public address {address}"
            )
    return parts


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-runs the full guard on every redirect hop."""

    def __init__(self, cfg: Config, resolver) -> None:
        super().__init__()
        self._cfg = cfg
        self._resolver = resolver

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        guard_url(self._cfg, newurl, self._resolver)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher:
    """Guarded fetcher. One instance per run; keeps simple run statistics."""

    def __init__(
        self,
        cfg: Config,
        switch: KillSwitch | None = None,
        registry: PendingCallRegistry | None = None,
        opener=None,
        resolver=None,
        sleeper=None,
        max_bytes: int = MAX_ITEM_BYTES,
    ) -> None:
        self.cfg = cfg
        self.switch = switch
        self.registry = registry
        self.resolver = resolver or _default_resolver
        self.sleeper = sleeper or time.sleep
        self.max_bytes = max_bytes
        # The addendum's 10s ceiling wins over any larger configured value.
        self.timeout = max(1, min(int(cfg.fetch_timeout_seconds), MAX_TIMEOUT_SECONDS))
        self.retries = max(0, int(cfg.fetch_retries))
        if opener is None:
            handler = _GuardedRedirectHandler(cfg, self.resolver)
            opener = urllib.request.build_opener(handler).open
        self._open = opener
        self.stats = {"fetches": 0, "failures": 0, "refusals": 0, "bytes": 0}
        # In-flight responses, so the kill-switch watchdog can close
        # them mid-read instead of waiting for the body to finish.
        self._inflight: set = set()
        self._inflight_lock = threading.Lock()

    def _track(self, response) -> None:
        with self._inflight_lock:
            self._inflight.add(response)

    def _untrack(self, response) -> None:
        with self._inflight_lock:
            self._inflight.discard(response)

    def cancel_inflight(self) -> int:
        """Close every in-flight response (kill-switch watchdog callback).

        Closing a response from another thread interrupts a blocked body
        read; the fetch then surfaces as KillSwitchEngaged. Returns how
        many responses were closed.
        """
        with self._inflight_lock:
            targets = list(self._inflight)
        for response in targets:
            try:
                response.close()
            except Exception:
                pass
        return len(targets)

    def _check_switch(self) -> None:
        if self.switch is not None:
            self.switch.check()

    def fetch(self, url: str) -> FetchResult:
        """Fetch one URL under all the guards. Raises FetchError/FetchRefused."""
        try:
            guard_url(self.cfg, url, self.resolver)
        except FetchRefused:
            self.stats["refusals"] += 1
            raise
        last_error: Exception | None = None
        attempts_allowed = self.retries + 1
        for attempt in range(1, attempts_allowed + 1):
            self._check_switch()
            call = self.registry.register("fetch", {"url": url}) if self.registry else None
            try:
                if call is not None:
                    call.check()
                    call.mark_running()
                result = self._fetch_once(url)
            except KillSwitchEngaged:
                if call is not None:
                    call.mark_cancelled()
                raise
            except FetchRefused:
                if call is not None:
                    call.mark_done()
                self.stats["refusals"] += 1
                raise
            except _Retryable as exc:
                if call is not None:
                    call.mark_done()
                last_error = exc
                if attempt < attempts_allowed:
                    self._backoff(attempt)
                continue
            except FetchError:
                if call is not None:
                    call.mark_done()
                self.stats["failures"] += 1
                raise
            if call is not None:
                call.mark_done()
            result.attempts = attempt
            self.stats["fetches"] += 1
            self.stats["bytes"] += result.size
            return result
        self.stats["failures"] += 1
        raise FetchError(
            f"fetch failed after {attempts_allowed} attempt(s): {url} ({last_error})"
        )

    def _backoff(self, attempt: int) -> None:
        delay = min(
            BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), BACKOFF_MAX_SECONDS
        )
        self._check_switch()
        self.sleeper(delay)
        self._check_switch()

    def _fetch_once(self, url: str) -> FetchResult:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept": "*/*"},
        )
        try:
            response = self._open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if 500 <= exc.code < 600:
                raise _Retryable(f"HTTP {exc.code} for {url}") from exc
            raise FetchError(f"HTTP {exc.code} for {url}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise _Retryable(f"{type(exc).__name__}: {exc}") from exc
        self._track(response)
        try:
            with response:
                status = getattr(response, "status", None) or getattr(
                    response, "code", None
                )
                headers = getattr(response, "headers", None)
                content_type = headers.get("Content-Type", "") if headers else ""
                body, truncated = self._read_capped(response)
        except KillSwitchEngaged:
            raise
        except OSError as exc:
            # A read that dies because the watchdog closed the response
            # after a halt is a stop, not a transient failure.
            if self.switch is not None and self.switch.is_stopped():
                raise KillSwitchEngaged(
                    "fetch aborted by the kill switch"
                ) from exc
            raise _Retryable(f"{type(exc).__name__}: {exc}") from exc
        finally:
            self._untrack(response)
        return FetchResult(
            url=url,
            status=status,
            body=body,
            content_type=content_type or "",
            truncated=truncated,
        )

    def _read_capped(self, response) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        truncated = False
        while True:
            self._check_switch()
            chunk = response.read(_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > self.max_bytes:
                keep = len(chunk) - (total - self.max_bytes)
                if keep > 0:
                    chunks.append(chunk[:keep])
                truncated = True
                break
            chunks.append(chunk)
        return b"".join(chunks), truncated


class _Retryable(Exception):
    """Internal: a transient fetch failure worth backing off for."""


def read_capped_file(path: str | Path, max_bytes: int = MAX_ITEM_BYTES) -> tuple[bytes, bool]:
    """Read a local file with the same byte cap as a network fetch.

    Returns (body, truncated). Used for local feed files and folder items,
    so a 2 GB log dropped into the watch folder cannot blow up a run.
    """
    path = Path(path)
    with open(path, "rb") as fh:
        body = fh.read(max_bytes + 1)
    if len(body) > max_bytes:
        return body[:max_bytes], True
    return body, False
