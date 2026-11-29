"""The agent as a LangGraph ``StateGraph``.

    intake -> policy_context -> evidence_loop -> extract_facts -> verify
           -> decide -> explain -> record

Edges:

* After ``intake``: no policy for the HCPCS code jumps straight to ``decide`` (``NO_POLICY``).
* After every node before ``decide``: if the node failed, jump to ``decide``, which routes the
  case to a clinician with ``PROCESSING_ERROR``. A failure can skip work but never skip the
  decision, the explanation or the audit record, and it can never produce APPROVE.

Every node runs inside ``_traced``: it catches any exception (turning it into an ``AgentError``
plus ``failed``), measures latency, and adds a trace line with the node's tokens and cost.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Protocol

from langgraph.graph import END, START, StateGraph

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.nodes.decide import decide
from pa_agent.agent.nodes.evidence import evidence_loop
from pa_agent.agent.nodes.explain import explain
from pa_agent.agent.nodes.extract import extract_facts
from pa_agent.agent.nodes.intake import intake
from pa_agent.agent.nodes.policy_context import policy_context
from pa_agent.agent.nodes.record import record
from pa_agent.agent.nodes.verify import verify
from pa_agent.agent.state import AgentError, AgentState, StepTrace
from pa_agent.logs import log_event

log = logging.getLogger(__name__)

Node = Callable[[AgentState, AgentDeps], AgentState]


class StateNode(Protocol):
    """What LangGraph calls: the state in, a partial state update out."""

    def __call__(self, state: AgentState) -> AgentState: ...


PIPELINE: list[tuple[str, Node]] = [
    ("intake", intake),
    ("policy_context", policy_context),
    ("evidence_loop", evidence_loop),
    ("extract_facts", extract_facts),
    ("verify", verify),
    ("decide", decide),
    ("explain", explain),
    ("record", record),
]


def _detail(step: str, update: AgentState) -> str:
    """A short human-readable note for the trace."""
    if update.get("errors") and step != "explain":
        error = update["errors"][-1]
        return f"FAILED {error.kind}: {error.message[:80]}"
    if step == "intake":
        policy = update.get("policy")
        request = update.get("request")
        hcpcs = request.hcpcs if request is not None else "?"
        return f"HCPCS {hcpcs} -> {policy.policy_id if policy else 'no policy'}"
    if step == "policy_context":
        return f"{len(update.get('passages', []))} passages"
    if step == "evidence_loop":
        docs = len(update.get("documents_seen", {}))
        cap = ", cap hit" if update.get("tool_cap_hit") else ""
        return f"{len(update.get('tool_calls', []))} tool calls, {docs} documents read{cap}"
    if step == "extract_facts" and "fact_sheet" in update:
        facts = update["fact_sheet"].facts
        found = sum(fact.status == "found" for fact in facts.values())
        return f"{found}/{len(facts)} facts found"
    if step == "verify":
        checks = update.get("verification", {})
        ok = sum(check.verified for check in checks.values())
        return f"{ok}/{len(checks)} facts verified"
    if step == "decide" and "decision" in update:
        decision = update["decision"]
        return f"{decision.outcome.value} {decision.reason_codes}"
    if step == "record":
        return f"audit event {update.get('audit_event_id')}"
    if step == "explain" and update.get("errors"):
        return f"FAILED {update['errors'][-1].kind}; template used"
    return ""


def _traced(step: str, node: Node, deps: AgentDeps) -> StateNode:
    def run(state: AgentState) -> AgentState:
        started = deps.clock()
        try:
            update = node(state, deps)
        except Exception as error:  # any failure routes to a clinician (SPEC section 12)
            update = {
                "failed": True,
                "errors": [
                    AgentError(step=step, kind=type(error).__name__, message=str(error)[:500])
                ],
            }
        usage = update.get("usage", [])
        trace = StepTrace(
            step=step,
            latency_ms=int((deps.clock() - started) * 1000),
            llm_calls=len(usage),
            tokens_in=sum(u.tokens_in + u.cache_read_tokens + u.cache_write_tokens for u in usage),
            tokens_out=sum(u.tokens_out for u in usage),
            cost_usd=round(sum(u.cost_usd for u in usage), 6),
            detail=_detail(step, update),
        )
        log_event(
            log,
            "step_completed",
            level=logging.WARNING if update.get("failed") else logging.INFO,
            case_id=state.get("case_id") or update.get("case_id"),
            step=step,
            model_id=deps.chat.model_id if usage else None,
            tokens_in=trace.tokens_in,
            tokens_out=trace.tokens_out,
            cost_usd=trace.cost_usd,
            latency_ms=trace.latency_ms,
            detail=trace.detail,
        )
        return {**update, "trace": [trace]}

    return run


def _after(next_step: str) -> Callable[[AgentState], str]:
    def route(state: AgentState) -> str:
        return "decide" if state.get("failed") else next_step

    return route


def _after_intake(state: AgentState) -> str:
    if state.get("failed") or state.get("policy") is None:
        return "decide"
    return "policy_context"


def build_graph(deps: AgentDeps) -> Any:
    """Compile the graph with its dependencies bound into every node."""
    graph = StateGraph(AgentState)
    for step, node in PIPELINE:
        graph.add_node(step, _traced(step, node, deps))
    graph.add_edge(START, "intake")
    graph.add_conditional_edges("intake", _after_intake, ["policy_context", "decide"])
    chain = ["policy_context", "evidence_loop", "extract_facts", "verify", "decide"]
    for current, following in zip(chain, chain[1:], strict=False):
        graph.add_conditional_edges(current, _after(following), [following, "decide"])
    graph.add_edge("decide", "explain")
    graph.add_edge("explain", "record")
    graph.add_edge("record", END)
    return graph.compile()


def run_agent(deps: AgentDeps, request_bundle: dict[str, Any], case_id: str = "") -> AgentState:
    """Run one prior-authorization request end to end and return the final state."""
    initial: AgentState = {
        "case_id": case_id,
        "request_bundle": request_bundle,
        "started_at": deps.clock(),
    }
    final: AgentState = build_graph(deps).invoke(initial)
    return final
