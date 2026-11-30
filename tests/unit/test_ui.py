"""The review console: view helpers, the HTTP client against the real app, and the Streamlit
screens driven with ``AppTest`` against the in-memory API."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from pa_agent.api.app import create_app
from pa_agent.api.metrics import load_metrics
from pa_agent.config import REPO_ROOT
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import add_supporting_documents
from tests.unit.test_api import SECRET, make_services, scripted

UI_DIR = REPO_ROOT / "ui"
sys.path.insert(0, str(UI_DIR))

import api_client  # noqa: E402
import views  # noqa: E402

# --- view helpers -----------------------------------------------------------------------------


def test_highlight_escapes_markup_and_marks_quotes_across_line_breaks() -> None:
    text = "Impression: AHI 18\nevents/hour.\n<script>alert(1)</script>"
    html = views.highlight(text, ["AHI 18 events/hour.", "missing quote"])
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<mark>AHI 18\nevents/hour.</mark>" in html


def test_demo_cases_carry_their_hand_written_labels() -> None:
    cases = {c.case_id: c for c in views.demo_cases()}
    assert set(cases) == set(views.DEMO_CASES)
    assert cases["O-P1-01"].expected_outcome == "PEND_INFO"
    assert cases["X-1-01"].bundle["resourceType"] == "Bundle"


def test_the_consoles_document_reference_is_accepted_by_the_api() -> None:
    case = next(c for c in views.demo_cases() if c.case_id == "O-P1-01")
    document = views.document_reference(
        document_id="doc-x",
        patient_id="pt-O-P1-01",
        date="2026-09-02",
        text="PaO2 55 mm Hg",
        type_code="11502-2",
        type_display="Laboratory report",
        author="Hospital lab",
    )
    updated = add_supporting_documents(case.bundle, [document])
    assert updated["entry"][-1]["resource"]["id"] == "doc-x"


def test_tables_for_the_case_screen() -> None:
    case: dict[str, Any] = {
        "criteria": {"CPAP-1": "TRUE", "CPAP-2": "UNKNOWN"},
        "policy": {"criteria": [{"id": "CPAP-1", "text": "Evaluation", "source_quote": "q"}]},
        "fact_sheet": {
            "facts": {
                "ahi": {
                    "status": "found",
                    "value": 18,
                    "evidence": [{"document_id": "d1", "quote": "AHI 18"}],
                },
                "type": {"status": "conflict", "candidates": [{"value": "PSG", "evidence": []}]},
            }
        },
        "verification": {"ahi": {"verified": True}},
        "audit": [
            {
                "ts": "2026-11-23T10:00:00.123456+00:00",
                "actor": "clinician:dr-lee",
                "event_type": "CLINICIAN_DECISION",
                "details": {"decision": "DENY", "reason": "AHI 6, no symptoms"},
                "payload_sha256": "ab" * 32,
            }
        ],
    }
    assert views.criteria_rows(case)[0] == {
        "criterion": "CPAP-1",
        "result": "met",
        "requirement": "Evaluation",
        "NCD text": "q",
    }
    assert views.criteria_rows(case)[1]["result"] == "unknown"
    facts = views.fact_rows(case)
    assert facts[0]["verified"] == "yes" and facts[1]["value"] == '["PSG"]'
    assert views.quotes_by_document(case["fact_sheet"]) == {"d1": ["AHI 18"]}
    assert views.audit_rows(case)[0]["details"] == "DENY: AHI 6, no symptoms"
    assert views.rate({"k": 0, "n": 38, "lo": 0.0, "hi": 0.092}) == "0/38 (95% CI 0.0%-9.2%)"
    line = views.case_facts({"policy_id": "NCD-240.4", "hcpcs": "E0601", "cost_usd": 0.0187})
    assert line.startswith("NCD-240.4 · HCPCS E0601") and "$0.0187" in line


def test_every_case_status_has_a_header_color_and_label() -> None:
    queue_statuses = {"ROUTED", "PENDED", "ERROR", "APPROVED", "CLINICIAN_APPROVED"}
    statuses = queue_statuses | {"CLINICIAN_DENIED", "RECEIVED", "RUNNING"}
    assert set(views.STATUS_STYLE) == statuses
    assert statuses <= set(views.VALUE_COLORS)
    # Red is kept for a denial or a failure; an agent outcome is never shown as a denial.
    assert {s for s, (color, _) in views.STATUS_STYLE.items() if color == "red"} == {
        "CLINICIAN_DENIED",
        "ERROR",
    }
    assert views.status_line("PENDED", ["OX400"]) == (
        ":orange-badge[Waiting for the provider's documents] &nbsp; :gray[Reason codes] "
        ":gray-badge[OX400]"
    )
    assert views.status_line("APPROVED", []) == ":green-badge[Approved by the agent]"


# --- the HTTP client --------------------------------------------------------------------------


@pytest.fixture
def app_client(case_warehouse: Warehouse) -> TestClient:
    services = make_services(
        case_warehouse,
        scripted(("ROUTE_TO_CLINICIAN", "ROUTED", ["CP101"]), ("APPROVE", "APPROVED", [])),
    )
    return TestClient(create_app(replace(services, metrics=load_metrics)))


def test_the_client_drives_the_api_and_surfaces_operation_outcomes(app_client: TestClient) -> None:
    api = api_client.Api("http://unused", SECRET, client=app_client)
    case = next(c for c in views.demo_cases() if c.case_id == "C-R1-01")
    case_id = api.submit(case.bundle)
    assert api.case(case_id)["status"] == "ROUTED"
    assert [row["case_id"] for row in api.cases(["ROUTED"])] == [case_id]
    with pytest.raises(api_client.ApiError) as error:
        api.review(case_id, "DENY", "", "dr-lee")
    assert error.value.status == 400 and "a reason is required for DENY" in error.value.issues
    denied = api.review(case_id, "DENY", "AHI 6 and no symptoms", "dr-lee")
    assert denied["status"] == "CLINICIAN_DENIED"
    assert api.claim_response(case_id)["disposition"] == "Denied: AHI 6 and no symptoms"
    with pytest.raises(api_client.ApiError) as wrong:
        api_client.Api("http://unused", "wrong", client=app_client).metrics()
    assert wrong.value.status == 401


# --- the screens (Streamlit AppTest) ----------------------------------------------------------


@pytest.fixture
def console(app_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[AppTest]:
    """The console script, with every HTTP call answered by the in-memory API."""
    monkeypatch.setattr(api_client.httpx, "Client", lambda **_: app_client)
    monkeypatch.chdir(UI_DIR)
    yield AppTest.from_file(str(UI_DIR / "app.py"), default_timeout=30)


def test_the_password_gate(console: AppTest) -> None:
    console.run()
    assert console.title[0].value == "Prior-authorization review console"
    console.text_input[0].input("wrong")
    console.button[0].click()  # a form commits its inputs only on submit
    console.run()
    assert console.error[0].value == "Wrong password."
    assert "secret" not in console.session_state


def test_signed_in_the_console_submits_a_demo_case(console: AppTest) -> None:
    console.session_state["secret"] = SECRET
    console.run()
    assert not console.exception
    assert console.title[0].value == "Submit a request"
    assert "Hand-written label" in console.caption[0].value


@pytest.mark.parametrize("page", ["queue", "metrics", "policy"])
def test_every_screen_renders_without_errors(console: AppTest, page: str) -> None:
    console.session_state["secret"] = SECRET
    console.run()
    console.switch_page(f"screens/{page}.py").run()
    assert not console.exception and not console.error


def test_the_case_screen_shows_a_routed_case_and_records_a_denial(
    console: AppTest, app_client: TestClient
) -> None:
    api = api_client.Api("http://unused", SECRET, client=app_client)
    case_id = api.submit(next(c for c in views.demo_cases() if c.case_id == "C-R1-01").bundle)
    console.session_state["secret"] = SECRET
    console.session_state["case_id"] = case_id
    console.session_state["reviewer_id"] = "dr-lee"
    console.run()
    console.switch_page("screens/case.py").run()
    assert not console.exception
    assert console.subheader[0].value.startswith("ROUTED")
    console.radio[0].set_value("DENY")
    console.text_area[0].input("AHI 6 without symptoms does not meet NCD 240.4")
    console.button(key="FormSubmitter:review-Record decision").click()
    console.run()
    assert api.case(case_id)["status"] == "CLINICIAN_DENIED"
