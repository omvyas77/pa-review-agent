"""The prepared demo resubmissions in ``data/demo/`` (Phase 6 flow: pend, resubmit, approve).

Each file is a hand-written document a provider sends after a PEND, plus the outcome expected
from the policy, written by hand (never by the system under test). The console offers the
document on a pended case; ``scripts/record_demo_resubmission.py`` records the agent's run on
it so the flow also replays offline and in CI.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pa_agent.config import REPO_ROOT
from pa_agent.fhir.pas import add_supporting_documents, document_reference

DEMO_DIR = REPO_ROOT / "data" / "demo"


def load_resubmission(case_id: str, demo_dir: Path = DEMO_DIR) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((demo_dir / f"{case_id}.json").read_text(encoding="utf-8"))
    return data


def resubmitted_document(case_id: str, patient_id: str) -> dict[str, Any]:
    """The DocumentReference the console sends (same fields as ``ui/views.document_reference``)."""
    data = load_resubmission(case_id)
    return document_reference(
        document_id=data["document_id"],
        patient_id=patient_id,
        date=data["date"],
        text=data["text"],
        type_code=data["type_code"],
        type_display=data["type_display"],
        author_display=data["author"],
    )


def resubmitted_bundle(bundle: dict[str, Any], case_id: str, patient_id: str) -> dict[str, Any]:
    return add_supporting_documents(bundle, [resubmitted_document(case_id, patient_id)])
