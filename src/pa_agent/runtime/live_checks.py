"""Phase 6 acceptance checks against a running API: the live URL, or the local app in tests.

``scripts/verify_live.py`` (owner only, after ``cdk deploy``) runs these against the deployed
API with the owner's credentials. The tests run the very same functions against the in-memory
app with recorded replays, so the checks themselves are tested before they meet AWS.

The three flows BUILD_PLAN Phase 6 asks for, each also checking the audit trail:

1. approve: C-A2-01 is approved and the ClaimResponse says so;
2. pend, resubmit, approve: O-P1-01 pends (OX400), the provider sends the prepared blood gas
   report, version 2 is approved;
3. route, then deny: O-R1-01 is routed; a denial without a reason or a reviewer id is
   refused; with both it is recorded as ``CLINICIAN_DENIED`` by ``clinician:<id>``.

Plus the abuse controls: every route needs the secret; a burst beyond the stage throttle gets
``429`` from API Gateway; a day at its cap gets ``429`` from the API with nothing created.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from pa_agent.demo import resubmitted_document
from pa_agent.runtime.deployed import Check
from pa_agent.runtime.local_runner import load_case

RUNNING = {"RECEIVED", "RUNNING"}
REVIEWER = "verify-live"
DENY_REASON = "PO2 57 mm Hg with no Group II condition does not meet NCD 240.2"

AuditReader = Callable[[str], list[str]]


class LiveApi:
    """The few API calls the checks need, with the shared secret on every request."""

    def __init__(self, client: httpx.Client, secret: str) -> None:
        self.client = client
        self.headers = {"X-PA-Secret": secret}

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {**self.headers, **kwargs.pop("headers", {})}
        return self.client.request(method, path, headers=headers, **kwargs)

    def submit(self, case: str) -> str:
        bundle, _ = load_case(case)
        response = self.call("POST", "/fhir/Claim/$submit", json=bundle)
        response.raise_for_status()
        case_id: str = response.json()["entry"][0]["resource"]["identifier"][0]["value"]
        return case_id

    def case(self, case_id: str) -> dict[str, Any]:
        response = self.call("GET", f"/cases/{case_id}")
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def claim_response(self, case_id: str) -> dict[str, Any]:
        response = self.call("GET", f"/fhir/ClaimResponse/{case_id}")
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result


def wait_for_decision(
    api: LiveApi,
    case_id: str,
    timeout_s: float = 180.0,
    poll_s: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Poll the case until the agent is done (the PAS-style async pattern)."""
    deadline = clock() + timeout_s
    while True:
        case = api.case(case_id)
        if case["status"] not in RUNNING or clock() > deadline:
            return case
        sleep(poll_s)


def _events(case: dict[str, Any], audit: AuditReader | None) -> list[str]:
    """Event types from ``pa_audit`` directly when a reader is given, else from the case view."""
    if audit is not None:
        return audit(case["case_id"])
    return [event["event_type"] for event in case["audit"]]


def _check(name: str, problems: list[str], detail: str) -> Check:
    return Check(name=name, ok=not problems, detail="; ".join(problems) or detail)


def flow_approve(api: LiveApi, audit: AuditReader | None = None, **wait: Any) -> Check:
    case_id = api.submit("C-A2-01")
    case = wait_for_decision(api, case_id, **wait)
    poll = api.claim_response(case_id)
    problems = []
    if case["status"] != "APPROVED":
        problems.append(f"status {case['status']} {case.get('reason_codes')} {case.get('errors')}")
    if (poll["outcome"], poll["disposition"]) != ("complete", "Approved"):
        problems.append(f"ClaimResponse {poll['outcome']} {poll['disposition']!r}")
    events = _events(case, audit)
    if events[:3] != ["SUBMITTED", "RUN_STARTED", "DECISION_RECORDED"]:
        problems.append(f"audit {events}")
    detail = f"case {case_id}: APPROVED, ${case.get('cost_usd', 0):.4f}, audit {events}"
    return _check("Flow 1: approve (C-A2-01)", problems, detail)


def flow_pend_resubmit_approve(
    api: LiveApi, audit: AuditReader | None = None, **wait: Any
) -> Check:
    case_id = api.submit("O-P1-01")
    first = wait_for_decision(api, case_id, **wait)
    problems = []
    if (first["status"], first["reason_codes"]) != ("PENDED", ["OX400"]):
        problems.append(f"first run {first['status']} {first['reason_codes']}")
        return _check("Flow 2: pend, resubmit, approve (O-P1-01)", problems, "")
    document = resubmitted_document("O-P1-01", first["patient_id"])
    response = api.call("POST", f"/cases/{case_id}/supporting-info", json={"documents": [document]})
    if response.status_code != 202:
        problems.append(f"supporting-info HTTP {response.status_code}: {response.text[:200]}")
        return _check("Flow 2: pend, resubmit, approve (O-P1-01)", problems, "")
    second = wait_for_decision(api, case_id, **wait)
    if (second["version"], second["status"]) != (2, "APPROVED"):
        problems.append(f"version {second['version']} {second['status']} {second['reason_codes']}")
    events = _events(second, audit)
    expected = [
        "SUBMITTED",
        "RUN_STARTED",
        "DECISION_RECORDED",
        "SUPPORTING_INFO_ADDED",
        "RUN_STARTED",
        "DECISION_RECORDED",
    ]
    if events != expected:
        problems.append(f"audit {events}")
    detail = f"case {case_id}: PENDED OX400, then version 2 APPROVED; audit {events}"
    return _check("Flow 2: pend, resubmit, approve (O-P1-01)", problems, detail)


def flow_route_then_deny(api: LiveApi, audit: AuditReader | None = None, **wait: Any) -> Check:
    case_id = api.submit("O-R1-01")
    case = wait_for_decision(api, case_id, **wait)
    problems = []
    if case["status"] != "ROUTED":
        problems.append(f"status {case['status']} {case['reason_codes']}")
    path = f"/cases/{case_id}/review"
    no_reason = api.call(
        "POST", path, json={"decision": "DENY"}, headers={"X-Reviewer-Id": REVIEWER}
    )
    no_reviewer = api.call("POST", path, json={"decision": "DENY", "reason": DENY_REASON})
    if (no_reason.status_code, no_reviewer.status_code) != (400, 400):
        problems.append(f"unguarded denial: {no_reason.status_code}, {no_reviewer.status_code}")
    denied = api.call(
        "POST",
        path,
        json={"decision": "DENY", "reason": DENY_REASON},
        headers={"X-Reviewer-Id": REVIEWER},
    )
    if denied.status_code != 200 or denied.json()["status"] != "CLINICIAN_DENIED":
        problems.append(f"denial HTTP {denied.status_code}")
    poll = api.claim_response(case_id)
    if poll["disposition"] != f"Denied: {DENY_REASON}":
        problems.append(f"ClaimResponse {poll['disposition']!r}")
    final = api.case(case_id)
    events = _events(final, audit)
    actors = [e["actor"] for e in final["audit"] if e["event_type"] == "CLINICIAN_DECISION"]
    if events[-1:] != ["CLINICIAN_DECISION"] or actors != [f"clinician:{REVIEWER}"]:
        problems.append(f"audit {events} {actors}")
    detail = f"case {case_id}: ROUTED {case['reason_codes']}, unguarded denials refused (400), "
    detail += f"then CLINICIAN_DENIED by clinician:{REVIEWER}; audit {events}"
    return _check("Flow 3: route, then clinician deny (O-R1-01)", problems, detail)


def check_secret_required(client: httpx.Client) -> Check:
    codes = [
        client.get("/cases").status_code,
        client.get("/cases", headers={"X-PA-Secret": "wrong"}).status_code,
        client.post("/fhir/Claim/$submit", json={}).status_code,
    ]
    return Check(
        name="Every route needs the secret", ok=codes == [401, 401, 401], detail=f"HTTP {codes}"
    )


def check_throttling(send: Callable[[], int], requests: int = 40, workers: int = 20) -> Check:
    """Fire a burst of cheap requests; the stage throttle (5/s, burst 10) must answer 429s."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        codes = list(pool.map(lambda _: send(), range(requests)))
    counts = {code: codes.count(code) for code in sorted(set(codes))}
    ok = counts.get(429, 0) > 0 and not any(code >= 500 for code in codes)
    return Check(
        name="Stage throttle (5/s, burst 10)",
        ok=ok,
        detail=f"{requests} requests in a burst: {counts}",
    )


def check_daily_cap(
    api: LiveApi,
    set_used: Callable[[int | None], int | None],
    cap: int = 200,
    count_cases: Callable[[], int] | None = None,
) -> Check:
    """Put today's case counter at the cap, submit once, put the counter back.

    ``set_used(n)`` writes today's count (``None`` deletes it) and returns the previous value.
    """
    before = count_cases() if count_cases else None
    previous = set_used(cap)
    try:
        bundle, _ = load_case("C-A2-01")
        response = api.call("POST", "/fhir/Claim/$submit", json=bundle)
    finally:
        set_used(previous)
    problems = []
    if response.status_code != 429:
        problems.append(f"HTTP {response.status_code} at the cap")
    elif "daily case cap" not in response.text:
        problems.append(f"unexpected 429 body {response.text[:120]}")
    if count_cases and count_cases() != before:
        problems.append("a case was created at the cap")
    detail = f"HTTP 429 at {cap}/{cap} ({response.text[:90]}); counter restored to {previous}"
    return _check("Daily case cap", problems, detail)
