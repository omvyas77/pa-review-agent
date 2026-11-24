"""The prior-authorization API (SPEC section 7), built by ``create_app(services)``.

Endpoints:

    POST /fhir/Claim/$submit                 PAS-style Bundle in; 202 + queued ClaimResponse
    GET  /fhir/ClaimResponse/{case_id}       the provider polls here
    GET  /cases?status=ROUTED,PENDED         the review queue
    GET  /cases/{case_id}                    everything a reviewer needs, with the audit trail
    POST /cases/{case_id}/review             clinician APPROVE / DENY / REQUEST_INFO
    POST /cases/{case_id}/supporting-info    the provider adds documents; a new version runs
    GET  /policies/ask?q=                    policy Q&A with citations
    GET  /metrics/latest                     headline eval numbers

Every dependency is injected through ``ApiServices`` (the case store, the daily counter, the
run dispatcher, the policy Q&A function, the document reader, the secret), so the same app runs
on Lambda with AWS services (``api.handler``), on a laptop with in-memory ones (``api.local``)
and in tests.

Every error is a FHIR ``OperationOutcome``, the format PAS clients already parse.

The only way to a denial is ``POST /cases/{case_id}/review`` with ``decision: DENY``, a reviewer
id and a reason. No other route writes ``CLINICIAN_DENIED``, and the runner refuses any agent
result outside the agent's four statuses (``runtime.runner.checked_status``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from pa_agent.api.auth import SecretSource, secret_matches, valid_reviewer_id
from pa_agent.api.documents import DocumentReader, ViewDocument, cited_document_ids, view_documents
from pa_agent.audit import AuditEvent, payload_sha256
from pa_agent.cases import (
    RESUBMITTABLE,
    RESULT_FIELDS,
    REVIEWABLE,
    STATUS_BY_REVIEW,
    CaseConflict,
    CaseRecord,
    CaseRepository,
    CaseSummary,
    ClinicianReview,
)
from pa_agent.fhir.pas import (
    CaseStatus,
    PasRequest,
    PasValidationError,
    add_supporting_documents,
    claim_response,
    full_url,
    parse_pas_request,
)
from pa_agent.limits import CASES, QUESTIONS, DailyCounter
from pa_agent.logs import log_event
from pa_agent.policies.loader import PolicySet, default_policies
from pa_agent.policy_qa import MAX_QUESTION_CHARS, PolicyAnswer

log = logging.getLogger(__name__)

# The largest test Bundle is 19 KB; 300 KB leaves room for real notes and stays well under
# DynamoDB's 400 KB item limit (the Bundle is stored on the case).
MAX_BUNDLE_BYTES = 300_000
MAX_LIST = 200


class RunDispatcher(Protocol):
    def dispatch(self, case_id: str, version: int) -> None: ...


AskPolicy = Callable[[str], PolicyAnswer]


@dataclass(frozen=True)
class ApiServices:
    cases: CaseRepository
    counter: DailyCounter
    dispatcher: RunDispatcher
    ask_policy: AskPolicy
    documents: DocumentReader
    secret: SecretSource
    metrics: Callable[[], dict[str, Any]]
    clock: Callable[[], str]
    new_case_id: Callable[[], str]
    daily_case_cap: int = 200
    daily_question_cap: int = 200


# --- request and response bodies --------------------------------------------------------------


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["APPROVE", "DENY", "REQUEST_INFO"]
    reason: str = Field(default="", max_length=2000)
    reviewer_id: str | None = None


class SupportingInfoBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    documents: list[dict[str, Any]] = Field(min_length=1, max_length=10)


class CriterionView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    text: str
    source_quote: str  # verbatim NCD text, so the reviewer can check the encoding


class PolicyView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: str
    title: str
    source_url: str
    criteria: list[CriterionView]


class CaseView(CaseRecord):
    """``GET /cases/{case_id}``: the case without the raw Bundle, plus what a reviewer reads."""

    request_bundle: dict[str, Any] = Field(default_factory=dict, exclude=True)
    request: PasRequest | None = None
    policy: PolicyView | None = None
    documents: list[ViewDocument] = []
    audit: list[AuditEvent] = []


@lru_cache(maxsize=1)
def _policies() -> PolicySet:
    return default_policies()


def policy_view(hcpcs: str) -> PolicyView | None:
    policy = _policies().for_hcpcs(hcpcs) if hcpcs else None
    if policy is None:
        return None
    return PolicyView(
        policy_id=policy.policy_id,
        title=policy.title,
        source_url=policy.source_url,
        criteria=[
            CriterionView(id=c.id, text=c.text, source_quote=c.source_quote)
            for c in policy.criteria
        ],
    )


# --- errors -----------------------------------------------------------------------------------

ISSUE_CODES = {
    400: "invalid",
    401: "security",
    404: "not-found",
    409: "conflict",
    413: "too-long",
    422: "invalid",
    429: "throttled",
}


def operation_outcome(status: int, diagnostics: list[str]) -> JSONResponse:
    code = ISSUE_CODES.get(status, "exception")
    return JSONResponse(
        {
            "resourceType": "OperationOutcome",
            "issue": [
                {"severity": "error", "code": code, "diagnostics": text} for text in diagnostics
            ],
        },
        status_code=status,
        media_type="application/fhir+json",
    )


class ApiError(Exception):
    def __init__(self, status: int, *diagnostics: str) -> None:
        super().__init__("; ".join(diagnostics))
        self.status = status
        self.diagnostics = list(diagnostics)


# --- the app ----------------------------------------------------------------------------------


def create_app(services: ApiServices, docs: bool = True) -> FastAPI:
    """The app; ``docs=False`` (deployed) turns off the OpenAPI pages, which need no secret."""
    app = FastAPI(
        title="PA review agent API",
        description="Prior-authorization review on synthetic data. Every route needs X-PA-Secret.",
        version="1.0",
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    open_paths = {"/docs", "/openapi.json"} if docs else set()

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, error: ApiError) -> JSONResponse:
        return operation_outcome(error.status, error.diagnostics)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, error: RequestValidationError) -> JSONResponse:
        problems = [
            f"{'.'.join(str(p) for p in item['loc'])}: {item['msg']}" for item in error.errors()
        ]
        return operation_outcome(400, problems)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, error: StarletteHTTPException) -> JSONResponse:
        return operation_outcome(error.status_code, [str(error.detail)])

    @app.middleware("http")
    async def _require_secret(request: Request, call_next: Any) -> Any:
        # Before routing, so even a 404 says nothing to a caller without the secret.
        if request.url.path not in open_paths and not secret_matches(
            request.headers.get("x-pa-secret"), services.secret
        ):
            return operation_outcome(401, ["missing or wrong X-PA-Secret header"])
        return await call_next(request)

    def load(case_id: str) -> CaseRecord:
        case = services.cases.get(case_id)
        if case is None:
            raise ApiError(404, f"no case {case_id}")
        return case

    def view(case: CaseRecord) -> dict[str, Any]:
        request = _parsed(case.request_bundle)
        documents = view_documents(
            case.request_bundle,
            case.patient_id,
            cited_document_ids(case.fact_sheet),
            services.documents,
        )
        payload = CaseView.model_validate(
            {
                **case.model_dump(),
                "request": request,
                "policy": policy_view(case.hcpcs),
                "documents": documents,
                "audit": services.cases.audit(case.case_id),
            }
        )
        return payload.model_dump(mode="json")

    def take_case_slot() -> None:
        if not services.counter.take(CASES, services.daily_case_cap):
            raise ApiError(
                429, f"daily case cap of {services.daily_case_cap} reached; try tomorrow"
            )

    def dispatch(case_id: str, version: int) -> None:
        """Start the run; if even that fails, the case goes to a clinician as ERROR."""
        try:
            services.dispatcher.dispatch(case_id, version)
        except Exception as error:
            log_event(
                log, "dispatch_failed", logging.ERROR, case_id=case_id, error=type(error).__name__
            )
            services.cases.append_audit(
                case_id, "system", "RUN_FAILED", {"version": version, "kind": "DispatchFailed"}
            )
            services.cases.transition(
                case_id,
                allowed_from={CaseStatus.RECEIVED},
                status=CaseStatus.ERROR,
                fields={"outcome": "ROUTE_TO_CLINICIAN", "reason_codes": ["PROCESSING_ERROR"]},
                version=version,
            )

    @app.post("/fhir/Claim/$submit", status_code=202)
    async def submit(request: Request) -> JSONResponse:
        raw = await request.body()
        if len(raw) > MAX_BUNDLE_BYTES:
            raise ApiError(413, f"Bundle is over {MAX_BUNDLE_BYTES} bytes")
        try:
            bundle = json.loads(raw)
        except ValueError as error:
            raise ApiError(400, "body is not JSON") from error
        try:
            pas = parse_pas_request(bundle)
        except PasValidationError as error:
            raise ApiError(400, *error.issues) from error
        take_case_slot()
        now = services.clock()
        case = CaseRecord(
            case_id=services.new_case_id(),
            version=1,
            status=CaseStatus.RECEIVED,
            created_at=now,
            updated_at=now,
            patient_id=pas.patient_id,
            hcpcs=pas.hcpcs,
            source_case_id=pas.case_id,
            request_bundle=bundle,
        )
        services.cases.create(case)
        services.cases.append_audit(
            case.case_id,
            "system",
            "SUBMITTED",
            {
                "version": 1,
                "hcpcs": pas.hcpcs,
                "patient_id": pas.patient_id,
                "supporting_info": len(pas.supporting_info),
                "bundle_sha256": payload_sha256(bundle),
            },
        )
        dispatch(case.case_id, 1)
        response = claim_response(
            case_id=case.case_id,
            status=CaseStatus.RECEIVED,
            created=now,
            patient_ref=f"Patient/{pas.patient_id}",
            insurer_ref=pas.insurer_ref,
        )
        ack = {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": [{"fullUrl": full_url(response), "resource": response}],
        }
        return JSONResponse(ack, status_code=202, media_type="application/fhir+json")

    @app.get("/fhir/ClaimResponse/{case_id}")
    def get_claim_response(case_id: str) -> JSONResponse:
        case = load(case_id)
        pas = _parsed(case.request_bundle)
        response = claim_response(
            case_id=case.case_id,
            status=case.status,
            created=case.updated_at,
            patient_ref=f"Patient/{case.patient_id}",
            insurer_ref=pas.insurer_ref if pas else "Organization/unknown",
            reason_codes=case.reason_codes,
            clinician_reason=case.review.reason if case.review else None,
        )
        return JSONResponse(response, media_type="application/fhir+json")

    @app.get("/cases")
    def list_cases(
        status: str = Query(default="ROUTED,PENDED", description="Comma-separated statuses"),
        limit: int = Query(default=50, ge=1, le=MAX_LIST),
    ) -> list[CaseSummary]:
        try:
            statuses = [CaseStatus(value.strip()) for value in status.split(",") if value.strip()]
        except ValueError as error:
            raise ApiError(400, f"unknown status in {status!r}") from error
        return services.cases.list_cases(statuses, limit)

    @app.get("/cases/{case_id}")
    def get_case(case_id: str) -> dict[str, Any]:
        return view(load(case_id))

    @app.post("/cases/{case_id}/review")
    def review(
        case_id: str,
        body: ReviewBody,
        reviewer: str | None = Header(default=None, alias="X-Reviewer-Id"),
    ) -> dict[str, Any]:
        if not valid_reviewer_id(reviewer):
            raise ApiError(400, "X-Reviewer-Id header is required (2-64 letters, digits, ._@-)")
        assert reviewer is not None
        if body.reviewer_id is not None and body.reviewer_id != reviewer:
            raise ApiError(400, "reviewer_id in the body must match X-Reviewer-Id")
        reason = body.reason.strip()
        if body.decision in ("DENY", "REQUEST_INFO") and not reason:
            raise ApiError(400, f"a reason is required for {body.decision}")
        case = load(case_id)
        decision = ClinicianReview(
            decision=body.decision, reason=reason, reviewer_id=reviewer, at=services.clock()
        )
        try:
            updated = services.cases.transition(
                case_id,
                allowed_from=REVIEWABLE,
                status=STATUS_BY_REVIEW[body.decision],
                fields={"review": decision.model_dump()},
                version=case.version,
            )
        except CaseConflict as error:
            raise ApiError(
                409, f"case is {case.status}; only ROUTED, PENDED or ERROR cases can be reviewed"
            ) from error
        services.cases.append_audit(
            case_id,
            f"clinician:{reviewer}",
            "CLINICIAN_DECISION",
            {
                "version": case.version,
                "decision": body.decision,
                "reason": reason,
                "from": case.status,
            },
        )
        return view(updated)

    @app.post("/cases/{case_id}/supporting-info", status_code=202)
    def supporting_info(case_id: str, body: SupportingInfoBody) -> dict[str, Any]:
        case = load(case_id)
        if case.status not in RESUBMITTABLE:
            raise ApiError(409, f"case is {case.status}; documents can be added only when PENDED")
        try:
            bundle = add_supporting_documents(case.request_bundle, body.documents)
        except PasValidationError as error:
            raise ApiError(400, *error.issues) from error
        if len(json.dumps(bundle)) > MAX_BUNDLE_BYTES:
            raise ApiError(413, f"the request would grow over {MAX_BUNDLE_BYTES} bytes")
        take_case_slot()
        version = case.version + 1
        try:
            updated = services.cases.transition(
                case_id,
                allowed_from=RESUBMITTABLE,
                status=CaseStatus.RECEIVED,
                fields={**RESULT_FIELDS, "version": version, "request_bundle": bundle},
                version=case.version,
            )
        except CaseConflict as error:
            raise ApiError(409, "the case changed meanwhile; reload it") from error
        services.cases.append_audit(
            case_id,
            "system",
            "SUPPORTING_INFO_ADDED",
            {
                "version": version,
                "document_ids": [d["id"] for d in body.documents],
                "bundle_sha256": payload_sha256(bundle),
            },
        )
        dispatch(case_id, version)
        return view(services.cases.get(case_id) or updated)

    @app.get("/policies/ask")
    def ask(q: str = Query(min_length=3, max_length=MAX_QUESTION_CHARS)) -> PolicyAnswer:
        if not services.counter.take(QUESTIONS, services.daily_question_cap):
            raise ApiError(429, f"daily question cap of {services.daily_question_cap} reached")
        return services.ask_policy(q)

    @app.get("/metrics/latest")
    def metrics() -> dict[str, Any]:
        return services.metrics()

    return app


def _parsed(bundle: dict[str, Any]) -> PasRequest | None:
    try:
        return parse_pas_request(bundle)
    except (PasValidationError, ValidationError):
        return None
