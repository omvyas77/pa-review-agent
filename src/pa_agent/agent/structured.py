"""Facts computed by code from structured data (``source: structured`` in the policy).

The LLM never fills these (SPEC section 4). They come from the same ``ToolBackend`` the model
uses, so in Phase 5 they also go through the Gateway.

* ``patient_age_years``: age on the request date, from the birth date.
* ``is_inpatient_test`` / ``discharge_date`` (NCD 240.2): the oxygen test's encounter class.
  A PaO2 or SpO2 Observation recorded during an inpatient encounter (class ``IMP``) is an
  inpatient test, and that encounter's end date is the discharge date. With no structured test
  result there is no inpatient test (``False``); criterion OXY-1 separately handles a missing
  study. Known limit: a test documented only in a note, with no Observation, counts as
  outpatient for OXY-3. Every test-set case with a test has an Observation.

An unknown structured fact raises: a new policy fact must come with code that computes it.
"""

from __future__ import annotations

from datetime import date

from pa_agent.citations import OBSERVATION_CODES
from pa_agent.fhir.pas import PasRequest
from pa_agent.policies.schema import FactValue, Policy
from pa_agent.tools.backend import ToolBackend

OXYGEN_TEST_CODES = (*OBSERVATION_CODES["po2_mmhg"], *OBSERVATION_CODES["o2_sat_pct"])
INPATIENT_CLASS = "IMP"
NOT_FOUND = FactValue(status="not_found")


def age_on(birth: date, day: date) -> int:
    """Whole years between ``birth`` and ``day`` (a birthday later in the year doesn't count)."""
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


def _found(value: bool | int | str) -> FactValue:
    return FactValue(status="found", value=value, subject="patient")


def structured_facts(
    policy: Policy, request: PasRequest, backend: ToolBackend
) -> dict[str, FactValue]:
    names = [name for name, spec in policy.facts.items() if spec.source == "structured"]
    facts: dict[str, FactValue] = {}
    inpatient: tuple[FactValue, FactValue] | None = None
    for name in names:
        if name == "patient_age_years":
            facts[name] = _age(request, backend)
        elif name in ("is_inpatient_test", "discharge_date"):
            inpatient = inpatient or _inpatient_test(request.patient_id, backend)
            facts[name] = inpatient[0] if name == "is_inpatient_test" else inpatient[1]
        else:
            raise ValueError(f"no code computes structured fact {name!r}")
    return facts


def _age(request: PasRequest, backend: ToolBackend) -> FactValue:
    patient = backend.get_patient(request.patient_id)
    if patient is None:
        return NOT_FOUND
    birth = date.fromisoformat(patient.birth_date[:10])
    return _found(age_on(birth, date.fromisoformat(request.created[:10])))


def _inpatient_test(patient_id: str, backend: ToolBackend) -> tuple[FactValue, FactValue]:
    """(is_inpatient_test, discharge_date) from the encounters of the oxygen test results."""
    test_encounters = {
        obs.encounter_id
        for code in OXYGEN_TEST_CODES
        for obs in backend.get_observations(patient_id, code=code)
        if obs.encounter_id
    }
    admissions = [
        encounter
        for encounter in backend.get_encounters(patient_id)
        if encounter.encounter_id in test_encounters
        and encounter.encounter_class == INPATIENT_CLASS
    ]
    if not admissions:
        return _found(False), NOT_FOUND
    # NCD 240.2: inpatient testing must be within 2 days before discharge. With several
    # admissions, the latest discharge is the one the home-oxygen order follows.
    ends = sorted(encounter.end[:10] for encounter in admissions if encounter.end)
    return _found(True), (_found(ends[-1]) if ends else NOT_FOUND)
