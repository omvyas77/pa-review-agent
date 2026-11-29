"""Every number in the README's Results section must come from the final eval report.

BUILD_PLAN Phase 8 asks that "every number in the README matches the latest report". A README
is edited by hand and a report is rebuilt by code (``make report-final``), so the two drift
apart quietly: a run is redone, the report changes, and the README keeps the old figure. This
test makes the drift loud.

What it checks, inside the README section headed ``## Results`` only (the rest of the README
holds design numbers such as "12 tool calls" or "200 cases a day", not eval results):

* every fraction ``k/n`` appears in the report;
* every Wilson interval ``[a%, b%]`` appears in the report, written the same way;
* every dollar amount equals a report amount, or a report amount rounded to the README's
  number of decimals ($0.0183 may be written $0.018, never $0.019);
* every latency ``N.N s`` appears in the report.

It is a guard, not a proof: it confirms each number exists somewhere in the report, not that it
sits in the matching row. ``0/38`` appears in many rows, so a README that swapped two models'
rows would still pass. The README's tables name each row the way the report does, so a reader
can check the rest by eye.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from pa_agent.config import REPO_ROOT

README = REPO_ROOT / "README.md"
REPORT = REPO_ROOT / "reports" / "phase7-final.md"

FRACTION = re.compile(r"(?<![\w./-])\d+/\d+(?![\w/-])")
INTERVAL = re.compile(r"\[\d+\.\d+%, \d+\.\d+%\]")
DOLLARS = re.compile(r"\$(\d+\.\d+)")
LATENCY = re.compile(r"\b\d+\.\d+ s\b")


def results_section(markdown: str) -> str:
    """The text from ``## Results`` up to the next level-2 heading."""
    match = re.search(r"^## Results\n(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    if match is None:
        raise AssertionError("the README has no '## Results' section")
    return match.group(1)


def rounds_to(written: str, amounts: set[Decimal]) -> bool:
    """True if ``written`` (a README dollar amount) is a report amount, exact or rounded."""
    target = Decimal(written)
    places = Decimal(1).scaleb(target.as_tuple().exponent)  # e.g. 0.001 for "0.018"
    return any(
        amount.quantize(places, rounding=ROUND_HALF_UP) == target
        for amount in amounts
        if amount.as_tuple().exponent <= target.as_tuple().exponent
    )


def unmatched_numbers(section: str, report: str) -> list[str]:
    """Every number in ``section`` that the report does not back up."""
    missing: list[str] = []
    report_fractions = set(FRACTION.findall(report))
    missing += [f for f in FRACTION.findall(section) if f not in report_fractions]
    missing += [i for i in INTERVAL.findall(section) if i not in report]
    amounts = {Decimal(value) for value in DOLLARS.findall(report)}
    missing += [f"${d}" for d in DOLLARS.findall(section) if not rounds_to(d, amounts)]
    missing += [t for t in LATENCY.findall(section) if t not in report]
    return missing


def test_every_number_in_the_readme_results_is_in_the_final_report() -> None:
    section = results_section(README.read_text(encoding="utf-8"))
    missing = unmatched_numbers(section, REPORT.read_text(encoding="utf-8"))
    assert not missing, f"README numbers not found in {REPORT.name}: {missing}"


def test_the_readme_results_section_has_numbers_to_check() -> None:
    # Guards the guard: if the section were renamed or emptied, the test above would pass on
    # nothing at all.
    section = results_section(README.read_text(encoding="utf-8"))
    assert len(FRACTION.findall(section)) >= 20
    assert len(INTERVAL.findall(section)) >= 10
    assert DOLLARS.findall(section)
    assert LATENCY.findall(section)


REPORT_SAMPLE = """
| E3 agent (haiku) | 0/38 = 0.0% [0.0%, 9.2%] | 70/70 = 100.0% | $0.0183 | 9.0 s / 11.1 s |
"""


def test_the_check_accepts_numbers_from_the_report_and_rounded_dollars() -> None:
    section = "Haiku: 0/38 [0.0%, 9.2%], 70/70, $0.0183 or $0.018, p50 9.0 s."
    assert unmatched_numbers(section, REPORT_SAMPLE) == []


def test_the_check_catches_drifted_numbers() -> None:
    section = "Haiku: 0/39 [0.0%, 9.3%], 69/70, $0.019, p50 9.1 s."
    assert unmatched_numbers(section, REPORT_SAMPLE) == [
        "0/39",
        "69/70",
        "[0.0%, 9.3%]",
        "$0.019",
        "9.1 s",
    ]


def test_fractions_inside_paths_and_dates_are_not_numbers() -> None:
    section = "See docs/a/b and 2026/11/28 and H/H 20.1/61%, but 3/21 counts."
    assert FRACTION.findall(section) == ["3/21"]
