"""The ``record_decision`` guard: the code twin of the AgentCore Policy (Cedar) rule.

In Phase 5 AgentCore Policy checks every ``record_decision`` call at the Gateway. The same
rules run here, in code, so the invariant holds even locally and even if the Cedar policy were
misconfigured. Two independent checks for the one rule that matters most: the agent never
denies, and it never approves on anything less than fully verified, fully met criteria.
"""

from __future__ import annotations

from pa_agent.policies.schema import Outcome
from pa_agent.tools.backend import RecordDecisionArgs

AGENT_OUTCOMES = frozenset(outcome.value for outcome in Outcome)


def record_decision_problems(args: RecordDecisionArgs) -> list[str]:
    """Every reason to refuse this call; empty when it may be recorded."""
    problems: list[str] = []
    if args.decision not in AGENT_OUTCOMES:
        # Project rule: the agent never denies; DENY exists only as a clinician action.
        problems.append(f"the agent may not record {args.decision!r}")
    if args.decision == Outcome.APPROVE:
        if not args.all_criteria_met:
            problems.append("APPROVE requires all_criteria_met")
        if args.unverified_facts:
            problems.append("APPROVE requires zero unverified facts")
        if args.reason_codes:
            problems.append("APPROVE carries no reason codes")
    if args.decision == Outcome.PEND_INFO and not args.reason_codes:
        problems.append("PEND_INFO must name the missing documentation")
    return problems
