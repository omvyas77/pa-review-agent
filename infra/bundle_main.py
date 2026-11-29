"""Entry point of the deployment bundle: the agent on AgentCore Runtime and both tool Lambdas.

``infra/bundle.py`` copies this file to the root of the bundle as ``main.py``. The bundle is one
folder that CDK zips and uploads to S3:

    main.py              this file
    <libraries>/         Linux arm64 runtime dependencies, at the root (from uv.lock)
    src/pa_agent/        the package
    config/, data/policies/   files pa_agent reads, two levels above its modules, as in the repo

* AgentCore Runtime (direct code deployment, entry point ``main.py``) runs this file: it serves
  ``GET /ping`` and ``POST /invocations`` on port 8080.
* Lambda imports it and calls ``main.tools_handler``, ``main.record_handler``,
  ``main.api_handler`` or ``main.runner_handler``. The last two import their modules on first
  use, so the tool Lambdas never load FastAPI's routing or the runner.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from pa_agent.runtime.tool_lambdas import record_handler, tools_handler  # noqa: E402

__all__ = ["api_handler", "record_handler", "runner_handler", "tools_handler"]


def api_handler(event: dict[str, Any], context: Any) -> Any:
    from pa_agent.api.handler import handler

    return handler(event, context)


def runner_handler(event: dict[str, Any], context: Any) -> Any:
    from pa_agent.runtime.runner import runner_handler as run

    return run(event, context)


if __name__ == "__main__":
    from pa_agent.runtime.agentcore_app import main

    main()
