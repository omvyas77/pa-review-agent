"""PAS-style request Bundles: build, parse and validate; ClaimResponse status mapping."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from pa_agent.fhir.pas import (
    HCPCS,
    CaseStatus,
    PasValidationError,
    attached_documents,
    build_request_bundle,
    claim_response,
    parse_pas_request,
    submit_ack_bundle,
)


def request() -> dict[str, Any]:
    patient = {"resourceType": "Patient", "id": "pt-T-01"}
    document = {
        "resourceType": "DocumentReference",
        "id": "doc-T-01-visit",
        "subject": {"reference": "Patient/pt-T-01"},
    }
    observation = {"resourceType": "Observation", "id": "obs-T-01-ahi"}
    return build_request_bundle(
        case_id="T-01",
        created="2026-06-01",
        hcpcs="E0601",
        diagnoses=[("G47.33", "Obstructive sleep apnea (adult) (pediatric)"), ("I10", "x")],
        patient=patient,
        coverage={"resourceType": "Coverage", "id": "cov-T-01"},
        insurer={"resourceType": "Organization", "id": "org-health-plan"},
        provider={"resourceType": "Organization", "id": "org-clinic"},
        practitioner={"resourceType": "Practitioner", "id": "prac-T-01"},
        supporting=[document, observation],
        extra=[patient],  # duplicates are dropped
    )


def test_round_trip() -> None:
    bundle = request()
    assert bundle["entry"][0]["resource"]["resourceType"] == "Claim"
    assert len(bundle["entry"]) == 8  # no duplicate Patient
    parsed = parse_pas_request(bundle)
    assert parsed.case_id == "T-01"
    assert parsed.patient_id == "pt-T-01"
    assert parsed.hcpcs == "E0601"
    assert parsed.icd10_codes == ["G47.33", "I10"]
    assert parsed.supporting_info == [
        "DocumentReference/doc-T-01-visit",
        "Observation/obs-T-01-ahi",
    ]
    assert set(attached_documents(bundle)) == {"doc-T-01-visit"}


def claim(bundle: dict[str, Any]) -> dict[str, Any]:
    resource: dict[str, Any] = bundle["entry"][0]["resource"]
    return resource


def broken(edit: str) -> dict[str, Any]:
    bundle = copy.deepcopy(request())
    if edit == "use":
        claim(bundle)["use"] = "claim"
    elif edit == "hcpcs":
        claim(bundle)["item"][0]["productOrService"]["coding"][0]["system"] = "urn:other"
    elif edit == "icd10":
        claim(bundle)["diagnosis"] = []
    elif edit == "dangling":
        bundle["entry"] = [e for e in bundle["entry"] if e["resource"]["id"] != "doc-T-01-visit"]
    elif edit == "patient":
        del claim(bundle)["patient"]
    elif edit == "type":
        bundle["type"] = "transaction"
    return bundle


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ("use", "Claim.use must be 'preauthorization'"),
        ("hcpcs", "needs a HCPCS code"),
        ("icd10", "ICD-10-CM"),
        ("dangling", "DocumentReference/doc-T-01-visit does not resolve"),
        ("patient", "Claim.patient reference is required"),
        ("type", "Bundle.type must be 'collection'"),
    ],
)
def test_invalid_requests_list_their_problems(edit: str, message: str) -> None:
    with pytest.raises(PasValidationError) as error:
        parse_pas_request(broken(edit))
    assert any(message in issue for issue in error.value.issues)


def test_first_entry_must_be_a_claim() -> None:
    bundle = request()
    bundle["entry"].reverse()
    with pytest.raises(PasValidationError, match="first entry must be a Claim"):
        parse_pas_request(bundle)


@pytest.mark.parametrize("bad", [None, [], {"resourceType": "Patient"}, {"resourceType": "Bundle"}])
def test_non_bundles_are_rejected(bad: Any) -> None:
    with pytest.raises(PasValidationError):
        parse_pas_request(bad)


def test_hcpcs_uses_the_cms_code_system() -> None:
    assert claim(request())["item"][0]["productOrService"]["coding"][0]["system"] == HCPCS


@pytest.mark.parametrize(
    ("status", "outcome", "disposition"),
    [
        (CaseStatus.RECEIVED, "queued", "Pended for clinical review"),
        (CaseStatus.RUNNING, "queued", "Pended for clinical review"),
        (CaseStatus.ROUTED, "queued", "Pended for clinical review"),
        (CaseStatus.PENDED, "queued", "Additional information requested: CP100"),
        (CaseStatus.APPROVED, "complete", "Approved"),
        (CaseStatus.CLINICIAN_APPROVED, "complete", "Approved"),
        (CaseStatus.ERROR, "error", "Processing error; pended for clinical review"),
    ],
)
def test_claim_response_follows_the_spec_mapping(
    status: CaseStatus, outcome: str, disposition: str
) -> None:
    response = claim_response(
        case_id="T-01",
        status=status,
        created="2026-06-02",
        patient_ref="Patient/pt-T-01",
        insurer_ref="Organization/org-health-plan",
        reason_codes=["CP100"],
    )
    assert response["outcome"] == outcome
    assert response["disposition"] == disposition


def test_only_a_clinician_denial_says_denied_and_it_needs_a_reason() -> None:
    kwargs: dict[str, Any] = {
        "case_id": "T-01",
        "status": CaseStatus.CLINICIAN_DENIED,
        "created": "2026-06-02",
        "patient_ref": "Patient/pt-T-01",
        "insurer_ref": "Organization/org-health-plan",
    }
    with pytest.raises(ValueError, match="needs a reason"):
        claim_response(**kwargs)
    denied = claim_response(**kwargs, clinician_reason="AHI below threshold")
    assert denied["disposition"] == "Denied: AHI below threshold"
    # No agent status maps to "Denied".
    agent_statuses = set(CaseStatus) - {CaseStatus.CLINICIAN_DENIED}
    for status in agent_statuses:
        response = claim_response(**{**kwargs, "status": status})
        assert "Denied" not in response["disposition"]


def test_submit_acknowledgement_is_a_queued_claim_response() -> None:
    ack = submit_ack_bundle(parse_pas_request(request()), created="2026-06-01T12:00:00Z")
    response = ack["entry"][0]["resource"]
    assert response["resourceType"] == "ClaimResponse"
    assert response["outcome"] == "queued"
    assert response["identifier"][0]["value"] == "T-01"
