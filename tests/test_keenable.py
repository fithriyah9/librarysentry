"""Tests for the Keenable adapter: fixture replay, budget, live-mode
parsing (fake opener — the live API is never called in tests).
Fully offline.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry.keenable import (
    FIXTURE_LABEL,
    LIVE_LABEL,
    KeenableAdapter,
    KeenableBudgetExceeded,
    mode_label,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "keenable_cassettes.json"


class FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._payload


class TestFixtureMode(unittest.TestCase):
    def test_replay_matches_query_and_labels_fixture_mode(self):
        adapter = KeenableAdapter(cassette_path=FIXTURES, env={})
        self.assertEqual(adapter.mode, "fixture")
        outcome = adapter.search("dead-feed fixtures/feed-gone.xml replacement feed")
        self.assertEqual(outcome.mode, "fixture")
        self.assertEqual(outcome.label, FIXTURE_LABEL)
        self.assertEqual(len(outcome.candidates), 1)
        self.assertIn("Study Circle", outcome.candidates[0].title)
        self.assertIsNotNone(outcome.candidates[0].body)

    def test_no_match_returns_empty(self):
        adapter = KeenableAdapter(cassette_path=FIXTURES, env={})
        outcome = adapter.search("quantum knitting patterns")
        self.assertEqual(outcome.candidates, [])

    def test_missing_cassette_file_returns_empty(self):
        adapter = KeenableAdapter(
            cassette_path=Path("/nonexistent/cassettes.json"), env={})
        self.assertEqual(adapter.search("anything").candidates, [])

    def test_budget_cap_and_cycle_reset(self):
        adapter = KeenableAdapter(
            cassette_path=FIXTURES, env={}, max_calls_per_cycle=1)
        adapter.search("replacement feed")
        with self.assertRaises(KeenableBudgetExceeded):
            adapter.search("replacement feed")
        adapter.begin_cycle()
        adapter.search("replacement feed")  # must not raise
        self.assertEqual(adapter.total_calls, 2)


class TestLiveMode(unittest.TestCase):
    def test_live_parsing_with_fake_opener(self):
        payload = json.dumps({
            "results": [
                {"title": "Recovered feed", "url": "https://example.org/f",
                 "snippet": "a snippet"},
                {"title": "Second", "url": "https://example.org/g",
                 "snippet": ""},
            ]
        }).encode("utf-8")
        seen = {}

        def opener(request, timeout=10):
            seen["url"] = request.full_url
            seen["auth"] = request.headers.get("Authorization")
            return FakeResponse(payload)

        adapter = KeenableAdapter(
            env={"KEENABLE_API_KEY": "KEENABLE_KEY_PLACEHOLDER_DO_NOT_USE"},
            opener=opener,
        )
        self.assertEqual(adapter.mode, "live")
        self.assertEqual(adapter.label, LIVE_LABEL)
        outcome = adapter.search("study circle replacement")
        self.assertEqual(outcome.mode, "live")
        self.assertEqual([c.title for c in outcome.candidates],
                         ["Recovered feed", "Second"])
        self.assertIsNone(outcome.candidates[0].body)  # live = URL only
        self.assertTrue(seen["auth"].startswith("Bearer "))

    def test_mode_label_reflects_key_presence(self):
        self.assertEqual(mode_label({}), FIXTURE_LABEL)
        self.assertEqual(
            mode_label({"KEENABLE_API_KEY": "KEENABLE_KEY_PLACEHOLDER_DO_NOT_USE"}),
            LIVE_LABEL,
        )


if __name__ == "__main__":
    unittest.main()
