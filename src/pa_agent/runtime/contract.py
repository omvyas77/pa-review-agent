"""What goes into and comes out of the deployed agent (SPEC section 13).

The Phase 6 runner sends ``InvocationRequest`` through ``InvokeAgentRuntime`` and stores the
``InvocationResult``. Both are plain Pydantic models, so the contract is checked on both sides
and can be tested without AWS.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from pa_agent.agent.state import AgentState
from pa_agent.policies.schema import PROCESSING_ERROR, Outcome
from pa_agent.store import case_status


class InvocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, max_length=128)
    request_bundle: dict[str, Any]


class ErrorInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    kind: str
    message: str


class InvocationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    status: str
    outcome: str
    reason_codes: list[str]
    criteria: dict[str, str]
    all_criteria_met: bool
    unverified_facts: int
    fact_sheet: dict[str, Any] | None
    verification: dict[str, Any] | None
    summary: str
    provider_letter: str
    audit_event_id: str | None
    model_id: str
    prompt_versions: dict[str, str]
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    tool_calls: int
    guardrail_interventions: int
    errors: list[ErrorInfo]


def result_from_state(state: AgentState, model_id: str, latency_ms: int) -> InvocationResult:
    """Flatten the agent's final state into the response body."""
    decision = state["decision"]
    usage = state.get("usage", [])
    sheet = state.get("fact_sheet")
    verification = state.get("verification")
    return InvocationResult(
        case_id=state.get("case_id", ""),
        status=case_status(decision.outcome.value, decision.reason_codes),
        outcome=decision.outcome.value,
        reason_codes=list(decision.reason_codes),
        criteria={name: value.value for name, value in decision.criteria.items()},
        all_criteria_met=decision.all_criteria_met,
        unverified_facts=decision.unverified_facts,
        fact_sheet=None if sheet is None else sheet.model_dump(mode="json"),
        verification=None
        if verification is None
        else {name: v.model_dump(mode="json") for name, v in verification.items()},
        summary=state.get("summary", ""),
        provider_letter=state.get("provider_letter", ""),
        audit_event_id=state.get("audit_event_id"),
        model_id=model_id,
        prompt_versions=dict(state.get("prompt_versions", {})),
        tokens_in=sum(u.tokens_in + u.cache_read_tokens + u.cache_write_tokens for u in usage),
        tokens_out=sum(u.tokens_out for u in usage),
        cost_usd=round(sum(u.cost_usd for u in usage), 6),
        latency_ms=latency_ms,
        tool_calls=len(state.get("tool_calls", [])),
        guardrail_interventions=len(state.get("guardrail_events", [])),
        errors=[ErrorInfo(**e.model_dump()) for e in state.get("errors", [])],
    )


def failure_result(
    case_id: str, model_id: str, error: Exception, latency_ms: int
) -> InvocationResult:
    """The response when the run itself could not complete: a clinician reviews the case."""
    return InvocationResult(
        case_id=case_id,
        status="ERROR",
        outcome=Outcome.ROUTE_TO_CLINICIAN.value,
        reason_codes=[PROCESSING_ERROR],
        criteria={},
        all_criteria_met=False,
        unverified_facts=0,
        fact_sheet=None,
        verification=None,
        summary="",
        provider_letter="",
        audit_event_id=None,
        model_id=model_id,
        prompt_versions={},
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        latency_ms=latency_ms,
        tool_calls=0,
        guardrail_interventions=0,
        errors=[ErrorInfo(step="runtime", kind=type(error).__name__, message=str(error)[:300])],
    )
