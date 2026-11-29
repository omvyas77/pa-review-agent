"""The two AWS Lambda functions behind the AgentCore Gateway (ToolsStack).

* ``tools_handler``: the seven read tools of SPEC section 6, answered by the same
  ``LocalToolBackend`` and DuckDB queries the agent uses on a laptop. At cold start it copies the
  case-patient Parquet files from S3 (``s3://$PA_DATA_BUCKET/warehouse/``) to ``/tmp``; warm
  invocations reuse the open warehouse.
* ``record_handler``: ``record_decision``. It re-checks the invariant in code with the same
  guard as the local backend (never DENY; APPROVE only on fully met, fully verified criteria),
  then writes an audit event and the case. This is the second of two independent checks: the
  AgentCore Policy (Cedar) rule at the Gateway runs first, and in log-only mode it lets a bad
  call through, which this guard then refuses with a ``POLICY_BLOCKED`` audit event.

The Gateway sends the tool's arguments as the Lambda ``event`` and the tool's full name
(``<target>___<tool>``) in ``context.client_context.custom["bedrockAgentCoreToolName"]``.
Both handlers answer ``{"result": ...}`` or ``{"error": ...}`` (``tools.wire``) and never raise:
an exception would surface to the agent as an opaque Gateway error.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from pa_agent.config import Settings
from pa_agent.data.tables import TABLES
from pa_agent.data.warehouse import Warehouse
from pa_agent.logs import configure_json_logging, log_event
from pa_agent.store import DecisionStore, DynamoStore, case_status, make_dynamo_store
from pa_agent.tools.backend import RecordDecisionArgs, RecordResult, ToolBackend
from pa_agent.tools.guard import record_decision_problems
from pa_agent.tools.local import LocalToolBackend
from pa_agent.tools.toolbox import (
    TOOL_ARGS,
    ConditionArgs,
    ObservationArgs,
    PatientArgs,
    ReadArgs,
    SearchArgs,
)
from pa_agent.tools.wire import brief_validation_error, strip_target

log = logging.getLogger(__name__)

WAREHOUSE_PREFIX = "warehouse/"
LOCAL_WAREHOUSE_DIR = Path("/tmp/warehouse")


def tool_name_from(context: Any) -> str:
    """The bare tool name from the Lambda context the Gateway sends (``""`` if absent)."""
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    return strip_target(str(custom.get("bedrockAgentCoreToolName", "")))


# --- read tools -------------------------------------------------------------------------------


def run_read_tool(backend: ToolBackend, name: str, event: Mapping[str, Any]) -> dict[str, Any]:
    model = TOOL_ARGS.get(name)
    if model is None:
        return {"error": f"unknown tool {name!r}"}
    try:
        args = model.model_validate(dict(event))
    except ValidationError as error:
        return {"error": f"invalid arguments: {brief_validation_error(error)}"}
    try:
        return {"result": _call(backend, name, args)}
    except Exception as error:  # report, never raise into the Gateway
        log_event(log, "tool_failed", logging.ERROR, step=name, error=type(error).__name__)
        return {"error": f"tool failed: {type(error).__name__}"}


def _call(backend: ToolBackend, name: str, args: Any) -> Any:
    if isinstance(args, ReadArgs):
        # The full stored text: the agent's toolbox truncates and wraps it for the model, and
        # citation checks need every character.
        document = backend.read_document(args.document_id)
        return None if document is None else document.model_dump()
    if isinstance(args, SearchArgs):
        hits = backend.search_documents(args.patient_id, args.query, args.k)
        return [hit.model_dump() for hit in hits]
    if isinstance(args, ConditionArgs):
        return [
            row.model_dump() for row in backend.get_conditions(args.patient_id, args.active_only)
        ]
    if isinstance(args, ObservationArgs):
        rows = backend.get_observations(args.patient_id, args.code, args.category, args.since)
        return [row.model_dump() for row in rows]
    assert isinstance(args, PatientArgs)
    if name == "get_patient":
        patient = backend.get_patient(args.patient_id)
        return None if patient is None else patient.model_dump()
    if name == "get_encounters":
        return [row.model_dump() for row in backend.get_encounters(args.patient_id)]
    return [row.model_dump() for row in backend.list_documents(args.patient_id)]


def download_warehouse(s3: Any, bucket: str, directory: Path = LOCAL_WAREHOUSE_DIR) -> Path:
    """Copy every warehouse table from S3 to local disk (Lambda's ``/tmp``)."""
    if not bucket:
        raise RuntimeError("PA_DATA_BUCKET is empty")
    directory.mkdir(parents=True, exist_ok=True)
    for table in TABLES:
        s3.download_file(
            bucket, f"{WAREHOUSE_PREFIX}{table}.parquet", str(directory / f"{table}.parquet")
        )
    return directory


_BACKEND: ToolBackend | None = None


def _tools_backend() -> ToolBackend:
    """Built once per Lambda container and reused by warm invocations."""
    global _BACKEND
    if _BACKEND is None:
        from pa_agent.aws import client

        settings = Settings()
        directory = download_warehouse(client(settings, "s3"), settings.pa_data_bucket)
        _BACKEND = LocalToolBackend(Warehouse(directory))
    return _BACKEND


def tools_handler(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    name = tool_name_from(context)
    try:
        backend = _tools_backend()
    except Exception as error:
        log_event(log, "warehouse_unavailable", logging.ERROR, error=type(error).__name__)
        return {"error": "tool backend unavailable"}
    return run_read_tool(backend, name, event)


# --- record_decision --------------------------------------------------------------------------


def record_with_guard(args: RecordDecisionArgs, store: DecisionStore) -> RecordResult:
    """Guard, then audit, then case: the audit event is written first, so it always exists."""
    problems = record_decision_problems(args)
    details: dict[str, Any] = args.model_dump()
    if problems:
        details["problems"] = problems
        event = store.append_audit(args.case_id, "agent", "POLICY_BLOCKED", details)
        log_event(
            log,
            "policy_blocked",
            logging.WARNING,
            case_id=args.case_id,
            decision=args.decision,
            layer="code",
            problems=problems,
        )
        return RecordResult(ok=False, audit_event_id=event.event_id, error="; ".join(problems))
    event = store.append_audit(args.case_id, "agent", "DECISION_RECORDED", details)
    store.record_decision(args, event.event_id)
    log_event(
        log,
        "decision_recorded",
        case_id=args.case_id,
        outcome=args.decision,
        status=case_status(args.decision, args.reason_codes),
    )
    return RecordResult(ok=True, audit_event_id=event.event_id)


def run_record(
    store_factory: Callable[[], DynamoStore], event: Mapping[str, Any]
) -> dict[str, Any]:
    try:
        args = RecordDecisionArgs.model_validate(dict(event))
    except ValidationError as error:
        return {"error": f"invalid arguments: {brief_validation_error(error)}"}
    try:
        return {"result": record_with_guard(args, store_factory()).model_dump()}
    except Exception as error:
        log_event(
            log, "record_failed", logging.ERROR, case_id=args.case_id, error=type(error).__name__
        )
        return {"error": f"record failed: {type(error).__name__}"}


_STORE: DynamoStore | None = None


def _store() -> DynamoStore:
    global _STORE
    if _STORE is None:
        _STORE = make_dynamo_store(Settings())
    return _STORE


def record_handler(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    name = tool_name_from(context)
    if name != "record_decision":
        return {"error": f"unknown tool {name!r}"}
    return run_record(_store, event)


# Lambda entry points configure logging once per container (library code never does).
if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    configure_json_logging()
