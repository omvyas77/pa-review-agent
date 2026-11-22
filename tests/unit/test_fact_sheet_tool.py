"""The record_fact_sheet schema and the parser that gates the model's output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pa_agent.agent.fact_sheet_tool import fact_sheet_tool, parse_fact_sheet
from pa_agent.agent.prompts import chat_prompt, fact_guide_name, text_prompt
from tests.builders import cpap, oxygen


def all_absent() -> dict[str, Any]:
    return {
        "po2_mmhg": {"status": "not_found"},
        "o2_sat_pct": {"status": "not_found"},
        "test_conditions": {"status": "not_found"},
        "test_performer": {"status": "not_found"},
        "ordered_by_treating_practitioner": {"status": "not_found"},
        "test_date": {"status": "not_found"},
        "group2_conditions": {"status": "searched_none_found", "value": []},
    }


def found(value: object) -> dict[str, Any]:
    return {
        "status": "found",
        "value": value,
        "subject": "patient",
        "evidence": [{"document_id": "d", "quote": "q"}],
    }


def test_schema_lists_only_llm_facts_with_typed_values() -> None:
    schema = fact_sheet_tool(oxygen()).input_schema
    assert set(schema["required"]) == set(all_absent())  # no structured facts
    props = schema["properties"]
    assert props["po2_mmhg"]["properties"]["value"] == {"type": "number"}
    assert props["test_date"]["properties"]["value"]["pattern"] == r"^\d{4}-\d{2}-\d{2}$"
    assert "DME_SUPPLIER" in props["test_performer"]["properties"]["value"]["enum"]
    assert "searched_none_found" in props["group2_conditions"]["properties"]["status"]["enum"]
    assert "searched_none_found" not in props["po2_mmhg"]["properties"]["status"]["enum"]


def test_a_valid_sheet_parses() -> None:
    raw = all_absent() | {"po2_mmhg": found(57), "test_performer": found("HOSPITAL")}
    sheet = parse_fact_sheet(oxygen(), raw)
    assert sheet.facts["po2_mmhg"].value == 57
    assert sheet.facts["group2_conditions"].value == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"po2_mmhg": None}, "po2_mmhg: missing"),
        ({"spouse_ahi": {"status": "not_found"}}, "spouse_ahi: not a fact in this policy"),
        (
            {"po2_mmhg": {"status": "found", "value": 57, "subject": "patient"}},
            "needs at least one",
        ),
        ({"po2_mmhg": found("57 mm Hg")}, "po2_mmhg: value must be a number"),
        ({"test_date": found("June 21")}, "must be YYYY-MM-DD"),
        ({"ordered_by_treating_practitioner": found("yes")}, "must be true or false"),
        ({"test_performer": found("NURSE")}, "must be one of"),
        ({"group2_conditions": found(["ASTHMA"])}, "must be a list of"),
        ({"po2_mmhg": {"status": "searched_none_found", "value": []}}, "only for list facts"),
        (
            {"group2_conditions": {"status": "searched_none_found", "value": ["X"]}},
            r"takes the value \[\]",
        ),
        ({"po2_mmhg": {"status": "not_found", "value": 57}}, "a not_found fact takes no value"),
        ({"po2_mmhg": {"status": "found"}}, "po2_mmhg: Value error"),
    ],
)
def test_bad_sheets_are_rejected_with_a_reason(change: dict[str, Any], message: str) -> None:
    raw = all_absent()
    for name, value in change.items():
        if value is None:
            raw.pop(name)
        else:
            raw[name] = value
    with pytest.raises(ValueError, match=message):
        parse_fact_sheet(oxygen(), raw)


def test_an_absent_fact_with_a_quote_is_a_contradiction() -> None:
    """O-P1-01, first recording: edema quoted, but the status said none was found."""
    raw = all_absent()
    raw["group2_conditions"] = {
        "status": "searched_none_found",
        "value": [],
        "evidence": [{"document_id": "doc-O-P1-01-visit", "quote": "Dependent edema ..."}],
    }
    with pytest.raises(ValueError, match="takes no evidence; if a quote shows the fact"):
        parse_fact_sheet(oxygen(), raw)


def test_conflict_candidates_are_type_checked() -> None:
    raw = {
        name: {"status": "not_found"} for name in fact_sheet_tool(cpap()).input_schema["required"]
    }
    raw["ahi_or_rdi"] = {
        "status": "conflict",
        "candidates": [
            {"value": 8, "evidence": [{"document_id": "a", "quote": "AHI 8"}]},
            {"value": "nineteen", "evidence": []},
        ],
    }
    with pytest.raises(ValueError, match="candidate value must be a number.*needs a quote"):
        parse_fact_sheet(cpap(), raw)


def test_prompts_carry_versions_and_sections(tmp_path: Path) -> None:
    for name in ("evidence_system", "extract_facts", "reviewer_summary", "provider_letter"):
        prompt = chat_prompt(name)
        assert prompt.version and "never" in prompt.system.template.lower()
    assert text_prompt(fact_guide_name("NCD-240.4")).version == "facts-cpap-v2"
    (tmp_path / "bad.md").write_text("no version\n")
    with pytest.raises(ValueError, match="version"):
        text_prompt("bad", tmp_path)
    (tmp_path / "nosections.md").write_text("version: x\nbody only\n")
    with pytest.raises(ValueError, match="# System"):
        chat_prompt("nosections", tmp_path)


def _conflict(a: object, b: object) -> dict[str, Any]:
    return {
        "status": "conflict",
        "candidates": [
            {"value": a, "evidence": [{"document_id": "doc-1", "quote": "Type III test"}]},
            {"value": b, "evidence": [{"document_id": "doc-2", "quote": "Type III study"}]},
        ],
    }


def test_a_conflict_whose_documents_agree_is_one_found_fact() -> None:
    """C-E2-01: two reports both say Type III; that is agreement, not a conflict (SPEC 4)."""
    raw = {**all_absent(), "test_performer": _conflict("HOSPITAL", "HOSPITAL")}
    fact = parse_fact_sheet(oxygen(), raw).facts["test_performer"]
    assert (fact.status, fact.value, fact.subject) == ("found", "HOSPITAL", "patient")
    assert [e.document_id for e in fact.evidence] == ["doc-1", "doc-2"]  # both quotes kept


def test_lists_agree_regardless_of_order_and_real_conflicts_stay() -> None:
    raw = {
        **all_absent(),
        "group2_conditions": _conflict(
            ["DEPENDENT_EDEMA_CHF", "PULMONARY_HYPERTENSION_OR_COR_PULMONALE"],
            ["PULMONARY_HYPERTENSION_OR_COR_PULMONALE", "DEPENDENT_EDEMA_CHF"],
        ),
        "po2_mmhg": _conflict(53, 62),
    }
    facts = parse_fact_sheet(oxygen(), raw).facts
    assert facts["group2_conditions"].status == "found"
    assert facts["po2_mmhg"].status == "conflict"


def test_prompts_carry_the_phase_4_extraction_rules() -> None:
    """Guards for two failures in the 70-case run (docs/PROGRESS.md, Phase 4).

    X-3-03 recorded "will be scheduled for polysomnography" as a performed PSG; X-1-04 answered
    "none found" for a documented pulmonary hypertension in a chart with no oxygen test.
    """
    system = chat_prompt("extract_facts").system.template
    assert "planned, ordered, recommended or scheduled is not a test result" in system
    assert "Facts are independent" in system
    assert "only planned, ordered or scheduled is not_found" in text_prompt("facts_ncd_240_4").body
    assert "even when no oxygen test result is documented" in text_prompt("facts_ncd_240_2").body


def _listed(values: list[str], supports: list[str | None]) -> dict[str, Any]:
    return {
        "status": "found",
        "value": values,
        "subject": "patient",
        "evidence": [
            {"document_id": "d", "quote": f"quote {n}", **({"supports": s} if s else {})}
            for n, s in enumerate(supports)
        ],
    }


def test_list_quotes_name_their_value_in_the_schema() -> None:
    props = fact_sheet_tool(oxygen()).input_schema["properties"]
    item = props["group2_conditions"]["properties"]["evidence"]["items"]
    assert "supports" in item["required"]
    assert item["properties"]["supports"]["enum"][0] == "DEPENDENT_EDEMA_CHF"
    assert "supports" not in props["po2_mmhg"]["properties"]["evidence"]["items"]["properties"]


def test_every_listed_value_needs_its_own_quote() -> None:
    """H-O4-02: two values, but only edema was quoted; the unquoted item is now rejected."""
    edema, ph = "DEPENDENT_EDEMA_CHF", "PULMONARY_HYPERTENSION_OR_COR_PULMONALE"
    raw = {**all_absent(), "group2_conditions": _listed([edema, ph], [edema, edema])}
    with pytest.raises(ValueError, match="no quote supports"):
        parse_fact_sheet(oxygen(), raw)
    raw["group2_conditions"] = _listed([edema, ph], [edema, None])  # two values: say which
    with pytest.raises(ValueError, match="every quote needs supports"):
        parse_fact_sheet(oxygen(), raw)
    raw["group2_conditions"] = _listed([edema, ph], [edema, ph])
    assert parse_fact_sheet(oxygen(), raw).facts["group2_conditions"].value == [edema, ph]


def test_a_one_item_list_needs_no_explicit_supports() -> None:
    """O-A3-02: one listed value, quoted, supports left out; code fills it in."""
    ph = "PULMONARY_HYPERTENSION_OR_COR_PULMONALE"
    raw = {**all_absent(), "group2_conditions": _listed([ph], [None])}
    fact = parse_fact_sheet(oxygen(), raw).facts["group2_conditions"]
    assert [e.supports for e in fact.evidence] == [ph]


def test_a_json_string_fact_is_decoded_then_validated() -> None:
    raw = {**all_absent(), "po2_mmhg": json.dumps(found(53))}
    assert parse_fact_sheet(oxygen(), raw).facts["po2_mmhg"].value == 53
    raw["po2_mmhg"] = '[{"value": 53}]'  # malformed: never guessed into a fact
    with pytest.raises(ValueError, match="valid dictionary"):
        parse_fact_sheet(oxygen(), raw)
