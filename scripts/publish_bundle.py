"""Upload the deployment bundle in retried chunks before `cdk deploy` (owner only).

    make publish-bundle        # = make synth, then this script with --profile pa-deploy

The bundle (agent and both Lambdas) is a ~51 MB zip. CDK uploads it in one stream, which the
owner's network dropped on the first deploy; this script uploads it in 8 MB chunks with
retries, to the exact S3 key CDK expects, so `cdk deploy` then finds it and skips its own
upload. If the zip is already in S3 it does nothing. Run it whenever src/, config/ or
data/policies/ changed since the last deploy.
"""

from __future__ import annotations

import argparse
import sys

from botocore.config import Config

from pa_agent.config import REPO_ROOT
from pa_agent.runtime.deployed import bundle_asset, owner_session, publish_bundle, resolve_bucket

REGION = "us-east-2"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    asset = bundle_asset(REPO_ROOT / "infra" / "cdk.out" / "PaTools.assets.json")
    account = session.client("sts").get_caller_identity()["Account"]
    s3 = session.client("s3", config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
    bucket = resolve_bucket(asset.bucket, account, REGION)
    print(publish_bundle(s3, bucket, asset, REPO_ROOT / "build" / "upload"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
