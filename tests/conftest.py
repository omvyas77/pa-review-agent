"""Shared fixtures.

``case_warehouse`` builds a DuckDB warehouse from the 70 committed case charts only, no Synthea
population. Case patients copy only demographics from Synthea (no clinical history), so every
tool output for a case patient is identical to the full ``make data`` warehouse. That is what
lets the replay tests run in CI without Java or the 1 GB Synthea export.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from pa_agent.config import REPO_ROOT
from pa_agent.data.flatten import case_chart_paths, flatten
from pa_agent.data.warehouse import Warehouse

CASES_DIR = REPO_ROOT / "data" / "cases" / "generated"
HARD_CASES_DIR = REPO_ROOT / "data" / "cases" / "hard"


@pytest.fixture(scope="session")
def case_warehouse_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("case_warehouse")
    flatten([], directory, case_chart_paths(CASES_DIR) + case_chart_paths(HARD_CASES_DIR))
    return directory


@pytest.fixture(scope="session")
def case_warehouse(case_warehouse_dir: Path) -> Iterator[Warehouse]:
    warehouse = Warehouse(case_warehouse_dir)
    yield warehouse
    warehouse.close()
