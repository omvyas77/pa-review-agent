"""Policy Q&A for the console (``GET /policies/ask?q=``): an answer cited to NCD passages.

Retrieval, then one short model call, then checks in code:

1. Retrieve the top passages from each policy (the Bedrock Knowledge Base when deployed, BM25
   locally; both behind ``PolicyRetriever``).
2. Ask the model to answer only from those passages and cite their ids (prompt ``qa-v1``,
   ``max_tokens`` 400).
3. Keep only citations that name a passage actually retrieved, so a made-up id can't look like
   a source. The Guardrail's contextual grounding check runs on the answer against the
   passages; if it intervenes, its replacement text is shown instead.

The answer explains policy; it never decides a case. That stays with the engine and clinicians.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

from pa_agent.agent.prompts import chat_prompt
from pa_agent.guardrails import GuardrailClient
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.retrieval import Passage, PolicyRetriever

PROMPT = "policy_qa"
MAX_TOKENS = 400
PASSAGES_PER_POLICY = 3
MAX_QUESTION_CHARS = 300
NO_ANSWER = "The policy passages provided don't answer this question."
CITATION = re.compile(r"\[([A-Za-z0-9.\-]+#[A-Za-z0-9]+)\]")


class PolicyAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question: str
    answer: str
    citations: list[Passage]
    passages: list[Passage]
    grounded: bool
    prompt_version: str
    model_id: str
    cost_usd: float


def answer_question(
    question: str,
    *,
    chat: BedrockChat,
    retriever: PolicyRetriever,
    guardrails: GuardrailClient,
    policy_ids: list[str],
) -> PolicyAnswer:
    question = " ".join(question.split())[:MAX_QUESTION_CHARS]
    prompt = chat_prompt(PROMPT)
    passages = sorted(
        (
            passage
            for policy_id in policy_ids
            for passage in retriever.retrieve(policy_id, question, PASSAGES_PER_POLICY)
        ),
        key=lambda passage: -passage.score,  # best first, whichever policy it comes from
    )
    if not passages:
        return PolicyAnswer(
            question=question,
            answer=NO_ANSWER,
            citations=[],
            passages=[],
            grounded=True,
            prompt_version=prompt.version,
            model_id=chat.model_id,
            cost_usd=0.0,
        )
    grounding = "\n\n".join(f"[{p.source_id}] {p.text}" for p in passages)
    result = chat.complete(
        system=prompt.system.substitute(),
        prompt=prompt.user.substitute(question=question, passages=grounding),
        max_tokens=MAX_TOKENS,
        step="policy_qa",
    )
    check = guardrails.check_output("policy_answer", result.text, grounding)
    by_id = {p.source_id: p for p in passages}
    cited = list(dict.fromkeys(CITATION.findall(check.text)))
    return PolicyAnswer(
        question=question,
        answer=check.text.strip(),
        citations=[by_id[source_id] for source_id in cited if source_id in by_id],
        passages=passages,
        grounded=not check.intervened,
        prompt_version=prompt.version,
        model_id=chat.model_id,
        cost_usd=result.usage.cost_usd,
    )
