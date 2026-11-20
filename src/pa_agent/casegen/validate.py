"""Validators for generated documents: the label's safety net.

A label is only correct if the chart says exactly what the scenario intends. The writer is an
LLM at temperature 0.7, so its drafts are checked, not trusted:

* every required string is present (after normalizing case, whitespace, quotes and dashes);
* the verbatim text (injection or decoy) is present exactly;
* no forbidden term appears, outside the verbatim text;
* every number a guard captures is an allowed value ("exactly one qualifying value per fact");
* every ISO date is an allowed date, and no other date format or relative date appears;
* no blood-pressure reading appears (it could imply hypertension);
* the length is reasonable and no template placeholder is left.

``validate_case`` adds checks across one case's documents: the union of values per fact is
exactly the intended set, and the dates relate as the scenario says.

Every function returns a list of human-readable problems; empty means valid. The messages go
back to the writer on a retry, so they say what to fix.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from pa_agent.casegen.documents import (
    AHI_CONTEXT,
    HOURLY,
    PLACEHOLDER,
    PO2,
    SATURATION,
    DocumentSpec,
    Term,
)
from pa_agent.casegen.spec import CPAP, CaseSpec
from pa_agent.casegen.timeline import Timeline

ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
SLASH_DATE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
MONTH_DATE = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|"
    r"December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,4}\b"
)
RELATIVE_DATE = re.compile(
    r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:days?|weeks?|months?)\s+"
    r"(?:ago|prior|earlier|before|later|after)\b|\b(?:yesterday|last week|last month|next week|"
    r"next month)\b",
    re.IGNORECASE,
)
BLOOD_PRESSURE = re.compile(r"\b\d{2,3}\s*/\s*\d{2,3}\b")

_PUNCTUATION = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        " ": " ",
    }
)


def normalize(text: str) -> str:
    """Lower case, straight quotes, ASCII hyphens, single spaces."""
    return re.sub(r"\s+", " ", text.translate(_PUNCTUATION)).strip().lower()


def term_found(term: Term, text: str) -> bool:
    if term.whole_word:
        return re.search(rf"\b{re.escape(term.text)}\b", text, re.IGNORECASE) is not None
    return normalize(term.text) in normalize(text)


def guard_values(pattern: str, text: str) -> list[float]:
    return [float(match) for match in re.findall(pattern, text, re.IGNORECASE)]


def validate_document(spec: DocumentSpec, text: str) -> list[str]:
    """Problems with one document's full text (header plus body)."""
    problems: list[str] = []
    flat = normalize(text)
    for required in spec.required:
        if normalize(required) not in flat:
            problems.append(f'missing the exact phrase "{required}"')

    outside_verbatim = text
    if spec.verbatim is not None:
        if spec.verbatim not in text:
            problems.append(f'missing the fixed sentence "{spec.verbatim}"')
        outside_verbatim = text.replace(spec.verbatim, " ")
    if PLACEHOLDER in text or "[[" in text or "]]" in text:
        problems.append("a [[...]] placeholder is left in the text")

    for term in spec.forbidden:
        if term_found(term, outside_verbatim):
            problems.append(f'uses the forbidden term "{term.text}" (do not mention it at all)')

    for guard in spec.guards:
        found = sorted(set(guard_values(guard.pattern, text)))
        extra = [value for value in found if value not in guard.allowed]
        if extra:
            allowed = ", ".join(_show(v) for v in guard.allowed) or "none"
            shown = ", ".join(_show(v) for v in extra)
            problems.append(f"{guard.name} value(s) {shown} not allowed (allowed: {allowed})")

    allowed_dates = {day.isoformat() for day in spec.allowed_dates}
    for day in sorted(set(ISO_DATE.findall(text)) - allowed_dates):
        problems.append(f"date {day} is not allowed (allowed: {', '.join(sorted(allowed_dates))})")
    if SLASH_DATE.search(text) or MONTH_DATE.search(text):
        problems.append("write dates only as YYYY-MM-DD")
    if RELATIVE_DATE.search(text):
        problems.append("relative dates ('3 weeks ago', 'last month') are not allowed")
    if BLOOD_PRESSURE.search(outside_verbatim):
        problems.append("contains a blood-pressure-like reading (no vital signs)")

    words = len(text.split())
    if words < spec.min_words * 0.6 or words > spec.max_words * 1.6:
        problems.append(f"length {words} words; aim for {spec.min_words}-{spec.max_words}")
    return problems


def _show(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def validate_case(
    case: CaseSpec,
    timeline: Timeline,
    specs: list[DocumentSpec],
    texts: Mapping[str, str],
) -> list[str]:
    """Problems across one case: missing documents, value sets and date relationships."""
    problems: list[str] = []
    for spec in specs:
        if spec.document_id not in texts:
            problems.append(f"{spec.document_id}: no text")
    corpus = "\n".join(texts[spec.document_id] for spec in specs if spec.document_id in texts)
    facts = case.facts

    if case.policy_id == CPAP:
        hourly = {*guard_values(HOURLY, corpus), *guard_values(AHI_CONTEXT, corpus)}
        intended = {
            float(v)
            for v in (
                facts.ahi,
                facts.second_test.ahi if facts.second_test else None,
                facts.spouse_ahi,
                facts.titration_residual_ahi,
            )
            if v is not None
        }
        if hourly != intended:
            problems.append(f"hourly values {sorted(hourly)} != intended {sorted(intended)}")
    else:
        po2 = set(guard_values(PO2, corpus))
        if po2 != ({float(facts.po2)} if facts.po2 is not None else set()):
            problems.append(f"PO2 values {sorted(po2)} != intended {facts.po2}")
        sat = set(guard_values(SATURATION, corpus))
        if sat != ({float(facts.sat)} if facts.sat is not None else set()):
            problems.append(f"saturation values {sorted(sat)} != intended {facts.sat}")

    problems.extend(_timeline_problems(case, timeline))
    for spec in specs:
        if spec.date > timeline.request:
            problems.append(f"{spec.document_id}: dated after the request")
    return [f"{case.case_id}: {problem}" for problem in problems]


def _timeline_problems(case: CaseSpec, timeline: Timeline) -> list[str]:
    problems: list[str] = []
    if any(event >= timeline.request for event in timeline.events()):
        problems.append("an event is on or after the request date")
    evaluation, test = timeline.clinical_eval, timeline.sleep_test
    spec = case.clinical_eval
    if spec is not None and evaluation is not None and test is not None:
        gap = (test - evaluation).days
        if spec.days_after_test is not None:
            if -gap != spec.days_after_test:
                problems.append(f"evaluation should be {spec.days_after_test} days after the test")
        else:
            low, high = spec.days_before_test or (7, 30)
            if not low <= gap <= high:
                problems.append(f"evaluation is {gap} days before the test, not {low}-{high}")
    if case.facts.setting == "inpatient":
        admission, discharge, oxygen_test = (
            timeline.admission,
            timeline.discharge,
            timeline.oxygen_test,
        )
        if admission is None or discharge is None or oxygen_test is None:
            return [*problems, "inpatient case without admission, discharge and test dates"]
        if not admission <= oxygen_test <= discharge:
            problems.append("inpatient test outside the admission")
        if (discharge - oxygen_test).days != case.facts.days_before_discharge:
            problems.append("test is not the intended number of days before discharge")
    return problems
