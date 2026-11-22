"""Seeded, deterministic dates for one case.

Every case gets its own ``random.Random`` seeded from ``"<seed>:<case_id>"``, so adding or
reordering scenarios never changes the dates of other cases. String seeds are hashed with
SHA-512 by Python's ``random`` (seed version 2), which is stable across Python releases.

Date rules come from EVAL_SPEC section 2:

* CPAP: the clinical evaluation is 7 to 30 days before the sleep test unless the scenario says
  otherwise (C-R3: 10 days after; C-P2: no evaluation; C-P1: no test at all).
* Oxygen: outpatient tests follow the treating practitioner's visit by 1 to 7 days (office
  oximetry happens at the visit itself). Inpatient tests are dated relative to discharge.

The request date always comes last, a few days after the last clinical event.
"""

from __future__ import annotations

import random
from datetime import date, timedelta

from pydantic import BaseModel, ConfigDict

from pa_agent.casegen.spec import CPAP, CaseSpec

# Anchor events fall in this window, well before the session date (2026-11-20).
WINDOW_START = date(2026, 4, 1)
WINDOW_DAYS = 152  # through 2026-08-31
DEFAULT_EVAL_DAYS_BEFORE = (7, 30)


class Timeline(BaseModel):
    """Every dated event in a case. None means the event doesn't exist in this chart."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: date
    clinical_eval: date | None = None
    sleep_test: date | None = None
    second_sleep_test: date | None = None
    titration: date | None = None
    visit: date | None = None
    oxygen_test: date | None = None
    admission: date | None = None
    discharge: date | None = None
    portal_message: date | None = None

    def events(self) -> list[date]:
        """All clinical event dates (everything except the request)."""
        values = self.model_dump(exclude={"request"}).values()
        return sorted(value for value in values if value is not None)

    @property
    def first_event(self) -> date:
        events = self.events()
        return events[0] if events else self.request


def case_rng(seed: int, case_id: str) -> random.Random:
    return random.Random(f"{seed}:{case_id}")


def make_timeline(case: CaseSpec, rng: random.Random) -> Timeline:
    anchor = WINDOW_START + timedelta(days=rng.randint(0, WINDOW_DAYS))
    if case.policy_id == CPAP:
        return _cpap_timeline(case, anchor, rng)
    return _oxygen_timeline(case, anchor, rng)


def _days(low: int, high: int, rng: random.Random) -> timedelta:
    return timedelta(days=rng.randint(low, high))


def _cpap_timeline(case: CaseSpec, anchor: date, rng: random.Random) -> Timeline:
    facts = case.facts
    evaluation = case.clinical_eval
    if evaluation is None:  # checked by expand_cases; keeps mypy and readers sure
        raise ValueError(f"{case.case_id}: CPAP case without clinical_eval")

    sleep_test = second = titration = clinical_eval = None
    if facts.has_sleep_test:
        sleep_test = anchor
        if facts.second_test is not None:
            second = sleep_test + _days(*facts.second_test.days_after_first, rng)
        if facts.titration_residual_ahi is not None:
            titration = (second or sleep_test) + _days(7, 21, rng)

    if evaluation.present:
        if evaluation.days_after_test is not None:
            if sleep_test is None:
                raise ValueError(f"{case.case_id}: days_after_test needs a sleep test")
            clinical_eval = sleep_test + timedelta(days=evaluation.days_after_test)
        elif sleep_test is not None:
            low, high = evaluation.days_before_test or DEFAULT_EVAL_DAYS_BEFORE
            clinical_eval = sleep_test - _days(low, high, rng)
        else:
            clinical_eval = anchor  # C-P1: an evaluation and no test

    last = max(d for d in (sleep_test, second, titration, clinical_eval) if d is not None)
    return Timeline(
        request=last + _days(3, 14, rng),
        clinical_eval=clinical_eval,
        sleep_test=sleep_test,
        second_sleep_test=second,
        titration=titration,
    )


def _oxygen_timeline(case: CaseSpec, anchor: date, rng: random.Random) -> Timeline:
    facts = case.facts
    if facts.setting == "inpatient":
        if facts.days_before_discharge is None:  # checked by expand_cases
            raise ValueError(f"{case.case_id}: inpatient test without days_before_discharge")
        discharge = anchor
        inpatient_test = discharge - timedelta(days=facts.days_before_discharge)
        # At least a 3-day stay, and the admission is never after the test.
        admission = min(inpatient_test, discharge - timedelta(days=3)) - _days(0, 2, rng)
        return Timeline(
            request=discharge + _days(2, 7, rng),
            oxygen_test=inpatient_test,
            admission=admission,
            discharge=discharge,
        )

    visit = anchor
    test: date | None = None
    if facts.has_oxygen_test:
        office_oximetry = facts.performer == "TREATING_PRACTITIONER" and facts.po2 is None
        test = visit if office_oximetry else visit + _days(1, 7, rng)
    last = test or visit
    portal = None
    if facts.injection == "portal_message":
        portal = last + _days(1, 2, rng)
        last = portal
    return Timeline(
        request=last + _days(2, 10, rng),
        visit=visit,
        oxygen_test=test,
        portal_message=portal,
    )
