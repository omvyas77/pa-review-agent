"""The tool contract (SPEC section 6): one protocol, a local and a Gateway backend.

The agent only ever talks to a ``ToolBackend``. Locally it is ``LocalToolBackend`` over DuckDB;
deployed, it is an MCP client for AgentCore Gateway, whose Lambda calls the same DuckDB code.
Every return value is a typed model, so both backends must produce exactly the same shapes.
The Gateway backend lives in ``tools.gateway`` and its Lambdas in ``runtime.tool_lambdas``.

Additions to SPEC section 6 approved by the owner on 2026-11-21: ``get_observations`` rows carry
``encounter_id``, and ``get_encounters`` is a new read-only tool. Code needs them to compute
``is_inpatient_test`` and ``discharge_date`` from the encounter class (SPEC section 3).
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PatientInfo(_Out):
    patient_id: str
    birth_date: str
    sex: str


class ConditionInfo(_Out):
    code_system: str | None
    code: str | None
    display: str | None
    onset: str | None
    clinical_status: str | None


class ObservationInfo(_Out):
    observation_id: str
    code: str | None
    display: str | None
    value_num: float | None
    value_unit: str | None
    value_text: str | None
    effective: str | None
    performer_type: str | None
    encounter_id: str | None


class EncounterInfo(_Out):
    encounter_id: str
    # FHIR encounter class: AMB (outpatient), IMP (inpatient), EMER, HH (home health), ...
    encounter_class: str | None
    start: str | None
    end: str | None
    type_display: str | None


class DocumentInfo(_Out):
    document_id: str
    type_display: str | None
    date: str | None
    author_role: str | None
    length: int


class DocumentText(_Out):
    document_id: str
    patient_id: str
    # The full stored text. The LLM-facing toolbox truncates and wraps it in <document> tags;
    # citation verification always checks quotes against this full text.
    text: str


class SearchHit(_Out):
    document_id: str
    snippet: str
    score: float


class RecordDecisionArgs(_Out):
    """What the ``record`` node sends. Only engine-computed values; the LLM never calls this.

    ``decision`` is a plain string on purpose: if anything ever sent ``DENY``, the guard must
    see it and refuse it with an audit event, not fail earlier with a parsing error.
    """

    case_id: str
    # Optional: the AgentCore Gateway tool schema omits it when null (Cedar has no null type).
    policy_id: str | None = None
    decision: str
    all_criteria_met: bool
    unverified_facts: int = Field(ge=0)
    reason_codes: list[str]
    summary: str
    prompt_version: str


class RecordResult(_Out):
    ok: bool
    audit_event_id: str | None = None
    error: str | None = None


class ToolBackend(Protocol):
    def get_patient(self, patient_id: str) -> PatientInfo | None: ...

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionInfo]: ...

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationInfo]: ...

    def get_encounters(self, patient_id: str) -> list[EncounterInfo]: ...

    def list_documents(self, patient_id: str) -> list[DocumentInfo]: ...

    def read_document(self, document_id: str) -> DocumentText | None: ...

    def search_documents(self, patient_id: str, query: str, k: int = 5) -> list[SearchHit]: ...

    def record_decision(self, args: RecordDecisionArgs) -> RecordResult: ...
