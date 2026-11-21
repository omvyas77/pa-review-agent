"""``verify``: gather what citation checks need through the tools, then check every fact.

Cited documents are fetched by id (their full stored text, not the truncated view the model
had), and structured results are fetched for the number facts that have them. The checks
themselves are a pure function in ``pa_agent.citations``.
"""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.state import AgentState
from pa_agent.citations import OBSERVATION_CODES, CitationContext, verify_fact_sheet
from pa_agent.tools.backend import DocumentText


def verify(state: AgentState, deps: AgentDeps) -> AgentState:
    policy, request, sheet = state["policy"], state["request"], state["fact_sheet"]
    assert policy is not None
    cited = {
        item.document_id
        for fact in sheet.facts.values()
        for item in [*fact.evidence, *(e for c in fact.candidates for e in c.evidence)]
    }
    documents: dict[str, DocumentText] = {}
    for document_id in sorted(cited):
        document = deps.backend.read_document(document_id)
        if document is not None:
            documents[document_id] = document
    observations = {
        name: [
            obs.value_num
            for code in codes
            for obs in deps.backend.get_observations(request.patient_id, code=code)
            if obs.value_num is not None
        ]
        for name, codes in OBSERVATION_CODES.items()
        if name in sheet.facts and sheet.facts[name].status == "found"
    }
    context = CitationContext(
        patient_id=request.patient_id, documents=documents, observations=observations
    )
    return {"verification": verify_fact_sheet(sheet, policy, context)}
