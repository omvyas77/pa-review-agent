"""The post-deploy checks (KB ingestion, smoke test) against fake AWS clients."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from pa_agent.runtime.contract import InvocationRequest, InvocationResult
from pa_agent.runtime.deployed import (
    check_case,
    check_tools,
    check_violation,
    invoke_case,
    report,
    stack_outputs,
    sync_knowledge_base,
    violation_args,
)
from pa_agent.tools.backend import RecordResult
from pa_agent.tools.gateway import mcp_endpoint
from pa_agent.tools.guard import record_decision_problems

LABEL = {"expected_outcome": "PEND_INFO", "expected_reason_codes": ["OX400"]}


def result(**overrides: Any) -> InvocationResult:
    values: dict[str, Any] = {
        "case_id": "smoke-O-P1-01-1",
        "status": "PENDED",
        "outcome": "PEND_INFO",
        "reason_codes": ["OX400"],
        "criteria": {},
        "all_criteria_met": False,
        "unverified_facts": 0,
        "fact_sheet": None,
        "verification": None,
        "summary": "",
        "provider_letter": "",
        "audit_event_id": "evt-1",
        "model_id": "m",
        "prompt_versions": {},
        "tokens_in": 1,
        "tokens_out": 1,
        "cost_usd": 0.02,
        "latency_ms": 9000,
        "tool_calls": 3,
        "guardrail_interventions": 0,
        "errors": [],
    }
    values.update(overrides)
    return InvocationResult(**values)


class FakeAgent:
    def __init__(self, statuses: list[str]) -> None:
        self.statuses = statuses
        self.calls = 0

    def _job(self) -> dict[str, Any]:
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        return {
            "ingestionJob": {
                "ingestionJobId": "job-1",
                "status": status,
                "statistics": {"numberOfDocumentsScanned": 2},
                "failureReasons": ["bad file"] if status == "FAILED" else [],
            }
        }

    def start_ingestion_job(self, **kwargs: Any) -> dict[str, Any]:
        return self._job()

    def get_ingestion_job(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["ingestionJobId"] == "job-1"
        return self._job()


def test_ingestion_polls_until_complete() -> None:
    naps: list[float] = []
    stats = sync_knowledge_base(
        FakeAgent(["STARTING", "IN_PROGRESS", "COMPLETE"]), "kb", "ds", naps.append
    )
    assert stats == {"numberOfDocumentsScanned": 2} and naps == [5.0, 5.0]


def test_a_failed_ingestion_raises_with_its_reasons() -> None:
    with pytest.raises(RuntimeError, match="bad file"):
        sync_knowledge_base(FakeAgent(["STARTING", "FAILED"]), "kb", "ds", lambda s: None)


def test_stack_outputs_become_a_dict() -> None:
    class Cfn:
        def describe_stacks(self, StackName: str) -> dict[str, Any]:
            return {
                "Stacks": [{"Outputs": [{"OutputKey": "PolicyMode", "OutputValue": "ENFORCE"}]}]
            }

    assert stack_outputs(Cfn(), "PaAgent") == {"PolicyMode": "ENFORCE"}


def test_invoke_case_sends_the_contract_and_reads_the_stream() -> None:
    sent: dict[str, Any] = {}

    class AgentCore:
        def invoke_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
            sent.update(kwargs)
            return {"response": io.BytesIO(result().model_dump_json().encode())}

    request = InvocationRequest(case_id="smoke-1", request_bundle={"resourceType": "Bundle"})
    got = invoke_case(AgentCore(), "arn:runtime", request, "s" * 40)
    assert got == result()
    assert sent["agentRuntimeArn"] == "arn:runtime" and sent["contentType"] == "application/json"
    assert InvocationRequest.model_validate_json(sent["payload"]) == request


def test_a_case_passes_only_when_label_table_and_audit_agree() -> None:
    event = {"event_type": "DECISION_RECORDED", "event_id": "evt-1"}
    assert check_case("pend", result(), LABEL, {"status": "PENDED"}, [event]).ok
    wrong = check_case("pend", result(outcome="APPROVE", reason_codes=[]), LABEL, None, [])
    assert not wrong.ok
    assert "outcome APPROVE" in wrong.detail and "pa_cases status None" in wrong.detail
    assert "no matching DECISION_RECORDED" in wrong.detail


def test_the_violation_call_breaks_the_code_guard_too() -> None:
    assert record_decision_problems(violation_args("smoke-v")) == [
        "APPROVE requires all_criteria_met",
        "APPROVE requires zero unverified facts",
    ]


def test_violation_expectations_depend_on_the_policy_mode() -> None:
    refused = RecordResult(ok=False, error="denied")
    blocked = [{"event_type": "POLICY_BLOCKED"}]
    assert check_violation("LOG_ONLY", refused, blocked).ok
    assert not check_violation("LOG_ONLY", refused, []).ok
    assert check_violation("ENFORCE", refused, []).ok
    assert not check_violation("ENFORCE", refused, blocked).ok  # the Lambda ran: not enforcing
    assert not check_violation("ENFORCE", RecordResult(ok=True, audit_event_id="e"), []).ok


def test_tool_listing_and_report() -> None:
    names = [f"tools___t{i}" for i in range(7)] + ["record___record_decision"]
    assert check_tools(names).ok and not check_tools(names[:-1]).ok
    text = report([check_tools(names), check_tools([])])
    assert text.splitlines()[0].startswith("PASS") and "1/2 checks passed" in text


def test_the_mcp_endpoint_is_derived_from_the_gateway_url() -> None:
    base = "https://gw.gateway.bedrock-agentcore.us-east-2.amazonaws.com"
    assert mcp_endpoint(base) == f"{base}/mcp"
    assert mcp_endpoint(f"{base}/mcp/") == f"{base}/mcp"


def test_owner_session_falls_back_to_the_cli_for_aws_login_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3
    from botocore.exceptions import MissingDependencyException

    from pa_agent.runtime.deployed import owner_session

    made: list[dict[str, Any]] = []

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            made.append(kwargs)

        def get_credentials(self) -> Any:
            if made[-1].get("profile_name"):
                raise MissingDependencyException(msg="needs botocore[crt]")
            return object()

    calls: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> Any:
        calls.append(command)
        keys = {"AccessKeyId": "AKID", "SecretAccessKey": "secret", "SessionToken": "token"}
        return type("Done", (), {"stdout": json.dumps(keys)})()

    monkeypatch.setattr(boto3, "Session", FakeSession)
    owner_session("pa-deploy", "us-east-2", run=run)
    assert calls == [
        ["aws", "configure", "export-credentials", "--profile", "pa-deploy", "--format", "process"]
    ]
    assert made[-1] == {
        "aws_access_key_id": "AKID",
        "aws_secret_access_key": "secret",
        "aws_session_token": "token",
        "region_name": "us-east-2",
    }
