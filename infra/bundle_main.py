"""Entry point of the deployment bundle: the agent on AgentCore Runtime and both tool Lambdas.

``infra/bundle.py`` copies this file to the root of the bundle as ``main.py``. The bundle is one
folder that CDK zips and uploads to S3:

    main.py              this file
    <libraries>/         Linux arm64 runtime dependencies, at the root (from uv.lock)
    src/pa_agent/        the package
    config/, data/policies/   files pa_agent reads, two levels above its modules, as in the repo

* AgentCore Runtime (direct code deployment, entry point ``main.py``) runs this file: it serves
  ``GET /ping`` and ``POST /invocations`` on port 8080.
* Lambda imports it and calls ``main.tools_handler`` or ``main.record_handler``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from pa_agent.runtime.tool_lambdas import record_handler, tools_handler  # noqa: E402

__all__ = ["record_handler", "tools_handler"]

if __name__ == "__main__":
    from pa_agent.runtime.agentcore_app import main

    main()
