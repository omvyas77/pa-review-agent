"""The case lifecycle in ``pa_cases`` and ``pa_audit`` (SPEC sections 7, 9 and 10).

    RECEIVED -> RUNNING -> APPROVED | PENDED | ROUTED | ERROR        the agent (through the runner)
    ROUTED | PENDED | ERROR -> CLINICIAN_APPROVED | CLINICIAN_DENIED   a clinician
                            -> PENDED                                  a clinician asks for more
    PENDED -> RECEIVED, version + 1                                    the provider sends documents

Every move is a *conditional* write: it names the statuses it may start from (and the version),
so two writers can't both win. Two clinicians clicking at once, or a late runner result after a
clinician decided, get ``CaseConflict`` instead of silently overwriting each other.

Who writes what:

* the API creates the case (``RECEIVED``), records clinician reviews and resubmissions;
* the runner moves it to ``RUNNING`` and stores the agent's full result;
* the agent's ``record_decision`` (the ``record`` Lambda behind the Gateway) also writes the
  decision fields, through ``store.DynamoStore``. Items therefore carry a few attributes this
  module doesn't model (``decision``, ``last_audit_event_id``), which ``CaseRecord`` ignores.

``DENY`` can only come from ``ClinicianReview``: no agent status maps to ``CLINICIAN_DENIED``,
and the runner refuses any result that isn't one of the four agent statuses.

Two implementations share the ``CaseRepository`` protocol and one test suite: DynamoDB in AWS
(tested with moto) and an in-memory one for ``make api`` and the API tests.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pa_agent.audit import AuditEvent, EventType, payload_sha256
from pa_agent.fhir.pas import CaseStatus
from pa_agent.store import DynamoStore, Table, dynamo_safe
from pa_agent.tools.backend import RecordDecisionArgs

# Statuses the agent can produce (SPEC 9). CLINICIAN_* are never among them.
AGENT_STATUSES = frozenset(
    {CaseStatus.APPROVED, CaseStatus.PENDED, CaseStatus.ROUTED, CaseStatus.ERROR}
)
# A clinician may review a case the agent did not approve (owner decision 2026-11-23).
REVIEWABLE = frozenset({CaseStatus.ROUTED, CaseStatus.PENDED, CaseStatus.ERROR})
# Only a pended case takes new documents.
RESUBMITTABLE = frozenset({CaseStatus.PENDED})

ReviewDecision = Literal["APPROVE", "DENY", "REQUEST_INFO"]
STATUS_BY_REVIEW: dict[str, CaseStatus] = {
    "APPROVE": CaseStatus.CLINICIAN_APPROVED,
    "DENY": CaseStatus.CLINICIAN_DENIED,
    "REQUEST_INFO": CaseStatus.PENDED,
}

# Result fields cleared when a new version starts, so a re-run never shows the old answer.
RESULT_FIELDS: dict[str, Any] = {
    "outcome": None,
    "reason_codes": [],
    "criteria": {},
    "all_criteria_met": None,
    "unverified_facts": None,
    "fact_sheet": None,
    "verification": None,
    "summary": "",
    "provider_letter": "",
    "errors": [],
    "review": None,
}


class CaseConflict(Exception):
    """The case is not in a state that allows this change (or it already exists)."""


class ClinicianReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: ReviewDecision
    reason: str
    reviewer_id: str
    at: str


class CaseSummary(BaseModel):
    """One row of the review queue."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    case_id: str
    version: int
    status: CaseStatus
    created_at: str
    updated_at: str
    patient_id: str = ""
    hcpcs: str = ""
    policy_id: str | None = None
    source_case_id: str | None = None
    outcome: str | None = None
    reason_codes: list[str] = []


class CaseRecord(CaseSummary):
    """The whole ``pa_cases`` item."""

    request_bundle: dict[str, Any] = {}
    criteria: dict[str, str] = {}
    all_criteria_met: bool | None = None
    unverified_facts: int | None = None
    fact_sheet: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    summary: str = ""
    provider_letter: str = ""
    model_id: str = ""
    # A dict from the runner; the record Lambda writes the joined versions as one string.
    prompt_versions: dict[str, str] | str = Field(default_factory=dict)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    tool_calls: int = 0
    guardrail_interventions: int = 0
    errors: list[dict[str, Any]] = []
    review: ClinicianReview | None = None


SUMMARY_FIELDS = tuple(CaseSummary.model_fields)


def utc_now() -> str:
    """Microseconds: audit events sort by ``<timestamp>#<random id>``, so a finer clock keeps
    two events written in the same millisecond (``RUN_STARTED``, ``RUN_FAILED``) in order."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def new_case_id() -> str:
    """SPEC 9: live submissions get a UUID."""
    return str(uuid.uuid4())


def plain(value: Any) -> Any:
    """DynamoDB data with ``Decimal`` numbers turned back into ints and floats."""

    def number(decimal: Decimal) -> int | float:
        return int(decimal) if decimal == decimal.to_integral_value() else float(decimal)

    return json.loads(
        json.dumps(value, default=lambda v: number(v) if isinstance(v, Decimal) else str(v))
    )


class CaseRepository(Protocol):
    def create(self, case: CaseRecord) -> None: ...

    def get(self, case_id: str) -> CaseRecord | None: ...

    def list_cases(self, statuses: Sequence[CaseStatus], limit: int) -> list[CaseSummary]: ...

    def transition(
        self,
        case_id: str,
        *,
        allowed_from: Iterable[CaseStatus],
        status: CaseStatus,
        fields: dict[str, Any] | None = None,
        version: int | None = None,
    ) -> CaseRecord: ...

    def append_audit(
        self, case_id: str, actor: str, event_type: EventType, details: dict[str, Any]
    ) -> AuditEvent: ...

    def audit(self, case_id: str) -> list[AuditEvent]: ...

    # The same call DynamoStore offers, so the record Lambda's guard runs unchanged locally.
    def record_decision(self, args: RecordDecisionArgs, audit_event_id: str) -> None: ...


class QueryTable(Table, Protocol):
    """The boto3 ``Table`` methods the DynamoDB repository needs on top of ``store.Table``."""

    def get_item(self, **kwargs: Any) -> Any: ...

    def query(self, **kwargs: Any) -> Any: ...


class DynamoCaseRepository:
    def __init__(
        self,
        cases: QueryTable,
        audit: QueryTable,
        clock: Callable[[], str] = utc_now,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        self._cases = cases
        self._audit = audit
        self._clock = clock
        # Audit appends and record_decision are exactly the record Lambda's code.
        self._store = DynamoStore(cases, audit, clock=clock, new_id=new_id)

    def create(self, case: CaseRecord) -> None:
        from botocore.exceptions import ClientError

        try:
            self._cases.put_item(
                Item=dynamo_safe(case.model_dump(mode="json")),
                ConditionExpression="attribute_not_exists(case_id)",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise CaseConflict(f"case {case.case_id} already exists") from error
            raise

    def get(self, case_id: str) -> CaseRecord | None:
        item = self._cases.get_item(Key={"case_id": case_id}, ConsistentRead=True).get("Item")
        return None if item is None else CaseRecord.model_validate(plain(item))

    def list_cases(self, statuses: Sequence[CaseStatus], limit: int) -> list[CaseSummary]:
        """Newest first, from the ``status-created_at`` index (one query per status)."""
        names = {f"#f{i}": field for i, field in enumerate(SUMMARY_FIELDS)}
        rows: list[CaseSummary] = []
        for status in statuses:
            response = self._cases.query(
                IndexName="status-created_at",
                KeyConditionExpression="#status = :status",
                ExpressionAttributeNames={**names, "#status": "status"},
                ExpressionAttributeValues={":status": status.value},
                ProjectionExpression=", ".join(names),
                ScanIndexForward=False,
                Limit=limit,
            )
            rows += [CaseSummary.model_validate(plain(item)) for item in response["Items"]]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows[:limit]

    def transition(
        self,
        case_id: str,
        *,
        allowed_from: Iterable[CaseStatus],
        status: CaseStatus,
        fields: dict[str, Any] | None = None,
        version: int | None = None,
    ) -> CaseRecord:
        from botocore.exceptions import ClientError

        updates = {**(fields or {}), "status": status.value, "updated_at": self._clock()}
        names = {f"#u{i}": name for i, name in enumerate(updates)}
        values = {f":u{i}": dynamo_safe(value) for i, value in enumerate(updates.values())}
        allowed = sorted(s.value for s in allowed_from)
        names["#cur_status"] = "status"
        values.update({f":from{i}": value for i, value in enumerate(allowed)})
        condition = f"#cur_status IN ({', '.join(f':from{i}' for i in range(len(allowed)))})"
        if version is not None:
            names["#cur_version"] = "version"
            values[":cur_version"] = version
            condition += " AND #cur_version = :cur_version"
        try:
            response = self._cases.update_item(
                Key={"case_id": case_id},
                UpdateExpression="SET " + ", ".join(f"#u{i} = :u{i}" for i in range(len(updates))),
                ConditionExpression=f"attribute_exists(case_id) AND {condition}",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise CaseConflict(
                    f"case {case_id} is not in {allowed} (version {version})"
                ) from error
            raise
        return CaseRecord.model_validate(plain(response["Attributes"]))

    def append_audit(
        self, case_id: str, actor: str, event_type: EventType, details: dict[str, Any]
    ) -> AuditEvent:
        return self._store.append_audit(case_id, actor, event_type, details)

    def audit(self, case_id: str) -> list[AuditEvent]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "case_id = :case_id",
            "ExpressionAttributeValues": {":case_id": case_id},
            "ConsistentRead": True,
        }
        while True:
            response = self._audit.query(**kwargs)
            items += response["Items"]
            if "LastEvaluatedKey" not in response:
                break
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
        return [
            AuditEvent(
                case_id=item["case_id"],
                event_id=item["event_id"],
                ts=item["ts"],
                actor=item["actor"],
                event_type=item["event_type"],
                details=plain(item.get("details", {})),
                payload_sha256=item["payload_sha256"],
            )
            for item in plain(items)
        ]

    def record_decision(self, args: RecordDecisionArgs, audit_event_id: str) -> None:
        self._store.record_decision(args, audit_event_id)


class MemoryCaseRepository:
    """The same behavior in a dict, for ``make api`` and tests. Thread-safe (one lock)."""

    def __init__(
        self,
        clock: Callable[[], str] = utc_now,
        new_id: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        self._clock = clock
        self._new_id = new_id
        self._cases: dict[str, dict[str, Any]] = {}
        self._events: list[AuditEvent] = []
        self._lock = threading.Lock()

    def create(self, case: CaseRecord) -> None:
        with self._lock:
            if case.case_id in self._cases:
                raise CaseConflict(f"case {case.case_id} already exists")
            self._cases[case.case_id] = case.model_dump(mode="json")

    def get(self, case_id: str) -> CaseRecord | None:
        with self._lock:
            item = self._cases.get(case_id)
            return None if item is None else CaseRecord.model_validate(json.loads(json.dumps(item)))

    def list_cases(self, statuses: Sequence[CaseStatus], limit: int) -> list[CaseSummary]:
        wanted = {s.value for s in statuses}
        with self._lock:
            rows = [
                CaseSummary.model_validate(i) for i in self._cases.values() if i["status"] in wanted
            ]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows[:limit]

    def transition(
        self,
        case_id: str,
        *,
        allowed_from: Iterable[CaseStatus],
        status: CaseStatus,
        fields: dict[str, Any] | None = None,
        version: int | None = None,
    ) -> CaseRecord:
        allowed = {s.value for s in allowed_from}
        with self._lock:
            item = self._cases.get(case_id)
            if item is None or item["status"] not in allowed:
                raise CaseConflict(f"case {case_id} is not in {sorted(allowed)}")
            if version is not None and item["version"] != version:
                raise CaseConflict(f"case {case_id} is not at version {version}")
            item.update(json.loads(json.dumps(fields or {})))
            item.update({"status": status.value, "updated_at": self._clock()})
            return CaseRecord.model_validate(json.loads(json.dumps(item)))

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
        with self._lock:
            self._events.append(event)
        return event

    def audit(self, case_id: str) -> list[AuditEvent]:
        with self._lock:  # appended in order, so no sort (and no tie on equal timestamps)
            return [e for e in self._events if e.case_id == case_id]

    def record_decision(self, args: RecordDecisionArgs, audit_event_id: str) -> None:
        """What ``DynamoStore.record_decision`` writes, on the in-memory item."""
        from pa_agent.store import case_status

        with self._lock:
            item = self._cases.setdefault(
                args.case_id, {"case_id": args.case_id, "version": 1, "created_at": self._clock()}
            )
            item.update(
                {
                    "status": case_status(args.decision, args.reason_codes),
                    "policy_id": args.policy_id or "",
                    "outcome": args.decision,
                    "reason_codes": list(args.reason_codes),
                    "summary": args.summary,
                    "updated_at": self._clock(),
                }
            )
