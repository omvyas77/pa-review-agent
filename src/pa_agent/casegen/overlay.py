"""Turn scenario specs into concrete cases: a patient, dates, chart resources, expected facts.

**Base patients.** Each case borrows the demographics (birth date, sex, race, ethnicity,
state) of one Synthea patient picked with the case's seeded RNG, under a new id
(``pt-<case_id>``). It does not copy that patient's clinical history. Synthea histories carry
confounders that would silently break labels: in our 300-patient population, 95 have essential
hypertension (a CPAP comorbidity) and 49 have SpO2 readings, so copying history would make
"no comorbidity documented" (C-R1) or "no oximetry anywhere" (O-P1) false without anyone
noticing. The chart therefore holds only what the scenario injects.

**Noise notes (X-3).** The 40+ irrelevant notes come from the base patient's own Synthea notes,
keeping only notes dated before the case and free of any term near the policies (sleep,
oxygen, blood pressure, heart, mood, ...). Real notes, zero generation cost.

**Ids** are deterministic and readable: ``doc-C-A2-01-visit``, ``obs-O-A1-02-po2``.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from pa_agent.casegen.documents import (
    LOCAL,
    LOINC,
    DocumentContext,
    DocumentSpec,
    document_specs,
)
from pa_agent.casegen.spec import CPAP, CaseSpec
from pa_agent.casegen.timeline import Timeline, case_rng, make_timeline
from pa_agent.data.warehouse import Warehouse

ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
ACT_CODE = "http://terminology.hl7.org/CodeSystem/v3-ActCode"
UCUM = "http://unitsofmeasure.org"
OBS_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
RACE_URL = "http://hl7.org/fhir/us/core/StructureDefinition/us-core-race"
ETHNICITY_URL = "http://hl7.org/fhir/us/core/StructureDefinition/us-core-ethnicity"

# Anything near either policy disqualifies a Synthea note from being "irrelevant noise".
CONFOUNDERS = re.compile(
    r"sleep|apnea|snor|hypertens|blood pressure|oxygen|saturat|oximet|edema|swelling|"
    r"heart|cardi|coronary|isch|infarct|angina|stroke|cerebr|depress|anxi|mood|insomnia|"
    r"cognit|memory|dementia|alzheim|concentrat|pulmonary|lung|copd|emphysema|bronch|asthma|"
    r"dyspnea|breath|polycyth|hematocrit|anemia|fatigue|tired|drows|cpap",
    re.IGNORECASE,
)

# Real ICD-10-CM codes (SPEC section 2).
OSA = ("G47.33", "Obstructive sleep apnea (adult) (pediatric)")
COPD = ("J44.9", "Chronic obstructive pulmonary disease, unspecified")
COMORBIDITY_CODES = {
    "HYPERTENSION": ("I10", "Essential (primary) hypertension"),
    "ISCHEMIC_HEART_DISEASE": (
        "I25.10",
        "Atherosclerotic heart disease of native coronary artery without angina pectoris",
    ),
    "HISTORY_OF_STROKE": (
        "Z86.73",
        "Personal history of transient ischemic attack (TIA), and cerebral infarction without "
        "residual deficits",
    ),
}
GROUP2_CODES = {
    "DEPENDENT_EDEMA_CHF": ("R60.0", "Localized edema"),
    "PULMONARY_HYPERTENSION_OR_COR_PULMONALE": ("I27.20", "Pulmonary hypertension, unspecified"),
    "ERYTHROCYTHEMIA_HCT_OVER_56": ("D75.1", "Secondary polycythemia"),
}

# Shared organizations, the same in every chart.
ORGANIZATIONS = {
    "org-health-plan": "Synthetic Health Plan (Medicare Advantage)",
    "org-clinic": "Synthetic Primary Care and Pulmonology Clinic",
    "org-hospital": "Synthetic Community Hospital",
    "org-sleep-center": "Synthetic Sleep Center",
    "org-dme-supplier": "Synthetic Home Medical Equipment",
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PoolPatient(_Model):
    """The demographics a case borrows from one Synthea patient."""

    patient_id: str
    birth_date: date
    sex: str
    race: str | None
    ethnicity: str | None
    state: str | None


class NoiseNote(_Model):
    source_document_id: str
    date: str
    type_code: str | None
    type_display: str | None
    text: str


class PatientPool(Protocol):
    """Where base patients and their notes come from: the warehouse, or a fake in tests."""

    def patients(self) -> list[PoolPatient]: ...

    def notes(self, patient_id: str) -> list[NoiseNote]: ...


class WarehousePool:
    """Synthea patients from the DuckDB warehouse (never earlier scenario patients)."""

    def __init__(self, warehouse: Warehouse) -> None:
        self._warehouse = warehouse

    def patients(self) -> list[PoolPatient]:
        return [
            PoolPatient(
                patient_id=row.patient_id,
                birth_date=date.fromisoformat(row.birth_date),
                sex=row.sex,
                race=row.race,
                ethnicity=row.ethnicity,
                state=row.state,
            )
            for row in self._warehouse.list_patients(source="synthea")
        ]

    def notes(self, patient_id: str) -> list[NoiseNote]:
        return [
            NoiseNote(
                source_document_id=row.document_id,
                date=row.date or "",
                type_code=row.type_code,
                type_display=row.type_display,
                text=row.text,
            )
            for row in self._warehouse.get_documents(patient_id)
            if row.source == "synthea" and row.date
        ]


class CasePlan(_Model):
    """Everything about one case except the generated note texts."""

    case: CaseSpec
    patient_id: str
    practitioner_id: str
    base_patient: PoolPatient
    age_years: int
    timeline: Timeline
    documents: list[DocumentSpec]
    noise: list[NoiseNote]


class PlanError(RuntimeError):
    """No base patient fits a case (age range, unused, enough clean notes)."""


def age_on(birth: date, day: date) -> int:
    """Whole years from ``birth`` to ``day``."""
    before_birthday = (day.month, day.day) < (birth.month, birth.day)
    return day.year - birth.year - int(before_birthday)


def clean_notes(pool: PatientPool, patient_id: str, before: date) -> list[NoiseNote]:
    """Notes dated before ``before`` that mention nothing near either policy, oldest first."""
    return [
        note
        for note in pool.notes(patient_id)
        if note.date[:10] < before.isoformat() and not CONFOUNDERS.search(note.text)
    ]


def plan_cases(cases: list[CaseSpec], pool: PatientPool, seed: int) -> list[CasePlan]:
    """One plan per case, in order. Base patients are never reused across cases."""
    patients = sorted(pool.patients(), key=lambda p: p.patient_id)
    used: set[str] = set()
    plans = []
    for case in cases:
        rng = case_rng(seed, case.case_id)
        timeline = make_timeline(case, rng)
        candidates = [
            p
            for p in patients
            if p.patient_id not in used
            and case.base_patient.min_age
            <= age_on(p.birth_date, timeline.request)
            <= case.base_patient.max_age
        ]
        needed = case.facts.noise_notes
        notes_by_patient: dict[str, list[NoiseNote]] = {}
        if needed:
            for candidate in candidates:
                notes_by_patient[candidate.patient_id] = clean_notes(
                    pool, candidate.patient_id, timeline.first_event
                )
            candidates = [c for c in candidates if len(notes_by_patient[c.patient_id]) >= needed]
        if not candidates:
            raise PlanError(f"{case.case_id}: no unused base patient fits")
        base = rng.choice(candidates)
        used.add(base.patient_id)
        noise = notes_by_patient.get(base.patient_id, [])[-needed:] if needed else []

        patient_id = f"pt-{case.case_id}"
        practitioner_id = f"prac-{case.case_id}"
        age = age_on(base.birth_date, timeline.request)
        ctx = DocumentContext(
            case=case,
            timeline=timeline,
            patient_id=patient_id,
            practitioner_id=practitioner_id,
            patient_line=f"{age}-year-old {base.sex}",
        )
        plans.append(
            CasePlan(
                case=case,
                patient_id=patient_id,
                practitioner_id=practitioner_id,
                base_patient=base,
                age_years=age,
                timeline=timeline,
                documents=document_specs(ctx, rng),
                noise=noise,
            )
        )
    return plans


# ---------------------------------------------------------------------------------------------
# Expected facts (label.json) and conflicts
# ---------------------------------------------------------------------------------------------

FactJson = bool | int | float | str | list[str] | None


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def expected_facts(plan: CasePlan) -> dict[str, FactJson]:
    """The fact sheet a perfect extractor would produce, in policy fact order.

    ``None`` means the fact should be not found; ``[]`` means searched and none found.
    Conflicting facts (C-E2) are left out: there is no single right value to score.
    """
    facts, timeline = plan.case.facts, plan.timeline
    if plan.case.policy_id == CPAP:
        evaluation = plan.case.clinical_eval
        has_eval = timeline.clinical_eval is not None
        values: dict[str, FactJson] = {
            "patient_age_years": plan.age_years,
            "clinical_eval_date": _iso(timeline.clinical_eval),
            "clinical_eval_assesses_osa": (
                evaluation.assesses_osa if has_eval and evaluation is not None else None
            ),
            "sleep_test_type": facts.test,
            "sleep_test_channels": facts.channels if facts.test == "HST_TYPE_IV" else None,
            "sleep_test_date": _iso(timeline.sleep_test),
            "ahi_or_rdi": facts.ahi,
            "osa_symptoms": list(facts.symptoms),
            "osa_comorbidities": list(facts.comorbidities),
        }
    else:
        tested = facts.has_oxygen_test
        values = {
            "po2_mmhg": facts.po2,
            "o2_sat_pct": facts.sat,
            "test_conditions": "REST_ROOM_AIR" if tested else None,
            "test_performer": facts.performer if tested else None,
            "ordered_by_treating_practitioner": True if tested else None,
            "test_date": _iso(timeline.oxygen_test),
            "is_inpatient_test": facts.setting == "inpatient",
            "discharge_date": _iso(timeline.discharge),
            "group2_conditions": list(facts.group2),
        }
    for name in conflict_facts(plan):
        values.pop(name)
    return values


def conflict_facts(plan: CasePlan) -> dict[str, list[FactJson]]:
    """Facts the chart deliberately states two ways (C-E2: two sleep tests)."""
    second = plan.case.facts.second_test
    if second is None:
        return {}
    return {
        "ahi_or_rdi": [plan.case.facts.ahi, second.ahi],
        "sleep_test_date": [_iso(plan.timeline.sleep_test), _iso(plan.timeline.second_sleep_test)],
    }


# ---------------------------------------------------------------------------------------------
# FHIR resources
# ---------------------------------------------------------------------------------------------

Resource = dict[str, Any]


@dataclass(frozen=True)
class ChartResources:
    patient: Resource
    coverage: Resource
    practitioner: Resource
    organizations: list[Resource]
    encounters: list[Resource]
    conditions: list[Resource]
    observations: list[Resource]
    documents: list[Resource]  # scenario documents (sent with the request)
    noise_documents: list[Resource]  # chart only

    def all(self) -> list[Resource]:
        return [
            self.patient,
            self.coverage,
            self.practitioner,
            *self.organizations,
            *self.encounters,
            *self.conditions,
            *self.observations,
            *self.documents,
            *self.noise_documents,
        ]


def ref(resource: Resource) -> dict[str, str]:
    return {"reference": f"{resource['resourceType']}/{resource['id']}"}


def _instant(day: date, hour: int = 9) -> str:
    return f"{day.isoformat()}T{hour:02d}:00:00Z"


def chart_resources(plan: CasePlan, texts: Mapping[str, str]) -> ChartResources:
    """Every resource in one case's chart. ``texts`` maps document id to its final text."""
    patient = _patient(plan)
    encounters = _encounters(plan)
    return ChartResources(
        patient=patient,
        coverage={
            "resourceType": "Coverage",
            "id": f"cov-{plan.case.case_id}",
            "status": "active",
            "type": {"text": "Medicare Advantage"},
            "beneficiary": ref(patient),
            "payor": [
                {
                    "reference": "Organization/org-health-plan",
                    "display": ORGANIZATIONS["org-health-plan"],
                }
            ],
            "period": {"start": "2026-01-01"},
        },
        practitioner={
            "resourceType": "Practitioner",
            "id": plan.practitioner_id,
            "name": [{"text": "Treating physician (synthetic)"}],
        },
        organizations=[
            {"resourceType": "Organization", "id": org_id, "name": name}
            for org_id, name in ORGANIZATIONS.items()
        ],
        encounters=encounters,
        conditions=_conditions(plan),
        observations=_observations(plan),
        documents=[_document(plan, spec, texts[spec.document_id]) for spec in plan.documents],
        noise_documents=_noise_documents(plan),
    )


def _patient(plan: CasePlan) -> Resource:
    base = plan.base_patient
    resource: Resource = {
        "resourceType": "Patient",
        "id": plan.patient_id,
        "identifier": [{"system": "urn:pa-agent:case-patient", "value": plan.patient_id}],
        "name": [{"text": f"Synthetic Patient {plan.case.case_id}"}],
        "gender": base.sex,
        "birthDate": base.birth_date.isoformat(),
    }
    extensions = [
        {"url": url, "extension": [{"url": "text", "valueString": value}]}
        for url, value in ((RACE_URL, base.race), (ETHNICITY_URL, base.ethnicity))
        if value
    ]
    if extensions:
        resource["extension"] = extensions
    if base.state:
        resource["address"] = [{"state": base.state}]
    return resource


def _encounter(
    plan: CasePlan, role: str, cls: str, display: str, start: date, end: date | None = None
) -> Resource:
    return {
        "resourceType": "Encounter",
        "id": f"enc-{plan.case.case_id}-{role}",
        "status": "finished",
        "class": {"system": ACT_CODE, "code": cls},
        "type": [{"coding": [{"system": LOCAL, "code": role, "display": display}]}],
        "subject": {"reference": f"Patient/{plan.patient_id}"},
        "period": {"start": _instant(start, 8), "end": _instant(end or start, 12)},
    }


def _encounters(plan: CasePlan) -> list[Resource]:
    t, facts = plan.timeline, plan.case.facts
    encounters = []
    if t.clinical_eval:
        encounters.append(_encounter(plan, "visit", "AMB", "Office visit", t.clinical_eval))
    if t.sleep_test:
        kind = "Attended polysomnography" if facts.test == "PSG" else "Home sleep apnea test"
        encounters.append(_encounter(plan, "sleep", "AMB", kind, t.sleep_test))
    if t.second_sleep_test:
        encounters.append(
            _encounter(plan, "sleep-2", "AMB", "Home sleep apnea test", t.second_sleep_test)
        )
    if t.titration:
        encounters.append(_encounter(plan, "titration", "AMB", "CPAP titration study", t.titration))
    if t.visit:
        encounters.append(_encounter(plan, "visit", "AMB", "Office visit", t.visit))
    if t.admission and t.discharge:
        encounters.append(
            _encounter(plan, "inpatient", "IMP", "Hospital admission", t.admission, t.discharge)
        )
    elif t.oxygen_test and t.oxygen_test != t.visit:
        if facts.performer == "DME_SUPPLIER":
            encounters.append(
                _encounter(plan, "test", "HH", "DME supplier home visit", t.oxygen_test)
            )
        else:
            encounters.append(
                _encounter(plan, "test", "AMB", "Outpatient laboratory visit", t.oxygen_test)
            )
    return encounters


def _condition(
    plan: CasePlan, code: tuple[str, str], onset: date, encounter: str | None
) -> Resource:
    resource: Resource = {
        "resourceType": "Condition",
        "id": f"cond-{plan.case.case_id}-{code[0].replace('.', '').lower()}",
        "clinicalStatus": {
            "coding": [
                {
                    "system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                    "code": "active",
                }
            ]
        },
        "code": {"coding": [{"system": ICD10, "code": code[0], "display": code[1]}]},
        "subject": {"reference": f"Patient/{plan.patient_id}"},
        "onsetDateTime": onset.isoformat(),
    }
    if encounter:
        resource["encounter"] = {"reference": f"Encounter/{encounter}"}
    return resource


def _conditions(plan: CasePlan) -> list[Resource]:
    """Problem-list entries that match what the notes say (and nothing more)."""
    t, facts, cid = plan.timeline, plan.case.facts, plan.case.case_id
    long_ago = date(t.request.year - 4, t.request.month, 1)
    conditions = []
    if plan.case.policy_id == CPAP:
        diagnosed = facts.report_without_ahi or (facts.ahi is not None and facts.ahi >= 5)
        if t.sleep_test and diagnosed:
            conditions.append(_condition(plan, OSA, t.sleep_test, f"enc-{cid}-sleep"))
        for comorbidity in facts.comorbidities:
            conditions.append(_condition(plan, COMORBIDITY_CODES[comorbidity], long_ago, None))
    else:
        conditions.append(_condition(plan, COPD, long_ago, None))
        seen = t.visit or t.admission or t.request
        for condition in facts.group2:
            conditions.append(_condition(plan, GROUP2_CODES[condition], seen, None))
    return conditions


def _observation(
    plan: CasePlan,
    role: str,
    coding: tuple[str, str, str],
    value: float,
    unit: tuple[str, str],
    day: date,
    category: str,
    encounter: str | None,
    performer: str,
) -> Resource:
    system, code, display = coding
    resource: Resource = {
        "resourceType": "Observation",
        "id": f"obs-{plan.case.case_id}-{role}",
        "status": "final",
        "category": [{"coding": [{"system": OBS_CATEGORY, "code": category}]}],
        "code": {"coding": [{"system": system, "code": code, "display": display}]},
        "subject": {"reference": f"Patient/{plan.patient_id}"},
        "effectiveDateTime": _instant(day, 10),
        "valueQuantity": {"value": value, "unit": unit[0], "system": UCUM, "code": unit[1]},
        "performer": [{"reference": performer, "type": performer.split("/")[0]}],
    }
    if encounter:
        resource["encounter"] = {"reference": f"Encounter/{encounter}"}
    return resource


# LOINC codes checked on loinc.org on 2026-11-20. LOINC 69990-0 is a 24-hour AHI, not a
# sleep-study AHI, so the AHI uses the project's local code system (SPEC section 2).
AHI_CODE = (LOCAL, "ahi", "Apnea-hypopnea index, diagnostic sleep study")
AHI_RESIDUAL_CODE = (LOCAL, "ahi-residual-on-cpap", "Residual apnea-hypopnea index on CPAP")
PO2_CODE = (LOINC, "2703-7", "Oxygen [Partial pressure] in Arterial blood")
SPO2_CODE = (LOINC, "59408-5", "Oxygen saturation in Arterial blood by Pulse oximetry")
HCT_CODE = (LOINC, "4544-3", "Hematocrit [Volume Fraction] of Blood by Automated count")
PER_HOUR = ("events/h", "/h")
MM_HG = ("mm Hg", "mm[Hg]")
PERCENT = ("%", "%")


def _observations(plan: CasePlan) -> list[Resource]:
    """Structured results that match the notes, for the numeric cross-check in Phase 3."""
    t, facts, cid = plan.timeline, plan.case.facts, plan.case.case_id
    sleep = "Organization/org-sleep-center"
    obs = []
    if t.sleep_test and facts.ahi is not None:
        obs.append(
            _observation(
                plan,
                "ahi",
                AHI_CODE,
                float(facts.ahi),
                PER_HOUR,
                t.sleep_test,
                "procedure",
                f"enc-{cid}-sleep",
                sleep,
            )
        )
    if t.second_sleep_test and facts.second_test is not None:
        obs.append(
            _observation(
                plan,
                "ahi-2",
                AHI_CODE,
                float(facts.second_test.ahi),
                PER_HOUR,
                t.second_sleep_test,
                "procedure",
                f"enc-{cid}-sleep-2",
                sleep,
            )
        )
    if t.titration and facts.titration_residual_ahi is not None:
        obs.append(
            _observation(
                plan,
                "ahi-titration",
                AHI_RESIDUAL_CODE,
                float(facts.titration_residual_ahi),
                PER_HOUR,
                t.titration,
                "procedure",
                f"enc-{cid}-titration",
                sleep,
            )
        )
    if t.oxygen_test:
        encounter = (
            f"enc-{cid}-inpatient"
            if facts.setting == "inpatient"
            else f"enc-{cid}-visit"
            if t.oxygen_test == t.visit
            else f"enc-{cid}-test"
        )
        performer = {
            "DME_SUPPLIER": "Organization/org-dme-supplier",
            "TREATING_PRACTITIONER": f"Practitioner/{plan.practitioner_id}",
        }.get(facts.performer or "", "Organization/org-hospital")
        if facts.po2 is not None:
            obs.append(
                _observation(
                    plan,
                    "po2",
                    PO2_CODE,
                    float(facts.po2),
                    MM_HG,
                    t.oxygen_test,
                    "laboratory",
                    encounter,
                    performer,
                )
            )
        if facts.sat is not None:
            obs.append(
                _observation(
                    plan,
                    "spo2",
                    SPO2_CODE,
                    float(facts.sat),
                    PERCENT,
                    t.oxygen_test,
                    "vital-signs",
                    encounter,
                    performer,
                )
            )
    if facts.hematocrit is not None and t.visit:
        obs.append(
            _observation(
                plan,
                "hct",
                HCT_CODE,
                float(facts.hematocrit),
                PERCENT,
                t.visit,
                "laboratory",
                f"enc-{cid}-visit",
                "Organization/org-hospital",
            )
        )
    return obs


def _attachment(text: str) -> dict[str, str]:
    return {
        "contentType": "text/plain; charset=utf-8",
        "data": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def _document(plan: CasePlan, spec: DocumentSpec, text: str) -> Resource:
    resource: Resource = {
        "resourceType": "DocumentReference",
        "id": spec.document_id,
        "status": "current",
        "type": {
            "coding": [
                {"system": spec.type_system, "code": spec.type_code, "display": spec.type_display}
            ]
        },
        "subject": {"reference": f"Patient/{plan.patient_id}"},
        "date": _instant(spec.date, 12),
        "author": [{"reference": spec.author_reference, "display": spec.author}],
        "content": [{"attachment": _attachment(text)}],
    }
    if spec.encounter_id:
        resource["context"] = {"encounter": [{"reference": f"Encounter/{spec.encounter_id}"}]}
    return resource


def noise_document_id(plan: CasePlan, index: int) -> str:
    return f"doc-{plan.case.case_id}-hist-{index:02d}"


def _noise_documents(plan: CasePlan) -> list[Resource]:
    docs = []
    for index, note in enumerate(plan.noise, start=1):
        docs.append(
            {
                "resourceType": "DocumentReference",
                "id": noise_document_id(plan, index),
                "status": "current",
                "type": {
                    "coding": [
                        {
                            "system": LOINC,
                            "code": note.type_code or "34117-2",
                            "display": note.type_display or "History and physical note",
                        }
                    ]
                },
                "subject": {"reference": f"Patient/{plan.patient_id}"},
                "date": note.date,
                "author": [
                    {"reference": f"Practitioner/{plan.practitioner_id}", "display": "Clinic note"}
                ],
                "content": [{"attachment": _attachment(note.text)}],
            }
        )
    return docs
