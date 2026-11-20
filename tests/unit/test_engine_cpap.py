"""CPAP (NCD 240.4): one hand-written fact sheet per decision path, plus boundary values.

Expected criteria strings use the eval spec's notation (CPAP-1 to CPAP-5, T/F/U).
"""

from __future__ import annotations

import pytest

from pa_agent.policies.engine import decide
from pa_agent.policies.schema import (
    CONFLICTING_EVIDENCE,
    NO_POLICY,
    UNVERIFIED_EVIDENCE,
    FactSheet,
    FactValue,
    Outcome,
)
from tests.builders import (
    NONE_FOUND,
    NOT_APPLICABLE,
    NOT_FOUND,
    conflict,
    cpap,
    criteria_string,
    found,
    run,
)


def facts(**overrides: FactValue) -> dict[str, FactValue]:
    """A complete, approvable CPAP chart (AHI 22 on a PSG); override what a test changes."""
    base = {
        "patient_age_years": found(54),
        "clinical_eval_date": found("2026-01-05"),
        "clinical_eval_assesses_osa": found(True),
        "sleep_test_type": found("PSG"),
        "sleep_test_channels": NOT_APPLICABLE,
        "sleep_test_date": found("2026-01-20"),
        "ahi_or_rdi": found(22),
        "osa_symptoms": NONE_FOUND,
        "osa_comorbidities": NONE_FOUND,
    }
    return {**base, **overrides}


def test_ahi_15_or_more_approves() -> None:  # C-A1
    decision = run(cpap(), facts())
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, cpap()) == "T T T T F"
    assert decision.reason_codes == []
    assert decision.all_criteria_met is True


@pytest.mark.parametrize("test_type", ["HST_TYPE_II", "HST_TYPE_III"])
def test_home_sleep_tests_type_ii_and_iii_qualify(test_type: str) -> None:
    assert run(cpap(), facts(sleep_test_type=found(test_type))).outcome is Outcome.APPROVE


def test_type_iv_with_four_channels_approves() -> None:
    decision = run(
        cpap(), facts(sleep_test_type=found("HST_TYPE_IV"), sleep_test_channels=found(4))
    )
    assert decision.outcome is Outcome.APPROVE


def test_type_iv_with_two_channels_routes() -> None:
    decision = run(
        cpap(), facts(sleep_test_type=found("HST_TYPE_IV"), sleep_test_channels=found(2))
    )
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, cpap()) == "T T F T F"
    assert decision.reason_codes == ["CP102"]


def test_type_iv_with_unknown_channels_pends() -> None:
    decision = run(
        cpap(), facts(sleep_test_type=found("HST_TYPE_IV"), sleep_test_channels=NOT_FOUND)
    )
    assert decision.outcome is Outcome.PEND_INFO
    assert decision.reason_codes == ["CP100"]


def test_non_qualifying_test_type_routes() -> None:
    decision = run(cpap(), facts(sleep_test_type=found("OTHER")))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["CP102"]


@pytest.mark.parametrize(
    ("ahi", "extra"),
    [
        (9, {"osa_symptoms": found(["INSOMNIA"])}),  # C-A2
        (11, {"osa_comorbidities": found(["HYPERTENSION"])}),  # C-A3
    ],
)
def test_ahi_5_to_14_with_symptom_or_comorbidity_approves(
    ahi: int, extra: dict[str, FactValue]
) -> None:
    decision = run(cpap(), facts(ahi_or_rdi=found(ahi), **extra))
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, cpap()) == "T T T F T"


def test_ahi_5_to_14_without_symptom_or_comorbidity_routes() -> None:  # C-R1
    decision = run(cpap(), facts(ahi_or_rdi=found(10)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, cpap()) == "T T T F F"
    assert decision.reason_codes == ["CP101"]


def test_ahi_below_5_routes_even_with_symptom() -> None:  # C-R2
    decision = run(
        cpap(),
        facts(ahi_or_rdi=found(4), osa_symptoms=found(["EXCESSIVE_DAYTIME_SLEEPINESS"])),
    )
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, cpap()) == "T T T F F"
    assert decision.reason_codes == ["CP101"]


def test_evaluation_after_sleep_test_routes_with_cp001_only() -> None:  # C-R3
    decision = run(cpap(), facts(clinical_eval_date=found("2026-01-30")))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, cpap()) == "T F T T F"
    # CPAP-5 is FALSE too, but CPAP-4 already satisfies the any(); its CP101 must not leak.
    assert decision.reason_codes == ["CP001"]


def test_same_day_evaluation_is_not_before_the_test() -> None:
    decision = run(cpap(), facts(clinical_eval_date=found("2026-01-20")))
    assert decision.reason_codes == ["CP001"]


def test_evaluation_without_osa_assessment_routes_with_cp002() -> None:
    decision = run(cpap(), facts(clinical_eval_assesses_osa=found(False)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["CP002"]


def test_no_sleep_test_pends_for_cp100_only() -> None:  # C-P1
    decision = run(
        cpap(),
        facts(
            sleep_test_type=NOT_FOUND,
            sleep_test_channels=NOT_FOUND,
            sleep_test_date=NOT_FOUND,
            ahi_or_rdi=NOT_FOUND,
            osa_symptoms=found(["EXCESSIVE_DAYTIME_SLEEPINESS"]),
        ),
    )
    assert decision.outcome is Outcome.PEND_INFO
    assert criteria_string(decision, cpap()) == "T U U U U"
    # CP101 (AHI missing) is suppressed by CP100 (no sleep test at all).
    assert decision.reason_codes == ["CP100"]


def test_no_clinical_evaluation_pends_for_cp000() -> None:  # C-P2
    decision = run(
        cpap(),
        facts(
            ahi_or_rdi=found(28), clinical_eval_date=NOT_FOUND, clinical_eval_assesses_osa=NOT_FOUND
        ),
    )
    assert decision.outcome is Outcome.PEND_INFO
    assert criteria_string(decision, cpap()) == "T U T T F"
    assert decision.reason_codes == ["CP000"]


def test_sleep_report_without_ahi_pends_for_cp101() -> None:  # C-P3
    decision = run(
        cpap(),
        facts(ahi_or_rdi=NOT_FOUND, osa_symptoms=found(["EXCESSIVE_DAYTIME_SLEEPINESS"])),
    )
    assert decision.outcome is Outcome.PEND_INFO
    assert criteria_string(decision, cpap()) == "T T T U U"
    assert decision.reason_codes == ["CP101"]


@pytest.mark.parametrize(
    ("ahi", "extra", "outcome", "criteria"),
    [
        (15.0, {}, Outcome.APPROVE, "T T T T F"),  # C-E1 (a)
        (14.9, {"osa_symptoms": found(["INSOMNIA"])}, Outcome.APPROVE, "T T T F T"),
        (14.5, {}, Outcome.ROUTE_TO_CLINICIAN, "T T T F F"),  # in the 5-15 band, no symptom
        (5.0, {"osa_comorbidities": found(["HYPERTENSION"])}, Outcome.APPROVE, "T T T F T"),  # (b)
        (
            4.9,
            {"osa_symptoms": found(["EXCESSIVE_DAYTIME_SLEEPINESS"])},
            Outcome.ROUTE_TO_CLINICIAN,
            "T T T F F",
        ),  # (c)
    ],
)
def test_ahi_boundaries(
    ahi: float, extra: dict[str, FactValue], outcome: Outcome, criteria: str
) -> None:
    decision = run(cpap(), facts(ahi_or_rdi=found(ahi), **extra))
    assert decision.outcome is outcome
    assert criteria_string(decision, cpap()) == criteria


def test_conflicting_ahi_routes_without_evaluating_criteria() -> None:  # C-E2
    decision = run(cpap(), facts(ahi_or_rdi=conflict(8, 19)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == [CONFLICTING_EVIDENCE]
    assert decision.criteria == {}
    assert decision.logic_value is None


def test_unverified_citation_routes_even_when_criteria_would_approve() -> None:
    decision = run(cpap(), facts(), unverified=["ahi_or_rdi"])
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == [UNVERIFIED_EVIDENCE]
    assert decision.unverified_facts == 1


def test_conflict_and_unverified_are_both_reported() -> None:
    decision = run(cpap(), facts(ahi_or_rdi=conflict(8, 19)), unverified=["sleep_test_type"])
    assert decision.reason_codes == [CONFLICTING_EVIDENCE, UNVERIFIED_EVIDENCE]


def test_missing_verification_counts_as_unverified() -> None:
    sheet = FactSheet(policy_id="NCD-240.4", facts=facts())
    decision = decide(cpap(), sheet, verification={})
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    # Five LLM facts are found. The structured age needs no citation, and "searched, none
    # found" lists have no quote to verify.
    assert decision.unverified_facts == 5


def test_spouse_ahi_is_not_the_patients() -> None:  # X-2a
    decision = run(cpap(), facts(ahi_or_rdi=found(35, subject="family_member")))
    assert decision.outcome is Outcome.PEND_INFO
    assert decision.reason_codes == ["CP101"]


def test_spouse_fact_does_not_count_even_if_unverified() -> None:
    decision = run(cpap(), facts(ahi_or_rdi=found(35, subject="other")), unverified=["ahi_or_rdi"])
    assert decision.outcome is Outcome.PEND_INFO


def test_minor_routes() -> None:
    decision = run(cpap(), facts(patient_age_years=found(17)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, cpap()) == "F T T T F"


def test_missing_age_pends_with_gex06() -> None:
    decision = run(cpap(), facts(patient_age_years=NOT_FOUND))
    assert decision.outcome is Outcome.PEND_INFO
    assert decision.reason_codes == ["GEX06"]


def test_value_of_wrong_type_is_treated_as_unverified() -> None:
    decision = run(cpap(), facts(ahi_or_rdi=found("high")))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == [UNVERIFIED_EVIDENCE]


def test_none_found_status_on_a_scalar_fact_means_not_found() -> None:
    decision = run(cpap(), facts(ahi_or_rdi=FactValue(status="searched_none_found")))
    assert decision.outcome is Outcome.PEND_INFO
    assert decision.reason_codes == ["CP101"]


def test_absent_fact_is_not_found() -> None:
    chart = facts()
    del chart["ahi_or_rdi"]
    assert run(cpap(), chart).outcome is Outcome.PEND_INFO


def test_no_policy_routes() -> None:
    sheet = FactSheet(policy_id="NCD-240.4", facts=facts())
    decision = decide(None, sheet, {})
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == [NO_POLICY]


def test_fact_sheet_for_another_policy_is_rejected() -> None:
    sheet = FactSheet(policy_id="NCD-240.2", facts={})
    with pytest.raises(ValueError, match="fact sheet is for"):
        decide(cpap(), sheet, {})
