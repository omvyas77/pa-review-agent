"""The case store and the daily caps: one suite, run against DynamoDB (moto) and memory."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any

import boto3
import pytest
from moto import mock_aws

from pa_agent.cases import (
    REVIEWABLE,
    CaseConflict,
    CaseRecord,
    CaseRepository,
    DynamoCaseRepository,
    MemoryCaseRepository,
    plain,
)
from pa_agent.fhir.pas import CaseStatus
from pa_agent.limits import DailyCounter, DynamoDailyCounter, MemoryDailyCounter
from pa_agent.runtime.tool_lambdas import record_with_guard
from pa_agent.tools.backend import RecordDecisionArgs
from tests.aws_fakes import AtomicTable, create_counters_table, create_tables


@pytest.fixture
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-2",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _clock() -> Any:
    ticks = itertools.count()
    return lambda: f"2026-11-23T10:00:{next(ticks) % 60:02d}.{next(ticks):03d}+00:00"


@pytest.fixture(params=["dynamo", "memory"])
def repo(request: pytest.FixtureRequest, aws_env: None) -> Iterator[CaseRepository]:
    ids = (f"evt-{n:04d}" for n in itertools.count())
    if request.param == "memory":
        yield MemoryCaseRepository(clock=_clock(), new_id=lambda: next(ids))
        return
    with mock_aws():
        cases, audit = create_tables(boto3.resource("dynamodb", region_name="us-east-2"))
        yield DynamoCaseRepository(cases, audit, clock=_clock(), new_id=lambda: next(ids))


def _case(case_id: str = "case-1", created: str = "2026-11-23T09:00:00.000+00:00") -> CaseRecord:
    return CaseRecord(
        case_id=case_id,
        version=1,
        status=CaseStatus.RECEIVED,
        created_at=created,
        updated_at=created,
        patient_id="pt-C-A2-01",
        hcpcs="E0601",
        source_case_id="C-A2-01",
        request_bundle={"resourceType": "Bundle", "entry": [{"n": 1.5}]},
    )


def test_create_get_and_no_duplicate(repo: CaseRepository) -> None:
    repo.create(_case())
    stored = repo.get("case-1")
    assert stored is not None and stored.status is CaseStatus.RECEIVED
    assert stored.request_bundle == {"resourceType": "Bundle", "entry": [{"n": 1.5}]}
    assert repo.get("nope") is None
    with pytest.raises(CaseConflict):
        repo.create(_case())


def test_transitions_are_conditional_on_status_and_version(repo: CaseRepository) -> None:
    repo.create(_case())
    running = repo.transition(
        "case-1", allowed_from={CaseStatus.RECEIVED}, status=CaseStatus.RUNNING, version=1
    )
    assert running.status is CaseStatus.RUNNING
    with pytest.raises(CaseConflict):  # a second runner for the same version
        repo.transition(
            "case-1", allowed_from={CaseStatus.RECEIVED}, status=CaseStatus.RUNNING, version=1
        )
    with pytest.raises(CaseConflict):  # the wrong version
        repo.transition(
            "case-1", allowed_from={CaseStatus.RUNNING}, status=CaseStatus.ROUTED, version=2
        )
    with pytest.raises(CaseConflict):  # a case that doesn't exist
        repo.transition("ghost", allowed_from={CaseStatus.RECEIVED}, status=CaseStatus.RUNNING)
    routed = repo.transition(
        "case-1",
        allowed_from={CaseStatus.RUNNING},
        status=CaseStatus.ROUTED,
        fields={"outcome": "ROUTE_TO_CLINICIAN", "cost_usd": 0.0213, "criteria": {"CPAP-1": "T"}},
        version=1,
    )
    assert routed.outcome == "ROUTE_TO_CLINICIAN" and routed.cost_usd == 0.0213
    assert routed.criteria == {"CPAP-1": "T"} and routed.updated_at > routed.created_at


def test_review_queue_lists_newest_first_by_status(repo: CaseRepository) -> None:
    for n, status in enumerate([CaseStatus.ROUTED, CaseStatus.PENDED, CaseStatus.ROUTED]):
        repo.create(_case(f"case-{n}", created=f"2026-11-23T09:00:0{n}.000+00:00"))
        repo.transition(f"case-{n}", allowed_from={CaseStatus.RECEIVED}, status=status)
    rows = repo.list_cases([CaseStatus.ROUTED, CaseStatus.PENDED], limit=10)
    assert [r.case_id for r in rows] == ["case-2", "case-1", "case-0"]
    assert [r.case_id for r in repo.list_cases([CaseStatus.ROUTED], limit=1)] == ["case-2"]


def test_audit_is_appended_and_read_in_order(repo: CaseRepository) -> None:
    repo.create(_case())
    repo.append_audit("case-1", "system", "SUBMITTED", {"version": 1, "cost": 0.5})
    repo.append_audit("case-1", "clinician:dr-lee", "CLINICIAN_DECISION", {"decision": "DENY"})
    events = repo.audit("case-1")
    assert [e.event_type for e in events] == ["SUBMITTED", "CLINICIAN_DECISION"]
    assert events[0].details == {"version": 1, "cost": 0.5}
    assert events[1].actor == "clinician:dr-lee"


def test_the_record_lambdas_guard_writes_through_either_store(repo: CaseRepository) -> None:
    repo.create(_case())
    repo.transition("case-1", allowed_from={CaseStatus.RECEIVED}, status=CaseStatus.RUNNING)
    args = RecordDecisionArgs(
        case_id="case-1",
        policy_id="NCD-240.4",
        decision="APPROVE",
        all_criteria_met=True,
        unverified_facts=0,
        reason_codes=[],
        summary="- all met",
        prompt_version="v",
    )
    assert record_with_guard(args, repo).ok
    stored = repo.get("case-1")
    assert stored is not None and stored.status is CaseStatus.APPROVED
    assert stored.outcome == "APPROVE" and stored.policy_id == "NCD-240.4"
    denial = args.model_copy(update={"decision": "DENY"})
    refused = record_with_guard(denial, repo)
    assert not refused.ok
    assert [e.event_type for e in repo.audit("case-1")] == ["DECISION_RECORDED", "POLICY_BLOCKED"]


def test_reviewable_statuses_exclude_approved_and_clinician_ones() -> None:
    assert {CaseStatus.ROUTED, CaseStatus.PENDED, CaseStatus.ERROR} == REVIEWABLE


def test_plain_turns_decimals_back_into_numbers() -> None:
    from decimal import Decimal

    assert plain({"a": Decimal("3"), "b": [Decimal("0.25")]}) == {"a": 3, "b": [0.25]}


# --- daily caps -------------------------------------------------------------------------------


@pytest.fixture(params=["dynamo", "memory"])
def counter(request: pytest.FixtureRequest, aws_env: None) -> Iterator[DailyCounter]:
    today = {"day": date(2026, 11, 23)}
    if request.param == "memory":
        yield MemoryDailyCounter(today=lambda: today["day"])
        return
    with mock_aws():
        table = create_counters_table(boto3.resource("dynamodb", region_name="us-east-2"))
        # AtomicTable: moto checks a condition and writes without a lock; DynamoDB doesn't.
        yield DynamoDailyCounter(AtomicTable(table), today=lambda: today["day"])


def test_the_cap_holds_and_refusals_count_nothing(counter: DailyCounter) -> None:
    assert [counter.take("cases", 3) for _ in range(5)] == [True, True, True, False, False]
    assert counter.used("cases") == 3
    assert counter.take("questions", 3)  # each cap has its own count
    assert not counter.take("cases", 0)  # a cap of zero turns the route off


def test_the_cap_holds_under_concurrent_requests(counter: DailyCounter) -> None:
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: counter.take("cases", 25), range(60)))
    assert sum(results) == 25 and counter.used("cases") == 25


def test_a_new_day_starts_a_new_count(aws_env: None) -> None:
    day = {"value": date(2026, 11, 23)}
    with mock_aws():
        table = create_counters_table(boto3.resource("dynamodb", region_name="us-east-2"))
        counter = DynamoDailyCounter(table, today=lambda: day["value"])
        assert counter.take("cases", 1) and not counter.take("cases", 1)
        day["value"] = date(2026, 11, 24)
        assert counter.take("cases", 1)
        item = table.get_item(Key={"counter_id": "cases#2026-11-23"})["Item"]
        assert int(item["expires_at"]) == 1795564800  # 2026-11-25T00:00Z: TTL cleans it up
