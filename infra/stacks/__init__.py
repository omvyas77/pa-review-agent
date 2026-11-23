"""The PA review agent's AWS stacks, one per concern (BUILD_PLAN Phase 5)."""

from __future__ import annotations

from pathlib import Path

from aws_cdk import App, Environment, Stack, Tags

from stacks.agent import AgentStack
from stacks.common import TAG_KEY, TAG_VALUE
from stacks.data import DataStack
from stacks.guardrail import GuardrailStack
from stacks.knowledge import KnowledgeStack
from stacks.observability import ObservabilityStack
from stacks.state import StateStack
from stacks.tools import ToolsStack


def build_app(
    app: App,
    *,
    env: Environment,
    budget_email: str,
    policy_mode: str,
    warehouse_dir: Path,
    bundle_dir: Path,
    tracing: bool = False,
) -> dict[str, Stack]:
    """Add every stack to ``app``; the CDK entry point and the tests both call this."""
    data = DataStack(app, "PaData", env=env, warehouse_dir=warehouse_dir)
    knowledge = KnowledgeStack(app, "PaKnowledge", env=env, policies_bucket=data.policies_bucket)
    guardrail = GuardrailStack(app, "PaGuardrail", env=env)
    state = StateStack(app, "PaState", env=env)
    tools = ToolsStack(
        app,
        "PaTools",
        env=env,
        data_bucket=data.data_bucket,
        cases_table=state.cases,
        audit_table=state.audit,
        bundle_dir=bundle_dir,
    )
    agent = AgentStack(
        app,
        "PaAgent",
        env=env,
        tools_fn=tools.tools_fn,
        record_fn=tools.record_fn,
        knowledge_base_id=knowledge.knowledge_base_id,
        knowledge_base_arn=knowledge.knowledge_base_arn,
        guardrail_id=guardrail.guardrail_id,
        guardrail_arn=guardrail.guardrail_arn,
        guardrail_version=guardrail.guardrail_version,
        policy_mode=policy_mode,
        bundle_dir=bundle_dir,
        tracing=tracing,
    )
    observability = ObservabilityStack(
        app,
        "PaObservability",
        env=env,
        runtime=agent.runtime,
        gateway=agent.gateway,
        tools_fn=tools.tools_fn,
        record_fn=tools.record_fn,
        budget_email=budget_email,
    )
    # BUILD_PLAN: tag every resource project=pa-review-agent (also used to find costs).
    Tags.of(app).add(TAG_KEY, TAG_VALUE)
    return {
        stack.stack_name: stack
        for stack in (data, knowledge, guardrail, state, tools, agent, observability)
    }
