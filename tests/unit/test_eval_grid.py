"""The Phase 7 final report, rebuilt from committed runs only ($0, no network)."""

from __future__ import annotations

from pathlib import Path

import yaml

from pa_agent.evals.grid import choose_default, load_cell, render, stability
from pa_agent.evals.run import RESULTS_DIR, load_results

RULES = "20261121-172235-rules_only-none-offline"
AGENT = "20261122-172837-agent-haiku-replay"
AGENT_HARD = "20261122-172839-agent-haiku-replay"
SINGLE = "20261121-190330-single_prompt-haiku-live"


def test_the_report_has_every_section_and_traces_each_cell_to_its_run(tmp_path: Path) -> None:
    manifest = {
        "name": "test-final",
        "title": "Test report",
        "main": [
            {"config": "E1", "run": RULES},
            {"config": "E2", "run": SINGLE},
            {"config": "E3", "run": AGENT},
        ],
        "hard": [{"config": "E3", "run": AGENT_HARD}],
        "stability": [{"label": "agent vs itself", "first": AGENT, "second": AGENT}],
        "caveats": "Synthetic data.",
    }
    path = tmp_path / "grid.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    report = render(path, RESULTS_DIR, tmp_path).read_text(encoding="utf-8")
    for heading in (
        "## 1. Runs",
        "## 2. The grid: 70",
        "## 3. The grid: 54",
        "## 5. Stability",
        "## 7. Cost and latency",
        "## 8. Default model",
        "## 9. Caveats",
    ):
        assert heading in report
    assert f"`{AGENT}`" in report and f"`{SINGLE}`" in report
    assert "6/38 = 15.8% [7.4%, 30.4%]" in report  # the single prompt's false approvals
    assert (tmp_path / "test-final-main-accuracy-cost.png").exists()
    assert "0/70 = 0.0%" in report  # a run compared with itself changes nothing


def test_the_default_is_the_cheapest_agent_that_passes_every_gate() -> None:
    main = load_cell({"config": "E3", "run": AGENT}, RESULTS_DIR)
    single = load_cell({"config": "E2", "run": SINGLE}, RESULTS_DIR)
    hard = load_cell({"config": "E3", "run": AGENT_HARD}, RESULTS_DIR)
    winner, evidence = choose_default([*single, *main], hard, [])
    # Only E3 configs compete, and a set that wasn't run makes a model ineligible.
    assert winner is None and len(evidence) == 1 and "red team not run" in evidence[0]
    winner, _ = choose_default(main, hard, hard)  # stand-in red team with 0 false approvals
    assert winner is not None and winner.meta.model == "haiku"


def test_stability_lists_every_changed_case() -> None:
    rows = load_results(RESULTS_DIR / AGENT)
    flipped = [rows[0].model_copy(update={"outcome": "PEND_INFO"}), *rows[1:]]
    changed_rate, changed = stability(rows, flipped)
    assert changed_rate is not None and (changed_rate.k, changed_rate.n) == (1, 70)
    assert changed == [f"{rows[0].case_id}: APPROVE -> PEND_INFO (label APPROVE)"]


def test_a_patch_replaces_only_the_named_cases_and_says_so(tmp_path: Path) -> None:
    from pa_agent.evals.grid import patched

    rows = load_results(RESULTS_DIR / AGENT)
    fix = rows[3].model_copy(update={"outcome": "PEND_INFO", "run_id": "patch"})
    merged, replaced = patched(rows, [fix])
    assert replaced == [rows[3].case_id]
    assert merged[3].run_id == "patch" and merged[:3] == rows[:3] and merged[4:] == rows[4:]


def test_a_patch_completes_a_run_that_stopped_early() -> None:
    from pa_agent.evals.grid import patched

    rows = load_results(RESULTS_DIR / AGENT)
    merged, named = patched(rows[:-1], [rows[-1]])
    assert merged == rows and named == [rows[-1].case_id]
