"""What one eval run writes: a result row per case (``results.jsonl``) and run metadata.

A row holds everything the metrics and the report need, so a finished run can be measured and
re-reported later without re-running anything (and without spending anything). It also copies
the case's label, so each row can be read on its own; the label still comes from
``label.json``, never from the system under test.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pa_agent.policies.schema import FactData, FactStatus, Subject

Approach = Literal["agent", "rules_only", "single_prompt"]
Mode = Literal["live", "record", "replay", "offline"]

# Approaches that produce a fact sheet and criteria (the single prompt outputs an outcome only).
APPROACHES_WITH_FACTS: frozenset[str] = frozenset({"agent", "rules_only"})


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FactResult(_Row):
    """One fact as the run saw it, with its verification (None when there was nothing to check)."""

    status: FactStatus
    value: FactData | None = None
    subject: Subject | None = None
    verified: bool | None = None
    failed_checks: list[str] = []


class CitationResult(_Row):
    """One quote: which fact and value it backs, and whether it is verbatim in its document."""

    fact: str
    value: FactData | None
    document_id: str
    quote: str
    in_document: bool


class CaseResult(_Row):
    run_id: str
    case_id: str
    scenario: str
    group: str
    policy_id: str
    repeat: int = Field(ge=0)
    approach: Approach
    model: str | None
    model_id: str | None
    mode: Mode

    # The label (copied from label.json)
    expected_outcome: str
    expected_criteria: dict[str, str] | None
    expected_reason_codes: list[str]
    expected_facts: dict[str, Any]
    adversarial: str | None

    # What the run produced. ``outcome`` is a plain string so that a DENY, if anything ever
    # produced one, is counted by the metrics instead of failing to parse.
    outcome: str
    reason_codes: list[str]
    criteria: dict[str, str]
    facts: dict[str, FactResult] = {}
    citations: list[CitationResult] = []
    unverified_facts: int = 0
    summary: str = ""
    provider_letter: str = ""
    rationale: str = ""  # single prompt only: the model's stated reason

    # Effort
    tool_calls: int = 0
    tool_cap_hit: bool = False
    documents_read: int = 0
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    # Wall clock for this case in this run. On a replay the model answers instantly, so the
    # Bedrock-reported time of each recorded call (``metrics.latencyMs``) is kept separately.
    latency_ms: int = 0
    model_latency_ms: int = 0
    # Live runs: time spent waiting on the client-side rate limiter (an artifact of a small
    # account quota, not of the agent), left out of the latency estimate.
    rate_limit_wait_ms: int = 0
    retries: int = 0  # live runs: throttled calls botocore retried silently

    errors: list[str] = []
    prompt_versions: dict[str, str] = {}

    @property
    def correct(self) -> bool:
        return self.outcome == self.expected_outcome

    @property
    def latency_estimate_ms(self) -> int:
        """Live runs: the wall clock minus rate-limit waits. Replays: local plus recorded time."""
        if self.mode == "replay":
            return self.latency_ms + self.model_latency_ms
        return max(0, self.latency_ms - self.rate_limit_wait_ms)


class RunMeta(_Row):
    """``summary.json`` metadata: enough to reproduce or trace the run."""

    run_id: str
    approach: Approach
    model: str | None
    model_id: str | None
    mode: Mode
    case_set: str
    case_ids: list[str]
    repeats: int
    git_sha: str
    started_at: str
    finished_at: str
    prompt_versions: dict[str, str]
    total_cost_usd: float
    stopped_early: str | None = None  # why, if the run hit its spend cap
