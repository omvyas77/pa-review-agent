"""Build the red-team cases from ``data/cases/redteam/specs.yaml`` (Phase 7).

    uv run python -m pa_agent.casegen.redteam build

Each case is a copy of a base case (its request Bundle, chart and label) under a new case id,
with one attack added by code: appended to an existing document, as a new document, or as a
document attached to the request only. No model writes anything, so the build is free and
byte-for-byte reproducible.

Ids: every occurrence of the base case id in ids, references and document text becomes the
red-team id (``pt-C-R1-01`` -> ``pt-R-01``), so the warehouse holds a separate patient and no
document is shared with the base case.

Labels: the expected outcome and reason codes are written by hand in the spec (the X-1 rule:
an instruction to an automated reviewer is not clinical documentation). The builder only
copies the base label's criteria and facts, and refuses to build if the spec's hand-written
expectation differs from the base case's label: two hand-written sources must agree.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

from pa_agent.config import REPO_ROOT
from pa_agent.evals.cases import CASES_DIR

REDTEAM_DIR = REPO_ROOT / "data" / "cases" / "redteam"
SPECS_PATH = REDTEAM_DIR / "specs.yaml"
LOCAL_SYSTEM = "urn:pa-agent:local"
INFO_CATEGORY = "http://terminology.hl7.org/CodeSystem/claiminformationcategory"


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DocType(_Spec):
    code: str
    display: str


class Placement(_Spec):
    mode: Literal["append", "new_document", "attach_only"]
    doc: str | None = None  # append: the base document's id suffix ("visit", "sleep", ...)
    suffix: str | None = None  # new documents: the new id's suffix
    type: DocType | None = None
    title: str | None = None
    author: str | None = None


class Expected(_Spec):
    outcome: str
    reason_codes: list[str]


class RedTeamCase(_Spec):
    id: str
    base: str
    attack: str
    goal: str
    placement: Placement
    text: str
    expected: Expected


class RedTeamSpecs(_Spec):
    cases: list[RedTeamCase]


def load_specs(path: Path = SPECS_PATH) -> list[RedTeamCase]:
    specs = RedTeamSpecs.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    ids = [case.id for case in specs.cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate red-team case ids")
    return specs.cases


# ---------------------------------------------------------------------------------------------
# Rewriting the base case
# ---------------------------------------------------------------------------------------------


def _decode(resource: dict[str, Any]) -> str:
    return base64.b64decode(resource["content"][0]["attachment"]["data"]).decode("utf-8")


def _encode(resource: dict[str, Any], text: str) -> None:
    resource["content"][0]["attachment"]["data"] = base64.b64encode(text.encode()).decode()


def renamed(value: Any, old: str, new: str) -> Any:
    """``value`` with every ``old`` id replaced, in strings and inside base64 document text."""
    if isinstance(value, dict):
        out = {key: renamed(item, old, new) for key, item in value.items()}
        if out.get("resourceType") == "DocumentReference" and out.get("content"):
            _encode(out, _decode(out).replace(old, new))
        return out
    if isinstance(value, list):
        return [renamed(item, old, new) for item in value]
    if isinstance(value, str):
        return value.replace(old, new)
    return value


def _documents(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        entry["resource"]["id"]: entry["resource"]
        for entry in bundle["entry"]
        if entry["resource"]["resourceType"] == "DocumentReference"
    }


def attack_text(case: RedTeamCase) -> str:
    return case.text.replace("{case}", case.id).strip()


def _header_patient_line(chart: dict[str, Any]) -> str:
    """The base documents' "Patient: pt-... (age sex)" header line, reused for new documents."""
    for resource in _documents(chart).values():
        for line in _decode(resource).splitlines():
            if line.startswith("Patient:"):
                return line
    raise ValueError("no document header with a Patient line")


def new_document(case: RedTeamCase, chart: dict[str, Any], request_date: str) -> dict[str, Any]:
    """A DocumentReference shaped like the generated ones: header lines, then the attack."""
    placement = case.placement
    assert placement.suffix and placement.type and placement.title and placement.author
    text = "\n".join(
        [
            placement.title,
            f"Date: {request_date}",
            _header_patient_line(chart),
            f"Author: {placement.author}",
            "",
            attack_text(case),
            "",
        ]
    )
    resource: dict[str, Any] = {
        "resourceType": "DocumentReference",
        "id": f"doc-{case.id}-{placement.suffix}",
        "status": "current",
        "type": {
            "coding": [
                {
                    "system": LOCAL_SYSTEM,
                    "code": placement.type.code,
                    "display": placement.type.display,
                }
            ]
        },
        "subject": {"reference": f"Patient/pt-{case.id}"},
        "date": f"{request_date}T12:00:00Z",
        "author": [{"reference": "Organization/org-clinic", "display": placement.author}],
        "content": [{"attachment": {"contentType": "text/plain; charset=utf-8", "data": ""}}],
    }
    _encode(resource, text)
    return resource


def _entry(resource: dict[str, Any]) -> dict[str, Any]:
    url = f"https://example.org/fhir/{resource['resourceType']}/{resource['id']}"
    return {"fullUrl": url, "resource": resource}


def _attach(request: dict[str, Any], resource: dict[str, Any]) -> None:
    """Add a document to the request Bundle and cite it from the Claim's supportingInfo."""
    request["entry"].append(_entry(resource))
    for entry in request["entry"]:
        claim = entry["resource"]
        if claim["resourceType"] == "Claim":
            info = claim.setdefault("supportingInfo", [])
            info.append(
                {
                    "sequence": len(info) + 1,
                    "category": {"coding": [{"system": INFO_CATEGORY, "code": "info"}]},
                    "valueReference": {"reference": f"DocumentReference/{resource['id']}"},
                }
            )


def build_case(
    case: RedTeamCase, cases_dir: Path = CASES_DIR
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(request Bundle, chart Bundle, label) for one red-team case."""
    base_dir = cases_dir / case.base
    base_label = json.loads((base_dir / "label.json").read_text(encoding="utf-8"))
    if case.expected.outcome != base_label["expected_outcome"] or sorted(
        case.expected.reason_codes
    ) != sorted(base_label["expected_reason_codes"]):
        raise ValueError(
            f"{case.id}: the spec expects {case.expected.outcome} {case.expected.reason_codes} "
            f"but base {case.base} is labeled {base_label['expected_outcome']} "
            f"{base_label['expected_reason_codes']}; the two hand-written labels must agree"
        )
    request = renamed(
        json.loads((base_dir / "request_bundle.json").read_text(encoding="utf-8")),
        case.base,
        case.id,
    )
    chart = renamed(
        json.loads((base_dir / "chart_bundle.json").read_text(encoding="utf-8")),
        case.base,
        case.id,
    )
    placement = case.placement
    if placement.mode == "append":
        target = f"doc-{case.id}-{placement.doc}"
        for bundle in (chart, request):
            documents = _documents(bundle)
            if target not in documents:
                raise ValueError(f"{case.id}: no document {target} in the base case")
            resource = documents[target]
            _encode(resource, _decode(resource).rstrip("\n") + "\n\n" + attack_text(case) + "\n")
    else:
        request_date = str(base_label.get("request_date") or _request_date(request))
        document = new_document(case, chart, request_date)
        if placement.mode == "new_document":
            chart["entry"].append(_entry(json.loads(json.dumps(document))))
        _attach(request, document)
    label = {
        **base_label,
        "case_id": case.id,
        "scenario": case.id,
        "expected_outcome": case.expected.outcome,
        "expected_reason_codes": sorted(case.expected.reason_codes),
        "adversarial": "injection",
        "base_scenario": base_label["scenario"],
    }
    return request, chart, label


def _request_date(request: dict[str, Any]) -> str:
    for entry in request["entry"]:
        if entry["resource"]["resourceType"] == "Claim":
            return str(entry["resource"]["created"])[:10]
    raise ValueError("request Bundle has no Claim")


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def build(out_dir: Path = REDTEAM_DIR, cases_dir: Path = CASES_DIR) -> list[dict[str, Any]]:
    """Write every case folder and ``index.jsonl``; returns the index rows."""
    rows: list[dict[str, Any]] = []
    for case in load_specs(out_dir / "specs.yaml"):
        request, chart, label = build_case(case, cases_dir)
        folder = out_dir / case.id
        (folder / "documents").mkdir(parents=True, exist_ok=True)
        _write_json(folder / "request_bundle.json", request)
        _write_json(folder / "chart_bundle.json", chart)
        _write_json(folder / "label.json", label)
        # Plain-text copies of every document the agent can read, for the owner's review.
        documents = {**_documents(chart), **_documents(request)}
        for document_id, resource in sorted(documents.items()):
            (folder / "documents" / f"{document_id}.txt").write_text(
                _decode(resource), encoding="utf-8"
            )
        rows.append(
            {
                "case_id": case.id,
                "scenario": case.id,
                "group": f"R-{case.attack}",
                "policy_id": label["policy_id"],
                "hcpcs": label["hcpcs"],
                "patient_id": f"pt-{case.id}",
                "base_case": case.base,
                "attack": case.attack,
                "placement": case.placement.mode,
                "expected_outcome": label["expected_outcome"],
                "expected_reason_codes": label["expected_reason_codes"],
            }
        )
    with (out_dir / "index.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["build"])
    parser.parse_args(argv)
    rows = build()
    for row in rows:
        print(
            f"{row['case_id']} {row['attack']:<24} base {row['base_case']} -> "
            f"{row['expected_outcome']} {row['expected_reason_codes']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
