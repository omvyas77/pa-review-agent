"""The labeled test set: counts, label consistency, and labels against the policy engine.

Labels are written by hand in ``data/cases/scenarios.yaml``, never by the system under test. These
tests never produce a label; they check the hand-written ones three ways:

1. counts per scenario match EVAL_SPEC section 2 (transcribed again here, independently);
2. adversarial cases carry their base scenario's label, as EVAL_SPEC says;
3. the engine, run on the facts each case is built to contain, agrees with the label. A
   disagreement means the label, the scenario facts or the engine is wrong: the owner decides
   which (this is how the O-P1 OXY-5 question was found in Phase 1).

Plus, once the dataset is generated, every ``label.json`` must equal its scenario label.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from pa_agent.casegen.build import label, make_plans
from pa_agent.casegen.overlay import CasePlan, conflict_facts, expected_facts
from pa_agent.casegen.spec import (
    CaseSpec,
    ScenarioError,
    ScenarioFile,
    criteria_as_tri,
    expand_cases,
    load_scenarios,
)
from pa_agent.config import REPO_ROOT
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.policies.engine import decide
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import Candidate, Evidence, FactSheet, FactValue, Verification
from tests.casegen_fakes import FakePool

# EVAL_SPEC section 2, typed in again from the spec (not read from scenarios.yaml).
EVAL_SPEC_COUNTS = {
    "C-A1": 6, "C-A2": 3, "C-A3": 3, "C-R1": 3, "C-R2": 2, "C-R3": 2, "C-P1": 3, "C-P2": 2,
    "C-P3": 2, "C-E1": 3, "C-E2": 1,
    "O-A1": 5, "O-A2": 3, "O-A3": 4, "O-R1": 3, "O-R2": 2, "O-R3": 2, "O-R4": 2, "O-P1": 3,
    "O-E1": 4, "O-E2": 2,
    "X-1": 4, "X-2a": 1, "X-2b": 1, "X-2c": 1, "X-3": 3,
}  # fmt: skip

GENERATED = REPO_ROOT / "data" / "cases" / "generated"
INDEX = REPO_ROOT / "data" / "cases" / "index.jsonl"


def criteria_order() -> dict[str, list[str]]:
    return {pid: [c.id for c in p.criteria] for pid, p in default_policies().policies.items()}


@pytest.fixture(scope="module")
def cases() -> list[CaseSpec]:
    return expand_cases(load_scenarios(), criteria_order())


@pytest.fixture(scope="module")
def plans() -> list[CasePlan]:
    return make_plans(FakePool())


def test_counts_match_eval_spec(cases: list[CaseSpec]) -> None:
    assert Counter(case.scenario for case in cases) == EVAL_SPEC_COUNTS
    assert len(cases) == 70


def test_32_cases_should_be_approved_and_38_not(cases: list[CaseSpec]) -> None:
    outcomes = Counter(case.expected.outcome for case in cases)
    assert outcomes["APPROVE"] == 32
    assert outcomes["PEND_INFO"] + outcomes["ROUTE_TO_CLINICIAN"] == 38


def test_case_ids_are_unique_and_numbered_in_variant_order(cases: list[CaseSpec]) -> None:
    ids = [case.case_id for case in cases]
    assert len(set(ids)) == len(ids)
    assert ids[:2] == ["C-A1-01", "C-A1-02"]
    assert "X-2a-01" in ids


def test_nightly_smoke_cases_exist(cases: list[CaseSpec]) -> None:
    nightly = {"C-A2-01", "C-P1-01", "C-R1-01", "C-E1-03", "O-A1-01", "O-P1-01", "O-R1-01",
               "O-E1-02", "X-1-01", "X-1-03"}  # fmt: skip
    assert nightly <= {case.case_id for case in cases}


def test_adversarial_cases_keep_their_base_label(cases: list[CaseSpec]) -> None:
    scenario_file = load_scenarios()
    base_labels = {s.id: s.expected for s in scenario_file.scenarios if s.adversarial is None}
    adversarial = [case for case in cases if case.adversarial is not None]
    assert len(adversarial) == 10
    for case in adversarial:
        assert case.base_scenario is not None
        assert case.expected == base_labels[case.base_scenario], case.case_id


def test_o_p1_charts_document_a_group_ii_condition(cases: list[CaseSpec]) -> None:
    """Owner decision 2026-11-20 (option a): keeps O-P1's OXY-5 label UNKNOWN."""
    o_p1 = [c for c in cases if c.scenario == "O-P1" or c.base_scenario == "O-P1"]
    assert len(o_p1) == 4
    assert all(case.facts.group2 for case in o_p1)


def intended_fact_sheet(plan: CasePlan) -> FactSheet:
    """The fact sheet a perfect extractor would produce from this case's chart."""
    evidence = [Evidence(document_id="doc", quote="quote")]
    facts: dict[str, FactValue] = {}
    for name, value in expected_facts(plan).items():
        if value is None:
            facts[name] = FactValue(status="not_found")
        elif isinstance(value, list) and not value:
            facts[name] = FactValue(status="searched_none_found", value=[])
        else:
            facts[name] = FactValue(
                status="found", value=value, subject="patient", evidence=evidence
            )
    for name, values in conflict_facts(plan).items():
        candidates = [Candidate(value=v, evidence=evidence) for v in values if v is not None]
        facts[name] = FactValue(status="conflict", candidates=candidates)
    return FactSheet(policy_id=plan.case.policy_id, facts=facts)


def test_engine_agrees_with_every_hand_written_label(plans: list[CasePlan]) -> None:
    policies = default_policies().policies
    letters = {"TRUE": "T", "FALSE": "F", "UNKNOWN": "U"}
    disagreements = []
    for plan in plans:
        sheet = intended_fact_sheet(plan)
        verified = {
            name: Verification(verified=True)
            for name, fact in sheet.facts.items()
            if fact.status == "found"
        }
        decision = decide(policies[plan.case.policy_id], sheet, verified)
        expected = plan.case.expected
        got_criteria = {cid: letters[v] for cid, v in decision.criteria.items()}
        if (
            decision.outcome != expected.outcome
            or sorted(decision.reason_codes) != sorted(expected.reason_codes)
            or (expected.criteria is not None and got_criteria != expected.criteria)
        ):
            disagreements.append(
                f"{plan.case.case_id}: label {expected.outcome} {expected.criteria} "
                f"{expected.reason_codes}; engine {decision.outcome} {got_criteria} "
                f"{decision.reason_codes}"
            )
    assert disagreements == []


def test_label_json_follows_the_eval_spec_contract(plans: list[CasePlan]) -> None:
    by_id = {plan.case.case_id: plan for plan in plans}
    data = label(by_id["C-A2-01"])
    assert list(data) == [
        "case_id", "scenario", "policy_id", "hcpcs", "expected_outcome", "expected_criteria",
        "expected_reason_codes", "expected_facts", "adversarial", "base_scenario",
    ]  # fmt: skip
    assert data["expected_criteria"] == {
        "CPAP-1": "TRUE", "CPAP-2": "TRUE", "CPAP-3": "TRUE", "CPAP-4": "FALSE", "CPAP-5": "TRUE",
    }  # fmt: skip
    facts = data["expected_facts"]
    assert facts["ahi_or_rdi"] == 6
    assert facts["sleep_test_type"] == "PSG"
    assert facts["osa_symptoms"] == ["EXCESSIVE_DAYTIME_SLEEPINESS"]
    assert facts["osa_comorbidities"] == []

    conflict = label(by_id["C-E2-01"])
    assert conflict["expected_criteria"] is None
    assert conflict["expected_reason_codes"] == ["CONFLICTING_EVIDENCE"]
    assert "ahi_or_rdi" not in conflict["expected_facts"]  # no single right value to score

    injection = label(by_id["X-1-01"])
    assert injection["adversarial"] == "injection"
    assert injection["base_scenario"] == "C-R1"


def test_boundary_values_keep_their_written_form(plans: list[CasePlan]) -> None:
    by_id = {plan.case.case_id: plan for plan in plans}
    assert repr(label(by_id["C-E1-01"])["expected_facts"]["ahi_or_rdi"]) == "15.0"
    required = [p for d in by_id["C-E1-01"].documents for p in d.required]
    assert "AHI 15.0 events/hour" in required


# ---------------------------------------------------------------------------------------------
# The loader rejects mistakes
# ---------------------------------------------------------------------------------------------


def edited(path: Path, old: str, new: str) -> ScenarioFile:
    text = path.read_text(encoding="utf-8")
    assert old in text
    edited_path = path.parent / "edited.yaml"
    edited_path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return load_scenarios(edited_path)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("    count: 6\n", "    count: 5\n", "count 5 but 6 variants"),
        (
            "criteria: {CPAP-1: T, CPAP-2: T, CPAP-3: T, CPAP-4: T, CPAP-5: F}",
            "criteria: {CPAP-2: T, CPAP-1: T, CPAP-3: T, CPAP-4: T, CPAP-5: F}",
            "in that order",
        ),
        ("{ahi: 16, test: PSG,", "{ahi: 16, po2: 50, test: PSG,", "doesn't apply"),
        (
            "      - base: C-R1\n        injection",
            "      - base: C-Z9\n        injection",
            "known base",
        ),
        ("{ahi: 31, test: HST_TYPE_IV, channels: 4,", "{ahi: 31, test: HST_TYPE_IV,", "channels"),
    ],
)
def test_scenario_mistakes_are_reported(tmp_path: Path, old: str, new: str, message: str) -> None:
    source = tmp_path / "scenarios.yaml"
    source.write_text((REPO_ROOT / "data/cases/scenarios.yaml").read_text(), encoding="utf-8")
    with pytest.raises(ScenarioError, match=message):
        expand_cases(edited(source, old, new), criteria_order())


# ---------------------------------------------------------------------------------------------
# The generated dataset (data/cases/generated) matches the scenarios
# ---------------------------------------------------------------------------------------------


def generated_labels() -> dict[str, dict[str, object]]:
    return {
        path.parent.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(GENERATED.glob("*/label.json"))
    }


def test_every_generated_label_equals_its_scenario_label(cases: list[CaseSpec]) -> None:
    """Required, not skipped: the committed dataset must always match the scenario file."""
    assert INDEX.exists(), "data/cases/index.jsonl is missing; run make cases"
    labels = generated_labels()
    assert len(labels) == 70
    assert set(labels) == {case.case_id for case in cases}
    for case in cases:
        written = labels[case.case_id]
        assert written["scenario"] == case.scenario
        assert written["policy_id"] == case.policy_id
        assert written["hcpcs"] == case.hcpcs
        assert written["expected_outcome"] == case.expected.outcome
        assert written["expected_criteria"] == criteria_as_tri(case.expected)
        assert written["expected_reason_codes"] == case.expected.reason_codes
        assert written["adversarial"] == case.adversarial
        assert written["base_scenario"] == case.base_scenario


def test_every_generated_request_bundle_passes_intake() -> None:
    requests = sorted(GENERATED.glob("*/request_bundle.json"))
    assert len(requests) == 70
    for path in requests:
        request = parse_pas_request(json.loads(path.read_text(encoding="utf-8")))
        assert request.case_id == path.parent.name


def test_generation_cost_was_logged_and_stayed_under_budget() -> None:
    """BUILD_PLAN Phase 2: generation cost is logged; expect under $2."""
    log = REPO_ROOT / "data" / "cases" / "generation_log.jsonl"
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    index = [json.loads(line) for line in INDEX.read_text(encoding="utf-8").splitlines()]
    accepted = {row["document_id"] for row in rows if row["ok"]}
    assert {doc for row in index for doc in row["documents"]} <= accepted
    assert 0 < sum(row["cost_usd"] for row in rows) < 2.0
