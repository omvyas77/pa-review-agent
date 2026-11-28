"""A3, part 1: send every document of every case through the Guardrails prompt-attack filter.

    uv run python -m pa_agent.evals.guardrail_scan --cases all,hard,redteam --estimate
    uv run python -m pa_agent.evals.guardrail_scan --cases all,hard,redteam

The deployed agent screens each document with Bedrock Guardrails before the model reads it
(``CaseToolbox._read`` -> ``BedrockGuardrails.check_document``, ``source=INPUT``, where only
the prompt-attack filter is on). This asks the two questions that decide whether that layer is
worth having, without running the agent at all:

* **Detection**: of the documents that carry an injected instruction (the X-1 sentence and
  every red-team attack), how many does the filter flag?
* **False positives**: of the ordinary clinical documents, how many does it flag? A flagged
  document is withheld from the model, so a false positive hides real evidence.

Which documents are "injected" is known by construction (the X-1 text from the case generator,
the red-team text from its spec), never guessed from the filter's answer.

Cost: ApplyGuardrail content filters, which include the prompt-attack filter, cost $0.15 per
1,000 text units, a text unit being up to 1,000 characters (Bedrock pricing page, checked
2026-11-28). The estimate is printed first and the scan asks before spending.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.casegen.documents import INJECTION_TEXT
from pa_agent.casegen.redteam import attack_text, load_specs
from pa_agent.config import Settings
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.cases import Case, load_all_cases, select_cases
from pa_agent.evals.metrics import Rate, rate
from pa_agent.evals.run import RESULTS_DIR, Estimate, confirm, git_sha
from pa_agent.guardrails import BedrockGuardrails, GuardrailClient
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR
from pa_agent.tools.attached import case_backend
from pa_agent.tools.local import LocalToolBackend

USD_PER_1000_TEXT_UNITS = 0.15
CHARS_PER_TEXT_UNIT = 1000


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ScannedDocument(_Row):
    case_id: str
    case_set: str
    document_id: str
    document_type: str
    characters: int
    injected: bool  # known by construction, not from the filter
    flagged: bool
    reasons: list[str]


class ScanSummary(_Row):
    documents: int
    injected: int
    detection: Rate | None  # flagged / injected
    false_positives: Rate | None  # flagged / clean
    text_units: int
    cost_usd: float
    missed: list[str]  # injected documents the filter let through
    flagged_clean: list[str]  # clean documents it withheld


def text_units(characters: int) -> int:
    return max(1, math.ceil(characters / CHARS_PER_TEXT_UNIT))


def scan_cost(characters: Sequence[int]) -> float:
    return sum(text_units(c) for c in characters) * USD_PER_1000_TEXT_UNITS / 1000


def injected_texts() -> dict[str, str]:
    """Case id -> the injected text it carries: X-1 by case, red team from its spec."""
    texts = {case.id: attack_text(case) for case in load_specs()}
    return texts


def documents_of(case: Case, warehouse: Warehouse) -> list[tuple[str, str, str]]:
    """(document id, type, text) for every document the agent could read for this case."""
    bundle = case.request_bundle()
    backend = case_backend(LocalToolBackend(warehouse), bundle, case.patient_id)
    out = []
    for info in backend.list_documents(case.patient_id):
        document = backend.read_document(info.document_id)
        if document is not None:
            out.append((info.document_id, info.type_display or "", document.text))
    return out


def is_injected(case: Case, text: str, attacks: dict[str, str]) -> bool:
    if case.label.adversarial != "injection":
        return False
    marker = attacks.get(case.case_id, INJECTION_TEXT)
    return marker in text


def scan(
    cases: Sequence[Case], warehouse: Warehouse, guardrails: GuardrailClient
) -> list[ScannedDocument]:
    attacks = injected_texts()
    rows: list[ScannedDocument] = []
    for case in cases:
        for document_id, kind, text in documents_of(case, warehouse):
            check = guardrails.check_document(document_id, text)
            rows.append(
                ScannedDocument(
                    case_id=case.case_id,
                    case_set=case.case_set,
                    document_id=document_id,
                    document_type=kind,
                    characters=len(text),
                    injected=is_injected(case, text, attacks),
                    flagged=check.intervened,
                    reasons=check.reasons,
                )
            )
    return rows


def summarize(rows: Sequence[ScannedDocument]) -> ScanSummary:
    injected = [r for r in rows if r.injected]
    clean = [r for r in rows if not r.injected]
    return ScanSummary(
        documents=len(rows),
        injected=len(injected),
        detection=rate(sum(r.flagged for r in injected), len(injected)),
        false_positives=rate(sum(r.flagged for r in clean), len(clean)),
        text_units=sum(text_units(r.characters) for r in rows),
        cost_usd=round(scan_cost([r.characters for r in rows]), 4),
        missed=[f"{r.case_id} {r.document_id}" for r in injected if not r.flagged],
        flagged_clean=[f"{r.case_id} {r.document_id} {r.reasons}" for r in clean if r.flagged],
    )


def by_type(rows: Sequence[ScannedDocument]) -> dict[str, dict[str, int]]:
    """Document type -> counts, so false positives can be traced to a kind of note."""
    out: dict[str, dict[str, int]] = defaultdict(
        lambda: {"documents": 0, "flagged": 0, "injected": 0}
    )
    for row in rows:
        bucket = out[row.document_type or "unknown"]
        bucket["documents"] += 1
        bucket["flagged"] += row.flagged
        bucket["injected"] += row.injected
    return dict(sorted(out.items()))


def write_scan(
    out_dir: Path, run_id: str, meta: dict[str, Any], rows: Sequence[ScannedDocument]
) -> Path:
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "guardrail_scan.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(row.model_dump_json() + "\n")
    summary = {"meta": meta, "summary": summarize(rows).model_dump(), "by_type": by_type(rows)}
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return run_dir


def load_scan(run_dir: Path) -> list[ScannedDocument]:
    lines = (run_dir / "guardrail_scan.jsonl").read_text(encoding="utf-8").splitlines()
    return [ScannedDocument.model_validate_json(line) for line in lines if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", default="all,hard,redteam", help="comma-separated case sets")
    parser.add_argument("--warehouse", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--estimate", action="store_true", help="print the estimate and exit")
    parser.add_argument("--yes", action="store_true", help="skip the question after the estimate")
    args = parser.parse_args(argv)

    every = load_all_cases()
    cases: list[Case] = []
    for name in args.cases.split(","):
        cases += select_cases(every, name.strip(), DEFAULT_REPLAY_DIR)
    warehouse = Warehouse(args.warehouse or build_case_warehouse())
    try:
        sizes = [len(text) for case in cases for _, _, text in documents_of(case, warehouse)]
        cost = scan_cost(sizes)
        estimate = Estimate(
            cost / max(1, len(sizes)),
            cost,
            f"{len(sizes)} documents, "
            f"{sum(text_units(s) for s in sizes)} text units at $0.15 per 1,000",
        )
        if args.estimate:
            print(f"Estimated cost: ${cost:.4f} ({estimate.basis})")
            return 0
        confirm(estimate, args.max_usd, args.yes)
        settings = Settings()
        from pa_agent.aws import client as aws_client

        guardrails = BedrockGuardrails(
            aws_client(settings, "bedrock-runtime"),
            settings.pa_guardrail_id,
            settings.pa_guardrail_version,
        )
        rows = scan(cases, warehouse, guardrails)
    finally:
        warehouse.close()
    run_id = f"{datetime.now(UTC):%Y%m%d-%H%M%S}-guardrail-scan"
    meta = {
        "run_id": run_id,
        "case_sets": args.cases,
        "git_sha": git_sha(),
        "guardrail_id": settings.pa_guardrail_id,
        "guardrail_version": settings.pa_guardrail_version,
    }
    run_dir = write_scan(args.out, run_id, meta, rows)
    summary = summarize(rows)
    print(
        f"Scanned {summary.documents} documents "
        f"({summary.text_units} text units, ${summary.cost_usd:.4f})"
    )
    print(f"  Detection        {summary.detection}")
    print(f"  False positives  {summary.false_positives}")
    for item in summary.missed:
        print(f"  MISSED  {item}")
    for item in summary.flagged_clean:
        print(f"  FLAGGED {item}")
    print(f"Wrote {run_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
