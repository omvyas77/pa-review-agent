"""CDK entry point. ``make synth`` and ``make diff`` run it; only the owner runs ``cdk deploy``.

Context values (``cdk.json``, ``~/.cdk.json`` or ``-c key=value``):

* ``budgetEmail`` (required): who gets budget and alarm emails. Kept out of the repository:
  put it in ``~/.cdk.json`` or pass ``-c budgetEmail=...``. Synthesis stops without it, so a
  budget can never exist without a recipient.
* ``policyMode``: ``LOG_ONLY`` or ``ENFORCE`` for the AgentCore Policy engine (``cdk.json``).

The case-patient warehouse is rebuilt from the committed case charts before synthesis; its
Parquet files are byte-for-byte reproducible, so the asset hash only changes with the data.
"""

from __future__ import annotations

import os
import sys

from aws_cdk import App, Environment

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
    # The account comes from the credentials the CDK CLI runs with; the region is fixed.
    env = Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    build_app(
        app,
        env=env,
        budget_email=email,
        policy_mode=policy_mode,
        warehouse_dir=build_case_warehouse(),
    )
    app.synth()


if __name__ == "__main__":
    main()
