"""BM25 keyword search, shared by document search (a tool) and policy retrieval.

BM25 is the classic ranking function behind most search engines before embeddings: a term
counts more when it is rare across the collection (IDF) and when it appears often in a
document, with diminishing returns (``k1``) and a penalty for long documents (``b``). It needs
no model, no network and no index build, which is right for a handful of documents per patient
and two policy texts. The Bedrock Knowledge Base replaces it for policies in Phase 5.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

K1 = 1.5
B = 0.75

# Common words that would otherwise match every document. Kept short on purpose: clinical
# words like "no" and "not" stay searchable.
STOPWORDS = frozenset(
    {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "in", "is"}
    | {"it", "of", "on", "or", "the", "this", "to", "was", "were", "with"}
)


def tokenize(text: str) -> list[str]:
    """Lower-case words and numbers (``"AHI 9.5"`` -> ``["ahi", "9.5"]``), stopwords dropped."""
    return [t for t in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text.lower()) if t not in STOPWORDS]


@dataclass(frozen=True)
class Hit:
    index: int
    score: float


class Bm25:
    """An in-memory BM25 index over a list of texts."""

    def __init__(self, texts: Sequence[str]) -> None:
        self._docs = [Counter(tokenize(text)) for text in texts]
        self._lengths = [sum(doc.values()) for doc in self._docs]
        self._avg = (sum(self._lengths) / len(self._lengths)) if self._lengths else 0.0
        frequency: Counter[str] = Counter()
        for doc in self._docs:
            frequency.update(doc.keys())
        n = len(self._docs)
        self._idf = {
            term: math.log(1 + (n - df + 0.5) / (df + 0.5)) for term, df in frequency.items()
        }

    def search(self, query: str, k: int) -> list[Hit]:
        """The top ``k`` texts with a positive score, best first (ties keep input order)."""
        terms = tokenize(query)
        hits = []
        for index, doc in enumerate(self._docs):
            score = 0.0
            norm = K1 * (1 - B + B * self._lengths[index] / self._avg) if self._avg else K1
            for term in terms:
                tf = doc.get(term, 0)
                if tf:
                    score += self._idf[term] * tf * (K1 + 1) / (tf + norm)
            if score > 0:
                hits.append(Hit(index=index, score=round(score, 4)))
        hits.sort(key=lambda hit: (-hit.score, hit.index))
        return hits[:k]


def snippet(text: str, query: str, width: int = 240) -> str:
    """About ``width`` characters around the first query term found, on one line."""
    flat = re.sub(r"\s+", " ", text).strip()
    lower = flat.lower()
    positions = [lower.find(term) for term in tokenize(query) if lower.find(term) >= 0]
    start = max(0, min(positions) - width // 3) if positions else 0
    piece = flat[start : start + width]
    prefix = "..." if start > 0 else ""
    suffix = "..." if start + width < len(flat) else ""
    return f"{prefix}{piece}{suffix}"
