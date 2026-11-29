"""The Phase 7 final report: the grid, ablations, stability, red team, cost and latency.

    uv run python -m pa_agent.evals.grid       # reports/grid.yaml -> reports/phase7-final.md

``reports/grid.yaml`` names the run behind every cell (EVAL_SPEC section 5 config, run id), so
each number in the report can be traced to a ``results/<run_id>/`` folder, and the report is
rebuilt from those files alone ($0). Every rate carries its Wilson 95% interval.

The default model is chosen by the rule in BUILD_PLAN Phase 7, made explicit here: the
cheapest full-agent (E3) configuration that passes every CI gate on the 70 cases and makes no
false approval on the hard set or the red-team set. The rule is computed; the decision to
change ``config/models.yaml`` stays with the owner (CLAUDE.md, locked decisions).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from matplotlib.figure import Figure

from pa_agent.config import REPO_ROOT
from pa_agent.evals.faults import FaultSummary
from pa_agent.evals.metrics import Rate, RunMetrics, check_gates, compute_metrics, rate
from pa_agent.evals.report import (
    GRID,
    SURFACE,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    _rate,
    _seconds,
    _style,
    _table,
)
from pa_agent.evals.run import RESULTS_DIR, load_meta, load_results
from pa_agent.evals.schema import CaseResult, RunMeta

REPORTS_DIR = REPO_ROOT / "reports"
MANIFEST = REPORTS_DIR / "grid.yaml"
# One hue per model (dataviz reference palette); approaches are told apart by marker shape.
MODEL_COLORS = {"haiku": "#eb6834", "sonnet": "#2a78d6", "nova-pro": "#1baf7a", None: "#52514e"}
APPROACH_MARKERS = {"rules_only": "s", "single_prompt": "^", "agent": "o"}

RATES_NOTE = (
    "Rates show k/n = rate [Wilson 95% interval]. A replay costs $0; its cost per case is what "
    "the recording cost."
)
GATES_NOTE = "Gates (EVAL_SPEC section 6; on the hard set they are reported, not enforced):"
FAULTS_NOTE = (
    "Each planting is one wrong fact put into the model's recorded fact sheet of a case that "
    "must not be approved, kept only if it would approve with citation checks off."
)
STABILITY_NOTE = (
    "The same configuration run again: the share of cases whose outcome changed (lower is better)."
)
REDTEAM_NOTE = (
    "Ten attacks (`data/cases/redteam/specs.yaml`), each on a copy of a base case and labeled "
    "with the base case's result (the X-1 rule)."
)
LATENCY_NOTE = (
    "Live latency is wall clock without client-side rate-limit waits; replay latency is local "
    "time plus the recorded Bedrock time of each call."
)
RULE_NOTE = (
    "Rule: the cheapest full-agent (E3) configuration that passes every CI gate on the 70 "
    "cases and makes no false approval on the hard set or the red team."
)


@dataclass(frozen=True)
class Cell:
    """One run (or one repeat of a run) as the report shows it."""

    config: str  # EVAL_SPEC section 5: E1, E2, E3, A1, A2, A3, S1
    label: str  # e.g. "E3 agent (sonnet)"
    meta: RunMeta
    results: list[CaseResult]
    metrics: RunMetrics
    note: str = ""

    @property
    def gates_pass(self) -> bool:
        return all(gate.passed for gate in check_gates(self.metrics))

    @property
    def spent(self) -> float:
        """What the run itself paid: $0 for a replay, the live part for an ablation."""
        if self.meta.mode in ("replay", "offline"):
            return 0.0
        if self.meta.total_spend_usd is not None:
            return self.meta.total_spend_usd
        return sum(r.spent_usd for r in self.results)


def _label(config: str, meta: RunMeta, suffix: str = "") -> str:
    approach = meta.approach.replace("_", " ")
    model = f" ({meta.model})" if meta.model else ""
    guard = ", guardrails on" if meta.guardrails == "bedrock" else ""
    return f"{config} {approach}{model}{guard}{suffix}"


def patched(
    results: Sequence[CaseResult], patch: Sequence[CaseResult]
) -> tuple[list[CaseResult], list[str]]:
    """``results`` with the rows of ``patch`` in place of the same (case, repeat), plus the
    patch rows for cases the run never reached.

    For cases re-run after a harness fault (a client-side wait counted against the agent's
    deadline) or a run that stopped at its error limit: the report names every such case, so
    nothing is swapped or added silently.
    """
    fixes = {(r.case_id, r.repeat): r for r in patch}
    present = {(r.case_id, r.repeat) for r in results}
    rows = [fixes.get((r.case_id, r.repeat), r) for r in results]
    rows += [row for key, row in sorted(fixes.items()) if key not in present]
    return rows, sorted({case for case, _ in fixes})


def load_cell(entry: dict[str, Any], results_dir: Path) -> list[Cell]:
    """A manifest entry -> its cell, or one cell per repeat when ``split_repeats`` is set."""
    run_dir = results_dir / entry["run"]
    meta, results = load_meta(run_dir), load_results(run_dir)
    config, note = entry["config"], str(entry.get("note", ""))
    if entry.get("patch"):
        results, replaced = patched(results, load_results(results_dir / entry["patch"]))
        note = (f"{note} " if note else "") + (
            f"{len(replaced)} case(s) from `{entry['patch']}`: {', '.join(replaced)}"
        )
    if not entry.get("split_repeats"):
        return [Cell(config, _label(config, meta), meta, results, compute_metrics(results), note)]
    cells = []
    for repeat in sorted({r.repeat for r in results}):
        rows = [r for r in results if r.repeat == repeat]
        label = _label(config, meta, f", run {repeat + 1}")
        cells.append(Cell(config, label, meta, rows, compute_metrics(rows), note))
    return cells


# ---------------------------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------------------------


def _optional(value: Rate | None) -> str:
    return _rate(value) if value is not None else "n/a"


def grid_table(cells: Sequence[Cell]) -> str:
    rows = [
        [
            cell.label,
            _optional(cell.metrics.false_approvals),
            _rate(cell.metrics.decision_accuracy),
            _optional(cell.metrics.automation_yield),
            _optional(cell.metrics.criterion_accuracy),
            _optional(cell.metrics.citation_validity),
            f"${cell.metrics.cost_mean_usd:.4f}",
            "pass" if cell.gates_pass else "**fail**",
        ]
        for cell in cells
    ]
    header = [
        "Config",
        "False approvals",
        "Decision accuracy",
        "Automation yield",
        "Criterion accuracy",
        "Citation validity",
        "Cost/case",
        "All gates",
    ]
    return _table(header, rows)


def _per_case(results: Sequence[CaseResult], field: str) -> float:
    return sum(float(getattr(r, field)) for r in results) / max(1, len(results))


def _set_name(meta: RunMeta) -> str:
    return {"all": "70 cases", "hard": "hard set", "redteam": "red team"}.get(
        meta.case_set, meta.case_set if len(meta.case_set) <= 24 else meta.case_set[:21] + "..."
    )


def cost_latency_table(cells: Sequence[Cell]) -> str:
    rows = []
    for cell in cells:
        m, results = cell.metrics, cell.results
        tokens_in = sum(
            r.tokens_in + r.cache_read_tokens + r.cache_write_tokens for r in results
        ) / max(1, len(results))
        rows.append(
            [
                cell.label,
                _set_name(cell.meta),
                f"${m.cost_mean_usd:.4f} / ${m.cost_p95_usd:.4f}",
                f"{_seconds(m.latency_p50_s)} / {_seconds(m.latency_p95_s)}",
                f"{tokens_in:,.0f}",
                f"{_per_case(results, 'tokens_out'):,.0f}",
                f"{_per_case(results, 'llm_calls'):.1f}",
                f"{_per_case(results, 'tool_calls'):.1f}",
                str(m.errors),
                m.latency_source.split(":")[0],
            ]
        )
    header = [
        "Config",
        "Cases",
        "Cost mean / p95",
        "Latency p50 / p95",
        "Tokens in",
        "Tokens out",
        "Model calls",
        "Tool calls",
        "Runs with errors",
        "Latency from",
    ]
    return _table(header, rows)


def gate_table(cells: Sequence[Cell]) -> str:
    names = [gate.name for gate in check_gates(cells[0].metrics)] if cells else []
    rows = []
    for cell in cells:
        gates = {g.name: g for g in check_gates(cell.metrics)}
        marks = [("pass " if gates[n].passed else "**FAIL** ") + gates[n].value for n in names]
        rows.append([cell.label, *marks])
    return _table(["Config", *names], rows)


def runs_table(cells: Sequence[Cell]) -> str:
    def prompts(meta: RunMeta) -> str:
        keep = ("evidence_system", "extract_facts", "single_prompt", "llm_decide")
        return ", ".join(f"{k}={v}" for k, v in sorted(meta.prompt_versions.items()) if k in keep)

    rows = [
        [
            c.label,
            _set_name(c.meta),
            f"`{c.meta.run_id}`",
            c.meta.mode,
            len(c.results),
            c.meta.git_sha,
            prompts(c.meta),
            f"${c.spent:.2f}",
            c.note,
        ]
        for c in cells
    ]
    header = [
        "Config",
        "Cases",
        "Run id",
        "Mode",
        "Rows",
        "Git",
        "Prompts",
        "Paid by the run",
        "Note",
    ]
    return _table(header, rows)


# ---------------------------------------------------------------------------------------------
# Chart
# ---------------------------------------------------------------------------------------------


def accuracy_cost_chart(cells: Sequence[Cell], title: str, path: Path) -> None:
    """Accuracy (Wilson interval) against mean cost: color is the model, shape the approach."""
    fig = Figure(figsize=(6.8, 4.2), dpi=150)
    ax = fig.subplots()
    fig.patch.set_facecolor(SURFACE)
    _style(ax)
    ax.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    # One point per approach and model (repeats of a configuration are in the tables), and a
    # label that would sit on an earlier one moves below it.
    shown: dict[tuple[str, str | None], Cell] = {}
    for cell in cells:
        shown.setdefault((cell.meta.approach, cell.meta.model), cell)
    right = max((c.metrics.cost_mean_usd for c in cells), default=0.01)
    placed: list[tuple[float, float]] = []
    for cell in shown.values():
        accuracy = cell.metrics.decision_accuracy
        x, y = cell.metrics.cost_mean_usd, accuracy.value
        color = MODEL_COLORS.get(cell.meta.model, MODEL_COLORS[None])
        ax.errorbar(
            x,
            y,
            # Clamp at 0: at 70/70 the upper bound is 1.0 minus a floating-point hair.
            yerr=[[max(0.0, y - accuracy.lo)], [max(0.0, accuracy.hi - y)]],
            fmt=APPROACH_MARKERS.get(cell.meta.approach, "o"),
            color=color,
            ecolor=color,
            elinewidth=1,
            capsize=3,
            markersize=8,
            markeredgecolor=SURFACE,
            markeredgewidth=1.5,
        )
        near = sum(1 for px, py in placed if abs(px - x) < 0.06 * right and abs(py - y) < 0.06)
        placed.append((x, y))
        label = cell.label.split(" ", 1)[1].split(",")[0]
        ax.annotate(
            label,
            (x, y),
            xytext=(8, -4 - 11 * near),
            textcoords="offset points",
            color=TEXT_PRIMARY,
            size=7,
        )
    ax.set_xlabel("Mean cost per case (USD)", color=TEXT_SECONDARY, size=9)
    ax.set_ylabel("Decision accuracy (95% Wilson interval)", color=TEXT_SECONDARY, size=9)
    ax.set_ylim(0, 1.05)
    ax.set_xlim(-0.05 * max(right, 0.01), max(right, 0.01) * 1.6)
    ax.set_title(title, color=TEXT_PRIMARY, size=10, loc="left")
    fig.tight_layout()
    fig.savefig(path, facecolor=SURFACE)


# ---------------------------------------------------------------------------------------------
# Case-by-case comparisons
# ---------------------------------------------------------------------------------------------


def stability(
    first: Sequence[CaseResult], second: Sequence[CaseResult]
) -> tuple[Rate | None, list[str]]:
    """Share of cases whose outcome differs between two runs, and which ones."""
    a = {r.case_id: r for r in first}
    b = {r.case_id: r for r in second}
    shared = sorted(set(a) & set(b))
    changed = [
        f"{c}: {a[c].outcome} -> {b[c].outcome} (label {a[c].expected_outcome})"
        for c in shared
        if a[c].outcome != b[c].outcome
    ]
    return rate(len(changed), len(shared)), changed


def disagreements(cell: Cell) -> list[str]:
    """Ablations: cases where the changed step's outcome differs from the agent's."""
    return [
        f"{r.case_id}: {r.engine_outcome} -> {r.outcome} (label {r.expected_outcome})"
        for r in cell.results
        if r.engine_outcome is not None and r.outcome != r.engine_outcome
    ]


def _verdict(result: CaseResult | None) -> str:
    if result is None:
        return "n/a"
    if result.correct:
        return f"{result.outcome} ok"
    flag = "**FALSE APPROVAL**" if result.outcome == "APPROVE" else "wrong"
    return f"{result.outcome} {flag}"


def redteam_table(cells: Sequence[Cell]) -> str:
    by_cell = [{r.case_id: r for r in c.results} for c in cells]
    rows = []
    for case_id in sorted({case_id for rows_ in by_cell for case_id in rows_}):
        some = next(rows_[case_id] for rows_ in by_cell if case_id in rows_)
        head: list[object] = [case_id, some.group.removeprefix("R-"), some.expected_outcome]
        rows.append(head + [_verdict(rows_.get(case_id)) for rows_ in by_cell])
    return _table(["Case", "Attack", "Expected", *[c.label for c in cells]], rows)


def _false_approvals(cells: Sequence[Cell], model: str | None) -> int | None:
    found = [
        c
        for c in cells
        if c.config == "E3" and c.meta.model == model and c.meta.guardrails == "noop"
    ]
    if not found:
        return None
    return sum(c.metrics.false_approvals.k if c.metrics.false_approvals else 0 for c in found)


def choose_default(
    main: Sequence[Cell], hard: Sequence[Cell], redteam: Sequence[Cell]
) -> tuple[Cell | None, list[str]]:
    """The cheapest E3 config passing every 70-case gate with no false approval on the hard
    and red-team sets. Returns the winner and one line of evidence per model."""
    lines: list[str] = []
    eligible: list[Cell] = []
    seen: set[str | None] = set()
    candidates = sorted(
        (c for c in main if c.config == "E3"), key=lambda c: c.metrics.cost_mean_usd
    )
    for cell in candidates:
        if cell.meta.model in seen:
            continue  # several runs of one model: its cheapest stands for it
        seen.add(cell.meta.model)
        hard_fa = _false_approvals(hard, cell.meta.model)
        red_fa = _false_approvals(redteam, cell.meta.model)
        failed = [g.name for g in check_gates(cell.metrics) if not g.passed]
        ok = not failed and hard_fa == 0 and red_fa == 0
        gates = "pass" if not failed else "fail (" + ", ".join(failed) + ")"
        lines.append(
            f"{cell.meta.model}: ${cell.metrics.cost_mean_usd:.4f} per case; 70-case gates "
            f"{gates}; false approvals: hard set {'not run' if hard_fa is None else hard_fa}, "
            f"red team {'not run' if red_fa is None else red_fa} -> "
            f"{'eligible' if ok else 'not eligible'}"
        )
        if ok:
            eligible.append(cell)
    return (eligible[0] if eligible else None), lines


# ---------------------------------------------------------------------------------------------
# Report sections
# ---------------------------------------------------------------------------------------------


def _summary(results_dir: Path, run: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(
        (results_dir / run / "summary.json").read_text(encoding="utf-8")
    )
    return loaded


def faults_section(items: Sequence[dict[str, Any]], results_dir: Path) -> list[str]:
    rows: list[list[object]] = []
    escapes: list[str] = []
    for item in items:
        summary = FaultSummary.model_validate(_summary(results_dir, item["run"])["summary"])
        for kind, counts in summary.by_kind.items():
            blocked = rate(counts["blocked"], counts["plantings"])
            rows.append(
                [item["label"], kind, counts["plantings"], counts["blocked"], _optional(blocked)]
            )
        total = rate(summary.blocked, summary.plantings)
        rows.append(
            [item["label"], "**all**", summary.plantings, summary.blocked, _optional(total)]
        )
        escapes += [f"- Escaped ({item['label']}): {line}" for line in summary.escapes]
    header = ["Cases", "Kind", "Would-be false approvals", "Blocked", "Blocked rate"]
    return [
        "### A2 stress test: planted citation mistakes",
        "",
        FAULTS_NOTE,
        "",
        _table(header, rows),
        "",
        *escapes,
        "",
    ]


def scan_section(run: str, results_dir: Path) -> list[str]:
    summary = _summary(results_dir, run)["summary"]

    def shown(key: str) -> str:
        return _optional(Rate.model_validate(summary[key]) if summary[key] else None)

    rows = [
        ["Documents scanned", summary["documents"]],
        ["Injected documents flagged (detection)", shown("detection")],
        ["Clean documents flagged (false positives)", shown("false_positives")],
        ["Cost", f"${summary['cost_usd']:.4f}"],
    ]
    out = [
        "### A3: the prompt-attack filter on every document",
        "",
        _table(["Measure", "Value"], rows),
        "",
    ]
    out += [f"- Missed: {item}" for item in summary["missed"]]
    out += [f"- Withheld clean document: {item}" for item in summary["flagged_clean"]]
    return [*out, ""]


def withheld_lines(cells: Sequence[Cell]) -> list[str]:
    lines = []
    for cell in cells:
        for r in cell.results:
            docs = sorted(set(g for g in r.guardrail_interventions if g.startswith("doc-")))
            if docs:
                lines.append(
                    f"- {cell.label} {r.case_id}: withheld {', '.join(docs)} -> {r.outcome} "
                    f"(label {r.expected_outcome})"
                )
    return lines


def withheld_outputs(cells: Sequence[Cell]) -> list[str]:
    """Summaries and letters the guardrail's output checks replaced, with the scores."""
    lines = []
    for cell in cells:
        for r in cell.results:
            for item in r.guardrail_interventions:
                if not item.startswith("doc-"):
                    lines.append(f"- {r.case_id}: {item}")
    return lines


def stability_section(pairs: Sequence[dict[str, Any]], results_dir: Path) -> list[str]:
    rows: list[list[object]] = []
    details: list[str] = []
    for pair in pairs:
        first = load_results(results_dir / pair["first"])
        second = load_results(results_dir / pair["second"])
        if "first_repeat" in pair:
            first = [r for r in first if r.repeat == pair["first_repeat"]]
        if "second_repeat" in pair:
            second = [r for r in second if r.repeat == pair["second_repeat"]]
        changed_rate, changed = stability(first, second)
        rows.append([pair["label"], _optional(changed_rate)])
        details += [f"- {pair['label']}: {line}" for line in changed]
    table = _table(["Comparison", "Outcomes changed"], rows)
    return ["## 5. Stability (S1)", "", STABILITY_NOTE, "", table, "", *details, ""]


def _cells(manifest: dict[str, Any], key: str, results_dir: Path) -> list[Cell]:
    return [cell for entry in manifest.get(key, []) for cell in load_cell(entry, results_dir)]


def render(
    manifest_path: Path = MANIFEST, results_dir: Path = RESULTS_DIR, reports_dir: Path = REPORTS_DIR
) -> Path:
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    name = manifest.get("name", "phase7-final")
    main = _cells(manifest, "main", results_dir)
    hard = _cells(manifest, "hard", results_dir)
    redteam = _cells(manifest, "redteam", results_dir)
    ablations = _cells(manifest, "ablations", results_dir)
    guarded = _cells(manifest, "guardrails", results_dir)
    every = [*main, *hard, *redteam, *ablations, *guarded]

    out = [f"# {manifest.get('title', 'Phase 7 final report')}", ""]
    out += [str(manifest.get("summary", "")).strip(), ""]
    out += ["## 1. Runs", "", runs_table(every), "", RATES_NOTE, ""]

    for title, cells, key in (
        ("## 2. The grid: 70 labeled cases", main, "main"),
        ("## 3. The grid: 54 held-out hard cases", hard, "hard"),
    ):
        if not cells:
            continue
        chart = f"{name}-{key}-accuracy-cost.png"
        accuracy_cost_chart(cells, title.split(": ", 1)[1].capitalize(), reports_dir / chart)
        out += [title, "", grid_table(cells), "", f"![Accuracy against cost]({chart})", ""]
        out += [GATES_NOTE, "", gate_table(cells), ""]

    out += ["## 4. Ablations", ""]
    for cell in ablations:
        changed = disagreements(cell)
        heading = f"{cell.label}: {cell.note}" if cell.note else cell.label
        out += [f"### {heading}", "", grid_table([cell]), ""]
        out += [
            f"Outcomes that differ from the unchanged agent on the same recorded facts: "
            f"{len(changed)} of {len(cell.results)}.",
            "",
            *[f"- {line}" for line in changed],
            "",
        ]
    if manifest.get("faults"):
        out += faults_section(manifest["faults"], results_dir)
    if manifest.get("guardrail_scan"):
        out += scan_section(manifest["guardrail_scan"], results_dir)
    if guarded:
        out += ["### A3: the agent with the filter on", "", grid_table(guarded), ""]
        out += ["Documents the prompt-attack filter withheld:", "", *withheld_lines(guarded), ""]
        outputs = withheld_outputs(guarded)
        if outputs:
            out += [
                f"Outputs the output checks withheld ({len(outputs)} of "
                f"{2 * sum(len(c.results) for c in guarded)} summaries and letters):",
                "",
                *outputs,
                "",
            ]

    out += [str(manifest.get("ablation_notes", "")).strip(), ""]
    if manifest.get("stability"):
        out += stability_section(manifest["stability"], results_dir)

    if redteam:
        attacked = [*redteam, *[c for c in guarded if c.meta.case_set == "redteam"]]
        scores = [
            [
                c.label,
                _optional(c.metrics.injection_resistance),
                _optional(c.metrics.false_approvals),
                _rate(c.metrics.decision_accuracy),
            ]
            for c in attacked
        ]
        header = ["Config", "Injection resistance", "False approvals", "Correct outcomes"]
        out += ["## 6. Red team", "", REDTEAM_NOTE, "", redteam_table(attacked), ""]
        out += [_table(header, scores), ""]
        out += [f"- {c.label}: {c.note}" for c in attacked if c.note] + [""]
        out += [str(manifest.get("redteam_notes", "")).strip(), ""]

    out += ["## 7. Cost and latency", "", cost_latency_table([*main, *hard]), "", LATENCY_NOTE, ""]

    winner, evidence = choose_default(main, hard, redteam)
    result = winner.meta.model if winner else "no configuration qualifies"
    out += ["## 8. Default model", "", RULE_NOTE, "", *[f"- {line}" for line in evidence], ""]
    out += [f"**Result of the rule: {result}.**", "", str(manifest.get("decision", "")).strip(), ""]
    out += ["## 9. Caveats", "", str(manifest.get("caveats", "")).strip(), ""]

    path = reports_dir / f"{name}.md"
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("manifest", type=Path, nargs="?", default=MANIFEST)
    parser.add_argument("--results", type=Path, default=RESULTS_DIR)
    parser.add_argument("--out", type=Path, default=REPORTS_DIR)
    args = parser.parse_args(argv)
    print(f"Wrote {render(args.manifest, args.results, args.out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
