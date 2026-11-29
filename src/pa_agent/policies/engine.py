"""Decision engine: typed facts in, a decision out. Code decides, never the LLM.

The algorithm follows SPEC section 4:

1. Facts about anyone other than the patient are treated as not found.
2. Evidence preferences apply (oxygen: the blood gas wins over oximetry when both exist).
3. If any fact the policy reads is conflicting or unverified, stop: ROUTE_TO_CLINICIAN.
4. Each criterion is evaluated with Kleene logic.
5. The policy logic combines the criteria: TRUE -> APPROVE, UNKNOWN -> PEND_INFO,
   FALSE -> ROUTE_TO_CLINICIAN.

Reason codes travel up the rule tree with the truth value:

* ``reasons`` explain a FALSE: a rule's own ``reason_if_false`` replaces its children's codes;
  a FALSE ``all`` reports its first FALSE child (so "value out of range" beats "no qualifying
  condition"); a FALSE ``any`` reports the union of its children.
* ``missing`` explains an UNKNOWN: the ``missing_reason_code`` of each not-found fact that left
  a sub-rule UNKNOWN. Only UNKNOWN children contribute, so the provider is asked only for
  documents that could change the outcome.

The same propagation runs over the policy's ``logic`` tree. That is how a failure inside a
satisfied ``any`` (CPAP-5 failing while CPAP-4 passes) stays out of the reported codes.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from pa_agent.policies.logic import Tri, from_bool, k_all, k_any, k_implies
from pa_agent.policies.schema import (
    CONFLICTING_EVIDENCE,
    NO_POLICY,
    PROCESSING_ERROR,
    UNVERIFIED_EVIDENCE,
    AllRule,
    AnyFoundRule,
    AnyRule,
    CompareRule,
    DateBeforeRule,
    Decision,
    ExistsRule,
    FactData,
    FactSheet,
    FactSpec,
    FactValue,
    IfThenRule,
    IntersectsRule,
    IsTrueRule,
    LogicAll,
    LogicNode,
    MembershipRule,
    Outcome,
    Policy,
    RangeRule,
    Rule,
    Verification,
    WithinDaysRule,
)

NOT_FOUND = FactValue(status="not_found")
SUPERSEDED = FactValue(status="not_applicable")

# A usable fact value after type checking: a number, a date, a bool, an enum string or a list.
Usable = float | date | bool | str | list[str]


@dataclass(frozen=True)
class Result:
    """A truth value plus the reason codes that explain it."""

    value: Tri
    reasons: frozenset[str] = frozenset()  # why it is FALSE
    missing: frozenset[str] = frozenset()  # which missing facts keep it UNKNOWN


def decide(
    policy: Policy | None,
    fact_sheet: FactSheet,
    verification: Mapping[str, Verification],
) -> Decision:
    """Compute the outcome for one case. Pure function: same inputs, same decision."""
    if policy is None:
        # SPEC 4, step 6: no policy for the requested HCPCS code.
        return _route([NO_POLICY])
    if fact_sheet.policy_id != policy.policy_id:
        raise ValueError(f"fact sheet is for {fact_sheet.policy_id}, policy is {policy.policy_id}")

    facts = _patient_facts(policy, fact_sheet)  # step 1

    # Untrustworthy evidence goes to a human before anything else, including a fact the
    # preference below would set aside. The project rule "every fact is cited or absent": an
    # unverified or conflicting fact forces ROUTE_TO_CLINICIAN, with no exception. (Until
    # 2026-11-21 preferences ran first, so an unverified oximetry value next to a verified blood
    # gas could still approve; the owner chose to close that gap.)
    conflicting, unverified = _untrusted_facts(policy, facts, verification)
    if conflicting or unverified:
        reasons = []
        if conflicting:
            reasons.append(CONFLICTING_EVIDENCE)
        if unverified:
            reasons.append(UNVERIFIED_EVIDENCE)
        return _route(reasons, unverified_facts=len(unverified))

    facts = _apply_preferences(policy, facts)  # NCD 240.2: the blood gas over oximetry

    # Criteria and logic.
    context = _Context(policy, facts)
    results = {criterion.id: context.evaluate(criterion.rule) for criterion in policy.criteria}
    root = _evaluate_logic(policy.logic, results)
    criteria = {criterion_id: result.value for criterion_id, result in results.items()}

    if root.value is Tri.TRUE:
        return Decision(
            outcome=Outcome.APPROVE,
            reason_codes=[],
            criteria=criteria,
            logic_value=Tri.TRUE,
            unverified_facts=0,
            all_criteria_met=True,
        )
    if root.value is Tri.UNKNOWN:
        codes = _suppress(root.missing, policy.reason_code_suppression)
        return Decision(
            outcome=Outcome.PEND_INFO,
            reason_codes=codes,
            criteria=criteria,
            logic_value=Tri.UNKNOWN,
            unverified_facts=0,
            all_criteria_met=False,
        )
    return Decision(
        outcome=Outcome.ROUTE_TO_CLINICIAN,
        reason_codes=sorted(root.reasons),
        criteria=criteria,
        logic_value=Tri.FALSE,
        unverified_facts=0,
        all_criteria_met=False,
    )


# ---------------------------------------------------------------------------------------------
# Steps 1 to 3: prepare the facts
# ---------------------------------------------------------------------------------------------


def _patient_facts(policy: Policy, fact_sheet: FactSheet) -> dict[str, FactValue]:
    """Every policy fact, with absent facts and other people's facts set to not found."""
    facts: dict[str, FactValue] = {}
    for name in policy.facts:
        fact = fact_sheet.facts.get(name, NOT_FOUND)
        # SPEC 4, step 1: a family member's AHI is not evidence about the patient.
        if fact.subject is not None and fact.subject != "patient":
            fact = NOT_FOUND
        facts[name] = fact
    return facts


def _apply_preferences(policy: Policy, facts: dict[str, FactValue]) -> dict[str, FactValue]:
    """When both facts of a preference are found, set aside the less reliable one."""
    for preference in policy.preferences:
        if facts[preference.prefer].status == "found" and facts[preference.over].status == "found":
            facts = {**facts, preference.over: SUPERSEDED}
    return facts


def _untrusted_facts(
    policy: Policy,
    facts: Mapping[str, FactValue],
    verification: Mapping[str, Verification],
) -> tuple[list[str], list[str]]:
    """Names of facts that are conflicting, or found but not safe to use.

    A found LLM fact is unsafe unless its citation was verified. Any found fact whose value
    doesn't fit the policy's fact schema (wrong type, unknown enum value) is unsafe too:
    fail closed rather than guess what the value meant.
    """
    conflicting: list[str] = []
    unverified: list[str] = []
    for name, fact in facts.items():
        spec = policy.facts[name]
        if fact.status == "conflict":
            conflicting.append(name)
        elif fact.status == "found":
            if _usable(fact.value, spec) is None:
                unverified.append(name)
            elif spec.source == "llm":
                check = verification.get(name)
                if check is None or not check.verified:
                    unverified.append(name)
    return sorted(conflicting), sorted(unverified)


def _usable(value: FactData | None, spec: FactSpec) -> Usable | None:
    """The value converted to the fact's type, or None if it doesn't fit."""
    if spec.type == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value) if math.isfinite(value) else None
    if spec.type == "date":
        if not isinstance(value, str):
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    if spec.type == "boolean":
        return value if isinstance(value, bool) else None
    allowed = spec.values or []
    if spec.type == "enum":
        return value if isinstance(value, str) and value in allowed else None
    # enum_list
    if isinstance(value, list) and all(item in allowed for item in value):
        return list(value)
    return None


# ---------------------------------------------------------------------------------------------
# Step 4: evaluate rules
# ---------------------------------------------------------------------------------------------


class _Context:
    """Evaluates rules against one case's prepared facts."""

    def __init__(self, policy: Policy, facts: Mapping[str, FactValue]) -> None:
        self.specs = policy.facts
        self.facts = facts

    def value(self, name: str) -> Usable | None:
        """The usable value of a fact, or None when the fact is not available."""
        fact = self.facts[name]
        spec = self.specs[name]
        if fact.status == "searched_none_found" and spec.type == "enum_list":
            return []  # searched and found none: a definite empty list, not unknown
        if fact.status != "found":
            return None
        return _usable(fact.value, spec)

    def missing(self, names: Iterable[str]) -> Result:
        """UNKNOWN, explained by the missing-fact codes of the given unavailable facts."""
        codes = {self.specs[name].missing_reason_code for name in names}
        return Result(Tri.UNKNOWN, missing=frozenset(codes))

    def evaluate(self, rule: Rule) -> Result:
        result = self._evaluate(rule)
        # A rule's own code replaces whatever its children reported.
        if result.value is Tri.FALSE and rule.reason_if_false is not None:
            return Result(Tri.FALSE, reasons=frozenset({rule.reason_if_false}))
        return result

    def _evaluate(self, rule: Rule) -> Result:
        if isinstance(rule, AllRule):
            return _combine_all([self.evaluate(child) for child in rule.all])
        if isinstance(rule, AnyRule):
            return _combine_any([self.evaluate(child) for child in rule.any])
        if isinstance(rule, AnyFoundRule):
            return self._any_found(rule)
        if isinstance(rule, IfThenRule):
            return _combine_if_then(self.evaluate(rule.if_), self.evaluate(rule.then))
        return self._leaf(rule)

    def _any_found(self, rule: AnyFoundRule) -> Result:
        """OR over sub-rules whose facts are all available; UNKNOWN only if none are."""
        found = [
            child
            for child in rule.any_found
            if all(self.value(name) is not None for name in facts_read(child))
        ]
        if not found:
            unavailable = {name for child in rule.any_found for name in facts_read(child)}
            return self.missing(unavailable)
        return _combine_any([self.evaluate(child) for child in found])

    def _leaf(self, rule: Rule) -> Result:
        names = facts_read(rule)
        values = {name: self.value(name) for name in names}
        unavailable = [name for name, value in values.items() if value is None]
        if unavailable:
            return self.missing(unavailable)
        if isinstance(rule, ExistsRule):
            return Result(Tri.TRUE)
        return Result(from_bool(_test(rule, values)))


def _test(rule: Rule, values: Mapping[str, Usable | None]) -> bool:
    """Evaluate a leaf whose facts are all available. Types were checked by the loader."""
    if isinstance(rule, CompareRule):
        actual, expected = values[rule.fact], rule.value
        if rule.op == "==":
            return actual == expected
        left, right = _number(actual), _number(expected)
        if rule.op == ">=":
            return left >= right
        if rule.op == ">":
            return left > right
        if rule.op == "<=":
            return left <= right
        return left < right
    if isinstance(rule, RangeRule):
        return rule.lo <= _number(values[rule.fact]) < rule.hi
    if isinstance(rule, MembershipRule):
        inside = values[rule.fact] in rule.values
        return inside if rule.op == "in" else not inside
    if isinstance(rule, IntersectsRule):
        present = values[rule.fact]
        return isinstance(present, list) and bool(set(present) & set(rule.values))
    if isinstance(rule, IsTrueRule):
        return values[rule.fact] is True
    if isinstance(rule, DateBeforeRule):
        return _date(values[rule.fact]) < _date(values[rule.other])
    if isinstance(rule, WithinDaysRule):
        gap = _date(values[rule.fact]) - _date(values[rule.other])
        return abs(gap.days) <= rule.days
    raise TypeError(f"not a leaf rule: {type(rule).__name__}")  # pragma: no cover


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"expected a number, got {value!r}")  # pragma: no cover
    return float(value)


def _date(value: object) -> date:
    if not isinstance(value, date):
        raise TypeError(f"expected a date, got {value!r}")  # pragma: no cover
    return value


def facts_read(rule: Rule) -> list[str]:
    """Every fact name a rule reads, in order, without duplicates."""
    names: list[str] = []
    if isinstance(rule, AllRule | AnyRule | AnyFoundRule):
        children = (
            rule.all
            if isinstance(rule, AllRule)
            else rule.any
            if isinstance(rule, AnyRule)
            else rule.any_found
        )
        for child in children:
            names.extend(facts_read(child))
    elif isinstance(rule, IfThenRule):
        names.extend(facts_read(rule.if_))
        names.extend(facts_read(rule.then))
    else:
        names.append(rule.fact)
        if isinstance(rule, DateBeforeRule | WithinDaysRule):
            names.append(rule.other)
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------------------------------------
# Combining results (shared by rules and the policy logic tree)
# ---------------------------------------------------------------------------------------------


def _combine_all(results: list[Result]) -> Result:
    value = k_all(result.value for result in results)
    if value is Tri.FALSE:
        first_false = next(result for result in results if result.value is Tri.FALSE)
        return Result(Tri.FALSE, reasons=first_false.reasons)
    if value is Tri.UNKNOWN:
        return Result(Tri.UNKNOWN, missing=_union_missing(results))
    return Result(Tri.TRUE)


def _combine_any(results: list[Result]) -> Result:
    value = k_any(result.value for result in results)
    if value is Tri.FALSE:
        return Result(Tri.FALSE, reasons=frozenset().union(*(r.reasons for r in results)))
    if value is Tri.UNKNOWN:
        return Result(Tri.UNKNOWN, missing=_union_missing(results))
    return Result(Tri.TRUE)


def _combine_if_then(condition: Result, consequence: Result) -> Result:
    value = k_implies(condition.value, consequence.value)
    if value is Tri.FALSE:  # only when the condition holds and the consequence fails
        return Result(Tri.FALSE, reasons=consequence.reasons)
    if value is Tri.UNKNOWN:
        return Result(Tri.UNKNOWN, missing=_union_missing([condition, consequence]))
    return Result(Tri.TRUE)


def _union_missing(results: list[Result]) -> frozenset[str]:
    return frozenset().union(*(r.missing for r in results if r.value is Tri.UNKNOWN))


def _evaluate_logic(node: LogicNode, results: Mapping[str, Result]) -> Result:
    if isinstance(node, str):
        return results[node]
    if isinstance(node, LogicAll):
        return _combine_all([_evaluate_logic(child, results) for child in node.all])
    return _combine_any([_evaluate_logic(child, results) for child in node.any])


# ---------------------------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------------------------


def _suppress(codes: frozenset[str], suppression: Mapping[str, list[str]]) -> list[str]:
    """Drop codes made redundant by another code (no sleep test makes "AHI missing" moot)."""
    dropped = {
        code for trigger, removed in suppression.items() if trigger in codes for code in removed
    }
    return sorted(codes - dropped)


def processing_error() -> Decision:
    """The decision for a run that failed or timed out: a clinician reviews it (SPEC 12).

    A failure can never produce APPROVE: whatever went wrong, a human looks at the case.
    """
    return _route([PROCESSING_ERROR])


def _route(reasons: list[str], unverified_facts: int = 0) -> Decision:
    """ROUTE_TO_CLINICIAN without evaluating criteria."""
    return Decision(
        outcome=Outcome.ROUTE_TO_CLINICIAN,
        reason_codes=reasons,
        criteria={},
        logic_value=None,
        unverified_facts=unverified_facts,
        all_criteria_met=False,
    )
