"""PAS-style prior-authorization request Bundles and ClaimResponses (SPEC sections 7 and 8).

Modeled on HL7 Da Vinci PAS, simplified: a ``collection`` Bundle whose first entry is a Claim
(``use: preauthorization``), followed by every resource the Claim references. Full PAS profile
validation is out of scope (a documented limitation); this module checks the shape the agent
relies on: required Claim fields, a HCPCS item, an ICD-10-CM diagnosis, and that every
reference resolves inside the Bundle.

Three entry points:

* ``build_request_bundle``: used by the case generator (and later by the demo console).
* ``parse_pas_request``: intake. Returns a typed ``PasRequest`` or raises
  ``PasValidationError`` listing every problem (the API turns it into an OperationOutcome).
* ``claim_response`` / ``submit_ack_bundle``: the status mapping in SPEC section 7.
* ``document_reference`` / ``add_supporting_documents``: a resubmission after a PEND (Phase 6,
  ``POST /cases/{case_id}/supporting-info``) appends DocumentReferences to the stored request.
"""

from __future__ import annotations

import base64
import copy
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.fhir.parse import decode_attachment

ICD10_CM = "http://hl7.org/fhir/sid/icd-10-cm"
# HCPCS Level II canonical URI as published by HL7 terminology. Not re-checked online
# (terminology.hl7.org refused the fetch on 2026-11-20); recorded in docs/PROGRESS.md.
HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
CLAIM_TYPE = "http://terminology.hl7.org/CodeSystem/claim-type"
PROCESS_PRIORITY = "http://terminology.hl7.org/CodeSystem/processpriority"
INFO_CATEGORY = "http://terminology.hl7.org/CodeSystem/claiminformationcategory"
CASE_ID_SYSTEM = "urn:pa-agent:case"
FULL_URL_BASE = "https://example.org/fhir"
LOINC = "http://loinc.org"

Resource = dict[str, Any]


def full_url(resource: Mapping[str, Any]) -> str:
    return f"{FULL_URL_BASE}/{resource['resourceType']}/{resource['id']}"


def _reference(resource: Mapping[str, Any]) -> dict[str, str]:
    return {"reference": f"{resource['resourceType']}/{resource['id']}"}


def build_request_bundle(
    *,
    case_id: str,
    created: str,
    hcpcs: str,
    diagnoses: Sequence[tuple[str, str]],
    patient: Resource,
    coverage: Resource,
    insurer: Resource,
    provider: Resource,
    practitioner: Resource,
    supporting: Sequence[Resource],
    extra: Sequence[Resource] = (),
) -> Resource:
    """A collection Bundle: the Claim first, then everything it references.

    ``supporting`` (DocumentReferences and Observations) become ``Claim.supportingInfo``;
    ``extra`` are resources those reference in turn (encounters, other organizations).
    """
    claim: Resource = {
        "resourceType": "Claim",
        "id": f"claim-{case_id}",
        "identifier": [{"system": CASE_ID_SYSTEM, "value": case_id}],
        "status": "active",
        "type": {"coding": [{"system": CLAIM_TYPE, "code": "professional"}]},
        "use": "preauthorization",
        "patient": _reference(patient),
        "created": created,
        "insurer": _reference(insurer),
        "provider": _reference(provider),
        "priority": {"coding": [{"system": PROCESS_PRIORITY, "code": "normal"}]},
        "careTeam": [{"sequence": 1, "provider": _reference(practitioner)}],
        "insurance": [{"sequence": 1, "focal": True, "coverage": _reference(coverage)}],
        "diagnosis": [
            {
                "sequence": index,
                "diagnosisCodeableConcept": {
                    "coding": [{"system": ICD10_CM, "code": code, "display": display}]
                },
            }
            for index, (code, display) in enumerate(diagnoses, start=1)
        ],
        "supportingInfo": [
            {
                "sequence": index,
                "category": {"coding": [{"system": INFO_CATEGORY, "code": "info"}]},
                "valueReference": _reference(resource),
            }
            for index, resource in enumerate(supporting, start=1)
        ],
        "item": [
            {
                "sequence": 1,
                "productOrService": {"coding": [{"system": HCPCS, "code": hcpcs}]},
                "quantity": {"value": 1},
            }
        ],
    }
    resources = [claim, patient, coverage, insurer, provider, practitioner, *supporting, *extra]
    unique: dict[str, Resource] = {}
    for resource in resources:
        unique.setdefault(full_url(resource), resource)
    return {
        "resourceType": "Bundle",
        "id": f"pas-request-{case_id}",
        "type": "collection",
        "timestamp": f"{created}T12:00:00Z" if len(created) == 10 else created,
        "entry": [{"fullUrl": url, "resource": resource} for url, resource in unique.items()],
    }


def document_reference(
    *,
    document_id: str,
    patient_id: str,
    date: str,
    text: str,
    type_code: str = "11506-3",
    type_display: str = "Progress note",
    author_display: str = "Submitting provider",
    author_reference: str = "Organization/org-clinic",
) -> Resource:
    """A DocumentReference carrying ``text`` as a base64 attachment, like the case charts."""
    return {
        "resourceType": "DocumentReference",
        "id": document_id,
        "status": "current",
        "type": {"coding": [{"system": LOINC, "code": type_code, "display": type_display}]},
        "subject": {"reference": f"Patient/{patient_id}"},
        "date": f"{date}T12:00:00Z" if len(date) == 10 else date,
        "author": [{"reference": author_reference, "display": author_display}],
        "content": [
            {
                "attachment": {
                    "contentType": "text/plain; charset=utf-8",
                    "data": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                }
            }
        ],
    }


def add_supporting_documents(bundle: Mapping[str, Any], documents: Sequence[Resource]) -> Resource:
    """A copy of ``bundle`` with ``documents`` appended as entries and ``Claim.supportingInfo``.

    Raises ``PasValidationError`` when a document is not a DocumentReference about the Claim's
    patient, has no text, or reuses an id already in the Bundle: a resubmission adds evidence,
    it never replaces what was sent before (the earlier version stays in the audit trail).
    """
    request = parse_pas_request(bundle)
    updated: Resource = copy.deepcopy(dict(bundle))
    existing = {f"{e['resource']['resourceType']}/{e['resource']['id']}" for e in updated["entry"]}
    issues: list[str] = []
    if not documents:
        issues.append("no documents given")
    for index, document in enumerate(documents):
        where = f"documents[{index}]"
        if document.get("resourceType") != "DocumentReference" or not document.get("id"):
            issues.append(f"{where} must be a DocumentReference with an id")
            continue
        key = f"DocumentReference/{document['id']}"
        if key in existing:
            issues.append(f"{where}: id {document['id']} is already in the request")
        if _ref(document.get("subject")) != f"Patient/{request.patient_id}":
            issues.append(f"{where}: subject must be Patient/{request.patient_id}")
        attachment = ((document.get("content") or [{}])[0] or {}).get("attachment") or {}
        if not decode_attachment(attachment).strip():
            issues.append(f"{where}: attachment has no base64 text")
        existing.add(key)
    if issues:
        raise PasValidationError(issues)
    claim = updated["entry"][0]["resource"]
    info = claim.setdefault("supportingInfo", [])
    for document in documents:
        info.append(
            {
                "sequence": len(info) + 1,
                "category": {"coding": [{"system": INFO_CATEGORY, "code": "info"}]},
                "valueReference": _reference(document),
            }
        )
        updated["entry"].append({"fullUrl": full_url(document), "resource": dict(document)})
    return updated


# ---------------------------------------------------------------------------------------------
# Intake: parse and validate
# ---------------------------------------------------------------------------------------------


class PasRequest(BaseModel):
    """What intake needs from a request Bundle (SPEC section 5, ``request``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str
    case_id: str | None
    created: str
    patient_id: str
    provider_ref: str
    insurer_ref: str
    hcpcs: str
    icd10_codes: list[str]
    # "DocumentReference/doc-..." and "Observation/obs-..." references, in Claim order.
    supporting_info: list[str]


class PasValidationError(ValueError):
    """The Bundle is not a usable prior-authorization request. ``issues`` lists every problem."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues))
        self.issues = issues


def _coding(concept: Any) -> list[Mapping[str, Any]]:
    if not isinstance(concept, Mapping):
        return []
    codings = concept.get("coding")
    return [c for c in codings if isinstance(c, Mapping)] if isinstance(codings, list) else []


def _ref(value: Any) -> str | None:
    if isinstance(value, Mapping) and isinstance(value.get("reference"), str):
        return str(value["reference"])
    return None


def parse_pas_request(bundle: Any) -> PasRequest:
    """Validate a request Bundle's shape and return the fields intake uses."""
    issues: list[str] = []
    if not isinstance(bundle, Mapping) or bundle.get("resourceType") != "Bundle":
        raise PasValidationError(["not a FHIR Bundle"])
    if bundle.get("type") != "collection":
        issues.append("Bundle.type must be 'collection'")
    entries = bundle.get("entry")
    if not isinstance(entries, list) or not entries:
        raise PasValidationError([*issues, "Bundle has no entries"])

    resources: dict[str, Mapping[str, Any]] = {}
    for index, entry in enumerate(entries):
        resource = entry.get("resource") if isinstance(entry, Mapping) else None
        if not isinstance(resource, Mapping) or not {"resourceType", "id"} <= resource.keys():
            issues.append(f"entry {index} has no resource with resourceType and id")
            continue
        resources[f"{resource['resourceType']}/{resource['id']}"] = resource

    first = entries[0].get("resource") if isinstance(entries[0], Mapping) else None
    if not isinstance(first, Mapping) or first.get("resourceType") != "Claim":
        raise PasValidationError([*issues, "the first entry must be a Claim"])
    claim = first

    def need(field: str, expected: str) -> None:
        if claim.get(field) != expected:
            issues.append(f"Claim.{field} must be '{expected}'")

    need("status", "active")
    need("use", "preauthorization")
    created = claim.get("created")
    if not isinstance(created, str):
        issues.append("Claim.created is required")

    refs: dict[str, str | None] = {
        "patient": _ref(claim.get("patient")),
        "provider": _ref(claim.get("provider")),
        "insurer": _ref(claim.get("insurer")),
    }
    for name, value in refs.items():
        if value is None:
            issues.append(f"Claim.{name} reference is required")
    if refs["patient"] is not None and not refs["patient"].startswith("Patient/"):
        issues.append("Claim.patient must reference a Patient")

    supporting = [
        ref
        for info in claim.get("supportingInfo") or []
        if (ref := _ref(info.get("valueReference") if isinstance(info, Mapping) else None))
    ]
    others = [_ref(member.get("provider")) for member in claim.get("careTeam") or []]
    others += [_ref(item.get("coverage")) for item in claim.get("insurance") or []]
    for value in [*refs.values(), *supporting, *others]:
        if value is not None and value not in resources:
            issues.append(f"reference {value} does not resolve inside the Bundle")

    items = claim.get("item")
    hcpcs_codes = []
    if isinstance(items, list) and items and isinstance(items[0], Mapping):
        hcpcs_codes = [
            str(c["code"])
            for c in _coding(items[0].get("productOrService"))
            if c.get("system") == HCPCS and isinstance(c.get("code"), str)
        ]
    if not hcpcs_codes:
        issues.append("Claim.item[0].productOrService needs a HCPCS code")

    icd10 = [
        str(c["code"])
        for diagnosis in claim.get("diagnosis") or []
        if isinstance(diagnosis, Mapping)
        for c in _coding(diagnosis.get("diagnosisCodeableConcept"))
        if c.get("system") == ICD10_CM and isinstance(c.get("code"), str)
    ]
    if not icd10:
        issues.append("Claim.diagnosis needs at least one ICD-10-CM code")

    if issues:
        raise PasValidationError(issues)

    case_ids = [
        str(identifier["value"])
        for identifier in claim.get("identifier") or []
        if isinstance(identifier, Mapping) and identifier.get("system") == CASE_ID_SYSTEM
    ]
    # The checks above guarantee these are strings; the asserts tell mypy.
    patient_ref, provider_ref, insurer_ref = refs["patient"], refs["provider"], refs["insurer"]
    assert patient_ref and provider_ref and insurer_ref and isinstance(created, str)
    return PasRequest(
        claim_id=str(claim["id"]),
        case_id=case_ids[0] if case_ids else None,
        created=created,
        patient_id=patient_ref.removeprefix("Patient/"),
        provider_ref=provider_ref,
        insurer_ref=insurer_ref,
        hcpcs=hcpcs_codes[0],
        icd10_codes=icd10,
        supporting_info=supporting,
    )


def attached_documents(bundle: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """DocumentReference resources in a Bundle, by id."""
    return {
        str(entry["resource"]["id"]): entry["resource"]
        for entry in bundle.get("entry") or []
        if entry.get("resource", {}).get("resourceType") == "DocumentReference"
    }


# ---------------------------------------------------------------------------------------------
# ClaimResponse (SPEC section 7 mapping)
# ---------------------------------------------------------------------------------------------


class CaseStatus(StrEnum):
    """Internal case status (SPEC section 9)."""

    RECEIVED = "RECEIVED"
    RUNNING = "RUNNING"
    APPROVED = "APPROVED"
    PENDED = "PENDED"
    ROUTED = "ROUTED"
    CLINICIAN_APPROVED = "CLINICIAN_APPROVED"
    CLINICIAN_DENIED = "CLINICIAN_DENIED"
    ERROR = "ERROR"


_MAPPING: dict[CaseStatus, tuple[str, str]] = {
    CaseStatus.RECEIVED: ("queued", "Pended for clinical review"),
    CaseStatus.RUNNING: ("queued", "Pended for clinical review"),
    CaseStatus.ROUTED: ("queued", "Pended for clinical review"),
    CaseStatus.PENDED: ("queued", "Additional information requested"),
    CaseStatus.APPROVED: ("complete", "Approved"),
    CaseStatus.CLINICIAN_APPROVED: ("complete", "Approved"),
    CaseStatus.CLINICIAN_DENIED: ("complete", "Denied"),
    CaseStatus.ERROR: ("error", "Processing error; pended for clinical review"),
}


def claim_response(
    *,
    case_id: str,
    status: CaseStatus,
    created: str,
    patient_ref: str,
    insurer_ref: str,
    reason_codes: Sequence[str] = (),
    clinician_reason: str | None = None,
) -> Resource:
    """A simplified ClaimResponse reflecting the case status.

    Only a clinician can produce "Denied" (``CLINICIAN_DENIED``), and a denial must carry the
    clinician's reason.
    """
    outcome, disposition = _MAPPING[status]
    if status is CaseStatus.PENDED and reason_codes:
        disposition = f"{disposition}: {', '.join(reason_codes)}"
    if status is CaseStatus.CLINICIAN_DENIED:
        if not clinician_reason:
            raise ValueError("a clinician denial needs a reason")
        disposition = f"{disposition}: {clinician_reason}"
    return {
        "resourceType": "ClaimResponse",
        "id": f"claimresponse-{case_id}",
        "identifier": [{"system": CASE_ID_SYSTEM, "value": case_id}],
        "status": "active",
        "type": {"coding": [{"system": CLAIM_TYPE, "code": "professional"}]},
        "use": "preauthorization",
        "patient": {"reference": patient_ref},
        "created": created,
        "insurer": {"reference": insurer_ref},
        "outcome": outcome,
        "disposition": disposition,
    }


def submit_ack_bundle(request: PasRequest, created: str) -> Resource:
    """The 202 response to ``$submit``: a Bundle holding a queued ClaimResponse."""
    case_id = request.case_id or request.claim_id
    response = claim_response(
        case_id=case_id,
        status=CaseStatus.RECEIVED,
        created=created,
        patient_ref=f"Patient/{request.patient_id}",
        insurer_ref=request.insurer_ref,
    )
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": full_url(response), "resource": response}],
    }
