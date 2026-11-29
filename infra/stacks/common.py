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
# The GitHub OIDC subject prefix of this repository (immutable form: owner and repository with
# their numeric ids), from `gh api repos/omvyas77/pa-review-agent/actions/oidc/customization/sub`.
GITHUB_OIDC_SUBJECT_PREFIX = "repo:omvyas77@130580363/pa-review-agent@1465839864"
# The nightly live eval (Phase 7, .github/workflows/eval-live.yml) runs the agent on this alias.
NIGHTLY_MODEL_ALIAS = "haiku"
NIGHTLY_MODEL_ID = _MODELS.models[NIGHTLY_MODEL_ALIAS].model_id
EMBEDDING_DIMENSIONS = _MODELS.embeddings["titan-v2"].dimensions


def foundation_model_id(inference_profile_id: str) -> str:
    """``global.anthropic.claude-haiku-...`` -> ``anthropic.claude-haiku-...``."""
    prefix, _, rest = inference_profile_id.partition(".")
    return rest if prefix in ("global", "us", "eu", "apac") else inference_profile_id
