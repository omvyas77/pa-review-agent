"""The Converse wrapper: requests it builds, usage and cost, structured output with repair."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from pa_agent.config import ModelSpec, load_models
from pa_agent.llm.bedrock import (
    CACHE_POINT,
    BedrockChat,
    StructuredOutputError,
    ToolSpec,
    call_cost,
    tool_result_block,
    tool_result_message,
    user_text,
)
from tests.llm_fakes import ScriptedConverse, ScriptedTransport, text_response, tool_response


def haiku() -> ModelSpec:
    return load_models().models["haiku"]


def nova() -> ModelSpec:
    return load_models().models["nova-pro"]


TOOL = ToolSpec(
    name="record_answer",
    description="Record the answer.",
    input_schema={
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
    },
)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int


def parse_answer(raw: dict[str, Any]) -> Answer:
    return Answer.model_validate(raw)


def test_cache_writes_and_reads_have_their_own_prices() -> None:
    spec = haiku()
    assert spec.cache_write == pytest.approx(1.25 * spec.input)
    assert call_cost(spec, 0, 0, cache_write_tokens=1_000_000) == pytest.approx(1.25)
    assert call_cost(spec, 0, 0, cache_read_tokens=1_000_000) == pytest.approx(0.10)
    # A model without cache prices bills cached tokens as plain input.
    assert call_cost(nova(), 0, 0, cache_write_tokens=1_000_000) == pytest.approx(0.80)


def test_converse_reports_tool_calls_usage_and_cost() -> None:
    response = tool_response([("list_documents", {"patient_id": "p1"})], text="Looking.")
    response["usage"].update({"cacheReadInputTokens": 3000, "cacheWriteInputTokens": 500})
    client = ScriptedConverse([response])
    ticks = iter([1.0, 1.5])
    chat = BedrockChat(client, haiku(), clock=lambda: next(ticks))
    turn = chat.converse(system="s", messages=[user_text("go")], max_tokens=100, step="loop")
    assert turn.text == "Looking."
    assert [(c.name, c.input) for c in turn.tool_calls] == [
        ("list_documents", {"patient_id": "p1"})
    ]
    assert turn.usage.latency_ms == 500
    assert turn.usage.cache_read_tokens == 3000 and turn.usage.cache_write_tokens == 500
    assert turn.usage.cost_usd == pytest.approx(call_cost(haiku(), 100, 20, 3000, 500))
    assert turn.message["role"] == "assistant"


def test_tools_and_forced_tool_choice_are_sent() -> None:
    client = ScriptedConverse([tool_response([("record_answer", {"n": 1})])])
    BedrockChat(client, haiku()).converse(
        system="s",
        messages=[user_text("go")],
        max_tokens=10,
        step="x",
        tools=[TOOL],
        force_tool="record_answer",
    )
    config = client.calls[0]["toolConfig"]
    assert config["tools"][0]["toolSpec"]["name"] == "record_answer"
    assert config["tools"][0]["toolSpec"]["inputSchema"] == {"json": TOOL.input_schema}
    assert config["toolChoice"] == {"tool": {"name": "record_answer"}}


def test_cache_points_go_on_the_request_only_and_only_for_cacheable_models() -> None:
    history = [user_text("first"), {"role": "assistant", "content": [{"text": "ok"}]}]
    history.append(user_text("second"))
    client = ScriptedConverse([text_response("a"), text_response("b")])
    BedrockChat(client, haiku()).converse(
        system="s", messages=history, max_tokens=10, step="x", cache=True
    )
    sent = client.calls[0]
    assert sent["system"] == [{"text": "s"}, CACHE_POINT]
    assert sent["messages"][-1]["content"][-1] == CACHE_POINT
    assert history[-1] == user_text("second")  # the caller's history is untouched

    BedrockChat(client, nova()).converse(
        system="s", messages=history, max_tokens=10, step="x", cache=True
    )
    assert client.calls[1]["system"] == [{"text": "s"}]


def test_requests_need_max_tokens_and_a_message() -> None:
    chat = BedrockChat(ScriptedConverse([]), haiku())
    with pytest.raises(ValueError, match="max_tokens"):
        chat.converse(system="s", messages=[user_text("x")], max_tokens=0, step="x")
    with pytest.raises(ValueError, match="message"):
        chat.converse(system="s", messages=[], max_tokens=5, step="x")


def test_a_transport_receives_the_step_name() -> None:
    transport = ScriptedTransport({"explain": [text_response("done")]})
    result = BedrockChat(transport, haiku()).complete(
        system="s", prompt="p", max_tokens=5, step="explain"
    )
    assert result.text == "done"
    assert transport.steps() == ["explain"]


def test_structured_returns_the_parsed_tool_input() -> None:
    client = ScriptedConverse([tool_response([("record_answer", {"n": 7})])])
    result = BedrockChat(client, haiku()).structured(
        system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
    )
    assert result.value == Answer(n=7)
    assert [u.step for u in result.usage] == ["extract"]


def test_structured_repairs_once_with_the_validation_error() -> None:
    client = ScriptedConverse(
        [
            tool_response([("record_answer", {"n": "seven"})], id_prefix="a"),
            tool_response([("record_answer", {"n": 7})], id_prefix="b"),
        ]
    )
    result = BedrockChat(client, haiku()).structured(
        system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
    )
    assert result.value.n == 7
    assert [u.step for u in result.usage] == ["extract", "extract-repair"]
    feedback = client.calls[1]["messages"][-1]["content"][0]["toolResult"]
    assert feedback["toolUseId"] == "a-0" and feedback["status"] == "error"
    assert "Invalid input" in feedback["content"][0]["json"]["error"]


def test_a_repair_answers_every_call_of_a_split_answer() -> None:
    """Nova Pro split one forced answer into several calls (2026-11-28); Bedrock rejects a
    next turn that leaves any of them unanswered, so the repair answers all of them."""
    client = ScriptedConverse(
        [
            tool_response(
                [("record_answer", {"n": "seven"}), ("record_answer", {"n": 7})], id_prefix="a"
            ),
            tool_response([("record_answer", {"n": 7})], id_prefix="b"),
        ]
    )
    result = BedrockChat(client, nova()).structured(
        system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
    )
    assert result.value.n == 7
    blocks = [b["toolResult"] for b in client.calls[1]["messages"][-1]["content"]]
    assert [b["toolUseId"] for b in blocks] == ["a-0", "a-1"]
    assert "Invalid input" in blocks[0]["content"][0]["json"]["error"]
    assert "exactly one call" in blocks[1]["content"][0]["json"]["error"]


def test_a_single_call_repair_message_is_unchanged() -> None:
    """The recorded replays hash every request: one call must still get exactly one block."""
    client = ScriptedConverse(
        [
            tool_response([("record_answer", {"n": "seven"})], id_prefix="a"),
            tool_response([("record_answer", {"n": 7})], id_prefix="b"),
        ]
    )
    BedrockChat(client, haiku()).structured(
        system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
    )
    feedback = client.calls[1]["messages"][-1]
    payload = feedback["content"][0]["toolResult"]["content"][0]["json"]
    assert feedback == tool_result_message("a-0", payload, error=True)


def test_structured_gives_up_after_one_repair() -> None:
    bad = tool_response([("record_answer", {"n": "x"})])
    client = ScriptedConverse([bad, bad])
    with pytest.raises(StructuredOutputError, match="after repair"):
        BedrockChat(client, haiku()).structured(
            system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
        )


def test_structured_treats_truncation_and_a_missing_call_as_failures() -> None:
    truncated = tool_response([("record_answer", {"n": 1})], stop="max_tokens")
    client = ScriptedConverse([truncated, text_response("I refuse")])
    with pytest.raises(StructuredOutputError, match="no call to record_answer"):
        BedrockChat(client, haiku()).structured(
            system="s", prompt="p", tool=TOOL, parse=parse_answer, max_tokens=50, step="extract"
        )
    first_feedback = client.calls[1]["messages"][-1]["content"][0]["toolResult"]
    assert "cut off" in first_feedback["content"][0]["json"]["error"]


def test_tool_result_blocks_carry_json_or_text() -> None:
    assert tool_result_block("t", {"a": 1}) == {
        "toolResult": {"toolUseId": "t", "content": [{"json": {"a": 1}}]}
    }
    assert tool_result_block("t", "oops", error=True)["toolResult"]["status"] == "error"
    assert tool_result_block("t", "oops")["toolResult"]["content"] == [{"text": "oops"}]
