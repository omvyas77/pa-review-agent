"""``extract_facts``: the model fills the fact sheet from the documents it read; code adds the rest.

The model sees only the documents the evidence loop read, each wrapped in ``<document>`` tags,
plus the fact guide and the policy passages. It must answer through the ``record_fact_sheet``
tool (structured output, one repair attempt). Structured facts (age, inpatient test, discharge
date) are then computed by code and merged in; the model never supplies them.

If the loop read no documents there is nothing to quote, so no model call is made and every
LLM fact is ``not_found`` (the engine then pends for the missing documentation).
"""

from __future__ import annotations

from functools import partial

from pa_agent.agent.deps import EXTRACT_MAX_TOKENS, AgentDeps
from pa_agent.agent.fact_sheet_tool import fact_sheet_tool, llm_facts, parse_fact_sheet
from pa_agent.agent.prompts import chat_prompt, fact_guide_name, text_prompt
from pa_agent.agent.state import AgentState
from pa_agent.agent.structured import structured_facts
from pa_agent.policies.schema import FactSheet, FactValue
from pa_agent.tools.toolbox import wrap_document

PROMPT = "extract_facts"
STEP = "extract_facts"
# Per document in the extraction prompt; generous because quotes must come from what is shown.
EXTRACT_MAX_CHARS = 12000


def extract_facts(state: AgentState, deps: AgentDeps) -> AgentState:
    policy, request = state["policy"], state["request"]
    assert policy is not None
    documents = state.get("documents_seen", {})
    prompt = chat_prompt(PROMPT)
    guide = text_prompt(fact_guide_name(policy.policy_id))
    versions = {PROMPT: prompt.version, fact_guide_name(policy.policy_id): guide.version}
    update: AgentState = {"prompt_versions": versions}

    if documents:
        deps.check_deadline(state["started_at"])
        passages = state.get("passages", [])
        system = prompt.system.substitute(
            policy_title=f"{policy.policy_id} {policy.title}",
            fact_guide=guide.body,
            passages="\n\n".join(f"[{p.source_id}] {p.text}" for p in passages) or "(none)",
        )
        user = prompt.user.substitute(
            case_id=state["case_id"],
            patient_id=request.patient_id,
            hcpcs=request.hcpcs,
            request_date=request.created[:10],
            documents="\n\n".join(
                wrap_document(doc_id, text, EXTRACT_MAX_CHARS) for doc_id, text in documents.items()
            ),
        )
        result = deps.chat.structured(
            system=system,
            prompt=user,
            tool=fact_sheet_tool(policy),
            parse=partial(parse_fact_sheet, policy),
            max_tokens=EXTRACT_MAX_TOKENS,
            step=STEP,
            cache=True,
        )
        llm_sheet = result.value
        update["usage"] = result.usage
    else:
        llm_sheet = FactSheet(
            policy_id=policy.policy_id,
            facts={name: FactValue(status="not_found") for name in llm_facts(policy)},
        )

    facts = {**llm_sheet.facts, **structured_facts(policy, request, deps.backend)}
    update["fact_sheet"] = FactSheet(policy_id=policy.policy_id, facts=facts)
    return update
