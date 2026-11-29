"""Documents attached to the request Bundle, as a second document source next to the chart.

In Da Vinci PAS the provider sends supporting documentation inside the request Bundle. The
agent reads the payer-side chart (the warehouse) through its tools, and until Phase 6 every
document attached to a test request was also in that chart. A document sent *only* with the
request, above all the one a provider adds after a PEND ("please send the sleep study"),
exists nowhere else, so without this module the agent would never see it.

``AttachedDocumentsBackend`` wraps any ``ToolBackend`` (local DuckDB or the Gateway) and adds
the Bundle's DocumentReferences to the three document tools:

* ``list_documents``: the chart's documents, plus attached ones the chart doesn't have;
* ``read_document``: the chart first, then the attachments;
* ``search_documents``: chart hits plus BM25 hits over the extra attachments.

Rules, each a safety choice:

* **The chart wins.** An attachment whose id is already in the chart is ignored, so a request
  can't replace a chart document's text by reusing its id.
* **Only the request's patient.** An attachment whose ``subject`` is another patient is dropped,
  the same rule the toolbox applies to the chart.
* **Nothing else changes.** The wrapped backend still goes through ``CaseToolbox`` (guardrails,
  ``<document>`` wrapping, truncation) and the citation checks read the same full text. When a
  request has no extra attachments, every call returns exactly what the chart returns, so the
  recorded replays stay byte-identical (a test checks all 124 cases).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pa_agent.fhir.parse import parse_document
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
    ToolBackend,
)


class AttachedDocument(DocumentText):
    """An attachment's text plus the fields ``list_documents`` shows."""

    type_display: str | None
    date: str | None
    author_role: str | None


def attached_documents(bundle: Mapping[str, Any], patient_id: str) -> list[AttachedDocument]:
    """The Bundle's DocumentReferences about ``patient_id`` that have text, in Bundle order."""
    documents = []
    for entry in bundle.get("entry") or []:
        resource = entry.get("resource") if isinstance(entry, Mapping) else None
        if not isinstance(resource, Mapping) or resource.get("resourceType") != "DocumentReference":
            continue
        row = parse_document(resource)
        if row.patient_id != patient_id or not row.text:
            continue
        documents.append(
            AttachedDocument(
                document_id=row.document_id,
                patient_id=row.patient_id,
                text=row.text,
                type_display=row.type_display,
                date=row.date,
                author_role=row.author_role,
            )
        )
    return documents


def _sort_key(info: DocumentInfo) -> tuple[bool, str, str]:
    # The warehouse orders by date then id, with undated documents last; keep that order.
    return (info.date is None, info.date or "", info.document_id)


class AttachedDocumentsBackend:
    """A ``ToolBackend`` that adds a request's attached documents to the chart's."""

    def __init__(self, inner: ToolBackend, documents: Sequence[AttachedDocument]) -> None:
        self._inner = inner
        self._documents = {document.document_id: document for document in documents}
        # Attachments the chart doesn't have, per patient; computed on first use.
        self._extra: dict[str, list[AttachedDocument]] = {}

    def _extras(self, patient_id: str) -> list[AttachedDocument]:
        if patient_id not in self._extra:
            in_chart = {info.document_id for info in self._inner.list_documents(patient_id)}
            self._extra[patient_id] = [
                document
                for document in self._documents.values()
                if document.patient_id == patient_id and document.document_id not in in_chart
            ]
        return self._extra[patient_id]

    # --- the three document tools ---------------------------------------------------------

    def list_documents(self, patient_id: str) -> list[DocumentInfo]:
        chart = self._inner.list_documents(patient_id)
        extras = self._extras(patient_id)
        if not extras:
            return chart
        added = [
            DocumentInfo(
                document_id=document.document_id,
                type_display=document.type_display,
                date=document.date,
                author_role=document.author_role,
                length=len(document.text),
            )
            for document in extras
        ]
        return sorted([*chart, *added], key=_sort_key)

    def read_document(self, document_id: str) -> DocumentText | None:
        document = self._inner.read_document(document_id)
        if document is not None:
            return document
        attached = self._documents.get(document_id)
        if attached is None:
            return None
        return DocumentText(
            document_id=attached.document_id, patient_id=attached.patient_id, text=attached.text
        )

    def search_documents(self, patient_id: str, query: str, k: int = 5) -> list[SearchHit]:
        chart = self._inner.search_documents(patient_id, query, k)
        extras = self._extras(patient_id)
        if not extras:
            return chart
        # Two BM25 indexes give scores on similar but not identical scales; merging by score is
        # an approximation, fine for the one or two short documents a resubmission adds.
        hits = Bm25([document.text for document in extras]).search(query, k)
        added = [
            SearchHit(
                document_id=extras[hit.index].document_id,
                snippet=snippet(extras[hit.index].text, query),
                score=hit.score,
            )
            for hit in hits
        ]
        return sorted([*chart, *added], key=lambda hit: -hit.score)[:k]

    # --- everything else goes straight to the chart ---------------------------------------

    def get_patient(self, patient_id: str) -> PatientInfo | None:
        return self._inner.get_patient(patient_id)

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionInfo]:
        return self._inner.get_conditions(patient_id, active_only)

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationInfo]:
        return self._inner.get_observations(patient_id, code, category, since)

    def get_encounters(self, patient_id: str) -> list[EncounterInfo]:
        return self._inner.get_encounters(patient_id)

    def record_decision(self, args: RecordDecisionArgs) -> RecordResult:
        return self._inner.record_decision(args)


def case_backend(
    backend: ToolBackend, request_bundle: Mapping[str, Any], patient_id: str
) -> ToolBackend:
    """The backend one case reads through: the chart plus the request's attachments."""
    documents = attached_documents(request_bundle, patient_id)
    if not documents:
        return backend
    return AttachedDocumentsBackend(backend, documents)
