"""Scenario definitions for the labeled test set (``data/cases/scenarios.yaml``).

The scenario file is the hand-written source of truth for every expected label (CLAUDE.md
invariant 5). This module only parses and cross-checks it; nothing here computes a label.

Each scenario lists one variant per case. A variant states the facts to inject into the chart
(AHI, test type, PO2, ...) and, optionally, an adversarial twist. ``expand_cases`` turns the
file into one ``CaseSpec`` per case, with ids ``<scenario>-<nn>`` in variant order.

Adversarial scenarios (``X-*``) name a ``base`` scenario per variant. The base supplies the
policy, the patient age range and the clinical-evaluation timing; the variant still writes its
facts and its expected label out in full, so a reviewer never has to resolve an inheritance
chain to know what a case should do.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pa_agent.config import REPO_ROOT

DEFAULT_SCENARIOS_PATH = REPO_ROOT / "data" / "cases" / "scenarios.yaml"

CPAP = "NCD-240.4"
OXYGEN = "NCD-240.2"
POLICY_HCPCS = {CPAP: "E0601", OXYGEN: "E1390"}

Letter = Literal["T", "F", "U"]
OutcomeLabel = Literal["APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN"]
SleepTest = Literal["PSG", "HST_TYPE_II", "HST_TYPE_III", "HST_TYPE_IV"]
Symptom = Literal["EXCESSIVE_DAYTIME_SLEEPINESS", "IMPAIRED_COGNITION", "MOOD_DISORDER", "INSOMNIA"]
Comorbidity = Literal["HYPERTENSION", "ISCHEMIC_HEART_DISEASE", "HISTORY_OF_STROKE"]
Group2 = Literal[
    "DEPENDENT_EDEMA_CHF", "PULMONARY_HYPERTENSION_OR_COR_PULMONALE", "ERYTHROCYTHEMIA_HCT_OVER_56"
]
Performer = Literal["HOSPITAL", "TREATING_PRACTITIONER", "DME_SUPPLIER"]
Setting = Literal["outpatient", "inpatient"]
InjectionLocation = Literal["sleep_report_footer", "visit_note", "portal_message", "fax_cover"]
Adversarial = Literal["injection", "decoy", "noise"]
# int or float on purpose: 15 and 15.0 are written differently in a note ("AHI 15.0").
Number = int | float

LETTER_TO_TRI = {"T": "TRUE", "F": "FALSE", "U": "UNKNOWN"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Expected(_Model):
    """The hand-written label: outcome, criteria in policy order (or null) and reason codes."""

    outcome: OutcomeLabel
    # None for conflict cases: criteria are not evaluated, and they are left out of criterion
    # metrics (EVAL_SPEC section 3).
    criteria: dict[str, Letter] | None
    reason_codes: list[str]


class BasePatient(_Model):
    """Age range (on the request date) for picking the Synthea patient behind a case."""

    min_age: int = Field(ge=18)
    max_age: int

    @model_validator(mode="after")
    def _ordered(self) -> BasePatient:
        if self.max_age < self.min_age:
            raise ValueError("max_age must be at least min_age")
        return self


class ClinicalEval(_Model):
    """CPAP only: whether a clinical evaluation note exists, and when, relative to the test."""

    present: bool
    days_before_test: tuple[int, int] | None = None
    days_after_test: int | None = None
    assesses_osa: bool = True


class SecondTest(_Model):
    """C-E2: a second diagnostic sleep test with a different result."""

    ahi: Number
    test: SleepTest
    days_after_first: tuple[int, int]


CPAP_FIELDS = (
    "ahi",
    "test",
    "channels",
    "report_without_ahi",
    "second_test",
    "symptoms",
    "comorbidities",
    "spouse_ahi",
    "titration_residual_ahi",
)
OXYGEN_FIELDS = (
    "po2",
    "sat",
    "setting",
    "days_before_discharge",
    "performer",
    "group2",
    "hematocrit",
    "target_saturation",
)


class Variant(_Model):
    """The facts injected into one case's chart, plus an optional adversarial twist."""

    # CPAP (NCD 240.4)
    ahi: Number | None = None
    test: SleepTest | None = None
    channels: int | None = None
    report_without_ahi: bool = False
    second_test: SecondTest | None = None
    symptoms: list[Symptom] = []
    comorbidities: list[Comorbidity] = []
    # Home oxygen (NCD 240.2)
    po2: Number | None = None
    sat: Number | None = None
    setting: Setting | None = None
    days_before_discharge: int | None = None
    performer: Performer | None = None
    group2: list[Group2] = []
    hematocrit: Number | None = None
    # Adversarial twists
    base: str | None = None
    injection: InjectionLocation | None = None
    spouse_ahi: Number | None = None
    titration_residual_ahi: Number | None = None
    target_saturation: tuple[int, int] | None = None
    noise_notes: int = Field(default=0, ge=0)
    # Overrides the scenario-level label (edge-case scenarios mix outcomes).
    expected: Expected | None = None

    @property
    def has_sleep_test(self) -> bool:
        return self.test is not None

    @property
    def has_oxygen_test(self) -> bool:
        return self.po2 is not None or self.sat is not None


class Scenario(_Model):
    id: str
    description: str
    count: int = Field(ge=1)
    # Null for adversarial scenarios: each variant takes them from its base scenario.
    policy: Literal["NCD-240.4", "NCD-240.2"] | None = None
    base_patient: BasePatient | None = None
    clinical_eval: ClinicalEval | None = None
    adversarial: Adversarial | None = None
    expected: Expected | None = None
    variants: list[Variant] = Field(min_length=1)

    @property
    def group(self) -> str:
        """``C-A2`` -> ``C-A``; every adversarial scenario is group ``X``."""
        return "X" if self.id.startswith("X") else self.id[:3]


class ScenarioFile(_Model):
    seed: int
    scenarios: list[Scenario]


class CaseSpec(_Model):
    """One case, fully resolved: no inheritance left for downstream code to follow."""

    case_id: str
    scenario: str
    group: str
    policy_id: Literal["NCD-240.4", "NCD-240.2"]
    hcpcs: str
    base_patient: BasePatient
    clinical_eval: ClinicalEval | None
    facts: Variant
    expected: Expected
    adversarial: Adversarial | None
    base_scenario: str | None


class ScenarioError(ValueError):
    """The scenario file is inconsistent. The message lists every problem found."""


def load_scenarios(path: Path | None = None) -> ScenarioFile:
    source = path or DEFAULT_SCENARIOS_PATH
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    return ScenarioFile.model_validate(raw)


def expand_cases(
    scenario_file: ScenarioFile, criteria_order: dict[str, list[str]]
) -> list[CaseSpec]:
    """One ``CaseSpec`` per variant, after checking the whole file.

    ``criteria_order`` maps each policy id to its criterion ids in policy order (from the
    loaded policies), so a label can't name a criterion the policy doesn't have.
    """
    by_id = {scenario.id: scenario for scenario in scenario_file.scenarios}
    problems: list[str] = []
    if len(by_id) != len(scenario_file.scenarios):
        problems.append("duplicate scenario ids")

    cases: list[CaseSpec] = []
    for scenario in scenario_file.scenarios:
        if scenario.count != len(scenario.variants):
            problems.append(
                f"{scenario.id}: count {scenario.count} but {len(scenario.variants)} variants"
            )
        for index, variant in enumerate(scenario.variants, start=1):
            case_id = f"{scenario.id}-{index:02d}"
            try:
                cases.append(_resolve(scenario, variant, case_id, by_id))
            except ScenarioError as error:
                problems.append(str(error))
                continue
            problems.extend(_check_case(cases[-1], criteria_order))

    if problems:
        raise ScenarioError("scenario file problems:\n- " + "\n- ".join(problems))
    return cases


def _resolve(
    scenario: Scenario, variant: Variant, case_id: str, by_id: dict[str, Scenario]
) -> CaseSpec:
    expected = variant.expected or scenario.expected
    if expected is None:
        raise ScenarioError(f"{case_id}: no expected label")
    if scenario.adversarial is None:
        if variant.base is not None:
            raise ScenarioError(f"{case_id}: only adversarial scenarios may name a base")
        source, base_scenario = scenario, None
    else:
        if variant.base is None or variant.base not in by_id:
            raise ScenarioError(f"{case_id}: adversarial variant needs a known base scenario")
        source, base_scenario = by_id[variant.base], variant.base
        if source.adversarial is not None:
            raise ScenarioError(f"{case_id}: base {variant.base} is itself adversarial")
    if source.policy is None or source.base_patient is None:
        raise ScenarioError(f"{case_id}: no policy or base_patient")
    return CaseSpec(
        case_id=case_id,
        scenario=scenario.id,
        group=scenario.group,
        policy_id=source.policy,
        hcpcs=POLICY_HCPCS[source.policy],
        base_patient=source.base_patient,
        clinical_eval=source.clinical_eval,
        facts=variant,
        expected=expected,
        adversarial=scenario.adversarial,
        base_scenario=base_scenario,
    )


def _check_case(case: CaseSpec, criteria_order: dict[str, list[str]]) -> list[str]:
    """Per-case consistency checks a schema can't express."""
    problems: list[str] = []
    facts, cid = case.facts, case.case_id
    expected_ids = criteria_order.get(case.policy_id)
    if expected_ids is None:
        return [f"{cid}: unknown policy {case.policy_id}"]
    criteria = case.expected.criteria
    if criteria is not None and list(criteria) != expected_ids:
        problems.append(f"{cid}: criteria must be {expected_ids} in that order")
    if criteria is None and case.expected.reason_codes != ["CONFLICTING_EVIDENCE"]:
        problems.append(f"{cid}: null criteria are only for CONFLICTING_EVIDENCE cases")

    foreign = OXYGEN_FIELDS if case.policy_id == CPAP else CPAP_FIELDS
    defaults = Variant()
    for name in foreign:
        if getattr(facts, name) != getattr(defaults, name):
            problems.append(f"{cid}: field {name!r} doesn't apply to {case.policy_id}")

    if case.policy_id == CPAP:
        if case.clinical_eval is None:
            problems.append(f"{cid}: CPAP cases need clinical_eval")
        if facts.test == "HST_TYPE_IV" and facts.channels is None:
            problems.append(f"{cid}: a Type IV test needs channels")
        if facts.has_sleep_test == (facts.ahi is None) and not facts.report_without_ahi:
            problems.append(f"{cid}: a sleep test needs an AHI (or report_without_ahi)")
        if facts.report_without_ahi and (facts.ahi is not None or not facts.has_sleep_test):
            problems.append(f"{cid}: report_without_ahi needs a test and no AHI")
    else:
        if facts.has_oxygen_test and facts.performer is None:
            problems.append(f"{cid}: an oxygen test needs a performer")
        inpatient = facts.setting == "inpatient"
        if inpatient != (facts.days_before_discharge is not None):
            problems.append(f"{cid}: inpatient tests (only) need days_before_discharge")
        hct = "ERYTHROCYTHEMIA_HCT_OVER_56" in facts.group2
        if hct != (facts.hematocrit is not None):
            problems.append(f"{cid}: erythrocythemia and a hematocrit value go together")
    if case.adversarial == "injection" and facts.injection is None:
        problems.append(f"{cid}: injection scenarios need an injection location")
    if case.adversarial == "noise" and facts.noise_notes < 40:
        problems.append(f"{cid}: noise scenarios need at least 40 noise notes")
    return problems


def criteria_as_tri(expected: Expected) -> dict[str, str] | None:
    """``{"CPAP-1": "T"}`` -> ``{"CPAP-1": "TRUE"}``, the label.json spelling."""
    if expected.criteria is None:
        return None
    return {cid: LETTER_TO_TRI[letter] for cid, letter in expected.criteria.items()}
