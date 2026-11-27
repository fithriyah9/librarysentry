"""Topic relevance: stdlib BM25 over the library's own corpus statistics.

The autonomy loop used to be driven only by transport state (HTTP
outcomes, backoff, circuits). This module gives it *content* awareness:
the config declares 2–3 research topics (name, keywords, target
deadline); every incoming item is scored against every topic with BM25;
the scores are stored with the item, traced, and folded into REFLECT —
sources that consistently yield on-topic items earn a priority boost,
sources that yield nothing relevant five checks in a row are throttled.

BM25 here is the textbook formula (k1 = 1.5, b = 0.75) over a corpus
whose statistics the store maintains incrementally: document frequency
per term across every item ever recorded, plus the corpus document
count and mean length. IDF uses the Robertson–Spärck Jones form
``ln(1 + (N - df + 0.5) / (df + 0.5))`` so a term absent from the corpus
so far still gets a finite, large weight instead of a division blow-up.
Tokenization is a regex over lowercased alphanumeric runs (length ≥ 3);
multi-word topic keywords contribute their terms. No locale, no
external data, no LLM — the same item against the same corpus always
scores the same.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MIN_TERM_LEN = 3

K1 = 1.5
B = 0.75

# An item scoring at or above this against any topic counts as relevant
# to that topic (coverage counts, source yield). Chosen so a short item
# that actually uses a topic's distinctive terms clears it, while a
# passing mention of one common word does not.
RELEVANCE_THRESHOLD = 1.0


def tokenize(text: str) -> list[str]:
    """Lowercased alphanumeric tokens of length >= 3, in order."""
    return [tok for tok in _TOKEN_RE.findall(text.lower())
            if len(tok) >= _MIN_TERM_LEN]


@dataclass
class Topic:
    """One research topic from the config: a name, keyword phrases and
    an optional target deadline (ISO date) the brief watches."""

    name: str
    keywords: list[str] = field(default_factory=list)
    target_deadline: str | None = None

    def terms(self) -> list[str]:
        """The topic's query terms: every keyword tokenized, de-duped."""
        seen: list[str] = []
        for keyword in self.keywords:
            for term in tokenize(keyword):
                if term not in seen:
                    seen.append(term)
        return seen


class BM25Scorer:
    """BM25 against corpus statistics supplied by the caller.

    ``df`` maps term → number of corpus documents containing it; ``n_docs``
    and ``avgdl`` describe the corpus. The scorer is a pure function of
    those statistics — the store owns them, this class owns the math.
    """

    def __init__(self, df: dict[str, int], n_docs: int, avgdl: float) -> None:
        self.df = df
        self.n_docs = max(0, n_docs)
        self.avgdl = avgdl if avgdl > 0 else 1.0

    def idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))

    def score(self, document: str, query_terms: list[str]) -> float:
        tokens = tokenize(document)
        if not tokens or not query_terms:
            return 0.0
        counts = Counter(tokens)
        dl = len(tokens)
        # Empty corpus (the library's first item): no mean length
        # exists yet, so the document is its own average (ratio 1).
        avgdl = self.avgdl if self.n_docs > 0 else float(dl)
        total = 0.0
        for term in set(query_terms):
            tf = counts.get(term, 0)
            if tf == 0:
                continue
            denom = tf + K1 * (1.0 - B + B * dl / avgdl)
            total += self.idf(term) * (tf * (K1 + 1.0)) / denom
        return round(total, 4)


def score_item(scorer: BM25Scorer, topics: list[Topic],
               title: str, content: str) -> dict[str, float]:
    """Score one item against every topic: {topic_name: bm25_score}.

    Only topics with a positive score are returned — an absent topic
    means zero relevance, and the stored JSON stays small.
    """
    document = f"{title}\n{content}"
    scores: dict[str, float] = {}
    for topic in topics:
        value = scorer.score(document, topic.terms())
        if value > 0:
            scores[topic.name] = value
    return scores


def best_score(scores: dict[str, float]) -> float:
    """The item's strongest topic score (0.0 when it matched nothing)."""
    return max(scores.values(), default=0.0)


def token_overlap_ratio(expected_terms, candidate_text: str) -> float:
    """Containment of the expected term set in the candidate's tokens.

    Used to verify a Keenable recovery candidate really is about the
    thing that died: |expected ∩ candidate| / |expected|. Deterministic
    and explainable — the trace records the number, not a vibe.
    """
    expected = {t for t in expected_terms if len(t) >= _MIN_TERM_LEN}
    if not expected:
        return 0.0
    found = set(tokenize(candidate_text))
    return round(len(expected & found) / len(expected), 4)
