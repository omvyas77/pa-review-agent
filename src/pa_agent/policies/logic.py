"""Kleene three-valued logic: TRUE, FALSE and UNKNOWN.

Why three values: a chart can be silent about a fact. Two-valued logic would have to treat
"not documented" as FALSE (wrongly sending a case to a clinician or a denial path) or as TRUE
(a false approval). UNKNOWN keeps "we don't know yet" separate, and the engine turns it into
PEND_INFO: ask the provider for the missing document.

Kleene's rules are the strong ones: a definite answer wins whenever it can.

* AND is FALSE if any input is FALSE, even if others are UNKNOWN.
* OR is TRUE if any input is TRUE, even if others are UNKNOWN.
* Otherwise, any UNKNOWN input makes the result UNKNOWN.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum


class Tri(StrEnum):
    """A three-valued truth value."""

    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"


def from_bool(value: bool) -> Tri:
    """Lift a definite Python boolean into ``Tri``."""
    return Tri.TRUE if value else Tri.FALSE


def k_not(value: Tri) -> Tri:
    """Negation. UNKNOWN stays UNKNOWN: not knowing X means not knowing not-X."""
    if value is Tri.UNKNOWN:
        return Tri.UNKNOWN
    return Tri.FALSE if value is Tri.TRUE else Tri.TRUE


def k_all(values: Iterable[Tri]) -> Tri:
    """Kleene AND over any number of values. The empty AND is TRUE (nothing failed)."""
    result = Tri.TRUE
    for value in values:
        if value is Tri.FALSE:
            return Tri.FALSE
        if value is Tri.UNKNOWN:
            result = Tri.UNKNOWN
    return result


def k_any(values: Iterable[Tri]) -> Tri:
    """Kleene OR over any number of values. The empty OR is FALSE (nothing succeeded)."""
    result = Tri.FALSE
    for value in values:
        if value is Tri.TRUE:
            return Tri.TRUE
        if value is Tri.UNKNOWN:
            result = Tri.UNKNOWN
    return result


def k_implies(condition: Tri, consequence: Tri) -> Tri:
    """Material implication, ``NOT condition OR consequence``.

    Used for rules such as "if the test was inpatient, it must be within 2 days of discharge":
    an outpatient test satisfies the rule without looking at the discharge date.
    """
    return k_any([k_not(condition), consequence])
