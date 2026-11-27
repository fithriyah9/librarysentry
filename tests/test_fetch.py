"""Tests for the fetch layer: allowlist, SSRF guard, timeout/backoff, caps.

Everything is mocked (opener, resolver, sleeper) — the suite runs fully
offline and never opens a real socket.

Run: python -m unittest discover -s tests -v
"""

import io
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.config import Config
from librarysentry.fetch import (
    MAX_ITEM_BYTES,
    Fetcher,
    FetchError,
    FetchRefused,
    guard_url,
    read_capped_file,
)
from librarysentry.killswitch import KillSwitch, KillSwitchEngaged

PUBLIC_IP = "93.184.216.34"  # example.com's well-known public address


class FakeResponse:
    def __init__(self, body=b"", status=200, content_type="text/xml; charset=utf-8"):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = {"Content-Type": content_type}

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Queued outcomes: a FakeResponse is returned, an exception is raised."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []  # (url, timeout)

    def __call__(self, request, timeout=None):
        self.calls.append((request.full_url, timeout))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_cfg(**overrides):
    base = dict(
        allowlist_hosts=["example.com", "feeds.example.org"],
        fetch_timeout_seconds=10,
        fetch_retries=2,
    )
    base.update(overrides)
    return Config(**base)


def public_resolver(host, port):
    return [PUBLIC_IP]


class TestGuardUrl(unittest.TestCase):
    def test_public_allowlisted_host_passes(self):
        parts = guard_url(make_cfg(), "https://example.com/feed.xml", public_resolver)
        self.assertEqual(parts.hostname, "example.com")

    def test_non_allowlisted_host_refused(self):
        with self.assertRaises(FetchRefused):
            guard_url(make_cfg(), "https://evil.example.net/x", public_resolver)

    def test_non_http_schemes_refused(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://example.com/"):
            with self.assertRaises(FetchRefused, msg=url):
                guard_url(make_cfg(), url, public_resolver)

    def test_ssrf_private_resolution_refused_even_when_allowlisted(self):
        cfg = make_cfg(allowlist_hosts=["internal.example.com"])
        for bad_ip in ("10.0.0.5", "192.168.1.10", "172.16.0.9", "127.0.0.1",
                       "169.254.169.254", "::1", "0.0.0.0"):
            resolver = lambda host, port, ip=bad_ip: [ip]
            with self.assertRaises(FetchRefused, msg=bad_ip):
                guard_url(cfg, "https://internal.example.com/", resolver)

    def test_ssrf_ip_literal_refused_even_when_allowlisted(self):
        cfg = make_cfg(allowlist_hosts=["169.254.169.254", "127.0.0.1"])
        for url in ("http://169.254.169.254/latest/meta-data", "http://127.0.0.1/admin"):
            with self.assertRaises(FetchRefused, msg=url):
                guard_url(cfg, url, public_resolver)

    def test_one_bad_address_among_good_ones_refused(self):
        resolver = lambda host, port: [PUBLIC_IP, "10.1.2.3"]
        with self.assertRaises(FetchRefused):
            guard_url(make_cfg(), "https://example.com/", resolver)

    def test_obfuscated_ip_literals_refused(self):
        cfg = make_cfg(allowlist_hosts=[
            "2130706433", "0x7f.0.0.1", "0177.0.0.1", "127.0.0.1"])
        for url in ("http://2130706433/admin",       # decimal for 127.0.0.1
                    "http://0x7f.0.0.1/admin",        # hex part
                    "http://0177.0.0.1/admin"):       # octal-looking part
            with self.assertRaises(FetchRefused, msg=url):
                guard_url(cfg, url, public_resolver)

    def test_ipv4_mapped_and_cgnat_resolutions_refused(self):
        cfg = make_cfg(allowlist_hosts=["internal.example.com"])
        for bad_ip in ("::ffff:127.0.0.1", "::ffff:10.0.0.5",
                       "100.64.0.1", "2002:7f00:0001::1"):
            resolver = lambda host, port, ip=bad_ip: [ip]
            with self.assertRaises(FetchRefused, msg=bad_ip):
                guard_url(cfg, "https://internal.example.com/", resolver)


class TestFetcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.delays = []

    def tearDown(self):
        self.tmp.cleanup()

    def make_fetcher(self, opener, cfg=None, **kwargs):
        return Fetcher(
            cfg or make_cfg(),
            opener=opener,
            resolver=public_resolver,
            sleeper=self.delays.append,
            **kwargs,
        )

    def test_successful_fetch(self):
        opener = FakeOpener([FakeResponse(b"<rss/>")])
        result = self.make_fetcher(opener).fetch("https://example.com/feed.xml")
        self.assertEqual(result.body, b"<rss/>")
        self.assertEqual(result.status, 200)
        self.assertEqual(result.attempts, 1)
        self.assertFalse(result.truncated)
        self.assertEqual(opener.calls[0][1], 10)  # timeout handed to opener

    def test_allowlist_refusal_never_touches_network(self):
        opener = FakeOpener([FakeResponse(b"nope")])
        fetcher = self.make_fetcher(opener)
        with self.assertRaises(FetchRefused):
            fetcher.fetch("https://not-allowed.example.org/feed")
        self.assertEqual(opener.calls, [])
        self.assertEqual(fetcher.stats["refusals"], 1)

    def test_timeout_is_hard_capped_at_10s(self):
        opener = FakeOpener([FakeResponse(b"ok")])
        fetcher = self.make_fetcher(opener, cfg=make_cfg(fetch_timeout_seconds=60))
        self.assertEqual(fetcher.timeout, 10)
        fetcher.fetch("https://example.com/")
        self.assertEqual(opener.calls[0][1], 10)

    def test_transient_failures_retry_with_exponential_backoff(self):
        opener = FakeOpener([
            urllib.error.URLError("timed out"),
            urllib.error.URLError("connection reset"),
            FakeResponse(b"recovered"),
        ])
        result = self.make_fetcher(opener).fetch("https://example.com/feed")
        self.assertEqual(result.body, b"recovered")
        self.assertEqual(result.attempts, 3)
        self.assertEqual(self.delays, [1.0, 2.0])  # backoff 1s, then 2s

    def test_retries_exhausted_raises_fetch_error(self):
        opener = FakeOpener([urllib.error.URLError("down")] * 3)
        fetcher = self.make_fetcher(opener)
        with self.assertRaises(FetchError):
            fetcher.fetch("https://example.com/feed")
        self.assertEqual(len(opener.calls), 3)  # 1 try + 2 retries
        self.assertEqual(self.delays, [1.0, 2.0])
        self.assertEqual(fetcher.stats["failures"], 1)

    def test_http_5xx_is_retried_but_4xx_is_not(self):
        opener = FakeOpener([
            urllib.error.HTTPError("https://example.com/", 503, "unavailable", {}, None),
            FakeResponse(b"ok"),
        ])
        result = self.make_fetcher(opener).fetch("https://example.com/")
        self.assertEqual(result.attempts, 2)

        opener404 = FakeOpener([
            urllib.error.HTTPError("https://example.com/", 404, "missing", {}, None),
            FakeResponse(b"should not be reached"),
        ])
        with self.assertRaises(FetchError):
            self.make_fetcher(opener404).fetch("https://example.com/")
        self.assertEqual(len(opener404.calls), 1)

    def test_byte_cap_truncates_and_flags(self):
        opener = FakeOpener([FakeResponse(b"x" * 25)])
        fetcher = self.make_fetcher(opener, max_bytes=10)
        result = fetcher.fetch("https://example.com/big")
        self.assertEqual(len(result.body), 10)
        self.assertTrue(result.truncated)

    def test_kill_switch_blocks_fetch_before_network(self):
        switch = KillSwitch(self.root)
        switch.request_stop("test stop", source="unit-test")
        opener = FakeOpener([FakeResponse(b"nope")])
        fetcher = Fetcher(
            make_cfg(), switch=switch, opener=opener,
            resolver=public_resolver, sleeper=self.delays.append,
        )
        with self.assertRaises(KillSwitchEngaged):
            fetcher.fetch("https://example.com/feed")
        self.assertEqual(opener.calls, [])

    def test_kill_switch_engaging_during_backoff_cancels_retry(self):
        switch = KillSwitch(self.root)

        def sleeper(delay):
            self.delays.append(delay)
            switch.request_stop("stop during backoff", source="unit-test")

        opener = FakeOpener([urllib.error.URLError("down"), FakeResponse(b"late")])
        fetcher = Fetcher(
            make_cfg(), switch=switch, opener=opener,
            resolver=public_resolver, sleeper=sleeper,
        )
        with self.assertRaises(KillSwitchEngaged):
            fetcher.fetch("https://example.com/feed")
        self.assertEqual(len(opener.calls), 1)  # the retry never fired

    def test_watchdog_close_aborts_a_blocked_read(self):
        """A halt mid-body-read: cancel_inflight() closes the response
        from another thread and the fetch surfaces as KillSwitchEngaged
        instead of waiting for the body."""

        class BlockingResponse:
            def __init__(self):
                self.status = 200
                self.headers = {"Content-Type": "text/xml"}
                self._closed = threading.Event()

            def read(self, n=-1):
                self._closed.wait(timeout=5)
                raise ConnectionResetError("closed by the watchdog")

            def close(self):
                self._closed.set()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        switch = KillSwitch(self.root)
        response = BlockingResponse()
        fetcher = Fetcher(
            make_cfg(), switch=switch,
            opener=lambda request, timeout=None: response,
            resolver=public_resolver, sleeper=self.delays.append,
        )
        errors = []

        def work():
            try:
                fetcher.fetch("https://example.com/feed")
            except Exception as exc:  # captured for assertion below
                errors.append(exc)

        started = time.monotonic()
        thread = threading.Thread(target=work)
        thread.start()
        time.sleep(0.3)  # the read is now blocked in flight
        switch.request_stop("halt mid-read", source="unit-test")
        closed = fetcher.cancel_inflight()
        thread.join(timeout=3)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive(), "fetch did not abort promptly")
        self.assertEqual(closed, 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], KillSwitchEngaged)
        self.assertLess(elapsed, 3.0)


class TestReadCappedFile(unittest.TestCase):
    def test_cap_applies_to_local_files_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.txt"
            path.write_bytes(b"y" * (MAX_ITEM_BYTES + 5))
            body, truncated = read_capped_file(path)
            self.assertEqual(len(body), MAX_ITEM_BYTES)
            self.assertTrue(truncated)
            small = Path(tmp) / "small.txt"
            small.write_bytes(b"tiny")
            body, truncated = read_capped_file(small)
            self.assertEqual(body, b"tiny")
            self.assertFalse(truncated)


if __name__ == "__main__":
    unittest.main()
