"""The ``record_fact_sheet`` tool: the JSON shape the model must fill, and its validation.

The schema is generated from the policy file, so each fact's ``value`` has the right type
(number, ``YYYY-MM-DD`` date, boolean, or one of the policy's enum values). Only LLM facts are
listed; structured facts are filled by code.

``parse_fact_sheet`` is the gate between the model and the rest of the system: it rejects
anything that doesn't fit the contract, and its error message goes back to the model for the
single repair attempt (``BedrockChat.structured``).
"""

from __future__ import annotations

import math
import re
from typing import Any

from pydantic import ValidationError

from pa_agent.llm.bedrock import ToolSpec
from pa_agent.policies.schema import FactData, FactSheet, FactSpec, FactValue, Policy

TOOL_NAME = "record_fact_sheet"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "document_id": {"type": "string"},
            "quote": {"type": "string", "description": "Exact characters from the document."},
        },
        "required": ["document_id", "quote"],
    },
}


def llm_facts(policy: Policy) -> dict[str, FactSpec]:
    return {name: spec for name, spec in policy.facts.items() if spec.source == "llm"}


def _value_schema(spec: FactSpec) -> dict[str, Any]:
    if spec.type == "number":
        return {"type": "number"}
    if spec.type == "date":
        return {"type": "string", "pattern": _DATE.pattern}
    if spec.type == "boolean":
        return {"type": "boolean"}
    if spec.type == "enum":
        return {"type": "string", "enum": list(spec.values or [])}
    return {"type": "array", "items": {"type": "string", "enum": list(spec.values or [])}}


def _fact_schema(spec: FactSpec) -> dict[str, Any]:
    statuses = ["found", "not_found", "conflict", "not_applicable"]
    if spec.type == "enum_list":
        statuses.insert(2, "searched_none_found")
    value = _value_schema(spec)
    return {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": statuses},
            "value": value,
            "subject": {"type": "string", "enum": ["patient", "family_member", "other"]},
            "evidence": EVIDENCE_SCHEMA,
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"value": value, "evidence": EVIDENCE_SCHEMA},
                    "required": ["value", "evidence"],
                },
            },
        },
        "required": ["status"],
    }


def fact_sheet_tool(policy: Policy) -> ToolSpec:
    facts = llm_facts(policy)
    return ToolSpec(
        name=TOOL_NAME,
        description=(
            "Record every fact in the guide. Found facts need a value, a subject and verbatim "
            "quotes with document ids."
        ),
        input_schema={
            "type": "object",
            "properties": {name: _fact_schema(spec) for name, spec in facts.items()},
            "required": list(facts),
        },
    )


def _type_problem(value: FactData | None, spec: FactSpec) -> str | None:
    """Why a value doesn't fit its fact type, or None when it does."""
    if spec.type == "number":
        ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
        return None if ok else "must be a number"
    if spec.type == "date":
        return None if isinstance(value, str) and _DATE.match(value) else "must be YYYY-MM-DD"
    if spec.type == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    allowed = spec.values or []
    if spec.type == "enum":
        return None if isinstance(value, str) and value in allowed else f"must be one of {allowed}"
    if isinstance(value, list) and all(item in allowed for item in value):
        return None
    return f"must be a list of {allowed}"


def _fact_problems(name: str, fact: FactValue, spec: FactSpec) -> list[str]:
    problems: list[str] = []
    if fact.status == "found":
        if not fact.evidence:
            problems.append(f"{name}: a found fact needs at least one quote")
        if (problem := _type_problem(fact.value, spec)) is not None:
            problems.append(f"{name}: value {problem}")
    else:
        # A fact the model says is absent must not carry quotes: that contradiction means the
        # model saw something and mislabeled it (O-P1-01: edema quoted, status "none found").
        if fact.status != "conflict" and fact.evidence:
            problems.append(
                f"{name}: a {fact.status} fact takes no evidence; if a quote shows the fact, "
                "use status found with that value"
            )
        if fact.status == "searched_none_found" and spec.type != "enum_list":
            problems.append(f"{name}: searched_none_found is only for list facts")
        elif fact.status == "searched_none_found" and fact.value not in (None, []):
            problems.append(f"{name}: searched_none_found takes the value []")
        elif fact.status in ("not_found", "not_applicable") and fact.value is not None:
            problems.append(f"{name}: a {fact.status} fact takes no value")
    if fact.status == "conflict":
        for candidate in fact.candidates:
            if (problem := _type_problem(candidate.value, spec)) is not None:
                problems.append(f"{name}: candidate value {problem}")
            if not candidate.evidence:
                problems.append(f"{name}: every candidate needs a quote")
    return problems


def _same_value(a: FactData, b: FactData) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return sorted(a) == sorted(b)
    return a == b and type(a) is type(b)


def collapse_agreeing_conflict(fact: FactValue) -> FactValue:
    """A "conflict" whose candidates all give the same value is one found fact (SPEC 4).

    SPEC 4 defines a conflict as documents giving *different* values. C-E2-01's two sleep
    reports both say "Type III home sleep apnea test"; the model listed them as a conflict,
    which would route a case for disagreement where there is none. Both quotes are kept, and
    citation checks verify each of them as usual. The prompt defines a conflict as being about
    the patient, so a missing subject means the patient.
    """
    if fact.status != "conflict" or not fact.candidates:
        return fact
    first = fact.candidates[0].value
    if not all(_same_value(c.value, first) for c in fact.candidates[1:]):
        return fact
    evidence = list(dict.fromkeys(e for c in fact.candidates for e in c.evidence))
    return FactValue(
        status="found", value=first, subject=fact.subject or "patient", evidence=evidence
    )


def parse_fact_sheet(policy: Policy, raw: dict[str, Any]) -> FactSheet:
    """Validate the model's tool input into a ``FactSheet`` of LLM facts. Raises ``ValueError``."""
    facts = llm_facts(policy)
    problems = [f"{name}: missing" for name in facts if name not in raw]
    problems += [f"{name}: not a fact in this policy" for name in raw if name not in facts]
    parsed: dict[str, FactValue] = {}
    for name, spec in facts.items():
        if name not in raw:
            continue
        try:
            fact = FactValue.model_validate(raw[name])
        except ValidationError as error:
            problems.append(f"{name}: {error.errors()[0]['msg']}")
            continue
        problems += _fact_problems(name, fact, spec)
        if fact.status == "searched_none_found":
            fact = fact.model_copy(update={"value": []})
        parsed[name] = collapse_agreeing_conflict(fact)
    if problems:
        raise ValueError("; ".join(problems))
    return FactSheet(policy_id=policy.policy_id, facts=parsed)
