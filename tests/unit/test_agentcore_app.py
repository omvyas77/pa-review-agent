"""The AgentCore Runtime entry point: the HTTP contract and the response body (SPEC 13)."""

from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from pa_agent.agent.deps import AgentDeps
from pa_agent.config import Settings
from pa_agent.data.warehouse import Warehouse
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR, ReplayTransport
from pa_agent.runtime.agentcore_app import create_app, make_handler
from pa_agent.runtime.contract import InvocationRequest, InvocationResult
from pa_agent.runtime.local_runner import build_deps, load_case


def replay_deps(case_id: str, warehouse: Warehouse) -> AgentDeps:
    transport = ReplayTransport(DEFAULT_REPLAY_DIR / case_id)
    return build_deps(transport, "haiku", warehouse, Settings(_env_file=None))


def test_ping_reports_healthy() -> None:
    client = TestClient(create_app(lambda request: pytest.fail("no run expected")))
    assert client.get("/ping").json() == {"status": "Healthy"}


def test_a_bad_request_body_is_a_400_not_a_run() -> None:
    client = TestClient(create_app(lambda request: pytest.fail("no run expected")))
    response = client.post("/invocations", content=b'{"case_id": ""}')
    assert response.status_code == 400 and "invalid request" in response.json()["error"]


def test_a_recorded_case_runs_end_to_end_over_http(
    case_warehouse: Warehouse, caplog: pytest.LogCaptureFixture
) -> None:
    request, label = load_case("O-P1-01")
    times = iter([100.0, 108.5])
    handler = make_handler(
        lambda: replay_deps("O-P1-01", case_warehouse), clock=lambda: next(times)
    )
    client = TestClient(create_app(handler))
    with caplog.at_level(logging.INFO, logger="pa_agent.runtime.agentcore_app"):
        response = client.post(
            "/invocations", content=json.dumps({"case_id": "O-P1-01", "request_bundle": request})
        )
    assert response.status_code == 200
    result = InvocationResult.model_validate(response.json())
    assert (result.status, result.outcome) == ("PENDED", label["expected_outcome"])
    assert result.reason_codes == sorted(label["expected_reason_codes"])
    assert result.criteria == label["expected_criteria"]
    assert result.latency_ms == 8500 and result.cost_usd > 0 and result.tool_calls > 0
    assert result.model_id.startswith("global.anthropic.claude-haiku")
    assert result.fact_sheet is not None and result.verification is not None
    assert result.audit_event_id and not result.errors
    (line,) = [r for r in caplog.records if r.getMessage() == "case_finished"]
    fields = line.__dict__["fields"]
    assert fields["outcome"] == "PEND_INFO" and fields["cost_usd"] == result.cost_usd


def test_a_crash_outside_the_graph_still_routes_to_a_clinician() -> None:
    def broken_deps() -> AgentDeps:
        raise RuntimeError("no credentials")

    result = make_handler(broken_deps)(InvocationRequest(case_id="C-9", request_bundle={}))
    assert (result.status, result.outcome, result.reason_codes) == (
        "ERROR",
        "ROUTE_TO_CLINICIAN",
        ["PROCESSING_ERROR"],
    )
    assert result.errors[0].kind == "RuntimeError"
