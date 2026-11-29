"""Flatten FHIR bundles into one Parquet file per warehouse table.

Determinism matters here: two runs from the same Synthea seed must give byte-identical Parquet
files, so eval results can be traced to an exact dataset. That needs three things:

* bundles are read in sorted file-name order;
* rows are sorted by primary key before writing;
* the Parquet writer gets fixed settings (compression, no pandas metadata).

Usage:
    uv run python -m pa_agent.data.flatten data/raw/synthea/fhir data/warehouse \
        [--cases data/cases/generated]

``--cases`` adds the test-case charts (``<case>/chart_bundle.json``), tagged
``source = 'scenario'``, so the agent's tools can see the case patients.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from collections.abc import Iterable
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from pa_agent.config import REPO_ROOT
from pa_agent.data.tables import TABLES, Source, arrow_schema
from pa_agent.fhir.parse import ParsedBundle, parse_bundle

log = logging.getLogger(__name__)


def patient_bundle_paths(directory: Path) -> list[Path]:
    """Patient bundles in sorted order. Hospital and practitioner exports are skipped."""
    return sorted(
        path
        for path in directory.glob("*.json")
        if not path.name.startswith(("hospitalInformation", "practitionerInformation"))
    )


def case_chart_paths(directory: Path) -> list[Path]:
    """Test-case chart bundles in sorted (case id) order."""
    return sorted(directory.glob("*/chart_bundle.json"))


def to_arrow(parsed: ParsedBundle) -> dict[str, pa.Table]:
    """One small Arrow table per warehouse table for a single bundle."""
    tables = {}
    for name, (model, _) in TABLES.items():
        rows = [row.model_dump(by_alias=True) for row in getattr(parsed, name)]
        tables[name] = pa.Table.from_pylist(rows, schema=arrow_schema(model))
    return tables


def flatten(
    bundle_paths: Iterable[Path],
    output_dir: Path,
    scenario_paths: Iterable[Path] = (),
) -> dict[str, int]:
    """Parse every bundle and write ``<table>.parquet`` files. Returns row counts per table."""
    pieces: dict[str, list[pa.Table]] = {name: [] for name in TABLES}
    sources: list[tuple[Path, Source]] = [(path, "synthea") for path in bundle_paths]
    sources += [(path, "scenario") for path in scenario_paths]
    for path, source in sources:
        bundle = json.loads(path.read_text(encoding="utf-8"))
        for name, table in to_arrow(parse_bundle(bundle, source)).items():
            if table.num_rows:
                pieces[name].append(table)

    output_dir.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, (model, key) in TABLES.items():
        schema = arrow_schema(model)
        table = pa.concat_tables(pieces[name]) if pieces[name] else schema.empty_table()
        table = table.sort_by([(key, "ascending")])
        pq.write_table(table, output_dir / f"{name}.parquet", compression="zstd")
        counts[name] = table.num_rows
    return counts


CASES_DIR = REPO_ROOT / "data" / "cases" / "generated"
HARD_CASES_DIR = REPO_ROOT / "data" / "cases" / "hard"
REDTEAM_CASES_DIR = REPO_ROOT / "data" / "cases" / "redteam"
# The case-only warehouse lives with other scratch output (gitignored).
DEFAULT_CASE_WAREHOUSE = REPO_ROOT / "results" / "tmp" / "case_warehouse"


def all_case_chart_paths() -> list[Path]:
    """Every test-case chart: the 70 cases, the hard set and the red-team set."""
    return [
        *case_chart_paths(CASES_DIR),
        *case_chart_paths(HARD_CASES_DIR),
        *case_chart_paths(REDTEAM_CASES_DIR),
    ]


def build_case_warehouse(directory: Path = DEFAULT_CASE_WAREHOUSE) -> Path:
    """A warehouse of the test-case charts only: the 70 cases, the hard and red-team sets.

    Case patients carry no Synthea history, so every tool output for them is identical to the
    full ``make data`` warehouse (see ``tests/conftest.py``). The evals, CI and the CLI use it
    when the full warehouse has not been built.
    """
    flatten([], directory, all_case_chart_paths())
    return directory


def checksums(directory: Path) -> dict[str, str]:
    """SHA-256 of each Parquet file, for the reproducibility check."""
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("*.parquet"))
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument(
        "--cases", type=Path, action="append", default=[], help="a directory of test cases"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    paths = patient_bundle_paths(args.input_dir)
    if not paths:
        raise SystemExit(f"no FHIR bundles in {args.input_dir}; run scripts/synthea_generate.sh")
    cases = [path for folder in args.cases if folder.exists() for path in case_chart_paths(folder)]
    counts = flatten(paths, args.output_dir, cases)
    log.info("%-13s %8d charts", "cases", len(cases))
    for name, count in counts.items():
        log.info("%-13s %8d rows", name, count)
    for name, digest in checksums(args.output_dir).items():
        log.info("sha256 %s  %s", digest, name)


if __name__ == "__main__":
    main()
