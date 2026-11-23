"""Runtime settings and the model price table.

Two sources of configuration, kept apart on purpose:

* ``Settings`` reads environment variables (and an optional local ``.env``). These change per
  environment: local laptop, CI, AWS.
* ``config/models.yaml`` holds model ids and token prices. It is checked into git so every eval
  report can be traced to the exact prices used to compute its cost column.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/pa_agent/config.py -> parents[2] is the repository root (works for the editable install).
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODELS_PATH = REPO_ROOT / "config" / "models.yaml"


class Settings(BaseSettings):
    """Environment-driven settings.

    Field names are the lower-case environment variable names (pydantic-settings matches them
    case-insensitively), so ``PA_MAX_TOOL_CALLS=8`` sets ``pa_max_tool_calls``. No prefix is used
    because ``AWS_PROFILE`` and ``AWS_REGION`` are standard AWS variable names.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # AWS. The profile is for local runs only; CI and Lambda use role credentials.
    aws_profile: str = "pa-dev"
    # us-east-2: the account's AWS Organization denies nearly every regional service outside it
    # (owner decision 2026-11-22; see docs/PROGRESS.md). Bedrock prices are the same as us-east-1.
    aws_region: str = "us-east-2"

    # Models: aliases into config/models.yaml, not raw Bedrock ids.
    pa_model_default: str = "haiku"
    # The judge must come from a different model family than the generator, so it does not
    # share the generator's blind spots.
    pa_model_judge: str = "nova-pro"
    pa_llm_mode: Literal["live", "record", "replay"] = "live"

    # Safety and cost limits.
    pa_max_tool_calls: int = Field(default=12, ge=1)
    pa_max_tokens: int = Field(default=2000, ge=1)
    pa_agent_timeout_s: int = Field(default=120, ge=1)

    # Swappable backends: local implementations for tests and laptops, AWS ones when deployed.
    pa_tool_backend: Literal["local", "gateway"] = "local"
    pa_retriever: Literal["local", "bedrock_kb"] = "local"
    pa_guardrails: Literal["noop", "bedrock"] = "noop"

    # Filled in once the AWS stacks exist.
    pa_guardrail_id: str = ""
    pa_guardrail_version: str = ""
    pa_kb_id: str = ""
    pa_data_bucket: str = ""
    # AgentCore Gateway MCP endpoint, used when pa_tool_backend is "gateway" (SPEC section 1).
    pa_gateway_url: str = ""

    # State and API.
    pa_table_cases: str = "pa_cases"
    pa_table_audit: str = "pa_audit"
    pa_daily_case_cap: int = Field(default=200, ge=0)

    # Phase 6 (SPEC section 1): the API, the runner and the console.
    pa_table_counters: str = "pa_counters"
    pa_daily_question_cap: int = Field(default=200, ge=0)
    # The shared secret: deployed, its Secrets Manager id; locally (`make api`), the value.
    pa_api_secret_id: str = ""
    pa_api_secret: str = ""
    pa_runner_function: str = ""  # the runner Lambda the API invokes asynchronously
    pa_tools_function: str = ""  # the tools Lambda, read by the API for the document viewer
    pa_runtime_arn: str = ""  # the AgentCore Runtime the runner invokes


class ModelSpec(BaseModel):
    """One chat model: its Bedrock id and USD prices per million tokens."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: str
    family: Literal["anthropic", "amazon"]
    input: float = Field(ge=0)
    output: float = Field(ge=0)
    # Prices for prompt-cache reads and writes; None when the model has no prompt caching on
    # Bedrock. The wrapper only adds cache points for models with a cache_read price.
    cache_read: float | None = Field(default=None, ge=0)
    cache_write: float | None = Field(default=None, ge=0)


class EmbeddingSpec(BaseModel):
    """One embedding model used by the knowledge base."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_id: str
    dimensions: int = Field(gt=0)


class ModelsConfig(BaseModel):
    """The parsed ``config/models.yaml`` file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    models: dict[str, ModelSpec]
    embeddings: dict[str, EmbeddingSpec]


def load_models(path: Path | None = None) -> ModelsConfig:
    """Load and validate the model table.

    Validation fails loudly on a typo (an unknown key, a negative price) instead of letting a
    wrong price silently skew every cost figure in the eval reports.
    """
    source = path or DEFAULT_MODELS_PATH
    with source.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return ModelsConfig.model_validate(raw)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings built once per process; tests construct ``Settings`` directly instead."""
    return Settings()
