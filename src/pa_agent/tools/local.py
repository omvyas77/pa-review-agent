"""``ToolBackend`` over the local DuckDB warehouse.

Reads go straight to ``data.warehouse.Warehouse`` (parameterized SQL only). ``record_decision``
runs the guard, then appends an audit event to an in-memory list; Phase 5 swaps the list for
the DynamoDB ``pa_audit`` table.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from pa_agent.audit import AuditEvent, EventType, payload_sha256
from pa_agent.data.warehouse import Warehouse
from pa_agent.search import Bm25, snippet
from pa_agent.tools.backend import (
    ConditionInfo,
    DocumentInfo,
    DocumentText,
    EncounterInfo,
    ObservationInfo,
    PatientInfo,
    RecordDecisionArgs,
    RecordResult,
    SearchHit,
)
from pa_agent.tools.guard import record_decision_problems


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _new_id() -> str:
    return uuid.uuid4().hex


class LocalToolBackend:
    def __init__(
        self,
        warehouse: Warehouse,
        clock: Callable[[], str] = _utc_now,
        new_id: Callable[[], str] = _new_id,
    ) -> None:
        self._warehouse = warehouse
        self._clock = clock
        self._new_id = new_id
        self.audit: list[AuditEvent] = []

    def get_patient(self, patient_id: str) -> PatientInfo | None:
        row = self._warehouse.get_patient(patient_id)
        if row is None:
            return None
        return PatientInfo(patient_id=row.patient_id, birth_date=row.birth_date, sex=row.sex)

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionInfo]:
        return [
            ConditionInfo(
                code_system=row.code_system,
                code=row.code,
                display=row.display,
                onset=row.onset,
                clinical_status=row.clinical_status,
            )
            for row in self._warehouse.get_conditions(patient_id, active_only)
        ]

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationInfo]:
        return [
            ObservationInfo(
                observation_id=row.observation_id,
                code=row.code,
                display=row.display,
                value_num=row.value_num,
                value_unit=row.value_unit,
                value_text=row.value_text,
                effective=row.effective,
                performer_type=row.performer_type,
                encounter_id=row.encounter_id,
            )
            for row in self._warehouse.get_observations(patient_id, code, category, since)
        ]

    def get_encounters(self, patient_id: str) -> list[EncounterInfo]:
        return [
            EncounterInfo(
                encounter_id=row.encounter_id,
                encounter_class=row.class_,
                start=row.start,
                end=row.end,
                type_display=row.type_display,
            )
            for row in self._warehouse.get_encounters(patient_id)
        ]

    def list_documents(self, patient_id: str) -> list[DocumentInfo]:
        return [
            DocumentInfo(**summary.model_dump())
            for summary in self._warehouse.list_documents(patient_id)
        ]

    def read_document(self, document_id: str) -> DocumentText | None:
        row = self._warehouse.get_document(document_id)
        if row is None:
            return None
        return DocumentText(document_id=row.document_id, patient_id=row.patient_id, text=row.text)

    def search_documents(self, patient_id: str, query: str, k: int = 5) -> list[SearchHit]:
        documents = self._warehouse.get_documents(patient_id)
        index = Bm25([document.text for document in documents])
        return [
            SearchHit(
                document_id=documents[hit.index].document_id,
                snippet=snippet(documents[hit.index].text, query),
                score=hit.score,
            )
            for hit in index.search(query, k)
        ]

    def record_decision(self, args: RecordDecisionArgs) -> RecordResult:
        problems = record_decision_problems(args)
        details = args.model_dump()
        if problems:
            details["problems"] = problems
            event = self._append(args.case_id, "POLICY_BLOCKED", details)
            return RecordResult(ok=False, audit_event_id=event.event_id, error="; ".join(problems))
        event = self._append(args.case_id, "DECISION_RECORDED", details)
        return RecordResult(ok=True, audit_event_id=event.event_id)

    def _append(
        self, case_id: str, event_type: EventType, details: dict[str, object]
    ) -> AuditEvent:
        event = AuditEvent(
            case_id=case_id,
            event_id=self._new_id(),
            ts=self._clock(),
            actor="agent",
            event_type=event_type,
            details=details,
            payload_sha256=payload_sha256(details),
        )
        self.audit.append(event)
        return event
