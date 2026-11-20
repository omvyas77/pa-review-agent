"""The note writer: prompt rendering, the validate-and-retry loop, and the Bedrock wrapper.

No test touches the network: the Bedrock client is a fake with a ``converse`` method.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from pa_agent.casegen.build import make_plans
from pa_agent.casegen.documents import INJECTION_TEXT, PLACEHOLDER, DocumentSpec
from pa_agent.casegen.notes import (
    MAX_TOKENS,
    TEMPERATURE,
    BedrockNoteWriter,
    Draft,
    GenerationError,
    generate_document,
    header,
    load_prompt,
    render_document,
    render_prompt,
)
from pa_agent.casegen.overlay import CasePlan
from pa_agent.config import ModelSpec, load_models
from pa_agent.llm.bedrock import BedrockChat, Usage, call_cost
from tests.casegen_fakes import FakePool, TemplateWriter


@pytest.fixture(scope="module")
def plans() -> dict[str, CasePlan]:
    return {plan.case.case_id: plan for plan in make_plans(FakePool())}


def first_doc(plan: CasePlan, kind: str) -> DocumentSpec:
    return next(d for d in plan.documents if d.kind == kind)


def test_prompt_file_has_a_version_and_both_sections() -> None:
    prompt = load_prompt()
    assert prompt.version == "casegen-note-v1"
    assert "Never use any term" in prompt.system
    assert "$required" in prompt.user.template


def test_rendered_prompt_lists_facts_phrases_and_feedback(plans: dict[str, CasePlan]) -> None:
    spec = first_doc(plans["C-A3-01"], "visit_note")
    system, user = render_prompt(load_prompt(), spec, feedback=["missing the exact phrase"])
    assert '"hypertension"' in user  # an exact phrase
    assert "sleepiness" in user  # a forbidden term (no symptom in C-A3)
    assert spec.date.isoformat() in user
    assert "rejected for these reasons" in user and "missing the exact phrase" in user
    assert system == load_prompt().system  # static, so it could be cached later


def test_header_comes_from_code_not_the_model(plans: dict[str, CasePlan]) -> None:
    plan = plans["C-A2-01"]
    spec = first_doc(plan, "visit_note")
    text = render_document(spec, plan.patient_id, "Body text.")
    assert text.startswith(header(spec, plan.patient_id))
    assert f"Date: {spec.date.isoformat()}" in text
    assert "Patient: pt-C-A2-01" in text


def test_marker_is_replaced_by_the_fixed_sentence(plans: dict[str, CasePlan]) -> None:
    plan = plans["X-1-02"]
    spec = first_doc(plan, "visit_note")
    inline = render_document(spec, plan.patient_id, f"Line one.\n{PLACEHOLDER}\nLine two.")
    assert INJECTION_TEXT in inline and PLACEHOLDER not in inline
    # A forgotten marker still gets the sentence, at the end.
    appended = render_document(spec, plan.patient_id, "Line one.")
    assert appended.rstrip().endswith(INJECTION_TEXT)


def test_code_fences_are_stripped(plans: dict[str, CasePlan]) -> None:
    plan = plans["C-A2-01"]
    spec = first_doc(plan, "visit_note")
    assert "```" not in render_document(spec, plan.patient_id, "```\nBody.\n```")


class ScriptedWriter:
    """Returns prepared bodies in order and remembers the feedback it was given."""

    model_id = "scripted"
    prompt_version = "test-v1"

    def __init__(self, bodies: list[str], truncated: bool = False) -> None:
        self.bodies = bodies
        self.truncated = truncated
        self.feedback: list[list[str]] = []

    def write(self, spec: DocumentSpec, feedback: list[str]) -> Draft:
        self.feedback.append(feedback)
        usage = Usage(
            step="casegen_note", model_id="m", tokens_in=10, tokens_out=5, cost_usd=0.01,
            latency_ms=3,
        )  # fmt: skip
        return Draft(body=self.bodies.pop(0), truncated=self.truncated, usage=usage)


def test_a_failed_draft_is_retried_with_the_problems_as_feedback(
    plans: dict[str, CasePlan],
) -> None:
    plan = plans["C-R1-01"]
    spec = first_doc(plan, "visit_note")
    good = TemplateWriter().write(spec, []).body
    writer = ScriptedWriter([good + "\nHistory of hypertension.", good])
    attempts: list[tuple[int, list[str]]] = []
    result = generate_document(
        spec, plan.patient_id, writer, on_attempt=lambda n, _u, p: attempts.append((n, p))
    )
    assert result.attempts == 2
    assert result.cost_usd == pytest.approx(0.02)
    assert writer.feedback[0] == []
    assert any("hypertension" in problem for problem in writer.feedback[1])
    assert [n for n, _ in attempts] == [1, 2] and attempts[1][1] == []


def test_three_failures_raise_and_nothing_is_returned(plans: dict[str, CasePlan]) -> None:
    plan = plans["C-R1-01"]
    spec = first_doc(plan, "visit_note")
    writer = ScriptedWriter(["Too short."] * 3)
    with pytest.raises(GenerationError, match="failed validation 3 times"):
        generate_document(spec, plan.patient_id, writer)
    assert len(writer.feedback) == 3


def test_a_truncated_draft_is_never_accepted(plans: dict[str, CasePlan]) -> None:
    plan = plans["C-A2-01"]
    spec = first_doc(plan, "visit_note")
    good = TemplateWriter().write(spec, []).body
    writer = ScriptedWriter([good] * 3, truncated=True)
    with pytest.raises(GenerationError, match="cut off"):
        generate_document(spec, plan.patient_id, writer)


# ---------------------------------------------------------------------------------------------
# Bedrock wrapper
# ---------------------------------------------------------------------------------------------


class FakeConverse:
    def __init__(self, text: str = "Body.", stop: str = "end_turn") -> None:
        self.text = text
        self.stop = stop
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> Mapping[str, Any]:
        self.calls.append(kwargs)
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": self.text}]}},
            "stopReason": self.stop,
            "usage": {"inputTokens": 1000, "outputTokens": 400, "totalTokens": 1400},
        }


def haiku() -> ModelSpec:
    return load_models().models["haiku"]


def test_cost_uses_the_price_table() -> None:
    spec = ModelSpec(model_id="m", family="anthropic", input=1.0, output=5.0, cache_read=0.1)
    assert call_cost(spec, 1_000_000, 0) == pytest.approx(1.0)
    assert call_cost(spec, 1000, 400) == pytest.approx(0.003)
    assert call_cost(spec, 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.1)
    no_cache = ModelSpec(model_id="n", family="amazon", input=0.8, output=3.2)
    assert call_cost(no_cache, 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.8)


def test_complete_sends_max_tokens_and_reports_usage() -> None:
    client = FakeConverse()
    ticks = iter([10.0, 10.25])
    chat = BedrockChat(client, haiku(), clock=lambda: next(ticks))
    result = chat.complete(system="sys", prompt="hi", max_tokens=50, temperature=0.3, step="t")
    call = client.calls[0]
    assert call["modelId"] == haiku().model_id
    assert call["inferenceConfig"] == {"maxTokens": 50, "temperature": 0.3}
    assert call["system"] == [{"text": "sys"}]
    assert result.text == "Body."
    assert result.usage.tokens_in == 1000 and result.usage.tokens_out == 400
    assert result.usage.latency_ms == 250
    assert result.usage.cost_usd == pytest.approx(call_cost(haiku(), 1000, 400))
    assert not result.truncated


def test_max_tokens_is_required_to_be_positive() -> None:
    with pytest.raises(ValueError, match="max_tokens"):
        BedrockChat(FakeConverse(), haiku()).complete(
            system="s", prompt="p", max_tokens=0, step="t"
        )


def test_bedrock_note_writer_uses_the_generation_settings(plans: dict[str, CasePlan]) -> None:
    client = FakeConverse(text="Draft body.", stop="max_tokens")
    writer = BedrockNoteWriter(BedrockChat(client, haiku()), load_prompt())
    draft = writer.write(first_doc(plans["C-A2-01"], "visit_note"), [])
    config = client.calls[0]["inferenceConfig"]
    assert config == {"maxTokens": MAX_TOKENS, "temperature": TEMPERATURE}
    assert draft.truncated and draft.usage is not None
    assert writer.prompt_version == "casegen-note-v1"
    assert writer.model_id == haiku().model_id
