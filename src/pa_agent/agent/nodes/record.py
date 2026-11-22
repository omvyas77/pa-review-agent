"""``record``: write the engine's decision through ``record_decision`` (the LLM never calls it).

The backend's guard re-checks the call (never DENY; APPROVE only on fully met, fully verified
criteria). If the guard refuses, something upstream is wrong: the refusal is audited
(``POLICY_BLOCKED``), and the case is recorded instead as ``ROUTE_TO_CLINICIAN`` with
``PROCESSING_ERROR``, which always passes the guard.
"""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.state import AgentError, AgentState
from pa_agent.policies.engine import processing_error
from pa_agent.policies.schema import Decision
from pa_agent.tools.backend import RecordDecisionArgs


def _args(state: AgentState, decision: Decision, summary: str) -> RecordDecisionArgs:
    policy = state.get("policy")
    versions = state.get("prompt_versions", {})
    return RecordDecisionArgs(
        case_id=state.get("case_id", "unknown"),
        policy_id=policy.policy_id if policy is not None else None,
        decision=decision.outcome.value,
        all_criteria_met=decision.all_criteria_met,
        unverified_facts=decision.unverified_facts,
        reason_codes=decision.reason_codes,
        summary=summary,
        prompt_version=",".join(versions[name] for name in sorted(versions)),
    )


def record(state: AgentState, deps: AgentDeps) -> AgentState:
    decision = state["decision"]
    summary = state.get("summary", "")
    result = deps.backend.record_decision(_args(state, decision, summary))
    if result.ok:
        return {"audit_event_id": result.audit_event_id}
    fallback = processing_error()
    error = AgentError(step="record", kind="PolicyBlocked", message=result.error or "refused")
    retry = deps.backend.record_decision(_args(state, fallback, summary))
    return {
        "failed": True,
        "decision": fallback,
        "errors": [error],
        "audit_event_id": retry.audit_event_id,
    }
