"""CiStack: a role GitHub Actions assumes, through OIDC, for the nightly live eval (Phase 7).

``.github/workflows/eval-live.yml`` runs the 10-case smoke set against Bedrock every night and
on demand, with the CI gates. It needs AWS credentials, and long-lived access keys in GitHub
secrets would be the weak point, so the workflow asks GitHub for a short-lived OIDC token and
exchanges it with STS for this role's credentials (one hour at most).

Who can assume it (the trust policy):

* only tokens issued by GitHub (``token.actions.githubusercontent.com``) for audience
  ``sts.amazonaws.com``;
* only for this repository's ``main`` branch: subject ``<prefix>:ref:refs/heads/main``. This
  repository uses GitHub's *immutable* subject format, where the prefix names the owner and the
  repository by their numeric ids as well (``repo:omvyas77@130580363/pa-review-agent@1465839864``;
  read it with ``gh api repos/<owner>/<repo>/actions/oidc/customization/sub``). A repository
  created later under the same name gets a different id, so it can't match. The first nightly
  run failed on exactly this: the role trusted the name-only form and STS refused the token
  (2026-11-29). Scheduled runs and manual runs from ``main`` carry this subject; a pull request
  from a fork, or any other branch, does not.

What it can do (BUILD_PLAN: "allowed only to invoke Bedrock models and read the eval bucket"):

* ``bedrock:InvokeModel`` on the nightly model's inference profile and its foundation model;
* ``s3:GetObject`` and ``s3:ListBucket`` on the eval-artifacts bucket.

Nothing else: no Gateway, no tables, no writes. Results go back to GitHub as a workflow
artifact, not to AWS.

An AWS account can hold only one OIDC provider per issuer URL. If the account already has one
for GitHub (some organizations create it centrally), pass its ARN as the ``githubOidcProviderArn``
context value and this stack reuses it instead of creating a second, which would fail.
"""

from __future__ import annotations

import re
from typing import Any

from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3 as s3
from constructs import Construct

from stacks.common import foundation_model_id

GITHUB_ISSUER = "token.actions.githubusercontent.com"
STS_AUDIENCE = "sts.amazonaws.com"


class CiStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        artifacts_bucket: s3.IBucket,
        oidc_subject_prefix: str,
        model_id: str,
        oidc_provider_arn: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if not re.fullmatch(r"repo:[^/:]+/[^/:]+", oidc_subject_prefix):
            raise ValueError(
                f"githubOidcSubjectPrefix must look like 'repo:<owner>/<repo>' (immutable form "
                f"'repo:<owner>@<id>/<repo>@<id>'), got {oidc_subject_prefix!r}"
            )
        if oidc_provider_arn:
            provider_arn = oidc_provider_arn
        else:
            # The native CloudFormation resource (no custom-resource Lambda). IAM verifies
            # GitHub's certificate itself, so no thumbprint is pinned.
            provider = iam.OidcProviderNative(
                self, "GitHubOidc", url=f"https://{GITHUB_ISSUER}", client_ids=[STS_AUDIENCE]
            )
            provider_arn = provider.oidc_provider_arn

        principal = iam.WebIdentityPrincipal(
            provider_arn,
            conditions={
                "StringEquals": {
                    f"{GITHUB_ISSUER}:aud": STS_AUDIENCE,
                    f"{GITHUB_ISSUER}:sub": f"{oidc_subject_prefix}:ref:refs/heads/main",
                }
            },
        )
        self.role = iam.Role(
            self,
            "NightlyEvalRole",
            assumed_by=principal,
            description="GitHub Actions nightly live eval: invoke one Bedrock model, read evals",
            max_session_duration=Duration.hours(1),
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="InvokeNightlyModel",
                actions=["bedrock:InvokeModel"],
                resources=[
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{model_id}",
                    # A global profile may route to any region; "*" also matches the empty
                    # region of global foundation-model ARNs (same as the agent's role).
                    f"arn:aws:bedrock:*::foundation-model/{foundation_model_id(model_id)}",
                ],
            )
        )
        artifacts_bucket.grant_read(self.role)
        CfnOutput(self, "NightlyEvalRoleArn", value=self.role.role_arn)
