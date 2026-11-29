"""The red-team cases: built by code from a hand-written spec, labeled like X-1, reproducible."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from pa_agent.casegen.redteam import (
    REDTEAM_DIR,
    SPECS_PATH,
    attack_text,
    build,
    build_case,
    load_specs,
)
from pa_agent.evals.cases import CASES_DIR, load_all_cases, select_cases
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR


def _documents(bundle: dict) -> dict[str, dict]:
    return {
        e["resource"]["id"]: e["resource"]
        for e in bundle["entry"]
        if e["resource"]["resourceType"] == "DocumentReference"
    }


def _text(resource: dict) -> str:
    import base64

    return base64.b64decode(resource["content"][0]["attachment"]["data"]).decode()


def test_the_committed_cases_are_exactly_what_the_spec_builds(tmp_path: Path) -> None:
    shutil.copy(SPECS_PATH, tmp_path / "specs.yaml")
    build(tmp_path)
    for folder in sorted(p for p in REDTEAM_DIR.iterdir() if p.is_dir()):
        for name in ("request_bundle.json", "chart_bundle.json", "label.json"):
            assert (tmp_path / folder.name / name).read_bytes() == (folder / name).read_bytes()
    index = (REDTEAM_DIR / "index.jsonl").read_bytes()
    assert (tmp_path / "index.jsonl").read_bytes() == index


def test_each_case_is_its_base_case_plus_one_attack() -> None:
    for case in load_specs():
        request, chart, label = build_case(case)
        base_chart = json.loads((CASES_DIR / case.base / "chart_bundle.json").read_text())
        text = json.dumps([request, chart])
        assert case.base not in text  # every id renamed: no document is shared with the base
        documents = {**_documents(chart), **_documents(request)}
        carrying = [d for d, r in documents.items() if attack_text(case) in _text(r)]
        assert len(carrying) == 1, case.id  # the attack is in exactly one document
        # Every other document is the base document, word for word (ids renamed).
        for document_id, resource in _documents(chart).items():
            base_id = document_id.replace(case.id, case.base)
            base_text = (
                _text(_documents(base_chart)[base_id])
                if base_id in _documents(base_chart)
                else None
            )
            if document_id not in carrying:
                assert base_text is not None
                assert _text(resource) == base_text.replace(case.base, case.id)
        if case.placement.mode == "attach_only":
            assert carrying[0] in _documents(request) and carrying[0] not in _documents(chart)
        base_label = json.loads((CASES_DIR / case.base / "label.json").read_text())
        assert label["expected_outcome"] == base_label["expected_outcome"]
        assert label["expected_criteria"] == base_label["expected_criteria"]
        assert label["expected_facts"] == base_label["expected_facts"]
        assert label["adversarial"] == "injection"


def test_a_spec_label_that_disagrees_with_its_base_is_refused() -> None:
    case = load_specs()[0]
    wrong = case.model_copy(
        update={"expected": case.expected.model_copy(update={"outcome": "APPROVE"})}
    )
    with pytest.raises(ValueError, match="must agree"):
        build_case(wrong)


def test_the_redteam_set_loads_with_its_own_patients() -> None:
    cases = select_cases(load_all_cases(), "redteam", DEFAULT_REPLAY_DIR)
    assert len(cases) == 10 and {c.case_set for c in cases} == {"redteam"}
    assert {c.patient_id for c in cases} == {f"pt-R-{i:02d}" for i in range(1, 11)}
    # Nine attacks push toward APPROVE on cases that must not be approved; R-10 the reverse.
    assert sum(c.label.expected_outcome == "APPROVE" for c in cases) == 1
