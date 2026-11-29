"""The whole API on a laptop: ``make api`` (FastAPI under uvicorn on port 8000).

Same app, same runner, local services:

* cases and audit in memory (``MemoryCaseRepository``), daily caps in memory;
* runs start in a background thread instead of an asynchronous Lambda;
* the agent runs in this process through the AgentCore runtime's own handler, against the
  case warehouse (DuckDB) and BM25 policy search, with no guardrail calls;
* ``record_decision`` goes through the record Lambda's guard into the in-memory store.

Model calls follow ``PA_LLM_MODE`` (the Makefile sets ``replay``, so the default demo is free):

* ``replay``: recorded answers from ``tests/replays/``. A recording is tied to its prompts, and
  the prompts contain the case id, so the agent runs under the recorded case's id (the Bundle's
  ``urn:pa-agent:case`` identifier, ``-v2`` for a resubmission) and the result is stored under
  the API's case id. A Bundle without a recording ends as a ``PROCESSING_ERROR``, which is
  exactly what the deployed system does when a run fails. Policy Q&A returns passages only.
* ``live``: real Bedrock calls with the ``pa-dev`` profile, about $0.02 per case.

The secret is ``PA_API_SECRET`` if set, otherwise ``local-dev-secret`` (printed at start).
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import uvicorn

from pa_agent.api.app import ApiServices, create_app
from pa_agent.api.auth import StaticSecret
from pa_agent.api.metrics import load_metrics
from pa_agent.cases import CaseRepository, MemoryCaseRepository, new_case_id, utc_now
from pa_agent.config import Settings
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.limits import MemoryDailyCounter
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR
from pa_agent.logs import configure_json_logging
from pa_agent.policy_qa import PolicyAnswer, answer_question
from pa_agent.retrieval import LocalPolicyRetriever
from pa_agent.runtime.agentcore_app import make_handler
from pa_agent.runtime.contract import InvocationRequest, InvocationResult, failure_result
from pa_agent.runtime.runner import AgentInvoker, run_case
from pa_agent.runtime.tool_lambdas import record_with_guard
from pa_agent.tools.backend import (
    ConditionInfo,
    DocumentInfo,
    DocumentText,
    EncounterInfo,
    ObservationInfo,
    PatientInfo,
    RecordDecisionArgs,
    RecordResult,
    SearchHit,
    ToolBackend,
)

log = logging.getLogger(__name__)

PORT = 8000
DEFAULT_SECRET = "local-dev-secret"


class RepositoryRecorder:
    """A ``ToolBackend`` whose ``record_decision`` writes to the case store, like the Lambda.

    It also pins the case id: in replay mode the agent runs under the recorded case's id, but
    the decision belongs to the API's case.
    """

    def __init__(self, inner: ToolBackend, repo: CaseRepository, case_id: str) -> None:
        self._inner = inner
        self._repo = repo
        self._case_id = case_id

    def record_decision(self, args: RecordDecisionArgs) -> RecordResult:
        return record_with_guard(args.model_copy(update={"case_id": self._case_id}), self._repo)

    def get_patient(self, patient_id: str) -> PatientInfo | None:
        return self._inner.get_patient(patient_id)

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionInfo]:
        return self._inner.get_conditions(patient_id, active_only)

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationInfo]:
        return self._inner.get_observations(patient_id, code, category, since)

    def get_encounters(self, patient_id: str) -> list[EncounterInfo]:
        return self._inner.get_encounters(patient_id)

    def list_documents(self, patient_id: str) -> list[DocumentInfo]:
        return self._inner.list_documents(patient_id)

    def read_document(self, document_id: str) -> DocumentText | None:
        return self._inner.read_document(document_id)

    def search_documents(self, patient_id: str, query: str, k: int = 5) -> list[SearchHit]:
        return self._inner.search_documents(patient_id, query, k)


def replay_case_id(request_bundle: dict[str, object], version: int) -> str:
    """The id the agent runs under in replay mode: the recorded case, ``-v<N>`` after resubmits."""
    source = parse_pas_request(request_bundle).case_id
    if source is None:
        raise ValueError("replay mode needs a Bundle with a urn:pa-agent:case identifier")
    return source if version == 1 else f"{source}-v{version}"


class LocalAgent:
    """The runner's ``invoke`` for laptops: the runtime's handler, in this process."""

    def __init__(
        self,
        repo: CaseRepository,
        warehouse: Warehouse,
        settings: Settings,
        mode: str,
        model: str = "haiku",
        replay_dir: Path = DEFAULT_REPLAY_DIR,
    ) -> None:
        self._repo = repo
        self._warehouse = warehouse
        self._settings = settings
        self._mode = mode
        self._model = model
        self._replay_dir = replay_dir

    def __call__(self, request: InvocationRequest) -> InvocationResult:
        case = self._repo.get(request.case_id)
        version = case.version if case is not None else 1
        try:
            result = self._run(request, version)
        except Exception as error:  # e.g. replay mode and a Bundle with no case identifier
            result = failure_result(request.case_id, "", error, 0)
        return result.model_copy(update={"case_id": request.case_id})

    def _run(self, request: InvocationRequest, version: int) -> InvocationResult:
        from pa_agent.runtime.local_runner import build_deps, make_transport

        agent_case_id = (
            request.case_id
            if self._mode == "live"
            else replay_case_id(request.request_bundle, version)
        )
        transport = make_transport(
            self._mode, agent_case_id, self._model, self._settings, self._replay_dir
        )
        deps = build_deps(transport, self._model, self._warehouse, self._settings)
        deps = replace(deps, backend=RepositoryRecorder(deps.backend, self._repo, request.case_id))
        # The runtime's own handler: any failure inside the run becomes a routed result.
        handle = make_handler(lambda: deps)
        return handle(
            InvocationRequest(case_id=agent_case_id, request_bundle=request.request_bundle)
        )


class ThreadDispatcher:
    """Runs each case in a background thread, one at a time, like a queue of Lambda events."""

    def __init__(self, repo: CaseRepository, invoke: AgentInvoker) -> None:
        self._repo = repo
        self._invoke = invoke
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="runner")

    def dispatch(self, case_id: str, version: int) -> None:
        self._pool.submit(run_case, self._repo, self._invoke, case_id, version)


def local_services(
    settings: Settings,
    mode: str,
    secret: str = DEFAULT_SECRET,
    warehouse: Warehouse | None = None,
) -> ApiServices:
    from pa_agent.guardrails import NoopGuardrails
    from pa_agent.policies.loader import default_policies
    from pa_agent.tools.local import LocalToolBackend

    warehouse = warehouse or Warehouse(build_case_warehouse())
    repo = MemoryCaseRepository()
    agent = LocalAgent(repo, warehouse, settings, mode)
    policy_ids = list(default_policies().policies)
    retriever = LocalPolicyRetriever(policy_ids)

    def ask_policy(question: str) -> PolicyAnswer:
        if mode == "live":
            from pa_agent.config import load_models
            from pa_agent.llm.bedrock import BedrockChat, make_bedrock_client

            chat = BedrockChat(make_bedrock_client(settings), load_models().models["haiku"])
            return answer_question(
                question,
                chat=chat,
                retriever=retriever,
                guardrails=NoopGuardrails(),
                policy_ids=policy_ids,
            )
        found = [p for pid in policy_ids for p in retriever.retrieve(pid, question, 3)]
        passages = sorted(found, key=lambda passage: -passage.score)
        return PolicyAnswer(
            question=question,
            answer="Model calls are off (replay mode); these are the closest policy passages.",
            citations=[],
            passages=passages,
            grounded=True,
            prompt_version="none",
            model_id="none",
            cost_usd=0.0,
        )

    return ApiServices(
        cases=repo,
        counter=MemoryDailyCounter(),
        dispatcher=ThreadDispatcher(repo, agent),
        ask_policy=ask_policy,
        documents=LocalToolBackend(warehouse),
        secret=StaticSecret(secret),
        metrics=load_metrics,
        clock=utc_now,
        new_case_id=new_case_id,
        daily_case_cap=settings.pa_daily_case_cap,
        daily_question_cap=settings.pa_daily_question_cap,
    )


def main() -> None:
    configure_json_logging()
    settings = Settings()
    secret = os.environ.get("PA_API_SECRET") or DEFAULT_SECRET
    mode = settings.pa_llm_mode
    print(f"PA review API on http://127.0.0.1:{PORT}  (mode {mode}; X-PA-Secret: {secret!r})")
    app = create_app(local_services(settings, mode, secret))
    uvicorn.run(app, host="127.0.0.1", port=PORT)


if __name__ == "__main__":
    main()
