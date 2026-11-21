"""A thin wrapper over the Amazon Bedrock Converse API.

Phase 2 needs plain text completions (the case generator writes clinical notes). Phase 3 will
add tool use, structured output and prompt caching on top of the same class.

Design choices:

* **The client is injected.** Business code never creates a boto3 client; tests pass a fake
  with a ``converse`` method, so unit tests never touch the network.
* **``max_tokens`` is required** on every call (CLAUDE.md): no call can run away on cost.
* **Retries live in botocore**, configured in ``make_bedrock_client``: "adaptive" retry mode
  backs off exponentially with jitter on throttling, 5xx errors and timeouts, and also slows
  the client down after a throttle (a client-side rate limiter), which a new account with a
  low requests-per-minute quota needs. A second retry layer on top would multiply attempts.
  Throttled calls are not billed. Errors that retrying can't fix (access denied, a bad
  model id) propagate to the caller unchanged.
* **Cost is computed per call** from ``config/models.yaml`` prices, so every log line and
  eval row carries dollars, not just tokens.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pa_agent.config import ModelSpec, Settings


class ConverseClient(Protocol):
    """The one boto3 ``bedrock-runtime`` method this module uses."""

    def converse(self, **kwargs: Any) -> Mapping[str, Any]: ...


class Usage(BaseModel):
    """Tokens, dollars and time for one model call (SPEC section 5, ``usage``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str
    model_id: str
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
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


def call_cost(
    spec: ModelSpec, tokens_in: int, tokens_out: int, cache_read_tokens: int = 0
) -> float:
    """USD for one call: tokens times the per-million prices in ``config/models.yaml``.

    Cached input tokens are billed at ``cache_read`` (SPEC section 1); they are reported
    separately from ``tokens_in`` by Bedrock.
    """
    cache_price = spec.cache_read if spec.cache_read is not None else spec.input
    return (
        tokens_in * spec.input + tokens_out * spec.output + cache_read_tokens * cache_price
    ) / 1_000_000


class BedrockChat:
    """Text completions through Converse for one model alias."""

    def __init__(
        self,
        client: ConverseClient,
        spec: ModelSpec,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._client = client
        self.spec = spec
        self._clock = clock

    @property
    def model_id(self) -> str:
        return self.spec.model_id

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
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        started = self._clock()
        response = self._client.converse(
            modelId=self.spec.model_id,
            system=[{"text": system}],
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
        )
        latency_ms = int((self._clock() - started) * 1000)

        blocks = response["output"]["message"]["content"]
        text = "".join(block["text"] for block in blocks if "text" in block)
        usage = response.get("usage", {})
        tokens_in = int(usage.get("inputTokens", 0))
        tokens_out = int(usage.get("outputTokens", 0))
        cached = int(usage.get("cacheReadInputTokens", 0))
        return ChatResult(
            text=text,
            stop_reason=str(response.get("stopReason", "")),
            usage=Usage(
                step=step,
                model_id=self.spec.model_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cache_read_tokens=cached,
                cost_usd=call_cost(self.spec, tokens_in, tokens_out, cached),
                latency_ms=latency_ms,
            ),
        )


def make_bedrock_client(settings: Settings) -> ConverseClient:
    """A ``bedrock-runtime`` client for local runs (profile and region from settings).

    Imported lazily so that importing this module never needs AWS configuration.
    """
    import boto3
    from botocore.config import Config

    config = Config(
        retries={"mode": "adaptive", "total_max_attempts": 10},
        connect_timeout=5,
        read_timeout=90,
    )
    session = boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
    client: ConverseClient = session.client("bedrock-runtime", config=config)
    return client
