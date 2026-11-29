"""``policy_context``: retrieve the policy passages that explain each criterion.

One query per criterion (its plain-language text), two passages each, de-duplicated and put
back in document order. The passages go into the extraction prompt as context; the criteria
themselves are evaluated by the engine from the policy JSON, never from these passages.
"""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.state import AgentState
from pa_agent.retrieval import Passage

PASSAGES_PER_CRITERION = 2


def policy_context(state: AgentState, deps: AgentDeps) -> AgentState:
    policy = state["policy"]
    assert policy is not None  # the graph only comes here with a policy
    chosen: dict[str, Passage] = {}
    for criterion in policy.criteria:
        for passage in deps.retriever.retrieve(
            policy.policy_id, criterion.text, k=PASSAGES_PER_CRITERION
        ):
            chosen.setdefault(passage.source_id, passage)
    return {"passages": sorted(chosen.values(), key=lambda p: p.source_id)}
