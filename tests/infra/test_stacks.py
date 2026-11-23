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
        "PaObservability",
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
    assert set(tables) == {"pa_cases", "pa_audit"}
    for props in tables.values():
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


def test_an_oversized_bundle_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundle_module, "MAX_UNZIPPED_MB", 0)
    with pytest.raises(RuntimeError, match="250 MB"):
        build_bundle(tmp_path / "bundle", run=lambda command: None)


def test_bundle_main_exposes_both_lambda_handlers(tmp_path: Path) -> None:
    """``main.py`` puts ``src`` on the path and re-exports the handlers Lambda calls."""
    (tmp_path / "main.py").write_text((REPO_ROOT / "infra" / "bundle_main.py").read_text())
    (tmp_path / "src").symlink_to(REPO_ROOT / "src")
    probe = "import main; print(main.tools_handler.__name__, main.record_handler.__name__)"
    out = subprocess.run(
        [sys.executable, "-c", probe], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == ["tools_handler", "record_handler"]


def test_the_deployed_code_paths_never_import_pyarrow() -> None:
    probe = (
        "import sys; import pa_agent.runtime.tool_lambdas, pa_agent.runtime.agentcore_app, "
        "pa_agent.agent.factory, pa_agent.tools.gateway; print('pyarrow' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_ui_and_report_libraries_are_not_runtime_dependencies() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = " ".join(project["project"]["dependencies"])
    for library in ("streamlit", "plotly", "matplotlib", "pandas"):
        assert library not in runtime
    groups = project["dependency-groups"]
    assert {"streamlit", "plotly"} <= {d.split(">")[0] for d in groups["ui"]}
    assert set(project["tool"]["uv"]["default-groups"]) == {"dev", "infra", "ui", "reports"}
