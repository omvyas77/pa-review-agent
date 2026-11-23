"""Case and audit storage in DynamoDB (SPEC sections 9, 10 and 13).

Two tables, two write patterns:

* ``pa_audit`` is append-only. Every event is a ``PutItem`` with the condition
  ``attribute_not_exists(ts_event)``, so even a repeated id can never overwrite an earlier event,
  and the IAM role that writes it holds ``dynamodb:PutItem`` on this table and nothing else
  (no update, no delete). ``payload_sha256`` lets an auditor prove ``details`` weren't edited.
* ``pa_cases`` holds the current state of each case and is updated in place with
  ``UpdateItem``: the status and decision change, ``created_at`` and ``version`` are set only if
  the item is new (Phase 6's API creates it on submit; in Phase 5 the decision may come first).

The tables are injected (boto3 ``Table`` resources in production, moto in tests), matching the
CLAUDE.md rule that business code never builds its own AWS clients.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from pa_agent.audit import AuditEvent, EventType, payload_sha256
from pa_agent.config import Settings
from pa_agent.policies.schema import PROCESSING_ERROR, Outcome
from pa_agent.tools.backend import RecordDecisionArgs

# Agent outcome -> case status (SPEC section 9). ERROR replaces ROUTED for failed runs.
STATUS_BY_OUTCOME = {
    Outcome.APPROVE.value: "APPROVED",
    Outcome.PEND_INFO.value: "PENDED",
    Outcome.ROUTE_TO_CLINICIAN.value: "ROUTED",
}


class Table(Protocol):
    """The two methods of a boto3 DynamoDB ``Table`` resource this module uses."""

    def put_item(self, **kwargs: Any) -> Any: ...

    def update_item(self, **kwargs: Any) -> Any: ...


class DecisionStore(Protocol):
    """Where ``record_decision`` writes: ``DynamoStore`` on AWS, the in-memory store locally."""

    def append_audit(
        self, case_id: str, actor: str, event_type: EventType, details: dict[str, Any]
    ) -> AuditEvent: ...

    def record_decision(self, args: RecordDecisionArgs, audit_event_id: str) -> None: ...


def case_status(outcome: str, reason_codes: list[str]) -> str:
    """The ``pa_cases`` status for an agent outcome; a failed run is ``ERROR`` (SPEC 12)."""
    if PROCESSING_ERROR in reason_codes:
        return "ERROR"
    return STATUS_BY_OUTCOME[outcome]


def dynamo_safe(value: Any) -> Any:
    """JSON-compatible data with floats as ``Decimal``: DynamoDB rejects Python floats."""
    return json.loads(json.dumps(value, default=str), parse_float=Decimal)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _new_id() -> str:
    return uuid.uuid4().hex


class DynamoStore:
    def __init__(
        self,
        cases: Table,
        audit: Table,
        clock: Callable[[], str] = _utc_now,
        new_id: Callable[[], str] = _new_id,
    ) -> None:
        self._cases = cases
        self._audit = audit
        self._clock = clock
        self._new_id = new_id

    def append_audit(
        self, case_id: str, actor: str, event_type: EventType, details: dict[str, Any]
    ) -> AuditEvent:
        event = AuditEvent(
            case_id=case_id,
            event_id=self._new_id(),
            ts=self._clock(),
            actor=actor,
            event_type=event_type,
            details=details,
            payload_sha256=payload_sha256(details),
        )
        self._audit.put_item(
            Item={
                "case_id": event.case_id,
                "ts_event": event.ts_event,
                "event_id": event.event_id,
                "ts": event.ts,
                "actor": event.actor,
                "event_type": event.event_type,
                "details": dynamo_safe(event.details),
                "payload_sha256": event.payload_sha256,
            },
            ConditionExpression="attribute_not_exists(ts_event)",
        )
        return event

    def record_decision(self, args: RecordDecisionArgs, audit_event_id: str) -> None:
        """Set the case's decision fields; create the item if this is its first write."""
        now = self._clock()
        # Placeholders for every name: STATUS is a DynamoDB reserved word, and using them all
        # the same way keeps the expression easy to read.
        names = {
            "#status": "status",
            "#policy_id": "policy_id",
            "#decision": "decision",
            "#outcome": "outcome",
            "#reason_codes": "reason_codes",
            "#summary": "summary",
            "#prompt_versions": "prompt_versions",
            "#audit_event_id": "last_audit_event_id",
            "#updated_at": "updated_at",
            "#created_at": "created_at",
            "#version": "version",
        }
        values = {
            ":status": case_status(args.decision, args.reason_codes),
            ":policy_id": args.policy_id or "",
            ":decision": dynamo_safe(
                {
                    "outcome": args.decision,
                    "all_criteria_met": args.all_criteria_met,
                    "unverified_facts": args.unverified_facts,
                }
            ),
            ":outcome": args.decision,
            ":reason_codes": list(args.reason_codes),
            ":summary": args.summary,
            ":prompt_versions": args.prompt_version,
            ":audit_event_id": audit_event_id,
            ":now": now,
            ":one": 1,
        }
        self._cases.update_item(
            Key={"case_id": args.case_id},
            UpdateExpression=(
                "SET #status = :status, #policy_id = :policy_id, #decision = :decision, "
                "#outcome = :outcome, "
                "#reason_codes = :reason_codes, #summary = :summary, "
                "#prompt_versions = :prompt_versions, #audit_event_id = :audit_event_id, "
                "#updated_at = :now, #created_at = if_not_exists(#created_at, :now), "
                "#version = if_not_exists(#version, :one)"
            ),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )


def make_dynamo_store(settings: Settings) -> DynamoStore:
    """The store over the real tables (``PA_TABLE_CASES``, ``PA_TABLE_AUDIT``)."""
    from pa_agent.aws import boto_session

    dynamodb = boto_session(settings).resource("dynamodb")
    return DynamoStore(
        dynamodb.Table(settings.pa_table_cases), dynamodb.Table(settings.pa_table_audit)
    )
