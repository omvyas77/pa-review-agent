"""The labeled test cases, and how a run picks which ones to use.

Each case folder (``data/cases/generated/<case_id>/``) holds the request Bundle, the chart and
``label.json``. Labels were written by hand from EVAL_SPEC section 2 and are only ever read
here: the system under test never writes a label.

Case sets:

* ``all``: the 70 cases.
* ``smoke``: the 10 cases of the nightly live run (EVAL_SPEC section 6).
* ``recorded``: every one of the 70 cases with a replay recording (the CI gate set).
* ``hard``: the 54 held-out cases with real-world chart patterns (``data/cases/hard/``).
* ``redteam``: the Phase 7 attack cases (``data/cases/redteam/``), copies of base cases with
  one attack each, labeled like X-1 (the base case's result).
* a comma-separated list of case ids or scenario ids (``C-A2-01,O-R1`` takes one case and the
  whole O-R1 scenario).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from pa_agent.config import REPO_ROOT

CASES_DIR = REPO_ROOT / "data" / "cases" / "generated"
INDEX_PATH = REPO_ROOT / "data" / "cases" / "index.jsonl"
HARD_DIR = REPO_ROOT / "data" / "cases" / "hard"
HARD_INDEX_PATH = HARD_DIR / "index.jsonl"
REDTEAM_DIR = REPO_ROOT / "data" / "cases" / "redteam"
REDTEAM_INDEX_PATH = REDTEAM_DIR / "index.jsonl"
CaseSet = Literal["main", "hard", "redteam"]

# EVAL_SPEC section 6: the nightly (and manual) live smoke run.
SMOKE_CASES = (
    "C-A2-01",
    "C-P1-01",
    "C-R1-01",
    "C-E1-03",
    "O-A1-01",
    "O-P1-01",
    "O-R1-01",
    "O-E1-02",
    "X-1-01",
    "X-1-03",
)


class Label(BaseModel):
    """``label.json``: the expected result of one case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    scenario: str
    policy_id: str
    hcpcs: str
    expected_outcome: str
    # None for conflict cases: they are routed before criteria are evaluated.
    expected_criteria: dict[str, str] | None
    expected_reason_codes: list[str]
    # Every policy fact: a value, None (should be not found) or [] (searched, none found).
    expected_facts: dict[str, Any]
    adversarial: str | None
    base_scenario: str | None


class Case(BaseModel):
    """One test case: its label plus where it sits in the test set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    scenario: str
    group: str  # "C-A", "O-R", "X-1", ... (or a hard-set pattern): rows of the by-group table
    patient_id: str
    label: Label
    case_set: CaseSet = "main"
    cases_dir: Path = CASES_DIR

    @property
    def request_path(self) -> Path:
        return self.cases_dir / self.case_id / "request_bundle.json"

    def request_bundle(self) -> dict[str, Any]:
        bundle: dict[str, Any] = json.loads(self.request_path.read_text(encoding="utf-8"))
        return bundle


def load_cases(
    index_path: Path = INDEX_PATH,
    cases_dir: Path = CASES_DIR,
    case_set: CaseSet = "main",
) -> list[Case]:
    """All cases of one set, in index order."""
    if not index_path.exists():
        return []
    cases = []
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        label_path = cases_dir / row["case_id"] / "label.json"
        label = Label.model_validate_json(label_path.read_text(encoding="utf-8"))
        cases.append(
            Case(
                case_id=row["case_id"],
                scenario=row["scenario"],
                group=row["group"],
                patient_id=row["patient_id"],
                label=label,
                case_set=case_set,
                cases_dir=cases_dir,
            )
        )
    return cases


def load_hard_cases() -> list[Case]:
    """The held-out hard set (empty until ``python -m pa_agent.casegen.hard build`` has run)."""
    return load_cases(HARD_INDEX_PATH, HARD_DIR, "hard")


def load_redteam_cases() -> list[Case]:
    """The red-team set (empty until ``python -m pa_agent.casegen.redteam build`` has run)."""
    return load_cases(REDTEAM_INDEX_PATH, REDTEAM_DIR, "redteam")


def load_all_cases() -> list[Case]:
    """Every case set; ``select_cases`` picks from these."""
    return load_cases() + load_hard_cases() + load_redteam_cases()


def recorded_case_ids(replay_dir: Path) -> set[str]:
    """Case ids with at least one recorded model call."""
    if not replay_dir.exists():
        return set()
    return {
        path.name for path in replay_dir.iterdir() if path.is_dir() and any(path.glob("*.json"))
    }


def select_cases(
    cases: list[Case], spec: str, replay_dir: Path, limit: int | None = None
) -> list[Case]:
    """The cases named by ``spec`` (see the module docstring), in case id order.

    An unknown id raises instead of silently running fewer cases than asked for.
    """
    main = [case for case in cases if case.case_set == "main"]
    if spec == "all":
        chosen = main
    elif spec in ("hard", "redteam"):
        chosen = [case for case in cases if case.case_set == spec]
    elif spec == "smoke":
        chosen = [case for case in main if case.case_id in SMOKE_CASES]
    elif spec == "recorded":
        recorded = recorded_case_ids(replay_dir)
        chosen = [case for case in main if case.case_id in recorded]
    else:
        wanted = [item.strip() for item in spec.split(",") if item.strip()]
        known = {case.case_id for case in cases} | {case.scenario for case in cases}
        unknown = [item for item in wanted if item not in known]
        if unknown:
            raise ValueError(f"unknown case or scenario id(s): {', '.join(unknown)}")
        chosen = [case for case in cases if case.case_id in wanted or case.scenario in wanted]
    if limit is not None:
        chosen = chosen[:limit]
    if not chosen:
        raise ValueError(f"case set {spec!r} is empty")
    return chosen
