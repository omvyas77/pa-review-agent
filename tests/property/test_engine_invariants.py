"""Property tests: invariants that must hold for every possible fact sheet.

Hypothesis generates random fact sheets (biased toward the policies' boundary values) and
checks the engine's safety guarantees on each one, then shrinks any failure to a minimal case.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta

import hypothesis.strategies as st
from hypothesis import HealthCheck, given, settings

from pa_agent.policies.engine import decide, facts_read
from pa_agent.policies.logic import Tri
from pa_agent.policies.schema import (
    CONFLICTING_EVIDENCE,
    UNVERIFIED_EVIDENCE,
    AllRule,
    AnyFoundRule,
    AnyRule,
    Candidate,
    Decision,
    Evidence,
    FactData,
    FactSheet,
    FactSpec,
    FactValue,
    IfThenRule,
    Outcome,
    Policy,
    Rule,
    Verification,
)
from tests.builders import cpap, oxygen

PROPERTY_SETTINGS = settings(
    max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)

# Values near every threshold in both policies, so edge cases come up often.
BOUNDARIES = [
    0,
    2,
    3,
    4,
    4.9,
    5,
    14,
    14.5,
    14.9,
    15,
    17,
    18,
    55,
    55.5,
    56,
    59,
    59.5,
    60,
    87,
    88,
    88.5,
    89,
    90,
]
DAY_ZERO = date(2026, 1, 15)

POLICIES = {"NCD-240.4": cpap(), "NCD-240.2": oxygen()}


def values_for(spec: FactSpec) -> st.SearchStrategy[FactData]:
    if spec.type == "number":
        return st.one_of(
            st.sampled_from(BOUNDARIES),
            st.integers(0, 120),
            st.floats(0, 120, allow_nan=False, allow_infinity=False),
        )
    if spec.type == "date":
        return st.integers(-20, 20).map(lambda d: (DAY_ZERO + timedelta(days=d)).isoformat())
    if spec.type == "boolean":
        return st.booleans()
    allowed = spec.values or []
    if spec.type == "enum":
        return st.sampled_from(allowed)
    return st.lists(st.sampled_from(allowed), unique=True, max_size=len(allowed))


def found(value: FactData, subject: str = "patient") -> FactValue:
    return FactValue.model_validate(
        {
            "status": "found",
            "value": value,
            "subject": subject,
            "evidence": [Evidence(document_id="doc", quote=str(value))],
        }
    )


@st.composite
def any_fact(draw: st.DrawFn, spec: FactSpec) -> FactValue:
    """Any status the LLM could report, including other people's facts and conflicts."""
    statuses = ["found", "found", "found", "not_found", "conflict", "not_applicable"]
    if spec.type == "enum_list":
        statuses.append("searched_none_found")
    status = draw(st.sampled_from(statuses))
    if status == "found":
        subject = draw(st.sampled_from(["patient", "patient", "patient", "family_member", "other"]))
        return found(draw(values_for(spec)), subject)
    if status == "conflict":
        a, b = draw(values_for(spec)), draw(values_for(spec))
        return FactValue(
            status="conflict",
            candidates=[
                Candidate(value=a, evidence=[Evidence(document_id="doc-a", quote=str(a))]),
                Candidate(value=b, evidence=[Evidence(document_id="doc-b", quote=str(b))]),
            ],
        )
    if status == "searched_none_found":
        return FactValue(status="searched_none_found", value=[])
    return FactValue(status=status)


@st.composite
def case(draw: st.DrawFn) -> tuple[Policy, FactSheet, dict[str, Verification]]:
    policy = POLICIES[draw(st.sampled_from(sorted(POLICIES)))]
    facts = {name: draw(any_fact(spec)) for name, spec in policy.facts.items()}
    verification = {
        name: Verification(verified=draw(st.sampled_from([True, True, True, False])))
        for name, fact in facts.items()
        if fact.status == "found"
    }
    return policy, FactSheet(policy_id=policy.policy_id, facts=facts), verification


def has_untrusted_evidence(
    policy: Policy, sheet: FactSheet, verification: Mapping[str, Verification]
) -> bool:
    """Independent re-statement of SPEC 4 steps 1 to 3, used to check APPROVE never ignores it."""
    effective = {
        name: fact for name, fact in sheet.facts.items() if fact.subject in (None, "patient")
    }
    for preference in policy.preferences:
        prefer, over = effective.get(preference.prefer), effective.get(preference.over)
        if prefer and over and prefer.status == "found" and over.status == "found":
            del effective[preference.over]
    for name, fact in effective.items():
        if fact.status == "conflict":
            return True
        if fact.status == "found" and policy.facts[name].source == "llm":
            check = verification.get(name)
            if check is None or not check.verified:
                return True
    return False


@PROPERTY_SETTINGS
@given(case())
def test_outcome_invariants(data: tuple[Policy, FactSheet, dict[str, Verification]]) -> None:
    policy, sheet, verification = data
    decision = decide(policy, sheet, verification)

    # The agent can never deny: the enum has no such member, and every outcome is one of three.
    assert "DENY" not in Outcome.__members__
    assert decision.outcome in {Outcome.APPROVE, Outcome.PEND_INFO, Outcome.ROUTE_TO_CLINICIAN}
    assert decision.all_criteria_met == (decision.outcome is Outcome.APPROVE)

    if decision.outcome is Outcome.APPROVE:
        assert decision.logic_value is Tri.TRUE
        assert decision.unverified_facts == 0
        assert decision.reason_codes == []
        assert not has_untrusted_evidence(policy, sheet, verification)
    elif decision.outcome is Outcome.PEND_INFO:
        assert decision.logic_value is Tri.UNKNOWN
        assert len(decision.reason_codes) >= 1
    else:
        untrusted = {CONFLICTING_EVIDENCE, UNVERIFIED_EVIDENCE} & set(decision.reason_codes)
        assert decision.logic_value is Tri.FALSE or (decision.logic_value is None and untrusted)


# --- monotonicity -----------------------------------------------------------------------------


def nonmonotone_facts(policy: Policy) -> set[str]:
    """Facts whose discovery may legitimately flip a definite result.

    * ``any_found`` ignores measurements nobody took, so finding one can turn FALSE into TRUE.
    * Preferences replace a found value (oximetry) once the preferred one (blood gas) turns up.
    Both are deliberate (SPEC 3); every other fact must behave monotonically.
    """
    names: set[str] = set()

    def walk(rule: Rule) -> None:
        if isinstance(rule, AnyFoundRule):
            names.update(facts_read(rule))
        if isinstance(rule, AllRule | AnyRule | AnyFoundRule):
            for child in getattr(rule, "all", None) or getattr(rule, "any", None) or rule.any_found:  # type: ignore[union-attr]
                walk(child)
        elif isinstance(rule, IfThenRule):
            walk(rule.if_)
            walk(rule.then)

    for criterion in policy.criteria:
        walk(criterion.rule)
    for preference in policy.preferences:
        names.update({preference.prefer, preference.over})
    return names


@st.composite
def trusted_case_and_resolution(
    draw: st.DrawFn,
) -> tuple[Policy, dict[str, FactValue], dict[str, FactValue]]:
    """A chart with only trusted facts or gaps, plus values that fill some of the gaps."""
    policy = POLICIES[draw(st.sampled_from(sorted(POLICIES)))]
    facts: dict[str, FactValue] = {}
    for name, spec in policy.facts.items():
        options = ["found", "not_found"] + (
            ["searched_none_found"] if spec.type == "enum_list" else []
        )
        status = draw(st.sampled_from(options))
        if status == "found":
            facts[name] = found(draw(values_for(spec)))
        elif status == "searched_none_found":
            facts[name] = FactValue(status="searched_none_found", value=[])
        else:
            facts[name] = FactValue(status="not_found")
    excluded = nonmonotone_facts(policy)
    gaps = sorted(n for n, f in facts.items() if f.status == "not_found" and n not in excluded)
    chosen = draw(st.lists(st.sampled_from(gaps), unique=True)) if gaps else []
    resolution = {name: found(draw(values_for(policy.facts[name]))) for name in chosen}
    return policy, facts, resolution


def decide_trusted(policy: Policy, facts: Mapping[str, FactValue]) -> Decision:
    sheet = FactSheet(policy_id=policy.policy_id, facts=dict(facts))
    verification = {n: Verification(verified=True) for n, f in facts.items() if f.status == "found"}
    return decide(policy, sheet, verification)


@PROPERTY_SETTINGS
@given(trusted_case_and_resolution())
def test_resolving_unknown_facts_never_flips_a_definite_result(
    data: tuple[Policy, dict[str, FactValue], dict[str, FactValue]],
) -> None:
    policy, facts, resolution = data
    before = decide_trusted(policy, facts)
    after = decide_trusted(policy, {**facts, **resolution})
    for criterion_id, value in before.criteria.items():
        if value is not Tri.UNKNOWN:
            assert after.criteria[criterion_id] is value, criterion_id
    if before.logic_value is not Tri.UNKNOWN:
        assert after.logic_value is before.logic_value
