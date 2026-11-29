"""The API (SPEC section 7): auth, submit and poll, the review queue, clinician actions,
resubmission, caps, policy Q&A and metrics. Offline: in-memory services, a scripted agent, and
for the end-to-end flows the real agent on recorded replays."""

from __future__ import annotations

import itertools
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from pa_agent.api.app import ApiServices, create_app
from pa_agent.api.auth import StaticSecret
from pa_agent.api.local import LocalAgent
from pa_agent.cases import CaseRepository, MemoryCaseRepository
from pa_agent.config import Settings
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import CaseStatus, document_reference
from pa_agent.limits import MemoryDailyCounter
from pa_agent.policy_qa import PolicyAnswer
from pa_agent.runtime.contract import InvocationRequest, InvocationResult, failure_result
from pa_agent.runtime.runner import AgentInvoker, run_case
from pa_agent.tools.local import LocalToolBackend
from tests.conftest import CASES_DIR

SECRET = "s3cret-value"
HEADERS = {"X-PA-Secret": SECRET}
CLINICIAN = {**HEADERS, "X-Reviewer-Id": "dr-lee"}


def bundle(case: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((CASES_DIR / case / "request_bundle.json").read_text())
    return data


class SyncDispatcher:
    """Runs the case at once (no thread), so a test sees the result right after the call."""

    def __init__(self, repo: CaseRepository, invoke: AgentInvoker | None) -> None:
        self.repo = repo
        self.invoke = invoke
        self.dispatched: list[tuple[str, int]] = []
        self.fail = False

    def dispatch(self, case_id: str, version: int) -> None:
        if self.fail:
            raise RuntimeError("Lambda invoke failed")
        self.dispatched.append((case_id, version))
        if self.invoke is not None:
            run_case(self.repo, self.invoke, case_id, version, sleep=lambda _: None)


def scripted(*outcomes: tuple[str, str, list[str]]) -> AgentInvoker:
    """An agent that returns the given (outcome, status, reason codes), one per run."""
    queue = list(outcomes)

    def invoke(request: InvocationRequest) -> InvocationResult:
        outcome, status, codes = queue.pop(0)
        base = failure_result(request.case_id, "model-x", RuntimeError("x"), 9000)
        return base.model_copy(
            update={"outcome": outcome, "status": status, "reason_codes": codes, "errors": []}
        )

    return invoke


def make_services(
    warehouse: Warehouse,
    invoke: AgentInvoker | None = None,
    case_cap: int = 200,
    question_cap: int = 200,
) -> ApiServices:
    repo = MemoryCaseRepository()
    ids = (f"case-{n}" for n in itertools.count(1))
    ticks = itertools.count()
    answer = PolicyAnswer(
        question="q",
        answer="An AHI of 15 or more qualifies [NCD-240.4#p02].",
        citations=[],
        passages=[],
        grounded=True,
        prompt_version="qa-v1",
        model_id="m",
        cost_usd=0.001,
    )
    return ApiServices(
        cases=repo,
        counter=MemoryDailyCounter(),
        dispatcher=SyncDispatcher(repo, invoke),
        ask_policy=lambda q: answer.model_copy(update={"question": q}),
        documents=LocalToolBackend(warehouse),
        secret=StaticSecret(SECRET),
        metrics=lambda: {"runs": [{"run_id": "r1"}]},
        clock=lambda: f"2026-11-23T10:{next(ticks) // 60:02d}:{next(ticks) % 60:02d}.000000+00:00",
        new_case_id=lambda: next(ids),
        daily_case_cap=case_cap,
        daily_question_cap=question_cap,
    )


@pytest.fixture
def services(case_warehouse: Warehouse) -> ApiServices:
    return make_services(case_warehouse, scripted(("APPROVE", "APPROVED", [])))


@pytest.fixture
def client(services: ApiServices) -> TestClient:
    return TestClient(create_app(services))


def submit(client: TestClient, case: str = "C-A2-01") -> str:
    response = client.post("/fhir/Claim/$submit", json=bundle(case), headers=HEADERS)
    assert response.status_code == 202, response.text
    claim_response = response.json()["entry"][0]["resource"]
    case_id: str = claim_response["identifier"][0]["value"]
    return case_id


def issues(response: Any) -> list[str]:
    body = response.json()
    assert body["resourceType"] == "OperationOutcome"
    return [issue["diagnostics"] for issue in body["issue"]]


# --- auth -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/fhir/Claim/$submit"),
        ("get", "/fhir/ClaimResponse/case-1"),
        ("get", "/cases"),
        ("get", "/cases/case-1"),
        ("post", "/cases/case-1/review"),
        ("post", "/cases/case-1/supporting-info"),
        ("get", "/policies/ask?q=what"),
        ("get", "/metrics/latest"),
        ("get", "/no-such-route"),
    ],
)
def test_every_route_needs_the_secret(client: TestClient, method: str, path: str) -> None:
    for headers in ({}, {"X-PA-Secret": "wrong"}):
        response = getattr(client, method)(path, headers=headers)
        assert response.status_code == 401
        assert issues(response) == ["missing or wrong X-PA-Secret header"]


def test_deployed_app_serves_no_openapi_pages(services: ApiServices) -> None:
    deployed = TestClient(create_app(services, docs=False))
    assert deployed.get("/docs").status_code == 401
    assert TestClient(create_app(services)).get("/openapi.json").status_code == 200


# --- submit and poll --------------------------------------------------------------------------


def test_submit_queues_the_case_and_starts_one_run(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, invoke=None)
    client = TestClient(create_app(services))
    response = client.post("/fhir/Claim/$submit", json=bundle("C-A2-01"), headers=HEADERS)
    assert response.status_code == 202
    assert response.headers["content-type"].startswith("application/fhir+json")
    claim_response = response.json()["entry"][0]["resource"]
    assert claim_response["outcome"] == "queued"
    assert claim_response["identifier"][0]["value"] == "case-1"
    case = services.cases.get("case-1")
    assert case is not None and case.status is CaseStatus.RECEIVED
    assert case.source_case_id == "C-A2-01" and case.hcpcs == "E0601"
    assert [e.event_type for e in services.cases.audit("case-1")] == ["SUBMITTED"]
    assert services.dispatcher.dispatched == [("case-1", 1)]  # type: ignore[attr-defined]


def test_polling_shows_the_agents_decision(client: TestClient) -> None:
    case_id = submit(client)
    response = client.get(f"/fhir/ClaimResponse/{case_id}", headers=HEADERS)
    assert response.status_code == 200
    assert (response.json()["outcome"], response.json()["disposition"]) == ("complete", "Approved")


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (b"{not json", "body is not JSON"),
        (b'{"resourceType": "Patient"}', "not a FHIR Bundle"),
    ],
)
def test_bad_bundles_get_an_operation_outcome(
    client: TestClient, body: bytes, problem: str
) -> None:
    response = client.post("/fhir/Claim/$submit", content=body, headers=HEADERS)
    assert response.status_code == 400 and problem in issues(response)


def test_every_validation_problem_is_listed(client: TestClient) -> None:
    broken = bundle("C-A2-01")
    claim = broken["entry"][0]["resource"]
    claim["item"] = []
    claim["diagnosis"] = []
    response = client.post("/fhir/Claim/$submit", json=broken, headers=HEADERS)
    assert response.status_code == 400
    assert {
        "Claim.item[0].productOrService needs a HCPCS code",
        "Claim.diagnosis needs at least one ICD-10-CM code",
    } <= set(issues(response))


def test_an_oversized_bundle_is_refused(client: TestClient) -> None:
    response = client.post("/fhir/Claim/$submit", content=b" " * 300_001, headers=HEADERS)
    assert response.status_code == 413


def test_the_daily_case_cap_returns_429_and_creates_nothing(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, invoke=None, case_cap=2)
    client = TestClient(create_app(services))
    codes = [
        client.post("/fhir/Claim/$submit", json=bundle("C-A2-01"), headers=HEADERS).status_code
        for _ in range(3)
    ]
    assert codes == [202, 202, 429]
    assert services.cases.get("case-3") is None


def test_a_failed_dispatch_sends_the_case_to_a_clinician(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, invoke=None)
    services.dispatcher.fail = True  # type: ignore[attr-defined]
    case_id = submit(TestClient(create_app(services)))
    case = services.cases.get(case_id)
    assert case is not None and case.status is CaseStatus.ERROR
    assert [e.event_type for e in services.cases.audit(case_id)] == ["SUBMITTED", "RUN_FAILED"]


# --- queue, case view, review -----------------------------------------------------------------


def test_queue_lists_routed_and_pended_cases(case_warehouse: Warehouse) -> None:
    services = make_services(
        case_warehouse,
        scripted(
            ("ROUTE_TO_CLINICIAN", "ROUTED", ["CP101"]),
            ("PEND_INFO", "PENDED", ["CP100"]),
            ("APPROVE", "APPROVED", []),
        ),
    )
    client = TestClient(create_app(services))
    routed, pended, _ = submit(client), submit(client), submit(client)
    rows = client.get("/cases", headers=HEADERS).json()
    assert [row["case_id"] for row in rows] == [pended, routed]
    assert rows[1]["reason_codes"] == ["CP101"]
    assert client.get("/cases?status=NOPE", headers=HEADERS).status_code == 400


def test_unknown_case_is_404(client: TestClient) -> None:
    response = client.get("/cases/ghost", headers=HEADERS)
    assert response.status_code == 404 and response.json()["issue"][0]["code"] == "not-found"


@pytest.fixture
def routed(case_warehouse: Warehouse) -> tuple[TestClient, ApiServices, str]:
    services = make_services(case_warehouse, scripted(("ROUTE_TO_CLINICIAN", "ROUTED", ["CP101"])))
    client = TestClient(create_app(services))
    return client, services, submit(client)


@pytest.mark.parametrize(
    ("headers", "body", "problem"),
    [
        (HEADERS, {"decision": "DENY", "reason": "x"}, "X-Reviewer-Id header is required"),
        ({**HEADERS, "X-Reviewer-Id": "!"}, {"decision": "DENY", "reason": "x"}, "X-Reviewer-Id"),
        (CLINICIAN, {"decision": "DENY"}, "a reason is required for DENY"),
        (CLINICIAN, {"decision": "REQUEST_INFO", "reason": " "}, "a reason is required"),
        (
            CLINICIAN,
            {"decision": "DENY", "reason": "x", "reviewer_id": "dr-who"},
            "must match X-Reviewer-Id",
        ),
    ],
)
def test_a_review_needs_a_reviewer_and_a_reason_to_deny(
    routed: tuple[TestClient, ApiServices, str],
    headers: dict[str, str],
    body: dict[str, str],
    problem: str,
) -> None:
    client, services, case_id = routed
    response = client.post(f"/cases/{case_id}/review", json=body, headers=headers)
    assert response.status_code == 400
    assert any(problem in issue for issue in issues(response))
    case = services.cases.get(case_id)
    assert case is not None and case.status is CaseStatus.ROUTED


def test_a_clinician_denies_with_a_reason_and_it_is_audited(
    routed: tuple[TestClient, ApiServices, str],
) -> None:
    client, services, case_id = routed
    body = {"decision": "DENY", "reason": "AHI 8 without symptoms does not meet NCD 240.4"}
    response = client.post(f"/cases/{case_id}/review", json=body, headers=CLINICIAN)
    assert response.status_code == 200
    view = response.json()
    assert view["status"] == "CLINICIAN_DENIED"
    assert view["review"]["reviewer_id"] == "dr-lee"
    assert view["audit"][-1]["event_type"] == "CLINICIAN_DECISION"
    assert view["audit"][-1]["actor"] == "clinician:dr-lee"
    poll = client.get(f"/fhir/ClaimResponse/{case_id}", headers=HEADERS).json()
    assert poll["outcome"] == "complete"
    assert poll["disposition"] == f"Denied: {body['reason']}"
    again = client.post(f"/cases/{case_id}/review", json=body, headers=CLINICIAN)
    assert again.status_code == 409  # a decided case can't be decided twice


def test_an_agent_approval_is_final(client: TestClient) -> None:
    case_id = submit(client)
    response = client.post(
        f"/cases/{case_id}/review", json={"decision": "DENY", "reason": "x"}, headers=CLINICIAN
    )
    assert response.status_code == 409


def test_request_info_pends_the_case(routed: tuple[TestClient, ApiServices, str]) -> None:
    client, _, case_id = routed
    body = {"decision": "REQUEST_INFO", "reason": "send the full sleep study report"}
    view = client.post(f"/cases/{case_id}/review", json=body, headers=CLINICIAN).json()
    assert view["status"] == "PENDED"


# --- resubmission -----------------------------------------------------------------------------


def _new_document(patient: str = "pt-O-P1-01") -> dict[str, Any]:
    return document_reference(
        document_id="doc-resubmit-1",
        patient_id=patient,
        date="2026-09-02",
        text="ARTERIAL BLOOD GAS\nPaO2 55 mm Hg at rest on room air.",
    )


def test_supporting_info_starts_a_new_version(case_warehouse: Warehouse) -> None:
    services = make_services(
        case_warehouse,
        scripted(("PEND_INFO", "PENDED", ["OX400"]), ("APPROVE", "APPROVED", [])),
    )
    client = TestClient(create_app(services))
    case_id = submit(client, "O-P1-01")
    response = client.post(
        f"/cases/{case_id}/supporting-info",
        json={"documents": [_new_document()]},
        headers=HEADERS,
    )
    assert response.status_code == 202, response.text
    view = response.json()
    assert view["version"] == 2 and view["status"] == "APPROVED"
    assert "doc-resubmit-1" in [d["document_id"] for d in view["documents"]]
    assert [e["event_type"] for e in view["audit"]] == [
        "SUBMITTED",
        "RUN_STARTED",
        "SUPPORTING_INFO_ADDED",
        "RUN_STARTED",
    ]
    assert services.dispatcher.dispatched == [(case_id, 1), (case_id, 2)]  # type: ignore[attr-defined]


def test_supporting_info_is_refused_unless_pended(
    routed: tuple[TestClient, ApiServices, str],
) -> None:
    client, _, case_id = routed
    body = {"documents": [_new_document("pt-C-A2-01")]}
    response = client.post(f"/cases/{case_id}/supporting-info", json=body, headers=HEADERS)
    assert response.status_code == 409


def test_supporting_info_must_be_about_the_patient(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, scripted(("PEND_INFO", "PENDED", ["OX400"])))
    client = TestClient(create_app(services))
    case_id = submit(client, "O-P1-01")
    body = {"documents": [_new_document("pt-C-A2-01")]}
    response = client.post(f"/cases/{case_id}/supporting-info", json=body, headers=HEADERS)
    assert response.status_code == 400
    assert any("subject must be Patient/pt-O-P1-01" in i for i in issues(response))
    empty = client.post(
        f"/cases/{case_id}/supporting-info", json={"documents": []}, headers=HEADERS
    )
    assert empty.status_code == 400


# --- no path to a denial ----------------------------------------------------------------------


def test_an_agent_that_says_deny_gets_a_clinician_not_a_denial(case_warehouse: Warehouse) -> None:
    services = make_services(case_warehouse, scripted(("DENY", "CLINICIAN_DENIED", [])))
    client = TestClient(create_app(services))
    case_id = submit(client)
    case = services.cases.get(case_id)
    assert case is not None and case.status is CaseStatus.ERROR
    assert case.outcome == "ROUTE_TO_CLINICIAN"
    poll = client.get(f"/fhir/ClaimResponse/{case_id}", headers=HEADERS).json()
    assert poll["outcome"] == "error" and "Denied" not in poll["disposition"]


def test_only_the_review_route_takes_a_decision(services: ApiServices) -> None:
    """The write routes are exactly submit, supporting-info and review; only review decides."""
    app = create_app(services)
    writes = sorted(
        route.path  # type: ignore[attr-defined]
        for route in app.routes
        if "POST" in getattr(route, "methods", set())
    )
    assert writes == [
        "/cases/{case_id}/review",
        "/cases/{case_id}/supporting-info",
        "/fhir/Claim/$submit",
    ]


# --- policy Q&A and metrics -------------------------------------------------------------------


def test_policy_questions_are_answered_and_capped(case_warehouse: Warehouse) -> None:
    client = TestClient(create_app(make_services(case_warehouse, question_cap=1)))
    first = client.get("/policies/ask", params={"q": "What AHI qualifies?"}, headers=HEADERS)
    assert first.status_code == 200 and "[NCD-240.4#p02]" in first.json()["answer"]
    assert client.get("/policies/ask?q=again", headers=HEADERS).status_code == 429
    assert client.get("/policies/ask?q=a", headers=HEADERS).status_code == 400


def test_metrics(client: TestClient) -> None:
    assert client.get("/metrics/latest", headers=HEADERS).json() == {"runs": [{"run_id": "r1"}]}


# --- the real agent, end to end, on recorded replays ------------------------------------------


@pytest.fixture
def replay_client(case_warehouse: Warehouse) -> tuple[TestClient, ApiServices]:
    services = make_services(case_warehouse)
    agent = LocalAgent(services.cases, case_warehouse, Settings(pa_llm_mode="replay"), "replay")
    services.dispatcher.invoke = agent  # type: ignore[attr-defined]
    return TestClient(create_app(services)), services


@pytest.mark.parametrize(
    ("case", "status", "codes"),
    [
        ("C-A2-01", "APPROVED", []),
        ("O-P1-01", "PENDED", ["OX400"]),
        ("O-R1-01", "ROUTED", ["OX000", "OX101"]),
    ],
)
def test_recorded_cases_flow_through_the_api(
    replay_client: tuple[TestClient, ApiServices], case: str, status: str, codes: list[str]
) -> None:
    client, services = replay_client
    case_id = submit(client, case)
    view = client.get(f"/cases/{case_id}", headers=HEADERS).json()
    assert (view["status"], view["reason_codes"]) == (status, codes), view["errors"]
    assert view["fact_sheet"] is not None and view["criteria"]
    assert view["request"]["case_id"] == case and "request_bundle" not in view
    assert [c["id"] for c in view["policy"]["criteria"]] == list(view["criteria"])
    cited = {
        e["document_id"]
        for fact in view["fact_sheet"]["facts"].values()
        for e in fact.get("evidence", [])
    }
    assert cited <= {d["document_id"] for d in view["documents"]}
    events = [e["event_type"] for e in view["audit"]]
    assert events == ["SUBMITTED", "RUN_STARTED", "DECISION_RECORDED"] + (
        [] if status != "ERROR" else ["RUN_FAILED"]
    )
    recorded = [e for e in view["audit"] if e["event_type"] == "DECISION_RECORDED"][0]
    assert recorded["details"]["case_id"] == case_id  # recorded under the API's case id


def test_pend_then_resubmit_then_approve_on_replays(
    replay_client: tuple[TestClient, ApiServices],
) -> None:
    """BUILD_PLAN Phase 6 flow 2, offline: O-P1-01 pends for OX400; the provider sends the
    prepared blood gas report (data/demo/O-P1-01.json); version 2 is approved."""
    from pa_agent.demo import load_resubmission, resubmitted_document

    client, services = replay_client
    case_id = submit(client, "O-P1-01")
    assert client.get(f"/cases/{case_id}", headers=HEADERS).json()["status"] == "PENDED"
    document = resubmitted_document("O-P1-01", "pt-O-P1-01")
    response = client.post(
        f"/cases/{case_id}/supporting-info", json={"documents": [document]}, headers=HEADERS
    )
    assert response.status_code == 202, response.text
    view = client.get(f"/cases/{case_id}", headers=HEADERS).json()
    expected = load_resubmission("O-P1-01")["expected"]
    assert (view["version"], view["status"], view["outcome"]) == (2, "APPROVED", "APPROVE")
    assert view["criteria"] == expected["expected_criteria"]
    po2 = view["fact_sheet"]["facts"]["po2_mmhg"]
    assert po2["value"] == 55
    assert po2["evidence"][0]["document_id"] == "doc-O-P1-01-abg-resubmitted"
    assert view["verification"]["po2_mmhg"]["verified"] is True
    assert [e["event_type"] for e in view["audit"]] == [
        "SUBMITTED",
        "RUN_STARTED",
        "DECISION_RECORDED",
        "SUPPORTING_INFO_ADDED",
        "RUN_STARTED",
        "DECISION_RECORDED",
    ]
    poll = client.get(f"/fhir/ClaimResponse/{case_id}", headers=HEADERS).json()
    assert (poll["outcome"], poll["disposition"]) == ("complete", "Approved")


def test_the_console_sends_the_same_document_the_recording_used() -> None:
    """The replay is tied to the exact document; the console must build it identically."""
    import sys

    from pa_agent.config import REPO_ROOT
    from pa_agent.demo import resubmitted_document

    sys.path.insert(0, str(REPO_ROOT / "ui"))
    import views

    prepared = views.resubmission_for("O-P1-01")
    assert prepared is not None
    console = views.document_reference(
        document_id=prepared.document_id,
        patient_id="pt-O-P1-01",
        date=prepared.date,
        text=prepared.text,
        type_code=prepared.type_code,
        type_display=prepared.type_display,
        author=prepared.author,
    )
    assert console == resubmitted_document("O-P1-01", "pt-O-P1-01")
