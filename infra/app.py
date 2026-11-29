"""CDK entry point. ``make synth`` and ``make diff`` run it; only the owner runs ``cdk deploy``.

Context values (``cdk.json``, ``~/.cdk.json`` or ``-c key=value``):

* ``budgetEmail`` (required): who gets budget and alarm emails. Kept out of the repository:
  put it in ``~/.cdk.json`` or pass ``-c budgetEmail=...``. Synthesis stops without it, so a
  budget can never exist without a recipient.
* ``policyMode``: ``LOG_ONLY`` or ``ENFORCE`` for the AgentCore Policy engine (``cdk.json``).
* ``agentTracing``: ``true`` sends the runtime's traces to X-Ray. It needs CloudWatch
  Transaction Search turned on for the account first (``docs/AWS_SETUP.md`` section 5), so it is
  ``false`` in ``cdk.json``.
* ``uiSubnetIds`` (optional): comma-separated public subnet ids for the console. Without it,
  ECS Express Mode uses the account's default VPC.
* ``githubOidcSubjectPrefix`` (optional): the GitHub OIDC subject prefix whose ``main`` branch
  may assume the nightly-eval role. Default: this repository's, in ``stacks/common.py``.
* ``githubOidcProviderArn`` (optional): an existing GitHub OIDC provider in the account to
  reuse; without it ``PaCi`` creates one (an account holds only one per issuer).

Before synthesis, two local folders are rebuilt, both reproducibly, so their asset hashes
only change when their inputs do:

* the case-patient warehouse (Parquet) from the committed case charts;
* the deployment bundle (``infra/bundle.py``): Linux arm64 libraries from ``uv.lock`` plus the
  ``pa_agent`` source, used by the agent and the four Lambdas. No Docker is involved.
* the console bundle (``infra/ui_bundle.py``): Streamlit's Linux arm64 libraries plus ``ui/``.
"""

from __future__ import annotations

import os
import sys

from aws_cdk import App, Environment

from bundle import build_bundle
from pa_agent.data.flatten import build_case_warehouse
from stacks import build_app
from stacks.common import GITHUB_OIDC_SUBJECT_PREFIX, REGION
from ui_bundle import build_ui_bundle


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
    subnets = str(app.node.try_get_context("uiSubnetIds") or "")
    ui_subnet_ids = [s.strip() for s in subnets.split(",") if s.strip()] or None
    # The account comes from the credentials the CDK CLI runs with; the region is fixed.
    env = Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION)
    build_app(
        app,
        env=env,
        budget_email=email,
        policy_mode=policy_mode,
        warehouse_dir=build_case_warehouse(),
        bundle_dir=build_bundle(),
        ui_bundle_dir=build_ui_bundle(),
        tracing=tracing,
        ui_subnet_ids=ui_subnet_ids,
        github_oidc_subject_prefix=str(
            app.node.try_get_context("githubOidcSubjectPrefix") or GITHUB_OIDC_SUBJECT_PREFIX
        ),
        github_oidc_provider_arn=app.node.try_get_context("githubOidcProviderArn") or None,
    )
    app.synth()


if __name__ == "__main__":
    main()
