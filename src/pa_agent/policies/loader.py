"""Load coverage policies and cross-check them before anything uses them.

Pydantic checks each file's shape. This module checks what a schema can't:

* every rule reads a declared fact, with an operator that fits the fact's type;
* every enum value a rule mentions is one the fact allows;
* every declared fact is used, and every criterion is reachable from the policy logic;
* every reason code exists in the CMS code list for that policy;
* every ``source_quote`` appears verbatim in the NCD text file.

All problems are collected and reported together, so one run shows everything to fix.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pa_agent.config import REPO_ROOT
from pa_agent.policies.engine import facts_read
from pa_agent.policies.schema import (
    AllRule,
    AnyFoundRule,
    AnyRule,
    CompareRule,
    DateBeforeRule,
    ExistsRule,
    FactSpec,
    IfThenRule,
    IntersectsRule,
    IsTrueRule,
    LogicAll,
    LogicNode,
    MembershipRule,
    Policy,
    RangeRule,
    Rule,
    WithinDaysRule,
)

DEFAULT_POLICY_DIR = REPO_ROOT / "data" / "policies"

# Which CMS reason-code list belongs to which policy (files in data/policies/reason_codes/).
REASON_CODE_FILES = {"NCD-240.4": "cpap.json", "NCD-240.2": "oxygen.json"}


class PolicyError(ValueError):
    """A policy file is inconsistent. The message lists every problem found."""


@dataclass(frozen=True)
class PolicySet:
    """All loaded policies, plus the HCPCS-to-policy map used at intake."""

    policies: dict[str, Policy]
    hcpcs_map: dict[str, str]

    def for_hcpcs(self, code: str) -> Policy | None:
        """The policy covering a HCPCS code, or None (the engine then routes NO_POLICY)."""
        policy_id = self.hcpcs_map.get(code)
        return self.policies.get(policy_id) if policy_id else None


def text_file_name(policy_id: str) -> str:
    """``NCD-240.4`` -> ``ncd_240_4.md``."""
    return re.sub(r"[^a-z0-9]+", "_", policy_id.lower()) + ".md"


def normalize(text: str) -> str:
    """Collapse whitespace so line wrapping in the text file can't break a quote match."""
    return re.sub(r"\s+", " ", text).strip()


def load_reason_codes(directory: Path, policy_id: str) -> set[str]:
    path = directory / "reason_codes" / REASON_CODE_FILES[policy_id]
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data["codes"])


@lru_cache(maxsize=4)
def reason_code_statements(policy_id: str, directory: Path | None = None) -> dict[str, str]:
    """CMS statement text per reason code, for the provider letter and reviewer summary."""
    root = directory or DEFAULT_POLICY_DIR
    path = root / "reason_codes" / REASON_CODE_FILES[policy_id]
    data = json.loads(path.read_text(encoding="utf-8"))
    return {code: str(entry["statement"]) for code, entry in data["codes"].items()}


def load_policy_file(path: Path) -> Policy:
    return Policy.model_validate_json(path.read_text(encoding="utf-8"))


def load_policies(directory: Path | None = None) -> PolicySet:
    """Load every ``*.json`` policy in the directory and validate it. Raises ``PolicyError``."""
    root = directory or DEFAULT_POLICY_DIR
    policies: dict[str, Policy] = {}
    problems: list[str] = []
    for path in sorted(root.glob("*.json")):
        if path.name == "hcpcs_map.json":
            continue
        policy = load_policy_file(path)
        if policy.policy_id in policies:
            problems.append(f"{path.name}: duplicate policy_id {policy.policy_id}")
        policies[policy.policy_id] = policy
        text = (root / "text" / text_file_name(policy.policy_id)).read_text(encoding="utf-8")
        codes = load_reason_codes(root, policy.policy_id)
        problems.extend(f"{path.name}: {p}" for p in check_policy(policy, text, codes))

    hcpcs_map: dict[str, str] = json.loads((root / "hcpcs_map.json").read_text(encoding="utf-8"))
    problems.extend(_check_hcpcs_map(hcpcs_map, policies))
    if problems:
        raise PolicyError("\n".join(problems))
    return PolicySet(policies=policies, hcpcs_map=hcpcs_map)


@lru_cache(maxsize=1)
def default_policies() -> PolicySet:
    """The repository's policies, loaded once per process."""
    return load_policies()


# ---------------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------------


def check_policy(policy: Policy, source_text: str, reason_codes: set[str]) -> list[str]:
    """Every problem with one policy, as human-readable strings (empty list means valid)."""
    problems: list[str] = []
    criterion_ids = [criterion.id for criterion in policy.criteria]
    if len(set(criterion_ids)) != len(criterion_ids):
        problems.append("criterion ids are not unique")

    used_facts: set[str] = set()
    for criterion in policy.criteria:
        problems.extend(f"{criterion.id}: {p}" for p in _check_rule(criterion.rule, policy.facts))
        used_facts.update(name for name in facts_read(criterion.rule) if name in policy.facts)
        if normalize(criterion.source_quote) not in normalize(source_text):
            problems.append(f"{criterion.id}: source_quote is not verbatim in the NCD text")

    unused = sorted(set(policy.facts) - used_facts)
    if unused:
        problems.append(f"facts declared but never read: {', '.join(unused)}")

    referenced = list(_logic_ids(policy.logic))
    problems.extend(
        f"logic references unknown criterion {cid}"
        for cid in referenced
        if cid not in criterion_ids
    )
    problems.extend(
        f"criterion {cid} is not used in the logic"
        for cid in criterion_ids
        if cid not in referenced
    )

    for preference in policy.preferences:
        for name in (preference.prefer, preference.over):
            if name not in policy.facts:
                problems.append(f"preference names unknown fact {name}")
        if normalize(preference.source_quote) not in normalize(source_text):
            problems.append("preference source_quote is not verbatim in the NCD text")

    for code in sorted(_codes_used(policy) - reason_codes):
        problems.append(f"reason code {code} is not in the CMS code list")
    return problems


def _check_rule(rule: Rule, facts: dict[str, FactSpec]) -> list[str]:
    if isinstance(rule, AllRule | AnyRule | AnyFoundRule):
        children = (
            rule.all
            if isinstance(rule, AllRule)
            else rule.any
            if isinstance(rule, AnyRule)
            else rule.any_found
        )
        return [problem for child in children for problem in _check_rule(child, facts)]
    if isinstance(rule, IfThenRule):
        return _check_rule(rule.if_, facts) + _check_rule(rule.then, facts)

    names = facts_read(rule)
    unknown = [name for name in names if name not in facts]
    if unknown:
        return [f"rule reads undeclared fact {name}" for name in unknown]
    spec = facts[rule.fact]
    allowed = set(spec.values or [])

    if isinstance(rule, CompareRule):
        if rule.op != "==":
            return [] if spec.type == "number" else [f"{rule.op} needs a number fact ({rule.fact})"]
        return _check_equals(rule, spec, allowed)
    if isinstance(rule, RangeRule):
        problems = [] if spec.type == "number" else [f"range needs a number fact ({rule.fact})"]
        if rule.lo >= rule.hi:
            problems.append(f"range on {rule.fact} has lo >= hi")
        return problems
    if isinstance(rule, MembershipRule):
        if spec.type != "enum":
            return [f"{rule.op} needs an enum fact ({rule.fact})"]
        return [
            f"{v} is not an allowed value of {rule.fact}" for v in rule.values if v not in allowed
        ]
    if isinstance(rule, IntersectsRule):
        if spec.type != "enum_list":
            return [f"intersects needs an enum_list fact ({rule.fact})"]
        return [
            f"{v} is not an allowed value of {rule.fact}" for v in rule.values if v not in allowed
        ]
    if isinstance(rule, IsTrueRule):
        return [] if spec.type == "boolean" else [f"is_true needs a boolean fact ({rule.fact})"]
    if isinstance(rule, ExistsRule):
        return [] if spec.type != "enum_list" else [f"exists can't test a list fact ({rule.fact})"]
    if isinstance(rule, DateBeforeRule | WithinDaysRule):
        if spec.type != "date" or facts[rule.other].type != "date":
            return [f"{rule.op} needs two date facts ({rule.fact}, {rule.other})"]
        return []
    return [f"unsupported rule {type(rule).__name__}"]  # pragma: no cover


def _check_equals(rule: CompareRule, spec: FactSpec, allowed: set[str]) -> list[str]:
    value = rule.value
    if spec.type == "enum":
        ok = isinstance(value, str) and value in allowed
    elif spec.type == "boolean":
        ok = isinstance(value, bool)
    elif spec.type == "number":
        ok = isinstance(value, int | float) and not isinstance(value, bool)
    else:
        ok = False
    return [] if ok else [f"== {value!r} does not fit {spec.type} fact {rule.fact}"]


def _logic_ids(node: LogicNode) -> Iterable[str]:
    if isinstance(node, str):
        yield node
        return
    children = node.all if isinstance(node, LogicAll) else node.any
    for child in children:
        yield from _logic_ids(child)


def _codes_used(policy: Policy) -> set[str]:
    codes = {spec.missing_reason_code for spec in policy.facts.values()}
    for trigger, removed in policy.reason_code_suppression.items():
        codes.add(trigger)
        codes.update(removed)
    for criterion in policy.criteria:
        codes.update(_rule_codes(criterion.rule))
    return codes


def _rule_codes(rule: Rule) -> set[str]:
    codes = {rule.reason_if_false} if rule.reason_if_false else set()
    if isinstance(rule, AllRule):
        children: list[Rule] = list(rule.all)
    elif isinstance(rule, AnyRule):
        children = list(rule.any)
    elif isinstance(rule, AnyFoundRule):
        children = list(rule.any_found)
    elif isinstance(rule, IfThenRule):
        children = [rule.if_, rule.then]
    else:
        children = []
    for child in children:
        codes |= _rule_codes(child)
    return codes


def _check_hcpcs_map(hcpcs_map: dict[str, str], policies: dict[str, Policy]) -> list[str]:
    problems = [
        f"hcpcs_map: {code} maps to unknown policy {pid}"
        for code, pid in hcpcs_map.items()
        if pid not in policies
    ]
    for policy in policies.values():
        problems.extend(
            f"hcpcs_map: {code} from {policy.policy_id} is missing or mapped elsewhere"
            for code in policy.hcpcs
            if hcpcs_map.get(code) != policy.policy_id
        )
    return problems
