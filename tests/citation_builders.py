"""A fully verifiable CPAP approval: documents, fact sheet and citation context.

Tests start from this sheet (which verifies and approves) and break one thing at a time.
"""

from __future__ import annotations

from pa_agent.citations import CitationContext
from pa_agent.policies.schema import Evidence, FactSheet, FactValue
from pa_agent.tools.backend import DocumentText

PATIENT = "pt-T-1"

VISIT = DocumentText(
    document_id="doc-visit",
    patient_id=PATIENT,
    text=(
        "CLINIC VISIT NOTE\nDate: 2026-04-18\nPatient: pt-T-1\n\n"
        "The patient presents for clinical evaluation by the treating physician for suspected\n"
        "obstructive sleep apnea. The patient reports excessive daytime sleepiness."
    ),
)
SLEEP = DocumentText(
    document_id="doc-sleep",
    patient_id=PATIENT,
    text=(
        "SLEEP STUDY REPORT\nDate: 2026-04-28\n\n"
        "The patient attended in-laboratory polysomnography on 2026-04-28.\n"
        "Results: AHI 22 events/hour."
    ),
)
FOREIGN = DocumentText(
    document_id="doc-foreign",
    patient_id="pt-someone-else",
    text="SLEEP STUDY REPORT\nResults: AHI 22 events/hour.",
)


def cited(value: object, document_id: str, quote: str) -> FactValue:
    """A found fact with one quote; a one-item list's quote names the value it supports."""
    evidence: dict[str, object] = {"document_id": document_id, "quote": quote}
    if isinstance(value, list) and len(value) == 1:
        evidence["supports"] = value[0]
    return FactValue.model_validate(
        {"status": "found", "value": value, "subject": "patient", "evidence": [evidence]}
    )


def approvable_sheet() -> FactSheet:
    return FactSheet(
        policy_id="NCD-240.4",
        facts={
            "patient_age_years": FactValue(status="found", value=66, subject="patient"),
            "clinical_eval_date": cited("2026-04-18", "doc-visit", "Date: 2026-04-18"),
            "clinical_eval_assesses_osa": cited(
                True, "doc-visit", "clinical evaluation by the treating physician for suspected"
            ),
            "sleep_test_type": cited("PSG", "doc-sleep", "attended in-laboratory polysomnography"),
            "sleep_test_channels": FactValue(status="not_applicable"),
            "sleep_test_date": cited("2026-04-28", "doc-sleep", "polysomnography on 2026-04-28"),
            "ahi_or_rdi": cited(22, "doc-sleep", "AHI 22 events/hour"),
            "osa_symptoms": cited(
                ["EXCESSIVE_DAYTIME_SLEEPINESS"], "doc-visit", "excessive daytime sleepiness"
            ),
            "osa_comorbidities": FactValue(status="searched_none_found", value=[]),
        },
    )


def context(observations: dict[str, list[float]] | None = None) -> CitationContext:
    return CitationContext(
        patient_id=PATIENT,
        documents={doc.document_id: doc for doc in (VISIT, SLEEP, FOREIGN)},
        observations={"ahi_or_rdi": [22.0]} if observations is None else observations,
    )


def with_fact(sheet: FactSheet, name: str, fact: FactValue) -> FactSheet:
    return FactSheet(policy_id=sheet.policy_id, facts={**sheet.facts, name: fact})


def evidence_of(fact: FactValue) -> Evidence:
    return fact.evidence[0]
