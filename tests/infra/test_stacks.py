"""The CDK stacks, checked on their synthesized CloudFormation (no AWS calls, no deploy).

These tests pin the security and safety properties the build plan asks for, so a later edit
can't quietly widen a role, drop encryption or loosen the Cedar rules.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Environment, Stack
from aws_cdk.assertions import Match, Template

import bundle as bundle_module
from bundle import build_bundle
from pa_agent.tools.backend import RecordDecisionArgs
from pa_agent.tools.guard import record_decision_problems
from stacks import build_app
from stacks.agent import cedar_policies
from stacks.common import (
    AGENT_MODEL_ID,
    READ_ACTIONS,
    RECORD_ACTION,
    REPO_ROOT,
    TAG_KEY,
    TAG_VALUE,
)
from stacks.guardrail import config_hash
from tests.aws_fakes import cedar_allows

EMAIL = "owner@example.invalid"
ENV = Environment(account="123456789012", region="us-east-2")


def fake_bundle(folder: Path) -> Path:
    """A stand-in for ``build/bundle``: the real one needs network to download Linux wheels."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "main.py").write_text("# stand-in bundle for synthesis tests\n")
    return folder


def synth(
    warehouse: Path, tmp: Path, policy_mode: str = "LOG_ONLY", tracing: bool = False
) -> dict[str, Stack]:
    app = App(outdir=str(tmp / "cdk.out"))
    return build_app(
        app,
        env=ENV,
        budget_email=EMAIL,
        policy_mode=policy_mode,
        warehouse_dir=warehouse,
        bundle_dir=fake_bundle(tmp / "bundle"),
        ui_bundle_dir=fake_bundle(tmp / "ui_bundle"),
        tracing=tracing,
    )


@pytest.fixture(scope="module")
def stacks(
    case_warehouse_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Template]:
    built = synth(case_warehouse_dir, tmp_path_factory.mktemp("cdk"))
    return {name: Template.from_stack(stack) for name, stack in built.items()}


def resources(template: Template, cfn_type: str) -> dict[str, Any]:
    found: dict[str, Any] = template.find_resources(cfn_type)
    return found


def statements(template: Template) -> list[dict[str, Any]]:
    """Every IAM statement in the stack's inline policies."""
    out: list[dict[str, Any]] = []
    for policy in resources(template, "AWS::IAM::Policy").values():
        out += policy["Properties"]["PolicyDocument"]["Statement"]
    return out


def actions(statement: dict[str, Any]) -> list[str]:
    action = statement["Action"]
    return [action] if isinstance(action, str) else list(action)


# --- every stack ------------------------------------------------------------------------------


def test_the_app_has_one_stack_per_concern(stacks: dict[str, Template]) -> None:
    assert set(stacks) == {
        "PaData",
        "PaKnowledge",
        "PaGuardrail",
        "PaState",
        "PaTools",
        "PaAgent",
        "PaApi",
        "PaUi",
        "PaObservability",
        "PaCi",
    }


def test_every_taggable_resource_carries_the_project_tag(stacks: dict[str, Template]) -> None:
    untagged: list[str] = []
    for name, template in stacks.items():
        for logical_id, resource in template.to_json()["Resources"].items():
            tags = resource.get("Properties", {}).get("Tags")
            if tags is None:
                continue
            pairs = {t["Key"]: t["Value"] for t in tags} if isinstance(tags, list) else dict(tags)
            if pairs.get(TAG_KEY) != TAG_VALUE:
                untagged.append(f"{name}/{logical_id}")
    assert untagged == []


def test_no_role_gets_wildcard_actions_or_dynamodb_deletes(stacks: dict[str, Template]) -> None:
    for name, template in stacks.items():
        for statement in statements(template):
            for action in actions(statement):
                assert action != "*" and not action.endswith(":*"), (name, action)
                assert not action.startswith("dynamodb:Delete"), (name, action)


# --- data, knowledge, guardrail, state --------------------------------------------------------


def test_buckets_are_private_encrypted_and_tls_only(stacks: dict[str, Template]) -> None:
    template = stacks["PaData"]
    buckets = resources(template, "AWS::S3::Bucket")
    assert len(buckets) == 3
    for bucket in buckets.values():
        props = bucket["Properties"]
        assert props["PublicAccessBlockConfiguration"] == {
            "BlockPublicAcls": True,
            "BlockPublicPolicy": True,
            "IgnorePublicAcls": True,
            "RestrictPublicBuckets": True,
        }
        assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0][
            "ServerSideEncryptionByDefault"
        ] == {"SSEAlgorithm": "AES256"}
    versioned = [b for b in buckets.values() if "VersioningConfiguration" in b["Properties"]]
    assert len(versioned) == 1  # the policy text bucket
    for policy in resources(template, "AWS::S3::BucketPolicy").values():
        denies = policy["Properties"]["PolicyDocument"]["Statement"]
        assert any(
            s["Effect"] == "Deny" and s["Condition"].get("Bool") == {"aws:SecureTransport": "false"}
            for s in denies
        )


def test_knowledge_base_uses_s3_vectors_and_fixed_chunks(stacks: dict[str, Template]) -> None:
    template = stacks["PaKnowledge"]
    template.has_resource_properties(
        "AWS::S3Vectors::Index",
        {
            "DataType": "float32",
            "Dimension": 1024,
            "DistanceMetric": "cosine",
            "MetadataConfiguration": {
                "NonFilterableMetadataKeys": ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]
            },
        },
    )
    template.has_resource_properties(
        "AWS::Bedrock::KnowledgeBase",
        {
            "StorageConfiguration": {
                "Type": "S3_VECTORS",
                "S3VectorsConfiguration": Match.any_value(),
            },
            "KnowledgeBaseConfiguration": Match.object_like(
                {
                    "VectorKnowledgeBaseConfiguration": Match.object_like(
                        {
                            "EmbeddingModelArn": "arn:aws:bedrock:us-east-2::foundation-model/"
                            "amazon.titan-embed-text-v2:0"
                        }
                    )
                }
            ),
        },
    )
    template.has_resource_properties(
        "AWS::Bedrock::DataSource",
        {
            "VectorIngestionConfiguration": {
                "ChunkingConfiguration": {
                    "ChunkingStrategy": "FIXED_SIZE",
                    "FixedSizeChunkingConfiguration": {"MaxTokens": 300, "OverlapPercentage": 20},
                }
            }
        },
    )
    # The service role trusts only Bedrock acting for this account.
    role = next(iter(resources(template, "AWS::IAM::Role").values()))
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Principal"] == {"Service": "bedrock.amazonaws.com"}
    assert trust["Condition"]["StringEquals"] == {"aws:SourceAccount": "123456789012"}


def test_guardrail_masks_outputs_only_and_checks_grounding(stacks: dict[str, Template]) -> None:
    template = stacks["PaGuardrail"]
    guardrail = next(iter(resources(template, "AWS::Bedrock::Guardrail").values()))["Properties"]
    (attack,) = guardrail["ContentPolicyConfig"]["FiltersConfig"]
    assert attack == {"Type": "PROMPT_ATTACK", "InputStrength": "HIGH", "OutputStrength": "NONE"}
    pii = guardrail["SensitiveInformationPolicyConfig"]["PiiEntitiesConfig"]
    assert {"NAME", "ADDRESS", "PHONE", "EMAIL"} <= {entity["Type"] for entity in pii}
    assert all(e["InputEnabled"] is False and e["OutputEnabled"] is True for e in pii)
    grounding = guardrail["ContextualGroundingPolicyConfig"]["FiltersConfig"]
    assert {(f["Type"], f["Threshold"]) for f in grounding} == {
        ("GROUNDING", 0.7),
        ("RELEVANCE", 0.7),
    }
    template.has_resource_properties(
        "AWS::Bedrock::GuardrailVersion", {"Description": f"config {config_hash()}"}
    )


def test_tables_are_on_demand_with_point_in_time_recovery(stacks: dict[str, Template]) -> None:
    template = stacks["PaState"]
    tables = {
        t["Properties"]["TableName"]: t["Properties"]
        for t in resources(template, "AWS::DynamoDB::Table").values()
    }
    assert set(tables) == {"pa_cases", "pa_audit", "pa_counters"}
    for name in ("pa_cases", "pa_audit"):
        props = tables[name]
        assert props["BillingMode"] == "PAY_PER_REQUEST"
        assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
        assert props["SSESpecification"]["SSEEnabled"] is True
    assert [k["AttributeName"] for k in tables["pa_audit"]["KeySchema"]] == ["case_id", "ts_event"]
    (gsi,) = tables["pa_cases"]["GlobalSecondaryIndexes"]
    assert gsi["IndexName"] == "status-created_at"


# --- tools ------------------------------------------------------------------------------------


def test_record_lambda_may_only_append_audit_and_update_cases(stacks: dict[str, Template]) -> None:
    template = stacks["PaTools"]
    by_policy = {
        logical_id: policy["Properties"]["PolicyDocument"]["Statement"]
        for logical_id, policy in resources(template, "AWS::IAM::Policy").items()
    }
    record = next(s for k, s in by_policy.items() if k.startswith("RecordFunction"))
    granted = sorted(a for statement in record for a in actions(statement))
    assert granted == ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    put = next(s for s in record if actions(s) == ["dynamodb:PutItem"])
    assert json.dumps(put["Resource"]).count("Audit") == 1 and "Cases" not in json.dumps(
        put["Resource"]
    )
    tools = next(s for k, s in by_policy.items() if k.startswith("ToolsFunction"))
    assert all(a.startswith("s3:") for statement in tools for a in actions(statement))
    assert "/warehouse/*" in json.dumps(tools)


def test_tool_functions_are_arm64_zips_from_one_bundle(stacks: dict[str, Template]) -> None:
    functions = resources(stacks["PaTools"], "AWS::Lambda::Function")
    tools = [
        f for f in functions.values() if f["Properties"].get("Handler", "").startswith("main.")
    ]
    assert len(tools) == 2
    for function in tools:
        props = function["Properties"]
        assert props.get("PackageType", "Zip") == "Zip"  # no container image
        assert (props["Runtime"], props["Architectures"]) == ("python3.12", ["arm64"])
    assert sorted(f["Properties"]["Handler"] for f in tools) == [
        "main.record_handler",
        "main.tools_handler",
    ]
    codes = {json.dumps(f["Properties"]["Code"], sort_keys=True) for f in tools}
    assert len(codes) == 1  # one asset, uploaded once


def test_the_agent_is_a_direct_code_deployment(stacks: dict[str, Template]) -> None:
    runtime = next(iter(resources(stacks["PaAgent"], "AWS::BedrockAgentCore::Runtime").values()))
    artifact = runtime["Properties"]["AgentRuntimeArtifact"]
    assert "ContainerConfiguration" not in artifact
    code = artifact["CodeConfiguration"]
    assert code["Runtime"] == "PYTHON_3_12" and code["EntryPoint"] == ["main.py"]


def test_no_stack_builds_a_container_image(stacks: dict[str, Template]) -> None:
    for name, template in stacks.items():
        assert "ImageUri" not in json.dumps(template.to_json()), name


# --- agent ------------------------------------------------------------------------------------


def test_gateway_uses_iam_auth_and_starts_in_log_only_mode(stacks: dict[str, Template]) -> None:
    template = stacks["PaAgent"]
    template.has_resource_properties(
        "AWS::BedrockAgentCore::Gateway",
        {
            "AuthorizerType": "AWS_IAM",
            "PolicyEngineConfiguration": Match.object_like({"Mode": "LOG_ONLY"}),
        },
    )
    targets = resources(template, "AWS::BedrockAgentCore::GatewayTarget")
    assert sorted(t["Properties"]["Name"] for t in targets.values()) == ["record", "tools"]


def test_enforce_mode_comes_from_context(case_warehouse_dir: Path, tmp_path: Path) -> None:
    built = synth(case_warehouse_dir, tmp_path, policy_mode="ENFORCE")
    Template.from_stack(built["PaAgent"]).has_resource_properties(
        "AWS::BedrockAgentCore::Gateway",
        {"PolicyEngineConfiguration": Match.object_like({"Mode": "ENFORCE"})},
    )


def test_tracing_is_off_unless_switched_on(
    stacks: dict[str, Template], case_warehouse_dir: Path, tmp_path: Path
) -> None:
    """X-Ray delivery needs CloudWatch Transaction Search, an account setting (first deploy)."""
    assert not resources(stacks["PaAgent"], "AWS::Logs::Delivery")
    assert not resources(stacks["PaAgent"], "AWS::XRay::ResourcePolicy")
    traced = Template.from_stack(synth(case_warehouse_dir, tmp_path, tracing=True)["PaAgent"])
    assert resources(traced, "AWS::Logs::Delivery")


def test_an_unknown_policy_mode_is_refused(case_warehouse_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="policyMode"):
        synth(case_warehouse_dir, tmp_path, policy_mode="OFF")


def test_record_tool_schema_gives_cedar_bool_and_long(stacks: dict[str, Template]) -> None:
    targets = resources(stacks["PaAgent"], "AWS::BedrockAgentCore::GatewayTarget")
    record = next(t for t in targets.values() if t["Properties"]["Name"] == "record")
    (tool,) = record["Properties"]["TargetConfiguration"]["Mcp"]["Lambda"]["ToolSchema"][
        "InlinePayload"
    ]
    properties = tool["InputSchema"]["Properties"]
    assert properties["all_criteria_met"]["Type"] == "boolean"
    assert properties["unverified_facts"]["Type"] == "integer"
    assert "policy_id" not in tool["InputSchema"]["Required"]


def test_cedar_policies_are_validated_after_the_targets_exist(stacks: dict[str, Template]) -> None:
    template = stacks["PaAgent"]
    policies = resources(template, "AWS::BedrockAgentCore::Policy")
    assert sorted(p["Properties"]["Name"] for p in policies.values()) == [
        "allow_agent_outcomes",
        "allow_read_tools",
        "forbid_deny",
        "forbid_unsupported_approve",
    ]
    targets = set(resources(template, "AWS::BedrockAgentCore::GatewayTarget"))
    for policy in policies.values():
        assert policy["Properties"]["ValidationMode"] == "FAIL_ON_ANY_FINDINGS"
        assert targets <= set(policy["DependsOn"])


def test_the_runtime_waits_for_every_cedar_policy(stacks: dict[str, Template]) -> None:
    """A rejected policy must fail the stack before the runtime starts creating (clean rollback)."""
    template = stacks["PaAgent"]
    policies = set(resources(template, "AWS::BedrockAgentCore::Policy"))
    runtime = next(iter(resources(template, "AWS::BedrockAgentCore::Runtime").values()))
    assert policies <= set(runtime.get("DependsOn", []))


def test_cedar_text_says_what_the_build_plan_asks() -> None:
    policies = {name: cedar for name, (_, cedar) in cedar_policies("arn:gw").items()}
    for action in READ_ACTIONS:
        assert f'AgentCore::Action::"{action}"' in policies["allow_read_tools"]
    assert RECORD_ACTION not in policies["allow_read_tools"]
    permit = policies["allow_agent_outcomes"]
    assert '"DENY"' not in permit  # nothing permits the agent to deny
    assert "context.input.all_criteria_met == true" in permit
    assert "context.input.unverified_facts == 0" in permit
    # Every policy, forbids included, is scoped to IAM callers: an unscoped forbid also covers
    # OAuthUser, and AgentCore rejects it as "Overly Restrictive" (first deploy, 2026-11-22).
    for name, cedar in policies.items():
        assert "principal is AgentCore::IamEntity" in cedar, name
    assert policies["forbid_deny"].startswith("forbid(")
    assert 'context.input.decision == "DENY"' in policies["forbid_deny"]
    assert "context.input.unverified_facts > 0" in policies["forbid_unsupported_approve"]


@pytest.mark.parametrize(
    ("decision", "met", "unverified"),
    list(
        product(
            ["APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN", "DENY", "approve"], [True, False], [0, 1]
        )
    ),
)
def test_cedar_and_the_code_guard_agree(decision: str, met: bool, unverified: int) -> None:
    """The Gateway rule (as mirrored for the fake Gateway) and the Lambda's guard agree.

    The code guard also checks reason codes (an APPROVE carries none, a PEND names some), which
    Cedar leaves to it; the arguments here satisfy those checks so only the shared rule differs.
    """
    reason_codes = [] if decision == "APPROVE" else ["CP101"]
    args = RecordDecisionArgs(
        case_id="C-1",
        decision=decision,
        all_criteria_met=met,
        unverified_facts=unverified,
        reason_codes=reason_codes,
        summary="s",
        prompt_version="v",
    )
    assert cedar_allows("record_decision", args.model_dump()) == (
        not record_decision_problems(args)
    )


def test_runtime_runs_the_deployed_backends(stacks: dict[str, Template]) -> None:
    runtime = next(iter(resources(stacks["PaAgent"], "AWS::BedrockAgentCore::Runtime").values()))
    env = runtime["Properties"]["EnvironmentVariables"]
    assert {
        k: env[k] for k in ("PA_TOOL_BACKEND", "PA_RETRIEVER", "PA_GUARDRAILS", "PA_LLM_MODE")
    } == {
        "PA_TOOL_BACKEND": "gateway",
        "PA_RETRIEVER": "bedrock_kb",
        "PA_GUARDRAILS": "bedrock",
        "PA_LLM_MODE": "live",
    }
    assert {"PA_GATEWAY_URL", "PA_KB_ID", "PA_GUARDRAIL_ID", "PA_GUARDRAIL_VERSION"} <= set(env)


def test_runtime_role_can_call_one_model_one_kb_one_guardrail(stacks: dict[str, Template]) -> None:
    granted = {
        action: statement["Resource"]
        for statement in statements(stacks["PaAgent"])
        if statement.get("Sid") in {"InvokeAgentModel", "RetrievePolicyText", "ApplyGuardrail"}
        for action in actions(statement)
    }
    assert set(granted) == {"bedrock:InvokeModel", "bedrock:Retrieve", "bedrock:ApplyGuardrail"}
    model_resources = json.dumps(granted["bedrock:InvokeModel"])
    assert f"inference-profile/{AGENT_MODEL_ID}" in model_resources
    assert "foundation-model/anthropic.claude-haiku-4-5" in model_resources
    invoke_gateway = [
        s for s in statements(stacks["PaAgent"]) if "bedrock-agentcore:InvokeGateway" in actions(s)
    ]
    assert len(invoke_gateway) == 1


def test_metric_filters_read_the_agents_log_lines(stacks: dict[str, Template]) -> None:
    filters = resources(stacks["PaAgent"], "AWS::Logs::MetricFilter")
    names = {f["Properties"]["MetricTransformations"][0]["MetricName"] for f in filters.values()}
    assert names == {
        "Cases",
        "CasesByOutcome",
        "CaseLatencyMs",
        "CaseCostUsd",
        "GuardrailInterventions",
        "CaseErrors",
        "RecordRefused",
    }
    resources(stacks["PaTools"], "AWS::Logs::MetricFilter")  # CodeGuardBlocks lives with the Lambda


# --- observability ----------------------------------------------------------------------------


def test_budget_alerts_at_50_100_200_and_on_forecast(stacks: dict[str, Template]) -> None:
    budget = next(iter(resources(stacks["PaObservability"], "AWS::Budgets::Budget").values()))
    props = budget["Properties"]
    assert props["Budget"]["BudgetLimit"] == {"Amount": 200, "Unit": "USD"}
    notes = {
        (n["Notification"]["NotificationType"], n["Notification"]["Threshold"])
        for n in props["NotificationsWithSubscribers"]
    }
    assert notes == {("ACTUAL", 25), ("ACTUAL", 50), ("ACTUAL", 100), ("FORECASTED", 100)}
    for n in props["NotificationsWithSubscribers"]:
        assert n["Subscribers"] == [{"SubscriptionType": "EMAIL", "Address": EMAIL}]


def test_the_email_never_appears_in_a_logical_id(stacks: dict[str, Template]) -> None:
    """The address may be a property value (the recipient), never part of a resource's name."""
    squashed = "".join(ch for ch in EMAIL if ch.isalnum())
    for name, template in stacks.items():
        logical_ids = " ".join(template.to_json()["Resources"]).lower()
        assert EMAIL not in logical_ids and squashed not in logical_ids, name


def test_alarms_email_the_owner(stacks: dict[str, Template]) -> None:
    template = stacks["PaObservability"]
    alarms = resources(template, "AWS::CloudWatch::Alarm")
    assert len(alarms) == 2
    assert all(a["Properties"]["AlarmActions"] for a in alarms.values())
    template.has_resource_properties(
        "AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": EMAIL}
    )
    template.resource_count_is("AWS::CloudWatch::Dashboard", 1)


# --- deployment bundle ------------------------------------------------------------------------


def test_bundle_installs_linux_arm64_wheels_from_the_lock_without_pyarrow(tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def run(command: Sequence[str]) -> None:
        commands.append(list(command))
        if command[:3] == ["uv", "pip", "install"]:
            target = Path(command[command.index("--target") + 1])
            (target / "duckdb" / "__pycache__").mkdir(parents=True)
            (target / "duckdb" / "__init__.py").write_text("")

    bundle = build_bundle(tmp_path / "bundle", run=run)
    export, install = commands
    assert export[:2] == ["uv", "export"] and "--frozen" in export
    assert "--no-default-groups" in export and "--no-emit-project" in export
    assert export[export.index("--no-emit-package") + 1] == "pyarrow"
    assert install[install.index("--python-platform") + 1] == "aarch64-manylinux_2_28"
    assert install[install.index("--python-version") + 1] == "3.12"
    assert install[install.index("--only-binary") + 1] == ":all:" and "--no-deps" in install
    assert (bundle / "main.py").read_text() == (REPO_ROOT / "infra" / "bundle_main.py").read_text()
    assert (bundle / "src" / "pa_agent" / "config.py").exists()
    assert (bundle / "config" / "models.yaml").exists()
    assert (bundle / "data" / "policies" / "ncd_240_4.json").exists()
    assert not list(bundle.rglob("__pycache__"))
    assert oct((bundle / "main.py").stat().st_mode & 0o777) == "0o644"
    metrics = json.loads((bundle / "metrics_latest.json").read_text())
    assert {run["case_set"] for run in metrics["runs"]} == {"all", "hard"}


def test_an_oversized_bundle_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundle_module, "MAX_UNZIPPED_MB", 0)
    with pytest.raises(RuntimeError, match="250 MB"):
        build_bundle(tmp_path / "bundle", run=lambda command: None)


def test_bundle_main_exposes_every_lambda_handler(tmp_path: Path) -> None:
    """``main.py`` puts ``src`` on the path and re-exports the handlers Lambda calls."""
    (tmp_path / "main.py").write_text((REPO_ROOT / "infra" / "bundle_main.py").read_text())
    (tmp_path / "src").symlink_to(REPO_ROOT / "src")
    probe = (
        "import sys, main; print(*(f.__name__ for f in (main.tools_handler, main.record_handler,"
        " main.api_handler, main.runner_handler)), 'fastapi.routing' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    # The API is imported only when its handler runs, so the tool Lambdas stay lean.
    assert out.stdout.split() == [
        "tools_handler",
        "record_handler",
        "api_handler",
        "runner_handler",
        "False",
    ]


def test_the_deployed_code_paths_never_import_pyarrow() -> None:
    probe = (
        "import sys; import pa_agent.runtime.tool_lambdas, pa_agent.runtime.agentcore_app, "
        "pa_agent.agent.factory, pa_agent.tools.gateway, pa_agent.api.handler, "
        "pa_agent.runtime.runner; print('pyarrow' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_ui_and_report_libraries_are_not_runtime_dependencies() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = " ".join(project["project"]["dependencies"])
    for library in ("streamlit", "plotly", "matplotlib", "pandas"):
        assert library not in runtime
    groups = project["dependency-groups"]
    # Plotly left the ui group in Phase 6: nothing used it, and the group is now exactly what
    # the deployed console installs (infra/ui_bundle.py).
    assert {d.split(">")[0] for d in groups["ui"]} == {"streamlit", "httpx"}
    assert set(project["tool"]["uv"]["default-groups"]) == {"dev", "infra", "ui", "reports"}


# --- Phase 6: counters, API, runner, console --------------------------------------------------


def test_the_counters_table_expires_old_days(stacks: dict[str, Template]) -> None:
    stacks["PaState"].has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "TableName": "pa_counters",
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [{"AttributeName": "counter_id", "KeyType": "HASH"}],
            "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
        },
    )


def test_the_http_api_stage_is_throttled(stacks: dict[str, Template]) -> None:
    template = stacks["PaApi"]
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {
            "StageName": "$default",
            "AutoDeploy": True,
            "DefaultRouteSettings": {"ThrottlingRateLimit": 5, "ThrottlingBurstLimit": 5},
        },
    )
    (route,) = resources(template, "AWS::ApiGatewayV2::Route").values()
    assert route["Properties"]["RouteKey"] == "ANY /{proxy+}"


def test_the_api_secret_is_generated_never_written(stacks: dict[str, Template]) -> None:
    (secret,) = resources(stacks["PaApi"], "AWS::SecretsManager::Secret").values()
    props = secret["Properties"]
    assert "SecretString" not in props
    assert props["GenerateSecretString"] == {"ExcludePunctuation": True, "PasswordLength": 32}
    assert props["Name"] == "pa-review-agent/api-secret"


def _functions(template: Template) -> dict[str, dict[str, Any]]:
    return {
        f["Properties"]["Handler"]: f["Properties"]
        for f in resources(template, "AWS::Lambda::Function").values()
        if f["Properties"].get("Handler", "").startswith("main.")
    }


def _role_actions(template: Template, prefix: str) -> list[str]:
    granted: list[str] = []
    for logical_id, policy in resources(template, "AWS::IAM::Policy").items():
        if logical_id.startswith(prefix):
            for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
                granted += actions(statement)
    return sorted(set(granted))


def test_api_and_runner_are_arm64_zips_from_the_shared_bundle(
    stacks: dict[str, Template],
) -> None:
    functions = _functions(stacks["PaApi"])
    assert set(functions) == {"main.api_handler", "main.runner_handler"}
    for props in functions.values():
        assert props.get("PackageType", "Zip") == "Zip"
        assert (props["Runtime"], props["Architectures"]) == ("python3.12", ["arm64"])
    api, runner = functions["main.api_handler"], functions["main.runner_handler"]
    assert api["Timeout"] == 29 and runner["Timeout"] == 300
    env = api["Environment"]["Variables"]
    assert env["PA_DAILY_CASE_CAP"] == "200" and env["PA_LLM_MODE"] == "live"
    assert env["PA_RETRIEVER"] == "bedrock_kb" and env["PA_GUARDRAILS"] == "bedrock"


def test_the_runner_has_no_automatic_retries(stacks: dict[str, Template]) -> None:
    stacks["PaApi"].has_resource_properties(
        "AWS::Lambda::EventInvokeConfig",
        {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 900},
    )


def test_api_and_runner_roles_are_least_privilege(stacks: dict[str, Template]) -> None:
    template = stacks["PaApi"]
    assert _role_actions(template, "RunnerFunction") == [
        "bedrock-agentcore:InvokeAgentRuntime",
        "bedrock-agentcore:StopRuntimeSession",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
    ]
    api = _role_actions(template, "ApiFunction")
    assert {
        "bedrock:ApplyGuardrail",
        "bedrock:InvokeModel",
        "bedrock:Retrieve",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:Query",
        "dynamodb:UpdateItem",
        "lambda:InvokeFunction",
        "secretsmanager:GetSecretValue",
    } <= set(api)
    assert not [a for a in api if a.startswith(("dynamodb:Delete", "dynamodb:Scan", "s3:"))]


def test_the_console_runs_stock_images_with_its_code_from_s3(stacks: dict[str, Template]) -> None:
    template = stacks["PaUi"]
    (task,) = resources(template, "AWS::ECS::TaskDefinition").values()
    props = task["Properties"]
    assert (props["Cpu"], props["Memory"]) == ("512", "1024")
    assert props["RuntimePlatform"]["CpuArchitecture"] == "ARM64"
    containers = {c["Name"]: c for c in props["ContainerDefinitions"]}
    assert set(containers) == {"Main", "Fetch"}
    assert containers["Fetch"]["Image"] == "public.ecr.aws/aws-cli/aws-cli:2.32.0"
    assert containers["Main"]["Image"] == (
        "public.ecr.aws/docker/library/python:3.12.12-slim-bookworm"
    )
    assert containers["Fetch"]["Essential"] is False
    assert containers["Main"]["DependsOn"] == [{"Condition": "SUCCESS", "ContainerName": "Fetch"}]
    (port,) = containers["Main"]["PortMappings"]
    assert (port["ContainerPort"], port["Name"]) == (8501, "streamlit")
    # Started from ui/, so Streamlit finds ui/.streamlit/config.toml (the console's theme).
    command = containers["Main"]["Command"][0]
    assert "cd ui && PYTHONPATH=/app/site exec python -m streamlit run app.py" in command
    # Outside a site-packages folder Streamlit enters development mode and rejects
    # --server.port: the crash behind the first two console deploys.
    assert "--global.developmentMode false" in containers["Main"]["Command"][0]
    # The task role reads the console zip and nothing else (not the whole assets bucket).
    assert _role_actions(template, "TaskTaskRole") == ["s3:GetObject"]
    task_policy = next(
        p
        for k, p in resources(template, "AWS::IAM::Policy").items()
        if k.startswith("TaskTaskRole")
    )
    (statement,) = task_policy["Properties"]["PolicyDocument"]["Statement"]
    assert ".zip" in json.dumps(statement["Resource"])
    (logs_group,) = resources(template, "AWS::Logs::LogGroup").values()
    assert logs_group["DeletionPolicy"] == "Retain"  # a failed deploy keeps its logs


def test_no_stack_builds_or_pushes_an_image(stacks: dict[str, Template], tmp_path: Path) -> None:
    """Images are pulled from ECR Public as published; no Docker build, no ECR push."""
    for name, template in stacks.items():
        body = json.dumps(template.to_json())
        assert "ContainerAssetPublishing" not in body and ".dkr.ecr." not in body, name


def test_express_mode_serves_the_console_behind_its_health_check(
    stacks: dict[str, Template],
) -> None:
    template = stacks["PaUi"]
    (service,) = resources(template, "AWS::ECS::ExpressGatewayService").values()
    props = service["Properties"]
    assert props["ServiceName"] == "pa-review-console"
    assert props["HealthCheckPath"] == "/_stcore/health"
    assert props["ScalingTarget"] == {"MaxTaskCount": 1, "MinTaskCount": 1}
    assert "TaskDefinitionArn" in props and "PrimaryContainer" not in props
    assert "NetworkConfiguration" not in props  # the default VPC unless uiSubnetIds is set
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": Match.object_like(
                {"Statement": [Match.object_like({"Principal": {"Service": "ecs.amazonaws.com"}})]}
            ),
            "ManagedPolicyArns": [
                Match.object_like(
                    {
                        "Fn::Join": Match.array_with(
                            [
                                Match.array_with(
                                    [
                                        ":iam::aws:policy/service-role/"
                                        "AmazonECSInfrastructureRoleforExpressGatewayServices"
                                    ]
                                )
                            ]
                        )
                    }
                )
            ],
        },
    )


def test_ui_subnets_come_from_context(case_warehouse_dir: Path, tmp_path: Path) -> None:
    app = App(outdir=str(tmp_path / "cdk.out"))
    built = build_app(
        app,
        env=ENV,
        budget_email=EMAIL,
        policy_mode="LOG_ONLY",
        warehouse_dir=case_warehouse_dir,
        bundle_dir=fake_bundle(tmp_path / "bundle"),
        ui_bundle_dir=fake_bundle(tmp_path / "ui_bundle"),
        ui_subnet_ids=["subnet-aaa", "subnet-bbb"],
    )
    Template.from_stack(built["PaUi"]).has_resource_properties(
        "AWS::ECS::ExpressGatewayService",
        {"NetworkConfiguration": {"Subnets": ["subnet-aaa", "subnet-bbb"]}},
    )


def test_ui_bundle_carries_the_console_demo_cases_and_linux_wheels(tmp_path: Path) -> None:
    from ui_bundle import build_ui_bundle, demo_case_ids

    commands: list[list[str]] = []

    def run(command: Sequence[str]) -> None:
        commands.append(list(command))
        if command[:3] == ["uv", "pip", "install"]:
            target = Path(command[command.index("--target") + 1])
            (target / "streamlit").mkdir(parents=True)
            (target / "streamlit" / "__init__.py").write_text("")

    bundle = build_ui_bundle(tmp_path / "ui_bundle", run=run)
    export, install = commands
    assert export[export.index("--only-group") + 1] == "ui" and "--frozen" in export
    assert install[install.index("--python-platform") + 1] == "aarch64-manylinux_2_28"
    assert (bundle / "site" / "streamlit" / "__init__.py").exists()
    assert (bundle / "ui" / "app.py").exists() and (bundle / "ui" / "screens" / "case.py").exists()
    ids = demo_case_ids()
    assert len(ids) == 6 and "O-P1-01" in ids
    for case_id in ids:
        assert (bundle / "ui" / "demo" / "cases" / case_id / "request_bundle.json").exists()
    assert (bundle / "ui" / "demo" / "resubmissions" / "O-P1-01.json").exists()
    assert not list(bundle.rglob("__pycache__"))


def test_the_console_imports_nothing_from_pa_agent() -> None:
    """The console talks to the API over HTTP only; it ships without the pa_agent package."""
    for path in (REPO_ROOT / "ui").rglob("*.py"):
        assert "pa_agent" not in path.read_text(encoding="utf-8"), path


def test_express_mode_can_look_up_internet_gateways_before_the_service_starts(
    stacks: dict[str, Template],
) -> None:
    """The managed policy lacks ec2:DescribeInternetGateways; the first deploy failed on it."""
    template = stacks["PaUi"]
    policies = {
        logical_id: policy
        for logical_id, policy in resources(template, "AWS::IAM::Policy").items()
        if logical_id.startswith("ExpressInternetGatewayLookup")
    }
    ((policy_id, policy),) = policies.items()
    (statement,) = policy["Properties"]["PolicyDocument"]["Statement"]
    assert actions(statement) == ["ec2:DescribeInternetGateways"]
    assert json.dumps(policy["Properties"]["Roles"]).count("ExpressInfrastructureRole") == 1
    (service,) = resources(template, "AWS::ECS::ExpressGatewayService").values()
    assert policy_id in service["DependsOn"]


# --- PaCi: the nightly live eval's role (Phase 7) ----------------------------------------------


def test_only_this_repos_main_branch_can_assume_the_nightly_role(
    stacks: dict[str, Template],
) -> None:
    template = stacks["PaCi"]
    [provider] = resources(template, "AWS::IAM::OIDCProvider").values()
    assert provider["Properties"]["Url"] == "https://token.actions.githubusercontent.com"
    assert provider["Properties"]["ClientIdList"] == ["sts.amazonaws.com"]
    [role] = resources(template, "AWS::IAM::Role").values()
    assert role["Properties"]["MaxSessionDuration"] == 3600
    [trust] = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert trust["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            # GitHub's immutable subject: owner and repository with their numeric ids. The
            # name-only form ("repo:omvyas77/pa-review-agent:...") made STS refuse the token.
            "token.actions.githubusercontent.com:sub": (
                "repo:omvyas77@130580363/pa-review-agent@1465839864:ref:refs/heads/main"
            ),
        }
    }


def test_the_nightly_role_can_only_call_one_model_and_read_the_eval_bucket(
    stacks: dict[str, Template],
) -> None:
    granted = statements(stacks["PaCi"])
    every_action = sorted({a for st in granted for a in actions(st)})
    assert all(a.startswith(("bedrock:InvokeModel", "s3:Get", "s3:List")) for a in every_action)
    assert not any(
        a.startswith(("s3:Put", "s3:Delete", "dynamodb:", "bedrock-agentcore:"))
        for a in every_action
    )
    [invoke] = [st for st in granted if st.get("Sid") == "InvokeNightlyModel"]
    assert actions(invoke) == ["bedrock:InvokeModel"]
    text = json.dumps(invoke["Resource"])
    assert AGENT_MODEL_ID in text and text.count("arn:aws:bedrock") == 2


def test_an_existing_github_provider_is_reused(case_warehouse_dir: Path, tmp_path: Path) -> None:
    app = App(outdir=str(tmp_path / "cdk.out"))
    arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com"
    built = build_app(
        app,
        env=ENV,
        budget_email=EMAIL,
        policy_mode="LOG_ONLY",
        warehouse_dir=case_warehouse_dir,
        bundle_dir=fake_bundle(tmp_path / "bundle"),
        ui_bundle_dir=fake_bundle(tmp_path / "ui_bundle"),
        github_oidc_provider_arn=arn,
    )
    template = Template.from_stack(built["PaCi"])
    assert resources(template, "AWS::IAM::OIDCProvider") == {}
    [role] = resources(template, "AWS::IAM::Role").values()
    principal = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"]
    assert principal == {"Federated": arn}
