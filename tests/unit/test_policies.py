"""The repository's policy files load cleanly, and the loader catches each kind of mistake."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pa_agent.policies.loader import (
    DEFAULT_POLICY_DIR,
    PolicyError,
    load_policies,
    load_reason_codes,
    normalize,
    text_file_name,
)
from pa_agent.policies.schema import FactSpec, FactValue, Policy

# --- the real policies ------------------------------------------------------------------------


def test_both_policies_load_and_map_their_hcpcs_codes() -> None:
    policies = load_policies()
    assert set(policies.policies) == {"NCD-240.4", "NCD-240.2"}
    assert policies.for_hcpcs("E0601") is policies.policies["NCD-240.4"]
    assert policies.for_hcpcs("E1390") is policies.policies["NCD-240.2"]
    assert policies.for_hcpcs("K0001") is None


@pytest.mark.parametrize("policy_id", ["NCD-240.4", "NCD-240.2"])
def test_every_criterion_quote_is_verbatim_in_the_ncd_text(policy_id: str) -> None:
    policy = load_policies().policies[policy_id]
    text = normalize((DEFAULT_POLICY_DIR / "text" / text_file_name(policy_id)).read_text())
    for criterion in policy.criteria:
        assert criterion.source_quote.strip()
        assert normalize(criterion.source_quote) in text, criterion.id


@pytest.mark.parametrize("policy_id", ["NCD-240.4", "NCD-240.2"])
def test_every_reason_code_exists_in_the_cms_list(policy_id: str) -> None:
    policy = load_policies().policies[policy_id]
    codes = load_reason_codes(DEFAULT_POLICY_DIR, policy_id)
    used = {spec.missing_reason_code for spec in policy.facts.values()}
    for trigger, removed in policy.reason_code_suppression.items():
        used |= {trigger, *removed}
    raw = json.dumps([c.model_dump(mode="json") for c in policy.criteria])
    used |= {code for code in codes if f'"{code}"' in raw}
    assert used <= codes


def test_both_policies_were_verified_by_hand_against_the_ncd_text() -> None:
    # verified_on is set only after a person compares every criterion with the NCD text.
    # Re-check and update it whenever a criterion, quote or assumption changes.
    for policy in load_policies().policies.values():
        assert policy.verified_on is not None
        verified = date.fromisoformat(policy.verified_on)
        assert verified >= date.fromisoformat(policy.version_effective)


# --- the loader catches mistakes --------------------------------------------------------------


@pytest.fixture
def policy_dir(tmp_path: Path) -> Path:
    """A writable copy of data/policies."""
    target = tmp_path / "policies"
    shutil.copytree(DEFAULT_POLICY_DIR, target)
    return target


def edit_cpap(directory: Path, change: Callable[[dict[str, Any]], None]) -> None:
    path = directory / "ncd_240_4.json"
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def criterion(data: dict[str, Any], cid: str) -> dict[str, Any]:
    return next(c for c in data["criteria"] if c["id"] == cid)


MISTAKES: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
    (
        "undeclared fact",
        lambda d: criterion(d, "CPAP-4")["rule"].update(fact="ahi"),
        "undeclared fact ahi",
    ),
    (
        "number op on enum",
        lambda d: criterion(d, "CPAP-4")["rule"].update(fact="sleep_test_type"),
        ">= needs a number fact",
    ),
    (
        "enum value not allowed",
        lambda d: criterion(d, "CPAP-3")["rule"]["all"][0]["values"].append("MRI"),
        "MRI is not an allowed value",
    ),
    (
        "intersects on scalar",
        lambda d: criterion(d, "CPAP-5")["rule"]["all"][1]["any"][0].update(fact="ahi_or_rdi"),
        "intersects needs an enum_list",
    ),
    (
        "intersects bad value",
        lambda d: criterion(d, "CPAP-5")["rule"]["all"][1]["any"][0]["values"].append("SNORING"),
        "SNORING is not an allowed value",
    ),
    (
        "membership on number",
        lambda d: criterion(d, "CPAP-3")["rule"]["all"][0].update(fact="ahi_or_rdi"),
        "in needs an enum fact",
    ),
    (
        "range on enum",
        lambda d: criterion(d, "CPAP-5")["rule"]["all"][0].update(fact="sleep_test_type"),
        "range needs a number fact",
    ),
    (
        "empty range",
        lambda d: criterion(d, "CPAP-5")["rule"]["all"][0].update(lo=15, hi=5),
        "lo >= hi",
    ),
    (
        "is_true on number",
        lambda d: criterion(d, "CPAP-2")["rule"]["all"][0].update(fact="ahi_or_rdi"),
        "is_true needs a boolean",
    ),
    (
        "date op on number",
        lambda d: criterion(d, "CPAP-2")["rule"]["all"][1].update(other="ahi_or_rdi"),
        "needs two date facts",
    ),
    (
        "== wrong enum",
        lambda d: criterion(d, "CPAP-3")["rule"]["all"][1]["if"].update(value="HST_TYPE_V"),
        "does not fit enum",
    ),
    (
        "== on list",
        lambda d: criterion(d, "CPAP-4").update(
            rule={"op": "==", "fact": "osa_symptoms", "value": "INSOMNIA"}
        ),
        "does not fit enum_list",
    ),
    (
        "== string on number",
        lambda d: criterion(d, "CPAP-4").update(
            rule={"op": "==", "fact": "ahi_or_rdi", "value": "15"}
        ),
        "does not fit number",
    ),
    (
        "== number on boolean",
        lambda d: criterion(d, "CPAP-2")["rule"]["all"][0].update(op="==", value=1),
        "does not fit boolean",
    ),
    (
        "exists on list",
        lambda d: criterion(d, "CPAP-4").update(rule={"op": "exists", "fact": "osa_symptoms"}),
        "exists can't test a list",
    ),
    (
        "quote edited",
        lambda d: criterion(d, "CPAP-4").update(source_quote="AHI or RDI of at least 15"),
        "not verbatim",
    ),
    (
        "unknown reason code",
        lambda d: criterion(d, "CPAP-5")["rule"]["all"][0].update(reason_if_false="CP999"),
        "CP999 is not in the CMS code list",
    ),
    (
        "unused fact",
        lambda d: d["facts"].update(
            snoring={"type": "boolean", "source": "llm", "missing_reason_code": "CP101"}
        ),
        "never read: snoring",
    ),
    (
        "unknown criterion in logic",
        lambda d: d["logic"]["all"].append("CPAP-9"),
        "unknown criterion CPAP-9",
    ),
    (
        "criterion left out of logic",
        lambda d: d["logic"]["all"].remove("CPAP-1"),
        "CPAP-1 is not used",
    ),
    ("duplicate criterion id", lambda d: criterion(d, "CPAP-5").update(id="CPAP-4"), "not unique"),
    (
        "preference on unknown fact",
        lambda d: d["preferences"].append(
            {"prefer": "x", "over": "ahi_or_rdi", "source_quote": "AHI or RDI"}
        ),
        "unknown fact x",
    ),
    (
        "preference quote edited",
        lambda d: d["preferences"].append(
            {"prefer": "ahi_or_rdi", "over": "ahi_or_rdi", "source_quote": "made up"}
        ),
        "preference source_quote",
    ),
    ("hcpcs not mapped", lambda d: d["hcpcs"].append("E0470"), "E0470 from NCD-240.4 is missing"),
]


@pytest.mark.parametrize(("label", "change", "message"), MISTAKES, ids=[m[0] for m in MISTAKES])
def test_loader_reports_mistake(
    policy_dir: Path, label: str, change: Callable[[dict[str, Any]], None], message: str
) -> None:
    edit_cpap(policy_dir, change)
    with pytest.raises(PolicyError, match=message):
        load_policies(policy_dir)


def test_hcpcs_map_pointing_at_unknown_policy(policy_dir: Path) -> None:
    (policy_dir / "hcpcs_map.json").write_text(
        json.dumps({"E0601": "NCD-240.4", "E1390": "NCD-240.2", "E0424": "NCD-999"})
    )
    with pytest.raises(PolicyError, match="unknown policy NCD-999"):
        load_policies(policy_dir)


def test_duplicate_policy_id(policy_dir: Path) -> None:
    shutil.copy(policy_dir / "ncd_240_4.json", policy_dir / "ncd_240_4_copy.json")
    with pytest.raises(PolicyError, match="duplicate policy_id"):
        load_policies(policy_dir)


# --- schema-level guards ----------------------------------------------------------------------


def test_enum_fact_needs_values_and_other_facts_must_not_have_them() -> None:
    with pytest.raises(ValidationError, match="must list their allowed values"):
        FactSpec(type="enum", source="llm", missing_reason_code="X")
    with pytest.raises(ValidationError, match="only enum facts"):
        FactSpec(type="number", source="llm", values=["1"], missing_reason_code="X")


def test_found_fact_needs_value_and_subject_and_conflict_needs_candidates() -> None:
    with pytest.raises(ValidationError, match="needs a value and a subject"):
        FactValue(status="found", value=9)
    with pytest.raises(ValidationError, match="at least two candidates"):
        FactValue(status="conflict")


def test_rule_with_unknown_shape_is_rejected() -> None:
    raw = json.loads((DEFAULT_POLICY_DIR / "ncd_240_4.json").read_text())
    raw["criteria"][0]["rule"] = {"op": "matches_regex", "fact": "x"}
    with pytest.raises(ValidationError):
        Policy.model_validate(raw)
    raw["criteria"][0]["rule"] = ["not", "an", "object"]
    with pytest.raises(ValidationError):
        Policy.model_validate(raw)


def test_policy_round_trips_through_json() -> None:
    raw = (DEFAULT_POLICY_DIR / "ncd_240_2.json").read_text()
    policy = Policy.model_validate_json(raw)
    again = Policy.model_validate_json(policy.model_dump_json(by_alias=True))
    assert again == policy


def test_reason_code_statements_are_the_cms_text() -> None:
    from pa_agent.policies.loader import reason_code_statements

    statements = reason_code_statements("NCD-240.4")
    assert statements["CP100"].startswith(
        "The medical record documentation does not contain a sleep"
    )
    assert "OX400" in reason_code_statements("NCD-240.2")
