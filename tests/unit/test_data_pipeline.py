"""FHIR parsing, Parquet flattening and warehouse queries, on a tiny synthetic fixture."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from pa_agent.data.flatten import checksums, flatten, patient_bundle_paths
from pa_agent.data.tables import TABLES, arrow_schema
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.parse import ParsedBundle, decode_attachment, parse_bundle, ref_id

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "fhir"
MAIN = FIXTURES / "Test_Patient_p-0002.json"


@pytest.fixture(scope="module")
def parsed() -> ParsedBundle:
    return parse_bundle(json.loads(MAIN.read_text()))


@pytest.fixture
def warehouse_dir(tmp_path: Path) -> Path:
    flatten(patient_bundle_paths(FIXTURES), tmp_path)
    return tmp_path


# --- parsing ----------------------------------------------------------------------------------


def test_patient_demographics(parsed: ParsedBundle) -> None:
    (patient,) = parsed.patients
    assert (patient.patient_id, patient.birth_date, patient.sex) == ("p-0002", "1961-04-09", "male")
    assert patient.race == "White"  # from the US Core "text" sub-extension
    assert patient.ethnicity == "Not Hispanic or Latino"  # falls back to the OMB category
    assert patient.state == "MA"
    assert patient.source == "synthea"


def test_encounter_class_and_reason(parsed: ParsedBundle) -> None:
    inpatient = next(e for e in parsed.encounters if e.encounter_id == "enc-2")
    assert inpatient.class_ == "IMP"
    assert inpatient.reason_code == "13645005"
    assert inpatient.patient_id == "p-0002"  # urn:uuid: prefix stripped


def test_condition_status_and_abatement(parsed: ParsedBundle) -> None:
    resolved = next(c for c in parsed.conditions if c.condition_id == "cond-2")
    assert resolved.clinical_status == "resolved"
    assert resolved.abatement == "2020-02-15T00:00:00-05:00"


def test_observation_value_shapes(parsed: ParsedBundle) -> None:
    by_id = {o.observation_id: o for o in parsed.observations}
    assert (by_id["obs-b"].value_num, by_id["obs-b"].value_unit) == (178.2, "cm")
    assert by_id["obs-a"].value_text == "Never smoked tobacco (finding)"
    assert by_id["obs-c"].value_num is None  # component-only observation
    assert by_id["obs-c"].performer_type == "Practitioner"


def test_procedure_uses_period_start(parsed: ParsedBundle) -> None:
    assert parsed.procedures[0].performed == "2026-01-05T09:15:00-05:00"


def test_document_text_is_decoded_and_linked(parsed: ParsedBundle) -> None:
    note = next(d for d in parsed.documents if d.document_id == "doc-1")
    assert "Falls asleep at work most afternoons" in note.text
    assert note.author_role == "practitioner"
    assert note.encounter_id == "enc-1"


def test_bad_base64_gives_empty_note(parsed: ParsedBundle) -> None:
    broken = next(d for d in parsed.documents if d.document_id == "doc-0")
    assert broken.text == ""
    assert broken.patient_id == "p-0002"  # "Patient/<id>" style reference


def test_claim_items_and_total(parsed: ParsedBundle) -> None:
    (claim,) = parsed.claims
    assert claim.item_codes == ["185349003", "430193006"]
    assert claim.total == 215.5


def test_coverage_comes_from_the_eob_contained_coverage(parsed: ParsedBundle) -> None:
    (coverage,) = parsed.coverage
    assert coverage.coverage_id == "eob-1-coverage"
    assert (coverage.payer, coverage.plan_type) == ("Medicare", "Medicare")
    assert coverage.start == "2026-01-05T09:30:00-05:00"


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ({"reference": "urn:uuid:abc"}, "abc"),
        ({"reference": "Patient/abc"}, "abc"),
        ({"display": "no reference"}, None),
        (None, None),
    ],
)
def test_ref_id(reference: dict[str, str] | None, expected: str | None) -> None:
    assert ref_id(reference) == expected


def test_decode_attachment_without_data() -> None:
    assert decode_attachment({}) == ""


# --- flattening -------------------------------------------------------------------------------


def test_hospital_and_practitioner_exports_are_skipped() -> None:
    names = [path.name for path in patient_bundle_paths(FIXTURES)]
    assert names == ["Test_Patient_p-0001.json", "Test_Patient_p-0002.json"]


def test_every_table_is_written_with_the_spec_columns(warehouse_dir: Path) -> None:
    for name, (model, _) in TABLES.items():
        table = pq.read_table(warehouse_dir / f"{name}.parquet")
        assert table.schema.equals(arrow_schema(model)), name
    encounters = pq.read_table(warehouse_dir / "encounters.parquet")
    assert "class" in encounters.column_names


def test_rows_are_sorted_by_primary_key(warehouse_dir: Path) -> None:
    observations = pq.read_table(warehouse_dir / "observations.parquet")
    assert observations.column("observation_id").to_pylist() == ["obs-a", "obs-b", "obs-c"]
    patients = pq.read_table(warehouse_dir / "patients.parquet")
    assert patients.column("patient_id").to_pylist() == ["p-0001", "p-0002"]


def test_flattening_is_byte_for_byte_reproducible(tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    flatten(patient_bundle_paths(FIXTURES), first)
    flatten(reversed(patient_bundle_paths(FIXTURES)), second)  # input order must not matter
    assert checksums(first) == checksums(second)
    assert len(checksums(first)) == len(TABLES)


def test_tables_with_no_rows_are_still_written(tmp_path: Path) -> None:
    counts = flatten([FIXTURES / "Test_Patient_p-0001.json"], tmp_path)
    assert counts["patients"] == 1
    assert counts["observations"] == 0
    assert pq.read_table(tmp_path / "observations.parquet").num_rows == 0


# --- warehouse queries ------------------------------------------------------------------------


def test_patient_lookup(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    patient = warehouse.get_patient("p-0002")
    assert patient is not None and patient.birth_date == "1961-04-09"
    assert warehouse.get_patient("nobody") is None
    warehouse.close()


def test_conditions_active_only_by_default(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    assert [c.condition_id for c in warehouse.get_conditions("p-0002")] == ["cond-1"]
    assert len(warehouse.get_conditions("p-0002", active_only=False)) == 2


def test_observation_filters(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    assert len(warehouse.get_observations("p-0002")) == 3
    assert [o.observation_id for o in warehouse.get_observations("p-0002", code="8302-2")] == [
        "obs-b"
    ]
    assert len(warehouse.get_observations("p-0002", category="vital-signs")) == 2
    assert [o.observation_id for o in warehouse.get_observations("p-0002", since="2025-01-01")] == [
        "obs-b",
        "obs-c",
    ]


def test_documents_list_then_read(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    summaries = warehouse.list_documents("p-0002")
    assert [s.document_id for s in summaries] == ["doc-0", "doc-1"]  # ordered by date
    note = warehouse.get_document("doc-1")
    assert note is not None and summaries[1].length == len(note.text)
    assert warehouse.get_document("missing") is None


def test_encounters_in_time_order(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    assert [e.encounter_id for e in warehouse.get_encounters("p-0002")] == ["enc-2", "enc-1"]


@pytest.mark.parametrize("attack", ["x' OR '1'='1", "p-0002' --", "'; DROP TABLE patients; --"])
def test_parameters_are_never_interpreted_as_sql(warehouse_dir: Path, attack: str) -> None:
    warehouse = Warehouse(warehouse_dir)
    assert warehouse.get_patient(attack) is None
    assert warehouse.get_observations(attack) == []
    assert warehouse.get_patient("p-0002") is not None  # still intact


def test_missing_parquet_file_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="make data"):
        Warehouse(tmp_path)


def test_list_patients_by_source_and_documents_with_text(warehouse_dir: Path) -> None:
    warehouse = Warehouse(warehouse_dir)
    everyone = warehouse.list_patients()
    assert [p.patient_id for p in everyone] == sorted(p.patient_id for p in everyone)
    assert warehouse.list_patients(source="synthea") == everyone
    assert warehouse.list_patients(source="scenario") == []
    documents = warehouse.get_documents("p-0002")
    assert [d.document_id for d in documents] == ["doc-0", "doc-1"]
    assert documents[1].text  # full text, unlike list_documents
    warehouse.close()


def test_warehouse_pool_offers_synthea_patients_and_their_notes(warehouse_dir: Path) -> None:
    from pa_agent.casegen.overlay import WarehousePool

    warehouse = Warehouse(warehouse_dir)
    pool = WarehousePool(warehouse)
    patients = pool.patients()
    assert "p-0002" in {p.patient_id for p in patients}
    notes = pool.notes("p-0002")
    assert all(note.date for note in notes)
    warehouse.close()


def test_scenario_source_tags_every_row_and_standalone_coverage_parses() -> None:
    bundle = json.loads(MAIN.read_text())
    bundle["entry"].append(
        {
            "resource": {
                "resourceType": "Coverage",
                "id": "cov-x",
                "beneficiary": {"reference": "Patient/p-0002"},
                "payor": [{"display": "Synthetic Health Plan"}],
                "type": {"text": "Medicare Advantage"},
                "period": {"start": "2026-01-01"},
            }
        }
    )
    parsed = parse_bundle(bundle, source="scenario")
    rows = [row for name in TABLES for row in getattr(parsed, name)]
    assert rows and {row.source for row in rows} == {"scenario"}
    (coverage,) = [c for c in parsed.coverage if c.coverage_id == "cov-x"]
    assert (coverage.patient_id, coverage.payer, coverage.start) == (
        "p-0002",
        "Synthetic Health Plan",
        "2026-01-01",
    )
