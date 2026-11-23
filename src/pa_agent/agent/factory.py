"""Build ``AgentDeps`` from ``Settings``: local implementations or AWS ones, per variable.

``PA_TOOL_BACKEND``, ``PA_RETRIEVER`` and ``PA_GUARDRAILS`` each pick one side of a protocol
(SPEC section 1). The deployed runtime sets all three to their AWS values in
``infra/stacks/agent.py``; a laptop leaves the defaults (local DuckDB, BM25, no-op). No node
knows which one it got.

A misconfiguration fails here, at startup, with the variable's name in the message, instead of
at the first tool call in the middle of a case.
"""

from __future__ import annotations

from pa_agent.agent.deps import AgentDeps
from pa_agent.config import Settings, load_models
from pa_agent.data.warehouse import Warehouse
from pa_agent.guardrails import BedrockGuardrails, GuardrailClient, NoopGuardrails
from pa_agent.llm.bedrock import BedrockChat, ConverseClient, LlmTransport
from pa_agent.policies.loader import default_policies
from pa_agent.retrieval import BedrockKbRetriever, LocalPolicyRetriever, PolicyRetriever
from pa_agent.tools.backend import ToolBackend
from pa_agent.tools.local import LocalToolBackend


def make_backend(settings: Settings, warehouse: Warehouse | None = None) -> ToolBackend:
    if settings.pa_tool_backend == "gateway":
        from pa_agent.tools.gateway import make_gateway_backend

        return make_gateway_backend(settings)
    if warehouse is None:
        raise ValueError("PA_TOOL_BACKEND=local needs a DuckDB warehouse")
    return LocalToolBackend(warehouse)


def make_retriever(settings: Settings, policy_ids: list[str]) -> PolicyRetriever:
    if settings.pa_retriever == "bedrock_kb":
        from pa_agent.aws import client

        return BedrockKbRetriever(
            client(settings, "bedrock-agent-runtime"), settings.pa_kb_id, policy_ids
        )
    return LocalPolicyRetriever(policy_ids)


def make_guardrails(settings: Settings) -> GuardrailClient:
    if settings.pa_guardrails == "bedrock":
        from pa_agent.aws import client

        return BedrockGuardrails(
            client(settings, "bedrock-runtime"),
            settings.pa_guardrail_id,
            settings.pa_guardrail_version,
        )
    return NoopGuardrails()


def deps_from_settings(
    settings: Settings,
    transport: ConverseClient | LlmTransport,
    model: str | None = None,
    warehouse: Warehouse | None = None,
) -> AgentDeps:
    spec = load_models().models[model or settings.pa_model_default]
    policies = default_policies()
    return AgentDeps(
        chat=BedrockChat(transport, spec),
        backend=make_backend(settings, warehouse),
        retriever=make_retriever(settings, list(policies.policies)),
        guardrails=make_guardrails(settings),
        policies=policies,
        settings=settings,
    )
