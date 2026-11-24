"""Record the demo resubmission run (O-P1-01 plus the prepared blood gas report).

    AWS_PROFILE=pa-dev AWS_REGION=us-east-2 uv run python scripts/record_demo_resubmission.py
    uv run python scripts/record_demo_resubmission.py --replay     # check the recording, $0

Live Bedrock calls on Claude Haiku 4.5, about $0.03. Runs exactly what `make api` and the API
run after `POST /cases/{id}/supporting-info`: the case at version 2, with the document from
`data/demo/O-P1-01.json` attached, through the runner and the in-process agent in record mode.
The agent runs under the id `O-P1-01-v2`, so the replays land in `tests/replays/O-P1-01-v2/`.
Prints the result next to the hand-written expectation; exits 1 if they differ.
"""

from __future__ import annotations

import argparse
import sys

from pa_agent.api.local import LocalAgent
from pa_agent.cases import CaseRecord, MemoryCaseRepository, utc_now
from pa_agent.config import Settings
from pa_agent.data.flatten import build_case_warehouse
from pa_agent.data.warehouse import Warehouse
from pa_agent.demo import load_resubmission, resubmitted_bundle
from pa_agent.fhir.pas import CaseStatus
from pa_agent.runtime.local_runner import load_case
from pa_agent.runtime.runner import run_case

CASE = "O-P1-01"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--replay", action="store_true", help="replay the recording ($0)")
    mode = "replay" if parser.parse_args().replay else "record"
    bundle, _ = load_case(CASE)
    expected = load_resubmission(CASE)["expected"]
    repo = MemoryCaseRepository()
    now = utc_now()
    repo.create(
        CaseRecord(
            case_id="demo-record",
            version=2,
            status=CaseStatus.RECEIVED,
            created_at=now,
            updated_at=now,
            patient_id=f"pt-{CASE}",
            hcpcs="E1390",
            source_case_id=CASE,
            request_bundle=resubmitted_bundle(bundle, CASE, f"pt-{CASE}"),
        )
    )
    agent = LocalAgent(repo, Warehouse(build_case_warehouse()), Settings(), mode=mode)
    stored = run_case(repo, agent, "demo-record", 2)
    assert stored is not None
    print(f"status {stored.status}  outcome {stored.outcome}  reason codes {stored.reason_codes}")
    print(f"criteria {stored.criteria}  cost ${stored.cost_usd:.4f}  errors {stored.errors}")
    print(f"expected {expected['expected_outcome']} {expected['expected_criteria']}")
    ok = (
        stored.outcome == expected["expected_outcome"]
        and stored.criteria == expected["expected_criteria"]
        and stored.reason_codes == expected["expected_reason_codes"]
    )
    print("MATCHES the hand-written expectation" if ok else "DIFFERS from the expectation")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
