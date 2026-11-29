"""Policy Q&A, eval metrics, the secret, document lookups and the Lambda dispatcher."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import pytest

from pa_agent.api.auth import SecretsManagerSecret, StaticSecret, secret_matches, valid_reviewer_id
from pa_agent.api.documents import (
    LambdaDocumentReader,
    ViewDocument,
    cited_document_ids,
    view_documents,
)
from pa_agent.api.handler import LambdaDispatcher
from pa_agent.api.metrics import latest_metrics
from pa_agent.config import REPO_ROOT, load_models
from pa_agent.fhir.pas import add_supporting_documents, document_reference
from pa_agent.guardrails import GuardrailResult, NoopGuardrails
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policy_qa import NO_ANSWER, answer_question
from pa_agent.retrieval import LocalPolicyRetriever, Passage
from pa_agent.tools.backend import DocumentText
from tests.conftest import CASES_DIR
from tests.llm_fakes import ScriptedConverse, text_response

POLICIES = ["NCD-240.4", "NCD-240.2"]


def chat(*answers: str) -> BedrockChat:
    return BedrockChat(
        ScriptedConverse([text_response(a) for a in answers]), load_models().models["haiku"]
    )


# --- policy Q&A -------------------------------------------------------------------------------


def test_answers_keep_only_citations_to_retrieved_passages() -> None:
    retriever = LocalPolicyRetriever(POLICIES)
    question = "What AHI qualifies for CPAP?"
    real = retriever.retrieve("NCD-240.4", question, 3)[0].source_id
    reply = f"An AHI of 15 or more qualifies [{real}]. Made-up source [NCD-240.4#p99]."
    answer = answer_question(
        question,
        chat=chat(reply),
        retriever=retriever,
        guardrails=NoopGuardrails(),
        policy_ids=POLICIES,
    )
    assert [c.source_id for c in answer.citations] == [real]
    assert answer.grounded and answer.prompt_version == "qa-v1" and answer.cost_usd > 0
    assert 0 < len(answer.passages) <= 6  # up to three per policy, only those that match
    scores = [p.score for p in answer.passages]
    assert scores == sorted(scores, reverse=True)  # best first across both policies


def test_an_ungrounded_answer_is_replaced_by_the_guardrail() -> None:
    class Ungrounded(NoopGuardrails):
        def check_output(self, kind: str, text: str, grounding: str) -> GuardrailResult:
            return GuardrailResult(intervened=True, text="Answer withheld.", reasons=["grounding"])

    answer = answer_question(
        "What AHI qualifies?",
        chat=chat("Anything goes [NCD-240.4#p01]."),
        retriever=LocalPolicyRetriever(POLICIES),
        guardrails=Ungrounded(),
        policy_ids=POLICIES,
    )
    assert answer.answer == "Answer withheld." and not answer.grounded and answer.citations == []


def test_no_passages_means_no_model_call() -> None:
    class Empty:
        def retrieve(self, policy_id: str, query: str, k: int = 3) -> list[Passage]:
            return []

    answer = answer_question(
        "x" * 500,
        chat=chat(),  # would raise if called: no scripted answers
        retriever=Empty(),
        guardrails=NoopGuardrails(),
        policy_ids=POLICIES,
    )
    assert answer.answer == NO_ANSWER and answer.cost_usd == 0 and len(answer.question) == 300


# --- metrics ----------------------------------------------------------------------------------


def test_latest_metrics_come_from_the_newest_agent_replays() -> None:
    metrics = latest_metrics(REPO_ROOT / "results")
    by_set = {run["case_set"]: run for run in metrics["runs"]}
    assert set(by_set) == {"all", "hard"}
    main = by_set["all"]
    assert main["false_approvals"]["k"] == 0 and main["n_cases"] == 70
    assert main["run_id"].endswith("-agent-haiku-replay")
    assert all(gate["passed"] for gate in main["gates"])


def test_no_results_means_no_runs(tmp_path: Path) -> None:
    assert latest_metrics(tmp_path) == {"runs": []}


# --- auth -------------------------------------------------------------------------------------


class FakeSecrets:
    def __init__(self) -> None:
        self.calls = 0
        self.value = "first"

    def get_secret_value(self, SecretId: str) -> dict[str, str]:  # noqa: N803 (boto3 name)
        assert SecretId == "pa-review-agent/api-secret"
        self.calls += 1
        return {"SecretString": self.value}


def test_the_secret_is_cached_then_refreshed() -> None:
    client, now = FakeSecrets(), {"t": 0.0}
    secret = SecretsManagerSecret(client, "pa-review-agent/api-secret", clock=lambda: now["t"])
    assert secret.current() == "first" and secret.current() == "first" and client.calls == 1
    client.value, now["t"] = "rotated", 301.0
    assert secret.current() == "rotated" and client.calls == 2


def test_secret_comparison_and_reviewer_ids() -> None:
    secret = StaticSecret("abc")
    assert secret_matches("abc", secret)
    assert not secret_matches("abd", secret) and not secret_matches(None, secret)
    with pytest.raises(ValueError):
        StaticSecret("")
    assert valid_reviewer_id("dr.lee@plan") and not valid_reviewer_id("x")
    assert not valid_reviewer_id("rm -rf /") and not valid_reviewer_id(None)


# --- documents --------------------------------------------------------------------------------


class FakeLambda:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"Payload": io.BytesIO(json.dumps(self.reply).encode())}


def test_the_lambda_reader_calls_read_document_like_the_gateway_and_caches() -> None:
    reply = {"result": {"document_id": "doc-1", "patient_id": "pt-1", "text": "AHI 18"}}
    client = FakeLambda(reply)
    reader = LambdaDocumentReader(client, "tools-fn")
    assert reader.read_document("doc-1") == DocumentText(**reply["result"])
    assert reader.read_document("doc-1") is not None and len(client.calls) == 1
    (call,) = client.calls
    context = json.loads(base64.b64decode(call["ClientContext"]))
    assert context == {"custom": {"bedrockAgentCoreToolName": "tools___read_document"}}
    assert json.loads(call["Payload"])["document_id"] == "doc-1"
    assert LambdaDocumentReader(FakeLambda({"error": "nope"}), "f").read_document("x") is None


def test_view_documents_shows_attachments_and_cited_chart_documents() -> None:
    bundle = json.loads((CASES_DIR / "O-P1-01" / "request_bundle.json").read_text())
    added = document_reference(
        document_id="doc-new", patient_id="pt-O-P1-01", date="2026-09-02", text="PaO2 55"
    )
    bundle = add_supporting_documents(bundle, [added])

    class Chart:
        def read_document(self, document_id: str) -> DocumentText | None:
            known = {
                "doc-O-P1-01-visit": DocumentText(
                    document_id="doc-O-P1-01-visit", patient_id="pt-O-P1-01", text="visit"
                ),
                "doc-other": DocumentText(document_id="doc-other", patient_id="pt-X", text="x"),
            }
            return known.get(document_id)

    shown = view_documents(bundle, "pt-O-P1-01", ["doc-O-P1-01-visit", "doc-other"], Chart())
    assert [(d.document_id, d.source) for d in shown] == [
        ("doc-O-P1-01-visit", "chart"),
        ("doc-new", "request"),
    ]
    assert isinstance(shown[1], ViewDocument) and shown[1].text == "PaO2 55"


def test_cited_document_ids_include_conflict_candidates() -> None:
    sheet = {
        "facts": {
            "ahi": {"evidence": [{"document_id": "a"}], "candidates": []},
            "type": {
                "evidence": [],
                "candidates": [{"evidence": [{"document_id": "b"}, {"document_id": "a"}]}],
            },
        }
    }
    assert cited_document_ids(sheet) == ["a", "b"] and cited_document_ids(None) == []


def test_the_dispatcher_invokes_the_runner_asynchronously() -> None:
    client = FakeLambda({})
    LambdaDispatcher(client, "runner-fn").dispatch("case-1", 2)
    (call,) = client.calls
    assert call["InvocationType"] == "Event" and call["FunctionName"] == "runner-fn"
    assert json.loads(call["Payload"]) == {"case_id": "case-1", "version": 2}
