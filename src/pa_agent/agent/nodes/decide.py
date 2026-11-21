"""``decide``: the engine computes the outcome. No model output is used as the outcome.

Three ways in: a normal run (policy, verified fact sheet), no policy for the HCPCS code (the
engine routes ``NO_POLICY``), or a failed run (``PROCESSING_ERROR``, never APPROVE).
"""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.state import AgentState
from pa_agent.policies.engine import decide as engine_decide
from pa_agent.policies.engine import processing_error
from pa_agent.policies.schema import FactSheet


def decide(state: AgentState, deps: AgentDeps) -> AgentState:
    if state.get("failed"):
        return {"decision": processing_error()}
    policy = state.get("policy")
    if policy is None:
        empty = FactSheet(policy_id="none", facts={})
        return {"decision": engine_decide(None, empty, {})}
    return {"decision": engine_decide(policy, state["fact_sheet"], state["verification"])}
