# The Gateway's tool Lambdas (read tools over DuckDB, and record_decision), linux/arm64.
# One image, two functions: CDK sets each function's handler with the image CMD.
FROM public.ecr.aws/lambda/python:3.12

COPY --from=ghcr.io/astral-sh/uv:0.9.17 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /opt/app
# Runtime dependencies only (--no-default-groups); uv's cache stays in a BuildKit cache mount.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-default-groups --no-install-project
COPY src ./src
COPY config ./config
COPY data/policies ./data/policies
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-default-groups

# The Lambda runtime starts its own Python 3.12; point it at the venv's packages and our code.
ENV PYTHONPATH="/opt/venv/lib/python3.12/site-packages:/opt/app/src"
CMD ["pa_agent.runtime.tool_lambdas.tools_handler"]
