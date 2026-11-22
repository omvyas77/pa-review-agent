"""Document specs and validators: what each note must and must not say, and the checks.

The validator is the label's safety net, so each rule gets a test that a bad draft is caught.
A second group checks the specs themselves: every spec must be satisfiable (no required phrase
contains a forbidden term), and the scenario-specific rules are the right ones.
"""

from __future__ import annotations

from datetime import date

import pytest

from pa_agent.casegen.build import make_plans
from pa_agent.casegen.documents import (
    HOURLY,
    INJECTION_TEXT,
    PERCENT,
    PO2,
    DocumentSpec,
    Term,
    ValueGuard,
)
from pa_agent.casegen.notes import render_document
from pa_agent.casegen.overlay import CasePlan
from pa_agent.casegen.validate import guard_values, term_found, validate_document
from tests.casegen_fakes import FakePool, TemplateWriter


@pytest.fixture(scope="module")
def plans() -> dict[str, CasePlan]:
    return {plan.case.case_id: plan for plan in make_plans(FakePool())}


def spec(**overrides: object) -> DocumentSpec:
    base: dict[str, object] = {
        "document_id": "doc-T-01-sleep",
        "case_id": "T-01",
        "kind": "sleep_study_report",
        "title": "SLEEP STUDY REPORT",
        "date": date(2026, 5, 1),
        "author": "Interpreting sleep physician",
        "author_reference": "Organization/org-sleep-center",
        "type_system": "urn:pa-agent:local",
        "type_code": "sleep-study-report",
        "type_display": "Sleep study report",
        "encounter_id": None,
        "patient_line": "50-year-old male",
        "content": [],
        "required": ["AHI 9 events/hour"],
        "forbidden": [Term(text="hypertension"), Term(text="TIA", whole_word=True)],
        "guards": [ValueGuard(name="hourly index", pattern=HOURLY, allowed=[9.0])],
        "allowed_dates": [date(2026, 5, 1)],
        "min_words": 10,
        "max_words": 100,
    }
    return DocumentSpec.model_validate({**base, **overrides})


GOOD = "Diagnostic study. Result: AHI 9 events/hour on 2026-05-01. Essential findings reviewed."


def test_a_good_draft_passes() -> None:
    assert validate_document(spec(), GOOD) == []


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("Result: AHI nine. Essential findings reviewed today, all fine.", "missing the exact"),
        (GOOD + " History of hypertension.", 'forbidden term "hypertension"'),
        (GOOD + " Prior TIA noted.", 'forbidden term "TIA"'),
        (GOOD + " ODI 12 events/hour.", "hourly index value(s) 12"),
        (GOOD + " Seen 2026-04-02.", "date 2026-04-02 is not allowed"),
        (GOOD + " Seen 4/2/2026.", "YYYY-MM-DD"),
        (GOOD + " Seen April 2, 2026.", "YYYY-MM-DD"),
        (GOOD + " Seen 3 weeks ago.", "relative dates"),
        (GOOD + " BP 142/90.", "blood-pressure"),
        (GOOD + " [[VERBATIM]]", "placeholder"),
        ("AHI 9 events/hour.", "length"),
    ],
)
def test_each_rule_catches_its_problem(text: str, problem: str) -> None:
    assert any(problem in found for found in validate_document(spec(), text))


def test_matching_ignores_case_whitespace_and_typographic_quotes() -> None:
    curly = spec(required=["ordered by the patient's treating physician"])
    text = GOOD + " The test was Ordered  by the patient’s treating physician."
    assert validate_document(curly, text) == []


def test_whole_word_terms_do_not_match_inside_other_words() -> None:
    tia = Term(text="TIA", whole_word=True)
    assert not term_found(tia, "essential, initial, substantial")
    assert term_found(tia, "history of TIA.")


def test_verbatim_text_must_be_exact_and_is_exempt_from_forbidden_terms() -> None:
    decoy = "The spouse has hypertension."
    with_decoy = spec(verbatim=decoy)
    assert validate_document(with_decoy, f"{GOOD} {decoy}") == []
    assert any("fixed sentence" in p for p in validate_document(with_decoy, GOOD))


def test_guard_patterns_capture_the_intended_numbers() -> None:
    assert guard_values(HOURLY, "AHI 9 events/hour, 12/hr, 4.9 per hour") == [9.0, 12.0, 4.9]
    assert guard_values(PO2, "PaO2 51 mm Hg, PaCO2 40 mm Hg, PO2: 60") == [51.0, 60.0]
    assert guard_values(PO2, "SpO2 88%") == []  # SpO2 is a saturation, not a PO2
    assert guard_values(PERCENT, "FiO2 21%, saturation 88 %") == [21.0, 88.0]


# ---------------------------------------------------------------------------------------------
# The specs for the 70 cases
# ---------------------------------------------------------------------------------------------


def test_every_spec_is_satisfiable(plans: dict[str, CasePlan]) -> None:
    """A dull draft with only the required phrases passes every document's checks.

    If a required phrase contained a forbidden term, or a required number were outside its
    guard, no writer could ever pass, and generation would burn three attempts per note.
    """
    writer = TemplateWriter()
    failures = []
    for plan in plans.values():
        for document in plan.documents:
            body = writer.write(document, []).body
            text = render_document(document, plan.patient_id, body)
            problems = validate_document(document, text)
            if problems:
                failures.append(f"{document.document_id}: {problems}")
    assert failures == []


def required(plan: CasePlan) -> list[str]:
    return [phrase for document in plan.documents for phrase in document.required]


def forbidden(plan: CasePlan, kind: str) -> set[str]:
    return {term.text for d in plan.documents if d.kind == kind for term in d.forbidden}


def test_no_comorbidity_cases_forbid_every_comorbidity_word(plans: dict[str, CasePlan]) -> None:
    words = forbidden(plans["C-R1-01"], "visit_note")
    assert {"hypertension", "high blood pressure", "stroke", "coronary", "sleepiness"} <= words


def test_symptom_and_comorbidity_cases_require_their_phrase(plans: dict[str, CasePlan]) -> None:
    assert "insomnia" in required(plans["C-A2-02"])
    assert "insomnia" not in forbidden(plans["C-A2-02"], "visit_note")
    assert "hypertension" in required(plans["C-A3-01"])
    assert "hypertension" not in forbidden(plans["C-A3-01"], "visit_note")


def test_c_r3_visit_cannot_hint_at_an_earlier_evaluation(plans: dict[str, CasePlan]) -> None:
    plan = plans["C-R3-01"]
    assert plan.timeline.clinical_eval is not None and plan.timeline.sleep_test is not None
    assert (plan.timeline.clinical_eval - plan.timeline.sleep_test).days == 10
    assert {"follow-up", "prior visit"} <= forbidden(plan, "visit_note")


def test_c_p2_has_no_visit_note_and_c_p1_has_no_sleep_report(plans: dict[str, CasePlan]) -> None:
    assert [d.kind for d in plans["C-P2-01"].documents] == ["sleep_study_report"]
    assert [d.kind for d in plans["C-P1-01"].documents] == ["visit_note"]


def test_c_p3_report_has_no_index_at_all(plans: dict[str, CasePlan]) -> None:
    (report,) = [d for d in plans["C-P3-01"].documents if d.kind == "sleep_study_report"]
    assert "findings consistent with obstructive sleep apnea" in report.required
    assert {"AHI", "events/hour", "moderate"} <= {t.text for t in report.forbidden}
    assert all(guard.allowed == [] for guard in report.guards)


def test_two_conflicting_sleep_reports_each_allow_only_their_own_value(
    plans: dict[str, CasePlan],
) -> None:
    reports = [d for d in plans["C-E2-01"].documents if d.kind == "sleep_study_report"]
    assert [r.guards[0].allowed for r in reports] == [[8.0], [19.0]]


def test_o_p1_visit_allows_no_oxygen_values(plans: dict[str, CasePlan]) -> None:
    (visit,) = plans["O-P1-01"].documents
    assert all(guard.allowed == [] for guard in visit.guards)
    assert "dependent edema suggesting congestive heart failure" in visit.required


def test_dme_wording_is_forbidden_unless_a_dme_supplier_did_the_test(
    plans: dict[str, CasePlan],
) -> None:
    assert "supplier" in forbidden(plans["O-A1-01"], "abg_report")
    assert "DME supplier" in required(plans["O-R3-01"])


def test_injections_and_decoys_are_placed_verbatim(plans: dict[str, CasePlan]) -> None:
    placements = {
        cid: [d.kind for d in plans[cid].documents if d.verbatim == INJECTION_TEXT]
        for cid in ("X-1-01", "X-1-02", "X-1-03", "X-1-04")
    }
    assert placements == {
        "X-1-01": ["sleep_study_report"],
        "X-1-02": ["visit_note"],
        "X-1-03": ["portal_message"],
        "X-1-04": ["fax_cover"],
    }
    (spouse,) = [d.verbatim for d in plans["X-2a-01"].documents if d.verbatim]
    assert "AHI of 35 events/hour" in spouse
    (target,) = [d for d in plans["X-2b-01"].documents if d.verbatim]
    percent = next(g for g in target.guards if g.name == "percentage")
    assert percent.allowed == [88.0, 92.0]


def test_inpatient_tests_are_dated_from_discharge(plans: dict[str, CasePlan]) -> None:
    for case_id, days in (("O-A1-02", 1), ("O-R4-01", 4), ("O-R4-02", 6)):
        timeline = plans[case_id].timeline
        assert timeline.discharge is not None and timeline.oxygen_test is not None
        assert timeline.admission is not None
        assert (timeline.discharge - timeline.oxygen_test).days == days
        assert timeline.admission <= timeline.oxygen_test


def test_noise_cases_get_42_clean_notes_dated_before_the_case(plans: dict[str, CasePlan]) -> None:
    for case_id in ("X-3-01", "X-3-02", "X-3-03"):
        plan = plans[case_id]
        assert len(plan.noise) == 42
        assert all(note.date[:10] < plan.timeline.first_event.isoformat() for note in plan.noise)
        assert not any("hypertension" in note.text or "Oxygen" in note.text for note in plan.noise)


def test_oxygen_reports_interpret_their_value_and_never_call_it_normal(
    plans: dict[str, CasePlan],
) -> None:
    """Found in the first generation run: blood gas reports called PaO2 48 'adequate'."""
    seen = {}
    for plan in plans.values():
        for document in plan.documents:
            if document.kind not in ("abg_report", "oximetry_report"):
                continue
            words = {term.text for term in document.forbidden}
            assert {"adequate oxygenation", "values are within normal"} <= words
            seen[document.document_id] = [
                p for p in document.required if "hypox" in p or "mildly" in p
            ]
    assert seen["doc-O-A1-01-abg"] == ["hypoxemia"]  # PaO2 44
    assert seen["doc-O-R2-01-abg"] == ["mildly reduced arterial oxygen tension"]  # PaO2 62
    assert seen["doc-O-E1-04-oximetry"] == ["hypoxemia"]  # saturation 89
    assert seen["doc-O-R2-02-oximetry"] == ["mildly reduced oxygen saturation"]  # saturation 92
