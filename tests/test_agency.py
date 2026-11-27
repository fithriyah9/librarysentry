"""Tests for the H20-H26 agency upgrade: deadline intent scoring,
semantic HTML scrub + diff, and the goal-driven self-healing loop
(RECOVERY_GOAL emitted one cycle, AUTONOMOUS_SOURCE_HEAL the next).
Fully offline — Keenable runs in SANDBOX_FIXTURE_MODE throughout.

Run: python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from librarysentry import deadlines, watchers
from librarysentry.agent.loop import AutonomyLoop
from librarysentry.agent.planner import PlannerConfig
from librarysentry.config import Config, Source
from librarysentry.keenable import KeenableAdapter
from librarysentry.relevance import Topic
from librarysentry.store import Store

TODAY = date(2026, 11, 28)

RECOVERED_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Study Circle Announcements</title>
    <link>https://example.org/study-circle</link>
    <description>Announcements for the reading study circle.</description>
    <item>
      <title>Study circle registration open</title>
      <link>https://example.org/study-circle/registration</link>
      <guid>urn:agency-test:recovered:1</guid>
      <pubDate>Fri, 27 Nov 2026 09:00:00 GMT</pubDate>
      <description>Registration for the study circle is now open. The registration deadline is 5 December 2026.</description>
    </item>
  </channel>
</rss>
"""

TOPIC_PAGE = (
    "<html><head><title>Study circle registration guide</title></head>"
    "<body><h1>Study circle registration, step by step</h1>"
    "<p>Supporting material for study circle organisers: publish the "
    "registration deadline early and confirm every registration.</p>"
    "</body></html>"
)


class TestDeadlineIntent(unittest.TestCase):
    def test_pure_publication_date_is_rejected(self):
        records = deadlines.extract(
            "The paper was published on 2026-11-27 and later updated"
            " by the editors.",
            today=TODAY,
        )
        self.assertEqual([r for r in records if r.due_date], [])

    def test_deadline_cue_beats_one_publication_cue(self):
        records = deadlines.extract(
            "Published version: submissions due 2026-12-01.",
            today=TODAY,
        )
        dated = [r for r in records if r.due_date]
        self.assertEqual(len(dated), 1)
        self.assertEqual(dated[0].due_date, "2026-12-01")
        self.assertGreater(dated[0].intent_score, 0)

    def test_deadline_far_from_publication_note(self):
        filler = "Some background material about the programme. " * 6
        records = deadlines.extract(
            "Registration ends 2026-12-10 for the winter school. "
            + filler
            + "This page was published by the faculty office.",
            today=TODAY,
        )
        dated = [r for r in records if r.due_date]
        self.assertEqual(len(dated), 1)
        self.assertEqual(dated[0].due_date, "2026-12-10")

    def test_sentence_becomes_the_deadline_title(self):
        records = deadlines.extract(
            "Registration ends 2026-12-10 for everyone.", today=TODAY)
        self.assertEqual(records[0].title,
                         "Registration ends 2026-12-10 for everyone.")
        self.assertEqual(records[0].context, records[0].title)

    def test_indonesian_publication_cue_rejected(self):
        records = deadlines.extract(
            "Artikel ini diterbitkan pada 2026-11-20 dan diperbarui"
            " kemarin.",
            today=TODAY,
        )
        self.assertEqual([r for r in records if r.due_date], [])


class TestSemanticScrub(unittest.TestCase):
    HTML = (
        "<html><head><title>Conf Page</title><style>.x{}</style></head>"
        "<body><nav>Home About Login</nav><header>Site Header</header>"
        "<!-- secret comment -->"
        "<main><h1>Workshop</h1>"
        "<p>The registration deadline is 10 December 2026.</p>"
        "<p data-ts=\"12345\" class=\"volatile\">Bring notes.</p></main>"
        "<footer>Copyright nobody</footer><script>track()</script>"
        "</body></html>"
    )

    def test_chrome_comments_and_attributes_are_stripped(self):
        title, clean = watchers.scrub_html(self.HTML)
        self.assertEqual(title, "Conf Page")
        self.assertIn("The registration deadline is 10 December 2026.", clean)
        self.assertIn("Bring notes.", clean)
        for junk in ("Home About", "Site Header", "secret comment",
                     "Copyright nobody", "track()", "12345"):
            self.assertNotIn(junk, clean)

    def test_diff_shows_the_actual_delta(self):
        _, before = watchers.scrub_html(self.HTML)
        _, after = watchers.scrub_html(
            self.HTML.replace("10 December 2026", "17 December 2026"))
        diff = watchers.diff_snapshots(before, after)
        self.assertTrue(any("17 December 2026" in line
                            for line in diff["added"]))
        self.assertTrue(any("10 December 2026" in line
                            for line in diff["removed"]))


class VirtualClock:
    def __init__(self, start, advances):
        self._now = start
        self._advances = list(advances)

    def now(self):
        return self._now

    def sleep(self, _seconds):
        if self._advances:
            self._now += timedelta(seconds=self._advances.pop(0))


def _trace_events(trace_dir: Path) -> list[dict]:
    events = []
    for path in sorted(Path(trace_dir).glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
    return events


class TestSelfHealingLoop(unittest.TestCase):
    def test_dead_source_is_healed_by_a_goal_next_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "fixtures").mkdir()
            recovered = ws / "fixtures" / "feed-recovered.xml"
            recovered.write_text(RECOVERED_FEED, encoding="utf-8")
            cassette_dir = ws / "tests" / "fixtures"
            cassette_dir.mkdir(parents=True)
            cassette = {
                "version": 1,
                "queries": [
                    {"match": "replacement feed", "results": [{
                        "title": "Study Circle Announcements (mirror)",
                        "url": str(recovered),
                        "snippet": "Mirror of the study circle feed.",
                        "body": RECOVERED_FEED,
                    }]},
                    {"match": "supporting material", "results": [{
                        "title": "Study circle registration guide",
                        "url": "https://example.org/guides/study-circle",
                        "snippet": "Registration supporting material.",
                        "body": TOPIC_PAGE,
                    }]},
                ],
            }
            cassette_path = cassette_dir / "keenable_cassettes.json"
            cassette_path.write_text(json.dumps(cassette), encoding="utf-8")

            cfg = Config(
                library_dir=ws / "library",
                trace_dir=ws / "traces",
                sources=[Source(
                    name="dead-feed", kind="rss",
                    url=str(ws / "fixtures" / "feed-gone.xml"))],
                topics=[Topic(
                    name="study circle",
                    keywords=["study circle", "registration"],
                    target_deadline="2026-12-28")],
            )
            clock = VirtualClock(
                datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc), [4.0, 5.0])
            loop = AutonomyLoop(
                cfg,
                root=ws,
                planner_cfg=PlannerConfig(
                    base_interval_seconds=3.0, backoff_base_seconds=3.0),
                sleeper=clock.sleep,
                now_fn=clock.now,
                keenable_adapter=KeenableAdapter(
                    cassette_path=cassette_path, env={}),
            )
            summary = loop.run_cycles(3, interval=1)
            self.assertEqual(summary["outcome"], "completed")

            events = _trace_events(ws / "traces")
            kinds = [e["event"] for e in events]
            self.assertIn("goal_emitted", kinds)
            emitted = [e["detail"] for e in events
                       if e["event"] == "goal_emitted"]
            self.assertTrue(any(
                d["kind"] == "RECOVERY_GOAL" for d in emitted))
            heals = [e["detail"] for e in events
                     if e["event"] == "autonomous_source_heal"]
            self.assertEqual(len(heals), 1)
            self.assertEqual(heals[0]["code"], "AUTONOMOUS_SOURCE_HEAL")
            self.assertEqual(heals[0]["new_url"], str(recovered))
            closed = [e["detail"] for e in events
                      if e["event"] == "goal_closed"]
            self.assertTrue(any(d["outcome"] == "healed" for d in closed))
            self.assertTrue(any(d["outcome"] == "enriched" for d in closed))
            # The fixture-mode label is in the trace, not hidden.
            searches = [e["detail"] for e in events
                        if e["event"] == "keenable_search"]
            self.assertTrue(searches)
            self.assertTrue(all(
                s["label"] == "[KEENABLE: SANDBOX_FIXTURE_MODE]"
                for s in searches))
            # Cycle 3: the healed source checks clean.
            reflects = [e["detail"] for e in events
                        if e["event"] == "reflect"
                        and e["detail"].get("source") == "dead-feed"]
            self.assertEqual(reflects[-1]["outcome"], "ok")
            self.assertEqual(
                reflects[-1]["state"]["current_url"], str(recovered))
            # Discoveries are in the library, credited to the goals.
            store = Store(ws / "library")
            discovered = store.items_by_origin_since("keenable_goal", None)
            self.assertGreaterEqual(len(discovered), 2)
            store.close()
            # The brief carries the new sections + the fixture label.
            briefs = list((ws / "library").glob("brief-*.md"))
            self.assertTrue(briefs)
            brief_text = briefs[-1].read_text(encoding="utf-8")
            self.assertIn("Topic Readiness & Knowledge Gaps", brief_text)
            self.assertIn("[KEENABLE: SANDBOX_FIXTURE_MODE]", brief_text)
            self.assertIn(
                "Autonomously Discovered Supporting Material", brief_text)
            self.assertIn("Study circle registration open", brief_text)


class TestEnrichmentGoalEmission(unittest.TestCase):
    def test_urgent_ambiguous_deadline_emits_enrichment_goal(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = Config(
                library_dir=ws / "library",
                trace_dir=ws / "traces",
                sources=[],
            )
            store = Store(cfg.library_dir)
            item = watchers.Item(
                source="feed", kind="rss", item_id="item-1",
                title="Grant call", link="https://example.org/grant",
                published=None, content="The deadline is next Friday.",
                content_hash=watchers.content_hash(
                    "The deadline is next Friday."),
            )
            store.record_item(item, "new")
            due = (date.today() + timedelta(days=1)).isoformat()
            store.replace_deadlines(item, [deadlines.Deadline(
                due_date=due, raw_text="next Friday",
                context="The deadline is next Friday.",
                ambiguous=True, keyword="deadline")])
            store.close()

            loop = AutonomyLoop(cfg, root=ws)
            summary = loop.run_cycles(1)
            self.assertEqual(summary["outcome"], "completed")
            goals = loop.store.open_goals()
            self.assertEqual(len(goals), 1)
            self.assertEqual(goals[0]["kind"], "ENRICHMENT_GOAL")
            self.assertEqual(goals[0]["detail"]["item_id"], "item-1")


if __name__ == "__main__":
    unittest.main()
