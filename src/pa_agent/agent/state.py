"""The agent's state (SPEC section 5) as a LangGraph state schema.

LangGraph passes one state object through the graph. Each node returns only the keys it
changes, and LangGraph merges them in. Most keys are simply replaced. The ``Annotated`` keys
have a *reducer*: their updates are appended (lists) or merged (dicts), so several nodes can each
add tool calls, usage rows or errors without overwriting each other.

Values inside are Pydantic models: the state is typed end to end, and nothing untyped crosses a
node boundary.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from pydantic import BaseModel, ConfigDict

from pa_agent.fhir.pas import PasRequest
from pa_agent.llm.bedrock import Usage
from pa_agent.policies.schema import Decision, FactSheet, Policy, Verification
from pa_agent.retrieval import Passage


class ToolCallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    args: dict[str, Any]
    ok: bool
    latency_ms: int


class GuardrailEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    target: str  # a document id, "summary" or "provider_letter"
    reasons: list[str]


class AgentError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    kind: str  # exception class name, e.g. StructuredOutputError, AgentTimeout
    message: str


class StepTrace(BaseModel):
    """One line of the per-case trace: what a node did, how long it took, what it cost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    latency_ms: int
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    detail: str = ""


def _merge(left: dict[str, str], right: dict[str, str]) -> dict[str, str]:
    return {**left, **right}


class AgentState(TypedDict, total=False):
    # Input
    case_id: str
    request_bundle: dict[str, Any]
    started_at: float  # monotonic clock reading at intake, for the whole-run timeout

    # intake
    request: PasRequest
    policy: Policy | None

    # policy_context
    passages: list[Passage]

    # evidence_loop
    tool_calls: Annotated[list[ToolCallRecord], operator.add]
    documents_seen: dict[str, str]  # document id -> full stored text
    tool_cap_hit: bool

    # extract_facts, verify, decide
    fact_sheet: FactSheet
    verification: dict[str, Verification]
    decision: Decision

    # explain, record
    summary: str
    provider_letter: str
    audit_event_id: str | None

    # Any node
    failed: bool  # set by the error wrapper; routes the graph straight to decide
    guardrail_events: Annotated[list[GuardrailEvent], operator.add]
    usage: Annotated[list[Usage], operator.add]
    prompt_versions: Annotated[dict[str, str], _merge]
    errors: Annotated[list[AgentError], operator.add]
    trace: Annotated[list[StepTrace], operator.add]
