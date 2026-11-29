"""Document text for the console's viewer (``GET /cases/{case_id}`` returns cited documents).

A reviewer must see each quote inside its document, so the case view carries the text of every
cited document and of every document the provider attached. Attachments come from the stored
request Bundle; chart documents come through the same ``read_document`` tool the agent used:

* deployed: ``LambdaDocumentReader`` invokes the tools Lambda directly (the API role may invoke
  that one function), with the same event and tool name the Gateway sends;
* locally: the ``LocalToolBackend`` over DuckDB.

Documents never change once written, so texts are cached per Lambda container.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from pa_agent.tools.attached import attached_documents
from pa_agent.tools.backend import DocumentText
from pa_agent.tools.wire import TOOLS_TARGET, gateway_tool_name


class DocumentReader(Protocol):
    def read_document(self, document_id: str) -> DocumentText | None: ...


class ViewDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str
    source: str  # "request" (sent by the provider) or "chart"
    type_display: str | None = None
    date: str | None = None
    text: str


class LambdaDocumentReader:
    def __init__(self, client: Any, function_name: str) -> None:
        self._client = client
        self._function_name = function_name
        self._cache: dict[str, DocumentText | None] = {}
        context = {
            "custom": {"bedrockAgentCoreToolName": gateway_tool_name(TOOLS_TARGET, "read_document")}
        }
        self._client_context = base64.b64encode(json.dumps(context).encode("utf-8")).decode("ascii")

    def read_document(self, document_id: str) -> DocumentText | None:
        if document_id not in self._cache:
            response = self._client.invoke(
                FunctionName=self._function_name,
                Payload=json.dumps({"document_id": document_id, "max_chars": 20000}).encode(),
                ClientContext=self._client_context,
            )
            reply = json.loads(response["Payload"].read())
            result = reply.get("result")
            self._cache[document_id] = (
                None if result is None else DocumentText.model_validate(result)
            )
        return self._cache[document_id]


def cited_document_ids(fact_sheet: dict[str, Any] | None) -> list[str]:
    """Every document id a fact or a conflict candidate cites, in first-cited order."""
    ids: list[str] = []
    for fact in (fact_sheet or {}).get("facts", {}).values():
        evidence = list(fact.get("evidence", []))
        for candidate in fact.get("candidates", []):
            evidence += candidate.get("evidence", [])
        ids += [item["document_id"] for item in evidence]
    return list(dict.fromkeys(ids))


def view_documents(
    request_bundle: dict[str, Any],
    patient_id: str,
    cited: Iterable[str],
    reader: DocumentReader,
) -> list[ViewDocument]:
    """Attached documents first (as sent), then cited chart documents of the same patient."""
    attached = {d.document_id: d for d in attached_documents(request_bundle, patient_id)}
    shown: dict[str, ViewDocument] = {}
    for document_id in [*attached, *cited]:
        if document_id in shown:
            continue
        chart = reader.read_document(document_id)
        if chart is not None and chart.patient_id == patient_id:
            # The chart wins, as in the agent's AttachedDocumentsBackend.
            meta = attached.get(document_id)
            shown[document_id] = ViewDocument(
                document_id=document_id,
                source="chart",
                type_display=meta.type_display if meta else None,
                date=meta.date if meta else None,
                text=chart.text,
            )
        elif document_id in attached:
            document = attached[document_id]
            shown[document_id] = ViewDocument(
                document_id=document_id,
                source="request",
                type_display=document.type_display,
                date=document.date,
                text=document.text,
            )
    return list(shown.values())
