"""The API on AWS Lambda behind an API Gateway HTTP API (``ApiStack``).

Mangum translates API Gateway's event into an ASGI request for the FastAPI app and the app's
response back into the Lambda result, so the same app runs under uvicorn locally.

Services are built once per Lambda container (cold start) from the environment ``ApiStack``
sets: the DynamoDB tables, the runner and tools Lambda names, the Secrets Manager secret id and
the Knowledge Base and Guardrail ids for policy Q&A. The model client for Q&A is built only on
the first question, so a cold start that only lists cases doesn't pay for it.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any

from mangum import Mangum

from pa_agent.api.app import ApiServices, create_app
from pa_agent.api.auth import SecretsManagerSecret
from pa_agent.api.documents import LambdaDocumentReader
from pa_agent.api.metrics import load_metrics
from pa_agent.cases import DynamoCaseRepository, new_case_id, utc_now
from pa_agent.config import Settings, load_models
from pa_agent.limits import DynamoDailyCounter
from pa_agent.logs import configure_json_logging
from pa_agent.policy_qa import PolicyAnswer, answer_question


class LambdaDispatcher:
    """Starts the runner Lambda asynchronously (``InvocationType=Event``) and returns."""

    def __init__(self, client: Any, function_name: str) -> None:
        self._client = client
        self._function_name = function_name

    def dispatch(self, case_id: str, version: int) -> None:
        self._client.invoke(
            FunctionName=self._function_name,
            InvocationType="Event",
            Payload=json.dumps({"case_id": case_id, "version": version}).encode("utf-8"),
        )


def build_services(settings: Settings) -> ApiServices:
    from pa_agent.aws import boto_session

    session = boto_session(settings)
    dynamodb = session.resource("dynamodb")
    lambda_client = session.client("lambda")

    @lru_cache(maxsize=1)
    def qa_dependencies() -> tuple[Any, Any, Any, list[str]]:
        from pa_agent.agent.factory import make_guardrails, make_retriever
        from pa_agent.llm.bedrock import BedrockChat, make_bedrock_client
        from pa_agent.policies.loader import default_policies

        policy_ids = list(default_policies().policies)
        chat = BedrockChat(
            make_bedrock_client(settings), load_models().models[settings.pa_model_default]
        )
        return chat, make_retriever(settings, policy_ids), make_guardrails(settings), policy_ids

    def ask_policy(question: str) -> PolicyAnswer:
        chat, retriever, guardrails, policy_ids = qa_dependencies()
        return answer_question(
            question, chat=chat, retriever=retriever, guardrails=guardrails, policy_ids=policy_ids
        )

    return ApiServices(
        cases=DynamoCaseRepository(
            dynamodb.Table(settings.pa_table_cases), dynamodb.Table(settings.pa_table_audit)
        ),
        counter=DynamoDailyCounter(dynamodb.Table(settings.pa_table_counters)),
        dispatcher=LambdaDispatcher(lambda_client, settings.pa_runner_function),
        ask_policy=ask_policy,
        documents=LambdaDocumentReader(lambda_client, settings.pa_tools_function),
        secret=SecretsManagerSecret(session.client("secretsmanager"), settings.pa_api_secret_id),
        metrics=load_metrics,
        clock=utc_now,
        new_case_id=new_case_id,
        daily_case_cap=settings.pa_daily_case_cap,
        daily_question_cap=settings.pa_daily_question_cap,
    )


_HANDLER: Mangum | None = None


def handler(event: dict[str, Any], context: Any) -> Any:
    global _HANDLER
    if _HANDLER is None:
        _HANDLER = Mangum(create_app(build_services(Settings()), docs=False), lifespan="off")
    return _HANDLER(event, context)


if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    configure_json_logging()
