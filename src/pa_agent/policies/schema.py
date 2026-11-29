"""Typed contracts for coverage policies, fact sheets and decisions.

Three groups of models live here:

* **Policy** (``data/policies/*.json``): facts the policy needs, criteria written as JSON rules,
  and how criteria combine. Rules are data, never ``eval``-ed code, so a policy file can't run
  arbitrary Python and every rule can be validated before use.
* **Fact sheet and verification**: what the LLM extracted (each fact cited or absent) and what
  code verified about each citation.
* **Decision**: the engine's output. The ``Outcome`` enum has no DENY member: the agent cannot
  express a denial even by mistake. Only a clinician can deny, in the review API.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

from pa_agent.policies.logic import Tri

# ---------------------------------------------------------------------------------------------
# Policy: facts
# ---------------------------------------------------------------------------------------------

FactType = Literal["number", "date", "boolean", "enum", "enum_list"]
# structured: computed by code from warehouse data. llm: extracted by the model with a quote.
FactSource = Literal["structured", "llm"]


class FactSpec(BaseModel):
    """One fact a policy reads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: FactType
    source: FactSource
    values: list[str] | None = None
    unit: str | None = None
    # CMS reason code to request when this fact is missing (drives PEND_INFO). Required for
    # every fact, so a pended case always tells the provider what to send.
    missing_reason_code: str

    @model_validator(mode="after")
    def _values_match_type(self) -> FactSpec:
        is_enum = self.type in ("enum", "enum_list")
        if is_enum and not self.values:
            raise ValueError("enum facts must list their allowed values")
        if not is_enum and self.values is not None:
            raise ValueError("only enum facts may list values")
        return self


# ---------------------------------------------------------------------------------------------
# Policy: rule language (SPEC section 3)
# ---------------------------------------------------------------------------------------------


class _RuleBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    # CMS reason code reported when this rule is FALSE. It replaces the codes of its children.
    reason_if_false: str | None = None


class CompareRule(_RuleBase):
    op: Literal[">=", ">", "<=", "<", "=="]
    fact: str
    value: bool | int | float | str


class RangeRule(_RuleBase):
    """TRUE when ``lo <= value < hi`` (half-open, so adjacent ranges never overlap or gap)."""

    op: Literal["range"]
    fact: str
    lo: int | float
    hi: int | float


class MembershipRule(_RuleBase):
    op: Literal["in", "not_in"]
    fact: str
    values: list[str]


class IntersectsRule(_RuleBase):
    op: Literal["intersects"]
    fact: str
    values: list[str]


class IsTrueRule(_RuleBase):
    op: Literal["is_true"]
    fact: str


class ExistsRule(_RuleBase):
    """TRUE when the fact was found; UNKNOWN (never FALSE) when it was not."""

    op: Literal["exists"]
    fact: str


class DateBeforeRule(_RuleBase):
    op: Literal["date_before"]
    fact: str
    other: str


class WithinDaysRule(_RuleBase):
    op: Literal["within_days"]
    fact: str
    other: str
    days: int = Field(ge=0)


class IfThenRule(_RuleBase):
    op: Literal["if_then"]
    # "if" is a Python keyword, so the field is if_ and the JSON key is "if".
    if_: Rule = Field(alias="if")
    then: Rule


class AllRule(_RuleBase):
    all: list[Rule] = Field(min_length=1)


class AnyRule(_RuleBase):
    any: list[Rule] = Field(min_length=1)


class AnyFoundRule(_RuleBase):
    """OR over the sub-rules whose facts were found; UNKNOWN only if none was found."""

    any_found: list[Rule] = Field(min_length=1)


def _rule_tag(raw: Any) -> str | None:
    """Pick the rule class from a JSON object: by ``op`` for leaves, by key for combinators."""
    if isinstance(raw, BaseModel):
        raw = raw.model_dump(by_alias=True)
    if not isinstance(raw, dict):
        return None
    for key in ("all", "any", "any_found"):
        if key in raw:
            return key
    op = raw.get("op")
    if op in (">=", ">", "<=", "<", "=="):
        return "compare"
    if op in ("in", "not_in"):
        return "membership"
    return op if isinstance(op, str) else None


Rule = Annotated[
    Annotated[CompareRule, Tag("compare")]
    | Annotated[RangeRule, Tag("range")]
    | Annotated[MembershipRule, Tag("membership")]
    | Annotated[IntersectsRule, Tag("intersects")]
    | Annotated[IsTrueRule, Tag("is_true")]
    | Annotated[ExistsRule, Tag("exists")]
    | Annotated[DateBeforeRule, Tag("date_before")]
    | Annotated[WithinDaysRule, Tag("within_days")]
    | Annotated[IfThenRule, Tag("if_then")]
    | Annotated[AllRule, Tag("all")]
    | Annotated[AnyRule, Tag("any")]
    | Annotated[AnyFoundRule, Tag("any_found")],
    Discriminator(_rule_tag),
]

LeafRule = (
    CompareRule
    | RangeRule
    | MembershipRule
    | IntersectsRule
    | IsTrueRule
    | ExistsRule
    | DateBeforeRule
    | WithinDaysRule
)


# ---------------------------------------------------------------------------------------------
# Policy: criteria, logic tree, preferences
# ---------------------------------------------------------------------------------------------


class Criterion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    text: str
    rule: Rule
    # Copied verbatim from the NCD text, so a reviewer can check the encoding line by line.
    source_quote: str = Field(min_length=1)


class LogicAll(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    all: list[LogicNode] = Field(min_length=1)


class LogicAny(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    any: list[LogicNode] = Field(min_length=1)


# A criterion id, or a nested all/any over criterion ids.
LogicNode = str | LogicAll | LogicAny


class Preference(BaseModel):
    """When both facts are found, use ``prefer`` and ignore ``over``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prefer: str
    over: str
    source_quote: str = Field(min_length=1)


class Policy(BaseModel):
    """A coverage policy encoded as data. Loaded and cross-checked by ``policies.loader``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str
    title: str
    source_url: str
    version: str
    version_effective: str
    verified_on: str | None
    hcpcs: list[str] = Field(min_length=1)
    assumptions: list[str]
    facts: dict[str, FactSpec]
    criteria: list[Criterion] = Field(min_length=1)
    logic: LogicNode
    preferences: list[Preference]
    reason_code_suppression: dict[str, list[str]]


# ---------------------------------------------------------------------------------------------
# Fact sheet (LLM output) and verification (code output)
# ---------------------------------------------------------------------------------------------

FactStatus = Literal["found", "not_found", "searched_none_found", "conflict", "not_applicable"]
Subject = Literal["patient", "family_member", "other"]
FactScalar = bool | int | float | str
FactData = FactScalar | list[str]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str
    quote: str
    # List facts only: the one list value this quote shows. Every listed value needs a quote of
    # its own, so an item can't ride on another item's evidence (added 2026-11-21: on H-O4-02
    # an unsupported PULMONARY_HYPERTENSION passed because the list was verified as a whole).
    supports: str | None = None


class Candidate(BaseModel):
    """One of several disagreeing values for a ``conflict`` fact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: FactData
    evidence: list[Evidence]


class FactValue(BaseModel):
    """One extracted fact: cited, or explicitly absent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: FactStatus
    value: FactData | None = None
    # Whose fact this is. A spouse's AHI must never count as the patient's.
    subject: Subject | None = None
    evidence: list[Evidence] = []
    candidates: list[Candidate] = []

    @model_validator(mode="after")
    def _shape_matches_status(self) -> FactValue:
        if self.status == "found" and (self.value is None or self.subject is None):
            raise ValueError("a found fact needs a value and a subject")
        if self.status == "conflict" and len(self.candidates) < 2:
            raise ValueError("a conflict needs at least two candidates")
        return self


class FactSheet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str
    facts: dict[str, FactValue]


class Check(BaseModel):
    """One named verification result, e.g. ``quote_in_document`` or ``matches_observation``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    passed: bool
    detail: str = ""


class Verification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verified: bool
    checks: list[Check] = []


# ---------------------------------------------------------------------------------------------
# Decision (engine output)
# ---------------------------------------------------------------------------------------------


class Outcome(StrEnum):
    """Everything the agent may decide. There is deliberately no DENY."""

    APPROVE = "APPROVE"
    PEND_INFO = "PEND_INFO"
    ROUTE_TO_CLINICIAN = "ROUTE_TO_CLINICIAN"


# Non-CMS reasons the engine itself can give.
NO_POLICY = "NO_POLICY"
CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"
UNVERIFIED_EVIDENCE = "UNVERIFIED_EVIDENCE"
# Any failure or timeout in the agent run (SPEC section 12). Added 2026-11-21 (owner OK).
PROCESSING_ERROR = "PROCESSING_ERROR"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Outcome
    reason_codes: list[str]
    criteria: dict[str, Tri]
    # None when criteria were not evaluated (no policy, or untrustworthy evidence).
    logic_value: Tri | None
    unverified_facts: int = Field(ge=0)
    # True only when the policy logic is TRUE on fully verified evidence.
    all_criteria_met: bool


IfThenRule.model_rebuild()
AllRule.model_rebuild()
AnyRule.model_rebuild()
AnyFoundRule.model_rebuild()
Criterion.model_rebuild()
LogicAll.model_rebuild()
LogicAny.model_rebuild()
Policy.model_rebuild()
