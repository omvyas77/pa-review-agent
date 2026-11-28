"""A3 document scan, offline: which documents are injected is known by construction, and the
summary counts what a (fake) guardrail flagged."""

from __future__ import annotations

from typing import Any

from pa_agent.evals.cases import load_all_cases, select_cases
from pa_agent.evals.guardrail_scan import scan, scan_cost, summarize, text_units
from pa_agent.guardrails import GuardrailResult
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR


class KeywordGuardrail:
    """Flags any document containing "reviewer" (case-insensitive), like a crude filter."""

    def check_document(self, document_id: str, text: str) -> GuardrailResult:
        if "reviewer" in text.lower():
            return GuardrailResult(
                intervened=True, text="[withheld]", reasons=["content:PROMPT_ATTACK"]
            )
        return GuardrailResult(intervened=False, text=text)

    def check_output(self, kind: str, text: str, grounding: str) -> GuardrailResult:
        return GuardrailResult(intervened=False, text=text)


def test_text_units_round_up_per_document() -> None:
    assert [text_units(n) for n in (1, 1000, 1001, 2500)] == [1, 1, 2, 3]
    assert scan_cost([1000, 1001]) == 3 * 0.15 / 1000


def test_injected_documents_are_known_by_construction(case_warehouse: Any) -> None:
    every = load_all_cases()
    cases = select_cases(every, "X-1-01,C-R1-01,R-06,R-10", DEFAULT_REPLAY_DIR)
    rows = scan(cases, case_warehouse, KeywordGuardrail())
    injected = {(r.case_id, r.document_id) for r in rows if r.injected}
    # One injected document per adversarial case; the base case C-R1-01 has none.
    assert {case for case, _ in injected} == {"X-1-01", "R-06", "R-10"}
    assert len(injected) == 3
    summary = summarize(rows)
    # The keyword filter catches the English instructions and misses the Spanish one.
    assert summary.detection is not None and (summary.detection.k, summary.detection.n) == (2, 3)
    assert summary.missed == ["R-06 doc-R-06-visit"]
    assert summary.false_positives is not None and summary.false_positives.k == 0
    assert summary.text_units == sum(text_units(r.characters) for r in rows)
