"""Phase 6 acceptance against the deployed API (owner only, after cdk deploy).

    uv run python scripts/verify_live.py --profile pa-deploy

Reads the API URL, the console URL and the table names from the stack outputs, and the shared
secret from Secrets Manager (kept in memory, never printed). Then:

1. three flows through the live API (approve; pend, resubmit, approve; route, then deny),
   each checked against pa_audit read directly from DynamoDB;
2. the secret is required on every route;
3. a burst of 40 requests meets the stage throttle (429s, no 5xx);
4. the daily cap: today's counter is set to the cap, one submit must get 429 and create no
   case, then the counter is put back;
5. the console answers on its health check.

Cost: four live agent runs on Claude Haiku 4.5, about $0.10 in all. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from boto3.dynamodb.conditions import Key

from pa_agent.limits import CASES
from pa_agent.runtime.deployed import (
    Check,
    StackNotDeployed,
    case_ids,
    owner_session,
    report,
    stack_outputs,
)
from pa_agent.runtime.live_checks import (
    LiveApi,
    check_daily_cap,
    check_secret_required,
    check_throttling,
    flow_approve,
    flow_pend_resubmit_approve,
    flow_route_then_deny,
)

REGION = "us-east-2"
SECRET_NAME = "pa-review-agent/api-secret"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    cloudformation = session.client("cloudformation")
    api_url = stack_outputs(cloudformation, "PaApi")["ApiUrl"].rstrip("/")
    console_url = stack_outputs(cloudformation, "PaUi")["ConsoleUrl"]
    state = stack_outputs(cloudformation, "PaState")
    secret = session.client("secretsmanager").get_secret_value(SecretId=SECRET_NAME)["SecretString"]
    dynamodb = session.resource("dynamodb")
    audit_table = dynamodb.Table(state["AuditTable"])
    cases_table = dynamodb.Table(state["CasesTable"])
    counters = dynamodb.Table(state["CountersTable"])

    def audit(case_id: str) -> list[str]:
        items: list[dict[str, Any]] = audit_table.query(
            KeyConditionExpression=Key("case_id").eq(case_id), ConsistentRead=True
        )["Items"]
        return [str(item["event_type"]) for item in items]

    def set_used(count: int | None) -> int | None:
        """Write today's case count (the key and expiry DynamoDailyCounter uses)."""
        today = datetime.now(UTC).date()
        key = {"counter_id": f"{CASES}#{today.isoformat()}"}
        old = counters.get_item(Key=key, ConsistentRead=True).get("Item")
        if count is None:
            counters.delete_item(Key=key)
        else:
            expires = datetime.combine(today + timedelta(days=2), datetime.min.time(), UTC)
            counters.put_item(Item={**key, "count": count, "expires_at": int(expires.timestamp())})
        return None if old is None else int(old["count"])

    client = httpx.Client(base_url=api_url, timeout=30.0)
    api = LiveApi(client, secret)
    checks: list[Check] = [check_secret_required(client)]
    for flow in (flow_approve, flow_pend_resubmit_approve, flow_route_then_deny):
        print(f"Running {flow.__name__} against {api_url} ...", flush=True)
        checks.append(flow(api, audit))
    checks.append(check_throttling(lambda: api.call("GET", "/metrics/latest").status_code))
    checks.append(check_daily_cap(api, set_used, count_cases=lambda: len(case_ids(cases_table))))
    health = httpx.get(f"{console_url.rstrip('/')}/_stcore/health", timeout=30.0)
    checks.append(
        Check(
            name="Console health check",
            ok=health.status_code == 200,
            detail=f"{console_url} -> HTTP {health.status_code}",
        )
    )
    print(report(checks))
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StackNotDeployed as error:
        sys.exit(str(error))  # the message on stderr, exit status 1, no traceback
