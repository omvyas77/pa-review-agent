"""Warehouse table rows (SPEC section 2) and their Parquet schemas.

One Pydantic model per table. The FHIR parser produces these rows, the flattener writes them
to Parquet, and the warehouse returns them from queries, so every module agrees on one shape.

Rules from the spec: dates stay ISO strings (parsed at the edges), and every row records its
``source``: ``synthea`` for generated patients, ``scenario`` for test-case overlays.
"""

from __future__ import annotations

import types
from typing import TYPE_CHECKING, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    # Imported inside the two schema functions instead: only building the warehouse needs
    # pyarrow (155 MB). The deployed agent and tool Lambdas only query it with DuckDB, and
    # leaving pyarrow out keeps their zip bundle under Lambda's 250 MB limit.
    import pyarrow as pa

Source = Literal["synthea", "scenario"]


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class PatientRow(_Row):
    patient_id: str
    birth_date: str
    sex: str
    # Kept for fairness analysis only; the decision never reads them.
    race: str | None
    ethnicity: str | None
    state: str | None
    source: Source = "synthea"


class EncounterRow(_Row):
    encounter_id: str
    patient_id: str
    start: str | None
    end: str | None
    # "class" is a Python keyword, so the field is class_ and the column is "class".
    class_: str | None = Field(alias="class")
    type_code: str | None
    type_display: str | None
    reason_code: str | None
    source: Source = "synthea"


class ConditionRow(_Row):
    condition_id: str
    patient_id: str
    code_system: str | None
    code: str | None
    display: str | None
    onset: str | None
    abatement: str | None
    clinical_status: str | None
    encounter_id: str | None
    source: Source = "synthea"


class ObservationRow(_Row):
    observation_id: str
    patient_id: str
    code_system: str | None
    code: str | None
    display: str | None
    value_num: float | None
    value_unit: str | None
    value_text: str | None
    effective: str | None
    category: str | None
    encounter_id: str | None
    performer_type: str | None
    source: Source = "synthea"


class ProcedureRow(_Row):
    procedure_id: str
    patient_id: str
    code_system: str | None
    code: str | None
    display: str | None
    performed: str | None
    source: Source = "synthea"


class DocumentRow(_Row):
    document_id: str
    patient_id: str
    type_code: str | None
    type_display: str | None
    date: str | None
    author_role: str | None
    encounter_id: str | None
    text: str
    source: Source = "synthea"


class CoverageRow(_Row):
    coverage_id: str
    patient_id: str
    payer: str | None
    plan_type: str | None
    start: str | None
    end: str | None
    source: Source = "synthea"


class ClaimRow(_Row):
    claim_id: str
    patient_id: str
    created: str | None
    use: str | None
    item_codes: list[str]
    total: float | None
    source: Source = "synthea"


# Table name -> (row model, primary key). Rows are sorted by primary key when written.
TABLES: dict[str, tuple[type[_Row], str]] = {
    "patients": (PatientRow, "patient_id"),
    "encounters": (EncounterRow, "encounter_id"),
    "conditions": (ConditionRow, "condition_id"),
    "observations": (ObservationRow, "observation_id"),
    "procedures": (ProcedureRow, "procedure_id"),
    "documents": (DocumentRow, "document_id"),
    "coverage": (CoverageRow, "coverage_id"),
    "claims": (ClaimRow, "claim_id"),
}


def _arrow_type(annotation: object) -> pa.DataType:
    """Map a row field's Python type to an Arrow type (str, float, list[str], optionals)."""
    import pyarrow as pa

    if get_origin(annotation) in (Union, types.UnionType):
        (inner,) = [arg for arg in get_args(annotation) if arg is not type(None)]
        return _arrow_type(inner)
    if get_origin(annotation) is Literal or annotation is str:
        return pa.string()
    if annotation is float:
        return pa.float64()
    if get_origin(annotation) is list:
        return pa.list_(pa.string())
    raise TypeError(f"no Arrow type for {annotation!r}")


def arrow_schema(model: type[_Row]) -> pa.Schema:
    """The Parquet schema for a row model, columns in field order, named by alias."""
    import pyarrow as pa

    fields = []
    for name, field in model.model_fields.items():
        column = field.alias or name
        nullable = not field.is_required() or type(None) in get_args(field.annotation)
        fields.append(pa.field(column, _arrow_type(field.annotation), nullable=nullable))
    return pa.schema(fields)
