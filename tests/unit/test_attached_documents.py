"""Documents attached to the request Bundle (Phase 6: pend, then resubmit with the document)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pa_agent.agent.nodes.verify import citation_context
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import (
    PasValidationError,
    add_supporting_documents,
    document_reference,
    parse_pas_request,
)
from pa_agent.guardrails import NoopGuardrails
from pa_agent.policies.schema import Evidence, FactSheet, FactValue
from pa_agent.tools.attached import AttachedDocumentsBackend, attached_documents, case_backend
from pa_agent.tools.local import LocalToolBackend
from pa_agent.tools.toolbox import CaseToolbox
from tests.conftest import CASES_DIR, HARD_CASES_DIR

CASE = "O-P1-01"
PATIENT = f"pt-{CASE}"
NEW_TEXT = (
    "ARTERIAL BLOOD GAS REPORT\n"
    "Collected at rest, breathing room air, in the hospital pulmonary function lab.\n"
    "PaO2 55 mm Hg. Interpretation: hypoxemia.\n"
)


def _bundle(case: str = CASE) -> dict[str, Any]:
    folder = CASES_DIR / case if (CASES_DIR / case).exists() else HARD_CASES_DIR / case
    data: dict[str, Any] = json.loads((folder / "request_bundle.json").read_text())
    return data


def _abg(document_id: str = "doc-resubmit-abg", patient: str = PATIENT, text: str = NEW_TEXT):
    return document_reference(
        document_id=document_id,
        patient_id=patient,
        date="2026-09-02",
        text=text,
        type_code="11502-2",
        type_display="Laboratory report",
        author_display="Hospital pulmonary function lab",
    )


@pytest.fixture
def chart(case_warehouse: Warehouse) -> LocalToolBackend:
    return LocalToolBackend(case_warehouse)


def _all_case_folders() -> list[Path]:
    folders = (p for d in (CASES_DIR, HARD_CASES_DIR) for p in d.iterdir())
    return sorted(p for p in folders if (p / "request_bundle.json").exists())


def test_every_recorded_case_sees_exactly_the_chart(chart: LocalToolBackend) -> None:
    """No case's attachments add anything, so recorded replays stay byte-identical."""
    folders = _all_case_folders()
    assert len(folders) == 124
    for folder in folders:
        bundle = json.loads((folder / "request_bundle.json").read_text())
        patient = parse_pas_request(bundle).patient_id
        backend = case_backend(chart, bundle, patient)
        assert backend.list_documents(patient) == chart.list_documents(patient), folder.name
        query = "sleep apnea oxygen saturation"
        assert backend.search_documents(patient, query) == chart.search_documents(patient, query)


def test_a_resubmitted_document_is_listed_read_and_searched(chart: LocalToolBackend) -> None:
    bundle = add_supporting_documents(_bundle(), [_abg()])
    backend = case_backend(chart, bundle, PATIENT)
    listed = [d.document_id for d in backend.list_documents(PATIENT)]
    assert listed == ["doc-O-P1-01-visit", "doc-resubmit-abg"]  # date order kept
    (added,) = [d for d in backend.list_documents(PATIENT) if d.document_id == "doc-resubmit-abg"]
    assert added.length == len(NEW_TEXT) and added.type_display == "Laboratory report"
    document = backend.read_document("doc-resubmit-abg")
    assert document is not None and document.text == NEW_TEXT and document.patient_id == PATIENT
    hits = backend.search_documents(PATIENT, "arterial blood gas PaO2", k=3)
    assert hits[0].document_id == "doc-resubmit-abg"


def test_the_toolbox_wraps_an_attached_document_like_a_chart_document(
    chart: LocalToolBackend,
) -> None:
    bundle = add_supporting_documents(_bundle(), [_abg()])
    toolbox = CaseToolbox(case_backend(chart, bundle, PATIENT), PATIENT, NoopGuardrails())
    outcome = toolbox.run("read_document", {"document_id": "doc-resubmit-abg"})
    assert outcome.ok and outcome.document is not None
    assert outcome.payload["text"].startswith('<document id="doc-resubmit-abg">')


def test_the_chart_wins_over_an_attachment_reusing_its_id(chart: LocalToolBackend) -> None:
    forged = _abg(document_id="doc-O-P1-01-visit", text="PaO2 40 mm Hg at rest on room air.")
    backend = AttachedDocumentsBackend(
        chart, attached_documents({"entry": [{"resource": forged}]}, PATIENT)
    )
    document = backend.read_document("doc-O-P1-01-visit")
    assert document is not None and "PaO2 40" not in document.text
    assert backend.list_documents(PATIENT) == chart.list_documents(PATIENT)


def test_another_patients_attachment_is_dropped(chart: LocalToolBackend) -> None:
    other = _abg(patient="pt-C-A1-01")
    assert attached_documents({"entry": [{"resource": other}]}, PATIENT) == []
    assert case_backend(chart, {"entry": [{"resource": other}]}, PATIENT) is chart


def test_quotes_from_an_attached_document_can_be_verified(chart: LocalToolBackend) -> None:
    bundle = add_supporting_documents(_bundle(), [_abg()])
    sheet = FactSheet(
        policy_id="NCD-240.2",
        facts={
            "po2_mmhg": FactValue(
                status="found",
                value=55,
                subject="patient",
                evidence=[Evidence(document_id="doc-resubmit-abg", quote="PaO2 55 mm Hg")],
            )
        },
    )
    context = citation_context(sheet, PATIENT, case_backend(chart, bundle, PATIENT))
    assert context.documents["doc-resubmit-abg"].text == NEW_TEXT


def test_add_supporting_documents_appends_entries_and_supporting_info() -> None:
    original = _bundle()
    updated = add_supporting_documents(original, [_abg()])
    request = parse_pas_request(updated)
    assert request.supporting_info[-1] == "DocumentReference/doc-resubmit-abg"
    assert len(updated["entry"]) == len(original["entry"]) + 1
    assert "doc-resubmit-abg" not in json.dumps(original)  # the stored version is untouched


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        (_abg(document_id="doc-O-P1-01-visit"), "already in the request"),
        (_abg(patient="pt-C-A1-01"), "subject must be Patient/pt-O-P1-01"),
        (_abg(text="   "), "no base64 text"),
        ({"resourceType": "Observation", "id": "obs-1"}, "must be a DocumentReference"),
    ],
)
def test_add_supporting_documents_refuses_bad_documents(
    document: dict[str, Any], problem: str
) -> None:
    with pytest.raises(PasValidationError) as error:
        add_supporting_documents(_bundle(), [document])
    assert any(problem in issue for issue in error.value.issues)


def test_add_supporting_documents_needs_at_least_one() -> None:
    with pytest.raises(PasValidationError, match="no documents"):
        add_supporting_documents(_bundle(), [])
