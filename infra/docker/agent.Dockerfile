# The PA review agent for Amazon Bedrock AgentCore Runtime.
# AgentCore runs linux/arm64 containers that serve GET /ping and POST /invocations on port 8080
# (pa_agent.runtime.agentcore_app). CDK builds this with --platform linux/arm64.
FROM python:3.12-slim-bookworm

# uv, pinned to the version that wrote uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.9.17 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Dependencies first, so a source-only change reuses this layer. --no-default-groups leaves out
# dev tools, the CDK libraries and the UI and report libraries: only the runtime dependencies
# from uv.lock go in. uv's download cache lives in a BuildKit cache mount, outside the image:
# left in the layer it added 615 MB that every deploy had to upload (see docs/PROGRESS.md).
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-default-groups --no-install-project

# The project itself, plus the files it reads at runtime (model prices, policies, NCD text).
COPY src ./src
COPY config ./config
COPY data/policies ./data/policies
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-default-groups

ENV PATH="/app/.venv/bin:$PATH"
RUN useradd --uid 10001 --no-create-home agent
USER agent
EXPOSE 8080
CMD ["python", "-m", "pa_agent.runtime.agentcore_app"]
