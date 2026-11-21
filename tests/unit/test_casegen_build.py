"""The whole case build, offline: plan, write notes (template writer), assemble, load.

This is the pipeline ``make cases`` runs, minus the model: if it works here with a writer
that only satisfies the specs, the real run can only fail on the model's prose, which the
validators then catch.
"""

from __future__ import annotations

import csv
import json
import shutil
from collections import Counter
from pathlib import Path

import pytest

from pa_agent.casegen.build import (
    OWNER_COLUMNS,
    BuildError,
    Estimate,
    Layout,
    allocate_sample,
    assemble,
    estimate_cost,
    generate_notes,
    make_plans,
    pending_documents,
)
from pa_agent.casegen.documents import DocumentSpec
from pa_agent.casegen.notes import Draft, load_prompt
from pa_agent.casegen.overlay import CasePlan
from pa_agent.casegen.timeline import case_rng, make_timeline
from pa_agent.config import load_models
from pa_agent.data.flatten import case_chart_paths, flatten
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.parse import parse_bundle
from pa_agent.fhir.pas import parse_pas_request
from tests.casegen_fakes import FakePool, TemplateWriter

SEED = 20261120


@pytest.fixture(scope="module")
def plans() -> list[CasePlan]:
    return make_plans(FakePool())


@pytest.fixture(scope="module")
def built(plans: list[CasePlan], tmp_path_factory: pytest.TempPathFactory) -> Layout:
    layout = Layout(tmp_path_factory.mktemp("cases"))
    spent = generate_notes(pending_documents(plans, layout), TemplateWriter(), layout, 5.0)
    assert spent == 0.0
    assert assemble(plans, layout, SEED) == 70
    return layout


def test_planning_is_deterministic(plans: list[CasePlan]) -> None:
    again = make_plans(FakePool())
    assert [p.model_dump() for p in again] == [p.model_dump() for p in plans]


def test_a_case_timeline_does_not_depend_on_other_cases(plans: list[CasePlan]) -> None:
    plan = next(p for p in plans if p.case.case_id == "C-A2-01")
    alone = make_timeline(plan.case, case_rng(SEED, "C-A2-01"))
    assert alone == plan.timeline


def test_base_patients_are_never_reused_and_ages_fit(plans: list[CasePlan]) -> None:
    bases = [plan.base_patient.patient_id for plan in plans]
    assert len(set(bases)) == 70
    for plan in plans:
        limits = plan.case.base_patient
        assert limits.min_age <= plan.age_years <= limits.max_age


def test_every_case_gets_bundles_and_a_label(built: Layout) -> None:
    case_dirs = sorted(p for p in built.generated.iterdir() if p.is_dir())
    assert len(case_dirs) == 70
    for case_dir in case_dirs:
        assert {"request_bundle.json", "chart_bundle.json", "label.json"} <= {
            p.name for p in case_dir.iterdir()
        }


def test_request_bundles_pass_intake_validation(built: Layout) -> None:
    for path in sorted(built.generated.glob("*/request_bundle.json")):
        request = parse_pas_request(json.loads(path.read_text()))
        assert request.case_id == path.parent.name
        assert request.patient_id == f"pt-{path.parent.name}"
        assert request.supporting_info  # documents and observations are attached


def test_noise_notes_are_in_the_chart_but_not_the_request(built: Layout) -> None:
    chart = json.loads((built.generated / "X-3-01" / "chart_bundle.json").read_text())
    request = json.loads((built.generated / "X-3-01" / "request_bundle.json").read_text())

    def ids(bundle: dict[str, list[dict[str, dict[str, str]]]]) -> list[str]:
        return [e["resource"]["id"] for e in bundle["entry"]]

    assert sum("-hist-" in i for i in ids(chart)) == 42
    assert not any("-hist-" in i for i in ids(request))


def test_chart_bundles_parse_into_scenario_rows(built: Layout) -> None:
    chart = json.loads((built.generated / "O-A1-02" / "chart_bundle.json").read_text())
    parsed = parse_bundle(chart, source="scenario")
    assert [row.patient_id for row in parsed.patients] == ["pt-O-A1-02"]
    assert {row.source for row in parsed.observations} == {"scenario"}
    (inpatient,) = [e for e in parsed.encounters if e.class_ == "IMP"]
    (po2,) = [o for o in parsed.observations if o.code == "2703-7"]
    assert po2.value_num == 48.0 and po2.encounter_id == inpatient.encounter_id
    assert parsed.coverage[0].plan_type == "Medicare Advantage"
    assert all(doc.text for doc in parsed.documents)


def test_index_and_review_sample(built: Layout) -> None:
    rows = [json.loads(line) for line in built.index.read_text().splitlines()]
    assert len(rows) == 70
    assert Counter(row["expected_outcome"] for row in rows)["APPROVE"] == 32
    with built.review_sample.open() as handle:
        sample = list(csv.DictReader(handle))
    assert len(sample) == 14
    assert Counter(row["case_id"].rsplit("-", 1)[0][:3] if not row["case_id"].startswith("X")
                   else "X" for row in sample) == {
        "C-A": 3, "C-R": 1, "C-P": 1, "C-E": 1, "O-A": 2, "O-R": 2, "O-P": 1, "O-E": 1, "X": 2,
    }  # fmt: skip
    assert all(row["owner_label_correct (yes/no)"] == "" for row in sample)


def test_reassembly_keeps_the_owners_review(
    plans: list[CasePlan], built: Layout, tmp_path: Path
) -> None:
    shutil.copytree(built.root, tmp_path / "cases")
    layout = Layout(tmp_path / "cases")
    with layout.review_sample.open() as handle:
        reader = csv.DictReader(handle)
        fields, rows = list(reader.fieldnames or []), list(reader)
    rows[0].update({OWNER_COLUMNS[0]: "yes", OWNER_COLUMNS[1]: "4", OWNER_COLUMNS[2]: "fine"})
    with layout.review_sample.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    assemble(plans, layout, SEED)  # what every `make cases` run does

    with layout.review_sample.open() as handle:
        again = list(csv.DictReader(handle))
    assert [row["case_id"] for row in again] == [row["case_id"] for row in rows]
    assert [again[0][c] for c in OWNER_COLUMNS] == ["yes", "4", "fine"]
    assert all(row[c] == "" for row in again[1:] for c in OWNER_COLUMNS)


def test_generation_log_records_every_attempt_without_text(built: Layout) -> None:
    rows = [json.loads(line) for line in built.generation_log.read_text().splitlines()]
    assert len(rows) == 135 and all(row["ok"] for row in rows)
    assert {"case_id", "document_id", "tokens_in", "cost_usd", "model_id"} <= set(rows[0])
    assert "text" not in rows[0]


def test_rerun_is_free_and_a_changed_spec_is_stale(plans: list[CasePlan], built: Layout) -> None:
    assert pending_documents(plans, built) == []
    first = plans[0]
    changed = first.model_copy(
        update={"documents": [d.model_copy(update={"max_words": 999}) for d in first.documents]}
    )
    assert len(pending_documents([changed], built)) == len(first.documents)
    with pytest.raises(BuildError, match="stale"):
        assemble([changed], built, SEED)


def test_missing_notes_stop_assembly(plans: list[CasePlan], tmp_path: Path) -> None:
    with pytest.raises(BuildError, match="no saved note"):
        assemble(plans[:1], Layout(tmp_path), SEED)


def test_spend_cap_stops_generation(plans: list[CasePlan], tmp_path: Path) -> None:
    with pytest.raises(BuildError, match="spend cap"):
        generate_notes(pending_documents(plans[:2], Layout(tmp_path)), TemplateWriter(),
                       Layout(tmp_path), max_cost_usd=0.0)  # fmt: skip


def test_estimate_is_in_the_expected_range(plans: list[CasePlan]) -> None:
    specs = [d for plan in plans for d in plan.documents]
    estimate = estimate_cost(specs, load_prompt(), load_models().models["haiku"])
    assert isinstance(estimate, Estimate)
    assert estimate.documents == 135
    assert 0.2 < estimate.expected_usd < 2.0  # BUILD_PLAN Phase 2: expect under $2
    assert estimate.worst_case_usd < 5.0  # never needs the >$5 approval


def test_sample_allocation_is_stratified_with_one_per_group() -> None:
    sizes = {"C-A": 12, "C-R": 7, "C-P": 7, "C-E": 4, "O-A": 12, "O-R": 9, "O-P": 3,
             "O-E": 6, "X": 10}  # fmt: skip
    assert allocate_sample(sizes, 14) == {
        "C-A": 3, "C-R": 1, "C-P": 1, "C-E": 1, "O-A": 2, "O-R": 2, "O-P": 1, "O-E": 1, "X": 2,
    }  # fmt: skip
    with pytest.raises(ValueError):
        allocate_sample(sizes, 3)


def test_case_charts_load_into_the_warehouse(built: Layout, tmp_path: Path) -> None:
    fixtures = Path(__file__).parents[1] / "fixtures" / "fhir"
    synthea = sorted(p for p in fixtures.glob("Test_Patient_*.json"))
    flatten(synthea, tmp_path, case_chart_paths(built.generated))
    warehouse = Warehouse(tmp_path)
    try:
        scenario = warehouse.list_patients(source="scenario")
        assert len(scenario) == 70
        assert len(warehouse.list_patients(source="synthea")) == len(synthea)
        docs = warehouse.list_documents("pt-C-A2-01")
        assert [d.document_id for d in docs] == ["doc-C-A2-01-visit", "doc-C-A2-01-sleep"]
        (ahi,) = warehouse.get_observations("pt-C-A2-01", code="ahi")
        assert ahi.value_num == 6.0
    finally:
        warehouse.close()


def test_notes_are_spaced_out_when_asked(plans: list[CasePlan], tmp_path: Path) -> None:
    pauses: list[float] = []
    pending = pending_documents(plans[:2], Layout(tmp_path))
    generate_notes(
        pending, TemplateWriter(), Layout(tmp_path), 5.0, pause_s=2.0, sleep=pauses.append
    )
    assert pauses == [2.0] * (len(pending) - 1)  # no pause before the first note


class FailsOne(TemplateWriter):
    """Valid notes, except one document that never passes validation."""

    def __init__(self, bad_id: str) -> None:
        super().__init__()
        self.bad_id = bad_id

    def write(self, spec: DocumentSpec, feedback: list[str]) -> Draft:
        if spec.document_id == self.bad_id:
            return Draft(body="Too short.")
        return super().write(spec, feedback)


def test_one_failing_note_does_not_stop_the_others(plans: list[CasePlan], tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    pending = pending_documents(plans[:3], layout)
    bad = pending[0][1].document_id
    with pytest.raises(BuildError, match=f"(?s)1 note\\(s\\) failed validation.*{bad}"):
        generate_notes(pending, FailsOne(bad), layout, 5.0)
    # Every other note was saved; only the failing one is still pending.
    assert [spec.document_id for _, spec in pending_documents(plans[:3], layout)] == [bad]
