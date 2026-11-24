"""The console's only connection to the system: HTTP calls to the PA API (SPEC section 7).

The console holds no AWS credentials and no secret of its own. The password a reviewer types is
the API's shared secret; it lives in that browser session's state and goes out as
``X-PA-Secret`` on every call. Clinician actions also send ``X-Reviewer-Id``.
"""

from __future__ import annotations

from typing import Any

import httpx

TIMEOUT_S = 30.0


class ApiError(Exception):
    """A non-2xx reply; ``issues`` holds the OperationOutcome diagnostics."""

    def __init__(self, status: int, issues: list[str]) -> None:
        super().__init__(f"HTTP {status}: {'; '.join(issues)}")
        self.status = status
        self.issues = issues


class Api:
    def __init__(self, base_url: str, secret: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=TIMEOUT_S)
        self._headers = {"X-PA-Secret": secret}

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {**self._headers, **kwargs.pop("headers", {})}
        response = self._client.request(method, path, headers=headers, **kwargs)
        if response.status_code >= 400:
            try:
                body = response.json()
                issues = [i.get("diagnostics", "") for i in body.get("issue", [])] or [
                    str(body.get("message", body))
                ]
            except ValueError:
                issues = [response.text[:200]]
            raise ApiError(response.status_code, issues)
        return response.json()

    def submit(self, bundle: dict[str, Any]) -> str:
        """Submit a request Bundle; returns the new case id from the queued ClaimResponse."""
        ack = self._call("POST", "/fhir/Claim/$submit", json=bundle)
        case_id: str = ack["entry"][0]["resource"]["identifier"][0]["value"]
        return case_id

    def claim_response(self, case_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", f"/fhir/ClaimResponse/{case_id}")
        return result

    def cases(self, statuses: list[str], limit: int = 50) -> list[dict[str, Any]]:
        params = {"status": ",".join(statuses), "limit": limit}
        result: list[dict[str, Any]] = self._call("GET", "/cases", params=params)
        return result

    def case(self, case_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", f"/cases/{case_id}")
        return result

    def review(self, case_id: str, decision: str, reason: str, reviewer: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call(
            "POST",
            f"/cases/{case_id}/review",
            json={"decision": decision, "reason": reason},
            headers={"X-Reviewer-Id": reviewer},
        )
        return result

    def supporting_info(self, case_id: str, documents: list[dict[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = self._call(
            "POST", f"/cases/{case_id}/supporting-info", json={"documents": documents}
        )
        return result

    def ask(self, question: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", "/policies/ask", params={"q": question})
        return result

    def metrics(self) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", "/metrics/latest")
        return result
