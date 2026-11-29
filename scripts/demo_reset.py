"""Delete every demo case from pa_cases, after asking (owner only): `make demo-reset`.

    uv run python scripts/demo_reset.py --profile pa-deploy

The audit trail (pa_audit) is append-only and is never touched. Everything is synthetic.
"""

from __future__ import annotations

import argparse
import sys

from pa_agent.runtime.deployed import StackNotDeployed, clear_cases, owner_session, stack_outputs

REGION = "us-east-2"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    table_name = stack_outputs(session.client("cloudformation"), "PaState")["CasesTable"]
    table = session.resource("dynamodb").Table(table_name)

    def confirm(count: int) -> bool:
        answer = input(
            f"Delete all {count} cases from {table_name}? The audit trail stays. "
            "Type DELETE to confirm: "
        )
        return answer.strip() == "DELETE"

    deleted = clear_cases(table, confirm)
    print(f"Deleted {deleted} cases." if deleted else "Nothing deleted.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StackNotDeployed as error:
        sys.exit(str(error))  # the message on stderr, exit status 1, no traceback
