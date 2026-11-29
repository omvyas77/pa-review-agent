"""Read-only DuckDB queries over the Parquet warehouse.

Every query is a fixed SQL string with named parameters (``$patient_id``). Values never get
formatted into SQL, so a patient id like ``x' OR '1'='1`` is just a string that matches no row.
Optional filters use the ``($code IS NULL OR code = $code)`` pattern for the same reason.

The agent's local tools (and later the Lambda tools) call these functions; they return typed
rows, never raw tuples.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, TypeVar

import duckdb
from pydantic import BaseModel, ConfigDict

from pa_agent.config import REPO_ROOT
from pa_agent.data.tables import (
    TABLES,
    ConditionRow,
    DocumentRow,
    EncounterRow,
    ObservationRow,
    PatientRow,
)

DEFAULT_WAREHOUSE_DIR = REPO_ROOT / "data" / "warehouse"

RowT = TypeVar("RowT", bound=BaseModel)


class DocumentSummary(BaseModel):
    """What ``list_documents`` returns: enough to choose a document, without its text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str
    type_display: str | None
    date: str | None
    author_role: str | None
    length: int


class Warehouse:
    """An in-memory DuckDB connection with one view per Parquet table.

    A DuckDB connection refuses a second call while one is running ("connection is busy"), so
    queries take a lock: one at a time per warehouse. Each takes milliseconds. On Lambda there
    is one thread anyway; under ``make api`` the agent's runner thread and the API's request
    threads share the warehouse (found on the first local run of the console, 2026-11-23).
    """

    def __init__(self, directory: Path | None = None) -> None:
        root = directory or DEFAULT_WAREHOUSE_DIR
        self._lock = threading.Lock()
        self._con = duckdb.connect(database=":memory:")
        for table in TABLES:
            path = root / f"{table}.parquet"
            if not path.exists():
                raise FileNotFoundError(f"{path} is missing; run `make data`")
            # The relational API registers the view without building a SQL string.
            self._con.read_parquet(str(path)).create_view(table)

    def close(self) -> None:
        self._con.close()

    def _rows(self, model: type[RowT], sql: str, params: dict[str, Any]) -> list[RowT]:
        with self._lock:
            cursor = self._con.execute(sql, params)
            columns = [column[0] for column in cursor.description or []]
            rows = cursor.fetchall()
        return [model.model_validate(dict(zip(columns, row, strict=True))) for row in rows]

    def get_patient(self, patient_id: str) -> PatientRow | None:
        rows = self._rows(
            PatientRow,
            "SELECT * FROM patients WHERE patient_id = $patient_id",
            {"patient_id": patient_id},
        )
        return rows[0] if rows else None

    def list_patients(self, source: str | None = None) -> list[PatientRow]:
        """Every patient, optionally only those from one source (``synthea`` or ``scenario``)."""
        return self._rows(
            PatientRow,
            """
            SELECT * FROM patients
            WHERE ($source IS NULL OR source = $source)
            ORDER BY patient_id
            """,
            {"source": source},
        )

    def get_documents(self, patient_id: str) -> list[DocumentRow]:
        """Every document of one patient, with text, in date order."""
        return self._rows(
            DocumentRow,
            "SELECT * FROM documents WHERE patient_id = $patient_id ORDER BY date, document_id",
            {"patient_id": patient_id},
        )

    def get_encounters(self, patient_id: str) -> list[EncounterRow]:
        return self._rows(
            EncounterRow,
            "SELECT * FROM encounters WHERE patient_id = $patient_id ORDER BY start, encounter_id",
            {"patient_id": patient_id},
        )

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionRow]:
        return self._rows(
            ConditionRow,
            """
            SELECT * FROM conditions
            WHERE patient_id = $patient_id
              AND (NOT $active_only OR clinical_status = 'active')
            ORDER BY onset, condition_id
            """,
            {"patient_id": patient_id, "active_only": active_only},
        )

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationRow]:
        """Observations for a patient, optionally filtered by code, category and start date.

        ``since`` compares ISO strings, which sort chronologically when they share a format.
        """
        return self._rows(
            ObservationRow,
            """
            SELECT * FROM observations
            WHERE patient_id = $patient_id
              AND ($code IS NULL OR code = $code)
              AND ($category IS NULL OR category = $category)
              AND ($since IS NULL OR effective >= $since)
            ORDER BY effective, observation_id
            """,
            {"patient_id": patient_id, "code": code, "category": category, "since": since},
        )

    def list_documents(self, patient_id: str) -> list[DocumentSummary]:
        return self._rows(
            DocumentSummary,
            """
            SELECT document_id, type_display, date, author_role, length(text) AS length
            FROM documents
            WHERE patient_id = $patient_id
            ORDER BY date, document_id
            """,
            {"patient_id": patient_id},
        )

    def get_document(self, document_id: str) -> DocumentRow | None:
        rows = self._rows(
            DocumentRow,
            "SELECT * FROM documents WHERE document_id = $document_id",
            {"document_id": document_id},
        )
        return rows[0] if rows else None
