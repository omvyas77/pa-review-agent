"""Ingest the NCD policy text into the Bedrock Knowledge Base (after deploy, or when it changes).

Owner only: needs bedrock:StartIngestionJob, which the read-only pa-dev profile doesn't have.

    uv run python scripts/kb_sync.py --profile pa-deploy

Reads the knowledge base and data source ids from the PaKnowledge stack outputs, runs one
ingestion job to completion, prints its statistics, then runs one test query.
Cost: Titan Text Embeddings V2 on two short documents, well under $0.01.
"""

from __future__ import annotations

import argparse
import sys

from pa_agent.retrieval import BedrockKbRetriever
from pa_agent.runtime.deployed import (
    StackNotDeployed,
    owner_session,
    stack_outputs,
    sync_knowledge_base,
    to_json,
)

REGION = "us-east-2"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default=None, help="AWS profile (the owner's pa-deploy)")
    args = parser.parse_args()
    session = owner_session(args.profile, REGION)
    outputs = stack_outputs(session.client("cloudformation"), "PaKnowledge")
    kb_id, source_id = outputs["KnowledgeBaseId"], outputs["DataSourceId"]
    print(f"Knowledge base {kb_id}, data source {source_id}: ingesting...")
    statistics = sync_knowledge_base(session.client("bedrock-agent"), kb_id, source_id)
    print(to_json(statistics))
    retriever = BedrockKbRetriever(
        session.client("bedrock-agent-runtime"), kb_id, ["NCD-240.4", "NCD-240.2"]
    )
    passages = retriever.retrieve(
        "NCD-240.4", "apnea-hypopnea index of at least 15 events per hour"
    )
    print("Test query (NCD-240.4, AHI):")
    for passage in passages:
        print(f"  {passage.source_id}  score {passage.score:.3f}  {passage.text[:90]!r}")
    return 0 if passages else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except StackNotDeployed as error:
        sys.exit(str(error))  # the message on stderr, exit status 1, no traceback
