"""Names and values shared by the stacks, so they are written down once."""

from __future__ import annotations

from pathlib import Path

from pa_agent.config import load_models
from pa_agent.tools.wire import (
    READ_TOOLS,
    RECORD_TARGET,
    RECORD_TOOL,
    TOOLS_TARGET,
    gateway_tool_name,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
# The account's AWS Organization allows the stacks only in us-east-2 (owner decision 2026-11-22).
REGION = "us-east-2"
TAG_KEY, TAG_VALUE = "project", "pa-review-agent"

# Docker build context for both images; .dockerignore at the repo root keeps it small.
DOCKER_CONTEXT = str(REPO_ROOT)
AGENT_DOCKERFILE = "infra/docker/agent.Dockerfile"
TOOLS_DOCKERFILE = "infra/docker/tools.Dockerfile"
POLICY_TEXT_DIR = REPO_ROOT / "data" / "policies" / "text"

# S3 prefixes (the Lambda reads warehouse/, the Knowledge Base ingests text/).
WAREHOUSE_PREFIX = "warehouse/"
POLICY_TEXT_PREFIX = "text/"

# Custom CloudWatch metrics from metric filters on our own JSON logs.
METRIC_NAMESPACE = "PaReviewAgent"

# Gateway tool actions as Cedar names them: AgentCore::Action::"<target>___<tool>".
READ_ACTIONS = [gateway_tool_name(TOOLS_TARGET, tool.name) for tool in READ_TOOLS]
RECORD_ACTION = gateway_tool_name(RECORD_TARGET, RECORD_TOOL.name)

POLICY_MODES = ("LOG_ONLY", "ENFORCE")

_MODELS = load_models()
# The agent's model (the `haiku` alias: Claude Haiku 4.5 through the global inference profile).
AGENT_MODEL_ALIAS = "haiku"
AGENT_MODEL_ID = _MODELS.models[AGENT_MODEL_ALIAS].model_id
EMBEDDING_MODEL_ID = _MODELS.embeddings["titan-v2"].model_id
EMBEDDING_DIMENSIONS = _MODELS.embeddings["titan-v2"].dimensions


def foundation_model_id(inference_profile_id: str) -> str:
    """``global.anthropic.claude-haiku-...`` -> ``anthropic.claude-haiku-...``."""
    prefix, _, rest = inference_profile_id.partition(".")
    return rest if prefix in ("global", "us", "eu", "apac") else inference_profile_id
