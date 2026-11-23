"""``ToolBackend`` over AgentCore Gateway: the deployed agent's tools, as an MCP client.

Every call goes agent -> Gateway (IAM auth, then the AgentCore Policy engine's Cedar rules)
-> Lambda -> DuckDB or DynamoDB. The agent's ``CaseToolbox`` still sits in front of this
backend, so patient binding, guardrails and document wrapping are unchanged.

MCP here is JSON-RPC 2.0 over HTTPS ("streamable HTTP"), written out by hand with httpx instead
of an MCP SDK: four message types are all this needs, and every line is explainable.

* ``initialize`` once per backend (plus the ``notifications/initialized`` notice), keeping the
  ``Mcp-Session-Id`` header if the Gateway hands one out;
* ``tools/call`` with ``{"name": "<target>___<tool>", "arguments": {...}}``;
* ``tools/list`` for the smoke test.

Requests are signed with SigV4 for the ``bedrock-agentcore`` service (the Gateway uses IAM
inbound auth; the runtime role holds ``bedrock-agentcore:InvokeGateway``). A response may come
back as plain JSON or as a Server-Sent Events stream; both are read.

Failures: read tools raise ``GatewayError``, which the toolbox turns into a tool error for the
model. ``record_decision`` never raises: a refusal (a Cedar ``forbid`` in enforce mode, or the
Lambda's own guard) comes back as ``RecordResult(ok=False)``, so the ``record`` node can fall
back to recording ``ROUTE_TO_CLINICIAN`` (SPEC section 12).
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from pa_agent.config import Settings
from pa_agent.logs import log_event
from pa_agent.tools.backend import (
    ConditionInfo,
    DocumentInfo,
    DocumentText,
    EncounterInfo,
    ObservationInfo,
    PatientInfo,
    RecordDecisionArgs,
    RecordResult,
    SearchHit,
)
from pa_agent.tools.wire import RECORD_TARGET, TOOLS_TARGET, gateway_tool_name

log = logging.getLogger(__name__)

# The version a Gateway assumes when the header is missing; every Gateway accepts it.
MCP_PROTOCOL_VERSION = "2025-03-26"
# SPEC section 12: 10 s per tool call, one retry on throttling or timeout.
TOOL_TIMEOUT_S = 10.0
RETRY_STATUS = {429, 503}

# Signs one request: (url, body, headers) -> headers with the SigV4 Authorization added.
Signer = Callable[[str, bytes, dict[str, str]], dict[str, str]]


class GatewayError(RuntimeError):
    """The Gateway or a tool refused or failed a call; the message is safe to log."""


class GatewayToolBackend:
    def __init__(
        self,
        url: str,
        http: httpx.Client,
        sign: Signer,
        tools_target: str = TOOLS_TARGET,
        record_target: str = RECORD_TARGET,
    ) -> None:
        if not url:
            raise ValueError("PA_GATEWAY_URL is empty; set it from the AgentStack output")
        self._url = mcp_endpoint(url)
        self._http = http
        self._sign = sign
        self._tools_target = tools_target
        self._record_target = record_target
        self._ids = itertools.count(1)
        self._session_id: str | None = None
        self._initialized = False

    # --- MCP plumbing ------------------------------------------------------------------------

    def _post(self, message: dict[str, Any]) -> httpx.Response:
        body = json.dumps(message).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        for attempt in (1, 2):
            # Signed per attempt: a SigV4 signature carries a timestamp.
            signed = self._sign(self._url, body, headers)
            try:
                response = self._http.post(
                    self._url, content=body, headers=signed, timeout=TOOL_TIMEOUT_S
                )
            except httpx.TimeoutException as error:
                if attempt == 2:
                    raise GatewayError("gateway call timed out") from error
                continue
            if response.status_code in RETRY_STATUS and attempt == 1:
                continue
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = next(self._ids)
        response = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        if response.status_code != 200:
            raise GatewayError(f"{method}: HTTP {response.status_code}: {response.text[:300]}")
        message = _read_message(response, request_id)
        if "error" in message:
            error = message["error"]
            raise GatewayError(f"{method}: {error.get('code')}: {error.get('message')}")
        result: dict[str, Any] = message.get("result", {})
        return result

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        request_id = next(self._ids)
        response = self._post(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pa-agent", "version": "0.1.0"},
                },
            }
        )
        if response.status_code != 200:
            raise GatewayError(f"initialize: HTTP {response.status_code}: {response.text[:300]}")
        self._session_id = response.headers.get("Mcp-Session-Id")
        self._initialized = True
        # A notification has no id and no reply (HTTP 202); a failure here is not fatal.
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def list_tools(self) -> list[str]:
        self._ensure_initialized()
        tools = self._rpc("tools/list", {}).get("tools", [])
        return sorted(str(tool.get("name")) for tool in tools)

    def call_tool(self, target: str, tool: str, arguments: dict[str, Any]) -> Any:
        """Call one tool and return its ``result`` payload (``tools.wire`` format)."""
        self._ensure_initialized()
        name = gateway_tool_name(target, tool)
        # Omit unset optional arguments: the Gateway schema has no null type.
        args = {key: value for key, value in arguments.items() if value is not None}
        result = self._rpc("tools/call", {"name": name, "arguments": args})
        payload = _tool_payload(result)
        if result.get("isError") or "error" in payload:
            raise GatewayError(f"{name}: {payload.get('error', payload)}")
        return payload.get("result")

    # --- ToolBackend -------------------------------------------------------------------------

    def _read(self, tool: str, **arguments: Any) -> Any:
        return self.call_tool(self._tools_target, tool, arguments)

    def get_patient(self, patient_id: str) -> PatientInfo | None:
        row = self._read("get_patient", patient_id=patient_id)
        return None if row is None else PatientInfo.model_validate(row)

    def get_conditions(self, patient_id: str, active_only: bool = True) -> list[ConditionInfo]:
        rows = self._read("get_conditions", patient_id=patient_id, active_only=active_only)
        return [ConditionInfo.model_validate(row) for row in rows]

    def get_observations(
        self,
        patient_id: str,
        code: str | None = None,
        category: str | None = None,
        since: str | None = None,
    ) -> list[ObservationInfo]:
        rows = self._read(
            "get_observations", patient_id=patient_id, code=code, category=category, since=since
        )
        return [ObservationInfo.model_validate(row) for row in rows]

    def get_encounters(self, patient_id: str) -> list[EncounterInfo]:
        rows = self._read("get_encounters", patient_id=patient_id)
        return [EncounterInfo.model_validate(row) for row in rows]

    def list_documents(self, patient_id: str) -> list[DocumentInfo]:
        rows = self._read("list_documents", patient_id=patient_id)
        return [DocumentInfo.model_validate(row) for row in rows]

    def read_document(self, document_id: str) -> DocumentText | None:
        row = self._read("read_document", document_id=document_id)
        return None if row is None else DocumentText.model_validate(row)

    def search_documents(self, patient_id: str, query: str, k: int = 5) -> list[SearchHit]:
        rows = self._read("search_documents", patient_id=patient_id, query=query, k=k)
        return [SearchHit.model_validate(row) for row in rows]

    def record_decision(self, args: RecordDecisionArgs) -> RecordResult:
        try:
            payload = self.call_tool(self._record_target, "record_decision", args.model_dump())
            return RecordResult.model_validate(payload)
        except Exception as error:  # the record node falls back to ROUTE on any refusal
            message = str(error) if isinstance(error, GatewayError) else type(error).__name__
            log_event(
                log,
                "record_refused",
                logging.WARNING,
                case_id=args.case_id,
                decision=args.decision,
                error=message[:300],
            )
            return RecordResult(ok=False, error=message[:300])


def mcp_endpoint(url: str) -> str:
    """The Gateway's MCP endpoint is ``<gateway url>/mcp``; accept the URL with or without it."""
    base = url.rstrip("/")
    return base if base.endswith("/mcp") else f"{base}/mcp"


def _read_message(response: httpx.Response, request_id: int) -> dict[str, Any]:
    """The JSON-RPC reply to ``request_id``, from a JSON body or an SSE stream."""
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                message = json.loads(line[len("data:") :].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        raise GatewayError(f"no reply to request {request_id} in the event stream")
    try:
        message = response.json()
    except json.JSONDecodeError as error:
        raise GatewayError("gateway reply is not JSON") from error
    if not isinstance(message, dict):
        raise GatewayError("gateway reply is not a JSON-RPC object")
    return message


def _tool_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """The Lambda's JSON object from an MCP tool result.

    The Gateway may return it as ``structuredContent`` or as the text of the first content
    block; a plain-text block (for example a Gateway error message) becomes ``{"error": text}``.
    """
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and ("result" in structured or "error" in structured):
        return structured
    for block in result.get("content", []):
        if block.get("type") != "text":
            continue
        text = str(block.get("text", ""))
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"error": text[:300]}
        if isinstance(parsed, dict):
            return parsed
        return {"error": f"unexpected tool reply: {text[:200]}"}
    return {"error": "empty tool reply"}


def sigv4_signer(credentials_provider: Callable[[], Any], region: str) -> Signer:
    """A ``Signer`` for the ``bedrock-agentcore`` service from botocore credentials.

    ``credentials_provider`` returns refreshable credentials (``session.get_credentials``); they
    are frozen for each request so a rotating role credential is never half-read.
    """
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    def sign(url: str, body: bytes, headers: dict[str, str]) -> dict[str, str]:
        request = AWSRequest(method="POST", url=url, data=body, headers=dict(headers))
        frozen = credentials_provider().get_frozen_credentials()
        SigV4Auth(frozen, "bedrock-agentcore", region).add_auth(request)
        return dict(request.headers.items())

    return sign


def make_gateway_backend(settings: Settings) -> GatewayToolBackend:
    from pa_agent.aws import boto_session

    session = boto_session(settings)
    return GatewayToolBackend(
        settings.pa_gateway_url,
        httpx.Client(),
        sigv4_signer(session.get_credentials, settings.aws_region),
    )
