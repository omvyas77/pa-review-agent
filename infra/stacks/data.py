"""DataStack: three private S3 buckets and the files the deployed agent reads.

* ``data``: the case-patient DuckDB warehouse (Parquet), read by the tools Lambda;
* ``policies``: the NCD text the Knowledge Base ingests, versioned so an ingested policy text
  can always be traced to the exact object version;
* ``artifacts``: eval results and reports (Phase 7).

Every bucket blocks public access, encrypts at rest (S3-managed keys), refuses plain HTTP and
is deleted with the stack: everything in it is synthetic and rebuilt from git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aws_cdk import RemovalPolicy, Stack
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from constructs import Construct

from stacks.common import POLICY_TEXT_DIR, POLICY_TEXT_PREFIX, WAREHOUSE_PREFIX


def _bucket(scope: Construct, construct_id: str, versioned: bool = False) -> s3.Bucket:
    return s3.Bucket(
        scope,
        construct_id,
        block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
        encryption=s3.BucketEncryption.S3_MANAGED,
        enforce_ssl=True,
        minimum_tls_version=1.2,
        versioned=versioned,
        object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
        removal_policy=RemovalPolicy.DESTROY,
        auto_delete_objects=True,
    )


class DataStack(Stack):
    def __init__(
        self, scope: Construct, construct_id: str, *, warehouse_dir: Path, **kwargs: Any
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.data_bucket = _bucket(self, "DataBucket")
        self.policies_bucket = _bucket(self, "PoliciesBucket", versioned=True)
        self.artifacts_bucket = _bucket(self, "ArtifactsBucket")

        # Only the Parquet files; prune removes tables that no longer exist.
        s3deploy.BucketDeployment(
            self,
            "Warehouse",
            sources=[s3deploy.Source.asset(str(warehouse_dir), exclude=["*", "!*.parquet"])],
            destination_bucket=self.data_bucket,
            destination_key_prefix=WAREHOUSE_PREFIX,
            prune=True,
        )
        s3deploy.BucketDeployment(
            self,
            "PolicyText",
            sources=[s3deploy.Source.asset(str(POLICY_TEXT_DIR))],
            destination_bucket=self.policies_bucket,
            destination_key_prefix=POLICY_TEXT_PREFIX,
            prune=True,
        )
