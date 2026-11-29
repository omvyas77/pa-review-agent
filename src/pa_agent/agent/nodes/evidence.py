"""``evidence_loop``: the model reads the chart with tools until it is done or out of budget.

Each turn: send the conversation, run the tools the model asked for, append the results, and
repeat. The loop stops when the model replies without a tool call, or when it has used
``PA_MAX_TOOL_CALLS`` (12) tool calls. Calls beyond the budget are answered with an error and
the loop ends; extraction then works with whatever was read. The cap bounds cost and latency,
and stops a model that a document talked into an endless search.

The model's final text is discarded: nothing it says here is used, only the documents it read.
"""

from __future__ import annotations

import logging
from typing import Any

from pa_agent.agent.deps import EVIDENCE_MAX_TOKENS, AgentDeps
from pa_agent.agent.prompts import chat_prompt
from pa_agent.agent.state import AgentState, GuardrailEvent, ToolCallRecord
from pa_agent.llm.bedrock import Message, Usage, tool_result_block, user_text
from pa_agent.logs import log_event
from pa_agent.policies.schema import Policy
from pa_agent.tools.attached import case_backend
from pa_agent.tools.toolbox import TOOL_SPECS, CaseToolbox

log = logging.getLogger(__name__)

PROMPT = "evidence_system"
STEP = "evidence_loop"


def fact_list(policy: Policy) -> str:
    """One line per LLM fact, for the evidence prompt."""
    lines = []
    for name, spec in policy.facts.items():
        if spec.source != "llm":
            continue
        values = f" ({', '.join(spec.values)})" if spec.values else ""
        lines.append(f"- {name}: {spec.type}{values}")
    return "\n".join(lines)


def evidence_loop(state: AgentState, deps: AgentDeps) -> AgentState:
    policy, request = state["policy"], state["request"]
    assert policy is not None
    prompt = chat_prompt(PROMPT)
    cap = deps.settings.pa_max_tool_calls
    system = prompt.system.substitute(
        patient_id=request.patient_id,
        max_tool_calls=cap,
        policy_title=f"{policy.policy_id} {policy.title}",
        fact_list=fact_list(policy),
    )
    attached = [ref.split("/", 1)[1] for ref in request.supporting_info if ref.startswith("Doc")]
    first = prompt.user.substitute(
        case_id=state["case_id"],
        patient_id=request.patient_id,
        hcpcs=request.hcpcs,
        diagnoses=", ".join(request.icd10_codes),
        request_date=request.created[:10],
        attached=", ".join(attached) or "none",
    )
    # The chart plus any document sent only with the request (a resubmission after a PEND).
    backend = case_backend(deps.backend, state["request_bundle"], request.patient_id)
    toolbox = CaseToolbox(backend, request.patient_id, deps.guardrails)

    messages: list[Message] = [user_text(first)]
    usage: list[Usage] = []
    records: list[ToolCallRecord] = []
    events: list[GuardrailEvent] = []
    documents: dict[str, str] = {}
    used = 0
    cap_hit = False
    # One more turn than tool calls: the model needs a final turn to say it is done.
    for _ in range(cap + 1):
        deps.check_deadline(state["started_at"])
        turn = deps.chat.converse(
            system=system,
            messages=messages,
            max_tokens=EVIDENCE_MAX_TOKENS,
            step=STEP,
            tools=TOOL_SPECS,
            cache=True,
        )
        usage.append(turn.usage)
        if not turn.tool_calls:
            break
        messages.append(turn.message)
        results: list[dict[str, Any]] = []
        for call in turn.tool_calls:
            if used >= cap:
                cap_hit = True
                results.append(
                    tool_result_block(
                        call.tool_use_id, {"error": "tool call budget exhausted"}, error=True
                    )
                )
                continue
            used += 1
            outcome = toolbox.run(call.name, call.input)
            records.append(
                ToolCallRecord(
                    name=outcome.name,
                    args=outcome.args,
                    ok=outcome.ok,
                    latency_ms=outcome.latency_ms,
                )
            )
            # Never log document text: ids and lengths only (SPEC section 11).
            log_event(
                log,
                "tool_call",
                case_id=state["case_id"],
                step=STEP,
                tool=outcome.name,
                ok=outcome.ok,
                latency_ms=outcome.latency_ms,
                document_id=outcome.document.document_id if outcome.document else None,
                length=len(outcome.document.text) if outcome.document else None,
            )
            if outcome.document is not None:
                documents[outcome.document.document_id] = outcome.document.text
            if outcome.guardrail is not None:
                events.append(
                    GuardrailEvent(
                        step=STEP,
                        target=outcome.args.get("document_id", ""),
                        reasons=outcome.guardrail.reasons,
                    )
                )
            results.append(tool_result_block(call.tool_use_id, outcome.payload, not outcome.ok))
        messages.append({"role": "user", "content": results})
        if used >= cap:
            # Budget spent: stop here rather than pay for a turn the model can't act on.
            cap_hit = True
            break
    return {
        "tool_calls": records,
        "documents_seen": documents,
        "tool_cap_hit": cap_hit,
        "usage": usage,
        "guardrail_events": events,
        "prompt_versions": {PROMPT: prompt.version},
    }
