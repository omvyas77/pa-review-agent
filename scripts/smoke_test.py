"""Phase 5 smoke test against the deployed stacks (owner only, after cdk deploy and kb_sync).

    uv run python scripts/smoke_test.py --profile pa-deploy

1. Lists the Gateway's tools (signed with your credentials).
2. Runs three recorded cases (approve C-A2-01, pend O-P1-01, route O-R1-01) through the
   deployed agent with InvokeAgentRuntime and checks each against its label, pa_cases and
   pa_audit.
3. Calls record_decision directly through the Gateway with APPROVE and unmet criteria. In
   LOG_ONLY mode the code guard must refuse it (POLICY_BLOCKED); in ENFORCE mode Cedar must
   refuse it before the Lambda runs (no audit event). The mode is read from the PaAgent stack.

Cost: three live agent runs on Claude Haiku 4.5, about $0.02 each, plus guardrail and
retrieval calls (under $0.01). Exits 1 if any check fails.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime

import httpx
from boto3.dynamodb.conditions import Key
from botocore.config import Config

from pa_agent.runtime.contract import InvocationRequest
from pa_agent.runtime.deployed import (
    SMOKE_CASES,
    Check,
    StackNotDeployed,
    check_case,
    check_tools,
    check_violation,
    invoke_case,
    owner_session,
    report,
    stack_outputs,
    violation_args,
)
from pa_agent.runtime.local_runner import load_case
from pa_agent.tools.gateway import GatewayToolBackend, sigv4_signer

REGION = "us-east-2"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    cloudformation = session.client("cloudformation")
    agent_out = stack_outputs(cloudformation, "PaAgent")
    state_out = stack_outputs(cloudformation, "PaState")
    mode = agent_out["PolicyMode"]
    dynamodb = session.resource("dynamodb")
    cases = dynamodb.Table(state_out["CasesTable"])
    audit = dynamodb.Table(state_out["AuditTable"])

    def events(case_id: str) -> list[dict[str, object]]:
        items: list[dict[str, object]] = audit.query(
            KeyConditionExpression=Key("case_id").eq(case_id), ConsistentRead=True
        )["Items"]
        return items

    gateway = GatewayToolBackend(
        agent_out["GatewayUrl"],
        httpx.Client(),
        sigv4_signer(session.get_credentials, REGION),
    )
    checks: list[Check] = [check_tools(gateway.list_tools())]

    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    agentcore = session.client("bedrock-agentcore", config=Config(read_timeout=180))
    total_cost = 0.0
    for case, label_name in SMOKE_CASES.items():
        request_bundle, label = load_case(case)
        request = InvocationRequest(case_id=f"smoke-{case}-{stamp}", request_bundle=request_bundle)
        print(f"Running {case} ({label_name}) through the deployed agent...", flush=True)
        result = invoke_case(
            agentcore, agent_out["RuntimeArn"], request, f"smoke-{uuid.uuid4().hex}"
        )
        total_cost += result.cost_usd
        item = cases.get_item(Key={"case_id": request.case_id}, ConsistentRead=True).get("Item")
        checks.append(check_case(label_name, result, label, item, events(request.case_id)))

    violation_case = f"smoke-violation-{stamp}"
    refused = gateway.record_decision(violation_args(violation_case))
    checks.append(check_violation(mode, refused, events(violation_case)))

    print(report(checks))
    print(f"Model cost of the three runs: ${total_cost:.4f}")
    print(json.dumps({"policy_mode": mode, "gateway_error": refused.error}, indent=2))
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StackNotDeployed as error:
        sys.exit(str(error))  # the message on stderr, exit status 1, no traceback
