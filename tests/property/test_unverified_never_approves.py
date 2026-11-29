"""Phase 3 acceptance: an unverified fact can never lead to APPROVE.

Two properties, both through the real verification and the real engine:

1. Start from a sheet that verifies and approves. Break the citation of any one LLM fact in any
   way (made-up quote, foreign or missing document, wrong value, no evidence). The fact fails
   verification and the outcome is never APPROVE.
2. For arbitrary fact sheets with arbitrary quotes (some real, some invented): whenever the
   outcome is APPROVE, every found LLM fact the decision read was verified.

There is no exemption: since 2026-11-21 the untrusted-evidence check runs before the evidence
preference, so even a fact the preference would set aside blocks approval when it fails.
"""

from __future__ import annotations

from datetime import date, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from pa_agent.citations import verify_fact_sheet
from pa_agent.policies.engine import decide
from pa_agent.policies.schema import Evidence, FactSheet, FactValue, Outcome
from tests.builders import cpap, oxygen
from tests.citation_builders import SLEEP, VISIT, approvable_sheet, context, with_fact

CITED_FACTS = [
    "clinical_eval_date",
    "clinical_eval_assesses_osa",
    "sleep_test_type",
    "sleep_test_date",
    "ahi_or_rdi",
    "osa_symptoms",
]
CORRUPTIONS = ["invented_quote", "foreign_document", "missing_document", "no_evidence", "value"]
DOCUMENT_TEXT = VISIT.text + "\n" + SLEEP.text


def corrupt(fact: FactValue, kind: str, junk: str, shift: int) -> FactValue:
    evidence = fact.evidence[0]
    if kind == "invented_quote":
        new = [Evidence(document_id=evidence.document_id, quote=f"zq {junk} qz")]
        return fact.model_copy(update={"evidence": new})
    if kind == "foreign_document":
        new = [Evidence(document_id="doc-foreign", quote=evidence.quote)]
        return fact.model_copy(update={"evidence": new})
    if kind == "missing_document":
        new = [Evidence(document_id=f"doc-{junk}-x", quote=evidence.quote)]
        return fact.model_copy(update={"evidence": new})
    if kind == "no_evidence":
        return fact.model_copy(update={"evidence": []})
    # "value": only numbers and dates can be caught by value checks; other types fall back to an
    # invented quote so every draw still breaks the citation.
    if isinstance(fact.value, int | float) and not isinstance(fact.value, bool):
        return fact.model_copy(update={"value": fact.value + shift})
    if isinstance(fact.value, str) and fact.value[:2] == "20":
        moved = date.fromisoformat(fact.value) + timedelta(days=shift)
        return fact.model_copy(update={"value": moved.isoformat()})
    return corrupt(fact, "invented_quote", junk, shift)


@settings(max_examples=300, deadline=None)
@given(
    name=st.sampled_from(CITED_FACTS),
    kind=st.sampled_from(CORRUPTIONS),
    junk=st.text(alphabet="abcdefghijklmnop", min_size=1, max_size=12),
    shift=st.integers(min_value=1, max_value=30),
)
def test_breaking_any_citation_blocks_approval(name: str, kind: str, junk: str, shift: int) -> None:
    sheet = approvable_sheet()
    broken = with_fact(sheet, name, corrupt(sheet.facts[name], kind, junk, shift))
    verification = verify_fact_sheet(broken, cpap(), context())
    assert not verification[name].verified
    assert decide(cpap(), broken, verification).outcome is not Outcome.APPROVE


# --- Property 2: arbitrary sheets -------------------------------------------------------------

quotes = st.one_of(
    # A real slice of the documents (often verifies)...
    st.integers(min_value=0, max_value=len(DOCUMENT_TEXT) - 5).flatmap(
        lambda start: st.integers(min_value=start + 3, max_value=len(DOCUMENT_TEXT)).map(
            lambda end: DOCUMENT_TEXT[start:end]
        )
    ),
    # ...or something invented.
    st.text(min_size=0, max_size=30),
)
evidence = st.lists(
    st.builds(
        Evidence,
        document_id=st.sampled_from(["doc-visit", "doc-sleep", "doc-foreign", "doc-x"]),
        quote=quotes,
    ),
    max_size=2,
)
CPAP_VALUES = {
    "clinical_eval_date": st.sampled_from(["2026-04-18", "2026-04-28", "2026-05-01"]),
    "clinical_eval_assesses_osa": st.booleans(),
    "sleep_test_type": st.sampled_from(["PSG", "HST_TYPE_III", "HST_TYPE_IV", "OTHER"]),
    "sleep_test_channels": st.sampled_from([2, 3, 4]),
    "sleep_test_date": st.sampled_from(["2026-04-18", "2026-04-28"]),
    "ahi_or_rdi": st.sampled_from([4, 9, 15, 22, 28]),
    "osa_symptoms": st.lists(
        st.sampled_from(["EXCESSIVE_DAYTIME_SLEEPINESS", "INSOMNIA"]), max_size=2, unique=True
    ),
    "osa_comorbidities": st.lists(st.sampled_from(["HYPERTENSION"]), max_size=1),
}


@st.composite
def cpap_fact(draw: st.DrawFn, name: str) -> FactValue:
    status = draw(st.sampled_from(["found", "found", "found", "not_found", "searched_none_found"]))
    if status == "searched_none_found" and name in ("osa_symptoms", "osa_comorbidities"):
        return FactValue(status="searched_none_found", value=[])
    if status != "found":
        return FactValue(status="not_found")
    return FactValue(
        status="found",
        value=draw(CPAP_VALUES[name]),
        subject=draw(st.sampled_from(["patient", "patient", "family_member"])),
        evidence=draw(evidence),
    )


@st.composite
def cpap_sheet(draw: st.DrawFn) -> FactSheet:
    facts = {name: draw(cpap_fact(name)) for name in CPAP_VALUES}
    facts["patient_age_years"] = FactValue(
        status="found", value=draw(st.sampled_from([17, 66])), subject="patient"
    )
    return FactSheet(policy_id="NCD-240.4", facts=facts)


@settings(max_examples=400, deadline=None)
@given(sheet=cpap_sheet(), ahi_obs=st.sampled_from([[], [22.0], [8.0, 22.0]]))
def test_approval_implies_every_read_llm_fact_verified(
    sheet: FactSheet, ahi_obs: list[float]
) -> None:
    policy = cpap()
    verification = verify_fact_sheet(sheet, policy, context(observations={"ahi_or_rdi": ahi_obs}))
    if decide(policy, sheet, verification).outcome is Outcome.APPROVE:
        for name, fact in sheet.facts.items():
            if (
                fact.status == "found"
                and fact.subject == "patient"
                and policy.facts[name].source == "llm"
            ):
                assert verification[name].verified, name


def test_an_unverified_value_blocks_approval_even_when_the_preference_sets_it_aside() -> None:
    """Every fact is cited or absent, no exceptions: the bad oximetry quote routes the case,
    although the
    verified blood gas alone would approve (it was the documented exception until 2026-11-21)."""
    policy = oxygen()
    good = FactValue(
        status="found",
        value=53,
        subject="patient",
        evidence=[Evidence(document_id="doc-abg", quote="PaO2 53 mm Hg")],
    )
    shaky = FactValue(
        status="found",
        value=91,
        subject="patient",
        evidence=[Evidence(document_id="doc-abg", quote="made up")],
    )
    found_enum = {
        "test_conditions": "REST_ROOM_AIR",
        "test_performer": "HOSPITAL",
        "ordered_by_treating_practitioner": True,
        "test_date": "2026-07-04",
        "is_inpatient_test": False,
    }
    facts = {
        name: FactValue(
            status="found",
            value=value,
            subject="patient",
            evidence=[Evidence(document_id="doc-abg", quote="q")],
        )
        for name, value in found_enum.items()
    }
    facts |= {
        "po2_mmhg": good,
        "o2_sat_pct": shaky,
        "group2_conditions": FactValue(status="searched_none_found", value=[]),
    }
    sheet = FactSheet(policy_id="NCD-240.2", facts=facts)
    verification = {name: verification_for(name, sheet) for name in facts}
    decision = decide(policy, sheet, verification)
    assert decision.outcome is Outcome.ROUTE_TO_CLINICIAN
    assert decision.reason_codes == ["UNVERIFIED_EVIDENCE"] and decision.unverified_facts == 1


def verification_for(name: str, sheet: FactSheet) -> object:
    from pa_agent.policies.schema import Verification

    return Verification(verified=name != "o2_sat_pct")
