"""``intake``: parse the PAS request and pick the coverage policy for its HCPCS code."""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.state import AgentState
from pa_agent.fhir.pas import parse_pas_request


def intake(state: AgentState, deps: AgentDeps) -> AgentState:
    request = parse_pas_request(state["request_bundle"])
    # None when no policy covers the code; the graph then goes straight to decide (NO_POLICY).
    policy = deps.policies.for_hcpcs(request.hcpcs)
    return {
        "case_id": state.get("case_id") or request.case_id or request.claim_id,
        "request": request,
        "policy": policy,
    }
