"""The runner: status transitions, the single retry, failures, and no path to a denial."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from hypothesis import given, settings
from hypothesis import strategies as st

from pa_agent.cases import AGENT_STATUSES, CaseRecord, MemoryCaseRepository
from pa_agent.fhir.pas import CaseStatus
from pa_agent.runtime.contract import InvocationRequest, InvocationResult, failure_result
from pa_agent.runtime.runner import (
    AgentContractError,
    AgentCoreInvoker,
    RetryableInvokeError,
    checked_status,
    run_case,
    runner_handler,
)
from pa_agent.tools.backend import RecordDecisionArgs

CASE = "case-1"


def _repo(status: CaseStatus = CaseStatus.RECEIVED, version: int = 1) -> MemoryCaseRepository:
    repo = MemoryCaseRepository()
    repo.create(
        CaseRecord(
            case_id=CASE,
            version=version,
            status=status,
            created_at="2026-11-23T09:00:00.000+00:00",
            updated_at="2026-11-23T09:00:00.000+00:00",
            request_bundle={"resourceType": "Bundle"},
        )
    )
    return repo


def result(outcome: str = "APPROVE", status: str = "APPROVED", codes: list[str] | None = None):
    base = failure_result(CASE, "model-x", RuntimeError("x"), 9000)
    return base.model_copy(
        update={
            "outcome": outcome,
            "status": status,
            "reason_codes": codes or [],
            "errors": [],
            "criteria": {"CPAP-1": "T"},
            "all_criteria_met": outcome == "APPROVE",
            "cost_usd": 0.021,
            "provider_letter": "Dear provider",
        }
    )


class Invoker:
    """Plays back a script of results or exceptions and records every request."""

    def __init__(self, *script: InvocationResult | Exception) -> None:
        self.script = list(script)
        self.requests: list[InvocationRequest] = []

    def __call__(self, request: InvocationRequest) -> InvocationResult:
        self.requests.append(request)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _events(repo: MemoryCaseRepository) -> list[str]:
    return [e.event_type for e in repo.audit(CASE)]


def test_a_run_stores_the_agents_full_result() -> None:
    repo = _repo()
    invoke = Invoker(result())
    stored = run_case(repo, invoke, CASE, 1, sleep=lambda _: None)
    assert stored is not None and stored.status is CaseStatus.APPROVED
    assert stored.criteria == {"CPAP-1": "T"} and stored.provider_letter == "Dear provider"
    assert invoke.requests[0].request_bundle == {"resourceType": "Bundle"}
    assert _events(repo) == ["RUN_STARTED"]


def test_a_stale_or_repeated_event_is_skipped() -> None:
    repo = _repo(status=CaseStatus.RUNNING)
    invoke = Invoker()
    assert run_case(repo, invoke, CASE, 1) is None
    assert run_case(_repo(version=2), invoke, CASE, 1) is None  # an older version's event
    assert invoke.requests == []


def test_throttling_is_retried_once() -> None:
    repo = _repo()
    waits: list[float] = []
    invoke = Invoker(RetryableInvokeError("ThrottlingException"), result())
    stored = run_case(repo, invoke, CASE, 1, sleep=waits.append)
    assert stored is not None and stored.status is CaseStatus.APPROVED
    assert len(invoke.requests) == 2 and waits == [2.0]


def test_two_failures_route_to_a_clinician_with_an_audit_event() -> None:
    repo = _repo()
    invoke = Invoker(RetryableInvokeError("timeout"), RetryableInvokeError("timeout"))
    stored = run_case(repo, invoke, CASE, 1, sleep=lambda _: None)
    assert stored is not None and stored.status is CaseStatus.ERROR
    assert stored.outcome == "ROUTE_TO_CLINICIAN" and stored.reason_codes == ["PROCESSING_ERROR"]
    assert _events(repo) == ["RUN_STARTED", "RUN_FAILED"]


def test_no_retry_once_the_agent_recorded_its_decision() -> None:
    """The first run finished (record_decision wrote it); only the reply timed out."""
    repo = _repo()

    def invoke(request: InvocationRequest) -> InvocationResult:
        repo.record_decision(
            RecordDecisionArgs(
                case_id=CASE,
                decision="PEND_INFO",
                all_criteria_met=False,
                unverified_facts=0,
                reason_codes=["CP100"],
                summary="",
                prompt_version="v",
            ),
            "evt-1",
        )
        raise RetryableInvokeError("timeout")

    stored = run_case(repo, invoke, CASE, 1, sleep=lambda _: pytest.fail("retried"))
    assert stored is not None and stored.status is CaseStatus.PENDED
    assert stored.errors[0]["kind"] == "ReplyLost"


def test_any_other_exception_routes_too() -> None:
    repo = _repo()
    stored = run_case(repo, Invoker(ValueError("bad JSON")), CASE, 1)
    assert stored is not None and stored.status is CaseStatus.ERROR
    assert _events(repo)[-1] == "RUN_FAILED"


def test_a_processing_error_result_is_stored_as_error_and_audited() -> None:
    repo = _repo()
    failed = failure_result(CASE, "model-x", TimeoutError("120 s"), 120000)
    stored = run_case(repo, Invoker(failed), CASE, 1)
    assert stored is not None and stored.status is CaseStatus.ERROR
    assert _events(repo) == ["RUN_STARTED", "RUN_FAILED"]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("DENY", "CLINICIAN_DENIED"),
        ("DENY", "ROUTED"),
        ("APPROVE", "CLINICIAN_APPROVED"),
        ("APPROVE", "PENDED"),  # status that doesn't match the outcome
        ("ROUTE_TO_CLINICIAN", "APPROVED"),
    ],
)
def test_results_outside_the_agent_contract_are_refused(outcome: str, status: str) -> None:
    with pytest.raises(AgentContractError):
        checked_status(result(outcome, status))
    repo = _repo()
    stored = run_case(repo, Invoker(result(outcome, status)), CASE, 1)
    assert stored is not None and stored.status is CaseStatus.ERROR
    assert stored.outcome == "ROUTE_TO_CLINICIAN"


@settings(max_examples=300, deadline=None)
@given(
    outcome=st.sampled_from(["APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN", "DENY", "deny", ""])
    | st.text(max_size=12),
    status=st.sampled_from([s.value for s in CaseStatus]) | st.text(max_size=12),
    codes=st.lists(st.sampled_from(["CP100", "PROCESSING_ERROR", "OX400"]), max_size=2),
)
def test_no_agent_result_can_ever_become_a_denial(
    outcome: str, status: str, codes: list[str]
) -> None:
    """Whatever the agent returns, the runner stores an agent status, never a denial."""
    repo = _repo()
    stored = run_case(repo, Invoker(result(outcome, status, codes)), CASE, 1)
    assert stored is not None
    assert stored.status in AGENT_STATUSES
    assert stored.status is not CaseStatus.CLINICIAN_DENIED
    assert stored.outcome != "DENY"
    if stored.status is CaseStatus.APPROVED:  # only a well-formed APPROVE gets through
        assert outcome == "APPROVE" and status == "APPROVED" and "PROCESSING_ERROR" not in codes


# --- AgentCoreInvoker -------------------------------------------------------------------------


class FakeAgentCore:
    def __init__(self, reply: bytes | Exception, stop_fails: bool = False) -> None:
        self.reply = reply
        self.stop_fails = stop_fails
        self.invocations: list[dict[str, Any]] = []
        self.stopped: list[str] = []

    def invoke_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
        self.invocations.append(kwargs)
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"response": io.BytesIO(self.reply)}

    def stop_runtime_session(self, **kwargs: Any) -> None:
        if self.stop_fails:
            raise RuntimeError("no such session")
        self.stopped.append(kwargs["runtimeSessionId"])


REQUEST = InvocationRequest(case_id=CASE, request_bundle={"resourceType": "Bundle"})


def test_invoker_sends_the_contract_and_stops_the_session() -> None:
    client = FakeAgentCore(result().model_dump_json().encode())
    reply = AgentCoreInvoker(client, "arn:runtime")(REQUEST)
    assert reply.outcome == "APPROVE"
    (call,) = client.invocations
    assert json.loads(call["payload"]) == REQUEST.model_dump()
    assert len(call["runtimeSessionId"]) >= 33 and client.stopped == [call["runtimeSessionId"]]


def test_invoker_marks_throttling_and_timeouts_retryable_and_still_stops() -> None:
    throttled = ClientError({"Error": {"Code": "ThrottlingException"}}, "InvokeAgentRuntime")
    for error in (throttled, ReadTimeoutError(endpoint_url="https://agentcore")):
        client = FakeAgentCore(error, stop_fails=True)
        with pytest.raises(RetryableInvokeError):
            AgentCoreInvoker(client, "arn:runtime")(REQUEST)
    denied = ClientError({"Error": {"Code": "AccessDeniedException"}}, "InvokeAgentRuntime")
    with pytest.raises(ClientError):
        AgentCoreInvoker(FakeAgentCore(denied), "arn:runtime")(REQUEST)


def test_runner_handler_rejects_a_malformed_event() -> None:
    assert runner_handler({"case": "x"}, None) == {"ok": False}
