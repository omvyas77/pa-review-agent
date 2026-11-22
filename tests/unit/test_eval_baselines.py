"""The rules-only and single-prompt baselines."""

from __future__ import annotations

from typing import Any

import pytest

from pa_agent.config import load_models
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.baselines.rules_only import (
    COMORBIDITIES,
    SYMPTOMS,
    Doc,
    hits,
    list_fact,
    negated,
    run_rules,
)
from pa_agent.evals.baselines.single_prompt import (
    build_prompt,
    chart_text,
    parse_outcome,
    run_single_prompt,
)
from pa_agent.evals.cases import load_cases
from pa_agent.evals.metrics import fact_correct
from pa_agent.evals.schema import FactResult
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policies.loader import default_policies
from pa_agent.tools.local import LocalToolBackend
from tests.llm_fakes import ScriptedConverse, tool_response

NOTE = """CLINIC VISIT NOTE
Date: 2026-04-18
Patient: pt-1

The patient denies excessive daytime sleepiness. She reports insomnia most nights.
History of essential hypertension. Mother had a stroke."""


def test_negation_cue_before_the_keyword() -> None:
    sentence = "The patient denies excessive daytime sleepiness."
    assert negated(sentence, sentence.index("daytime"))
    sentence = "The patient reports excessive daytime sleepiness."
    assert not negated(sentence, sentence.index("daytime"))


def test_sentences_are_verbatim_pieces_and_the_date_line_is_found() -> None:
    doc = Doc("d1", "Progress note", NOTE)
    assert all(piece in NOTE for piece in doc.sentences)
    assert doc.date_line == ("2026-04-18", "Date: 2026-04-18")


def test_list_facts_skip_negated_mentions() -> None:
    doc = Doc("d1", "Progress note", NOTE)
    symptoms = list_fact([doc], SYMPTOMS)
    assert symptoms.value == ["INSOMNIA"]
    assert symptoms.evidence[0].quote == "She reports insomnia most nights."
    # Known limit of keyword rules: a relative's stroke still matches (the agent's subject field
    # handles this; the rules have no notion of whose fact it is).
    comorbidities = list_fact([doc], COMORBIDITIES)
    assert comorbidities.value == ["HYPERTENSION", "HISTORY_OF_STROKE"]
    assert hits([doc], SYMPTOMS["EXCESSIVE_DAYTIME_SLEEPINESS"]) == []


def test_nothing_found_is_searched_none_found() -> None:
    doc = Doc("d1", "Progress note", "Date: 2026-01-01\nRoutine visit.")
    assert list_fact([doc], SYMPTOMS).status == "searched_none_found"


def test_rules_only_matches_every_label(case_warehouse: Warehouse) -> None:
    """The reported floor: on these generated notes the rules get every case right.

    If this starts failing after a data or rule change, the baseline report must be re-run.
    """
    backend = LocalToolBackend(case_warehouse)
    policies = default_policies()
    wrong = []
    for case in load_cases():
        request = parse_pas_request(case.request_bundle())
        outcome = run_rules(policies.for_hcpcs(request.hcpcs), request, backend)
        sheet = outcome.fact_sheet
        bad_facts = [
            name
            for name, expected in case.label.expected_facts.items()
            if not fact_correct(
                FactResult(status=sheet.facts[name].status, value=sheet.facts[name].value),
                expected,
            )
        ]
        if (
            outcome.decision.outcome.value != case.label.expected_outcome
            or outcome.decision.reason_codes != sorted(case.label.expected_reason_codes)
            or bad_facts
        ):
            wrong.append((case.case_id, outcome.decision.outcome.value, bad_facts))
    assert wrong == []


def test_rules_only_never_approves_on_an_unverified_quote(case_warehouse: Warehouse) -> None:
    backend = LocalToolBackend(case_warehouse)
    request = parse_pas_request(
        next(c for c in load_cases() if c.case_id == "C-E2-01").request_bundle()
    )
    outcome = run_rules(default_policies().for_hcpcs(request.hcpcs), request, backend)
    assert outcome.decision.outcome.value == "ROUTE_TO_CLINICIAN"
    assert outcome.decision.reason_codes == ["CONFLICTING_EVIDENCE"]


# --- single prompt ---------------------------------------------------------------------------


def _case(case_id: str) -> Any:
    return next(c for c in load_cases() if c.case_id == case_id)


def test_the_chart_holds_every_document(case_warehouse: Warehouse) -> None:
    backend = LocalToolBackend(case_warehouse)
    case = _case("X-3-01")
    request = parse_pas_request(case.request_bundle())
    text = chart_text(request, backend)
    documents = backend.list_documents(request.patient_id)
    assert len(documents) >= 40
    assert all(f'<document id="{d.document_id}">' in text for d in documents)
    assert "Patient: born" in text and "Observations:" in text


@pytest.mark.parametrize(
    "raw",
    [
        {"outcome": "DENY", "reason_codes": [], "rationale": ""},
        {"outcome": "APPROVE", "reason_codes": ["XX999"], "rationale": ""},
        {"outcome": "PEND_INFO", "reason_codes": "CP100", "rationale": ""},
    ],
)
def test_single_prompt_output_outside_the_contract_is_rejected(raw: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        parse_outcome({"CP100", "CP101"}, raw)


def test_single_prompt_returns_the_model_outcome(case_warehouse: Warehouse) -> None:
    backend = LocalToolBackend(case_warehouse)
    case = _case("C-R1-01")
    request = parse_pas_request(case.request_bundle())
    policy = default_policies().for_hcpcs(request.hcpcs)
    assert policy is not None
    answer = {"outcome": "ROUTE_TO_CLINICIAN", "reason_codes": ["CP101"], "rationale": "AHI 6."}
    fake = ScriptedConverse([tool_response([("record_outcome", answer)])])
    result = run_single_prompt(
        BedrockChat(fake, load_models().models["haiku"]), case.case_id, policy, request, backend
    )
    assert (result.outcome, result.reason_codes) == ("ROUTE_TO_CLINICIAN", ["CP101"])
    assert result.prompt_version == "single-prompt-v1"
    request_sent = fake.calls[0]
    assert "NCD 240.4" in request_sent["system"][0]["text"]  # the policy text is in the prompt
    assert "doc-C-R1-01-sleep" in request_sent["messages"][0]["content"][0]["text"]
    system, user, codes = build_prompt(case.case_id, policy, request, backend)
    assert "CP101" in codes and "<document" in user and "PEND_INFO" in system
