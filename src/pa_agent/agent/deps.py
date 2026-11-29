"""Everything the agent's nodes depend on, injected in one place.

Swapping a local implementation for an AWS one (Phase 5) or a fake (tests) means building a
different ``AgentDeps``; no node changes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from pa_agent.config import Settings
from pa_agent.guardrails import GuardrailClient
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.policies.loader import PolicySet
from pa_agent.retrieval import PolicyRetriever
from pa_agent.tools.backend import ToolBackend

# Output budgets per call (project rule: every model call sets max_tokens).
EVIDENCE_MAX_TOKENS = 1024
EXTRACT_MAX_TOKENS = 3000
SUMMARY_MAX_TOKENS = 500
LETTER_MAX_TOKENS = 400


class AgentTimeout(RuntimeError):
    """The whole run took longer than ``PA_AGENT_TIMEOUT_S`` (SPEC section 12)."""


@dataclass
class AgentDeps:
    chat: BedrockChat
    backend: ToolBackend
    retriever: PolicyRetriever
    guardrails: GuardrailClient
    policies: PolicySet
    settings: Settings
    clock: Callable[[], float] = field(default=time.monotonic)

    def check_deadline(self, started_at: float) -> None:
        elapsed = self.clock() - started_at
        if elapsed > self.settings.pa_agent_timeout_s:
            raise AgentTimeout(
                f"run exceeded {self.settings.pa_agent_timeout_s}s ({elapsed:.1f}s elapsed)"
            )
