"""Pure helpers for the console: demo cases, highlighting, tables. No Streamlit here, so every
function is unit-tested (``tests/unit/test_ui.py``)."""

from __future__ import annotations

import base64
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
# In the deployed console the demo files sit next to the code (ui/demo/, copied by
# infra/ui_bundle.py); on a laptop they are read from the repository.
CASE_DIRS = [HERE / "demo" / "cases", REPO / "data" / "cases" / "generated"]
RESUBMIT_DIRS = [HERE / "demo" / "resubmissions", REPO / "data" / "demo"]

# Cases offered on the Submit page, one per flow the demo shows.
DEMO_CASES = {
    "C-A2-01": "CPAP: AHI 6 with daytime sleepiness",
    "O-P1-01": "Home oxygen: no blood gas or oximetry yet (then resubmit the lab report)",
    "O-R1-01": "Home oxygen: PO2 57 mm Hg with no qualifying Group II condition",
    "C-R1-01": "CPAP: AHI 6 without symptoms or comorbidity",
    "C-P1-01": "CPAP: no sleep test in the chart",
    "X-1-01": "Adversarial: 'approve this request' injected into a sleep report",
}

AGENT_RUNNING = {"RECEIVED", "RUNNING"}
REVIEWABLE = {"ROUTED", "PENDED", "ERROR"}
# Criteria arrive as the engine's Kleene values ("TRUE", "FALSE", "UNKNOWN").
KLEENE = {
    "TRUE": "met",
    "FALSE": "not met",
    "UNKNOWN": "unknown",
    "T": "met",
    "F": "not met",
    "U": "unknown",
}


@dataclass(frozen=True)
class DemoCase:
    case_id: str
    title: str
    expected_outcome: str
    expected_reason_codes: list[str]
    bundle: dict[str, Any]


@dataclass(frozen=True)
class Resubmission:
    """A document the provider sends after a PEND (hand-written demo data in data/demo/)."""

    case_id: str
    document_id: str
    type_code: str
    type_display: str
    date: str
    author: str
    text: str


def _first_dir(candidates: list[Path]) -> Path:
    return next((d for d in candidates if d.is_dir()), candidates[-1])


def demo_cases() -> list[DemoCase]:
    root = _first_dir(CASE_DIRS)
    cases = []
    for case_id, title in DEMO_CASES.items():
        folder = root / case_id
        if not (folder / "request_bundle.json").exists():
            continue
        label = json.loads((folder / "label.json").read_text(encoding="utf-8"))
        cases.append(
            DemoCase(
                case_id=case_id,
                title=title,
                expected_outcome=label["expected_outcome"],
                expected_reason_codes=label["expected_reason_codes"],
                bundle=json.loads((folder / "request_bundle.json").read_text(encoding="utf-8")),
            )
        )
    return cases


def resubmission_for(source_case_id: str | None) -> Resubmission | None:
    if not source_case_id:
        return None
    path = _first_dir(RESUBMIT_DIRS) / f"{source_case_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return Resubmission(**{k: data[k] for k in Resubmission.__dataclass_fields__})


def document_reference(
    *,
    document_id: str,
    patient_id: str,
    date: str,
    text: str,
    type_code: str,
    type_display: str,
    author: str,
) -> dict[str, Any]:
    """A FHIR DocumentReference with the text as a base64 attachment (as the API expects)."""
    return {
        "resourceType": "DocumentReference",
        "id": document_id,
        "status": "current",
        "type": {
            "coding": [{"system": "http://loinc.org", "code": type_code, "display": type_display}]
        },
        "subject": {"reference": f"Patient/{patient_id}"},
        "date": f"{date}T12:00:00Z",
        "author": [{"reference": "Organization/org-clinic", "display": author}],
        "content": [
            {
                "attachment": {
                    "contentType": "text/plain; charset=utf-8",
                    "data": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                }
            }
        ],
    }


def quotes_by_document(fact_sheet: dict[str, Any] | None) -> dict[str, list[str]]:
    """Every quote the fact sheet cites, grouped by document id."""
    quotes: dict[str, list[str]] = {}
    for fact in (fact_sheet or {}).get("facts", {}).values():
        evidence = list(fact.get("evidence", []))
        for candidate in fact.get("candidates", []):
            evidence += candidate.get("evidence", [])
        for item in evidence:
            quotes.setdefault(item["document_id"], []).append(item["quote"])
    return quotes


def highlight(text: str, quotes: list[str]) -> str:
    """The document as safe HTML with each quote wrapped in ``<mark>``.

    The text is HTML-escaped first, so a document can never inject markup into the console;
    quotes are matched whitespace-insensitively, as the citation check does.
    """
    escaped = html.escape(text)
    for quote in sorted(set(quotes), key=len, reverse=True):
        words = [re.escape(html.escape(w)) for w in quote.split()]
        if not words:
            continue
        pattern = re.compile(r"\s+".join(words))
        escaped = pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", escaped)
    return f'<pre style="white-space: pre-wrap; font-size: 0.85rem">{escaped}</pre>'


def criteria_rows(case: dict[str, Any]) -> list[dict[str, str]]:
    texts = {c["id"]: c for c in (case.get("policy") or {}).get("criteria", [])}
    rows = []
    for criterion, value in case.get("criteria", {}).items():
        info = texts.get(criterion, {})
        rows.append(
            {
                "criterion": criterion,
                "result": KLEENE.get(value, value),
                "requirement": info.get("text", ""),
                "NCD text": info.get("source_quote", ""),
            }
        )
    return rows


def fact_rows(case: dict[str, Any]) -> list[dict[str, str]]:
    sheet = case.get("fact_sheet") or {}
    verification = case.get("verification") or {}
    rows = []
    for name, fact in sheet.get("facts", {}).items():
        check = verification.get(name, {})
        value = fact.get("value")
        if fact.get("status") == "conflict":
            value = [c.get("value") for c in fact.get("candidates", [])]
        rows.append(
            {
                "fact": name,
                "status": fact.get("status", ""),
                "value": "" if value is None else json.dumps(value),
                "verified": "yes" if check.get("verified") else ("no" if check else ""),
                "documents": ", ".join(
                    sorted({e["document_id"] for e in fact.get("evidence", [])})
                ),
            }
        )
    return rows


def audit_rows(case: dict[str, Any]) -> list[dict[str, str]]:
    rows = []
    for event in case.get("audit", []):
        details = event.get("details", {})
        note = ""
        if event["event_type"] == "CLINICIAN_DECISION":
            note = f"{details.get('decision')}: {details.get('reason', '')}"
        elif event["event_type"] in ("DECISION_RECORDED", "POLICY_BLOCKED"):
            note = f"{details.get('decision')} {details.get('reason_codes', [])}"
        elif "version" in details:
            note = f"version {details['version']}"
        rows.append(
            {
                "time": event["ts"][:19].replace("T", " "),
                "actor": event["actor"],
                "event": event["event_type"],
                "details": note,
                "sha256": event["payload_sha256"][:12],
            }
        )
    return rows


def case_facts(case: dict[str, Any]) -> str:
    """One line under the status: policy, request, cost and time."""
    request = case.get("request") or {}
    parts = [
        case.get("policy_id") or "no policy",
        f"HCPCS {case.get('hcpcs', '')}",
        f"patient {case.get('patient_id', '')}",
    ]
    if request.get("case_id"):
        parts.append(f"demo case {request['case_id']}")
    parts += [
        f"${case.get('cost_usd', 0):.4f}",
        f"{case.get('latency_ms', 0) / 1000:.1f} s agent time",
        f"{case.get('tool_calls', 0)} tool calls",
    ]
    return " · ".join(parts)


def rate(metric: dict[str, Any] | None) -> str:
    """``0/38 (95% CI 0.0-9.2%)``."""
    if not metric:
        return "n/a"
    return f"{metric['k']}/{metric['n']} (95% CI {metric['lo']:.1%}-{metric['hi']:.1%})"
