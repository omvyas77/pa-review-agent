"""``GET /metrics/latest``: the headline numbers of the latest eval runs, for the console.

The eval reports live in git (``results/<run_id>/summary.json``). The deployed API can't read the
repository, so ``infra/bundle.py`` calls ``latest_metrics`` at build time and writes the result
into the bundle as ``metrics_latest.json``; locally the API reads ``results/`` directly. Either
way the console shows numbers from committed runs, never numbers computed on the fly.

Only agent replays count: they are the runs the CI gate and the README quote (one per case set,
the newest by run id, which starts with a timestamp).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pa_agent.config import REPO_ROOT

# Written into the deployment bundle by infra/bundle.py; absent in the repository.
BUNDLED_METRICS = REPO_ROOT / "metrics_latest.json"
RESULTS_DIR = REPO_ROOT / "results"

CASE_SETS = {"all": "70 labeled cases", "hard": "54 held-out hard cases"}


def _rate(metric: dict[str, Any] | None) -> dict[str, Any] | None:
    if not metric:
        return None
    return {key: metric[key] for key in ("k", "n", "value", "lo", "hi")}


def run_summary(summary: dict[str, Any]) -> dict[str, Any]:
    meta, metrics = summary["meta"], summary["metrics"]
    return {
        "run_id": meta["run_id"],
        "case_set": meta["case_set"],
        "description": CASE_SETS.get(meta["case_set"], meta["case_set"]),
        "model_id": meta["model_id"],
        "git_sha": meta.get("git_sha"),
        "prompt_versions": meta.get("prompt_versions", {}),
        "n_cases": metrics["n_cases"],
        "false_approvals": _rate(metrics.get("false_approvals")),
        "decision_accuracy": _rate(metrics.get("decision_accuracy")),
        "criterion_accuracy": _rate(metrics.get("criterion_accuracy")),
        "fact_accuracy": _rate(metrics.get("fact_accuracy")),
        "citation_validity": _rate(metrics.get("citation_validity")),
        "agent_denials": metrics.get("agent_denials"),
        "cost_mean_usd": metrics.get("cost_mean_usd"),
        "latency_p50_s": metrics.get("latency_p50_s"),
        "latency_p95_s": metrics.get("latency_p95_s"),
        "gates": summary.get("gates", []),
    }


def latest_metrics(results_dir: Path) -> dict[str, Any]:
    """The newest agent replay per case set, summarized; ``{"runs": []}`` if there are none."""
    newest: dict[str, dict[str, Any]] = {}
    for path in sorted(results_dir.glob("*-agent-*-replay/summary.json")):
        summary = json.loads(path.read_text(encoding="utf-8"))
        case_set = summary["meta"]["case_set"]
        if case_set in CASE_SETS:
            newest[case_set] = summary  # sorted by run id, so the last one wins
    return {"runs": [run_summary(newest[name]) for name in CASE_SETS if name in newest]}


def load_metrics() -> dict[str, Any]:
    """The bundled snapshot when deployed, else the committed results."""
    if BUNDLED_METRICS.exists():
        data: dict[str, Any] = json.loads(BUNDLED_METRICS.read_text(encoding="utf-8"))
        return data
    return latest_metrics(RESULTS_DIR)
