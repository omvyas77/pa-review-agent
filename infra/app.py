"""CDK entry point. ``make synth`` and ``make diff`` run it; only the owner runs ``cdk deploy``.

Context values (``cdk.json``, ``~/.cdk.json`` or ``-c key=value``):

* ``budgetEmail`` (required): who gets budget and alarm emails. Kept out of the repository:
  put it in ``~/.cdk.json`` or pass ``-c budgetEmail=...``. Synthesis stops without it, so a
  budget can never exist without a recipient.
* ``policyMode``: ``LOG_ONLY`` or ``ENFORCE`` for the AgentCore Policy engine (``cdk.json``).
* ``agentTracing``: ``true`` sends the runtime's traces to X-Ray. It needs CloudWatch
  Transaction Search turned on for the account first (``docs/AWS_SETUP.md`` section 5), so it is
  ``false`` in ``cdk.json``.

Before synthesis, two local folders are rebuilt, both reproducibly, so their asset hashes
only change when their inputs do:

* the case-patient warehouse (Parquet) from the committed case charts;
* the deployment bundle (``infra/bundle.py``): Linux arm64 libraries from ``uv.lock`` plus the
  ``pa_agent`` source, used by the agent and both Lambdas. No Docker is involved.
"""

from __future__ import annotations

import os
import sys

from aws_cdk import App, Environment

from bundle import build_bundle
from pa_agent.data.flatten import build_case_warehouse
from stacks import build_app
from stacks.common import REGION


def main() -> None:
    app = App()
    email = app.node.try_get_context("budgetEmail")
    if not email:
        sys.exit(
            "budgetEmail is not set: add it to ~/.cdk.json "
            '({"context": {"budgetEmail": "you@example.com"}}) or pass -c budgetEmail=...'
        )
    policy_mode = app.node.try_get_context("policyMode") or "LOG_ONLY"
    # Context values given with -c arrive as strings, values from cdk.json as JSON booleans.
    tracing = str(app.node.try_get_context("agentTracing")).lower() == "true"
    # The account comes from the credentials the CDK CLI runs with; the region is fixed.
    env = Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    build_app(
        app,
        env=env,
        budget_email=email,
        policy_mode=policy_mode,
        warehouse_dir=build_case_warehouse(),
        bundle_dir=build_bundle(),
        tracing=tracing,
    )
    app.synth()


if __name__ == "__main__":
    main()
