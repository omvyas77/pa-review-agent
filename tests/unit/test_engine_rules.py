"""Rule-level engine tests on a small made-up policy, covering every operator and type guard."""

from __future__ import annotations

import math

import pytest

from pa_agent.policies.engine import decide
from pa_agent.policies.logic import Tri
from pa_agent.policies.schema import (
    UNVERIFIED_EVIDENCE,
    FactSheet,
    FactValue,
    Outcome,
    Policy,
)
from tests.builders import NOT_FOUND, found, verify_all

TOY = Policy.model_validate(
    {
        "policy_id": "TOY-1",
        "title": "Toy policy",
        "source_url": "https://example.invalid",
        "version": "1",
        "version_effective": "2026-01-01",
        "verified_on": None,
        "hcpcs": ["X0000"],
        "assumptions": [],
        "facts": {
            "n": {"type": "number", "source": "llm", "missing_reason_code": "M-N"},
            "d": {"type": "date", "source": "llm", "missing_reason_code": "M-D"},
            "b": {"type": "boolean", "source": "llm", "missing_reason_code": "M-B"},
            "e": {
                "type": "enum",
                "source": "llm",
                "values": ["A", "B"],
                "missing_reason_code": "M-E",
            },
            "l": {
                "type": "enum_list",
                "source": "llm",
                "values": ["X", "Y"],
                "missing_reason_code": "M-L",
            },
        },
        "criteria": [
            {
                "id": "GT",
                "text": "n > 1",
                "rule": {"op": ">", "fact": "n", "value": 1},
                "source_quote": "q",
            },
            {
                "id": "LT",
                "text": "n < 9",
                "rule": {"op": "<", "fact": "n", "value": 9},
                "source_quote": "q",
            },
            {
                "id": "BOOL",
                "text": "b == true",
                "rule": {"op": "==", "fact": "b", "value": True},
                "source_quote": "q",
            },
            {
                "id": "ENUM",
                "text": "e not B",
                "rule": {"op": "not_in", "fact": "e", "values": ["B"], "reason_if_false": "R-E"},
                "source_quote": "q",
            },
            {
                "id": "LIST",
                "text": "l has X",
                "rule": {"op": "intersects", "fact": "l", "values": ["X"]},
                "source_quote": "q",
            },
            {
                "id": "DATE",
                "text": "d exists",
                "rule": {"op": "exists", "fact": "d"},
                "source_quote": "q",
            },
        ],
        "logic": {"all": ["GT", "LT", "BOOL", "ENUM", "LIST", "DATE"]},
        "preferences": [],
        "reason_code_suppression": {},
    }
)

GOOD = {
    "n": found(5),
    "d": found("2026-03-01"),
    "b": found(True),
    "e": found("A"),
    "l": found(["X"]),
}


def decide_toy(**overrides: FactValue) -> tuple[Outcome, dict[str, Tri], list[str]]:
    sheet = FactSheet(policy_id="TOY-1", facts={**GOOD, **overrides})
    decision = decide(TOY, sheet, verify_all(sheet))
    return decision.outcome, decision.criteria, decision.reason_codes


def test_all_operators_pass_on_good_values() -> None:
    outcome, criteria, _ = decide_toy()
    assert outcome is Outcome.APPROVE
    assert set(criteria.values()) == {Tri.TRUE}


@pytest.mark.parametrize(("n", "failing"), [(1, "GT"), (9, "LT")])
def test_strict_comparisons(n: int, failing: str) -> None:
    _, criteria, _ = decide_toy(n=found(n))
    assert criteria[failing] is Tri.FALSE


def test_boolean_equality_and_not_in() -> None:
    outcome, criteria, codes = decide_toy(b=found(False), e=found("B"))
    assert outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria["BOOL"] is Tri.FALSE
    assert criteria["ENUM"] is Tri.FALSE
    # BOOL fails first in the logic's all() and has no code; ENUM's R-E comes after it.
    assert codes == []


def test_unknown_inputs_pend_with_their_missing_codes() -> None:
    outcome, criteria, codes = decide_toy(n=NOT_FOUND, d=NOT_FOUND)
    assert outcome is Outcome.PEND_INFO
    assert criteria["DATE"] is Tri.UNKNOWN
    assert codes == ["M-D", "M-N"]


@pytest.mark.parametrize(
    ("fact", "bad_value"),
    [
        ("n", True),  # a bool is not a number, even though Python says True == 1
        ("n", math.inf),
        ("n", math.nan),
        ("n", "5"),
        ("d", 20260301),
        ("d", "03/01/2026"),
        ("b", "yes"),
        ("e", "C"),
        ("e", 1),
        ("l", ["Z"]),
        ("l", "X"),
    ],
)
def test_values_that_do_not_fit_the_fact_type_are_unverified(fact: str, bad_value: object) -> None:
    outcome, criteria, codes = decide_toy(**{fact: found(bad_value)})  # type: ignore[arg-type]
    assert outcome is Outcome.ROUTE_TO_CLINICIAN
    assert codes == [UNVERIFIED_EVIDENCE]
    assert criteria == {}


def test_a_processing_error_routes_to_a_clinician() -> None:
    from pa_agent.policies.engine import processing_error
    from pa_agent.policies.schema import PROCESSING_ERROR, Outcome

    decision = processing_error()
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == [PROCESSING_ERROR]
    assert not decision.all_criteria_met and decision.logic_value is None
