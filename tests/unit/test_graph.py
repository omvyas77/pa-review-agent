"""The agent graph end to end with a scripted model: wiring, the tool cap, and every failure path.

The model is a ``ScriptedTransport`` answering by step name; the tools, verification, engine and
audit log are the real ones, over the case warehouse built from the committed charts.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.graph import run_agent
from pa_agent.agent.nodes.explain import case_json
from pa_agent.agent.nodes.record import record
from pa_agent.agent.state import AgentState
from pa_agent.agent.structured import age_on, structured_facts
from pa_agent.config import Settings, load_models
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.guardrails import NoopGuardrails
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import Decision, Outcome
from pa_agent.retrieval import LocalPolicyRetriever
from pa_agent.tools.local import LocalToolBackend
from tests.conftest import CASES_DIR
from tests.llm_fakes import ScriptedTransport, text_response, tool_response

CASE = "C-A2-01"
PATIENT = "pt-C-A2-01"
VISIT = "doc-C-A2-01-visit"
SLEEP = "doc-C-A2-01-sleep"


def bundle(case_id: str = CASE) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((CASES_DIR / case_id / "request_bundle.json").read_text())
    return data


def q(document_id: str, quote: str) -> list[dict[str, str]]:
    return [{"document_id": document_id, "quote": quote}]


def good_facts() -> dict[str, Any]:
    return {
        "clinical_eval_date": {
            "status": "found",
            "value": "2026-04-18",
            "subject": "patient",
            "evidence": q(VISIT, "Date: 2026-04-18"),
        },
        "clinical_eval_assesses_osa": {
            "status": "found",
            "value": True,
            "subject": "patient",
            "evidence": q(VISIT, "clinical evaluation by the treating physician for suspected"),
        },
        "sleep_test_type": {
            "status": "found",
            "value": "PSG",
            "subject": "patient",
            "evidence": q(SLEEP, "attended in-laboratory polysomnography"),
        },
        "sleep_test_channels": {"status": "not_applicable"},
        "sleep_test_date": {
            "status": "found",
            "value": "2026-04-28",
            "subject": "patient",
            "evidence": q(SLEEP, "polysomnography on 2026-04-28"),
        },
        "ahi_or_rdi": {
            "status": "found",
            "value": 6,
            "subject": "patient",
            "evidence": q(SLEEP, "AHI 6 events/hour"),
        },
        "osa_symptoms": {
            "status": "found",
            "value": ["EXCESSIVE_DAYTIME_SLEEPINESS"],
            "subject": "patient",
            "evidence": [
                {
                    "document_id": VISIT,
                    "quote": "The patient reports excessive daytime sleepiness.",
                    "supports": "EXCESSIVE_DAYTIME_SLEEPINESS",
                }
            ],
        },
        "osa_comorbidities": {"status": "searched_none_found", "value": []},
    }


READ_BOTH = [
    tool_response([("list_documents", {"patient_id": PATIENT})], id_prefix="a"),
    tool_response(
        [("read_document", {"document_id": VISIT}), ("read_document", {"document_id": SLEEP})],
        id_prefix="b",
    ),
    text_response("DONE"),
]


def script(
    facts: dict[str, Any] | None = None,
    evidence: list[Any] | None = None,
    extract: list[Any] | None = None,
) -> dict[str, list[Any]]:
    return {
        "evidence_loop": list(READ_BOTH if evidence is None else evidence),
        "extract_facts": extract
        if extract is not None
        else [tool_response([("record_fact_sheet", facts or good_facts())])],
        "extract_facts-repair": [],
        "explain_reviewer_summary": [text_response("- Requested CPAP.\n- AHI 6 with sleepiness.")],
        "explain_provider_letter": [text_response("We reviewed the visit note and sleep study.")],
    }


class Clock:
    """A monotonic clock that advances a fixed step on every reading."""

    def __init__(self, step: float = 0.001) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


@pytest.fixture
def backend(case_warehouse: Warehouse) -> Iterator[LocalToolBackend]:
    yield LocalToolBackend(case_warehouse)


def run(
    backend: LocalToolBackend,
    by_step: dict[str, list[Any]],
    settings: Settings | None = None,
    clock: Clock | None = None,
    request_bundle: dict[str, Any] | None = None,
) -> tuple[AgentState, ScriptedTransport]:
    transport = ScriptedTransport(by_step)
    deps = AgentDeps(
        chat=BedrockChat(transport, load_models().models["haiku"]),
        backend=backend,
        retriever=LocalPolicyRetriever(list(default_policies().policies)),
        guardrails=NoopGuardrails(),
        policies=default_policies(),
        settings=settings or Settings(_env_file=None),
        clock=clock or Clock(),
    )
    return run_agent(deps, request_bundle or bundle(), CASE), transport


def test_happy_path_approves_with_verified_citations(backend: LocalToolBackend) -> None:
    state, transport = run(backend, script())
    decision = state["decision"]
    assert decision.outcome is Outcome.APPROVE and decision.reason_codes == []
    assert {k: v.value for k, v in decision.criteria.items()} == {
        "CPAP-1": "TRUE",
        "CPAP-2": "TRUE",
        "CPAP-3": "TRUE",
        "CPAP-4": "FALSE",
        "CPAP-5": "TRUE",
    }
    assert all(v.verified for v in state["verification"].values())
    assert state["fact_sheet"].facts["patient_age_years"].value == 66  # computed by code
    assert transport.steps() == [
        "evidence_loop",
        "evidence_loop",
        "evidence_loop",
        "extract_facts",
        "explain_reviewer_summary",
        "explain_provider_letter",
    ]
    assert [t.name for t in state["tool_calls"]] == [
        "list_documents",
        "read_document",
        "read_document",
    ]
    assert set(state["documents_seen"]) == {VISIT, SLEEP}
    assert [t.step for t in state["trace"]] == [
        "intake",
        "policy_context",
        "evidence_loop",
        "extract_facts",
        "verify",
        "decide",
        "explain",
        "record",
    ]
    loop = state["trace"][2]
    assert loop.llm_calls == 3 and loop.tokens_in == 300 and loop.cost_usd > 0
    assert state["summary"].startswith("Automated outcome: APPROVE (no reason codes).")
    assert "Status: Approved" in state["provider_letter"]
    assert set(state["prompt_versions"]) == {
        "evidence_system",
        "extract_facts",
        "facts_ncd_240_4",
        "reviewer_summary",
        "provider_letter",
    }
    (event,) = backend.audit
    assert event.event_type == "DECISION_RECORDED" and event.event_id == state["audit_event_id"]
    assert not state.get("errors")


def test_the_cache_point_is_requested_for_the_tool_loop(backend: LocalToolBackend) -> None:
    _, transport = run(backend, script())
    first_step, first_request = transport.sent[0]
    assert first_step == "evidence_loop"
    assert first_request["system"][-1] == {"cachePoint": {"type": "default"}}
    assert "record_decision" not in json.dumps(first_request["toolConfig"])


def test_a_fabricated_quote_routes_to_a_clinician(backend: LocalToolBackend) -> None:
    facts = good_facts()
    facts["ahi_or_rdi"]["value"] = 16
    facts["ahi_or_rdi"]["evidence"] = q(SLEEP, "AHI 16 events/hour")
    state, _ = run(backend, script(facts))
    assert state["decision"].outcome is Outcome.ROUTE_TO_CLINICIAN
    assert state["decision"].reason_codes == ["UNVERIFIED_EVIDENCE"]
    assert "ahi_or_rdi: the cited evidence could not be verified" in case_json(state)


def test_the_tool_loop_stops_at_the_cap(backend: LocalToolBackend) -> None:
    greedy = [
        tool_response(
            [("search_documents", {"patient_id": PATIENT, "query": f"apnea {n}"})] * 2,
            id_prefix=f"t{n}",
        )
        for n in range(5)
    ]
    settings = Settings(_env_file=None, pa_max_tool_calls=3)
    state, transport = run(backend, script(evidence=greedy), settings=settings)
    assert len(state["tool_calls"]) == 3 and state["tool_cap_hit"]
    assert transport.steps().count("evidence_loop") == 2  # stopped without a wasted turn
    assert "cap hit" in state["trace"][2].detail
    # Nothing was read in full, so extraction made no call and every LLM fact is not found.
    assert "extract_facts" not in transport.steps()
    assert state["decision"].outcome is Outcome.PEND_INFO
    assert state["decision"].reason_codes == ["CP000", "CP100"]


def test_overflow_calls_in_one_turn_get_an_error_result(backend: LocalToolBackend) -> None:
    burst = [
        tool_response([("list_documents", {"patient_id": PATIENT})] * 4, id_prefix="x"),
    ]
    settings = Settings(_env_file=None, pa_max_tool_calls=2)
    state, _ = run(backend, script(evidence=burst), settings=settings)
    assert len(state["tool_calls"]) == 2 and state["tool_cap_hit"]


def test_invalid_structured_output_routes_with_processing_error(backend: LocalToolBackend) -> None:
    bad = tool_response([("record_fact_sheet", {"ahi_or_rdi": {"status": "found"}})])
    by_step = script(extract=[bad])
    by_step["extract_facts-repair"] = [bad]
    state, transport = run(backend, by_step)
    assert state["decision"].outcome is Outcome.ROUTE_TO_CLINICIAN
    assert state["decision"].reason_codes == ["PROCESSING_ERROR"]
    assert state["errors"][0].kind == "StructuredOutputError"
    assert [t.step for t in state["trace"]][-4:] == ["extract_facts", "decide", "explain", "record"]
    assert "explain_reviewer_summary" not in transport.steps()  # template, no model call
    assert "Processing error; pended for clinical review" in state["provider_letter"]
    assert backend.audit[-1].details["decision"] == "ROUTE_TO_CLINICIAN"


def test_a_repaired_fact_sheet_is_accepted(backend: LocalToolBackend) -> None:
    broken = good_facts()
    broken["ahi_or_rdi"]["value"] = "six"
    by_step = script(extract=[tool_response([("record_fact_sheet", broken)], id_prefix="r")])
    by_step["extract_facts-repair"] = [tool_response([("record_fact_sheet", good_facts())])]
    state, transport = run(backend, by_step)
    assert state["decision"].outcome is Outcome.APPROVE
    assert "extract_facts-repair" in transport.steps()


def test_a_timeout_routes_with_processing_error(backend: LocalToolBackend) -> None:
    state, _ = run(backend, script(), clock=Clock(step=30.0))
    assert state["decision"].reason_codes == ["PROCESSING_ERROR"]
    assert state["errors"][0].kind == "AgentTimeout"


def test_no_policy_for_the_code_routes_without_any_model_call(backend: LocalToolBackend) -> None:
    request = bundle()
    item = request["entry"][0]["resource"]["item"][0]
    item["productOrService"]["coding"][0]["code"] = "E0470"
    state, transport = run(backend, {}, request_bundle=request)
    assert state["decision"].reason_codes == ["NO_POLICY"]
    assert transport.sent == []
    assert "No coverage policy" in state["summary"]
    assert backend.audit[-1].details["policy_id"] is None


def test_an_invalid_request_routes_with_processing_error(backend: LocalToolBackend) -> None:
    state, transport = run(backend, {}, request_bundle={"resourceType": "Patient"})
    assert state["decision"].reason_codes == ["PROCESSING_ERROR"]
    assert state["errors"][0].step == "intake" and transport.sent == []
    assert backend.audit[-1].case_id == CASE


def test_an_explain_failure_overrides_even_an_approval(backend: LocalToolBackend) -> None:
    by_step = script()
    by_step["explain_reviewer_summary"] = [text_response("cut", stop="max_tokens")]
    state, _ = run(backend, by_step)
    assert state["decision"].reason_codes == ["PROCESSING_ERROR"]
    assert state["errors"][0].step == "explain"
    assert "FAILED RuntimeError; template used" in state["trace"][-2].detail


def test_record_refusal_is_audited_and_falls_back_to_a_route(backend: LocalToolBackend) -> None:
    shaky = Decision(
        outcome=Outcome.APPROVE,
        reason_codes=[],
        criteria={},
        logic_value=None,
        unverified_facts=0,
        all_criteria_met=False,
    )
    deps = AgentDeps(
        chat=BedrockChat(ScriptedTransport({}), load_models().models["haiku"]),
        backend=backend,
        retriever=LocalPolicyRetriever([]),
        guardrails=NoopGuardrails(),
        policies=default_policies(),
        settings=Settings(_env_file=None),
    )
    update = record({"case_id": CASE, "decision": shaky, "summary": "s"}, deps)
    assert update["decision"].reason_codes == ["PROCESSING_ERROR"]
    assert [e.event_type for e in backend.audit] == ["POLICY_BLOCKED", "DECISION_RECORDED"]
    assert update["audit_event_id"] == backend.audit[-1].event_id


def test_explain_input_has_verified_quotes_but_no_raw_documents(backend: LocalToolBackend) -> None:
    state, transport = run(backend, script())
    summary_request = dict(transport.sent)["explain_reviewer_summary"]
    sent = json.dumps(summary_request)
    assert "AHI 6 events/hour" in sent  # a verified quote
    assert "Physical Examination" not in sent  # raw note text never reaches explain


def test_structured_facts_come_from_encounters(backend: LocalToolBackend) -> None:
    policy = default_policies().policies["NCD-240.2"]
    inpatient = structured_facts(policy, parse_pas_request(bundle("O-A1-04")), backend)
    assert inpatient["is_inpatient_test"].value is True
    assert inpatient["discharge_date"].value == "2026-08-14"
    outpatient = structured_facts(policy, parse_pas_request(bundle("O-A1-01")), backend)
    assert outpatient["is_inpatient_test"].value is False
    assert outpatient["discharge_date"].status == "not_found"
    no_test = structured_facts(policy, parse_pas_request(bundle("O-P1-01")), backend)
    assert no_test["is_inpatient_test"].value is False


def test_structured_age_and_unknown_facts() -> None:
    from datetime import date

    assert age_on(date(1960, 5, 2), date(2026, 5, 1)) == 65
    assert age_on(date(1960, 5, 2), date(2026, 5, 2)) == 66


def test_labels_agree_with_structured_facts_for_every_case(backend: LocalToolBackend) -> None:
    """Code-computed facts must match the hand-made labels in every one of the 70 cases."""
    policies = default_policies()
    for label_path in sorted(CASES_DIR.glob("*/label.json")):
        label = json.loads(label_path.read_text())
        policy = policies.policies[label["policy_id"]]
        request = parse_pas_request(bundle(label["case_id"]))
        for name, fact in structured_facts(policy, request, backend).items():
            expected = label["expected_facts"][name]
            actual = fact.value if fact.status == "found" else None
            assert actual == expected, (label["case_id"], name)
