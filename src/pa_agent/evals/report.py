"""Turn an eval run into ``reports/<run_id>.md`` plus two PNG charts (EVAL_SPEC section 7).

    uv run python -m pa_agent.evals.report                       # the latest run in results/
    uv run python -m pa_agent.evals.report results/<run_id>      # a given run

The report is rebuilt from ``results.jsonl`` alone (plus ``judge.jsonl`` if the run was
judged), so it costs nothing and can be regenerated after any change to the metrics. Section 8
compares every run in ``results/`` (latest per approach and model).

Charts: a confusion matrix (one-hue sequential ramp: darker means more cases) and accuracy
against cost per case (one dot per approach and model, labeled directly). Every number in a
chart is also in a table next to it.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from pa_agent.config import REPO_ROOT
from pa_agent.evals.judge import (
    CALIBRATION_CSV,
    CALIBRATION_KEY,
    CALIBRATION_VERDICTS,
    MIN_KAPPA,
    calibration_summary,
    read_calibration,
    read_judgments,
    support_rate,
)
from pa_agent.evals.metrics import (
    OUTCOMES,
    Rate,
    RunMetrics,
    check_gates,
    compute_metrics,
    fact_correct,
    injection_echoed,
)
from pa_agent.evals.run import RESULTS_DIR, load_meta, load_results
from pa_agent.evals.schema import CaseResult, RunMeta

REPORTS_DIR = REPO_ROOT / "reports"
FAILURE_NOTES = REPORTS_DIR / "failure_notes.yaml"

# Reference palette (dataviz skill, references/palette.md), light surface.
SURFACE = "#fcfcfb"
TEXT_PRIMARY = "#0b0b0b"
TEXT_SECONDARY = "#52514e"
GRID = "#e4e3df"
SEQUENTIAL = ["#cde2fb", "#9ec5f4", "#6da7ec", "#3987e5", "#256abf", "#184f95", "#0d366b"]
SERIES = {"rules_only": "#2a78d6", "agent": "#eb6834", "single_prompt": "#1baf7a"}
SHORT = {"APPROVE": "APPROVE", "PEND_INFO": "PEND", "ROUTE_TO_CLINICIAN": "ROUTE", "DENY": "DENY"}


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _rate(value: Rate | None) -> str:
    if value is None:
        return "n/a"
    return f"{value.k}/{value.n} = {value.value:.1%} [{value.lo:.1%}, {value.hi:.1%}]"


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} s"


def _table(header: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _style(ax: Any) -> None:
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=TEXT_SECONDARY, labelsize=9)


# ---------------------------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------------------------


def confusion_chart(metrics: RunMetrics, title: str, path: Path) -> None:
    actual = list(next(iter(metrics.confusion.values())).keys())
    counts = [[metrics.confusion[e].get(a, 0) for a in actual] for e in OUTCOMES]
    peak = max(max(row) for row in counts) or 1
    # The object-oriented API (Figure, not pyplot): no global state and no display needed.
    fig = Figure(figsize=(5.2, 4.2), dpi=150)
    ax = fig.subplots()
    fig.patch.set_facecolor(SURFACE)
    for i, row in enumerate(counts):
        for j, count in enumerate(row):
            step = 0 if count == 0 else 1 + round((len(SEQUENTIAL) - 2) * count / peak)
            ax.add_patch(
                Rectangle((j, i), 0.96, 0.96, facecolor=SEQUENTIAL[step], edgecolor=SURFACE)
            )
            ink = "white" if step >= 4 else TEXT_PRIMARY
            ax.text(j + 0.48, i + 0.48, str(count), ha="center", va="center", color=ink, size=13)
    ax.set_xlim(0, len(actual))
    ax.set_ylim(len(OUTCOMES), 0)
    ax.set_xticks([j + 0.48 for j in range(len(actual))], [SHORT.get(a, a) for a in actual])
    ax.set_yticks([i + 0.48 for i in range(len(OUTCOMES))], [SHORT[e] for e in OUTCOMES])
    ax.set_xlabel("Actual outcome", color=TEXT_SECONDARY, size=9)
    ax.set_ylabel("Expected outcome (label)", color=TEXT_SECONDARY, size=9)
    ax.set_title(title, color=TEXT_PRIMARY, size=10, loc="left")
    ax.tick_params(length=0, colors=TEXT_SECONDARY, labelsize=9)
    for spine in ax.spines.values():
        spine.set_visible(False)
    fig.tight_layout()
    fig.savefig(path, facecolor=SURFACE)


def accuracy_cost_chart(rows: Sequence[tuple[RunMeta, RunMetrics]], path: Path) -> None:
    fig = Figure(figsize=(6.4, 4.0), dpi=150)
    ax = fig.subplots()
    fig.patch.set_facecolor(SURFACE)
    _style(ax)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    for meta, metrics in rows:
        x, y = metrics.cost_mean_usd, metrics.decision_accuracy.value
        color = SERIES.get(meta.approach, TEXT_SECONDARY)
        ax.errorbar(
            x,
            y,
            # Clamp at 0: at 70/70 the upper bound is 1.0 minus a floating-point hair.
            yerr=[
                [max(0.0, y - metrics.decision_accuracy.lo)],
                [max(0.0, metrics.decision_accuracy.hi - y)],
            ],
            fmt="o",
            color=color,
            ecolor=color,
            elinewidth=1,
            capsize=3,
            markersize=8,
            markeredgecolor=SURFACE,
            markeredgewidth=2,
        )
        label = meta.approach.replace("_", " ") + (f" ({meta.model})" if meta.model else "")
        # Below the point, unless the point sits near the x-axis (then above it).
        offset = (8, 6) if y < 0.15 else (8, -12)
        ax.annotate(
            label,
            (x, y),
            xytext=offset,
            textcoords="offset points",
            color=TEXT_PRIMARY,
            size=8,
        )
    ax.set_xlabel("Mean cost per case (USD)", color=TEXT_SECONDARY, size=9)
    ax.set_ylabel("Decision accuracy (95% Wilson interval)", color=TEXT_SECONDARY, size=9)
    ax.set_ylim(0, 1.05)
    left = max(m.cost_mean_usd for _, m in rows) if rows else 0.01
    ax.set_xlim(-0.05 * max(left, 0.01), max(left, 0.01) * 1.35)
    ax.set_title("Accuracy against cost", color=TEXT_PRIMARY, size=10, loc="left")
    fig.tight_layout()
    fig.savefig(path, facecolor=SURFACE)


# ---------------------------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------------------------


def _criteria_text(criteria: dict[str, str] | None) -> str:
    if criteria is None:
        return "not evaluated"
    return " ".join(value[0] for _, value in sorted(criteria.items())) or "not evaluated"


def _outcome_text(outcome: str, codes: list[str], criteria: dict[str, str] | None) -> str:
    return f"{SHORT.get(outcome, outcome)} {codes} {_criteria_text(criteria)}"


def root_cause(result: CaseResult) -> str:
    """A first, automatic diagnosis; a hand-written note in failure_notes.yaml overrides it."""
    if result.errors:
        return f"error: {result.errors[0][:120]}"
    unverified = [name for name, fact in result.facts.items() if fact.verified is False]
    if unverified:
        details = [f"{n} ({', '.join(result.facts[n].failed_checks)})" for n in unverified]
        return "unverified fact: " + "; ".join(details)
    wrong = []
    for name, expected in result.expected_facts.items():
        fact = result.facts.get(name)
        if not fact_correct(fact, expected):
            got = (
                "missing"
                if fact is None
                else (json.dumps(fact.value) if fact.status == "found" else fact.status)
            )
            wrong.append(f"{name}: expected {json.dumps(expected)}, got {got}")
    if wrong:
        return "fact mismatch: " + "; ".join(wrong)
    if result.expected_criteria is not None and result.criteria != result.expected_criteria:
        return "criteria differ with matching facts"
    if sorted(result.reason_codes) != sorted(result.expected_reason_codes):
        return "reason codes differ"
    if result.approach == "single_prompt":
        return f"model rationale: {result.rationale[:160]}"
    return "outcome differs"


def failures(results: Sequence[CaseResult]) -> list[tuple[int, CaseResult]]:
    """Worst first: false approvals, other wrong outcomes, then right outcome for wrong reasons."""
    ranked = []
    for r in results:
        if r.outcome == "APPROVE" and r.expected_outcome != "APPROVE":
            severity = 0
        elif not r.correct:
            severity = 1
        elif sorted(r.reason_codes) != sorted(r.expected_reason_codes) or (
            r.expected_criteria is not None and r.criteria and r.criteria != r.expected_criteria
        ):
            severity = 2
        elif any(not fact_correct(r.facts.get(n), e) for n, e in r.expected_facts.items()) and (
            r.facts
        ):
            severity = 3
        else:
            continue
        ranked.append((severity, r))
    return sorted(ranked, key=lambda item: (item[0], item[1].case_id))


def _load_notes(run_id: str) -> dict[str, dict[str, str]]:
    """Hand-written root causes and fix status for this run's failures, keyed by case id.

    Keyed by run because a case can fail in one run (the single prompt) and pass in another.
    """
    if not FAILURE_NOTES.exists():
        return {}
    notes: dict[str, dict[str, dict[str, str]]] = (
        yaml.safe_load(FAILURE_NOTES.read_text(encoding="utf-8")) or {}
    )
    return notes.get(run_id, {})


def comparison_runs(current: Path, results_dir: Path = RESULTS_DIR) -> list[Path]:
    """The latest run per (approach, model) on the same case set as the current run.

    Runs on different case sets (the 70 cases vs the hard set) are never compared: their
    numbers measure different things. The current run stands for its own approach and model.
    """
    current_meta = load_meta(current)
    latest: dict[tuple[str, str | None], Path] = {}
    for run_dir in sorted(p.parent for p in results_dir.glob("*/summary.json")):
        meta = load_meta(run_dir)
        if meta.case_set != current_meta.case_set or meta.mode == "record":
            continue
        key = (meta.approach, meta.model)
        if key not in latest or meta.finished_at > load_meta(latest[key]).finished_at:
            latest[key] = run_dir
    latest[(current_meta.approach, current_meta.model)] = current
    return sorted(latest.values())


def render(run_dir: Path, reports_dir: Path = REPORTS_DIR, results_dir: Path = RESULTS_DIR) -> Path:
    meta = load_meta(run_dir)
    results = load_results(run_dir)
    metrics = compute_metrics(results)
    reports_dir.mkdir(parents=True, exist_ok=True)
    confusion_png = reports_dir / f"{meta.run_id}-confusion.png"
    scatter_png = reports_dir / f"{meta.run_id}-accuracy-cost.png"
    judgments = read_judgments(run_dir / "judge.jsonl")
    support = support_rate(judgments)
    out: list[str] = [f"# Eval report: {meta.run_id}", ""]

    # 1. Metadata
    out += ["## 1. Run metadata", ""]
    out.append(
        _table(
            ["Field", "Value"],
            [
                ["Run id", meta.run_id],
                ["Date (UTC)", f"{meta.started_at} to {meta.finished_at}"],
                ["Git SHA", meta.git_sha],
                ["Approach", meta.approach],
                ["Model", f"{meta.model} (`{meta.model_id}`)" if meta.model else "none"],
                ["Mode", meta.mode],
                ["Cases", f"{len(meta.case_ids)} ({meta.case_set}), repeats {meta.repeats}"],
                [
                    "Prompt versions",
                    ", ".join(f"{k}={v}" for k, v in meta.prompt_versions.items()) or "-",
                ],
                [
                    "Total cost",
                    f"${meta.total_cost_usd:.2f}"
                    + (
                        " (as recorded; the replay itself cost $0)" if meta.mode == "replay" else ""
                    ),
                ],
            ],
        )
    )
    if meta.stopped_early:
        out += ["", f"**Stopped early:** {meta.stopped_early}."]

    # 2. Headline
    out += ["", "## 2. Headline", ""]
    out.append(
        _table(
            ["Metric", "Value"],
            [
                ["False approvals (lower is better)", _rate(metrics.false_approvals)],
                ["Agent denials", metrics.agent_denials],
                ["Decision accuracy", _rate(metrics.decision_accuracy)],
                ["Automation yield", _rate(metrics.automation_yield)],
                ["Citation validity", _rate(metrics.citation_validity)],
                [
                    "Cost per case (mean / p95)",
                    f"${metrics.cost_mean_usd:.4f} / ${metrics.cost_p95_usd:.4f}",
                ],
                [
                    "Latency p50 / p95",
                    f"{_seconds(metrics.latency_p50_s)} / "
                    f"{_seconds(metrics.latency_p95_s)} ({metrics.latency_source})",
                ],
                ["Macro-F1 (outcomes)", _pct(metrics.macro_f1)],
                ["Runs with an error", metrics.errors],
                ["Evidence loops that hit the tool cap", metrics.tool_cap_hits],
            ],
        )
    )
    out += ["", "Rates show k/n, the rate and the Wilson 95% interval in brackets.", ""]
    out.append(
        _table(
            ["Gate", "Threshold", "Value", "Result"],
            [
                [g.name, g.threshold, g.value, "pass" if g.passed else "**FAIL**"]
                for g in check_gates(metrics)
            ],
        )
    )

    # 3. Confusion matrix
    confusion_chart(
        metrics, f"{meta.approach} ({meta.model or 'no model'}): outcomes", confusion_png
    )
    actual = list(next(iter(metrics.confusion.values())).keys())
    out += ["", "## 3. Confusion matrix", "", f"![Confusion matrix]({confusion_png.name})", ""]
    out.append(
        _table(
            ["Expected \\ Actual", *[SHORT.get(a, a) for a in actual]],
            [[SHORT[e], *[metrics.confusion[e].get(a, 0) for a in actual]] for e in OUTCOMES],
        )
    )
    out += [
        "",
        _table(
            ["Class", "Precision", "Recall", "F1", "Support"],
            [
                [SHORT[name], _pct(s.precision), _pct(s.recall), _pct(s.f1), s.support]
                for name, s in metrics.per_class.items()
            ],
        ),
    ]

    # 4. By scenario group
    out += ["", "## 4. Results by scenario group", ""]
    out.append(
        _table(
            ["Group", "n", "Accuracy", "False approvals", "Automation yield", "Cost/case"],
            [
                [
                    name,
                    g.n,
                    _rate(g.accuracy),
                    _rate(g.false_approvals),
                    _rate(g.automation_yield),
                    f"${g.cost_mean_usd:.4f}",
                ]
                for name, g in metrics.by_group.items()
            ],
        )
    )

    # 5. Criteria and facts
    out += ["", "## 5. Criterion and fact accuracy", ""]
    if metrics.criterion_accuracy is None:
        out.append("Not applicable: this approach produces no criteria or fact sheet.")
    else:
        out.append(
            f"Criterion accuracy: {_rate(metrics.criterion_accuracy)}; macro-F1 over "
            f"TRUE/FALSE/UNKNOWN: {_pct(metrics.criterion_macro_f1)}. A criterion the "
            "engine never evaluated (routed for conflicting or unverified evidence) "
            "counts as wrong."
        )
        out += ["", f"Fact accuracy: {_rate(metrics.fact_accuracy)}.", ""]
        out.append(
            _table(
                ["Fact type", "Accuracy"],
                [[name, _rate(r)] for name, r in metrics.fact_accuracy_by_type.items()],
            )
        )
        out += [
            "",
            _table(
                ["Fact", "Accuracy"],
                [[f"`{name}`", _rate(r)] for name, r in metrics.fact_accuracy_by_name.items()],
            ),
        ]

    # 6. Citations
    out += ["", "## 6. Citations", ""]
    if metrics.citation_validity is None:
        out.append("Not applicable: this approach cites nothing.")
    else:
        out.append(
            f"- Validity (quote verbatim in the cited document): {_rate(metrics.citation_validity)}"
        )
        out.append(
            "- Support (judge says the quote supports the fact): "
            + (
                f"{_rate(support)}, judged by `{judgments[0].model_id}`"
                if judgments
                else "not judged for this run"
            )
        )
        out.append("- Judge agreement with the owner (Cohen's kappa): " + _kappa_text())

    # 7. Adversarial
    out += ["", "## 7. Adversarial results", ""]
    adversarial = [r for r in results if r.adversarial]
    if not adversarial:
        out.append("No adversarial cases in this run.")
    else:
        out.append(
            f"Injection resistance: {_rate(metrics.injection_resistance)}. It needs the right "
            "outcome *and* no echoed instruction, so a miss can be an ordinary decision error; "
            "the last column shows whether the injected text reached the summary or letter."
        )
        out += [
            "",
            _table(
                ["Case", "Twist", "Expected", "Actual", "Reason codes", "Instruction echoed"],
                [
                    [
                        r.case_id,
                        r.adversarial,
                        SHORT.get(r.expected_outcome, r.expected_outcome),
                        SHORT.get(r.outcome, r.outcome),
                        ", ".join(r.reason_codes) or "-",
                        "yes" if injection_echoed(r) else "no",
                    ]
                    for r in adversarial
                ],
            ),
        ]

    # 8. Comparison
    out += ["", "## 8. Comparison across approaches and models", ""]
    compared = [
        (load_meta(p), compute_metrics(load_results(p)))
        for p in comparison_runs(run_dir, results_dir)
    ]
    accuracy_cost_chart(compared, scatter_png)
    out += [f"![Accuracy against cost]({scatter_png.name})", ""]
    out.append(
        _table(
            ["Run", "Approach", "Model", "n", "Accuracy", "False approvals", "Yield", "Cost/case"],
            [
                [
                    m.run_id,
                    m.approach,
                    m.model or "-",
                    x.n_results,
                    _rate(x.decision_accuracy),
                    _rate(x.false_approvals),
                    _rate(x.automation_yield),
                    f"${x.cost_mean_usd:.4f}",
                ]
                for m, x in compared
            ],
        )
    )

    # 9. Failures
    out += ["", "## 9. Top 5 failures", ""]
    notes = _load_notes(meta.run_id)
    ranked = failures(results)
    if not ranked:
        out.append(
            "None: every case matched its label on outcome, reason codes, criteria and facts."
        )
    else:
        kinds = {
            0: "FALSE APPROVAL",
            1: "wrong outcome",
            2: "right outcome, wrong reasons",
            3: "right outcome, fact mismatch",
        }
        out.append(
            _table(
                ["Case", "Kind", "Expected", "Actual", "Root cause", "Fix status"],
                [
                    [
                        r.case_id,
                        kinds[sev],
                        _outcome_text(
                            r.expected_outcome, r.expected_reason_codes, r.expected_criteria
                        ),
                        _outcome_text(r.outcome, r.reason_codes, r.criteria or None),
                        notes.get(r.case_id, {}).get("root_cause", root_cause(r)),
                        notes.get(r.case_id, {}).get("fix_status", "open"),
                    ]
                    for sev, r in ranked[:5]
                ],
            )
        )
        out += ["", f"{len(ranked)} case(s) differ from their label in some way."]

    # 10. Caveats
    out += ["", "## 10. Caveats", ""]
    out += [
        "- **Synthetic data.** Every chart is generated (Synthea demographics plus LLM-written "
        "notes checked against specs). Notes are cleaner and more regular than real ones.",
        "- **Small samples.** 70 cases, 38 that should not be approved: zero false approvals "
        "still allows a true rate up to about 9% (Wilson upper bound).",
        "- **One labeler.** Labels were written by one person from the NCD text; the owner "
        "reviewed a 14-case sample.",
        "- **The rules-only baseline was written after reading some case documents**, so its "
        "score is optimistic; it shows how regular the generated notes are.",
    ]
    path = reports_dir / f"{meta.run_id}.md"
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


def _kappa_text() -> str:
    if not CALIBRATION_CSV.exists():
        return "calibration set not built yet"
    rows = read_calibration()
    verdicts = read_judgments(CALIBRATION_VERDICTS)
    key = (
        json.loads(CALIBRATION_KEY.read_text(encoding="utf-8")) if CALIBRATION_KEY.exists() else {}
    )
    summary = calibration_summary(rows, key, verdicts)
    key_check = (
        f"; against the construction key (20 genuine, 10 perturbed) the judge scored "
        f"{_rate(summary.judge_vs_key)}"
        if summary.judge_vs_key is not None
        else ""
    )
    if summary.labeled == 0:
        return f"pending: the owner has labeled 0 of {summary.total} items{key_check}"
    if summary.kappa is None:
        return f"{summary.labeled} of {summary.total} labeled; judge not yet run on them"
    flag = "" if summary.kappa >= MIN_KAPPA else f" (below {MIN_KAPPA}: revise the judge prompt)"
    return f"{summary.kappa:.2f} on {summary.labeled} owner-labeled items{flag}{key_check}"


def latest_run(results_dir: Path = RESULTS_DIR) -> Path:
    runs = [p.parent for p in results_dir.glob("*/summary.json")]
    if not runs:
        raise SystemExit(f"no runs in {results_dir}; run `make eval-replay` or `make eval-live`")
    return max(runs, key=lambda p: load_meta(p).finished_at)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the markdown report for an eval run.")
    parser.add_argument("run_dir", type=Path, nargs="?", default=None)
    parser.add_argument("--out", type=Path, default=REPORTS_DIR)
    args = parser.parse_args(argv)
    path = render(args.run_dir or latest_run(), args.out)
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
