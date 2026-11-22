"""Audit events (SPEC sections 9 and 10).

Every decision the agent records, and every refused attempt, becomes an append-only event.
Locally the events live in memory; in Phase 5 they go to the DynamoDB ``pa_audit`` table, where
writer roles may only ``PutItem``. ``payload_sha256`` lets an auditor prove a stored payload was
not edited after the fact.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

EventType = Literal[
    "SUBMITTED",
    "RUN_STARTED",
    "TOOL_CALL",
    "GUARDRAIL_INTERVENTION",
    "FACTS_EXTRACTED",
    "DECISION_COMPUTED",
    "DECISION_RECORDED",
    "POLICY_BLOCKED",
    "RUN_FAILED",
    "CLINICIAN_DECISION",
    "SUPPORTING_INFO_ADDED",
]


class AuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    event_id: str
    ts: str
    actor: str  # "agent", "system" or "clinician:<id>"
    event_type: EventType
    details: dict[str, Any]
    payload_sha256: str

    @property
    def ts_event(self) -> str:
        """The DynamoDB sort key: ``<ISO timestamp>#<event_id>``."""
        return f"{self.ts}#{self.event_id}"


def payload_sha256(details: dict[str, Any]) -> str:
    canonical = json.dumps(details, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
