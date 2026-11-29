"""The agent's entry point on Amazon Bedrock AgentCore Runtime.

AgentCore Runtime runs this container (linux/arm64) and talks to it over HTTP on port 8080:

* ``GET /ping`` must answer ``{"status": "Healthy"}`` while the container can take work;
* ``POST /invocations`` carries the JSON payload of each ``InvokeAgentRuntime`` call.

That contract is small, so it is implemented directly with FastAPI (already a dependency for
the API) rather than with the ``bedrock-agentcore`` SDK, which wraps the same two routes. The
request and response bodies are ``runtime.contract`` models (SPEC section 13).

The agent run is blocking (LangGraph, boto3, httpx), so it runs in a worker thread; the event
loop stays free to answer ``/ping`` during a 10-second case. Every run, even a failed one, ends
in a decision and one ``case_finished`` log line, which CloudWatch metric filters turn into the
dashboard's case, outcome, latency and cost metrics (``infra/stacks/observability.py``).

Run locally (needs AWS settings for the deployed backends)::

    uv run python -m pa_agent.runtime.agentcore_app
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from pa_agent.agent.deps import AgentDeps
from pa_agent.agent.graph import run_agent
from pa_agent.config import Settings
from pa_agent.logs import configure_json_logging, log_event
from pa_agent.runtime.contract import (
    InvocationRequest,
    InvocationResult,
    failure_result,
    result_from_state,
)

log = logging.getLogger(__name__)

PORT = 8080

Handler = Callable[[InvocationRequest], InvocationResult]


def make_handler(
    build_deps: Callable[[], AgentDeps], clock: Callable[[], float] = time.monotonic
) -> Handler:
    """Run one case; dependencies are built on the first call and reused afterwards."""
    cache: list[AgentDeps] = []

    def handle(request: InvocationRequest) -> InvocationResult:
        started = clock()
        model_id = ""
        try:
            if not cache:
                cache.append(build_deps())
            deps = cache[0]
            model_id = deps.chat.spec.model_id
            state = run_agent(deps, request.request_bundle, request.case_id)
            result = result_from_state(state, model_id, int((clock() - started) * 1000))
        except Exception as error:  # the run must still end in a decision (SPEC section 12)
            result = failure_result(
                request.case_id, model_id, error, int((clock() - started) * 1000)
            )
        log_event(
            log,
            "case_finished",
            case_id=result.case_id,
            model_id=result.model_id,
            outcome=result.outcome,
            status=result.status,
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
            cost_usd=result.cost_usd,
            latency_ms=result.latency_ms,
            tool_calls=result.tool_calls,
            guardrail_interventions=result.guardrail_interventions,
            errors=len(result.errors),
        )
        return result

    return handle


def create_app(handle: Handler) -> FastAPI:
    app = FastAPI(title="pa-agent runtime", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"status": "Healthy"}

    @app.post("/invocations")
    async def invocations(request: Request) -> JSONResponse:
        try:
            body = InvocationRequest.model_validate_json(await request.body())
        except ValidationError as error:
            return JSONResponse(
                {"error": f"invalid request: {error.error_count()} problem(s)"}, 400
            )
        result = await run_in_threadpool(handle, body)
        return JSONResponse(result.model_dump(mode="json"))

    return app


def default_deps() -> AgentDeps:
    """Live Bedrock calls and the backends chosen by the environment (set by AgentStack)."""
    from pa_agent.agent.factory import deps_from_settings
    from pa_agent.llm.bedrock import make_bedrock_client

    settings = Settings()
    return deps_from_settings(settings, make_bedrock_client(settings))


def main() -> None:
    configure_json_logging()
    uvicorn.run(create_app(make_handler(default_deps)), host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
