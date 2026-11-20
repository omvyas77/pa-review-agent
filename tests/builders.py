"""Small builders for hand-written fact sheets used by the engine tests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from pa_agent.policies.engine import decide
from pa_agent.policies.loader import default_policies
from pa_agent.policies.schema import (
    Candidate,
    Decision,
    Evidence,
    FactData,
    FactSheet,
    FactValue,
    Policy,
    Subject,
    Verification,
)

NOT_FOUND = FactValue(status="not_found")
NONE_FOUND = FactValue(status="searched_none_found", value=[])
NOT_APPLICABLE = FactValue(status="not_applicable")


def found(value: FactData, subject: Subject = "patient") -> FactValue:
    return FactValue(
        status="found",
        value=value,
        subject=subject,
        evidence=[Evidence(document_id="doc-1", quote=f"quote for {value!r}")],
    )


def conflict(*values: FactData) -> FactValue:
    return FactValue(
        status="conflict",
        candidates=[
            Candidate(value=v, evidence=[Evidence(document_id=f"doc-{i}", quote=str(v))])
            for i, v in enumerate(values)
        ],
    )


def cpap() -> Policy:
    return default_policies().policies["NCD-240.4"]


def oxygen() -> Policy:
    return default_policies().policies["NCD-240.2"]


def verify_all(sheet: FactSheet, unverified: Iterable[str] = ()) -> dict[str, Verification]:
    """Mark every found fact verified, except the named ones."""
    skip = set(unverified)
    return {
        name: Verification(verified=name not in skip)
        for name, fact in sheet.facts.items()
        if fact.status == "found"
    }


def run(
    policy: Policy,
    facts: Mapping[str, FactValue],
    unverified: Iterable[str] = (),
) -> Decision:
    sheet = FactSheet(policy_id=policy.policy_id, facts=dict(facts))
    return decide(policy, sheet, verify_all(sheet, unverified))


def criteria_string(decision: Decision, policy: Policy) -> str:
    """Criteria as 'T T T F T' in policy order, matching the eval spec's notation."""
    letters = {"TRUE": "T", "FALSE": "F", "UNKNOWN": "U"}
    return " ".join(letters[decision.criteria[c.id]] for c in policy.criteria)
