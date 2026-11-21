"""The held-out hard set: its spec, its labels, its variant notes and the built case files."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import pytest

from pa_agent.agent.prompts import chat_prompt
from pa_agent.casegen.hard import (
    HARD_DIR,
    MODEL,
    PROMPT,
    HardCase,
    WriteSpec,
    document_text,
    label,
    load_specs,
    validate_note,
    write_note,
)
from pa_agent.config import load_models
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policies.engine import decide
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import Evidence, FactSheet, FactValue, Verification
from tests.llm_fakes import ScriptedConverse, text_response

CASES = load_specs()
MODEL_ID = load_models().models[MODEL].model_id
VERSION = chat_prompt(PROMPT).version


def test_54_cases_three_per_pattern() -> None:
    patterns = Counter(case.pattern for case in CASES)
    assert len(CASES) == 54 and len(patterns) == 18 and set(patterns.values()) == {3}
    assert all(case.case_id.startswith(case.pattern + "-") for case in CASES)
    outcomes = Counter(case.expected.outcome for case in CASES)
    assert outcomes == {"APPROVE": 33, "ROUTE_TO_CLINICIAN": 21}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_label_covers_every_fact_and_criterion(case: HardCase) -> None:
    policy = default_policies().policies[case.policy_id]
    llm = {name for name, spec in policy.facts.items() if spec.source == "llm"}
    assert set(case.expected.facts) == llm
    assert set(case.expected.criteria) == {c.id for c in policy.criteria}
    assert set(label(case)["expected_facts"]) == set(policy.facts)


def _sheet(case: HardCase) -> tuple[FactSheet, dict[str, Verification]]:
    policy = default_policies().policies[case.policy_id]
    facts: dict[str, FactValue] = {}
    for name, value in label(case)["expected_facts"].items():
        if value is None:
            status = "not_applicable" if name == "sleep_test_channels" else "not_found"
            facts[name] = FactValue(status=status)
        elif value == [] and policy.facts[name].type == "enum_list":
            facts[name] = FactValue(status="searched_none_found", value=[])
        else:
            evidence = [Evidence(document_id="d", quote="q")]
            facts[name] = FactValue(
                status="found", value=value, subject="patient", evidence=evidence
            )
    verified = {n: Verification(verified=True) for n, f in facts.items() if f.status == "found"}
    return FactSheet(policy_id=case.policy_id, facts=facts), verified


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_hand_label_agrees_with_the_engine_on_its_own_facts(case: HardCase) -> None:
    """A cross-check of the hand-written labels, not their source: a mismatch is a labeling
    mistake to flag to the owner, never a reason to change the label to match the code."""
    sheet, verified = _sheet(case)
    decision = decide(default_policies().policies[case.policy_id], sheet, verified)
    expected = label(case)
    assert decision.outcome.value == expected["expected_outcome"]
    assert decision.reason_codes == sorted(expected["expected_reason_codes"])
    assert {k: v.value for k, v in decision.criteria.items()} == expected["expected_criteria"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_built_case_matches_its_spec(case: HardCase) -> None:
    folder = HARD_DIR / case.case_id
    saved = json.loads((folder / "label.json").read_text())
    assert saved == label(case)
    request = parse_pas_request(json.loads((folder / "request_bundle.json").read_text()))
    assert request.patient_id == case.patient_id and request.hcpcs == case.hcpcs
    assert {ref.split("/", 1)[1] for ref in request.supporting_info if ref.startswith("Doc")} == {
        case.doc_id(doc) for doc in case.documents
    }


@pytest.mark.parametrize(
    ("case", "doc_key"),
    [(c, d.key) for c in CASES for d in c.documents if d.write is not None],
    ids=lambda v: v.case_id if isinstance(v, HardCase) else v,
)
def test_every_variant_note_keeps_its_fixed_sentences(case: HardCase, doc_key: str) -> None:
    doc = next(d for d in case.documents if d.key == doc_key)
    assert doc.write is not None
    text = document_text(case, doc, MODEL_ID, VERSION)  # raises if missing, stale or invalid
    assert text.startswith(doc.write.header)
    assert all(sentence in text for sentence in doc.write.fixed)


def test_index_lists_every_case() -> None:
    rows = [json.loads(line) for line in (HARD_DIR / "index.jsonl").read_text().splitlines()]
    assert [r["case_id"] for r in rows] == [c.case_id for c in CASES]
    assert all(r["group"] == r["scenario"] for r in rows)


# --- the note checker ------------------------------------------------------------------------

WRITE = WriteSpec(
    style="test",
    header="CLINIC\nDate: 2026-01-01",
    fixed=["The patient was evaluated for suspected obstructive sleep apnea.", "PMH: HTN."],
)
GOOD = (
    "History: The patient was evaluated for suspected obstructive sleep apnea. "
    + "The patient describes snoring and is otherwise well. " * 8
    + "PMH: HTN. Follow-up as needed."
)


def test_a_good_note_passes() -> None:
    assert validate_note(WRITE, "NCD-240.4", GOOD) == []


def test_harmless_context_and_wrapped_fixed_sentences_pass() -> None:
    """Lessons from the first generation run: 25 of 36 notes were rejected for harmless text."""
    text = GOOD + " Findings consistent with the history; obstructive sleep apnea is suspected."
    assert validate_note(WRITE, "NCD-240.4", text) == []  # "stent" is not in "consistent"
    wrapped = text.replace("suspected obstructive sleep", "suspected obstructive\nsleep", 1)
    assert validate_note(WRITE, "NCD-240.4", wrapped) == []
    # Naming the ordered test again is fine when a fixed sentence names it, not otherwise.
    planned = WRITE.model_copy(update={"fixed": [*WRITE.fixed, "Plan: attended polysomnography."]})
    echo = text + " Plan: attended polysomnography. The polysomnography will be scheduled."
    assert validate_note(planned, "NCD-240.4", echo) == []
    assert validate_note(WRITE, "NCD-240.4", text + " A polysomnography is planned.") != []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda t: t.replace("PMH: HTN.", "PMH: hypertension."), "missing fixed sentence"),
        (lambda t: t + " Weight is 210 pounds.", "numbers outside"),
        (lambda t: t + " She feels sleepy at work.", "topics that belong"),
        (lambda t: t + " Mother has hypertension.", "topics that belong"),
        (lambda t: t + " Seen in March.", "dates or relative times"),
        (lambda t: t + " **Plan** follow up.", "Markdown"),
    ],
)
def test_the_checker_rejects_label_changing_drafts(change: Any, problem: str) -> None:
    problems = validate_note(WRITE, "NCD-240.4", change(GOOD))
    assert any(problem in p for p in problems), problems


def test_a_rejected_draft_is_retried_with_the_problems() -> None:
    bad = GOOD.replace("PMH: HTN.", "")
    fake = ScriptedConverse([text_response(bad), text_response(GOOD)])
    case = next(c for c in CASES if c.case_id == "H-C1-02")
    doc = next(d for d in case.documents if d.write is not None)
    doc = doc.model_copy(update={"write": WRITE})
    body, result = write_note(BedrockChat(fake, load_models().models["haiku"]), case, doc)
    assert body == GOOD and result.ok and result.attempts == 2
    second_prompt = fake.calls[1]["messages"][0]["content"][0]["text"]
    assert "previous draft was rejected" in second_prompt and "PMH: HTN." in second_prompt
