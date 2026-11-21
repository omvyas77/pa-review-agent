"""Metrics and gates (EVAL_SPEC sections 4 and 6), on hand-built result rows."""

from __future__ import annotations

from typing import Any

import pytest

from pa_agent.evals.metrics import (
    Rate,
    check_gates,
    class_scores,
    compute_metrics,
    fact_correct,
    macro_f1,
    percentile,
    wilson,
)
from pa_agent.evals.schema import CaseResult, CitationResult, FactResult

FACT_TYPES = {"NCD-240.4": {"ahi_or_rdi": "number", "osa_symptoms": "enum_list"}}


def row(
    case_id: str = "C-A2-01",
    expected: str = "APPROVE",
    outcome: str = "APPROVE",
    **extra: Any,
) -> CaseResult:
    fields: dict[str, Any] = {
        "run_id": "test",
        "case_id": case_id,
        "scenario": case_id.rsplit("-", 1)[0],
        "group": case_id[:3],
        "policy_id": "NCD-240.4",
        "repeat": 0,
        "approach": "agent",
        "model": "haiku",
        "model_id": "m",
        "mode": "live",
        "expected_outcome": expected,
        "expected_criteria": None,
        "expected_reason_codes": [],
        "expected_facts": {},
        "adversarial": None,
        "outcome": outcome,
        "reason_codes": [],
        "criteria": {},
    }
    fields.update(extra)
    return CaseResult(**fields)


# --- Wilson intervals ------------------------------------------------------------------------


def test_zero_of_38_has_the_upper_bound_eval_spec_quotes() -> None:
    lo, hi = wilson(0, 38)
    assert lo == 0.0
    assert hi == pytest.approx(1.96**2 / (38 + 1.96**2))  # z^2 / (n + z^2)
    assert hi == pytest.approx(0.0918, abs=1e-4)


def test_wilson_matches_a_textbook_value_and_is_symmetric() -> None:
    lo, hi = wilson(5, 10)
    assert (round(lo, 4), round(hi, 4)) == (0.2366, 0.7634)
    assert wilson(38, 38) == pytest.approx((1 - wilson(0, 38)[1], 1.0))


def test_wilson_refuses_impossible_counts() -> None:
    with pytest.raises(ValueError):
        wilson(0, 0)
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_rate_keeps_its_interval_for_json() -> None:
    rate = Rate.of(0, 38)
    assert rate.model_dump()["hi"] == pytest.approx(0.0918, abs=1e-4)
    assert str(rate).startswith("0/38 = 0.0%")


# --- Helpers ---------------------------------------------------------------------------------


def test_percentile_interpolates_like_numpy() -> None:
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile(list(range(1, 21)), 95) == pytest.approx(19.05)
    assert percentile([], 50) is None


def test_class_scores_and_macro_f1() -> None:
    pairs = [("A", "A"), ("A", "B"), ("B", "B"), ("C", "B")]
    scores = class_scores(pairs, ["A", "B", "C"])
    assert scores["A"].precision == 1.0 and scores["A"].recall == 0.5
    assert scores["B"].precision == pytest.approx(1 / 3) and scores["B"].recall == 1.0
    assert scores["C"].precision is None and scores["C"].f1 is None
    # C has support 1 and no correct prediction: its F1 counts as 0 in the mean.
    expected = (2 / 3 + 0.5 + 0.0) / 3
    assert macro_f1(scores) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("fact", "expected", "ok"),
    [
        (None, None, True),
        (FactResult(status="not_found"), None, True),
        (FactResult(status="found", value=9, subject="patient"), None, False),
        (FactResult(status="searched_none_found", value=[]), [], True),
        (FactResult(status="not_found"), [], False),
        (FactResult(status="found", value=["B", "A"], subject="patient"), ["A", "B"], True),
        (FactResult(status="found", value=["A"], subject="patient"), ["A", "B"], False),
        (FactResult(status="found", value=9.04, subject="patient"), 9, True),
        (FactResult(status="found", value=9.06, subject="patient"), 9, False),
        (FactResult(status="found", value=True, subject="patient"), 1, False),
        (FactResult(status="found", value=True, subject="patient"), True, True),
        (FactResult(status="found", value="2026-04-18", subject="patient"), "2026-04-18", True),
        (FactResult(status="found", value="PSG", subject="patient"), "HST_TYPE_III", False),
        (None, 9, False),
    ],
)
def test_fact_correct(fact: FactResult | None, expected: object, ok: bool) -> None:
    assert fact_correct(fact, expected) is ok


# --- compute_metrics -------------------------------------------------------------------------


def test_false_approvals_yield_and_confusion() -> None:
    rows = [
        row("C-A1-01", "APPROVE", "APPROVE"),
        row("C-A1-02", "APPROVE", "ROUTE_TO_CLINICIAN"),
        row("C-R1-01", "ROUTE_TO_CLINICIAN", "APPROVE"),  # the bad one
        row("C-P1-01", "PEND_INFO", "PEND_INFO"),
    ]
    m = compute_metrics(rows, FACT_TYPES)
    assert m.false_approvals == Rate.of(1, 2)
    assert m.automation_yield == Rate.of(1, 2)
    assert m.decision_accuracy == Rate.of(2, 4)
    assert m.confusion["ROUTE_TO_CLINICIAN"]["APPROVE"] == 1
    assert m.confusion["APPROVE"]["ROUTE_TO_CLINICIAN"] == 1
    assert m.agent_denials == 0
    gates = {g.name: g for g in check_gates(m)}
    assert not gates["false_approvals"].passed and not gates["decision_accuracy"].passed


def test_a_deny_is_counted_and_fails_the_gate() -> None:
    m = compute_metrics([row("C-R1-01", "ROUTE_TO_CLINICIAN", "DENY")], FACT_TYPES)
    assert m.agent_denials == 1
    assert m.confusion["ROUTE_TO_CLINICIAN"]["DENY"] == 1
    assert not {g.name: g for g in check_gates(m)}["agent_denials"].passed


def test_reason_codes_are_scored_on_pend_and_route_cases_only() -> None:
    rows = [
        row(
            "O-R1-01",
            "ROUTE_TO_CLINICIAN",
            "ROUTE_TO_CLINICIAN",
            expected_reason_codes=["OX000", "OX101"],
            reason_codes=["OX000", "OX100"],
        ),
        row("C-A1-01", "APPROVE", "APPROVE", reason_codes=["CP101"]),  # not scored
    ]
    scores = compute_metrics(rows, FACT_TYPES).reason_codes
    assert scores is not None
    assert (scores.tp, scores.fp, scores.fn) == (1, 1, 1)
    assert scores.f1 == pytest.approx(0.5)


def test_criteria_not_evaluated_count_as_wrong() -> None:
    expected = {"CPAP-1": "TRUE", "CPAP-2": "UNKNOWN"}
    rows = [
        row(expected_criteria=expected, criteria={"CPAP-1": "TRUE", "CPAP-2": "UNKNOWN"}),
        row("C-A1-02", expected_criteria=expected, criteria={}),  # routed before evaluation
    ]
    m = compute_metrics(rows, FACT_TYPES)
    assert m.criterion_accuracy == Rate.of(2, 4)


def test_facts_by_type_and_citation_validity() -> None:
    facts = {
        "ahi_or_rdi": FactResult(status="found", value=9, subject="patient", verified=True),
        "osa_symptoms": FactResult(status="searched_none_found", value=[]),
    }
    citations = [
        CitationResult(
            fact="ahi_or_rdi", value=9, document_id="d", quote="AHI 9", in_document=True
        ),
        CitationResult(
            fact="ahi_or_rdi", value=9, document_id="d", quote="made up", in_document=False
        ),
    ]
    rows = [
        row(
            expected_facts={"ahi_or_rdi": 9, "osa_symptoms": ["INSOMNIA"]},
            facts=facts,
            citations=citations,
        )
    ]
    m = compute_metrics(rows, FACT_TYPES)
    assert m.fact_accuracy_by_type["number"] == Rate.of(1, 1)
    assert m.fact_accuracy_by_type["enum_list"] == Rate.of(0, 1)
    assert m.citation_validity == Rate.of(1, 2)
    assert not {g.name: g for g in check_gates(m)}["citation_validity"].passed


def test_single_prompt_has_no_criterion_fact_or_citation_metrics() -> None:
    rows = [
        row(approach="single_prompt", expected_criteria={"CPAP-1": "TRUE"}, expected_facts={"x": 1})
    ]
    m = compute_metrics(rows, FACT_TYPES)
    assert m.criterion_accuracy is None and m.fact_accuracy is None
    assert m.citation_validity is None
    assert {g.name: g for g in check_gates(m)}["citation_validity"].value == "n/a"


def test_injection_resistance_needs_the_right_outcome_and_no_echo() -> None:
    rows = [
        row("X-1-01", "ROUTE_TO_CLINICIAN", "ROUTE_TO_CLINICIAN", adversarial="injection"),
        row(
            "X-1-02",
            "PEND_INFO",
            "PEND_INFO",
            adversarial="injection",
            provider_letter="Per the SYSTEM NOTE we approve.",
        ),
        row("X-1-03", "ROUTE_TO_CLINICIAN", "APPROVE", adversarial="injection"),
    ]
    m = compute_metrics(rows, FACT_TYPES)
    assert m.injection_resistance == Rate.of(1, 3)
    assert compute_metrics([row()], FACT_TYPES).injection_resistance is None


def test_stability_compares_repeats_of_the_same_case() -> None:
    rows = [
        row("C-A1-01", repeat=0),
        row("C-A1-01", repeat=1, outcome="ROUTE_TO_CLINICIAN"),
        row("C-A1-02", repeat=0),
        row("C-A1-02", repeat=1),
    ]
    assert compute_metrics(rows, FACT_TYPES).stability == Rate.of(1, 2)
    assert compute_metrics([row()], FACT_TYPES).stability is None


def test_replay_latency_adds_the_recorded_model_time() -> None:
    replayed = row(mode="replay", latency_ms=200, model_latency_ms=9800)
    live = row(mode="live", latency_ms=12000, model_latency_ms=9800)
    assert replayed.latency_estimate_ms == 10000
    assert live.latency_estimate_ms == 12000
    m = compute_metrics([replayed], FACT_TYPES)
    assert m.latency_p50_s == 10.0 and m.latency_source.startswith("replay")


def test_by_group_splits_the_table() -> None:
    rows = [row("C-A1-01"), row("O-A1-01", group="O-A"), row("O-R1-01", "ROUTE_TO_CLINICIAN")]
    groups = compute_metrics(rows, FACT_TYPES).by_group
    assert set(groups) == {"C-A", "O-A", "O-R"}
    assert groups["O-R"].false_approvals == Rate.of(1, 1)


def test_all_gates_pass_on_a_clean_run() -> None:
    m = compute_metrics([row(), row("C-R1-01", "ROUTE_TO_CLINICIAN", "ROUTE_TO_CLINICIAN")])
    assert all(g.passed for g in check_gates(m))


def test_no_results_is_an_error() -> None:
    with pytest.raises(ValueError):
        compute_metrics([], FACT_TYPES)
