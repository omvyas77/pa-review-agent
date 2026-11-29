"""Build the labeled test set: plan, estimate, generate notes, assemble the case files.

Usage::

    uv run python -m pa_agent.casegen.build estimate            # free: counts and cost estimate
    uv run python -m pa_agent.casegen.build generate --model haiku  # asks, then spends
    uv run python -m pa_agent.casegen.build assemble            # free: bundles, labels, index

Generation is resumable and idempotent. Each note is saved with the SHA-256 of the spec that
produced it; a rerun skips notes whose spec is unchanged, so it costs nothing, and a changed
spec makes the old note stale. ``assemble`` refuses stale or missing notes.

Outputs (committed, so the dataset is fixed):

* ``data/cases/generated/<case_id>/request_bundle.json``: the PAS-style request
* ``data/cases/generated/<case_id>/chart_bundle.json``: the full chart (loaded into DuckDB)
* ``data/cases/generated/<case_id>/label.json``: the expected label (EVAL_SPEC section 3)
* ``data/cases/generated/<case_id>/documents/*.txt``: readable copies of the notes
* ``data/cases/index.jsonl``, ``data/cases/review_sample.csv``, ``data/cases/generation_log.jsonl``
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import random
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from pa_agent.casegen.documents import DocumentSpec
from pa_agent.casegen.notes import (
    MAX_ATTEMPTS,
    AttemptHook,
    BedrockNoteWriter,
    GeneratedDocument,
    GenerationError,
    NoteWriter,
    Prompt,
    generate_document,
    load_prompt,
    render_prompt,
)
from pa_agent.casegen.overlay import (
    COMORBIDITY_CODES,
    COPD,
    GROUP2_CODES,
    OSA,
    CasePlan,
    ChartResources,
    PatientPool,
    WarehousePool,
    chart_resources,
    expected_facts,
    plan_cases,
)
from pa_agent.casegen.spec import CPAP, criteria_as_tri, expand_cases, load_scenarios
from pa_agent.casegen.validate import validate_case, validate_document
from pa_agent.config import REPO_ROOT, ModelSpec, Settings, load_models
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import build_request_bundle, full_url, parse_pas_request
from pa_agent.llm.bedrock import BedrockChat, Usage, call_cost, make_bedrock_client
from pa_agent.logs import configure_json_logging, log_event
from pa_agent.policies.loader import default_policies

log = logging.getLogger(__name__)

CASES_DIR = REPO_ROOT / "data" / "cases"
REVIEW_SAMPLE_SIZE = 14
GROUP_ORDER = ["C-A", "C-R", "C-P", "C-E", "O-A", "O-R", "O-P", "O-E", "X"]


class BuildError(RuntimeError):
    """Something is missing, stale or invalid; the message says what."""


# ---------------------------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------------------------


def make_plans(pool: PatientPool, scenarios_path: Path | None = None) -> list[CasePlan]:
    """Every case, fully planned (patient, dates, document specs). Deterministic and free."""
    scenario_file = load_scenarios(scenarios_path)
    policies = default_policies().policies
    order = {pid: [c.id for c in policy.criteria] for pid, policy in policies.items()}
    cases = expand_cases(scenario_file, order)
    return plan_cases(cases, pool, scenario_file.seed)


class Layout:
    """Where every output file lives, under one root (``data/cases`` or a test's tmp dir)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.generated = root / "generated"
        self.index = root / "index.jsonl"
        self.review_sample = root / "review_sample.csv"
        self.generation_log = root / "generation_log.jsonl"

    def case_dir(self, case_id: str) -> Path:
        return self.generated / case_id

    def documents_dir(self, case_id: str) -> Path:
        return self.case_dir(case_id) / "documents"

    def note_path(self, case_id: str, document_id: str) -> Path:
        return self.documents_dir(case_id) / f"{document_id}.txt"

    def manifest_path(self, case_id: str) -> Path:
        return self.documents_dir(case_id) / "manifest.json"


class NoteRecord(BaseModel):
    """Provenance of one saved note (``documents/manifest.json``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spec_sha256: str
    model_id: str
    prompt_version: str
    attempts: int
    cost_usd: float


def read_manifest(layout: Layout, case_id: str) -> dict[str, NoteRecord]:
    path = layout.manifest_path(case_id)
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {doc_id: NoteRecord.model_validate(record) for doc_id, record in raw.items()}


def pending_documents(
    plans: Iterable[CasePlan], layout: Layout
) -> list[tuple[CasePlan, DocumentSpec]]:
    """Notes that are missing, or were written from a different spec."""
    pending = []
    for plan in plans:
        manifest = read_manifest(layout, plan.case.case_id)
        for spec in plan.documents:
            record = manifest.get(spec.document_id)
            path = layout.note_path(plan.case.case_id, spec.document_id)
            if record is None or record.spec_sha256 != spec.sha256() or not path.exists():
                pending.append((plan, spec))
    return pending


# ---------------------------------------------------------------------------------------------
# Cost estimate
# ---------------------------------------------------------------------------------------------


class Estimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: str
    documents: int
    tokens_in: int
    tokens_out: int
    expected_usd: float  # assumes 30% of notes need one retry
    worst_case_usd: float  # every note uses every attempt

    def describe(self) -> str:
        return (
            f"{self.documents} notes on {self.model_id}: about {self.tokens_in:,} input and "
            f"{self.tokens_out:,} output tokens per pass. Expected ${self.expected_usd:.2f} "
            f"(30% retried once); worst case ${self.worst_case_usd:.2f} "
            f"({MAX_ATTEMPTS} attempts each)."
        )


CHARS_PER_TOKEN = 4  # rough English average; good enough for a budget check
TOKENS_PER_WORD = 1.5  # generous, to cover headings and punctuation


def estimate_cost(specs: list[DocumentSpec], prompt: Prompt, model: ModelSpec) -> Estimate:
    tokens_in = tokens_out = 0
    for spec in specs:
        system, user = render_prompt(prompt, spec, feedback=[])
        tokens_in += (len(system) + len(user)) // CHARS_PER_TOKEN
        tokens_out += int(spec.max_words * TOKENS_PER_WORD)
    one_pass = call_cost(model, tokens_in, tokens_out)
    return Estimate(
        model_id=model.model_id,
        documents=len(specs),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        expected_usd=round(one_pass * 1.3, 4),
        worst_case_usd=round(one_pass * MAX_ATTEMPTS, 4),
    )


# ---------------------------------------------------------------------------------------------
# Generation (the only step that spends money)
# ---------------------------------------------------------------------------------------------


def generate_notes(
    pending: list[tuple[CasePlan, DocumentSpec]],
    writer: NoteWriter,
    layout: Layout,
    max_cost_usd: float,
    pause_s: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Write, validate and save every pending note. Returns dollars spent.

    Stops before a call once spend reaches ``max_cost_usd`` (project rule: no surprise spend).
    Each attempt is appended to the generation log (tokens and dollars, never the text).
    ``pause_s`` spaces notes out to stay under a low per-minute model quota.
    """
    layout.root.mkdir(parents=True, exist_ok=True)
    attempts = AttemptLog(layout.generation_log, writer)
    failures: list[str] = []
    for index, (plan, spec) in enumerate(pending):
        if index and pause_s:
            sleep(pause_s)
        if attempts.spent >= max_cost_usd:
            raise BuildError(f"spend cap ${max_cost_usd:.2f} reached after ${attempts.spent:.4f}")
        hook = attempts.hook(plan.case.case_id, spec.document_id)
        try:
            generated = generate_document(spec, plan.patient_id, writer, on_attempt=hook)
        except GenerationError as error:
            # Keep going: one stubborn note shouldn't block the other notes. A rerun retries it.
            failures.append(str(error))
            continue
        save_note(layout, plan.case.case_id, generated)
    if failures:
        raise BuildError(
            f"{len(failures)} note(s) failed validation (spent ${attempts.spent:.4f}); rerun to "
            "retry them:\n- " + "\n- ".join(failures)
        )
    return attempts.spent


class AttemptLog:
    """Appends one JSON line per model attempt and keeps the running spend."""

    def __init__(self, path: Path, writer: NoteWriter) -> None:
        self.path = path
        self.writer = writer
        self.spent = 0.0

    def hook(self, case_id: str, document_id: str) -> AttemptHook:
        """A callback for ``generate_document`` with this note's ids bound in."""

        def record(attempt: int, usage: Usage | None, problems: list[str]) -> None:
            self.record(case_id, document_id, attempt, usage, problems)

        return record

    def record(
        self,
        case_id: str,
        document_id: str,
        attempt: int,
        usage: Usage | None,
        problems: list[str],
    ) -> None:
        cost = usage.cost_usd if usage else 0.0
        self.spent += cost
        row = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "case_id": case_id,
            "document_id": document_id,
            "attempt": attempt,
            "ok": not problems,
            "problems": problems[:10],
            "model_id": self.writer.model_id,
            "prompt_version": self.writer.prompt_version,
            "tokens_in": usage.tokens_in if usage else 0,
            "tokens_out": usage.tokens_out if usage else 0,
            "cost_usd": round(cost, 6),
            "latency_ms": usage.latency_ms if usage else 0,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        log_event(
            log,
            "casegen_note_attempt",
            case_id=case_id,
            step="casegen_note",
            model_id=row["model_id"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            cost_usd=row["cost_usd"],
            latency_ms=row["latency_ms"],
            prompt_version=row["prompt_version"],
            document_id=document_id,
            attempt=attempt,
            ok=not problems,
        )


def save_note(layout: Layout, case_id: str, generated: GeneratedDocument) -> None:
    directory = layout.documents_dir(case_id)
    directory.mkdir(parents=True, exist_ok=True)
    layout.note_path(case_id, generated.document_id).write_text(generated.text, encoding="utf-8")
    manifest = read_manifest(layout, case_id)
    manifest[generated.document_id] = NoteRecord(
        spec_sha256=generated.spec_sha256,
        model_id=generated.model_id,
        prompt_version=generated.prompt_version,
        attempts=generated.attempts,
        cost_usd=round(generated.cost_usd, 6),
    )
    _write_json(
        layout.manifest_path(case_id),
        {doc_id: record.model_dump() for doc_id, record in sorted(manifest.items())},
    )


# ---------------------------------------------------------------------------------------------
# Assembly (free and deterministic)
# ---------------------------------------------------------------------------------------------


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_texts(plan: CasePlan, layout: Layout) -> dict[str, str]:
    """The saved notes for one case; fails if any is missing or stale."""
    manifest = read_manifest(layout, plan.case.case_id)
    texts = {}
    for spec in plan.documents:
        record = manifest.get(spec.document_id)
        path = layout.note_path(plan.case.case_id, spec.document_id)
        if record is None or not path.exists():
            raise BuildError(f"{spec.document_id}: no saved note; run generate")
        if record.spec_sha256 != spec.sha256():
            raise BuildError(f"{spec.document_id}: note is stale (spec changed); run generate")
        texts[spec.document_id] = path.read_text(encoding="utf-8")
    return texts


def label(plan: CasePlan) -> dict[str, Any]:
    """label.json exactly as EVAL_SPEC section 3 specifies, from the hand-written scenario."""
    case = plan.case
    return {
        "case_id": case.case_id,
        "scenario": case.scenario,
        "policy_id": case.policy_id,
        "hcpcs": case.hcpcs,
        "expected_outcome": case.expected.outcome,
        "expected_criteria": criteria_as_tri(case.expected),
        "expected_reason_codes": list(case.expected.reason_codes),
        "expected_facts": expected_facts(plan),
        "adversarial": case.adversarial,
        "base_scenario": case.base_scenario,
    }


def diagnoses(plan: CasePlan) -> list[tuple[str, str]]:
    """The provider's ICD-10-CM codes on the Claim: primary first."""
    facts = plan.case.facts
    if plan.case.policy_id == CPAP:
        return [OSA, *(COMORBIDITY_CODES[c] for c in facts.comorbidities)]
    return [COPD, *(GROUP2_CODES[c] for c in facts.group2)]


def chart_bundle(plan: CasePlan, resources: ChartResources) -> dict[str, Any]:
    return {
        "resourceType": "Bundle",
        "id": f"chart-{plan.case.case_id}",
        "type": "collection",
        "entry": [{"fullUrl": full_url(r), "resource": r} for r in resources.all()],
    }


def request_bundle(plan: CasePlan, resources: ChartResources) -> dict[str, Any]:
    organizations = {org["id"]: org for org in resources.organizations}
    provider = "org-hospital" if plan.timeline.discharge else "org-clinic"
    supporting = [*resources.documents, *resources.observations]
    referenced = {
        reference.split("/", 1)[1] for resource in supporting for reference in _references(resource)
    }
    return build_request_bundle(
        case_id=plan.case.case_id,
        created=plan.timeline.request.isoformat(),
        hcpcs=plan.case.hcpcs,
        diagnoses=diagnoses(plan),
        patient=resources.patient,
        coverage=resources.coverage,
        insurer=organizations["org-health-plan"],
        provider=organizations[provider],
        practitioner=resources.practitioner,
        supporting=supporting,
        extra=[
            *(e for e in resources.encounters if e["id"] in referenced),
            *(o for o in resources.organizations if o["id"] in referenced),
        ],
    )


def _references(resource: Mapping[str, Any]) -> list[str]:
    """Every ``{"reference": ...}`` value inside a resource."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            value = node.get("reference")
            if isinstance(value, str):
                found.append(value)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(resource)
    return found


def allocate_sample(group_sizes: Mapping[str, int], total: int) -> dict[str, int]:
    """Stratified sample sizes: at least one per group, the rest by largest remainder."""
    if total < len(group_sizes):
        raise ValueError("sample is smaller than the number of groups")
    grand = sum(group_sizes.values())
    quotas = {group: total * size / grand for group, size in group_sizes.items()}
    counts = {group: max(1, int(quota)) for group, quota in quotas.items()}
    groups = list(group_sizes)
    while sum(counts.values()) < total:
        # Ties go to the group listed first, so the result never depends on dict hashing.
        best = max(groups, key=lambda g: (quotas[g] - counts[g], -groups.index(g)))
        counts[best] += 1
    return counts


def review_sample(plans: list[CasePlan], seed: int) -> list[CasePlan]:
    by_group: dict[str, list[CasePlan]] = {group: [] for group in GROUP_ORDER}
    for plan in plans:
        by_group[plan.case.group].append(plan)
    sizes = allocate_sample({g: len(p) for g, p in by_group.items() if p}, REVIEW_SAMPLE_SIZE)
    rng = random.Random(f"{seed}:review-sample")
    chosen = []
    for group, count in sizes.items():
        chosen.extend(rng.sample(by_group[group], count))
    return sorted(chosen, key=lambda plan: plan.case.case_id)


def assemble(plans: list[CasePlan], layout: Layout, seed: int) -> int:
    """Write every case's bundles and label, the index and the review sample.

    Re-validates every note and every case first; nothing is written if anything fails.
    Returns the number of cases.
    """
    problems: list[str] = []
    texts_by_case: dict[str, dict[str, str]] = {}
    for plan in plans:
        texts = load_texts(plan, layout)
        texts_by_case[plan.case.case_id] = texts
        for spec in plan.documents:
            problems += [
                f"{spec.document_id}: {p}" for p in validate_document(spec, texts[spec.document_id])
            ]
        problems += validate_case(plan.case, plan.timeline, plan.documents, texts)
    if problems:
        raise BuildError("validation failed:\n- " + "\n- ".join(problems))

    index_rows = []
    for plan in plans:
        case_id = plan.case.case_id
        resources = chart_resources(plan, texts_by_case[case_id])
        request = request_bundle(plan, resources)
        parse_pas_request(request)  # the request must pass our own intake validation
        _write_json(layout.case_dir(case_id) / "request_bundle.json", request)
        _write_json(layout.case_dir(case_id) / "chart_bundle.json", chart_bundle(plan, resources))
        _write_json(layout.case_dir(case_id) / "label.json", label(plan))
        index_rows.append(
            {
                "case_id": case_id,
                "scenario": plan.case.scenario,
                "group": plan.case.group,
                "policy_id": plan.case.policy_id,
                "hcpcs": plan.case.hcpcs,
                "patient_id": plan.patient_id,
                "base_patient_id": plan.base_patient.patient_id,
                "request_date": plan.timeline.request.isoformat(),
                "expected_outcome": plan.case.expected.outcome,
                "expected_reason_codes": list(plan.case.expected.reason_codes),
                "adversarial": plan.case.adversarial,
                "base_scenario": plan.case.base_scenario,
                "documents": [spec.document_id for spec in plan.documents],
                "noise_documents": len(plan.noise),
            }
        )
    layout.index.write_text("".join(json.dumps(row) + "\n" for row in index_rows), encoding="utf-8")
    _write_review_sample(review_sample(plans, seed), layout)
    return len(plans)


OWNER_COLUMNS = (
    "owner_label_correct (yes/no)",
    "owner_notes_realistic (1-5)",
    "owner_comments",
)


def _existing_reviews(path: Path) -> dict[str, list[str]]:
    """The owner's answers already in the sheet, by case id.

    ``make cases`` re-assembles every run; without this, a rerun would blank a finished review.
    """
    if not path.exists():
        return {}
    with path.open(encoding="utf-8", newline="") as handle:
        return {
            row["case_id"]: [row.get(column) or "" for column in OWNER_COLUMNS]
            for row in csv.DictReader(handle)
        }


def _write_review_sample(sample: list[CasePlan], layout: Layout) -> None:
    letters = {"T": "T", "F": "F", "U": "U"}
    reviews = _existing_reviews(layout.review_sample)
    with layout.review_sample.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "case_id",
                "scenario",
                "expected_outcome",
                "expected_criteria",
                "expected_reason_codes",
                "adversarial",
                "documents",
                *OWNER_COLUMNS,
            ]
        )
        for plan in sample:
            expected = plan.case.expected
            criteria = (
                " ".join(letters[v] for v in expected.criteria.values())
                if expected.criteria
                else "not evaluated"
            )
            docs = "; ".join(
                str(layout.note_path(plan.case.case_id, spec.document_id).relative_to(layout.root))
                for spec in plan.documents
            )
            writer.writerow(
                [
                    plan.case.case_id,
                    plan.case.scenario,
                    expected.outcome,
                    criteria,
                    " ".join(expected.reason_codes) or "none",
                    plan.case.adversarial or "",
                    docs,
                    *reviews.get(plan.case.case_id, [""] * len(OWNER_COLUMNS)),
                ]
            )


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    estimate_cmd = sub.add_parser("estimate", help="count pending notes and estimate their cost")
    estimate_cmd.add_argument("--model", default=None, help="alias in config/models.yaml")
    generate = sub.add_parser("generate", help="write pending notes with the model, then assemble")
    generate.add_argument("--model", default=None, help="alias in config/models.yaml")
    generate.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    generate.add_argument("--max-cost", type=float, default=5.0, help="USD cap for this run")
    generate.add_argument(
        "--limit", type=int, default=None, help="write at most N notes (a trial run; no assembly)"
    )
    generate.add_argument(
        "--pause", type=float, default=2.0, help="seconds between notes (low model quotas)"
    )
    sub.add_parser("assemble", help="write bundles, labels, index and review sample (free)")
    args = parser.parse_args(argv)
    configure_json_logging()

    settings = Settings()
    alias = getattr(args, "model", None) or settings.pa_model_default
    model = load_models().models[alias]
    layout = Layout(CASES_DIR)
    warehouse = Warehouse()
    try:
        plans = make_plans(WarehousePool(warehouse))
    finally:
        warehouse.close()
    seed = load_scenarios().seed

    if args.command == "assemble":
        count = assemble(plans, layout, seed)
        print(f"assembled {count} cases in {layout.generated}")
        return 0

    prompt = load_prompt()
    pending = pending_documents(plans, layout)
    if getattr(args, "limit", None) is not None:
        pending = pending[: args.limit]
    estimate = estimate_cost([spec for _, spec in pending], prompt, model)
    print(f"{len(plans)} cases; {estimate.describe()}")
    if args.command == "estimate":
        return 0
    if pending:
        if not args.yes and input("Call the model now? [y/N] ").strip().lower() != "y":
            print("Stopped before any model call.")
            return 1
        chat = BedrockChat(make_bedrock_client(settings), model)
        writer = BedrockNoteWriter(chat, prompt)
        spent = generate_notes(pending, writer, layout, args.max_cost, pause_s=args.pause)
        print(f"generated {len(pending)} notes for ${spent:.4f}")
    remaining = len(pending_documents(plans, layout))
    if remaining:
        print(f"{remaining} notes still pending; not assembling yet")
        return 0
    count = assemble(plans, layout, seed)
    print(f"assembled {count} cases in {layout.generated}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
