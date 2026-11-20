"""Parse Synthea FHIR R4 bundles into warehouse rows.

FHIR resources arrive as nested JSON. This module is the only place that knows FHIR paths
(``code.coding[0].system`` and so on); everything downstream sees typed rows.

Unknown resource types are skipped on purpose: the warehouse keeps only what the coverage
policies and the agent's tools need.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pa_agent.data.tables import (
    TABLES,
    ClaimRow,
    ConditionRow,
    CoverageRow,
    DocumentRow,
    EncounterRow,
    ObservationRow,
    PatientRow,
    ProcedureRow,
    Source,
)

Resource = Mapping[str, Any]

RACE_URL = "http://hl7.org/fhir/us/core/StructureDefinition/us-core-race"
ETHNICITY_URL = "http://hl7.org/fhir/us/core/StructureDefinition/us-core-ethnicity"


@dataclass
class ParsedBundle:
    """Rows extracted from one bundle, grouped by warehouse table."""

    patients: list[PatientRow] = field(default_factory=list)
    encounters: list[EncounterRow] = field(default_factory=list)
    conditions: list[ConditionRow] = field(default_factory=list)
    observations: list[ObservationRow] = field(default_factory=list)
    procedures: list[ProcedureRow] = field(default_factory=list)
    documents: list[DocumentRow] = field(default_factory=list)
    coverage: list[CoverageRow] = field(default_factory=list)
    claims: list[ClaimRow] = field(default_factory=list)


def parse_bundle(bundle: Resource, source: Source = "synthea") -> ParsedBundle:
    """Every supported resource in a bundle, as rows tagged with their ``source``.

    Synthea bundles are ``synthea``; test-case charts from the case generator are ``scenario``
    (SPEC section 2), so a query can always tell generated patients from overlays.
    """
    parsed = ParsedBundle()
    for entry in bundle.get("entry") or []:
        resource = entry.get("resource") or {}
        kind = resource.get("resourceType")
        if kind == "Patient":
            parsed.patients.append(parse_patient(resource))
        elif kind == "Encounter":
            parsed.encounters.append(parse_encounter(resource))
        elif kind == "Condition":
            parsed.conditions.append(parse_condition(resource))
        elif kind == "Observation":
            parsed.observations.append(parse_observation(resource))
        elif kind == "Procedure":
            parsed.procedures.append(parse_procedure(resource))
        elif kind == "DocumentReference":
            parsed.documents.append(parse_document(resource))
        elif kind == "Claim":
            parsed.claims.append(parse_claim(resource))
        elif kind == "ExplanationOfBenefit":
            parsed.coverage.extend(parse_coverage(resource))
        elif kind == "Coverage":
            parsed.coverage.append(parse_coverage_resource(resource))
    if source != "synthea":
        for name in TABLES:
            rows = getattr(parsed, name)
            setattr(parsed, name, [row.model_copy(update={"source": source}) for row in rows])
    return parsed


# ---------------------------------------------------------------------------------------------
# Small path helpers
# ---------------------------------------------------------------------------------------------


def ref_id(reference: Resource | None) -> str | None:
    """``{"reference": "urn:uuid:abc"}`` or ``"Patient/abc"`` -> ``"abc"``."""
    if not reference:
        return None
    value = reference.get("reference")
    if not isinstance(value, str):
        return None
    if value.startswith("urn:uuid:"):
        return value.removeprefix("urn:uuid:")
    return value.rsplit("/", 1)[-1]


def first(items: Sequence[Any] | None) -> Any:
    return items[0] if items else None


def first_coding(concept: Resource | None) -> Resource:
    return first((concept or {}).get("coding")) or {}


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _omb_display(resource: Resource, url: str) -> str | None:
    """US Core race/ethnicity: the ``text`` sub-extension, else the OMB category display."""
    for extension in resource.get("extension") or []:
        if extension.get("url") != url:
            continue
        subs = extension.get("extension") or []
        for sub in subs:
            if sub.get("url") == "text" and isinstance(sub.get("valueString"), str):
                return str(sub["valueString"])
        for sub in subs:
            if sub.get("url") == "ombCategory":
                return _str((sub.get("valueCoding") or {}).get("display"))
    return None


# ---------------------------------------------------------------------------------------------
# One parser per resource type
# ---------------------------------------------------------------------------------------------


def parse_patient(resource: Resource) -> PatientRow:
    address = first(resource.get("address")) or {}
    return PatientRow(
        patient_id=resource["id"],
        birth_date=resource["birthDate"],
        sex=resource.get("gender") or "unknown",
        race=_omb_display(resource, RACE_URL),
        ethnicity=_omb_display(resource, ETHNICITY_URL),
        state=_str(address.get("state")),
    )


def parse_encounter(resource: Resource) -> EncounterRow:
    period = resource.get("period") or {}
    kind = first_coding(first(resource.get("type")))
    return EncounterRow(
        encounter_id=resource["id"],
        patient_id=ref_id(resource.get("subject")) or "",
        start=_str(period.get("start")),
        end=_str(period.get("end")),
        class_=_str((resource.get("class") or {}).get("code")),
        type_code=_str(kind.get("code")),
        type_display=_str(kind.get("display")),
        reason_code=_str(first_coding(first(resource.get("reasonCode"))).get("code")),
    )


def parse_condition(resource: Resource) -> ConditionRow:
    coding = first_coding(resource.get("code"))
    return ConditionRow(
        condition_id=resource["id"],
        patient_id=ref_id(resource.get("subject")) or "",
        code_system=_str(coding.get("system")),
        code=_str(coding.get("code")),
        display=_str(coding.get("display")),
        onset=_str(resource.get("onsetDateTime")),
        abatement=_str(resource.get("abatementDateTime")),
        clinical_status=_str(first_coding(resource.get("clinicalStatus")).get("code")),
        encounter_id=ref_id(resource.get("encounter")),
    )


def parse_observation(resource: Resource) -> ObservationRow:
    """Quantity values go to value_num and value_unit; coded or string values to value_text.

    Multi-part observations (blood pressure) keep their parts in ``component``; v1 stores the
    parent row only, because no coverage rule reads a component.
    """
    coding = first_coding(resource.get("code"))
    quantity = resource.get("valueQuantity") or {}
    concept = resource.get("valueCodeableConcept")
    value_text = _str(resource.get("valueString"))
    if value_text is None and concept:
        value_text = _str(concept.get("text")) or _str(first_coding(concept).get("display"))
    performer = first(resource.get("performer")) or {}
    return ObservationRow(
        observation_id=resource["id"],
        patient_id=ref_id(resource.get("subject")) or "",
        code_system=_str(coding.get("system")),
        code=_str(coding.get("code")),
        display=_str(coding.get("display")),
        value_num=_num(quantity.get("value")),
        value_unit=_str(quantity.get("unit")),
        value_text=value_text,
        effective=_str(resource.get("effectiveDateTime")),
        category=_str(first_coding(first(resource.get("category"))).get("code")),
        encounter_id=ref_id(resource.get("encounter")),
        performer_type=_str(performer.get("type")),
    )


def parse_procedure(resource: Resource) -> ProcedureRow:
    coding = first_coding(resource.get("code"))
    performed = _str(resource.get("performedDateTime"))
    if performed is None:
        performed = _str((resource.get("performedPeriod") or {}).get("start"))
    return ProcedureRow(
        procedure_id=resource["id"],
        patient_id=ref_id(resource.get("subject")) or "",
        code_system=_str(coding.get("system")),
        code=_str(coding.get("code")),
        display=_str(coding.get("display")),
        performed=performed,
    )


def decode_attachment(attachment: Resource) -> str:
    """Clinical note text is base64 in ``attachment.data``. Bad data yields an empty note."""
    data = attachment.get("data")
    if not isinstance(data, str):
        return ""
    try:
        return base64.b64decode(data, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return ""


def parse_document(resource: Resource) -> DocumentRow:
    kind = first_coding(resource.get("type"))
    attachment = (first(resource.get("content")) or {}).get("attachment") or {}
    author = first(resource.get("author")) or {}
    reference = _str(author.get("reference")) or ""
    # Synthea authors are practitioners; scenario overlays set other roles (DME supplier, lab).
    author_role = reference.split("/")[0].split("?")[0].lower() or None
    context = resource.get("context") or {}
    return DocumentRow(
        document_id=resource["id"],
        patient_id=ref_id(resource.get("subject")) or "",
        type_code=_str(kind.get("code")),
        type_display=_str(kind.get("display")),
        date=_str(resource.get("date")),
        author_role=author_role,
        encounter_id=ref_id(first(context.get("encounter"))),
        text=decode_attachment(attachment),
    )


def parse_claim(resource: Resource) -> ClaimRow:
    codes = [
        code
        for item in resource.get("item") or []
        if (code := _str(first_coding(item.get("productOrService")).get("code")))
    ]
    return ClaimRow(
        claim_id=resource["id"],
        patient_id=ref_id(resource.get("patient")) or "",
        created=_str(resource.get("created")),
        use=_str(resource.get("use")),
        item_codes=codes,
        total=_num((resource.get("total") or {}).get("value")),
    )


def parse_coverage(eob: Resource) -> list[CoverageRow]:
    """Synthea exports no standalone Coverage; each ExplanationOfBenefit contains one.

    One row per EOB: the payer and plan that covered that claim, for the EOB's billable period.
    """
    period = eob.get("billablePeriod") or {}
    rows = []
    for contained in eob.get("contained") or []:
        if contained.get("resourceType") != "Coverage":
            continue
        rows.append(
            CoverageRow(
                coverage_id=f"{eob['id']}-{contained.get('id') or 'coverage'}",
                patient_id=ref_id(contained.get("beneficiary")) or ref_id(eob.get("patient")) or "",
                payer=_str((first(contained.get("payor")) or {}).get("display")),
                plan_type=_str((contained.get("type") or {}).get("text")),
                start=_str(period.get("start")),
                end=_str(period.get("end")),
            )
        )
    return rows


def parse_coverage_resource(resource: Resource) -> CoverageRow:
    """A standalone Coverage (the case generator writes these; Synthea doesn't)."""
    period = resource.get("period") or {}
    return CoverageRow(
        coverage_id=resource["id"],
        patient_id=ref_id(resource.get("beneficiary")) or "",
        payer=_str((first(resource.get("payor")) or {}).get("display")),
        plan_type=_str((resource.get("type") or {}).get("text")),
        start=_str(period.get("start")),
        end=_str(period.get("end")),
    )
