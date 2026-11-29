"""The runner: one agent run per case version, started asynchronously by the API.

Why asynchronous: Da Vinci PAS expects a synchronous answer within about 15 seconds, and a case
takes 10 to 30 seconds on AgentCore. So ``$submit`` answers ``202`` with a queued ClaimResponse
at once, and the provider polls ``GET /fhir/ClaimResponse/{case_id}``. The API invokes this
Lambda with ``InvocationType=Event`` and returns; the Lambda has no automatic retries (a second
delivery would start a second paid run), so the one retry below is the only one.

One run (``run_case``):

1. ``RECEIVED -> RUNNING``, conditional on the version: a stale or repeated event finds the case
   no longer ``RECEIVED`` and stops. Audit ``RUN_STARTED``.
2. Invoke the agent with a timeout. On throttling or a timeout, retry once, unless the agent's
   ``record_decision`` already wrote a decision (the first run finished after all and only
   its HTTP reply was lost); a second run would only duplicate the work and the cost.
3. **Check the result before storing it.** Only the four agent statuses are accepted, and the
   status must match the outcome. Anything else, a ``DENY`` included, is treated as a failure.
   This is the API side of the no-deny rule: whatever comes back, the agent path can't deny.
4. Store the full result (criteria, fact sheet, verification, letter, tokens, cost) on the case.
   On any failure the case becomes ``ERROR`` with ``ROUTE_TO_CLINICIAN`` and
   ``PROCESSING_ERROR``, plus a ``RUN_FAILED`` event (SPEC 12: a failure never approves).

``invoke`` is injected: ``AgentCoreInvoker`` (``InvokeAgentRuntime``) in AWS, the runtime's own
handler in-process for ``make api`` and the tests.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from pa_agent.cases import AGENT_STATUSES, CaseConflict, CaseRecord, CaseRepository
from pa_agent.fhir.pas import CaseStatus
from pa_agent.logs import configure_json_logging, log_event
from pa_agent.policies.schema import PROCESSING_ERROR, Outcome
from pa_agent.runtime.contract import InvocationRequest, InvocationResult
from pa_agent.store import case_status

log = logging.getLogger(__name__)

AgentInvoker = Callable[[InvocationRequest], InvocationResult]

# SPEC 12: the whole run gets 120 s; the client waits a little longer for the reply.
INVOKE_READ_TIMEOUT_S = 130
RETRY_DELAY_S = 2.0
AGENT_OUTCOMES = frozenset(o.value for o in Outcome)
RUN_IN_PROGRESS = frozenset({CaseStatus.RUNNING})


class RetryableInvokeError(Exception):
    """Throttling or a timeout: worth one more try (SPEC 12)."""


class AgentContractError(Exception):
    """The agent returned something it may never produce (a DENY, an unknown status)."""


class RunEvent(BaseModel):
    """The asynchronous event the API sends the runner Lambda."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    version: int


def checked_status(result: InvocationResult) -> CaseStatus:
    """The case status for an agent result, refusing anything outside the agent's contract."""
    if result.outcome not in AGENT_OUTCOMES:
        raise AgentContractError(f"outcome {result.outcome!r} is not an agent outcome")
    expected = case_status(result.outcome, result.reason_codes)
    if result.status != expected:
        raise AgentContractError(f"status {result.status!r} does not match outcome ({expected})")
    status = CaseStatus(expected)
    if status not in AGENT_STATUSES:  # unreachable with today's mapping; kept as the last net
        raise AgentContractError(f"status {status} is not an agent status")
    return status


def result_fields(result: InvocationResult) -> dict[str, Any]:
    """The result as ``pa_cases`` attributes (SPEC 9)."""
    return {
        "outcome": result.outcome,
        "reason_codes": list(result.reason_codes),
        "criteria": dict(result.criteria),
        "all_criteria_met": result.all_criteria_met,
        "unverified_facts": result.unverified_facts,
        "fact_sheet": result.fact_sheet,
        "verification": result.verification,
        "summary": result.summary,
        "provider_letter": result.provider_letter,
        "model_id": result.model_id,
        "prompt_versions": dict(result.prompt_versions),
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
        "cost_usd": result.cost_usd,
        "latency_ms": result.latency_ms,
        "tool_calls": result.tool_calls,
        "guardrail_interventions": result.guardrail_interventions,
        "errors": [error.model_dump() for error in result.errors],
    }


def failure_fields(kind: str, message: str) -> dict[str, Any]:
    return {
        "outcome": Outcome.ROUTE_TO_CLINICIAN.value,
        "reason_codes": [PROCESSING_ERROR],
        "all_criteria_met": False,
        "errors": [{"step": "runner", "kind": kind, "message": message[:300]}],
    }


def run_case(
    repo: CaseRepository,
    invoke: AgentInvoker,
    case_id: str,
    version: int,
    *,
    retries: int = 1,
    sleep: Callable[[float], None] = time.sleep,
) -> CaseRecord | None:
    """Run the agent on one case version; returns the stored case, or None if skipped."""
    try:
        case = repo.transition(
            case_id,
            allowed_from={CaseStatus.RECEIVED},
            status=CaseStatus.RUNNING,
            version=version,
        )
    except CaseConflict as error:
        log_event(log, "run_skipped", logging.WARNING, case_id=case_id, reason=str(error))
        return None
    repo.append_audit(case_id, "system", "RUN_STARTED", {"version": version})
    request = InvocationRequest(case_id=case_id, request_bundle=case.request_bundle)
    after_run = {CaseStatus.RUNNING, *AGENT_STATUSES}

    try:
        result = _invoke_with_retry(repo, invoke, request, retries, sleep)
        if result is None:  # the agent recorded its decision, but the reply was lost
            return _keep_recorded_decision(repo, case_id, version)
        status = checked_status(result)
    except Exception as error:  # every failure ends with a clinician (SPEC 12)
        kind = type(error).__name__
        log_event(log, "run_failed", logging.ERROR, case_id=case_id, error=kind)
        repo.append_audit(
            case_id,
            "system",
            "RUN_FAILED",
            {"version": version, "kind": kind, "message": str(error)[:300]},
        )
        return repo.transition(
            case_id,
            allowed_from=after_run,
            status=CaseStatus.ERROR,
            fields=failure_fields(kind, str(error)),
            version=version,
        )
    if status is CaseStatus.ERROR:
        repo.append_audit(
            case_id,
            "system",
            "RUN_FAILED",
            {"version": version, "errors": [e.model_dump() for e in result.errors]},
        )
    stored = repo.transition(
        case_id,
        allowed_from=after_run,
        status=status,
        fields=result_fields(result),
        version=version,
    )
    log_event(
        log,
        "run_finished",
        case_id=case_id,
        status=status.value,
        cost_usd=result.cost_usd,
        latency_ms=result.latency_ms,
    )
    return stored


def _invoke_with_retry(
    repo: CaseRepository,
    invoke: AgentInvoker,
    request: InvocationRequest,
    retries: int,
    sleep: Callable[[float], None],
) -> InvocationResult | None:
    for attempt in range(retries + 1):
        try:
            return invoke(request)
        except RetryableInvokeError as error:
            current = repo.get(request.case_id)
            if current is not None and current.status not in RUN_IN_PROGRESS:
                log_event(log, "reply_lost", logging.WARNING, case_id=request.case_id)
                return None
            if attempt == retries:
                raise
            log_event(
                log, "run_retry", logging.WARNING, case_id=request.case_id, error=str(error)[:200]
            )
            sleep(RETRY_DELAY_S)
    raise AssertionError("unreachable")  # pragma: no cover


def _keep_recorded_decision(repo: CaseRepository, case_id: str, version: int) -> CaseRecord:
    """The decision ``record_decision`` wrote stands; note that the details were lost."""
    current = repo.get(case_id)
    assert current is not None
    return repo.transition(
        case_id,
        allowed_from=AGENT_STATUSES,
        status=current.status,
        fields={
            "errors": [
                {
                    "step": "runner",
                    "kind": "ReplyLost",
                    "message": "the agent recorded its decision but the reply timed out",
                }
            ]
        },
        version=version,
    )


# --- AWS: InvokeAgentRuntime ------------------------------------------------------------------


class AgentCoreInvoker:
    """``InvokeAgentRuntime`` with one session per run, stopped afterwards.

    A runtime session stays alive (and billed for its memory) for 15 minutes of idleness unless
    stopped; a case never reuses a session, so the runner stops it as soon as the reply is in.
    The boto3 client must be built with retries off (``total_max_attempts=1``) so this class's
    caller owns the single retry SPEC 12 allows.
    """

    THROTTLING = frozenset(
        {"ThrottlingException", "ServiceQuotaExceededException", "TooManyRequestsException"}
    )

    def __init__(self, client: Any, runtime_arn: str) -> None:
        self._client = client
        self._runtime_arn = runtime_arn

    def __call__(self, request: InvocationRequest) -> InvocationResult:
        from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError

        session_id = f"{request.case_id}-{uuid.uuid4().hex}"  # at least 33 characters
        try:
            response = self._client.invoke_agent_runtime(
                agentRuntimeArn=self._runtime_arn,
                runtimeSessionId=session_id,
                payload=request.model_dump_json().encode("utf-8"),
                contentType="application/json",
                accept="application/json",
            )
            body = response["response"]
            raw = body.read() if hasattr(body, "read") else body
            return InvocationResult.model_validate_json(raw)
        except (ReadTimeoutError, ConnectTimeoutError) as error:
            raise RetryableInvokeError(f"timeout: {error}") from error
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in self.THROTTLING:
                raise RetryableInvokeError(error.response["Error"]["Code"]) from error
            raise
        finally:
            self._stop(session_id, request.case_id)

    def _stop(self, session_id: str, case_id: str) -> None:
        try:
            self._client.stop_runtime_session(
                runtimeSessionId=session_id, agentRuntimeArn=self._runtime_arn
            )
        except Exception as error:  # best effort: an unstopped session just idles out
            log_event(
                log,
                "session_not_stopped",
                logging.WARNING,
                case_id=case_id,
                error=type(error).__name__,
            )


# --- the Lambda entry point -------------------------------------------------------------------

_RUNNER: tuple[CaseRepository, AgentInvoker] | None = None


def _runner() -> tuple[CaseRepository, AgentInvoker]:
    global _RUNNER
    if _RUNNER is None:
        from botocore.config import Config

        from pa_agent.aws import boto_session
        from pa_agent.cases import DynamoCaseRepository
        from pa_agent.config import Settings

        settings = Settings()
        session = boto_session(settings)
        dynamodb = session.resource("dynamodb")
        repo = DynamoCaseRepository(
            dynamodb.Table(settings.pa_table_cases), dynamodb.Table(settings.pa_table_audit)
        )
        client = session.client(
            "bedrock-agentcore",
            config=Config(read_timeout=INVOKE_READ_TIMEOUT_S, retries={"total_max_attempts": 1}),
        )
        _RUNNER = (repo, AgentCoreInvoker(client, settings.pa_runtime_arn))
    return _RUNNER


def runner_handler(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    try:
        run = RunEvent.model_validate(dict(event))
    except ValidationError as error:
        log_event(log, "bad_run_event", logging.ERROR, error=str(error)[:300])
        return {"ok": False}
    repo, invoke = _runner()
    stored = run_case(repo, invoke, run.case_id, run.version)
    return {"ok": stored is not None, "status": None if stored is None else stored.status.value}


if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    configure_json_logging()
