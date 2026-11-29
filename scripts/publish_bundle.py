"""Upload the two zip bundles in retried chunks before `cdk deploy` (owner only).

    make publish-bundle        # = make synth, then this script with --profile pa-deploy

* the deployment bundle (agent, tool, API and runner Lambdas), about 51 MB zipped;
* the console bundle (Streamlit and ui/), about 107 MB zipped (Phase 6).

CDK uploads each in one stream, which the owner's network dropped on the first deploy; this
script uploads them in 8 MB chunks with retries, to the exact S3 keys CDK expects, so
`cdk deploy` then finds them and skips its own upload. A zip already in S3 is skipped. Run it
whenever src/, config/, data/policies/, ui/ or data/demo/ changed since the last deploy.
"""

from __future__ import annotations

import argparse
import sys

from botocore.config import Config

from pa_agent.config import REPO_ROOT
from pa_agent.runtime.deployed import bundle_asset, owner_session, publish_bundle, resolve_bucket

REGION = "us-east-2"
# The stack whose assets manifest names each zip: the shared bundle, then the console.
ASSET_STACKS = ("PaTools", "PaUi")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    account = session.client("sts").get_caller_identity()["Account"]
    s3 = session.client("s3", config=Config(retries={"mode": "adaptive", "max_attempts": 10}))
    for stack in ASSET_STACKS:
        asset = bundle_asset(REPO_ROOT / "infra" / "cdk.out" / f"{stack}.assets.json")
        bucket = resolve_bucket(asset.bucket, account, REGION)
        print(f"{stack}: {publish_bundle(s3, bucket, asset, REPO_ROOT / 'build' / 'upload')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
