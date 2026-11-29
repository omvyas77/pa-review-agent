"""The Phase 6 acceptance checks, run offline against the local app with recorded replays.

``scripts/verify_live.py`` runs exactly these functions against the deployed API; here the
API is the in-memory app and the agent replays its recordings, so a broken check is caught
before it meets AWS.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from pa_agent.api.app import ApiServices, create_app
from pa_agent.api.local import LocalAgent
from pa_agent.config import Settings
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import CaseStatus
from pa_agent.limits import CASES, MemoryDailyCounter
from pa_agent.runtime.deployed import clear_cases
from pa_agent.runtime.live_checks import (
    LiveApi,
    check_daily_cap,
    check_secret_required,
    check_throttling,
    flow_approve,
    flow_pend_resubmit_approve,
    flow_route_then_deny,
    wait_for_decision,
)
from tests.aws_fakes import create_tables
from tests.unit.test_api import SECRET, make_services


@pytest.fixture
def local(case_warehouse: Warehouse) -> tuple[LiveApi, ApiServices, TestClient]:
    services = make_services(case_warehouse)
    agent = LocalAgent(services.cases, case_warehouse, Settings(pa_llm_mode="replay"), "replay")
    services.dispatcher.invoke = agent  # type: ignore[attr-defined]
    client = TestClient(create_app(services))
    return LiveApi(client, SECRET), services, client


def _audit(services: ApiServices) -> Any:
    return lambda case_id: [e.event_type for e in services.cases.audit(case_id)]


@pytest.mark.parametrize("flow", [flow_approve, flow_pend_resubmit_approve, flow_route_then_deny])
def test_each_acceptance_flow_passes_on_replays(
    local: tuple[LiveApi, ApiServices, TestClient], flow: Any
) -> None:
    api, services, _ = local
    check = flow(api, _audit(services), sleep=lambda _: None)
    assert check.ok, check.detail


def test_a_flow_fails_loudly_when_the_outcome_is_wrong(case_warehouse: Warehouse) -> None:
    from tests.unit.test_api import scripted

    services = make_services(case_warehouse, scripted(("ROUTE_TO_CLINICIAN", "ROUTED", ["X"])))
    check = flow_approve(LiveApi(TestClient(create_app(services)), SECRET))
    assert not check.ok and "status ROUTED" in check.detail


def test_waiting_stops_at_the_deadline(local: tuple[LiveApi, ApiServices, TestClient]) -> None:
    api, services, _ = local
    services.dispatcher.invoke = None  # type: ignore[attr-defined]  # nothing runs the case
    case_id = api.submit("C-A2-01")
    ticks = iter(range(0, 1000, 60))
    case = wait_for_decision(
        api, case_id, timeout_s=120, sleep=lambda _: None, clock=lambda: next(ticks)
    )
    assert case["status"] == "RECEIVED"


def test_the_secret_check(local: tuple[LiveApi, ApiServices, TestClient]) -> None:
    _, _, client = local
    assert check_secret_required(client).ok


def test_the_throttle_check_needs_429s_and_no_5xx() -> None:
    codes = iter([200] * 10 + [429] * 30)
    assert check_throttling(lambda: next(codes), workers=1).ok
    assert not check_throttling(lambda: 200, requests=5, workers=1).ok
    flaky = iter([429, 502])
    assert not check_throttling(lambda: next(flaky), requests=2, workers=1).ok


def test_the_cap_check_sets_and_restores_the_counter(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, invoke=None, case_cap=200)
    counter = services.counter
    assert isinstance(counter, MemoryDailyCounter)
    api = LiveApi(TestClient(create_app(services)), SECRET)
    writes: list[int | None] = []

    def set_used(count: int | None) -> int | None:
        writes.append(count)
        key = f"{CASES}#{counter._today().isoformat()}"
        previous = counter._counts.get(key)
        if count is None:
            counter._counts.pop(key, None)
        else:
            counter._counts[key] = count
        return previous

    every = list(CaseStatus)
    api.submit("C-A2-01")  # one case exists before the check
    check = check_daily_cap(
        api, set_used, count_cases=lambda: len(services.cases.list_cases(every, 50))
    )
    assert check.ok, check.detail
    assert len(services.cases.list_cases(every, 50)) == 1  # nothing was created at the cap
    assert writes == [200, 1] and counter.used(CASES) == 1  # put back to its earlier value


@pytest.fixture
def cases_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-2",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        cases, _ = create_tables(boto3.resource("dynamodb", region_name="us-east-2"))
        for n in range(30):
            cases.put_item(Item={"case_id": f"case-{n:02d}", "status": "ROUTED"})
        yield cases


def test_demo_reset_deletes_cases_only_after_confirmation(cases_table: Any) -> None:
    asked: list[int] = []
    assert clear_cases(cases_table, lambda n: asked.append(n) or False) == 0
    assert asked == [30] and cases_table.scan()["Count"] == 30
    assert clear_cases(cases_table, lambda n: True) == 30
    assert cases_table.scan()["Count"] == 0


class FakeCloudFormation:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def describe_stacks(self, StackName: str) -> dict[str, Any]:  # noqa: N803 (boto3 name)
        if self.error is not None:
            raise self.error
        return {"Stacks": [{"Outputs": [{"OutputKey": "ApiUrl", "OutputValue": "https://x/"}]}]}


def test_a_missing_stack_says_how_to_deploy_it() -> None:
    from botocore.exceptions import ClientError

    from pa_agent.runtime.deployed import StackNotDeployed, stack_outputs

    assert stack_outputs(FakeCloudFormation(), "PaApi") == {"ApiUrl": "https://x/"}
    missing = ClientError(
        {"Error": {"Code": "ValidationError", "Message": "Stack with id PaApi does not exist"}},
        "DescribeStacks",
    )
    with pytest.raises(StackNotDeployed, match="PaApi is not deployed.*section 6"):
        stack_outputs(FakeCloudFormation(missing), "PaApi")
    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DescribeStacks")
    with pytest.raises(ClientError):  # any other error is not hidden
        stack_outputs(FakeCloudFormation(denied), "PaApi")
