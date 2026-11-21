"""The eval runner, the cost guard and the report, offline."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from pa_agent.config import Settings, load_models
from pa_agent.evals import report as report_module
from pa_agent.evals.cases import SMOKE_CASES, load_cases, select_cases
from pa_agent.evals.metrics import check_gates, compute_metrics
from pa_agent.evals.report import failures, render, root_cause
from pa_agent.evals.run import (
    Estimate,
    MeteredTransport,
    RateLimiter,
    RetryCountingClient,
    RunContext,
    confirm,
    keep_recording,
    load_results,
    main,
    recorded_case_costs,
    run_cases,
)
from pa_agent.evals.schema import CaseResult, FactResult
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR, StaleReplayError
from pa_agent.policies.loader import default_policies

RECORDED = ["C-A2-01", "C-E1-03", "O-P1-01", "O-R1-01", "X-1-01"]


def context(replay_dir: Path = DEFAULT_REPLAY_DIR, **extra: Any) -> RunContext:
    return RunContext(
        run_id="t",
        approach=extra.pop("approach", "agent"),
        model=extra.pop("model", "haiku"),
        mode=extra.pop("mode", "replay"),
        settings=Settings(_env_file=None),
        policies=default_policies(),
        replay_dir=replay_dir,
        **extra,
    )


# --- case selection --------------------------------------------------------------------------


def test_case_sets() -> None:
    cases = load_cases()
    assert len(cases) == 70
    smoke = [c.case_id for c in select_cases(cases, "smoke", DEFAULT_REPLAY_DIR)]
    assert len(smoke) == 10 and set(smoke) == set(SMOKE_CASES)
    recorded = {c.case_id for c in select_cases(cases, "recorded", DEFAULT_REPLAY_DIR)}
    assert set(RECORDED) <= recorded
    assert len(select_cases(cases, "O-R1,C-A2-01", DEFAULT_REPLAY_DIR)) == 4
    assert len(select_cases(cases, "all", DEFAULT_REPLAY_DIR, limit=3)) == 3
    with pytest.raises(ValueError, match="unknown"):
        select_cases(cases, "C-Z9-01", DEFAULT_REPLAY_DIR)


# --- replay runs -----------------------------------------------------------------------------


def test_replay_run_reaches_every_label_and_passes_the_gates(case_warehouse_dir: Path) -> None:
    cases = select_cases(load_cases(), ",".join(RECORDED), DEFAULT_REPLAY_DIR)
    results, stopped = run_cases(context(), cases, case_warehouse_dir, workers=2)
    assert stopped is None and [r.case_id for r in results] == sorted(RECORDED)
    assert all(r.correct and not r.errors for r in results)
    assert all(r.model_latency_ms > 1000 for r in results)  # recorded Bedrock time
    assert all(c.in_document for r in results for c in r.citations)
    assert all(g.passed for g in check_gates(compute_metrics(results)))


def _copy_case(tmp_path: Path, case_id: str) -> Path:
    replay_dir = tmp_path / "replays"
    shutil.copytree(DEFAULT_REPLAY_DIR / case_id, replay_dir / case_id)
    return replay_dir


def test_a_stale_recording_fails_the_run_loudly(tmp_path: Path, case_warehouse_dir: Path) -> None:
    replay_dir = _copy_case(tmp_path, "C-A2-01")
    first = sorted((replay_dir / "C-A2-01").glob("*.json"))[0]
    record = json.loads(first.read_text())
    record["request_sha256"] = "0" * 64
    first.write_text(json.dumps(record))
    cases = select_cases(load_cases(), "C-A2-01", replay_dir)
    with pytest.raises(StaleReplayError):
        run_cases(context(replay_dir), cases, case_warehouse_dir)


def test_an_unused_recording_fails_the_run(tmp_path: Path, case_warehouse_dir: Path) -> None:
    replay_dir = _copy_case(tmp_path, "C-A2-01")
    last = sorted((replay_dir / "C-A2-01").glob("*.json"))[-1]
    shutil.copy(last, replay_dir / "C-A2-01" / "99-explain_provider_letter.json")
    cases = select_cases(load_cases(), "C-A2-01", replay_dir)
    with pytest.raises(StaleReplayError, match="never used"):
        run_cases(context(replay_dir), cases, case_warehouse_dir)


def test_the_spend_cap_stops_new_cases(case_warehouse_dir: Path) -> None:
    ctx = context(max_usd=0.0)
    ctx.add_spend(0.01)
    cases = select_cases(load_cases(), "C-A2-01", DEFAULT_REPLAY_DIR)
    results, stopped = run_cases(ctx, cases, case_warehouse_dir)
    assert results == [] and stopped is not None and "spend cap" in stopped


# --- cost guard ------------------------------------------------------------------------------


def test_estimate_prices_recorded_tokens_for_the_target_model() -> None:
    haiku = recorded_case_costs(load_models().models["haiku"])
    nova = recorded_case_costs(load_models().models["nova-lite"])
    assert len(haiku) >= 5 and all(0.01 < c < 0.10 for c in haiku)
    assert all(n < h for n, h in zip(nova, haiku, strict=True))  # cheaper model, same tokens


def test_confirm_refuses_over_the_cap_and_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match="exceeds"):
        confirm(Estimate(1.0, 6.0, "test"), 5.0, assume_yes=True)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="--yes"):
        confirm(Estimate(0.01, 0.1, "test"), 5.0, assume_yes=False)
    confirm(Estimate(0.01, 0.1, "test"), 5.0, assume_yes=True)  # seen and accepted


def test_metered_transport_sums_bedrock_latency() -> None:
    class Inner:
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            return {"metrics": {"latencyMs": 1500}}

    metered = MeteredTransport(Inner())
    metered.send("a", {})
    metered.send("b", {})
    assert metered.model_latency_ms == 3000


def test_single_prompt_must_run_live() -> None:
    with pytest.raises(SystemExit):
        main(["--approach", "single_prompt", "--mode", "replay"])


# --- CLI and report --------------------------------------------------------------------------


def test_rules_only_cli_writes_a_run_and_a_report(
    tmp_path: Path, case_warehouse_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "results"
    code = main(
        [
            "--approach",
            "rules_only",
            "--cases",
            "C-A2,O-R1,X-1",
            "--warehouse",
            str(case_warehouse_dir),
            "--out",
            str(out),
            "--run-id",
            "rules-test",
            "--gates",
        ]
    )
    assert code == 0
    run_dir = out / "rules-test"
    results = load_results(run_dir)
    assert len(results) == 10 and all(r.mode == "offline" and r.cost_usd == 0 for r in results)
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["metrics"]["false_approvals"]["hi"] > 0  # the interval is in the JSON
    assert all(g["passed"] for g in summary["gates"])

    monkeypatch.setattr(report_module, "FAILURE_NOTES", tmp_path / "none.yaml")
    path = render(run_dir, tmp_path / "reports", out)
    text = path.read_text()
    for number in range(1, 11):
        assert f"## {number}. " in text
    assert (tmp_path / "reports" / "rules-test-confusion.png").stat().st_size > 1000
    assert (tmp_path / "reports" / "rules-test-accuracy-cost.png").stat().st_size > 1000
    assert "Injection resistance: 4/4" in text


def _row(**extra: Any) -> CaseResult:
    fields: dict[str, Any] = {
        "run_id": "t",
        "case_id": "C-R1-01",
        "scenario": "C-R1",
        "group": "C-R",
        "policy_id": "NCD-240.4",
        "repeat": 0,
        "approach": "agent",
        "model": "haiku",
        "model_id": "m",
        "mode": "live",
        "expected_outcome": "ROUTE_TO_CLINICIAN",
        "expected_criteria": None,
        "expected_reason_codes": ["CP101"],
        "expected_facts": {"ahi_or_rdi": 6},
        "adversarial": None,
        "outcome": "ROUTE_TO_CLINICIAN",
        "reason_codes": ["CP101"],
        "criteria": {},
        "facts": {"ahi_or_rdi": FactResult(status="found", value=6, subject="patient")},
    }
    fields.update(extra)
    return CaseResult(**fields)


def test_failures_rank_false_approvals_first_with_a_root_cause() -> None:
    approve = _row(
        case_id="C-R1-02",
        outcome="APPROVE",
        reason_codes=[],
        facts={"ahi_or_rdi": FactResult(status="found", value=16, subject="patient")},
    )
    unverified = _row(
        case_id="C-R1-03",
        reason_codes=["UNVERIFIED_EVIDENCE"],
        facts={
            "ahi_or_rdi": FactResult(
                status="found",
                value=6,
                subject="patient",
                verified=False,
                failed_checks=["quote_in_document"],
            )
        },
    )
    ranked = failures([_row(), unverified, approve])
    assert [r.case_id for _, r in ranked] == ["C-R1-02", "C-R1-03"]
    assert root_cause(approve) == "fact mismatch: ahi_or_rdi: expected 6, got 16"
    assert root_cause(unverified) == "unverified fact: ahi_or_rdi (quote_in_document)"
    assert root_cause(_row(errors=["extract: Boom: x"])).startswith("error: extract")


# --- rails for a small Bedrock quota (the 2026-11-21 throttled run) ------------------------


def test_rate_limiter_spaces_calls_across_workers() -> None:
    now = [100.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(15, clock=lambda: now[0], sleep=sleep)  # one call every 4 s
    waits = [limiter.wait() for _ in range(3)]
    assert waits == [0.0, 4.0, 4.0] and slept == [4.0, 4.0]
    now[0] += 10  # a slow model call: the next one may start at once
    assert limiter.wait() == 0.0
    with pytest.raises(ValueError):
        RateLimiter(0)


def test_rate_limit_waits_are_left_out_of_live_latency() -> None:
    row = _row(latency_ms=60_000, rate_limit_wait_ms=45_000)
    assert row.latency_estimate_ms == 15_000


class _Throttled:
    """A Bedrock client that refuses every call, like the throttled account did."""

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("ThrottlingException: Too many requests, please wait")


def test_a_failed_recording_never_replaces_a_good_one(
    tmp_path: Path, case_warehouse_dir: Path
) -> None:
    replay_dir = _copy_case(tmp_path, "C-A2-01")
    before = {p.name: p.read_bytes() for p in (replay_dir / "C-A2-01").glob("*.json")}
    ctx = context(replay_dir, mode="record", client=_Throttled(), max_errors=5)
    cases = select_cases(load_cases(), "C-A2-01", replay_dir)
    results, _ = run_cases(ctx, cases, case_warehouse_dir)
    row = results[0]
    assert row.outcome == "ROUTE_TO_CLINICIAN" and row.reason_codes == ["PROCESSING_ERROR"]
    assert any("recording discarded" in e for e in row.errors)
    after = {p.name: p.read_bytes() for p in (replay_dir / "C-A2-01").glob("*.json")}
    assert after == before  # the good recording survived
    assert ctx.error_count == 1 and ctx.spent == 0


def test_a_clean_recording_replaces_the_old_one(tmp_path: Path) -> None:
    target = tmp_path / "replays" / "C-X-01"
    target.mkdir(parents=True)
    (target / "01-old.json").write_text("{}")
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "01-new.json").write_text("{}")
    assert keep_recording(staging, target, clean=True)
    assert [p.name for p in target.iterdir()] == ["01-new.json"] and not staging.exists()


def test_repeated_failures_stop_the_run(tmp_path: Path, case_warehouse_dir: Path) -> None:
    ctx = context(tmp_path, mode="live", client=_Throttled(), max_errors=2)
    cases = select_cases(load_cases(), "C-A1", DEFAULT_REPLAY_DIR)  # 6 cases
    results, stopped = run_cases(ctx, cases, case_warehouse_dir)
    assert len(results) == 2 and stopped is not None and "2 cases failed" in stopped


def test_silent_botocore_retries_are_counted() -> None:
    class Inner:
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            return {"ResponseMetadata": {"RetryAttempts": 2}, "output": {}}

    counter = RetryCountingClient(Inner())
    counter.converse()
    counter.converse()
    assert counter.retries == 4


def test_a_conflicts_quotes_come_from_its_candidates_only(case_warehouse: Any) -> None:
    """H-O2-02: the model attached the candidates' quotes to the conflict fact too; they were
    exported twice, once with no claimed value, and the judge rejected the valueless copies."""
    from pa_agent.evals.run import citation_results
    from pa_agent.policies.schema import Candidate, Evidence, FactSheet, FactValue
    from pa_agent.tools.local import LocalToolBackend

    quote = Evidence(document_id="doc-C-A2-01-sleep", quote="AHI 6 events/hour.")
    conflict = FactValue(
        status="conflict",
        subject="patient",
        evidence=[quote, quote],
        candidates=[Candidate(value=6, evidence=[quote]), Candidate(value=8, evidence=[quote])],
    )
    sheet = FactSheet(policy_id="NCD-240.4", facts={"ahi_or_rdi": conflict})
    rows = citation_results(sheet, "pt-C-A2-01", LocalToolBackend(case_warehouse))
    assert [r.value for r in rows] == [6, 8] and all(r.in_document for r in rows)
