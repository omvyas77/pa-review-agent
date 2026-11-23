"""Checks against the deployed stacks: Knowledge Base ingestion and the Phase 5 smoke test.

The owner runs these after ``cdk deploy`` with the ``pa-deploy`` sign-in
(``scripts/kb_sync.py``, ``scripts/smoke_test.py``). The logic lives here, with injected
clients, so it is type-checked and unit-tested like the rest of the package.

The smoke test (BUILD_PLAN Phase 5, task 9):

1. three recorded cases (approve, pend, route) through the deployed agent, each compared with
   its label, its ``pa_cases`` item and its ``DECISION_RECORDED`` audit event;
2. a direct ``record_decision`` call through the Gateway that breaks the rule (APPROVE with an
   unmet criterion and an unverified fact). What must happen depends on the Policy mode:

   * ``LOG_ONLY``: Cedar only logs, so the call reaches the ``record`` Lambda, whose code guard
     refuses it and writes ``POLICY_BLOCKED``;
   * ``ENFORCE``: Cedar refuses it at the Gateway, so the Lambda never runs and *no* audit event
     exists for that case. That absence is the proof that enforcement happened before the code.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.runtime.contract import InvocationRequest, InvocationResult
from pa_agent.tools.backend import RecordDecisionArgs, RecordResult

# One case per outcome; each has recorded replays and passes locally.
SMOKE_CASES = {"C-A2-01": "approve", "O-P1-01": "pend", "O-R1-01": "route"}
EXPECTED_TOOLS = 8  # seven read tools + record_decision


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    ok: bool
    detail: str = ""


def stack_outputs(cloudformation: Any, stack_name: str) -> dict[str, str]:
    """A stack's CloudFormation outputs as ``{OutputKey: OutputValue}``."""
    (stack,) = cloudformation.describe_stacks(StackName=stack_name)["Stacks"]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def owner_session(
    profile: str | None,
    region: str,
    run: Callable[..., Any] = subprocess.run,
) -> Any:
    """A boto3 session for the owner's ``aws login`` profile (``pa-deploy``).

    botocore can read ``aws login`` credentials only with the optional ``awscrt`` package
    (``botocore[crt]``), which this project doesn't install. The AWS CLI reads them itself, so
    without ``awscrt`` the short-lived keys come from ``aws configure export-credentials``. They
    stay in this process's memory: never printed, logged or written to disk.
    """
    import boto3
    from botocore.exceptions import MissingDependencyException

    session = boto3.Session(profile_name=profile, region_name=region)
    try:
        session.get_credentials()
        return session
    except MissingDependencyException:
        if not profile:
            raise
    command = [
        "aws",
        "configure",
        "export-credentials",
        "--profile",
        profile,
        "--format",
        "process",
    ]
    result = run(command, check=True, capture_output=True, text=True)
    keys = json.loads(result.stdout)
    return boto3.Session(
        aws_access_key_id=keys["AccessKeyId"],
        aws_secret_access_key=keys["SecretAccessKey"],
        aws_session_token=keys.get("SessionToken"),
        region_name=region,
    )


# --- Knowledge Base ingestion -----------------------------------------------------------------


def sync_knowledge_base(
    agent: Any,
    knowledge_base_id: str,
    data_source_id: str,
    sleep: Callable[[float], None] = time.sleep,
    poll_s: float = 5.0,
    max_polls: int = 120,
) -> dict[str, Any]:
    """Run one ingestion job to completion and return its statistics; raise if it fails."""
    job = agent.start_ingestion_job(
        knowledgeBaseId=knowledge_base_id,
        dataSourceId=data_source_id,
        description="NCD policy text for the PA review agent",
    )["ingestionJob"]
    for _ in range(max_polls):
        if job["status"] not in ("STARTING", "IN_PROGRESS"):
            break
        sleep(poll_s)
        job = agent.get_ingestion_job(
            knowledgeBaseId=knowledge_base_id,
            dataSourceId=data_source_id,
            ingestionJobId=job["ingestionJobId"],
        )["ingestionJob"]
    if job["status"] != "COMPLETE":
        reasons = "; ".join(job.get("failureReasons", [])) or job["status"]
        raise RuntimeError(f"ingestion job {job['ingestionJobId']} did not complete: {reasons}")
    statistics: dict[str, Any] = job.get("statistics", {})
    return statistics


# --- smoke test -------------------------------------------------------------------------------


def invoke_case(
    agentcore: Any, runtime_arn: str, request: InvocationRequest, session_id: str
) -> InvocationResult:
    """One case through ``InvokeAgentRuntime`` (session ids must be at least 33 characters)."""
    response = agentcore.invoke_agent_runtime(
        agentRuntimeArn=runtime_arn,
        runtimeSessionId=session_id,
        payload=request.model_dump_json().encode("utf-8"),
        contentType="application/json",
        accept="application/json",
    )
    body = response["response"]
    raw = body.read() if hasattr(body, "read") else body
    return InvocationResult.model_validate_json(raw)


def check_case(
    label_name: str,
    result: InvocationResult,
    label: Mapping[str, Any],
    case_item: Mapping[str, Any] | None,
    events: list[Mapping[str, Any]],
) -> Check:
    problems: list[str] = []
    if result.outcome != label["expected_outcome"]:
        problems.append(f"outcome {result.outcome}, label {label['expected_outcome']}")
    if result.reason_codes != sorted(label["expected_reason_codes"]):
        problems.append(f"reason codes {result.reason_codes}")
    if result.errors:
        problems.append(f"errors {[e.kind for e in result.errors]}")
    if case_item is None or case_item.get("status") != result.status:
        problems.append(f"pa_cases status {None if case_item is None else case_item.get('status')}")
    recorded = [e for e in events if e.get("event_type") == "DECISION_RECORDED"]
    if not recorded or recorded[-1].get("event_id") != result.audit_event_id:
        problems.append("no matching DECISION_RECORDED audit event")
    detail = "; ".join(problems) or (
        f"{result.outcome} {result.reason_codes}, {result.latency_ms / 1000:.1f} s, "
        f"${result.cost_usd:.4f}, {result.tool_calls} tool calls"
    )
    return Check(name=f"{label_name}: {result.case_id}", ok=not problems, detail=detail)


def violation_args(case_id: str) -> RecordDecisionArgs:
    """The call Policy must block: APPROVE with an unmet criterion and an unverified fact."""
    return RecordDecisionArgs(
        case_id=case_id,
        policy_id="NCD-240.4",
        decision="APPROVE",
        all_criteria_met=False,
        unverified_facts=1,
        reason_codes=[],
        summary="smoke test: this call must be refused",
        prompt_version="smoke",
    )


def check_violation(mode: str, result: RecordResult, events: list[Mapping[str, Any]]) -> Check:
    name = f"Policy ({mode}) blocks APPROVE with unmet criteria"
    if result.ok:
        return Check(name=name, ok=False, detail="the violating call was RECORDED")
    types = [e.get("event_type") for e in events]
    if mode == "ENFORCE":
        ok = not events
        detail = (
            "refused at the Gateway; the Lambda never ran (no audit event)"
            if ok
            else f"refused, but the Lambda ran ({types}): Cedar is not enforcing"
        )
    else:
        ok = "POLICY_BLOCKED" in types
        detail = (
            "Gateway let it through (log-only); the code guard refused it (POLICY_BLOCKED)"
            if ok
            else f"refused, but no POLICY_BLOCKED event ({types}); error: {result.error}"
        )
    return Check(name=name, ok=ok, detail=detail)


def check_tools(names: list[str]) -> Check:
    ok = len(names) == EXPECTED_TOOLS and "record___record_decision" in names
    return Check(name="Gateway lists the tools", ok=ok, detail=", ".join(names))


def report(checks: list[Check]) -> str:
    lines = [f"{'PASS' if c.ok else 'FAIL'}  {c.name}: {c.detail}" for c in checks]
    passed = sum(c.ok for c in checks)
    lines.append(f"\n{passed}/{len(checks)} checks passed")
    return "\n".join(lines)


def to_json(value: object) -> str:
    return json.dumps(value, default=str, indent=2)
