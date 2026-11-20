"""Full truth tables for Kleene three-valued logic."""

import pytest

from pa_agent.policies.logic import Tri, from_bool, k_all, k_any, k_implies, k_not

T, F, U = Tri.TRUE, Tri.FALSE, Tri.UNKNOWN

AND_TABLE = [
    (T, T, T), (T, U, U), (T, F, F),
    (U, T, U), (U, U, U), (U, F, F),
    (F, T, F), (F, U, F), (F, F, F),
]  # fmt: skip

OR_TABLE = [
    (T, T, T), (T, U, T), (T, F, T),
    (U, T, T), (U, U, U), (U, F, U),
    (F, T, T), (F, U, U), (F, F, F),
]  # fmt: skip

IMPLIES_TABLE = [
    (T, T, T), (T, U, U), (T, F, F),
    (U, T, T), (U, U, U), (U, F, U),
    (F, T, T), (F, U, T), (F, F, T),
]  # fmt: skip


@pytest.mark.parametrize(("value", "expected"), [(T, F), (F, T), (U, U)])
def test_not(value: Tri, expected: Tri) -> None:
    assert k_not(value) is expected


@pytest.mark.parametrize(("a", "b", "expected"), AND_TABLE)
def test_and(a: Tri, b: Tri, expected: Tri) -> None:
    assert k_all([a, b]) is expected


@pytest.mark.parametrize(("a", "b", "expected"), OR_TABLE)
def test_or(a: Tri, b: Tri, expected: Tri) -> None:
    assert k_any([a, b]) is expected


@pytest.mark.parametrize(("a", "b", "expected"), IMPLIES_TABLE)
def test_implies(a: Tri, b: Tri, expected: Tri) -> None:
    assert k_implies(a, b) is expected


def test_empty_and_is_true_and_empty_or_is_false() -> None:
    assert k_all([]) is T
    assert k_any([]) is F


def test_n_ary_definite_value_wins_over_unknown() -> None:
    assert k_all([U, U, F, U]) is F
    assert k_any([U, U, T, U]) is T
    assert k_all([T, U, T]) is U
    assert k_any([F, U, F]) is U


def test_from_bool() -> None:
    assert from_bool(True) is T
    assert from_bool(False) is F
