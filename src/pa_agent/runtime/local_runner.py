"""Run the agent on one test case from the command line.

    uv run pa-agent run --case C-A2-01 --model haiku            # live Bedrock calls
    uv run pa-agent run --case C-A2-01 --model haiku --record   # live, and save replays
    uv run pa-agent run --case C-A2-01 --replay                 # recorded answers, $0

Prints the step trace (latency, tokens, cost per node), the fact sheet with each fact's
verification, the criteria, the decision and the case's label for comparison.

Modes come from ``--record`` / ``--replay`` or ``PA_LLM_MODE``. Replays live in
``tests/replays/<case_id>/``; a replay whose request no longer matches fails loudly.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.graph import run_agent
from pa_agent.agent.state import AgentState
from pa_agent.config import REPO_ROOT, Settings, load_models
from pa_agent.data.flatten import HARD_CASES_DIR, REDTEAM_CASES_DIR, build_case_warehouse
from pa_agent.data.warehouse import DEFAULT_WAREHOUSE_DIR, Warehouse
from pa_agent.guardrails import NoopGuardrails
from pa_agent.llm.bedrock import BedrockChat, ConverseClient, LlmTransport, make_bedrock_client
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR, RecordingTransport, ReplayTransport
from pa_agent.logs import configure_json_logging
from pa_agent.policies.loader import default_policies
from pa_agent.retrieval import LocalPolicyRetriever
from pa_agent.tools.local import LocalToolBackend

CASES_DIR = REPO_ROOT / "data" / "cases" / "generated"


def load_case(case_id: str, cases_dir: Path = CASES_DIR) -> tuple[dict[str, Any], dict[str, Any]]:
    """The case's request Bundle and its label (from the 70-case set or the hard set)."""
    folder = cases_dir / case_id
    for other in (HARD_CASES_DIR, REDTEAM_CASES_DIR):
        if not folder.is_dir() and (other / case_id).is_dir():
            folder = other / case_id
    if not folder.is_dir():
        raise SystemExit(f"unknown case {case_id!r} (no folder {folder})")
    request = json.loads((folder / "request_bundle.json").read_text(encoding="utf-8"))
    label = json.loads((folder / "label.json").read_text(encoding="utf-8"))
    return request, label


def rerecord_hint(case_id: str, model: str) -> str:
    return f"re-record with `uv run pa-agent run --case {case_id} --model {model} --record`"


def make_transport(
    mode: str,
    case_id: str,
    model: str,
    settings: Settings,
    replay_dir: Path = DEFAULT_REPLAY_DIR,
) -> ConverseClient | LlmTransport:
    if mode == "replay":
        return ReplayTransport(replay_dir / case_id, rerecord_hint(case_id, model))
    client = make_bedrock_client(settings)
    if mode == "record":
        return RecordingTransport(client, replay_dir / case_id)
    return client


def build_deps(
    transport: ConverseClient | LlmTransport,
    model: str,
    warehouse: Warehouse,
    settings: Settings,
) -> AgentDeps:
    spec = load_models().models[model]
    policies = default_policies()
    return AgentDeps(
        chat=BedrockChat(transport, spec),
        backend=LocalToolBackend(warehouse),
        retriever=LocalPolicyRetriever(list(policies.policies)),
        guardrails=NoopGuardrails(),
        policies=policies,
        settings=settings,
    )


def totals(state: AgentState) -> dict[str, float]:
    usage = state.get("usage", [])
    return {
        "llm_calls": len(usage),
        "tokens_in": sum(u.tokens_in + u.cache_read_tokens + u.cache_write_tokens for u in usage),
        "cache_read_tokens": sum(u.cache_read_tokens for u in usage),
        "tokens_out": sum(u.tokens_out for u in usage),
        "cost_usd": round(sum(u.cost_usd for u in usage), 6),
        "latency_ms": sum(t.latency_ms for t in state.get("trace", [])),
    }


def _value(value: object) -> str:
    text = json.dumps(value) if not isinstance(value, str) else value
    return text if len(text) <= 48 else text[:45] + "..."


def report(state: AgentState, label: dict[str, Any], model: str, mode: str) -> str:
    lines: list[str] = []
    policy = state.get("policy")
    lines.append(
        f"Case {state.get('case_id')}  {policy.policy_id if policy else 'no policy'}  "
        f"model {model}  mode {mode}"
    )
    lines.append("\nStep trace")
    lines.append(
        f"  {'step':<15}{'ms':>7}{'calls':>6}{'tok_in':>8}{'tok_out':>8}{'cost $':>10}  detail"
    )
    for t in state.get("trace", []):
        lines.append(
            f"  {t.step:<15}{t.latency_ms:>7}{t.llm_calls:>6}{t.tokens_in:>8}"
            f"{t.tokens_out:>8}{t.cost_usd:>10.5f}  {t.detail}"
        )
    sheet = state.get("fact_sheet")
    if sheet is not None:
        verification = state.get("verification", {})
        lines.append("\nFact sheet")
        for name, fact in sheet.facts.items():
            check = verification.get(name)
            mark = "" if check is None else ("verified" if check.verified else "UNVERIFIED")
            failed = [c.name for c in check.checks if not c.passed] if check else []
            shown = _value(fact.value) if fact.status == "found" else ""
            if fact.status == "conflict":
                shown = _value([c.value for c in fact.candidates])
            extra = f" {failed}" if failed else ""
            lines.append(f"  {name:<34}{fact.status:<20}{shown:<30}{mark}{extra}")
    decision = state["decision"]
    lines.append("\nCriteria  " + "  ".join(f"{k}={v.value}" for k, v in decision.criteria.items()))
    lines.append(f"Decision  {decision.outcome.value}  reason codes {decision.reason_codes}")
    expected = (label.get("expected_outcome"), label.get("expected_reason_codes"))
    match = (decision.outcome.value, decision.reason_codes) == (
        expected[0],
        sorted(expected[1] or []),
    )
    verdict = "MATCH" if match else "MISMATCH"
    lines.append(f"Label     {expected[0]}  reason codes {expected[1]}  -> {verdict}")
    for error in state.get("errors", []):
        lines.append(f"Error     {error.step}: {error.kind}: {error.message}")
    sums = totals(state)
    lines.append(
        f"Totals    {sums['llm_calls']} model calls, {sums['tokens_in']} tokens in "
        f"({sums['cache_read_tokens']} from cache), {sums['tokens_out']} out, "
        f"${sums['cost_usd']:.4f}, {sums['latency_ms'] / 1000:.1f} s"
    )
    lines.append(f"\nReviewer summary\n{state.get('summary', '')}")
    lines.append(f"\nProvider letter\n{state.get('provider_letter', '')}")
    return "\n".join(lines)


def default_warehouse(full: Path | None = None) -> Path:
    """The full ``make data`` warehouse if it exists, else the case-only one (no Java needed)."""
    full = full or DEFAULT_WAREHOUSE_DIR
    if (full / "patients.parquet").exists():
        return full
    print("data/warehouse not built; using the case-only warehouse", file=sys.stderr)
    return build_case_warehouse()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pa-agent", description="Run the PA review agent.")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one test case")
    run.add_argument("--case", required=True, help="case id, e.g. C-A2-01")
    run.add_argument("--model", default=None, help="model alias from config/models.yaml")
    modes = run.add_mutually_exclusive_group()
    modes.add_argument("--record", action="store_true", help="call Bedrock and save replays")
    modes.add_argument("--replay", action="store_true", help="serve saved replays ($0)")
    run.add_argument(
        "--warehouse",
        type=Path,
        default=None,
        help="warehouse dir (default: data/warehouse, or the case-only warehouse if not built)",
    )
    run.add_argument("--verbose", action="store_true", help="JSON logs on stderr")
    args = parser.parse_args(argv)

    settings = Settings()
    configure_json_logging(logging.INFO if args.verbose else logging.WARNING)
    model = args.model or settings.pa_model_default
    mode = "record" if args.record else "replay" if args.replay else settings.pa_llm_mode
    request, label = load_case(args.case)
    warehouse = Warehouse(args.warehouse or default_warehouse())
    try:
        transport = make_transport(mode, args.case, model, settings)
        state = run_agent(build_deps(transport, model, warehouse, settings), request, args.case)
    finally:
        warehouse.close()
    print(report(state, label, model, mode))
    return 0


if __name__ == "__main__":
    sys.exit(main())
