"""EVAL_SPEC ablations A1 and A2: the agent's recorded run with exactly one step changed.

Both start from the agent's own replayed run (same evidence, same fact sheet, $0), so any
change in outcome is caused by the one step that differs:

* **A1, the LLM decides** (``llm_decides``): the model reads its own fact sheet and the NCD and
  picks the outcome; the engine's decision is kept only for comparison. This shows what "code
  decides" (the project's central rule) buys when the facts are held fixed. One live call per case.
* **A2, no citation verification** (``no_verification``): every found fact is treated as
  verified, so ``pa_agent.citations`` never runs; the engine still decides. Offline, $0.

Neither is used by the product. Like the single-prompt baseline, the A1 model may only answer
APPROVE, PEND_INFO or ROUTE_TO_CLINICIAN, so it is scored on the agent's task.
"""

from __future__ import annotations

import json
from functools import partial

from pa_agent.agent.prompts import chat_prompt
from pa_agent.evals.baselines.single_prompt import (
    MAX_TOKENS,
    SinglePromptOutcome,
    outcome_tool,
    parse_outcome,
)
from pa_agent.fhir.pas import PasRequest
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policies.engine import decide as engine_decide
from pa_agent.policies.loader import DEFAULT_POLICY_DIR, reason_code_statements, text_file_name
from pa_agent.policies.schema import Check, Decision, FactSheet, FactValue, Policy, Verification

LLM_DECIDE_PROMPT = "llm_decide"
# The A2 stand-in for every check: recorded on each fact so a result row shows why it passed.
VERIFICATION_OFF = Check(name="verification_off", passed=True, detail="ablation A2")


# ---------------------------------------------------------------------------------------------
# A1: the model decides from its own fact sheet
# ---------------------------------------------------------------------------------------------


def _fact_line(name: str, fact: FactValue) -> str:
    """One fact as the A1 model sees it: status, value, subject, then each quote."""
    head = f"- {name}: {fact.status}"
    if fact.value is not None:
        head += f", value {json.dumps(fact.value)}"
    if fact.subject is not None:
        head += f", subject {fact.subject}"
    lines = [head]
    for item in fact.evidence:
        supports = f" (for {item.supports})" if item.supports else ""
        lines.append(f'    quote from {item.document_id}{supports}: "{item.quote}"')
    for candidate in fact.candidates:
        lines.append(f"    candidate value {json.dumps(candidate.value)}:")
        for item in candidate.evidence:
            lines.append(f'      quote from {item.document_id}: "{item.quote}"')
    return "\n".join(lines)


def fact_sheet_text(sheet: FactSheet, policy: Policy) -> str:
    """Every policy fact in policy order; a fact the sheet lacks reads as not_found."""
    missing = FactValue(status="not_found")
    return "\n".join(_fact_line(name, sheet.facts.get(name, missing)) for name in policy.facts)


def build_decide_prompt(
    case_id: str, policy: Policy, request: PasRequest, sheet: FactSheet
) -> tuple[str, str, list[str]]:
    """(system, user, allowed reason codes): the single prompt's instructions, facts not chart."""
    prompt = chat_prompt(LLM_DECIDE_PROMPT)
    statements = reason_code_statements(policy.policy_id)
    policy_text = (DEFAULT_POLICY_DIR / "text" / text_file_name(policy.policy_id)).read_text(
        encoding="utf-8"
    )
    system = prompt.system.substitute(
        policy_text=policy_text,
        reason_codes="\n".join(f"- {code}: {text}" for code, text in sorted(statements.items())),
    )
    user = prompt.user.substitute(
        case_id=case_id,
        patient_id=request.patient_id,
        hcpcs=request.hcpcs,
        diagnoses=", ".join(request.icd10_codes),
        request_date=request.created[:10],
        fact_sheet=fact_sheet_text(sheet, policy),
    )
    return system, user, sorted(statements)


def llm_decide(
    chat: BedrockChat, case_id: str, policy: Policy, request: PasRequest, sheet: FactSheet
) -> SinglePromptOutcome:
    """The model's outcome for a fact sheet (structured output, one repair attempt)."""
    system, user, codes = build_decide_prompt(case_id, policy, request, sheet)
    result = chat.structured(
        system=system,
        prompt=user,
        tool=outcome_tool(codes),
        parse=partial(parse_outcome, set(codes)),
        max_tokens=MAX_TOKENS,
        step="llm_decide",
        # The system prompt (instructions, NCD text, reason codes) is the same for every case of
        # a policy, so it is cached across cases where the model allows it.
        cache=True,
    )
    outcome, reason_codes, rationale = result.value
    return SinglePromptOutcome(
        outcome=outcome,
        reason_codes=reason_codes,
        rationale=rationale,
        usage=result.usage,
        prompt_version=chat_prompt(LLM_DECIDE_PROMPT).version,
    )


# ---------------------------------------------------------------------------------------------
# A2: the engine decides, but nothing checks the citations
# ---------------------------------------------------------------------------------------------


def unchecked_verification(sheet: FactSheet) -> dict[str, Verification]:
    """Every found fact marked verified without looking at its quotes.

    Conflicts are left out on purpose: the engine routes a conflict on the fact sheet itself,
    not on its verification, so A2 changes only what citation checks would have caught.
    """
    return {
        name: Verification(verified=True, checks=[VERIFICATION_OFF])
        for name, fact in sheet.facts.items()
        if fact.status == "found"
    }


def decide_without_verification(policy: Policy, sheet: FactSheet) -> Decision:
    """The engine's decision as if ``pa_agent.citations`` passed everything."""
    return engine_decide(policy, sheet, unchecked_verification(sheet))
