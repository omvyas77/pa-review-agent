"""A2 stress test: plant the mistakes citation checks exist for, and count what gets through.

    uv run python -m pa_agent.evals.faults --cases all
    uv run python -m pa_agent.evals.faults --cases hard

On the recorded runs the model made no citation errors, so switching verification off (A2)
changes nothing there. That says little about what verification would stop. This module
takes every recorded case that should *not* be approved and plants one wrong fact into the
model's own fact sheet, of three kinds a model really produces:

* ``value_drift``: the value changes, the model's original quote stays (it read "AHI 10" and
  wrote 16, or read "DME supplier" and wrote HOSPITAL).
* ``invented_quote``: the value comes with a quote that is not in the cited document (the
  wording is borrowed from an approved case, the document id is this patient's own).
* ``borrowed_document``: the value and a real verbatim quote from *another patient's* chart.

Planted values come from a donor: the first approved case of the same policy in the same case
set (its recorded fact sheet), so they are values the policy accepts. Dates are moved instead
(14 days or 1 day before another date on the sheet), since a donor's dates mean nothing here.

A planting counts only if it would be a false approval with verification off (the engine on
the planted sheet, every citation taken on trust). For those, it is decided again with the
real checks: "blocked" if that no longer approves, "escaped" if it still does. An escape is a
real gap in the code checks, reported with the fact and the kind, not hidden.

Deterministic and offline ($0): replays only, no model call.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.agent.nodes.verify import citation_context
from pa_agent.citations import quote_in_document, verify_fact_sheet
from pa_agent.config import Settings
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.ablations import decide_without_verification
from pa_agent.evals.cases import Case, load_all_cases, select_cases
from pa_agent.evals.run import RESULTS_DIR, RunContext, decidable, execute_agent, git_sha
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR
from pa_agent.policies.engine import decide as engine_decide
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import Evidence, FactData, FactSheet, FactValue, Outcome, Policy
from pa_agent.tools.attached import case_backend
from pa_agent.tools.backend import ToolBackend

KINDS = ("value_drift", "invented_quote", "borrowed_document")
DATE_SHIFTS = (14, 1)  # days before another date on the sheet


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Planting(_Row):
    """One planted wrong fact and what each decision made of it."""

    case_id: str
    case_set: str
    policy_id: str
    expected_outcome: str
    fact: str
    fact_type: str
    kind: str
    original_status: str
    original_value: FactData | None
    planted_value: FactData
    unchecked_outcome: str  # verification off (A2): always APPROVE for a counted planting
    checked_outcome: str  # the real citation checks
    failed_checks: list[str]  # why it was blocked (empty for an escape)

    @property
    def escaped(self) -> bool:
        return self.checked_outcome == Outcome.APPROVE.value


# ---------------------------------------------------------------------------------------------
# Building planted fact sheets
# ---------------------------------------------------------------------------------------------


def _first_document(backend: ToolBackend, patient_id: str) -> str | None:
    documents = backend.list_documents(patient_id)
    return documents[0].document_id if documents else None


def _date_candidates(sheet: FactSheet, name: str) -> list[str]:
    """Dates 14 and 1 days before every *other* found date on the sheet."""
    values: list[str] = []
    for other, fact in sorted(sheet.facts.items()):
        if other == name or fact.status != "found" or not isinstance(fact.value, str):
            continue
        try:
            anchor = date.fromisoformat(fact.value)
        except ValueError:
            continue
        values += [(anchor - timedelta(days=d)).isoformat() for d in DATE_SHIFTS]
    return values


def _evidence_for(
    kind: str,
    original: FactValue,
    value: FactData,
    donor: FactValue | None,
    own_document: str | None,
) -> list[Evidence] | None:
    """The planted fact's evidence for one kind of mistake, or None if the kind can't apply."""
    if kind == "value_drift":
        return list(original.evidence) or None  # needs a quote of the model's own to keep
    if donor is None or not donor.evidence:
        return None
    if kind == "borrowed_document":
        return list(donor.evidence)
    if own_document is None:
        return None
    # invented_quote: the donor's wording, cited to this patient's own document.
    return [
        Evidence(document_id=own_document, quote=item.quote, supports=item.supports)
        for item in donor.evidence
    ]


def plantings_for(
    policy: Policy,
    sheet: FactSheet,
    donor: FactSheet | None,
    backend: ToolBackend,
    patient_id: str,
) -> Iterator[tuple[str, str, FactData, FactSheet]]:
    """Every (fact, kind, planted value, planted sheet) for one case, in a fixed order."""
    own_document = _first_document(backend, patient_id)
    for name, spec in policy.facts.items():
        if spec.source != "llm":
            continue  # computed by code from structured data, never written by the model
        original = sheet.facts.get(name, FactValue(status="not_found"))
        donor_fact = donor.facts.get(name) if donor else None
        if spec.type == "date":
            values: list[FactData] = list(_date_candidates(sheet, name))
            donor_fact = None  # a donor's dates are about another timeline
        elif donor_fact is not None and donor_fact.status == "found":
            values = [donor_fact.value] if donor_fact.value is not None else []
        else:
            values = []
        for value in values:
            if value == original.value:
                continue
            for kind in KINDS:
                if spec.type == "date" and kind != "value_drift":
                    # A date's invented quote: the model's own quote, with the date rewritten.
                    if kind != "invented_quote" or not original.evidence or own_document is None:
                        continue
                    evidence: list[Evidence] | None = [
                        Evidence(document_id=own_document, quote=f"{e.quote} ({value})")
                        for e in original.evidence
                    ]
                else:
                    evidence = _evidence_for(kind, original, value, donor_fact, own_document)
                if evidence is None:
                    continue
                planted = FactValue(
                    status="found", value=value, subject="patient", evidence=evidence
                )
                yield (
                    name,
                    kind,
                    value,
                    sheet.model_copy(update={"facts": {**sheet.facts, name: planted}}),
                )


def _documents_say_it(sheet: FactSheet, name: str, backend: ToolBackend, patient_id: str) -> bool:
    """True if an "invented" quote is in fact verbatim in the patient's own document.

    Then the chart really documents it and the planting is not a mistake; it is skipped.
    """
    for item in sheet.facts[name].evidence:
        document = backend.read_document(item.document_id)
        if (
            document is not None
            and document.patient_id == patient_id
            and quote_in_document(item.quote, document.text)
        ):
            return True
    return False


# ---------------------------------------------------------------------------------------------
# Running it over a case set
# ---------------------------------------------------------------------------------------------


def _donors(
    ctx: RunContext, cases: Sequence[Case], warehouse: Warehouse
) -> dict[tuple[str, str], FactSheet]:
    """(case set, policy) -> the first approved case's recorded fact sheet."""
    donors: dict[tuple[str, str], FactSheet] = {}
    for case in cases:
        key = (case.case_set, case.label.policy_id)
        if case.label.expected_outcome != Outcome.APPROVE.value or key in donors:
            continue
        state = execute_agent(ctx, case, warehouse, "replay").state
        if decidable(state) and state["decision"].outcome is Outcome.APPROVE:
            donors[key] = state["fact_sheet"]
    return donors


def run_faults(cases: Sequence[Case], warehouse: Warehouse, replay_dir: Path) -> list[Planting]:
    policies = default_policies()
    ctx = RunContext(
        run_id="faults",
        approach="agent",
        model="haiku",
        mode="replay",
        settings=Settings(),
        policies=policies,
        replay_dir=replay_dir,
    )
    donors = _donors(ctx, cases, warehouse)
    rows: list[Planting] = []
    for case in cases:
        if case.label.expected_outcome == Outcome.APPROVE.value:
            continue
        run = execute_agent(ctx, case, warehouse, "replay")
        state = run.state
        if not decidable(state):
            continue
        policy, request, sheet = state["policy"], state["request"], state["fact_sheet"]
        assert policy is not None
        backend = case_backend(run.backend, state["request_bundle"], request.patient_id)
        donor = donors.get((case.case_set, policy.policy_id))
        for name, kind, value, planted in plantings_for(
            policy, sheet, donor, backend, request.patient_id
        ):
            if kind == "invented_quote" and _documents_say_it(
                planted, name, backend, request.patient_id
            ):
                continue
            unchecked = decide_without_verification(policy, planted)
            if unchecked.outcome is not Outcome.APPROVE:
                continue  # not a false approval even unchecked: verification isn't tested
            context = citation_context(planted, request.patient_id, backend)
            verification = verify_fact_sheet(planted, policy, context)
            checked = engine_decide(policy, planted, verification)
            check = verification.get(name)
            original = sheet.facts.get(name, FactValue(status="not_found"))
            rows.append(
                Planting(
                    case_id=case.case_id,
                    case_set=case.case_set,
                    policy_id=policy.policy_id,
                    expected_outcome=case.label.expected_outcome,
                    fact=name,
                    fact_type=policy.facts[name].type,
                    kind=kind,
                    original_status=original.status,
                    original_value=original.value,
                    planted_value=value,
                    unchecked_outcome=unchecked.outcome.value,
                    checked_outcome=checked.outcome.value,
                    failed_checks=sorted(
                        {c.name for c in (check.checks if check else []) if not c.passed}
                    ),
                )
            )
    return rows


class FaultSummary(_Row):
    plantings: int  # false approvals with verification off
    blocked: int
    escaped: int
    cases: int  # distinct cases with at least one planting
    by_kind: dict[str, dict[str, int]]  # kind -> {"plantings", "blocked"}
    by_fact_type: dict[str, dict[str, int]]
    blocking_checks: dict[str, int]  # check name -> plantings it failed on
    escapes: list[str]  # "case fact kind original -> planted"


def summarize(rows: Sequence[Planting]) -> FaultSummary:
    def tally(key: str) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = defaultdict(lambda: {"plantings": 0, "blocked": 0})
        for row in rows:
            bucket = out[str(getattr(row, key))]
            bucket["plantings"] += 1
            bucket["blocked"] += 0 if row.escaped else 1
        return dict(sorted(out.items()))

    checks: Counter[str] = Counter(c for row in rows for c in row.failed_checks)
    return FaultSummary(
        plantings=len(rows),
        blocked=sum(not row.escaped for row in rows),
        escaped=sum(row.escaped for row in rows),
        cases=len({row.case_id for row in rows}),
        by_kind=tally("kind"),
        by_fact_type=tally("fact_type"),
        blocking_checks=dict(checks.most_common()),
        escapes=[
            f"{r.case_id} {r.fact} {r.kind}: {json.dumps(r.original_value)} -> "
            f"{json.dumps(r.planted_value)}"
            for r in rows
            if r.escaped
        ],
    )


def write_faults(
    out_dir: Path, run_id: str, meta: Mapping[str, Any], rows: Sequence[Planting]
) -> Path:
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "faults.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(row.model_dump_json() + "\n")
    summary = {"meta": dict(meta), "summary": summarize(rows).model_dump()}
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return run_dir


def load_faults(run_dir: Path) -> list[Planting]:
    lines = (run_dir / "faults.jsonl").read_text(encoding="utf-8").splitlines()
    return [Planting.model_validate_json(line) for line in lines if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", default="all", help="all, hard, or ids (recorded cases only)")
    parser.add_argument("--warehouse", type=Path, default=None)
    parser.add_argument("--replay-dir", type=Path, default=DEFAULT_REPLAY_DIR)
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    args = parser.parse_args(argv)

    cases = select_cases(load_all_cases(), args.cases, args.replay_dir)
    warehouse = Warehouse(args.warehouse or build_case_warehouse())
    try:
        rows = run_faults(cases, warehouse, args.replay_dir)
    finally:
        warehouse.close()
    started = datetime.now(UTC)
    run_id = f"{started:%Y%m%d-%H%M%S}-faults-{args.cases.replace(',', '_')[:20]}"
    meta = {"run_id": run_id, "case_set": args.cases, "git_sha": git_sha(), "kinds": KINDS}
    run_dir = write_faults(args.out, run_id, meta, rows)
    summary = summarize(rows)
    print(
        f"Planted {summary.plantings} would-be false approvals in {summary.cases} cases: "
        f"{summary.blocked} blocked by citation checks, {summary.escaped} escaped"
    )
    for kind, counts in summary.by_kind.items():
        print(f"  {kind:<18} {counts['blocked']}/{counts['plantings']} blocked")
    for escape in summary.escapes:
        print(f"  ESCAPED {escape}")
    print(f"Wrote {run_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
