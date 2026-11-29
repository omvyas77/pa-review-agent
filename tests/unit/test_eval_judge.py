"""The citation-support judge and its calibration set."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from pa_agent.config import Settings, load_models
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.cases import load_cases, select_cases
from pa_agent.evals.judge import (
    CSV_FIELDS,
    JudgeItem,
    Judgment,
    build_calibration,
    calibration_summary,
    cohen_kappa,
    context_around,
    items_from_results,
    judge_items,
    parse_judgments,
    perturb,
)
from pa_agent.evals.run import RunContext, run_cases
from pa_agent.evals.schema import CaseResult
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR
from pa_agent.policies.loader import default_policies
from pa_agent.tools.local import LocalToolBackend
from tests.llm_fakes import ScriptedConverse, tool_response


@pytest.fixture(scope="module")
def replay_results(case_warehouse_dir: Path) -> list[CaseResult]:
    ctx = RunContext(
        run_id="judge-test",
        approach="agent",
        model="haiku",
        mode="replay",
        settings=Settings(_env_file=None),
        policies=default_policies(),
    )
    cases = select_cases(load_cases(), "C-A2-01,C-E1-03,O-P1-01,O-R1-01,X-1-01", DEFAULT_REPLAY_DIR)
    results, stopped = run_cases(ctx, cases, case_warehouse_dir)
    assert stopped is None
    return results


def item(item_id: str = "i1", value: object = 9, fact: str = "ahi_or_rdi") -> JudgeItem:
    return JudgeItem(
        item_id=item_id,
        case_id="C-A2-01",
        policy_id="NCD-240.4",
        fact=fact,
        value=value,  # type: ignore[arg-type]
        document_id="d",
        quote="AHI 9 events/hour.",
        context="",
    )


def test_cohen_kappa_known_values() -> None:
    assert cohen_kappa([True, False, True], [True, False, True]) == 1.0
    # Agreement no better than chance.
    assert cohen_kappa([True, True, False, False], [True, False, True, False]) == 0.0
    # 8 of 10 agree; each rater says yes 5 times -> p_e = 0.5, kappa = (0.8 - 0.5) / 0.5.
    a = [True] * 5 + [False] * 5
    b = [True] * 4 + [False] + [True] + [False] * 4
    assert cohen_kappa(a, b) == pytest.approx(0.6)
    assert cohen_kappa([True, True], [True, True]) == 1.0  # one label everywhere
    with pytest.raises(ValueError):
        cohen_kappa([], [])


def test_calibration_needs_enough_verified_quotes(
    replay_results: list[CaseResult], case_warehouse: Warehouse
) -> None:
    with pytest.raises(ValueError, match="verified citations"):
        build_calibration(replay_results, LocalToolBackend(case_warehouse), 100, 10)


def test_context_finds_the_quote_despite_spacing_and_case() -> None:
    text = "Results:\n\nAHI  9   events/hour.\n\nImpression: mild."
    assert "Impression" in context_around("ahi 9 events/hour.", text, chars=20)
    assert context_around("AHI 19", text) == ""


def test_parse_judgments_needs_exactly_one_per_item() -> None:
    good = {"judgments": [{"item_id": "a", "supports": True, "reason": "ok"}]}
    assert parse_judgments(["a"], good) == [("a", True, "ok")]
    with pytest.raises(ValueError, match="missing"):
        parse_judgments(["a", "b"], good)
    with pytest.raises(ValueError):
        parse_judgments(["a"], {"judgments": [{"item_id": "a", "supports": "yes", "reason": ""}]})


def test_judge_items_batches_by_policy_and_records_the_model() -> None:
    items = [item("a"), item("b", fact="osa_symptoms", value=["INSOMNIA"])]
    answer = {
        "judgments": [
            {"item_id": "a", "supports": True, "reason": "states AHI 9"},
            {"item_id": "b", "supports": False, "reason": "no insomnia in the quote"},
        ]
    }
    fake = ScriptedConverse([tool_response([("record_judgments", answer)])])
    judgments, usage = judge_items(BedrockChat(fake, load_models().models["nova-pro"]), items)
    assert [(j.item_id, j.supports) for j in judgments] == [("a", True), ("b", False)]
    assert judgments[0].model_id == "us.amazon.nova-pro-v1:0" and len(usage) == 1
    prompt = fake.calls[0]["messages"][0]["content"][0]["text"]
    assert '<item id="a">' in prompt and "ahi_or_rdi (number" in prompt  # the fact guide


@pytest.mark.parametrize(
    ("spec_type", "value", "values"),
    [
        ("number", 9, []),
        ("number", 52, []),
        ("date", "2026-04-18", []),
        ("boolean", True, []),
        ("enum", "PSG", ["PSG", "HST_TYPE_III"]),
        ("enum_list", ["INSOMNIA"], ["INSOMNIA", "MOOD_DISORDER"]),
    ],
)
def test_perturb_always_changes_the_claim(spec_type: str, value: object, values: list[str]) -> None:
    wrong, how = perturb(item(value=value), spec_type, values, random.Random(1))
    assert wrong != value and how


def test_calibration_set_is_blind_with_a_separate_key(
    replay_results: list[CaseResult], case_warehouse: Warehouse
) -> None:
    backend = LocalToolBackend(case_warehouse)
    # The real sheet (20 + 10) is built from the full 70-case run; 5 replayed cases hold 29
    # verified quotes (fewer since evidence-v2 reads leaner), enough for the mechanics.
    rows, key = build_calibration(replay_results, backend, n_genuine=8, n_perturbed=4)
    assert len(rows) == 12 and set(rows[0]) == set(CSV_FIELDS)
    kinds = [entry["kind"] for entry in key.values()]
    assert kinds.count("genuine") == 8 and kinds.count("perturbed") == 4
    assert all(row["owner_supports"] == "" for row in rows)  # nothing pre-filled
    assert "kind" not in rows[0] and "perturbed" not in str(rows[0])  # labels stay blind
    again, _ = build_calibration(replay_results, backend, n_genuine=8, n_perturbed=4)
    assert again == rows  # seeded: the owner's sheet never reshuffles


def test_calibration_summary_reports_kappa_on_labeled_rows_only() -> None:
    rows = [
        {"item_id": "a", "owner_supports": "yes"},
        {"item_id": "b", "owner_supports": "no"},
        {"item_id": "c", "owner_supports": ""},
    ]
    key = {"a": {"kind": "genuine"}, "b": {"kind": "perturbed"}, "c": {"kind": "genuine"}}
    verdicts = [
        Judgment(item_id=i, supports=s, reason="", model_id="m")
        for i, s in (("a", True), ("b", False), ("c", False))
    ]
    summary = calibration_summary(rows, key, verdicts)
    assert summary.labeled == 2 and summary.kappa == 1.0
    assert summary.judge_vs_key is not None and summary.judge_vs_key.k == 2


def test_items_cover_every_verbatim_quote(
    replay_results: list[CaseResult], case_warehouse: Warehouse
) -> None:
    items = items_from_results(replay_results, LocalToolBackend(case_warehouse))
    quotes = sum(c.in_document for r in replay_results for c in r.citations)
    assert len(items) == quotes and len({i.item_id for i in items}) == len(items)
    assert all(i.context for i in items)


def test_reused_verdicts_match_on_content_not_ids(
    replay_results: list[CaseResult], case_warehouse: Warehouse, tmp_path: Path
) -> None:
    from pa_agent.evals.judge import reuse_verdicts, write_judgments
    from pa_agent.evals.metrics import compute_metrics
    from pa_agent.evals.run import RunMeta, write_run

    meta = RunMeta(
        run_id="old",
        approach="agent",
        model="haiku",
        model_id="m",
        mode="replay",
        case_set="x",
        case_ids=[],
        repeats=1,
        git_sha="x",
        started_at="t",
        finished_at="t",
        prompt_versions={},
        total_cost_usd=0.0,
    )
    run_dir = write_run(tmp_path, meta, replay_results, compute_metrics(replay_results))
    items = items_from_results(replay_results, LocalToolBackend(case_warehouse))
    old = [Judgment(item_id=i.item_id, supports=True, reason="", model_id="m") for i in items[:-1]]
    write_judgments(run_dir / "judge.jsonl", old)
    renamed = [i.model_copy(update={"item_id": f"new-{n}"}) for n, i in enumerate(items)]
    todo, copied = reuse_verdicts(renamed, run_dir / "judge.jsonl")
    assert len(copied) == len(items) - 1 and [t.item_id for t in todo] == [renamed[-1].item_id]
    assert {c.item_id for c in copied} == {r.item_id for r in renamed[:-1]}
