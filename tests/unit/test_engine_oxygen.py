"""Home oxygen (NCD 240.2): one hand-written fact sheet per decision path, plus boundaries.

Expected criteria strings use the eval spec's notation (OXY-1 to OXY-5, T/F/U).
"""

from __future__ import annotations

import pytest

from pa_agent.policies.schema import FactValue, Outcome
from tests.builders import NONE_FOUND, NOT_FOUND, criteria_string, found, oxygen, run


def facts(**overrides: FactValue) -> dict[str, FactValue]:
    """A complete, approvable chart (outpatient PO2 51 at rest on room air)."""
    base = {
        "po2_mmhg": found(51),
        "o2_sat_pct": NOT_FOUND,
        "test_conditions": found("REST_ROOM_AIR"),
        "test_performer": found("HOSPITAL"),
        "ordered_by_treating_practitioner": found(True),
        "test_date": found("2026-02-01"),
        "is_inpatient_test": found(False),
        "discharge_date": NOT_FOUND,
        "group2_conditions": NONE_FOUND,
    }
    return {**base, **overrides}


def inpatient(test_date: str, discharge: str) -> dict[str, FactValue]:
    return {
        "test_date": found(test_date),
        "is_inpatient_test": found(True),
        "discharge_date": found(discharge),
    }


@pytest.mark.parametrize("po2", [44, 48, 51, 53, 54])
def test_group_i_blood_gas_approves(po2: int) -> None:  # O-A1
    decision = run(oxygen(), facts(po2_mmhg=found(po2)))
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, oxygen()) == "T T T T F"


def test_inpatient_test_one_day_before_discharge_approves() -> None:  # O-A1
    decision = run(oxygen(), facts(**inpatient("2026-02-01", "2026-02-02")))
    assert decision.outcome is Outcome.APPROVE


@pytest.mark.parametrize("sat", [83, 85, 87])
def test_group_i_oximetry_approves(sat: int) -> None:  # O-A2
    decision = run(oxygen(), facts(po2_mmhg=NOT_FOUND, o2_sat_pct=found(sat)))
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, oxygen()) == "T T T T F"


@pytest.mark.parametrize(
    ("measurement", "condition"),
    [
        ({"po2_mmhg": found(57)}, "DEPENDENT_EDEMA_CHF"),
        (
            {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(89)},
            "PULMONARY_HYPERTENSION_OR_COR_PULMONALE",
        ),
        ({"po2_mmhg": found(58)}, "ERYTHROCYTHEMIA_HCT_OVER_56"),
        ({"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(89)}, "DEPENDENT_EDEMA_CHF"),
    ],
)
def test_group_ii_with_condition_approves(
    measurement: dict[str, FactValue], condition: str
) -> None:  # O-A3
    decision = run(oxygen(), facts(group2_conditions=found([condition]), **measurement))
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, oxygen()) == "T T T F T"


@pytest.mark.parametrize(
    "measurement",
    [
        {"po2_mmhg": found(57)},
        {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(89)},
        {"po2_mmhg": found(59)},
    ],
)
def test_group_ii_value_without_condition_routes(measurement: dict[str, FactValue]) -> None:  # O-R1
    decision = run(oxygen(), facts(**measurement))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, oxygen()) == "T T T F F"
    assert decision.reason_codes == ["OX000", "OX101"]


@pytest.mark.parametrize(
    "measurement",
    [{"po2_mmhg": found(62)}, {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(92)}],
)
def test_non_qualifying_value_routes_with_value_codes(
    measurement: dict[str, FactValue],
) -> None:  # O-R2
    decision = run(oxygen(), facts(**measurement))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, oxygen()) == "T T T F F"
    # "Value out of range" (OX100) wins over "no qualifying condition" (OX101).
    assert decision.reason_codes == ["OX000", "OX100"]


@pytest.mark.parametrize(
    "measurement",
    [{"po2_mmhg": found(52)}, {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(86)}],
)
def test_dme_supplier_test_routes(measurement: dict[str, FactValue]) -> None:  # O-R3
    decision = run(oxygen(), facts(test_performer=found("DME_SUPPLIER"), **measurement))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, oxygen()) == "T F T T F"
    # OXY-5 is FALSE as well, but OXY-4 satisfies the any(), so only OX404 is reported.
    assert decision.reason_codes == ["OX404"]


@pytest.mark.parametrize(
    ("test_date", "discharge"), [("2026-02-01", "2026-02-05"), ("2026-02-01", "2026-02-07")]
)
def test_inpatient_test_too_early_routes(test_date: str, discharge: str) -> None:  # O-R4
    decision = run(oxygen(), facts(**inpatient(test_date, discharge)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, oxygen()) == "T T F T F"
    assert decision.reason_codes == ["OX402"]


def test_two_days_after_discharge_is_within_time_of_need() -> None:
    assert run(oxygen(), facts(**inpatient("2026-02-07", "2026-02-05"))).outcome is Outcome.APPROVE


NO_TEST = {
    "po2_mmhg": NOT_FOUND,
    "o2_sat_pct": NOT_FOUND,
    "test_conditions": NOT_FOUND,
    "test_performer": NOT_FOUND,
    "ordered_by_treating_practitioner": NOT_FOUND,
    "test_date": NOT_FOUND,
}


def test_no_study_pends_for_ox400_only() -> None:  # O-P1, chart documents a Group II condition
    decision = run(oxygen(), facts(group2_conditions=found(["DEPENDENT_EDEMA_CHF"]), **NO_TEST))
    assert decision.outcome is Outcome.PEND_INFO
    assert criteria_string(decision, oxygen()) == "U U T U U"
    # OX601 and GEX06 are suppressed by OX400 (no blood gas study at all).
    assert decision.reason_codes == ["OX400"]


def test_no_study_and_no_group_ii_condition_makes_oxy5_false() -> None:
    """Kleene AND: FALSE AND UNKNOWN is FALSE. With no qualifying condition documented,
    OXY-5 is FALSE whatever the missing measurement turns out to be. The outcome and codes
    match O-P1; only the OXY-5 column differs from the eval spec's 'U'."""
    decision = run(oxygen(), facts(**NO_TEST))
    assert decision.outcome is Outcome.PEND_INFO
    assert criteria_string(decision, oxygen()) == "U U T U F"
    assert decision.reason_codes == ["OX400"]


@pytest.mark.parametrize(
    ("measurement", "outcome", "codes"),
    [
        ({"po2_mmhg": found(55)}, Outcome.APPROVE, []),  # O-E1 (a)
        ({"po2_mmhg": found(56)}, Outcome.ROUTE_TO_CLINICIAN, ["OX000", "OX101"]),  # (b)
        ({"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(88)}, Outcome.APPROVE, []),  # (c)
        (
            {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(89)},
            Outcome.ROUTE_TO_CLINICIAN,
            ["OX000", "OX101"],
        ),  # (d)
        ({"po2_mmhg": found(60)}, Outcome.ROUTE_TO_CLINICIAN, ["OX000", "OX100"]),
        (
            {"po2_mmhg": NOT_FOUND, "o2_sat_pct": found(90)},
            Outcome.ROUTE_TO_CLINICIAN,
            ["OX000", "OX100"],
        ),
        # Between the bands: meets neither group (see the policy's assumptions).
        ({"po2_mmhg": found(55.5)}, Outcome.ROUTE_TO_CLINICIAN, ["OX000", "OX100"]),
    ],
)
def test_measurement_boundaries(
    measurement: dict[str, FactValue], outcome: Outcome, codes: list[str]
) -> None:
    decision = run(oxygen(), facts(**measurement))
    assert decision.outcome is outcome
    assert decision.reason_codes == codes


def test_group_ii_upper_po2_boundary_with_condition_approves() -> None:
    decision = run(
        oxygen(), facts(po2_mmhg=found(59), group2_conditions=found(["DEPENDENT_EDEMA_CHF"]))
    )
    assert decision.outcome is Outcome.APPROVE


def test_blood_gas_preferred_over_oximetry_approve() -> None:  # O-E2 (a)
    decision = run(oxygen(), facts(po2_mmhg=found(53), o2_sat_pct=found(91)))
    assert decision.outcome is Outcome.APPROVE
    assert criteria_string(decision, oxygen()) == "T T T T F"


def test_blood_gas_preferred_over_oximetry_route() -> None:  # O-E2 (b)
    decision = run(oxygen(), facts(po2_mmhg=found(62), o2_sat_pct=found(87)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert criteria_string(decision, oxygen()) == "T T T F F"
    assert decision.reason_codes == ["OX000", "OX100"]


def test_an_unverified_oximetry_value_routes_even_next_to_a_good_blood_gas() -> None:
    """The trust check runs before preferences (changed 2026-11-21: unverified always routes)."""
    decision = run(
        oxygen(), facts(po2_mmhg=found(53), o2_sat_pct=found(91)), unverified=["o2_sat_pct"]
    )
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["UNVERIFIED_EVIDENCE"]


def test_a_verified_oximetry_value_is_still_set_aside_by_the_blood_gas() -> None:
    """NCD 240.2 preference: with both trusted, only the PO2 is evaluated (53 approves)."""
    decision = run(oxygen(), facts(po2_mmhg=found(53), o2_sat_pct=found(91)))
    assert decision.outcome is Outcome.APPROVE


def test_exercise_test_routes_with_ox000() -> None:
    decision = run(oxygen(), facts(test_conditions=found("EXERCISE")))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["OX000"]


def test_not_ordered_by_treating_practitioner_routes() -> None:
    decision = run(oxygen(), facts(ordered_by_treating_practitioner=found(False)))
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["OX601"]


def test_inpatient_test_without_discharge_date_pends() -> None:
    decision = run(oxygen(), facts(is_inpatient_test=found(True)))
    assert decision.outcome is Outcome.PEND_INFO
    assert decision.reason_codes == ["OX402"]
