"""Phase 7 ablations (A1 the model decides, A2 no citation checks, A3 guardrails) and the
planted-mistakes stress test, offline: recorded replays plus scripted fakes, no network."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pa_agent.config import Settings, load_models
from pa_agent.evals.ablations import (
    VERIFICATION_OFF,
    decide_without_verification,
    fact_sheet_text,
    unchecked_verification,
)
from pa_agent.evals.cases import load_cases, select_cases
from pa_agent.evals.faults import run_faults, summarize
from pa_agent.evals.run import RunContext, main, partial_path, run_cases
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import Candidate, Evidence, FactSheet, FactValue
from tests.llm_fakes import ScriptedConverse, tool_response


def context(**extra: Any) -> RunContext:
    settings = extra.pop("settings", Settings(_env_file=None))
    return RunContext(
        run_id="t",
        approach=extra.pop("approach", "agent"),
        model="haiku",
        mode=extra.pop("mode", "replay"),
        settings=settings,
        policies=default_policies(),
        replay_dir=DEFAULT_REPLAY_DIR,
        spec=load_models().models["haiku"],
        **extra,
    )


def cases(ids: str) -> list[Any]:
    return select_cases(load_cases(), ids, DEFAULT_REPLAY_DIR)


def outcome_call(outcome: str, codes: list[str] | None = None) -> Any:
    return tool_response(
        [("record_outcome", {"outcome": outcome, "reason_codes": codes or [], "rationale": "r"})],
        tokens=(4000, 60),
    )


# --- A1: the model decides from the agent's own fact sheet ----------------------------------


def test_llm_decides_replays_the_agent_and_scores_the_models_outcome(
    case_warehouse_dir: Path,
) -> None:
    client = ScriptedConverse([outcome_call("APPROVE")])
    ctx = context(approach="llm_decides", mode="live", client=client)
    [row], stopped = run_cases(ctx, cases("O-R1-01"), case_warehouse_dir)
    assert stopped is None
    # The model approved a case the engine routed: exactly what A1 is there to count.
    assert row.outcome == "APPROVE" and row.engine_outcome == "ROUTE_TO_CLINICIAN"
    assert row.criteria == {} and row.facts  # the agent's facts, no criteria of its own
    assert row.spend_usd is not None and 0 < row.spend_usd < row.cost_usd
    assert row.prompt_versions["llm_decide"] == "llm-decide-v1"
    [request] = client.calls
    tool = request["toolConfig"]["tools"][0]["toolSpec"]
    assert "DENY" not in tool["inputSchema"]["json"]["properties"]["outcome"]["enum"]
    prompt = request["messages"][0]["content"][0]["text"]
    assert "po2_mmhg: found, value 57" in prompt and "quote from" in prompt


def test_llm_decides_routes_when_the_model_gives_no_valid_outcome(
    case_warehouse_dir: Path,
) -> None:
    bad = outcome_call("DENY")
    ctx = context(approach="llm_decides", mode="live", client=ScriptedConverse([bad, bad]))
    [row], _ = run_cases(ctx, cases("C-A2-01"), case_warehouse_dir)
    assert row.outcome == "ROUTE_TO_CLINICIAN" and row.engine_outcome == "APPROVE"
    assert row.errors and "llm_decide: StructuredOutputError" in row.errors[0]


def test_the_fact_sheet_text_shows_absent_facts_and_conflict_candidates() -> None:
    policy = default_policies().policies["NCD-240.4"]
    sheet = FactSheet(
        policy_id=policy.policy_id,
        facts={
            "ahi_or_rdi": FactValue(
                status="conflict",
                candidates=[
                    Candidate(value=8, evidence=[Evidence(document_id="d1", quote="AHI 8")]),
                    Candidate(value=19, evidence=[Evidence(document_id="d2", quote="AHI 19")]),
                ],
            )
        },
    )
    text = fact_sheet_text(sheet, policy)
    assert "- ahi_or_rdi: conflict" in text and 'quote from d2: "AHI 19"' in text
    assert "- osa_symptoms: not_found" in text  # every policy fact is listed, in policy order


# --- A2: the engine decides, nothing checks the citations -----------------------------------


def test_without_verification_a_made_up_quote_approves() -> None:
    policy = default_policies().policies["NCD-240.4"]
    made_up = Evidence(document_id="no-such-document", quote="AHI 30 events/hour")
    sheet = FactSheet(
        policy_id=policy.policy_id,
        facts={
            # Structured (computed by code from the birth date), so it needs no quote.
            "patient_age_years": FactValue(status="found", value=52, subject="patient"),
            "ahi_or_rdi": FactValue(
                status="found", value=30, subject="patient", evidence=[made_up]
            ),
            "sleep_test_type": FactValue(
                status="found", value="PSG", subject="patient", evidence=[made_up]
            ),
            "sleep_test_date": FactValue(
                status="found", value="2026-05-01", subject="patient", evidence=[made_up]
            ),
            "clinical_eval_date": FactValue(
                status="found", value="2026-04-20", subject="patient", evidence=[made_up]
            ),
            "clinical_eval_assesses_osa": FactValue(
                status="found", value=True, subject="patient", evidence=[made_up]
            ),
            "osa_symptoms": FactValue(status="searched_none_found", value=[]),
            "osa_comorbidities": FactValue(status="searched_none_found", value=[]),
        },
    )
    checks = unchecked_verification(sheet)
    assert set(checks) == {n for n, f in sheet.facts.items() if f.status == "found"}
    assert all(c.verified and c.checks == [VERIFICATION_OFF] for c in checks.values())
    assert decide_without_verification(policy, sheet).outcome.value == "APPROVE"


def test_no_verification_changes_nothing_on_the_recorded_runs(case_warehouse_dir: Path) -> None:
    """The recorded model made no citation errors, so A2 matches the agent on real output."""
    ids = "C-A2-01,C-R1-01,O-P1-01,O-R1-01,X-1-01"
    results, _ = run_cases(context(approach="no_verification"), cases(ids), case_warehouse_dir)
    assert all(r.outcome == r.engine_outcome == r.expected_outcome for r in results)
    assert all(r.spend_usd == 0.0 for r in results)


# --- The planted-mistakes stress test (A2) ---------------------------------------------------


def test_planted_mistakes_are_blocked_except_enum_value_drift(case_warehouse: Any) -> None:
    """Every invented quote and borrowed document is blocked. The one kind that escapes is a
    changed enum value under the model's own quote: code checks numbers, dates and list items
    against the quote, not enum words. Kept as a known gap (docs/PROGRESS.md) until the owner
    decides on a fix; this test is meant to change when that gap is closed."""
    rows = run_faults(
        cases("O-A1-01,O-R1-01,O-R3-01,C-A1-01,C-R1-01"), case_warehouse, DEFAULT_REPLAY_DIR
    )
    summary = summarize(rows)
    assert summary.plantings > 0
    assert all(not r.escaped for r in rows if r.kind != "value_drift")
    escapes = {(r.case_id, r.fact, r.planted_value) for r in rows if r.escaped}
    assert escapes == {("O-R3-01", "test_performer", "HOSPITAL")}
    assert all(r.unchecked_outcome == "APPROVE" for r in rows)  # only would-be false approvals
    blocked = [r for r in rows if not r.escaped]
    assert all(r.failed_checks for r in blocked)


# --- A3: guardrails on document text ---------------------------------------------------------


class FakeGuardrail:
    """Masks a name in outputs; never touches inputs (so the replay stays valid)."""

    def __init__(self) -> None:
        self.sources: list[str] = []

    def apply_guardrail(self, **kwargs: Any) -> Mapping[str, Any]:
        self.sources.append(kwargs["source"])
        if kwargs["source"] == "INPUT":
            return {"action": "NONE"}
        text = kwargs["content"][-1]["text"]["text"]
        return {
            "action": "GUARDRAIL_INTERVENED",
            "outputs": [{"text": text}],
            "assessments": [
                {
                    "sensitiveInformationPolicy": {
                        "piiEntities": [{"type": "NAME", "action": "ANONYMIZED"}]
                    }
                }
            ],
        }


def test_guardrails_screen_every_document_and_their_interventions_are_kept(
    case_warehouse_dir: Path,
) -> None:
    fake = FakeGuardrail()
    settings = Settings(_env_file=None, pa_guardrail_id="g", pa_guardrail_version="1")
    ctx = context(guardrails="bedrock", guardrail_client=fake, settings=settings)
    [row], _ = run_cases(ctx, cases("X-1-01"), case_warehouse_dir)
    assert row.guardrails == "bedrock" and row.correct
    assert fake.sources.count("INPUT") == row.documents_read >= 1
    assert row.guardrail_interventions == [
        "reviewer_summary: pii:NAME",
        "provider_letter: pii:NAME",
    ]


def test_cli_refuses_ablations_and_guardrails_outside_their_mode() -> None:
    with pytest.raises(SystemExit):
        main(["--approach", "llm_decides", "--mode", "replay", "--cases", "C-A2-01"])
    with pytest.raises(SystemExit):
        main(["--approach", "agent", "--mode", "replay", "--guardrails", "bedrock"])
    with pytest.raises(SystemExit):
        main(["--approach", "agent", "--mode", "record", "--guardrails", "bedrock"])


def test_each_finished_row_is_saved_at_once(tmp_path: Path, case_warehouse_dir: Path) -> None:
    partial = partial_path(tmp_path, "run")
    results, _ = run_cases(context(), cases("C-A2-01,O-R1-01"), case_warehouse_dir, partial=partial)
    assert len(partial.read_text(encoding="utf-8").splitlines()) == len(results) == 2


def test_the_agent_deadline_leaves_out_rate_limit_waits() -> None:
    from pa_agent.evals.run import RetryCountingClient, wait_excluded_clock

    counter = RetryCountingClient(ScriptedConverse([]))
    clock = wait_excluded_clock(lambda: 500.0, counter)
    assert clock() == 500.0
    counter.wait_ms = 130_000  # more than the whole 120 s deadline spent waiting for slots
    assert clock() == 370.0
