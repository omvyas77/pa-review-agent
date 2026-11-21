"""``explain``: a reviewer summary and a provider letter around the engine's decision.

The model writes prose only. Code writes everything that matters:

* the first line of the summary ("Automated outcome: ...") and the letter's status line come
  from the engine's decision, never from the model;
* the "please send" list in a PEND letter is the CMS statement text for each reason code.

The model's input is built from the decision, the criteria and the *verified* quotes only. It
never sees raw document text here, so an instruction hidden in a fax cover sheet has no path
into the letter. If anything fails, a fixed template is used and the case is routed with
``PROCESSING_ERROR`` (any failure routes to a clinician, SPEC section 12).
"""

from __future__ import annotations

import json
from typing import Any

from pa_agent.agent.deps import LETTER_MAX_TOKENS, SUMMARY_MAX_TOKENS, AgentDeps
from pa_agent.agent.prompts import chat_prompt
from pa_agent.agent.state import AgentError, AgentState, GuardrailEvent
from pa_agent.llm.bedrock import Usage
from pa_agent.policies.engine import processing_error
from pa_agent.policies.loader import reason_code_statements
from pa_agent.policies.schema import Decision, Outcome

SUMMARY_PROMPT = "reviewer_summary"
LETTER_PROMPT = "provider_letter"

# SPEC section 7: the provider-facing disposition text per outcome.
DISPOSITION = {
    Outcome.APPROVE: "Approved",
    Outcome.PEND_INFO: "Additional information requested",
    Outcome.ROUTE_TO_CLINICIAN: "Pended for clinical review",
}
ERROR_DISPOSITION = "Processing error; pended for clinical review"


def outcome_line(decision: Decision) -> str:
    codes = ", ".join(decision.reason_codes) or "no reason codes"
    return f"Automated outcome: {decision.outcome.value} ({codes})."


def case_json(state: AgentState) -> str:
    """The explain prompts' input: decision, criteria, verified quotes, reason-code text."""
    policy, decision = state["policy"], state["decision"]
    assert policy is not None
    request = state["request"]
    sheet = state["fact_sheet"]
    verification = state.get("verification", {})
    statements = reason_code_statements(policy.policy_id)
    facts: list[dict[str, Any]] = []
    attention: list[str] = []
    for name, fact in sheet.facts.items():
        entry: dict[str, Any] = {"fact": name, "status": fact.status}
        if fact.status == "found":
            entry["value"] = fact.value
            check = verification.get(name)
            if check is not None and check.verified:
                entry["quotes"] = [e.model_dump() for e in fact.evidence]
            else:
                attention.append(f"{name}: the cited evidence could not be verified")
        if fact.status == "conflict":
            attention.append(f"{name}: documents disagree ({[c.value for c in fact.candidates]})")
        facts.append(entry)
    if state.get("tool_cap_hit"):
        attention.append("the evidence search stopped at its tool-call limit")
    payload = {
        "request": {
            "case_id": state["case_id"],
            "hcpcs": request.hcpcs,
            "policy": f"{policy.policy_id} {policy.title}",
            "diagnoses": request.icd10_codes,
        },
        "criteria": [
            {
                "id": criterion.id,
                "text": criterion.text,
                "result": decision.criteria[criterion.id].value
                if criterion.id in decision.criteria
                else "NOT_EVALUATED",
            }
            for criterion in policy.criteria
        ],
        "facts": facts,
        "reason_codes": [
            {"code": code, "statement": statements.get(code, code)}
            for code in decision.reason_codes
        ],
        "attention": attention,
    }
    return json.dumps(payload, indent=1, default=str)


def letter(state: AgentState, decision: Decision, paragraph: str, error: bool = False) -> str:
    request = state.get("request")
    hcpcs = request.hcpcs if request is not None else "unknown"
    status = ERROR_DISPOSITION if error else DISPOSITION[decision.outcome]
    text = f"Prior authorization request {state.get('case_id', '')} (HCPCS {hcpcs})\n"
    text += f"Status: {status}\n\n{paragraph.strip()}"
    policy = state.get("policy")
    if decision.outcome is Outcome.PEND_INFO and policy is not None:
        statements = reason_code_statements(policy.policy_id)
        needed = "\n".join(
            f"- {code}: {statements.get(code, code)}" for code in decision.reason_codes
        )
        text += f"\n\nPlease send documentation addressing:\n{needed}"
    return text


def template(state: AgentState, decision: Decision, error: bool) -> tuple[str, str]:
    """Fixed texts for runs that can't or mustn't use the model."""
    if error:
        reason = "; ".join(f"{e.step}: {e.kind}" for e in state.get("errors", [])) or "error"
        body = f"- The automated review did not complete ({reason}).\n- A clinician must review."
        paragraph = "The automated review could not be completed; a clinician will review it."
    else:  # no policy covers the requested code
        body = "- No coverage policy in this system covers the requested code."
        paragraph = "No automated coverage policy applies to the requested item."
    return f"{outcome_line(decision)}\n{body}", letter(state, decision, paragraph, error)


def explain(state: AgentState, deps: AgentDeps) -> AgentState:
    decision = state["decision"]
    if state.get("failed") or state.get("policy") is None:
        summary, provider_letter = template(state, decision, error=bool(state.get("failed")))
        return {"summary": summary, "provider_letter": provider_letter}

    usage: list[Usage] = []
    events: list[GuardrailEvent] = []
    versions: dict[str, str] = {}
    try:
        deps.check_deadline(state["started_at"])
        grounding = case_json(state)
        texts: dict[str, str] = {}
        for name, max_tokens in (
            (SUMMARY_PROMPT, SUMMARY_MAX_TOKENS),
            (LETTER_PROMPT, LETTER_MAX_TOKENS),
        ):
            prompt = chat_prompt(name)
            versions[name] = prompt.version
            result = deps.chat.complete(
                system=prompt.system.substitute(),
                prompt=prompt.user.substitute(case_json=grounding),
                max_tokens=max_tokens,
                step=f"explain_{name}",
            )
            usage.append(result.usage)
            if result.truncated:
                raise RuntimeError(f"{name} was cut off at max_tokens")
            check = deps.guardrails.check_output(name, result.text, grounding)
            if check.intervened:
                events.append(GuardrailEvent(step="explain", target=name, reasons=check.reasons))
            texts[name] = check.text
    except Exception as error:
        failed_decision = processing_error()
        failure = AgentError(step="explain", kind=type(error).__name__, message=str(error)[:500])
        failed_state: AgentState = {**state, "errors": [*state.get("errors", []), failure]}
        summary, provider_letter = template(failed_state, failed_decision, error=True)
        return {
            "failed": True,
            "decision": failed_decision,
            "errors": [failure],
            "summary": summary,
            "provider_letter": provider_letter,
            "usage": usage,
            "prompt_versions": versions,
        }
    return {
        "summary": f"{outcome_line(decision)}\n{texts[SUMMARY_PROMPT].strip()}",
        "provider_letter": letter(state, decision, texts[LETTER_PROMPT]),
        "usage": usage,
        "guardrail_events": events,
        "prompt_versions": versions,
    }
