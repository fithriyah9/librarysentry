"""Tests for the BM25 topic relevance engine and its planner wiring.
Fully offline.

Run: python -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import relevance
from librarysentry.agent.planner import (
    PlanInput,
    PlannerConfig,
    plan_source,
    reflect_outcome,
)
from librarysentry.config import load_config
from librarysentry.relevance import BM25Scorer, Topic
from librarysentry.store import SourceState

NOW = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)


class TestTokenize(unittest.TestCase):
    def test_lowercases_and_drops_short_tokens(self):
        self.assertEqual(
            relevance.tokenize("The Study-Circle, 2026!"),
            ["the", "study", "circle", "2026"],
        )

    def test_topic_terms_dedupe_across_keywords(self):
        topic = Topic(name="t", keywords=["study circle", "circle reading"])
        self.assertEqual(topic.terms(), ["study", "circle", "reading"])


class TestBM25(unittest.TestCase):
    def setUp(self):
        self.scorer = BM25Scorer(
            df={"registration": 1, "study": 2, "circle": 2, "banana": 3},
            n_docs=4, avgdl=20.0,
        )

    def test_relevant_document_scores_above_threshold(self):
        score = self.scorer.score(
            "Study circle registration is open for the study circle",
            ["study", "circle", "registration"],
        )
        self.assertGreaterEqual(score, relevance.RELEVANCE_THRESHOLD)

    def test_unrelated_document_scores_zero(self):
        score = self.scorer.score(
            "Banana bread recipes for the weekend market",
            ["study", "circle", "registration"],
        )
        self.assertEqual(score, 0.0)

    def test_rare_term_outweighs_common_term(self):
        rare = self.scorer.score("registration", ["registration"])
        common = self.scorer.score("banana", ["banana"])
        self.assertGreater(rare, common)

    def test_empty_corpus_still_scores(self):
        scorer = BM25Scorer(df={}, n_docs=0, avgdl=0.0)
        score = scorer.score(
            "registration registration study", ["registration"])
        self.assertGreater(score, 0.0)

    def test_score_item_returns_only_positive_topics(self):
        topics = [
            Topic(name="study circle",
                  keywords=["study circle", "registration"]),
            Topic(name="cooking", keywords=["banana", "bread"]),
        ]
        scores = relevance.score_item(
            self.scorer, topics, "Study circle news",
            "Registration for the study circle is open.")
        self.assertIn("study circle", scores)
        self.assertNotIn("cooking", scores)
        self.assertEqual(relevance.best_score(scores), scores["study circle"])
        self.assertEqual(relevance.best_score({}), 0.0)


class TestOverlap(unittest.TestCase):
    def test_containment_ratio(self):
        ratio = relevance.token_overlap_ratio(
            ["study", "circle", "registration", "deadline"],
            "The study circle meets weekly.",
        )
        self.assertAlmostEqual(ratio, 0.5)

    def test_empty_expected_is_zero(self):
        self.assertEqual(relevance.token_overlap_ratio([], "anything"), 0.0)


def _due_input(state):
    return PlanInput(
        source="s", state=state, nearest_deadline_days=None,
        pending_escalations=0, network_ok=True, is_remote=False,
    )


class TestPlannerTopicYield(unittest.TestCase):
    def test_high_yield_sets_boost_and_plan_shows_it(self):
        state = SourceState(source="s", last_check_at="2026-11-28T00:00:00Z",
                            current_interval_s=60.0)
        state = reflect_outcome(state, "ok", NOW, topic_yield=2.5)
        self.assertTrue(state.topic_boost)
        self.assertEqual(state.topic_yield_streak, 0)
        later = NOW + timedelta(hours=2)
        decision = plan_source(_due_input(state), later)
        self.assertEqual(decision.action, "check")
        self.assertIn("HIGH_TOPIC_YIELD_BM25", decision.reason)
        plain = SourceState(source="s",
                            last_check_at="2026-11-28T00:00:00Z",
                            current_interval_s=60.0)
        plain_decision = plan_source(_due_input(plain), later)
        self.assertGreater(decision.priority, plain_decision.priority)

    def test_five_zero_yields_throttle_and_demote(self):
        cfg = PlannerConfig()
        state = SourceState(source="s")
        for i in range(5):
            state = reflect_outcome(
                state, "ok", NOW + timedelta(hours=i),
                topic_yield=0.0, cfg=cfg)
        self.assertTrue(state.topic_throttled)
        self.assertFalse(state.topic_boost)
        state.last_check_at = "2026-11-28T00:00:00Z"
        state.current_interval_s = 60.0
        decision = plan_source(_due_input(state), NOW + timedelta(hours=2))
        self.assertIn("LOW_TOPIC_YIELD_DEMOTION", decision.reason)

    def test_relevant_yield_clears_throttle(self):
        state = SourceState(source="s", topic_throttled=True,
                            topic_yield_streak=5)
        state = reflect_outcome(state, "ok", NOW, topic_yield=3.0)
        self.assertFalse(state.topic_throttled)
        self.assertTrue(state.topic_boost)

    def test_no_yield_recorded_leaves_flags_alone(self):
        state = SourceState(source="s")
        state = reflect_outcome(state, "ok", NOW, topic_yield=None)
        self.assertFalse(state.topic_boost)
        self.assertIsNone(state.last_topic_yield)


class TestConfigTopics(unittest.TestCase):
    def test_topics_and_keenable_budget_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.toml").write_text(
                "[keenable]\nmax_calls_per_cycle = 3\n\n"
                "[[topics]]\nname = \"study circle\"\n"
                "keywords = [\"study circle\", \"registration\"]\n"
                "target_deadline = \"2026-12-20\"\n",
                encoding="utf-8",
            )
            cwd = Path.cwd()
            import os

            os.chdir(root)
            try:
                cfg = load_config(root / "config.toml")
            finally:
                os.chdir(cwd)
            self.assertEqual(cfg.keenable_max_calls_per_cycle, 3)
            self.assertEqual(len(cfg.topics), 1)
            self.assertEqual(cfg.topics[0].name, "study circle")
            self.assertEqual(cfg.topics[0].target_deadline, "2026-12-20")
            self.assertEqual(cfg.topics[0].terms(),
                             ["study", "circle", "registration"])


if __name__ == "__main__":
    unittest.main()
