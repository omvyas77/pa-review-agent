"""Offline stand-ins for the AWS side of Phase 5: DynamoDB tables (moto) and a fake Gateway.

``FakeGateway`` speaks the same MCP JSON-RPC the real AgentCore Gateway does and forwards each
``tools/call`` to the real Lambda handler functions (``run_read_tool`` and ``run_record``), so a
test exercises the whole path agent -> GatewayToolBackend -> JSON -> Lambda code -> DuckDB.
With ``cedar=True`` it also applies the same rules as the Cedar policy in
``infra/stacks/agent.py`` before the Lambda runs, like the Policy engine in enforce mode.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

import httpx

from pa_agent.runtime.tool_lambdas import run_read_tool, run_record
from pa_agent.store import DynamoStore
from pa_agent.tools.backend import ToolBackend
from pa_agent.tools.wire import READ_TOOLS, RECORD_TOOL, TOOL_SEPARATOR

AGENT_OUTCOMES = {"APPROVE", "PEND_INFO", "ROUTE_TO_CLINICIAN"}


def create_tables(dynamodb: Any) -> tuple[Any, Any]:
    """``pa_cases`` (with its review-queue index) and ``pa_audit``, keyed as in StateStack."""
    cases = dynamodb.create_table(
        TableName="pa_cases",
        KeySchema=[{"AttributeName": "case_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "case_id", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "created_at", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "status-created_at",
                "KeySchema": [
                    {"AttributeName": "status", "KeyType": "HASH"},
                    {"AttributeName": "created_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    audit = dynamodb.create_table(
        TableName="pa_audit",
        KeySchema=[
            {"AttributeName": "case_id", "KeyType": "HASH"},
            {"AttributeName": "ts_event", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "case_id", "AttributeType": "S"},
            {"AttributeName": "ts_event", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return cases, audit


def create_counters_table(dynamodb: Any) -> Any:
    """``pa_counters``: one item per cap and day."""
    return dynamodb.create_table(
        TableName="pa_counters",
        KeySchema=[{"AttributeName": "counter_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "counter_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


class AtomicTable:
    """A moto table whose calls run one at a time, the way DynamoDB applies each request.

    DynamoDB applies a conditional ``UpdateItem`` atomically: the condition and the write see
    the same item, so 16 concurrent ``ADD ... IF count < 25`` requests can never take 26 slots.
    The daily cap relies on that (``pa_agent.limits``). moto's fake does not: its
    ``update_item`` reads the item, checks the condition, then writes, with no lock (moto 5.2.5,
    ``moto/dynamodb/models/__init__.py``), so threads that all read 24 all pass. The
    concurrency test failed on that in CI (26 and 29 against a cap of 25; 3 of 100 local runs).

    The lock is per request, not per ``take``: the threads still run the counter's own code
    concurrently, so a counter that read the count and then wrote it in two requests would
    still race here and fail the test.
    """

    def __init__(self, table: Any) -> None:
        self._table = table
        self._lock = threading.Lock()

    def update_item(self, **kwargs: Any) -> Any:
        with self._lock:
            return self._table.update_item(**kwargs)

    def get_item(self, **kwargs: Any) -> Any:
        with self._lock:
            return self._table.get_item(**kwargs)


def cedar_allows(tool: str, args: dict[str, Any]) -> bool:
    """The Cedar policy's rules, in Python, for the fake Gateway's enforce mode."""
    if tool != RECORD_TOOL.name:
        return True
    decision = args.get("decision")
    if decision not in AGENT_OUTCOMES:
        return False
    if decision == "APPROVE":
        return args.get("all_criteria_met") is True and args.get("unverified_facts") == 0
    return True


class FakeGateway:
    def __init__(
        self,
        backend: ToolBackend,
        store_factory: Callable[[], DynamoStore] | None = None,
        cedar: bool = True,
        sse: bool = False,
    ) -> None:
        self.backend = backend
        self.store_factory = store_factory
        self.cedar = cedar
        self.sse = sse
        self.requests: list[dict[str, Any]] = []
        self.headers: list[httpx.Headers] = []
        self.lambda_calls: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def _reply(
        self, message: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        if self.sse:
            body = f"event: message\ndata: {json.dumps(message)}\n\n"
            return httpx.Response(
                200, text=body, headers={"content-type": "text/event-stream", **(headers or {})}
            )
        return httpx.Response(200, json=message, headers=headers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        self.requests.append(message)
        self.headers.append(request.headers)
        if "id" not in message:
            return httpx.Response(202)
        request_id = message["id"]
        method = message["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}}
            return self._reply(
                {"jsonrpc": "2.0", "id": request_id, "result": result}, {"Mcp-Session-Id": "s-1"}
            )
        if method == "tools/list":
            names = [f"tools{TOOL_SEPARATOR}{t.name}" for t in READ_TOOLS]
            names.append(f"record{TOOL_SEPARATOR}{RECORD_TOOL.name}")
            tools = [{"name": name} for name in names]
            return self._reply({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}})
        assert method == "tools/call", method
        target, tool = message["params"]["name"].split(TOOL_SEPARATOR)
        args = message["params"]["arguments"]
        if self.cedar and not cedar_allows(tool, args):
            error = {"code": -32002, "message": "Tool call denied by policy"}
            return self._reply({"jsonrpc": "2.0", "id": request_id, "error": error})
        self.lambda_calls.append(tool)
        if target == "tools":
            payload = run_read_tool(self.backend, tool, args)
        else:
            assert self.store_factory is not None
            payload = run_record(self.store_factory, args)
        result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        return self._reply({"jsonrpc": "2.0", "id": request_id, "result": result})


def no_sign(url: str, body: bytes, headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "Authorization": "test"}
