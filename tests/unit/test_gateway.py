"""The Gateway path: tool definitions, the two Lambda handlers, and the MCP client backend.

The end-to-end tests replay recorded cases with every tool call going through
``GatewayToolBackend`` -> JSON-RPC -> the real Lambda code. The replays only match if the
Gateway path gives the model byte-identical tool results to the local backend, so these tests
prove the deployed tools can't change a decision.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import httpx
import pytest
from moto import mock_aws

from pa_agent.agent.graph import run_agent
from pa_agent.config import Settings
from pa_agent.data.tables import TABLES
from pa_agent.data.warehouse import Warehouse
from pa_agent.llm.replay import DEFAULT_REPLAY_DIR, ReplayTransport
from pa_agent.runtime.local_runner import build_deps, load_case
from pa_agent.runtime.tool_lambdas import (
    download_warehouse,
    record_handler,
    record_with_guard,
    run_read_tool,
    run_record,
    tool_name_from,
)
from pa_agent.store import DynamoStore
from pa_agent.tools.backend import RecordDecisionArgs
from pa_agent.tools.gateway import GatewayError, GatewayToolBackend, sigv4_signer
from pa_agent.tools.local import LocalToolBackend
from pa_agent.tools.toolbox import TOOL_ARGS
from pa_agent.tools.wire import READ_TOOLS, RECORD_TOOL, gateway_tool_name, strip_target
from tests.aws_fakes import FakeGateway, create_tables, no_sign

PATIENT = "pt-O-A1-04"
URL = "https://gw-1.gateway.bedrock-agentcore.us-east-2.amazonaws.com/mcp"


def record_args(**overrides: Any) -> RecordDecisionArgs:
    values: dict[str, Any] = {
        "case_id": "C-1",
        "policy_id": "NCD-240.4",
        "decision": "ROUTE_TO_CLINICIAN",
        "all_criteria_met": False,
        "unverified_facts": 0,
        "reason_codes": ["CP101"],
        "summary": "s",
        "prompt_version": "extract-v3",
    }
    values.update(overrides)
    return RecordDecisionArgs(**values)


@pytest.fixture
def aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-2",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def store(aws_env: None) -> Iterator[tuple[DynamoStore, Any, Any]]:
    with mock_aws():
        cases, audit = create_tables(boto3.resource("dynamodb", region_name="us-east-2"))
        ids = iter(f"evt-{n:03d}" for n in range(1000))
        yield (
            DynamoStore(
                cases,
                audit,
                clock=lambda: "2026-11-22T00:00:00.000+00:00",
                new_id=lambda: next(ids),
            ),
            cases,
            audit,
        )


@pytest.fixture
def local(case_warehouse: Warehouse) -> LocalToolBackend:
    return LocalToolBackend(case_warehouse)


# --- tool definitions -------------------------------------------------------------------------


def test_every_gateway_read_tool_matches_its_argument_model() -> None:
    assert {tool.name for tool in READ_TOOLS} == set(TOOL_ARGS)
    for tool in READ_TOOLS:
        fields = TOOL_ARGS[tool.name].model_fields
        assert set(tool.properties) <= set(fields), tool.name
        required = {name for name, field in fields.items() if field.is_required()}
        assert required == set(tool.required), tool.name


def test_record_tool_schema_matches_the_record_arguments() -> None:
    fields = RecordDecisionArgs.model_fields
    assert set(RECORD_TOOL.properties) == set(fields)
    required = {name for name, field in fields.items() if field.is_required()}
    assert required == set(RECORD_TOOL.required)
    schema = RECORD_TOOL.json_schema()
    # Cedar types come from these: integer -> Long, boolean -> Bool (Cedar has no float).
    assert schema["properties"]["unverified_facts"]["type"] == "integer"
    assert schema["properties"]["all_criteria_met"]["type"] == "boolean"
    assert schema["properties"]["reason_codes"] == {
        "type": "array",
        "description": RECORD_TOOL.properties["reason_codes"].description,
        "items": {"type": "string"},
    }


def test_tool_names_follow_agentcore_naming() -> None:
    assert gateway_tool_name("tools", "read_document") == "tools___read_document"
    assert strip_target("record___record_decision") == "record_decision"
    assert strip_target("read_document") == "read_document"


# --- Lambda handlers --------------------------------------------------------------------------


def test_tool_name_comes_from_the_gateway_context() -> None:
    context = SimpleNamespace(
        client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": "tools___get_patient"})
    )
    assert tool_name_from(context) == "get_patient"
    assert tool_name_from(SimpleNamespace(client_context=None)) == ""


def test_read_tool_lambda_returns_the_local_backend_payloads(local: LocalToolBackend) -> None:
    assert (
        run_read_tool(local, "get_patient", {"patient_id": PATIENT})["result"]["patient_id"]
        == PATIENT
    )
    assert run_read_tool(local, "get_patient", {"patient_id": "nobody"}) == {"result": None}
    documents = run_read_tool(local, "list_documents", {"patient_id": PATIENT})["result"]
    first = documents[0]["document_id"]
    read = run_read_tool(local, "read_document", {"document_id": first})["result"]
    stored = local.read_document(first)
    assert stored is not None and read == stored.model_dump()  # full text, never truncated
    obs = run_read_tool(local, "get_observations", {"patient_id": PATIENT, "code": "2703-7"})
    assert [row["value_num"] for row in obs["result"]] == [53.0]


def test_read_tool_lambda_reports_errors_instead_of_raising(local: LocalToolBackend) -> None:
    assert run_read_tool(local, "drop_table", {}) == {"error": "unknown tool 'drop_table'"}
    bad = run_read_tool(local, "search_documents", {"patient_id": PATIENT, "query": "x", "k": 99})
    assert bad["error"].startswith("invalid arguments: k")

    class Broken(LocalToolBackend):
        def get_encounters(self, patient_id: str) -> Any:
            raise OSError("disk")

    broken = Broken.__new__(Broken)
    assert run_read_tool(broken, "get_encounters", {"patient_id": PATIENT}) == {
        "error": "tool failed: OSError"
    }


def test_warehouse_download_copies_every_table(tmp_path: Path) -> None:
    fetched: list[tuple[str, str]] = []

    class FakeS3:
        def download_file(self, bucket: str, key: str, path: str) -> None:
            fetched.append((bucket, key))
            Path(path).write_bytes(b"parquet")

    directory = download_warehouse(FakeS3(), "data-bucket", tmp_path / "wh")
    assert ("data-bucket", "warehouse/documents.parquet") in fetched
    assert len(list(directory.glob("*.parquet"))) == len(fetched) == len(TABLES)
    with pytest.raises(RuntimeError, match="PA_DATA_BUCKET"):
        download_warehouse(FakeS3(), "", tmp_path)


def test_record_guard_audits_and_writes_the_case(store: tuple[DynamoStore, Any, Any]) -> None:
    dynamo, cases, audit = store
    result = record_with_guard(record_args(), dynamo)
    assert result.ok and result.audit_event_id == "evt-000"
    item = cases.get_item(Key={"case_id": "C-1"})["Item"]
    assert item["status"] == "ROUTED" and item["reason_codes"] == ["CP101"]
    assert item["last_audit_event_id"] == "evt-000"
    (event,) = audit.scan()["Items"]
    assert event["event_type"] == "DECISION_RECORDED" and event["actor"] == "agent"


@pytest.mark.parametrize(
    "overrides",
    [
        {"decision": "DENY"},
        {"decision": "APPROVE", "reason_codes": []},  # criteria not all met
        {
            "decision": "APPROVE",
            "all_criteria_met": True,
            "unverified_facts": 1,
            "reason_codes": [],
        },
    ],
)
def test_record_guard_blocks_what_the_agent_may_not_record(
    store: tuple[DynamoStore, Any, Any], overrides: dict[str, Any]
) -> None:
    dynamo, cases, audit = store
    result = record_with_guard(record_args(**overrides), dynamo)
    assert not result.ok and result.error
    assert "Item" not in cases.get_item(Key={"case_id": "C-1"})  # the case is untouched
    (event,) = audit.scan()["Items"]
    assert event["event_type"] == "POLICY_BLOCKED" and event["details"]["problems"]


def test_record_lambda_rejects_bad_input_and_other_tools(
    store: tuple[DynamoStore, Any, Any],
) -> None:
    dynamo, _, _ = store
    assert run_record(lambda: dynamo, {"case_id": "C-1"})["error"].startswith("invalid arguments")
    context = SimpleNamespace(
        client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": "record___drop"})
    )
    assert record_handler({}, context) == {"error": "unknown tool 'drop'"}

    def broken() -> DynamoStore:
        raise RuntimeError("no table")

    assert run_record(broken, record_args().model_dump()) == {
        "error": "record failed: RuntimeError"
    }


# --- GatewayToolBackend -----------------------------------------------------------------------


def backend_for(gateway: FakeGateway) -> GatewayToolBackend:
    return GatewayToolBackend(URL, httpx.Client(transport=gateway.transport()), no_sign)


@pytest.mark.parametrize("sse", [False, True])
def test_gateway_backend_initializes_once_and_reads_tools(
    local: LocalToolBackend, sse: bool
) -> None:
    gateway = FakeGateway(local, sse=sse)
    backend = backend_for(gateway)
    assert backend.get_patient(PATIENT) == local.get_patient(PATIENT)
    assert backend.get_observations(PATIENT, code="2703-7") == local.get_observations(
        PATIENT, code="2703-7"
    )
    assert backend.list_tools()[0] == "record___record_decision"
    methods = [m["method"] for m in gateway.requests]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "tools/call",
        "tools/call",
        "tools/list",
    ]
    # The session id from initialize rides on every later request; None args are left out.
    assert all(h.get("mcp-session-id") == "s-1" for h in gateway.headers[1:])
    assert gateway.requests[3]["params"]["arguments"] == {"patient_id": PATIENT, "code": "2703-7"}
    assert gateway.headers[2]["authorization"] == "test"


def test_gateway_backend_matches_the_local_backend_on_every_tool(local: LocalToolBackend) -> None:
    backend = backend_for(FakeGateway(local))
    documents = local.list_documents(PATIENT)
    assert backend.list_documents(PATIENT) == documents
    assert backend.read_document(documents[0].document_id) == local.read_document(
        documents[0].document_id
    )
    assert backend.read_document("missing") is None
    assert backend.get_conditions(PATIENT) == local.get_conditions(PATIENT)
    assert backend.get_encounters(PATIENT) == local.get_encounters(PATIENT)
    assert backend.search_documents(PATIENT, "oxygen", 3) == local.search_documents(
        PATIENT, "oxygen", 3
    )
    assert backend.get_patient("nobody") is None


def jsonrpc(handler: Any) -> GatewayToolBackend:
    """A backend over a hand-written Gateway reply function (after a normal initialize)."""

    def route(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": {}})
        if "id" not in message:
            return httpx.Response(202)
        reply: httpx.Response = handler(message)
        return reply

    return GatewayToolBackend(URL, httpx.Client(transport=httpx.MockTransport(route)), no_sign)


def result(message: dict[str, Any], payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": payload})


def test_gateway_errors_become_gateway_error() -> None:
    error = jsonrpc(
        lambda m: httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32002, "message": "denied"}},
        )
    )
    with pytest.raises(GatewayError, match="denied"):
        error.get_patient(PATIENT)
    is_error = jsonrpc(
        lambda m: result(
            m, {"isError": True, "content": [{"type": "text", "text": "Access denied by policy"}]}
        )
    )
    with pytest.raises(GatewayError, match="Access denied"):
        is_error.get_patient(PATIENT)
    tool_error = jsonrpc(
        lambda m: result(m, {"content": [{"type": "text", "text": '{"error": "boom"}'}]})
    )
    with pytest.raises(GatewayError, match="boom"):
        tool_error.get_patient(PATIENT)
    http_error = jsonrpc(lambda m: httpx.Response(403, text="forbidden"))
    with pytest.raises(GatewayError, match="HTTP 403"):
        http_error.get_patient(PATIENT)
    empty = jsonrpc(lambda m: result(m, {"content": []}))
    with pytest.raises(GatewayError, match="empty tool reply"):
        empty.get_patient(PATIENT)


def test_structured_content_is_read_when_present() -> None:
    backend = jsonrpc(lambda m: result(m, {"structuredContent": {"result": None}, "content": []}))
    assert backend.get_patient(PATIENT) is None


def test_one_retry_on_throttling_and_on_timeout() -> None:
    attempts: list[int] = []

    def throttled_once(message: dict[str, Any]) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429)
        return result(message, {"content": [{"type": "text", "text": '{"result": []}'}]})

    assert jsonrpc(throttled_once).get_encounters(PATIENT) == []
    assert len(attempts) == 2

    def always_times_out(message: dict[str, Any]) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(GatewayError, match="timed out"):
        jsonrpc(always_times_out).get_encounters(PATIENT)


def test_record_refusal_is_a_result_not_an_exception(
    local: LocalToolBackend, store: tuple[DynamoStore, Any, Any]
) -> None:
    dynamo, _, audit = store
    gateway = FakeGateway(local, lambda: dynamo, cedar=True)
    backend = backend_for(gateway)
    blocked = backend.record_decision(record_args(decision="APPROVE", reason_codes=[]))
    assert not blocked.ok and blocked.error and "denied by policy" in blocked.error
    assert gateway.lambda_calls == []  # enforce mode: the Lambda never ran
    assert audit.scan()["Items"] == []
    recorded = backend.record_decision(record_args())
    assert recorded.ok and recorded.audit_event_id == "evt-000"


def test_log_only_gateway_leaves_the_block_to_the_lambda_guard(
    local: LocalToolBackend, store: tuple[DynamoStore, Any, Any]
) -> None:
    dynamo, _, audit = store
    gateway = FakeGateway(local, lambda: dynamo, cedar=False)  # like LOG_ONLY
    result = backend_for(gateway).record_decision(record_args(decision="DENY"))
    assert not result.ok and gateway.lambda_calls == ["record_decision"]
    (event,) = audit.scan()["Items"]
    assert event["event_type"] == "POLICY_BLOCKED"


def test_gateway_url_is_required() -> None:
    with pytest.raises(ValueError, match="PA_GATEWAY_URL"):
        GatewayToolBackend("", httpx.Client(), no_sign)


def test_sigv4_signer_signs_for_bedrock_agentcore() -> None:
    from botocore.credentials import Credentials

    sign = sigv4_signer(lambda: Credentials("AKIDEXAMPLE", "secret"), "us-east-2")
    headers = sign(URL, b"{}", {"Content-Type": "application/json"})
    assert "/us-east-2/bedrock-agentcore/aws4_request" in headers["Authorization"]
    assert "X-Amz-Date" in headers


# --- the whole agent through the Gateway path -------------------------------------------------


@pytest.mark.parametrize("case_id", ["C-A2-01", "O-P1-01", "O-R1-01"])
def test_recorded_cases_reach_their_label_through_the_gateway(
    case_id: str, case_warehouse: Warehouse, store: tuple[DynamoStore, Any, Any]
) -> None:
    dynamo, cases, audit = store
    request, label = load_case(case_id)
    transport = ReplayTransport(DEFAULT_REPLAY_DIR / case_id)
    deps = build_deps(transport, "haiku", case_warehouse, Settings(_env_file=None))
    gateway = FakeGateway(LocalToolBackend(case_warehouse), lambda: dynamo, cedar=True)
    deps.backend = backend_for(gateway)
    state = run_agent(deps, request, case_id)
    assert not state.get("errors"), state.get("errors")
    assert state["decision"].outcome.value == label["expected_outcome"]
    assert transport.unused() == []  # same tool outputs as local, so every replay matched
    item = cases.get_item(Key={"case_id": case_id})["Item"]
    expected_status = {"APPROVE": "APPROVED", "PEND_INFO": "PENDED", "ROUTE_TO_CLINICIAN": "ROUTED"}
    assert item["status"] == expected_status[label["expected_outcome"]]
    (event,) = audit.scan()["Items"]
    assert event["event_id"] == state["audit_event_id"]
