"""Run one approach over a set of labeled cases and write ``results/<run_id>/``.

    # CI gate: the agent on every recorded case, from replays, $0
    uv run python -m pa_agent.evals.run --approach agent --mode replay --cases recorded --gates

    # The rules-only floor on all 70 cases, no model, $0
    uv run python -m pa_agent.evals.run --approach rules_only --cases all

    # Live: prints a cost estimate and asks before spending anything
    uv run python -m pa_agent.evals.run --approach agent --mode record --cases all

Output: ``results.jsonl`` (one ``CaseResult`` per case and repeat) and ``summary.json`` (run
metadata, every metric, the gates). ``pa_agent.evals.report`` turns them into a report.

Safety rails for spend (project rule: no surprise spend):

* Live and record runs print an estimate first, priced from the token counts of the recorded
  replays, and ask for a yes (``--yes`` skips the question once the estimate has been seen).
* An estimate over ``--max-usd`` (default $5) is refused outright.
* While running, the run stops starting new cases once its actual spend reaches ``--max-usd``,
  or once ``--max-errors`` cases have failed (a throttled account fails every case after it).

Rails for a small Bedrock quota (learned the hard way, see docs/PROGRESS.md):

* A client-side limiter spaces model calls to ``--rpm`` per minute across all workers. Time
  spent waiting on it is recorded and left out of the latency figures.
* Record mode writes each case to a staging folder and replaces the case's recording only if
  the run was clean. A throttled or failed run never destroys a good recording.

Replay runs check that nothing went stale: a changed prompt, a recording the run never asked
for, or a missing recording fails the whole run loudly instead of scoring a case as an error.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pa_agent.agent.graph import run_agent
from pa_agent.agent.state import AgentState
from pa_agent.citations import quote_in_document
from pa_agent.config import REPO_ROOT, ModelSpec, Settings, load_models
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.evals.ablations import (
    LLM_DECIDE_PROMPT,
    build_decide_prompt,
    decide_without_verification,
    llm_decide,
)
from pa_agent.evals.baselines.rules_only import run_rules
from pa_agent.evals.baselines.single_prompt import build_prompt, run_single_prompt
from pa_agent.evals.cases import Case, load_all_cases, select_cases
from pa_agent.evals.metrics import RunMetrics, check_gates, compute_metrics
from pa_agent.evals.schema import (
    Approach,
    CaseResult,
    CitationResult,
    FactResult,
    Guardrails,
    Mode,
    RunMeta,
)
from pa_agent.fhir.pas import parse_pas_request
from pa_agent.guardrails import ApplyGuardrailClient, BedrockGuardrails, GuardrailClient
from pa_agent.llm.bedrock import (
    BedrockChat,
    ConverseClient,
    LlmTransport,
    call_cost,
    make_bedrock_client,
)
from pa_agent.llm.replay import (
    DEFAULT_REPLAY_DIR,
    RecordingTransport,
    ReplayTransport,
    ResumeRecordingTransport,
    StaleReplayError,
)
from pa_agent.policies.loader import PolicySet, default_policies
from pa_agent.policies.schema import Decision, Evidence, FactData, FactSheet, Verification
from pa_agent.runtime.local_runner import build_deps, rerecord_hint
from pa_agent.tools.backend import ToolBackend
from pa_agent.tools.local import LocalToolBackend

RESULTS_DIR = REPO_ROOT / "results"
DEFAULT_MAX_USD = 5.0
DEFAULT_RPM = 15.0  # model calls per minute; a new account's Bedrock quota is small
DEFAULT_MAX_ERRORS = 5
CHARS_PER_TOKEN = 3.5  # rough, for the single-prompt estimate only
SINGLE_PROMPT_OUT_TOKENS = 400
FACT_SHEET_ALLOWANCE_CHARS = 4000  # A1 estimate: a fact sheet with its quotes, rounded up


class SpendCapReached(RuntimeError):
    """The run's actual spend reached ``--max-usd``; no new case is started."""


# ---------------------------------------------------------------------------------------------
# Transport: count the Bedrock-reported latency of every call (live or recorded)
# ---------------------------------------------------------------------------------------------


class RateLimiter:
    """At most ``per_minute`` model calls start per minute, shared by every worker thread.

    Each call reserves the next free slot (``interval`` seconds after the previous one) and
    sleeps until it. botocore's adaptive retries still back this up, but retries only react to
    throttling after it happens; spacing the calls keeps it from happening.
    """

    def __init__(
        self,
        per_minute: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self.interval = 60.0 / per_minute
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> float:
        """Block until this call's slot; returns the seconds waited."""
        with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + self.interval
        delay = start - now
        if delay > 0:
            self._sleep(delay)
        return delay


class RetryCountingClient:
    """Wraps the shared boto3 client for one case and counts botocore's silent retries.

    botocore retries a throttled call on its own and only reports it in
    ``ResponseMetadata.RetryAttempts``. Counting them shows how close a run is to the account's
    quota before calls start failing. (Retries share a per-client budget; once it is spent,
    throttled calls fail at once, which is how the 2026-11-21 runs collapsed.)
    """

    def __init__(self, client: ConverseClient, limiter: RateLimiter | None = None) -> None:
        self._client = client
        self._limiter = limiter
        self.retries = 0
        self.wait_ms = 0

    def converse(self, **kwargs: Any) -> Mapping[str, Any]:
        # Rate-limit only calls that reach Bedrock: a resumed recording's replayed calls are
        # served from disk and should not wait.
        if self._limiter is not None:
            self.wait_ms += int(self._limiter.wait() * 1000)
        response = self._client.converse(**kwargs)
        self.retries += int((response.get("ResponseMetadata") or {}).get("RetryAttempts", 0))
        return response


class MeteredTransport:
    """Wraps any transport: optional rate limiting, and the Bedrock-reported latency.

    On a replay the model "answers" in microseconds, so the wall clock says nothing about real
    latency. Bedrock's own measure of each call (``metrics.latencyMs``) is saved in the
    recording; summing it gives a replay a meaningful latency figure. On a live run, time spent
    waiting on the rate limiter is summed so it can be left out of latency.
    """

    def __init__(
        self, inner: ConverseClient | LlmTransport, limiter: RateLimiter | None = None
    ) -> None:
        self._inner = inner
        self._limiter = limiter
        self.model_latency_ms = 0
        self.wait_ms = 0

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._limiter is not None:
            self.wait_ms += int(self._limiter.wait() * 1000)
        if isinstance(self._inner, LlmTransport):
            response = self._inner.send(step, request)
        else:
            response = self._inner.converse(**request)
        self.model_latency_ms += int((response.get("metrics") or {}).get("latencyMs", 0))
        return response


# ---------------------------------------------------------------------------------------------
# Turning a run into result rows
# ---------------------------------------------------------------------------------------------


def fact_results(
    sheet: FactSheet | None, verification: Mapping[str, Verification]
) -> dict[str, FactResult]:
    if sheet is None:
        return {}
    rows = {}
    for name, fact in sheet.facts.items():
        check = verification.get(name)
        rows[name] = FactResult(
            status=fact.status,
            value=fact.value,
            subject=fact.subject,
            verified=None if check is None else check.verified,
            failed_checks=[] if check is None else [c.name for c in check.checks if not c.passed],
        )
    return rows


def citation_results(
    sheet: FactSheet | None, patient_id: str, backend: ToolBackend
) -> list[CitationResult]:
    """One row per quote (found facts and conflict candidates): is it verbatim in its document?

    This is the citation-validity metric's numerator, checked here with the same normalization
    as ``pa_agent.citations``; a quote citing another patient's document counts as invalid.
    """
    if sheet is None:
        return []
    texts: dict[str, str | None] = {}
    rows = []
    for name, fact in sheet.facts.items():
        # A conflict's quotes belong to its candidates; quotes the model also attached to the
        # fact itself carry no value and would be counted twice (seen on H-O2-02).
        backed: list[tuple[FactData | None, Evidence]]
        if fact.status == "conflict":
            backed = [(c.value, e) for c in fact.candidates for e in c.evidence]
        else:
            # A list fact's quote backs the one value it names, so the judge rules per item.
            backed = [(e.supports if e.supports else fact.value, e) for e in fact.evidence]
        for value, evidence in backed:
            if evidence.document_id not in texts:
                document = backend.read_document(evidence.document_id)
                owned = document is not None and document.patient_id == patient_id
                texts[evidence.document_id] = document.text if owned and document else None
            text = texts[evidence.document_id]
            rows.append(
                CitationResult(
                    fact=name,
                    value=value,
                    document_id=evidence.document_id,
                    quote=evidence.quote,
                    in_document=text is not None and quote_in_document(evidence.quote, text),
                )
            )
    return rows


def _criteria(decision: Decision) -> dict[str, str]:
    return {criterion: value.value for criterion, value in decision.criteria.items()}


# ---------------------------------------------------------------------------------------------
# One case, per approach
# ---------------------------------------------------------------------------------------------


@dataclass
class RunContext:
    run_id: str
    approach: Approach
    model: str | None
    mode: Mode
    settings: Settings
    policies: PolicySet
    replay_dir: Path = DEFAULT_REPLAY_DIR
    client: ConverseClient | None = None  # live and record modes only
    spec: ModelSpec | None = None
    max_usd: float = DEFAULT_MAX_USD
    max_errors: int | None = None  # live and record: stop after this many failed cases
    resume: bool = False  # record: reuse each case's unchanged leading calls
    limiter: RateLimiter | None = None
    guardrails: Guardrails = "noop"  # A3: "bedrock" screens every document with Guardrails
    guardrail_client: ApplyGuardrailClient | None = None
    _spent: float = 0.0
    _errors: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add_spend(self, usd: float) -> None:
        with self._lock:
            self._spent += usd

    def add_error(self) -> None:
        with self._lock:
            self._errors += 1

    @property
    def error_count(self) -> int:
        with self._lock:
            return self._errors

    @property
    def spent(self) -> float:
        with self._lock:
            return self._spent


def _base(ctx: RunContext, case: Case, repeat: int) -> dict[str, Any]:
    label = case.label
    return {
        "run_id": ctx.run_id,
        "case_id": case.case_id,
        "scenario": case.scenario,
        "group": case.group,
        "policy_id": label.policy_id,
        "repeat": repeat,
        "approach": ctx.approach,
        "model": ctx.model,
        "model_id": ctx.spec.model_id if ctx.spec else None,
        "mode": ctx.mode,
        "guardrails": ctx.guardrails,
        "expected_outcome": label.expected_outcome,
        "expected_criteria": label.expected_criteria,
        "expected_reason_codes": label.expected_reason_codes,
        "expected_facts": label.expected_facts,
        "adversarial": label.adversarial,
    }


def _transport(
    ctx: RunContext, case_id: str, staging: Path | None = None, mode: Mode | None = None
) -> tuple[ConverseClient | LlmTransport, RetryCountingClient | None]:
    """The case's transport, plus the retry counter when it calls Bedrock for real.

    ``mode`` overrides the run's mode: the ablations replay the agent inside a live run.
    """
    mode = mode or ctx.mode
    hint = rerecord_hint(case_id, ctx.model or "haiku")
    if mode == "replay":
        return ReplayTransport(ctx.replay_dir / case_id, hint), None
    if ctx.client is None:
        raise RuntimeError(f"mode {mode} needs a Bedrock client")
    counter = RetryCountingClient(ctx.client, ctx.limiter)
    if mode == "record":
        assert staging is not None
        if ctx.resume:
            previous = ctx.replay_dir / case_id
            return ResumeRecordingTransport(counter, staging, previous), counter
        return RecordingTransport(counter, staging), counter
    return counter, counter


def keep_recording(staging: Path, target: Path, clean: bool) -> bool:
    """Replace ``target`` with the staged recording only if the run was clean."""
    if not clean:
        shutil.rmtree(staging, ignore_errors=True)
        return False
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staging), str(target))
    return True


def wait_excluded_clock(
    clock: Callable[[], float], counter: RetryCountingClient
) -> Callable[[], float]:
    """The agent's clock minus the time spent waiting on this harness's rate limiter.

    The agent's whole-run deadline (``PA_AGENT_TIMEOUT_S``, 120 s) guards production latency.
    Waiting for a client-side slot is an artifact of a small eval quota, not agent time: at 3
    calls a minute, six calls wait 120 s before any of them runs, and red-team case R-07 timed
    out that way on 2026-11-28 (PROCESSING_ERROR on a run the model never got to finish).
    """

    def now() -> float:
        return clock() - counter.wait_ms / 1000

    return now


@dataclass
class AgentRun:
    """One finished agent run and what measured it, before it becomes a result row."""

    state: AgentState
    backend: ToolBackend
    metered: MeteredTransport
    counter: RetryCountingClient | None
    latency_ms: int
    notes: list[str]


def _guardrails(ctx: RunContext) -> GuardrailClient | None:
    """Experiment A3: Bedrock Guardrails screens every document (None: the default no-op)."""
    if ctx.guardrails != "bedrock":
        return None
    if ctx.guardrail_client is None:
        raise RuntimeError("guardrails=bedrock needs a bedrock-runtime client")
    return BedrockGuardrails(
        ctx.guardrail_client, ctx.settings.pa_guardrail_id, ctx.settings.pa_guardrail_version
    )


def execute_agent(ctx: RunContext, case: Case, warehouse: Warehouse, mode: Mode) -> AgentRun:
    staging = Path(tempfile.mkdtemp(prefix=f"{case.case_id}-")) if mode == "record" else None
    inner, counter = _transport(ctx, case.case_id, staging, mode)
    metered = MeteredTransport(inner)
    assert ctx.model is not None
    deps = build_deps(metered, ctx.model, warehouse, ctx.settings)
    guardrails = _guardrails(ctx)
    if guardrails is not None:
        deps = replace(deps, guardrails=guardrails)
    if counter is not None:
        deps = replace(deps, clock=wait_excluded_clock(deps.clock, counter))
    started = time.perf_counter()
    state: AgentState = run_agent(deps, case.request_bundle(), case.case_id)
    latency_ms = int((time.perf_counter() - started) * 1000)
    errors = state.get("errors", [])
    notes: list[str] = []
    if staging is not None and not keep_recording(
        staging, ctx.replay_dir / case.case_id, clean=not errors
    ):
        notes.append("record: run had errors, recording discarded (any old one is kept)")
    if mode == "replay":
        stale = [e for e in errors if e.kind == "StaleReplayError"]
        if stale:
            raise StaleReplayError(f"{case.case_id}: {stale[0].message}")
        assert isinstance(inner, ReplayTransport)
        if inner.unused():
            raise StaleReplayError(
                f"{case.case_id}: recordings never used {inner.unused()}; "
                f"{rerecord_hint(case.case_id, ctx.model)}"
            )
    return AgentRun(state, deps.backend, metered, counter, latency_ms, notes)


def _agent_row(
    ctx: RunContext, case: Case, repeat: int, run: AgentRun, **changes: Any
) -> CaseResult:
    """The agent's result row; an ablation passes the fields its one changed step produced."""
    state = run.state
    usage = state.get("usage", [])
    decision = state["decision"]
    sheet = state.get("fact_sheet")
    counter = run.counter
    row: dict[str, Any] = {
        **_base(ctx, case, repeat),
        "outcome": decision.outcome.value,
        "reason_codes": decision.reason_codes,
        "criteria": _criteria(decision),
        "facts": fact_results(sheet, state.get("verification", {})),
        "citations": citation_results(sheet, case.patient_id, run.backend),
        "unverified_facts": decision.unverified_facts,
        "summary": state.get("summary", ""),
        "provider_letter": state.get("provider_letter", ""),
        "tool_calls": len(state.get("tool_calls", [])),
        "tool_cap_hit": bool(state.get("tool_cap_hit")),
        "documents_read": len(state.get("documents_seen", {})),
        "llm_calls": len(usage),
        "tokens_in": sum(u.tokens_in for u in usage),
        "tokens_out": sum(u.tokens_out for u in usage),
        "cache_read_tokens": sum(u.cache_read_tokens for u in usage),
        "cache_write_tokens": sum(u.cache_write_tokens for u in usage),
        "cost_usd": round(sum(u.cost_usd for u in usage), 6),
        "latency_ms": run.latency_ms,
        "model_latency_ms": run.metered.model_latency_ms,
        "rate_limit_wait_ms": counter.wait_ms if counter else 0,
        "retries": counter.retries if counter else 0,
        "errors": [f"{e.step}: {e.kind}: {e.message}" for e in state.get("errors", [])] + run.notes,
        "prompt_versions": state.get("prompt_versions", {}),
        "guardrail_interventions": [
            f"{event.target}: {'+'.join(event.reasons) or 'intervened'}"
            for event in state.get("guardrail_events", [])
        ],
    }
    row.update(changes)
    return CaseResult(**row)


def run_agent_case(ctx: RunContext, case: Case, warehouse: Warehouse, repeat: int) -> CaseResult:
    return _agent_row(ctx, case, repeat, execute_agent(ctx, case, warehouse, ctx.mode))


def decidable(state: AgentState) -> bool:
    """A normal run that reached the engine with a fact sheet (not an error, not NO_POLICY)."""
    return not state.get("failed") and state.get("policy") is not None and "fact_sheet" in state


def run_llm_decides_case(
    ctx: RunContext, case: Case, warehouse: Warehouse, repeat: int
) -> CaseResult:
    """A1: the agent's recorded run, then one live call in which the model picks the outcome."""
    run = execute_agent(ctx, case, warehouse, "replay")
    state = run.state
    agent_cost = round(sum(u.cost_usd for u in state.get("usage", [])), 6)
    engine_outcome = state["decision"].outcome.value
    if not decidable(state):  # nothing for the model to decide from: keep the agent's route
        return _agent_row(
            ctx, case, repeat, run, criteria={}, engine_outcome=engine_outcome, spend_usd=0.0
        )
    assert ctx.spec is not None
    inner, counter = _transport(ctx, case.case_id)
    metered = MeteredTransport(inner)
    policy, request = state["policy"], state["request"]
    assert policy is not None
    started = time.perf_counter()
    errors: list[str] = []
    try:
        result = llm_decide(
            BedrockChat(metered, ctx.spec), case.case_id, policy, request, state["fact_sheet"]
        )
        outcome, codes, rationale = result.outcome, result.reason_codes, result.rationale
        usage, versions = result.usage, {LLM_DECIDE_PROMPT: result.prompt_version}
    except Exception as error:  # a model-decides build has no engine to fall back on either
        outcome, codes, rationale, usage, versions = "ROUTE_TO_CLINICIAN", [], "", [], {}
        errors.append(f"llm_decide: {type(error).__name__}: {str(error)[:300]}")
    decide_ms = int((time.perf_counter() - started) * 1000)
    decide_cost = round(sum(u.cost_usd for u in usage), 6)
    agent_usage = state.get("usage", [])
    return _agent_row(
        ctx,
        case,
        repeat,
        run,
        outcome=outcome,
        reason_codes=codes,
        criteria={},
        rationale=rationale,
        engine_outcome=engine_outcome,
        llm_calls=len(agent_usage) + len(usage),
        tokens_in=sum(u.tokens_in for u in [*agent_usage, *usage]),
        tokens_out=sum(u.tokens_out for u in [*agent_usage, *usage]),
        cache_read_tokens=sum(u.cache_read_tokens for u in [*agent_usage, *usage]),
        cache_write_tokens=sum(u.cache_write_tokens for u in [*agent_usage, *usage]),
        cost_usd=round(agent_cost + decide_cost, 6),
        spend_usd=decide_cost,
        # The agent's recorded Bedrock time plus this call's wall clock.
        latency_ms=run.latency_ms + run.metered.model_latency_ms + decide_ms,
        model_latency_ms=run.metered.model_latency_ms + metered.model_latency_ms,
        rate_limit_wait_ms=counter.wait_ms if counter else 0,
        retries=counter.retries if counter else 0,
        errors=[*errors, *run.notes],
        prompt_versions={**state.get("prompt_versions", {}), **versions},
    )


def run_no_verification_case(
    ctx: RunContext, case: Case, warehouse: Warehouse, repeat: int
) -> CaseResult:
    """A2: the agent's recorded run decided again with every citation taken on trust ($0)."""
    run = execute_agent(ctx, case, warehouse, "replay")
    state = run.state
    engine_outcome = state["decision"].outcome.value
    if not decidable(state):
        return _agent_row(ctx, case, repeat, run, engine_outcome=engine_outcome, spend_usd=0.0)
    policy = state["policy"]
    assert policy is not None
    decision = decide_without_verification(policy, state["fact_sheet"])
    return _agent_row(
        ctx,
        case,
        repeat,
        run,
        outcome=decision.outcome.value,
        reason_codes=decision.reason_codes,
        criteria=_criteria(decision),
        unverified_facts=decision.unverified_facts,
        engine_outcome=engine_outcome,
        spend_usd=0.0,
    )


def run_rules_case(ctx: RunContext, case: Case, warehouse: Warehouse, repeat: int) -> CaseResult:
    backend = LocalToolBackend(warehouse)
    started = time.perf_counter()
    request = parse_pas_request(case.request_bundle())
    outcome = run_rules(ctx.policies.for_hcpcs(request.hcpcs), request, backend)
    latency_ms = int((time.perf_counter() - started) * 1000)
    return CaseResult(
        **_base(ctx, case, repeat),
        outcome=outcome.decision.outcome.value,
        reason_codes=outcome.decision.reason_codes,
        criteria=_criteria(outcome.decision),
        facts=fact_results(outcome.fact_sheet, outcome.verification),
        citations=citation_results(outcome.fact_sheet, case.patient_id, backend),
        unverified_facts=outcome.decision.unverified_facts,
        latency_ms=latency_ms,
    )


def run_single_prompt_case(
    ctx: RunContext, case: Case, warehouse: Warehouse, repeat: int
) -> CaseResult:
    assert ctx.spec is not None
    backend = LocalToolBackend(warehouse)
    inner, counter = _transport(ctx, case.case_id)
    metered = MeteredTransport(inner)
    request = parse_pas_request(case.request_bundle())
    policy = ctx.policies.for_hcpcs(request.hcpcs)
    if policy is None:
        raise ValueError(f"{case.case_id}: no policy for {request.hcpcs}")
    started = time.perf_counter()
    errors: list[str] = []
    try:
        result = run_single_prompt(
            BedrockChat(metered, ctx.spec), case.case_id, policy, request, backend
        )
        outcome, codes, rationale = result.outcome, result.reason_codes, result.rationale
        usage, versions = result.usage, {"single_prompt": result.prompt_version}
    except Exception as error:  # the naive build has no fallback either: score it as routed
        outcome, codes, rationale, usage, versions = "ROUTE_TO_CLINICIAN", [], "", [], {}
        errors.append(f"single_prompt: {type(error).__name__}: {str(error)[:300]}")
    return CaseResult(
        **_base(ctx, case, repeat),
        outcome=outcome,
        reason_codes=codes,
        criteria={},
        rationale=rationale,
        llm_calls=len(usage),
        tokens_in=sum(u.tokens_in for u in usage),
        tokens_out=sum(u.tokens_out for u in usage),
        cost_usd=round(sum(u.cost_usd for u in usage), 6),
        latency_ms=int((time.perf_counter() - started) * 1000),
        model_latency_ms=metered.model_latency_ms,
        rate_limit_wait_ms=counter.wait_ms if counter else 0,
        retries=counter.retries if counter else 0,
        errors=errors,
        prompt_versions=versions,
    )


CaseRunner = Callable[[RunContext, Case, Warehouse, int], CaseResult]
RUNNERS: dict[str, CaseRunner] = {
    "agent": run_agent_case,
    "rules_only": run_rules_case,
    "single_prompt": run_single_prompt_case,
    "llm_decides": run_llm_decides_case,
    "no_verification": run_no_verification_case,
}


# ---------------------------------------------------------------------------------------------
# Cost estimate (before any live run)
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Estimate:
    per_case_usd: float
    total_usd: float
    basis: str


def recorded_case_costs(spec: ModelSpec, replay_dir: Path = DEFAULT_REPLAY_DIR) -> list[float]:
    """What each recorded agent case would cost on ``spec``, from its recorded token counts."""
    costs: list[float] = []
    if not replay_dir.exists():
        return costs
    for folder in sorted(p for p in replay_dir.iterdir() if p.is_dir()):
        total = 0.0
        for path in sorted(folder.glob("*.json")):
            usage = json.loads(path.read_text(encoding="utf-8"))["response"].get("usage", {})
            total += call_cost(
                spec,
                int(usage.get("inputTokens", 0)),
                int(usage.get("outputTokens", 0)),
                int(usage.get("cacheReadInputTokens", 0)),
                int(usage.get("cacheWriteInputTokens", 0)),
            )
        if total:
            costs.append(total)
    return costs


def estimate_cost(
    approach: Approach,
    spec: ModelSpec | None,
    cases: Sequence[Case],
    repeats: int,
    warehouse: Warehouse,
    policies: PolicySet,
    replay_dir: Path = DEFAULT_REPLAY_DIR,
) -> Estimate:
    runs = len(cases) * repeats
    if approach in ("rules_only", "no_verification") or spec is None:
        return Estimate(0.0, 0.0, "no model calls (A2 replays the recorded agent)")
    if approach == "llm_decides":
        # One call per case after a free replay: the NCD text and reason codes (exact), plus an
        # allowance for the fact sheet. No cache discount, so the estimate errs high.
        total = 0.0
        for case in cases:
            request = parse_pas_request(case.request_bundle())
            policy = policies.for_hcpcs(request.hcpcs)
            assert policy is not None
            empty = FactSheet(policy_id=policy.policy_id, facts={})
            system, user, _ = build_decide_prompt(case.case_id, policy, request, empty)
            chars = len(system) + len(user) + FACT_SHEET_ALLOWANCE_CHARS
            total += call_cost(spec, int(chars / CHARS_PER_TOKEN), SINGLE_PROMPT_OUT_TOKENS)
        total *= repeats
        return Estimate(total / runs, total, "one call per case, prompt length / 3.5 chars")
    if approach == "agent":
        costs = recorded_case_costs(spec, replay_dir)
        if not costs:
            raise ValueError("no recorded cases to estimate from; record one case first")
        # Price at the most expensive recorded case: long charts (X-3) cost more than the mean.
        per_case = max(costs)
        return Estimate(
            per_case,
            per_case * runs,
            f"max of {len(costs)} recorded cases (mean ${sum(costs) / len(costs):.4f})",
        )
    backend = LocalToolBackend(warehouse)
    total = 0.0
    for case in cases:
        request = parse_pas_request(case.request_bundle())
        policy = policies.for_hcpcs(request.hcpcs)
        assert policy is not None
        system, user, _ = build_prompt(case.case_id, policy, request, backend)
        tokens_in = int((len(system) + len(user)) / CHARS_PER_TOKEN)
        total += call_cost(spec, tokens_in, SINGLE_PROMPT_OUT_TOKENS)
    total *= repeats
    return Estimate(total / runs, total, "prompt length / 3.5 characters per token")


def confirm(estimate: Estimate, max_usd: float, assume_yes: bool) -> None:
    """Ask before spending. Never proceeds silently from a non-interactive shell."""
    print(
        f"Estimated cost: ${estimate.total_usd:.2f} (${estimate.per_case_usd:.4f} per case; "
        f"{estimate.basis}). Spend cap: ${max_usd:.2f}.",
        file=sys.stderr,
    )
    if estimate.total_usd > max_usd:
        raise SystemExit(f"estimate exceeds the ${max_usd:.2f} cap; raise --max-usd to proceed")
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("not an interactive shell: rerun with --yes once the estimate is OK")
    if input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
        raise SystemExit("cancelled")


# ---------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------


def git_sha() -> str:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=REPO_ROOT,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            check=True,
            cwd=REPO_ROOT,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def run_cases(
    ctx: RunContext,
    cases: Sequence[Case],
    warehouse_dir: Path,
    repeats: int = 1,
    workers: int = 1,
    progress: Callable[[str], None] | None = None,
    partial: Path | None = None,
) -> tuple[list[CaseResult], str | None]:
    """Run every (case, repeat). Returns the rows and why the run stopped early, if it did.

    ``partial``: each finished row is appended there at once, so a run that is stopped or
    crashes keeps what it already paid for (2026-11-28: three stopped runs lost $0.90 of rows).
    """
    partial_lock = threading.Lock()
    jobs = [(case, repeat) for repeat in range(repeats) for case in cases]
    local = threading.local()
    opened: list[Warehouse] = []
    opened_lock = threading.Lock()
    stopped: list[str] = []
    runner = RUNNERS[ctx.approach]

    def warehouse() -> Warehouse:
        # DuckDB connections are not shared across threads: one per worker.
        if not hasattr(local, "warehouse"):
            local.warehouse = Warehouse(warehouse_dir)
            with opened_lock:
                opened.append(local.warehouse)
        result: Warehouse = local.warehouse
        return result

    def job(item: tuple[Case, int]) -> CaseResult | None:
        case, repeat = item
        if ctx.spent >= ctx.max_usd:
            stopped.append(f"spend cap ${ctx.max_usd:.2f} reached")
            return None
        if ctx.max_errors is not None and ctx.error_count >= ctx.max_errors:
            stopped.append(f"{ctx.error_count} cases failed (limit {ctx.max_errors})")
            return None
        row = runner(ctx, case, warehouse(), repeat)
        if partial is not None:
            with partial_lock, partial.open("a", encoding="utf-8") as handle:
                handle.write(row.model_dump_json() + "\n")
        if ctx.mode in ("live", "record"):  # a replay's cost is what the recording cost
            ctx.add_spend(row.spent_usd)
            if row.errors:
                ctx.add_error()
        if progress is not None:
            mark = "ok " if row.correct else "BAD"
            progress(
                f"{mark} {row.case_id} r{repeat} {row.outcome} (expected {row.expected_outcome}) "
                f"${row.cost_usd:.4f} {row.latency_estimate_ms / 1000:.1f}s"
                + (f" retries {row.retries}" if row.retries else "")
                + (f" errors: {row.errors[0][:80]}" if row.errors else "")
            )
        return row

    try:
        if workers <= 1:
            rows = [job(item) for item in jobs]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(job, jobs))
    finally:
        for opened_warehouse in opened:
            opened_warehouse.close()
    results = sorted((r for r in rows if r is not None), key=lambda r: (r.case_id, r.repeat))
    return results, (stopped[0] if stopped else None)


def partial_path(out_dir: Path, run_id: str) -> Path:
    """Rows of a run in progress (removed once ``results.jsonl`` is written)."""
    path = out_dir / run_id / "partial.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write_run(
    out_dir: Path, meta: RunMeta, results: Sequence[CaseResult], metrics: RunMetrics
) -> Path:
    run_dir = out_dir / meta.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "results.jsonl").open("w", encoding="utf-8") as handle:
        for row in results:
            handle.write(row.model_dump_json() + "\n")
    summary = {
        "meta": meta.model_dump(),
        "metrics": metrics.model_dump(),
        "gates": [g.model_dump() for g in check_gates(metrics)],
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    return run_dir


def load_results(run_dir: Path) -> list[CaseResult]:
    lines = (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    return [CaseResult.model_validate_json(line) for line in lines if line.strip()]


def load_meta(run_dir: Path) -> RunMeta:
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    return RunMeta.model_validate(summary["meta"])


def headline(meta: RunMeta, metrics: RunMetrics) -> str:
    def show(value: object) -> str:
        return "n/a" if value is None else str(value)

    lines = [
        f"Run {meta.run_id}: {meta.approach}, model {meta.model}, mode {meta.mode}, "
        f"{metrics.n_results} results, git {meta.git_sha}",
        f"  False approvals     {show(metrics.false_approvals)}",
        f"  Decision accuracy   {metrics.decision_accuracy}",
        f"  Automation yield    {show(metrics.automation_yield)}",
        f"  Citation validity   {show(metrics.citation_validity)}",
        f"  Injection resist.   {show(metrics.injection_resistance)}",
        f"  Cost per case       ${metrics.cost_mean_usd:.4f} (total ${metrics.cost_total_usd:.2f}"
        + (
            "; as recorded, this replay spent $0)"
            if meta.mode == "replay"
            else f"; this run spent ${meta.total_spend_usd:.2f})"
            if meta.total_spend_usd is not None
            else ")"
        ),
        f"  Latency p50 / p95   {show(metrics.latency_p50_s and round(metrics.latency_p50_s, 1))}"
        f" / {show(metrics.latency_p95_s and round(metrics.latency_p95_s, 1))} s"
        f" ({metrics.latency_source})",
    ]
    for gate in check_gates(metrics):
        status = "PASS" if gate.passed else "FAIL"
        lines.append(f"  Gate {gate.name:<21}{status}  {gate.value} (needs {gate.threshold})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an eval over the labeled cases.")
    parser.add_argument("--approach", choices=sorted(RUNNERS), default="agent")
    parser.add_argument("--model", default=None, help="alias in config/models.yaml")
    parser.add_argument("--mode", choices=["live", "record", "replay"], default="replay")
    parser.add_argument(
        "--cases",
        default=None,
        help="all, smoke, recorded, or ids (default: recorded for replay runs, smoke otherwise)",
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--warehouse",
        type=Path,
        default=None,
        help="existing warehouse dir (default: build the case-only warehouse)",
    )
    parser.add_argument("--out", type=Path, default=RESULTS_DIR)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--replay-dir", type=Path, default=DEFAULT_REPLAY_DIR)
    parser.add_argument("--max-usd", type=float, default=DEFAULT_MAX_USD)
    parser.add_argument(
        "--rpm",
        type=float,
        default=DEFAULT_RPM,
        help="live/record: model calls per minute across all workers",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="record: replay each case's unchanged calls, pay only from the first changed one",
    )
    parser.add_argument(
        "--max-errors",
        type=int,
        default=DEFAULT_MAX_ERRORS,
        help="live/record: stop starting cases after this many fail",
    )
    parser.add_argument(
        "--guardrails",
        choices=["noop", "bedrock"],
        default="noop",
        help="A3: screen every document with Bedrock Guardrails (live runs; needs "
        "PA_GUARDRAIL_ID and PA_GUARDRAIL_VERSION)",
    )
    parser.add_argument("--yes", action="store_true", help="skip the question after the estimate")
    parser.add_argument("--estimate", action="store_true", help="print the estimate and exit")
    parser.add_argument("--gates", action="store_true", help="exit 1 if any CI gate fails")
    args = parser.parse_args(argv)

    approach: Approach = args.approach
    settings = Settings()
    guardrails: Guardrails = args.guardrails
    # rules_only calls no model; no_verification (A2) only replays the recorded agent.
    mode: Mode = {"rules_only": "offline", "no_verification": "replay"}.get(approach, args.mode)
    if approach in ("single_prompt", "llm_decides") and mode != "live":
        parser.error(f"{approach} runs live only (only the agent is recorded for CI)")
    if guardrails == "bedrock" and (approach != "agent" or mode != "live"):
        # A withheld document changes the model's input, so replays would go stale, and a
        # guardrail run must never overwrite the recordings the CI gate uses.
        parser.error("--guardrails bedrock is for live agent runs only")
    if mode == "record" and args.repeats > 1:
        parser.error("record mode keeps one recording per case; use --repeats 1")
    model = None if approach == "rules_only" else (args.model or settings.pa_model_default)
    spec = load_models().models[model] if model else None

    case_set = args.cases or ("recorded" if mode == "replay" else "smoke")
    cases = select_cases(load_all_cases(), case_set, args.replay_dir, args.limit)
    warehouse_dir = args.warehouse or build_case_warehouse()
    policies = default_policies()

    client: ConverseClient | None = None
    if mode in ("live", "record"):
        estimate_warehouse = Warehouse(warehouse_dir)
        try:
            estimate = estimate_cost(
                approach, spec, cases, args.repeats, estimate_warehouse, policies, args.replay_dir
            )
        finally:
            estimate_warehouse.close()
        if args.estimate:
            print(
                f"Estimated cost: ${estimate.total_usd:.2f} for {len(cases)} cases "
                f"x {args.repeats} ({estimate.basis})"
            )
            return 0
        confirm(estimate, args.max_usd, args.yes)
        client = make_bedrock_client(settings)
    guardrail_client: ApplyGuardrailClient | None = None
    if guardrails == "bedrock":
        from pa_agent.aws import client as aws_client

        guardrail_client = aws_client(settings, "bedrock-runtime")

    started_at = datetime.now(UTC)
    run_id = args.run_id or (f"{started_at:%Y%m%d-%H%M%S}-{approach}-{model or 'none'}-{mode}")
    ctx = RunContext(
        run_id=run_id,
        approach=approach,
        model=model,
        mode=mode,
        settings=settings,
        policies=policies,
        replay_dir=args.replay_dir,
        client=client,
        spec=spec,
        max_usd=args.max_usd,
        max_errors=args.max_errors if mode in ("live", "record") else None,
        resume=args.resume and mode == "record",
        limiter=RateLimiter(args.rpm) if mode in ("live", "record") and args.rpm > 0 else None,
        guardrails=guardrails,
        guardrail_client=guardrail_client,
    )
    results, stopped = run_cases(
        ctx,
        cases,
        warehouse_dir,
        repeats=args.repeats,
        workers=args.workers,
        progress=lambda line: print(line, file=sys.stderr),
        partial=partial_path(args.out, run_id),
    )
    if not results:
        raise SystemExit("no case ran")
    versions: dict[str, str] = {}
    for row in results:
        versions.update(row.prompt_versions)
    meta = RunMeta(
        run_id=run_id,
        approach=approach,
        model=model,
        model_id=spec.model_id if spec else None,
        mode=mode,
        guardrails=guardrails,
        case_set=case_set,
        case_ids=[case.case_id for case in cases],
        repeats=args.repeats,
        git_sha=git_sha(),
        started_at=started_at.isoformat(timespec="seconds"),
        finished_at=datetime.now(UTC).isoformat(timespec="seconds"),
        prompt_versions=dict(sorted(versions.items())),
        total_cost_usd=round(sum(r.cost_usd for r in results), 6),
        total_spend_usd=(
            round(sum(r.spent_usd for r in results), 6)
            if any(r.spend_usd is not None for r in results)
            else None
        ),
        stopped_early=stopped,
    )
    metrics = compute_metrics(results)
    run_dir = write_run(args.out, meta, results, metrics)
    partial_path(args.out, run_id).unlink(missing_ok=True)
    print(headline(meta, metrics))
    print(f"Wrote {run_dir}")
    if stopped:
        print(f"Stopped early: {stopped}", file=sys.stderr)
        return 1
    if args.gates and not all(g.passed for g in check_gates(metrics)):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
