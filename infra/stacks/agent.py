"""AgentStack: the agent on AgentCore Runtime, its tools behind AgentCore Gateway, and the Policy.

    agent (Runtime) --SigV4--> Gateway --Cedar (Policy engine)--> Lambda targets
                                         tools___*                 -> DuckDB warehouse
                                         record___record_decision  -> code guard -> DynamoDB

* **Runtime**: the LangGraph agent as a direct code deployment (the zip bundle from
  ``infra/bundle.py``, Python 3.12 on arm64, entry point ``main.py``; no container), with the
  deployed backends switched on by environment variables (Gateway tools, Knowledge Base
  retrieval, Bedrock Guardrails).
  Its role can call one model (Claude Haiku 4.5 through the global inference profile), query
  one knowledge base, apply one guardrail and invoke one gateway. Nothing else.
* **Gateway**: IAM inbound auth, so only principals that IAM allows to
  ``bedrock-agentcore:InvokeGateway`` can reach it (the runtime role, and admins).
* **Policy engine**: Cedar rules checked on every tool call (default deny). IAM decides *who*
  may call; Cedar decides *what* a call may do, for any caller (owner decision 2026-11-22). The
  mode comes from the ``policyMode`` CDK context: ``LOG_ONLY`` first (decisions are logged,
  nothing is blocked), then ``ENFORCE`` after the smoke test shows the rules behave.

The same rules run a second time in code, in the ``record`` Lambda (``tools.guard``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from pa_agent.tools.wire import READ_TOOLS, RECORD_TARGET, RECORD_TOOL, TOOLS_TARGET, WireTool
from stacks.common import (
    AGENT_MODEL_ALIAS,
    AGENT_MODEL_ID,
    METRIC_NAMESPACE,
    POLICY_MODES,
    READ_ACTIONS,
    RECORD_ACTION,
    foundation_model_id,
)

_TYPES = {
    "string": agentcore.SchemaDefinitionType.STRING,
    "integer": agentcore.SchemaDefinitionType.INTEGER,
    "boolean": agentcore.SchemaDefinitionType.BOOLEAN,
    "array": agentcore.SchemaDefinitionType.ARRAY,
}
AGENT_OUTCOMES = ("APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN")


def tool_definition(tool: WireTool) -> agentcore.ToolDefinition:
    """A ``tools.wire`` tool as the Gateway's inline tool schema."""
    properties = {
        name: agentcore.SchemaDefinition(
            type=_TYPES[prop.type],
            description=prop.description,
            items=None
            if prop.items is None
            else agentcore.SchemaDefinition(type=_TYPES[prop.items]),
        )
        for name, prop in tool.properties.items()
    }
    return agentcore.ToolDefinition(
        name=tool.name,
        description=tool.description,
        input_schema=agentcore.SchemaDefinition(
            type=agentcore.SchemaDefinitionType.OBJECT,
            properties=properties,
            required=list(tool.required),
        ),
    )


def cedar_policies(gateway_arn: str) -> dict[str, tuple[str, str]]:
    """Every Cedar policy on the engine: name -> (plain-language intent, Cedar text).

    Written in natural language first (the description), then in Cedar. A request is allowed
    only when some ``permit`` matches and no ``forbid`` does; ``forbid`` always wins. The two
    forbids repeat what the permit already leaves out, on purpose: a broader permit added later
    still could not let the agent deny or approve on unmet or unverified criteria.

    Every policy names ``principal is AgentCore::IamEntity``, the forbids included. The Gateway
    uses IAM inbound auth, so no other principal type can call it. A forbid with an unscoped
    ``principal`` also covers ``AgentCore::OAuthUser``, for whom nothing is permitted, and
    AgentCore's validation (``FAIL_ON_ANY_FINDINGS``) rejects it as "Overly Restrictive: will deny
    every request" for that principal (first deploy, 2026-11-22). If the Gateway ever moves to
    OAuth, these policies must name that principal type too.

    ``context.input`` holds the tool's arguments, typed from the Gateway tool schema:
    ``all_criteria_met`` is a Cedar Bool and ``unverified_facts`` a Long: the two inputs the
    APPROVE rule checks.
    """
    gateway = f'AgentCore::Gateway::"{gateway_arn}"'
    read_actions = ",\n    ".join(f'AgentCore::Action::"{name}"' for name in READ_ACTIONS)
    record = f'AgentCore::Action::"{RECORD_ACTION}"'
    return {
        "allow_read_tools": (
            "IAM callers may use the seven read-only chart tools.",
            "permit(\n  principal is AgentCore::IamEntity,\n"
            f"  action in [\n    {read_actions}\n  ],\n"
            f"  resource == {gateway}\n);",
        ),
        "allow_agent_outcomes": (
            "record_decision may record PEND_INFO or ROUTE_TO_CLINICIAN, and APPROVE only when "
            "all criteria are met and no fact is unverified.",
            f"permit(\n  principal is AgentCore::IamEntity,\n  action == {record},\n"
            f"  resource == {gateway}\n) when {{\n"
            '  context.input.decision == "PEND_INFO" ||\n'
            '  context.input.decision == "ROUTE_TO_CLINICIAN" ||\n'
            '  (context.input.decision == "APPROVE" &&\n'
            "   context.input.all_criteria_met == true &&\n"
            "   context.input.unverified_facts == 0)\n};",
        ),
        "forbid_deny": (
            "No IAM caller may record DENY through the gateway: only a clinician denies.",
            f"forbid(\n  principal is AgentCore::IamEntity,\n  action == {record},\n"
            f"  resource == {gateway}\n) when {{\n"
            '  context.input.decision == "DENY"\n};',
        ),
        "forbid_unsupported_approve": (
            "No IAM caller may record APPROVE with an unmet criterion or an unverified fact.",
            f"forbid(\n  principal is AgentCore::IamEntity,\n  action == {record},\n"
            f"  resource == {gateway}\n) when {{\n"
            '  context.input.decision == "APPROVE" &&\n'
            "  (context.input.all_criteria_met == false || context.input.unverified_facts > 0)\n};",
        ),
    }


class AgentStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        tools_fn: lambda_.IFunction,
        record_fn: lambda_.IFunction,
        knowledge_base_id: str,
        knowledge_base_arn: str,
        guardrail_id: str,
        guardrail_arn: str,
        guardrail_version: str,
        policy_mode: str,
        bundle_dir: Path,
        tracing: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if policy_mode not in POLICY_MODES:
            raise ValueError(f"policyMode must be one of {POLICY_MODES}, not {policy_mode!r}")

        # --- Gateway, targets and Policy -----------------------------------------------------
        engine = agentcore.PolicyEngine(
            self,
            "PolicyEngine",
            policy_engine_name="pa_record_guard",
            description="Cedar rules for the PA agent's tools: the agent never denies",
        )
        self.gateway = agentcore.Gateway(
            self,
            "Gateway",
            gateway_name="pa-tools",
            description="Chart tools and record_decision for the PA review agent",
            authorizer_configuration=agentcore.GatewayAuthorizer.using_aws_iam(),
            protocol_configuration=agentcore.McpProtocolConfiguration(
                instructions="Read-only chart tools for one prior-authorization case.",
                supported_versions=[
                    agentcore.MCPProtocolVersion.MCP_2025_03_26,
                    agentcore.MCPProtocolVersion.MCP_2025_06_18,
                ],
            ),
            policy_engine_configuration=agentcore.GatewayPolicyEngineConfig(
                policy_engine=engine,
                mode=agentcore.PolicyEngineMode.ENFORCE
                if policy_mode == "ENFORCE"
                else agentcore.PolicyEngineMode.LOG_ONLY,
            ),
        )
        targets = [
            self.gateway.add_lambda_target(
                "ToolsTarget",
                gateway_target_name=TOOLS_TARGET,
                description="Read-only chart tools (SPEC 6)",
                lambda_function=tools_fn,
                tool_schema=agentcore.ToolSchema.from_inline(
                    [tool_definition(t) for t in READ_TOOLS]
                ),
            ),
            self.gateway.add_lambda_target(
                "RecordTarget",
                gateway_target_name=RECORD_TARGET,
                description="record_decision, called only by the agent's record step",
                lambda_function=record_fn,
                tool_schema=agentcore.ToolSchema.from_inline([tool_definition(RECORD_TOOL)]),
            ),
        ]
        policies: list[agentcore.Policy] = []
        for name, (description, cedar) in cedar_policies(self.gateway.gateway_arn).items():
            policy = engine.add_policy(
                name,
                policy_name=name,
                description=description,
                statement=agentcore.PolicyStatement.from_cedar(cedar),
                # Validate each policy against the schema the Gateway builds from its tools,
                # so a misspelled argument or a wrong type fails the deploy, not a case.
                validation_mode=agentcore.PolicyValidationMode.FAIL_ON_ANY_FINDINGS,
            )
            for target in targets:
                policy.node.add_dependency(target)
            policies.append(policy)

        # --- Runtime --------------------------------------------------------------------------
        self.runtime = agentcore.Runtime(
            self,
            "Runtime",
            runtime_name="pa_review_agent",
            description="LangGraph PA review agent: cited facts, Kleene policy logic, never denies",
            agent_runtime_artifact=agentcore.AgentRuntimeArtifact.from_code_asset(
                path=str(bundle_dir),
                runtime=agentcore.AgentCoreRuntime.PYTHON_3_12,
                entrypoint=["main.py"],
            ),
            environment_variables={
                "PA_LLM_MODE": "live",
                "PA_MODEL_DEFAULT": AGENT_MODEL_ALIAS,
                "PA_TOOL_BACKEND": "gateway",
                "PA_GATEWAY_URL": self.gateway.gateway_url or "",
                "PA_RETRIEVER": "bedrock_kb",
                "PA_KB_ID": knowledge_base_id,
                "PA_GUARDRAILS": "bedrock",
                "PA_GUARDRAIL_ID": guardrail_id,
                "PA_GUARDRAIL_VERSION": guardrail_version,
            },
            # Each case is one session; release it 5 minutes after its last call.
            lifecycle_configuration=agentcore.LifecycleConfiguration(
                idle_runtime_session_timeout=Duration.minutes(5), max_lifetime=Duration.hours(1)
            ),
            # X-Ray traces need CloudWatch Transaction Search, an account-wide setting
            # (UpdateTraceSegmentDestination). The first deploy failed without it, so traces are
            # a `cdk.json` switch (`agentTracing`), off until the owner enables that setting.
            # Metrics and logs work either way.
            tracing_enabled=tracing,
        )
        # Create the runtime only after every Cedar policy is accepted. On the first deploy a
        # rejected policy failed the stack while the runtime was still CREATING, and AgentCore
        # refused to delete it mid-creation (409), leaving the stack in ROLLBACK_FAILED.
        self.runtime.node.add_dependency(*policies)
        role = self.runtime.role
        self.gateway.grant_invoke(role)
        role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="InvokeAgentModel",
                actions=["bedrock:InvokeModel"],
                resources=[
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{AGENT_MODEL_ID}",
                    # A global profile may route to any region; "*" also matches the empty
                    # region of global foundation-model ARNs.
                    f"arn:aws:bedrock:*::foundation-model/{foundation_model_id(AGENT_MODEL_ID)}",
                ],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="RetrievePolicyText",
                actions=["bedrock:Retrieve"],
                resources=[knowledge_base_arn],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                sid="ApplyGuardrail", actions=["bedrock:ApplyGuardrail"], resources=[guardrail_arn]
            )
        )

        self._metric_filters()

        CfnOutput(self, "RuntimeArn", value=self.runtime.agent_runtime_arn)
        CfnOutput(self, "GatewayUrl", value=self.gateway.gateway_url or "")
        CfnOutput(self, "GatewayId", value=self.gateway.gateway_id)
        CfnOutput(self, "PolicyMode", value=policy_mode)
        CfnOutput(self, "Tracing", value="on" if tracing else "off")

    def _metric_filters(self) -> None:
        """Dashboard metrics from the agent's own JSON log lines (``case_finished``, ...).

        AgentCore writes the container's output to ``/aws/bedrock-agentcore/runtimes/<id>-DEFAULT``
        and creates that log group on the first invocation. ``LogRetention`` creates it now if
        it doesn't exist yet (and sets one month of retention either way), so the filters can
        attach at deploy time.
        """
        name = f"/aws/bedrock-agentcore/runtimes/{self.runtime.agent_runtime_id}-DEFAULT"
        retention = logs.LogRetention(
            self, "RuntimeLogRetention", log_group_name=name, retention=logs.RetentionDays.ONE_MONTH
        )
        group = logs.LogGroup.from_log_group_name(self, "RuntimeLogGroup", name)
        finished = logs.FilterPattern.string_value("$.event", "=", "case_finished")
        specs: list[dict[str, Any]] = [
            {"metric_name": "Cases", "filter_pattern": finished, "metric_value": "1"},
            {
                "metric_name": "CasesByOutcome",
                "filter_pattern": finished,
                "metric_value": "1",
                "dimensions": {"Outcome": "$.outcome"},
            },
            {
                "metric_name": "CaseLatencyMs",
                "filter_pattern": finished,
                "metric_value": "$.latency_ms",
            },
            {
                "metric_name": "CaseCostUsd",
                "filter_pattern": finished,
                "metric_value": "$.cost_usd",
            },
            {
                "metric_name": "GuardrailInterventions",
                "filter_pattern": finished,
                "metric_value": "$.guardrail_interventions",
            },
            {
                "metric_name": "CaseErrors",
                "filter_pattern": logs.FilterPattern.all(
                    finished, logs.FilterPattern.number_value("$.errors", ">", 0)
                ),
                "metric_value": "1",
            },
            {
                # record_decision refused at the Gateway (Cedar, enforce mode) or by the code guard.
                "metric_name": "RecordRefused",
                "filter_pattern": logs.FilterPattern.string_value("$.event", "=", "record_refused"),
                "metric_value": "1",
            },
        ]
        for spec in specs:
            metric_filter = logs.MetricFilter(
                self,
                f"{spec['metric_name']}Filter",
                log_group=group,
                metric_namespace=METRIC_NAMESPACE,
                **spec,
            )
            metric_filter.node.add_dependency(retention)
