"""Policy passages for the prompts, behind a ``PolicyRetriever`` protocol.

Locally: BM25 over the NCD text files in ``data/policies/text/``, split into passages at blank
lines. Deployed (``PA_RETRIEVER=bedrock_kb``): ``BedrockKbRetriever`` asks the Bedrock Knowledge
Base (S3 Vectors, Titan Text Embeddings V2) built over the same text files.

Passages give the model the policy's own words as context. They never decide anything: the
criteria are encoded in the policy JSON and evaluated by the engine.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from pa_agent.policies.loader import DEFAULT_POLICY_DIR, normalize, text_file_name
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


# The Retrieve API accepts at most 1,000 characters of query text; criterion texts are shorter.
MAX_QUERY_CHARS = 1000


class KbRetrieveClient(Protocol):
    """The one ``bedrock-agent-runtime`` method the Knowledge Base retriever uses."""

    def retrieve(self, **kwargs: Any) -> Mapping[str, Any]: ...


class BedrockKbRetriever:
    """``PolicyRetriever`` over the Bedrock Knowledge Base (Phase 5).

    The Knowledge Base holds every policy's text, so results are kept only when their source
    file is this policy's (``ncd_240_4.md`` for ``NCD-240.4``). It asks for a few extra results
    to leave enough after that filter. Filtering on the source URI needs no metadata files and
    no filterable metadata on the S3 Vectors index.

    Each passage's ``source_id`` is the policy id plus the chunk's character offset in the local
    copy of the same text file (``NCD-240.4#c004210``), so ids are stable across runs and sort in
    document order like the local ``#p03`` ids. A chunk that can't be located (the text files
    changed after ingestion) falls back to a hash of its text.
    """

    def __init__(
        self,
        client: KbRetrieveClient,
        knowledge_base_id: str,
        policy_ids: list[str],
        directory: Path | None = None,
    ) -> None:
        if not knowledge_base_id:
            raise ValueError("PA_KB_ID is empty; set it from the KnowledgeStack output")
        root = directory or DEFAULT_POLICY_DIR
        self._client = client
        self._kb_id = knowledge_base_id
        self._policy_by_file = {text_file_name(pid): pid for pid in policy_ids}
        self._local_text = {
            pid: normalize((root / "text" / text_file_name(pid)).read_text(encoding="utf-8"))
            for pid in policy_ids
        }

    def retrieve(self, policy_id: str, query: str, k: int = 3) -> list[Passage]:
        if policy_id not in self._local_text:
            return []
        response = self._client.retrieve(
            knowledgeBaseId=self._kb_id,
            retrievalQuery={"text": query[:MAX_QUERY_CHARS]},
            retrievalConfiguration={
                "vectorSearchConfiguration": {"numberOfResults": k * len(self._local_text)}
            },
        )
        passages: list[Passage] = []
        for result in response.get("retrievalResults", []):
            uri = str(result.get("location", {}).get("s3Location", {}).get("uri", ""))
            if self._policy_by_file.get(uri.rsplit("/", 1)[-1]) != policy_id:
                continue
            text = str(result.get("content", {}).get("text", ""))
            passages.append(
                Passage(
                    source_id=self._source_id(policy_id, text),
                    policy_id=policy_id,
                    text=text,
                    score=float(result.get("score", 0.0)),
                )
            )
            if len(passages) == k:
                break
        return passages

    def _source_id(self, policy_id: str, text: str) -> str:
        offset = self._local_text[policy_id].find(normalize(text)[:80])
        if offset >= 0:
            return f"{policy_id}#c{offset:06d}"
        return f"{policy_id}#k{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}"
