"""A thin wrapper over the Amazon Bedrock Converse API.

Three ways to call a model, all through one ``converse`` request builder:

* ``complete``: one prompt in, text out (the Phase 2 case generator).
* ``converse``: a full turn with optional tools. The agent's evidence loop calls it repeatedly,
  appending the model's tool calls and the tool results to ``messages`` itself.
* ``structured``: forces the model to call one tool whose input schema is the output format,
  validates that input in code, and allows exactly one repair attempt. This is how the fact
  sheet comes back as typed data instead of free text.

Design choices:

* **The transport is injected.** Business code never creates a boto3 client. ``BedrockChat``
  accepts either a boto3 ``bedrock-runtime`` client (anything with ``converse``) or an
  ``LlmTransport`` (anything with ``send(step, request)``), which is what the record and replay
  layer in ``llm.replay`` implements. Unit tests pass fakes, so they never touch the network.
* **``max_tokens`` is required** on every call (a project rule): no call can run away on cost.
* **Retries live in botocore**, configured in ``make_bedrock_client``: "adaptive" retry mode
  backs off exponentially with jitter on throttling, 5xx errors and timeouts, and slows the
  client down after a throttle. A second retry layer (tenacity) would multiply attempts; the
  owner approved this on 2026-11-21. Errors that retrying can't fix propagate unchanged.
* **Cost is computed per call** from ``config/models.yaml`` prices, including prompt-cache
  reads (90% cheaper) and writes (25% dearer), so every trace line carries dollars.
* **Prompt caching** is opt-in per call (``cache=True``) and only for models with a cache price.
  One cache point goes after the system prompt (static instructions and policy text) and one at
  the end of the latest message, so the next turn of a tool loop reads the whole conversation
  so far from cache. Content shorter than the model's minimum (4,096 tokens for Claude Haiku
  4.5) is silently not cached and costs nothing extra.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from pa_agent.config import ModelSpec, Settings

# A Converse API message in its wire format: {"role": "user"|"assistant", "content": [blocks]}.
# Kept as plain JSON because it is sent to Bedrock and written to replay files as is.
Message = dict[str, Any]

CACHE_POINT: dict[str, Any] = {"cachePoint": {"type": "default"}}


class ConverseClient(Protocol):
    """The one boto3 ``bedrock-runtime`` method this module uses."""

    def converse(self, **kwargs: Any) -> Mapping[str, Any]: ...


@runtime_checkable
class LlmTransport(Protocol):
    """Sends one Converse request for a named step. Record and replay implement this."""

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]: ...


class Usage(BaseModel):
    """Tokens, dollars and time for one model call (SPEC section 5, ``usage``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    model_id: str
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(ge=0)
    latency_ms: int = Field(ge=0)


class ChatResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    stop_reason: str
    usage: Usage

    @property
    def truncated(self) -> bool:
        """The model hit ``max_tokens`` before finishing."""
        return self.stop_reason == "max_tokens"


class ToolSpec(BaseModel):
    """A tool the model may call: a name, a description and a JSON Schema for its input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str
    input_schema: dict[str, Any]

    def to_bedrock(self) -> dict[str, Any]:
        return {
            "toolSpec": {
                "name": self.name,
                "description": self.description,
                "inputSchema": {"json": self.input_schema},
            }
        }


class ToolCall(BaseModel):
    """One tool call requested by the model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_use_id: str
    name: str
    input: dict[str, Any]


class TurnResult(BaseModel):
    """One model turn: its text, the tools it asked for, and the raw message for the history."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    message: Message
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    usage: Usage

    @property
    def truncated(self) -> bool:
        return self.stop_reason == "max_tokens"


class StructuredOutputError(RuntimeError):
    """The model did not produce valid structured output, even after one repair attempt."""


@dataclass(frozen=True)
class Structured[T]:
    """A validated structured result plus the usage of every call it took (1 or 2)."""

    value: T
    usage: list[Usage]


def call_cost(
    spec: ModelSpec,
    tokens_in: int,
    tokens_out: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """USD for one call: tokens times the per-million prices in ``config/models.yaml``.

    Bedrock reports cache reads and writes separately from ``inputTokens``, so each is billed
    at its own price. A model without cache prices falls back to the plain input price.
    """
    read_price = spec.cache_read if spec.cache_read is not None else spec.input
    write_price = spec.cache_write if spec.cache_write is not None else spec.input
    return (
        tokens_in * spec.input
        + tokens_out * spec.output
        + cache_read_tokens * read_price
        + cache_write_tokens * write_price
    ) / 1_000_000


class _DirectTransport:
    """Adapts a boto3 client to ``LlmTransport``; the step name is not sent to Bedrock."""

    def __init__(self, client: ConverseClient) -> None:
        self._client = client

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._client.converse(**request)


class BedrockChat:
    """Converse calls for one model alias, with usage and cost on every result."""

    def __init__(
        self,
        client: ConverseClient | LlmTransport,
        spec: ModelSpec,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._transport: LlmTransport = (
            client if isinstance(client, LlmTransport) else _DirectTransport(client)
        )
        self.spec = spec
        self._clock = clock

    @property
    def model_id(self) -> str:
        return self.spec.model_id

    @property
    def supports_cache(self) -> bool:
        return self.spec.cache_read is not None

    # -----------------------------------------------------------------------------------------
    # Public calls
    # -----------------------------------------------------------------------------------------

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        max_tokens: int,
        temperature: float = 0.0,
        step: str,
    ) -> ChatResult:
        """One user turn in, the model's text out, with usage and cost."""
        turn = self.converse(
            system=system,
            messages=[user_text(prompt)],
            max_tokens=max_tokens,
            temperature=temperature,
            step=step,
        )
        return ChatResult(text=turn.text, stop_reason=turn.stop_reason, usage=turn.usage)

    def converse(
        self,
        *,
        system: str,
        messages: Sequence[Message],
        max_tokens: int,
        step: str,
        tools: Sequence[ToolSpec] = (),
        force_tool: str | None = None,
        temperature: float = 0.0,
        cache: bool = False,
    ) -> TurnResult:
        """One model turn. ``messages`` is not modified; the caller appends ``result.message``."""
        request = self._request(
            system=system,
            messages=messages,
            max_tokens=max_tokens,
            tools=tools,
            force_tool=force_tool,
            temperature=temperature,
            cache=cache and self.supports_cache,
        )
        started = self._clock()
        response = self._transport.send(step, request)
        latency_ms = int((self._clock() - started) * 1000)
        return self._turn(response, step, latency_ms)

    def structured[T](
        self,
        *,
        system: str,
        prompt: str,
        tool: ToolSpec,
        parse: Callable[[dict[str, Any]], T],
        max_tokens: int,
        step: str,
        cache: bool = False,
    ) -> Structured[T]:
        """Force a call to ``tool``, validate its input with ``parse``, repair once if needed.

        ``parse`` raises ``ValueError`` (Pydantic's ``ValidationError`` is one) to reject an
        input. The error text goes back to the model as a failed tool result, so the repair
        attempt knows exactly what to fix. A second failure raises ``StructuredOutputError``:
        the caller must not guess.
        """
        messages: list[Message] = [user_text(prompt)]
        usage: list[Usage] = []
        problem = ""
        for attempt in (1, 2):
            turn = self.converse(
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                step=step if attempt == 1 else f"{step}-repair",
                tools=[tool],
                force_tool=tool.name,
                cache=cache,
            )
            usage.append(turn.usage)
            call = next((c for c in turn.tool_calls if c.name == tool.name), None)
            if call is None:
                problem = f"no call to {tool.name} (stop reason {turn.stop_reason})"
                feedback: Message = user_text(f"Call the {tool.name} tool. Problem: {problem}")
            elif turn.truncated:
                problem = "the output was cut off at max_tokens"
                feedback = _answer_every_call(turn, call, {"error": problem})
            else:
                try:
                    return Structured(value=parse(call.input), usage=usage)
                except ValueError as error:
                    problem = str(error)
                feedback = _answer_every_call(
                    turn,
                    call,
                    {"error": f"Invalid input: {problem}. Call {tool.name} again, corrected."},
                )
            messages = [*messages, turn.message, feedback]
        raise StructuredOutputError(f"{step}: no valid {tool.name} output after repair: {problem}")

    # -----------------------------------------------------------------------------------------
    # Request and response plumbing
    # -----------------------------------------------------------------------------------------

    def _request(
        self,
        *,
        system: str,
        messages: Sequence[Message],
        max_tokens: int,
        tools: Sequence[ToolSpec],
        force_tool: str | None,
        temperature: float,
        cache: bool,
    ) -> dict[str, Any]:
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        if not messages:
            raise ValueError("at least one message is required")
        system_blocks: list[dict[str, Any]] = [{"text": system}]
        outgoing = list(messages)
        if cache:
            system_blocks.append(CACHE_POINT)
            # Copy the last message: the cache point belongs to this request only. Left in the
            # history, points would pile up past Bedrock's limit of four per request.
            last = copy.deepcopy(outgoing[-1])
            last["content"] = [*last["content"], CACHE_POINT]
            outgoing[-1] = last
        request: dict[str, Any] = {
            "modelId": self.spec.model_id,
            "system": system_blocks,
            "messages": outgoing,
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
        }
        if tools:
            config: dict[str, Any] = {"tools": [tool.to_bedrock() for tool in tools]}
            if force_tool is not None:
                config["toolChoice"] = {"tool": {"name": force_tool}}
            request["toolConfig"] = config
        return request

    def _turn(self, response: Mapping[str, Any], step: str, latency_ms: int) -> TurnResult:
        message: Message = dict(response["output"]["message"])
        blocks = message.get("content", [])
        text = "".join(block["text"] for block in blocks if "text" in block)
        calls = [
            ToolCall(
                tool_use_id=str(block["toolUse"]["toolUseId"]),
                name=str(block["toolUse"]["name"]),
                input=dict(block["toolUse"].get("input") or {}),
            )
            for block in blocks
            if "toolUse" in block
        ]
        usage = response.get("usage", {})
        tokens_in = int(usage.get("inputTokens", 0))
        tokens_out = int(usage.get("outputTokens", 0))
        cache_read = int(usage.get("cacheReadInputTokens", 0))
        cache_write = int(usage.get("cacheWriteInputTokens", 0))
        return TurnResult(
            message=message,
            text=text,
            tool_calls=calls,
            stop_reason=str(response.get("stopReason", "")),
            usage=Usage(
                step=step,
                model_id=self.spec.model_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cost_usd=call_cost(self.spec, tokens_in, tokens_out, cache_read, cache_write),
                latency_ms=latency_ms,
            ),
        )


def user_text(text: str) -> Message:
    return {"role": "user", "content": [{"text": text}]}


def tool_result_block(tool_use_id: str, payload: Any, error: bool = False) -> dict[str, Any]:
    """A ``toolResult`` content block. JSON payloads go in a ``json`` block, strings in ``text``."""
    content = [{"text": payload}] if isinstance(payload, str) else [{"json": payload}]
    block: dict[str, Any] = {"toolUseId": tool_use_id, "content": content}
    if error:
        block["status"] = "error"
    return {"toolResult": block}


def tool_result_message(tool_use_id: str, payload: Any, error: bool = False) -> Message:
    return {"role": "user", "content": [tool_result_block(tool_use_id, payload, error)]}


def _answer_every_call(turn: TurnResult, read: ToolCall, payload: Any) -> Message:
    """The repair message: ``payload`` for the call that was read, a short note for the rest.

    The Converse API needs a ``toolResult`` for every ``toolUse`` of the previous turn. Claude
    makes one call when a tool is forced; Amazon Nova Pro sometimes splits one answer into
    several calls (seen 2026-11-28), and answering only the first made Bedrock reject the
    repair with a ValidationException. With a single call this is exactly the one-block
    message used before, so recorded replays are unchanged.
    """
    blocks = [
        tool_result_block(
            call.tool_use_id,
            payload
            if call.tool_use_id == read.tool_use_id
            else {"error": f"Only the first {read.name} call is read; make exactly one call."},
            error=True,
        )
        for call in turn.tool_calls
    ]
    return {"role": "user", "content": blocks}


def make_bedrock_client(settings: Settings) -> ConverseClient:
    """A ``bedrock-runtime`` client (the local profile if present, else the role's credentials).

    Imported lazily so that importing this module never needs AWS configuration.
    """
    from pa_agent.aws import client as aws_client

    converse: ConverseClient = aws_client(
        settings,
        "bedrock-runtime",
        retries={"mode": "adaptive", "total_max_attempts": 10},
        read_timeout=90,
    )
    return converse
