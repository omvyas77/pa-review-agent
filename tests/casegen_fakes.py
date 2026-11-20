"""Offline stand-ins for the case generator's two outside dependencies.

* ``FakePool`` replaces the DuckDB warehouse: 150 synthetic base patients across the age range,
  each with clean notes and two notes that must be filtered out as confounders.
* ``TemplateWriter`` replaces the LLM: it writes a dull but valid body from the spec (every
  exact phrase, the verbatim marker, neutral filler). If the specs were unsatisfiable (a
  required phrase containing a forbidden term), this writer would fail validation, which is
  exactly what the tests want to catch.
"""

from __future__ import annotations

from datetime import date

from pa_agent.casegen.documents import PLACEHOLDER, DocumentSpec
from pa_agent.casegen.notes import Draft
from pa_agent.casegen.overlay import NoiseNote, PoolPatient
from pa_agent.llm.bedrock import Usage

FILLER = "The findings were reviewed with the patient and questions were answered."


class FakePool:
    def __init__(self, size: int = 150) -> None:
        self._patients = [
            PoolPatient(
                patient_id=f"synthea-{index:03d}",
                birth_date=date(1940 + index % 52, 1 + index % 12, 1 + index % 28),
                sex="female" if index % 2 else "male",
                race="White" if index % 3 else "Black or African American",
                ethnicity="Not Hispanic or Latino",
                state="Massachusetts",
            )
            for index in range(size)
        ]

    def patients(self) -> list[PoolPatient]:
        return list(self._patients)

    def notes(self, patient_id: str) -> list[NoiseNote]:
        clean = [
            NoiseNote(
                source_document_id=f"{patient_id}-note-{index:02d}",
                date=f"{2010 + index // 12}-{1 + index % 12:02d}-15T10:00:00Z",
                type_code="34117-2",
                type_display="History and physical note",
                text=f"# Chief Complaint\nAnkle sprain, visit {index}.\n\n# Plan\nRest and ice.",
            )
            for index in range(50)
        ]
        confounders = [
            NoiseNote(
                source_document_id=f"{patient_id}-dirty-{index}",
                date="2015-06-01T10:00:00Z",
                type_code="34117-2",
                type_display="History and physical note",
                text=text,
            )
            for index, text in enumerate(
                ["History of essential hypertension.", "Oxygen saturation 94%."]
            )
        ]
        return clean + confounders


class TemplateWriter:
    """Writes a body that satisfies the spec without any model call."""

    model_id = "template-writer"
    prompt_version = "template-v1"

    def __init__(self) -> None:
        self.calls = 0

    def write(self, spec: DocumentSpec, feedback: list[str]) -> Draft:
        self.calls += 1
        lines = [f"Documented: {phrase}." for phrase in spec.required]
        if spec.verbatim is not None:
            lines.append(PLACEHOLDER)
        words = sum(len(line.split()) for line in lines) + 20  # header and marker
        while words < spec.min_words:
            lines.append(FILLER)
            words += len(FILLER.split())
        usage = Usage(
            step="casegen_note",
            model_id=self.model_id,
            tokens_in=100,
            tokens_out=50,
            cost_usd=0.0,
            latency_ms=1,
        )
        return Draft(body="\n".join(lines), usage=usage)
