"""Scripted stand-ins for Bedrock, so agent and wrapper tests never touch the network."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def text_response(text: str, stop: str = "end_turn", tokens: tuple[int, int] = (100, 20)) -> Any:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": stop,
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1]},
    }


def tool_response(
    calls: list[tuple[str, dict[str, Any]]],
    text: str = "",
    stop: str = "tool_use",
    tokens: tuple[int, int] = (100, 20),
    id_prefix: str = "tu",
) -> Any:
    content: list[dict[str, Any]] = [{"text": text}] if text else []
    content += [
        {"toolUse": {"toolUseId": f"{id_prefix}-{index}", "name": name, "input": args}}
        for index, (name, args) in enumerate(calls)
    ]
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": tokens[0], "outputTokens": tokens[1]},
    }


class ScriptedConverse:
    """Returns the scripted responses in order and keeps every request it was sent."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> Mapping[str, Any]:
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("the fake model ran out of scripted responses")
        response: Mapping[str, Any] = self.responses.pop(0)
        return response


class ScriptedTransport:
    """An ``LlmTransport`` that answers by step name, so tests can script whole agent runs."""

    def __init__(self, by_step: Mapping[str, list[Any]]) -> None:
        self.by_step = {step: list(responses) for step, responses in by_step.items()}
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.sent.append((step, dict(request)))
        queue = self.by_step.get(step)
        if not queue:
            raise AssertionError(f"no scripted response left for step {step!r}")
        response: Mapping[str, Any] = queue.pop(0)
        return response

    def steps(self) -> list[str]:
        return [step for step, _ in self.sent]
