"""Policy passages for the prompts, behind a ``PolicyRetriever`` protocol.

Locally: BM25 over the NCD text files in ``data/policies/text/``, split into passages at blank
lines. In Phase 5 the Bedrock Knowledge Base (S3 Vectors, Titan embeddings) implements the same
protocol, chosen by ``PA_RETRIEVER``.

Passages give the model the policy's own words as context. They never decide anything: the
criteria are encoded in the policy JSON and evaluated by the engine.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from pa_agent.policies.loader import DEFAULT_POLICY_DIR, text_file_name
from pa_agent.search import Bm25

# Paragraphs shorter than this (headings like "A. General") are merged into the next one, so a
# heading never becomes a passage of its own.
MIN_PASSAGE_CHARS = 120


class Passage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str  # "NCD-240.4#p03": policy id plus passage number, stable across runs
    policy_id: str
    text: str
    score: float


class PolicyRetriever(Protocol):
    def retrieve(self, policy_id: str, query: str, k: int = 3) -> list[Passage]: ...


def split_passages(text: str) -> list[str]:
    """Blank-line paragraphs after the metadata header, short ones merged forward."""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    # The header is the title plus the "- Source: ..." bullet block.
    body = [p for p in paragraphs if not p.startswith(("# ", "- Source:"))]
    passages: list[str] = []
    pending = ""
    for paragraph in body:
        pending = f"{pending}\n\n{paragraph}" if pending else paragraph
        if len(pending) >= MIN_PASSAGE_CHARS:
            passages.append(pending)
            pending = ""
    if pending:
        passages.append(pending)
    return passages


class LocalPolicyRetriever:
    def __init__(self, policy_ids: list[str], directory: Path | None = None) -> None:
        root = directory or DEFAULT_POLICY_DIR
        self._passages: dict[str, list[str]] = {}
        self._index: dict[str, Bm25] = {}
        for policy_id in policy_ids:
            text = (root / "text" / text_file_name(policy_id)).read_text(encoding="utf-8")
            self._passages[policy_id] = split_passages(text)
            self._index[policy_id] = Bm25(self._passages[policy_id])

    def retrieve(self, policy_id: str, query: str, k: int = 3) -> list[Passage]:
        index = self._index.get(policy_id)
        if index is None:
            return []
        return [
            Passage(
                source_id=f"{policy_id}#p{hit.index + 1:02d}",
                policy_id=policy_id,
                text=self._passages[policy_id][hit.index],
                score=hit.score,
            )
            for hit in index.search(query, k)
        ]
