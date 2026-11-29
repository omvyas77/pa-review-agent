"""Content guardrails behind a protocol: a no-op for local runs, Bedrock Guardrails deployed.

Two checks the agent runs:

* ``check_document``: before document text reaches the model (Bedrock Guardrails'
  prompt-attack filter, so an instruction hidden in a fax cover sheet can be blocked).
* ``check_output``: on the reviewer summary and provider letter (PII masking and the
  contextual grounding check against the verified evidence).

Locally ``NoopGuardrails`` passes everything through. The agent does not depend on guardrails
for safety: code decides the outcome, and an injected instruction can at most change what the
model extracts, which citation verification then checks. Guardrails are an extra layer, and
Phase 7 measures what they add (experiment A3).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict


class GuardrailResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # True when the guardrail blocked or changed the text.
    intervened: bool
    # The text to use from here on (masked, or a short notice when blocked).
    text: str
    # Which filter fired, for the audit trail (SPEC section 10, GUARDRAIL_INTERVENTION).
    reasons: list[str] = []


class GuardrailClient(Protocol):
    def check_document(self, document_id: str, text: str) -> GuardrailResult: ...

    def check_output(self, kind: str, text: str, grounding: str) -> GuardrailResult: ...


class NoopGuardrails:
    """Passes everything through unchanged (``PA_GUARDRAILS=noop``)."""

    def check_document(self, document_id: str, text: str) -> GuardrailResult:
        return GuardrailResult(intervened=False, text=text)

    def check_output(self, kind: str, text: str, grounding: str) -> GuardrailResult:
        return GuardrailResult(intervened=False, text=text)


class ApplyGuardrailClient(Protocol):
    """The one ``bedrock-runtime`` method ``BedrockGuardrails`` uses."""

    def apply_guardrail(self, **kwargs: Any) -> Mapping[str, Any]: ...


# The question each output answers. The contextual grounding check scores *relevance* against
# a query, so each output kind gets a fixed one. Free text from a document never goes here.
OUTPUT_QUERIES = {
    "summary": "Summarize this prior-authorization decision and its evidence for a clinician.",
    "provider_letter": "Explain this prior-authorization decision to the requesting provider.",
}
# ApplyGuardrail accepts a grounding source of up to 100,000 characters.
MAX_GROUNDING_CHARS = 100_000


class BedrockGuardrails:
    """``GuardrailClient`` over the Bedrock ``ApplyGuardrail`` API (``PA_GUARDRAILS=bedrock``).

    The guardrail itself is defined in ``infra/stacks/guardrail.py``:

    * documents are sent with ``source="INPUT"``, where only the prompt-attack filter is on.
      PII masking is deliberately *off* for inputs: masking a name inside a clinical note would
      make every quote containing it fail verbatim verification.
    * summaries and letters are sent with ``source="OUTPUT"``: PII is masked, and the contextual
      grounding check compares the text with the verified evidence (``grounding_source``) and a
      fixed ``query`` for that kind of output.

    A failed API call raises; the toolbox turns that into a tool error and the explain step into
    a ``PROCESSING_ERROR`` route, so a broken guardrail fails closed.
    """

    def __init__(self, client: ApplyGuardrailClient, guardrail_id: str, version: str) -> None:
        if not guardrail_id or not version:
            raise ValueError("PA_GUARDRAIL_ID and PA_GUARDRAIL_VERSION must both be set")
        self._client = client
        self._id = guardrail_id
        self._version = version

    def check_document(self, document_id: str, text: str) -> GuardrailResult:
        response = self._apply("INPUT", [{"text": {"text": text}}])
        return _result(response, text)

    def check_output(self, kind: str, text: str, grounding: str) -> GuardrailResult:
        query = OUTPUT_QUERIES.get(kind, OUTPUT_QUERIES["summary"])
        content = [
            {"text": {"text": grounding[:MAX_GROUNDING_CHARS], "qualifiers": ["grounding_source"]}},
            {"text": {"text": query, "qualifiers": ["query"]}},
            {"text": {"text": text, "qualifiers": ["guard_content"]}},
        ]
        return _result(self._apply("OUTPUT", content), text)

    def _apply(self, source: str, content: list[dict[str, Any]]) -> Mapping[str, Any]:
        return self._client.apply_guardrail(
            guardrailIdentifier=self._id,
            guardrailVersion=self._version,
            source=source,
            content=content,
        )


def _result(response: Mapping[str, Any], original: str) -> GuardrailResult:
    if response.get("action") != "GUARDRAIL_INTERVENED":
        return GuardrailResult(intervened=False, text=original)
    outputs = response.get("outputs") or []
    text = "".join(str(output.get("text", "")) for output in outputs)
    return GuardrailResult(
        intervened=True,
        text=text or "[blocked by guardrail]",
        reasons=_reasons(response.get("assessments") or []),
    )


def _reasons(assessments: list[Mapping[str, Any]]) -> list[str]:
    """Short labels for the filters that acted, e.g. ``content:PROMPT_ATTACK``, ``pii:NAME``."""
    reasons: list[str] = []
    for assessment in assessments:
        for item in assessment.get("contentPolicy", {}).get("filters", []):
            if item.get("action", "NONE") != "NONE":
                reasons.append(f"content:{item.get('type')}")
        sensitive = assessment.get("sensitiveInformationPolicy", {})
        for item in sensitive.get("piiEntities", []):
            if item.get("action", "NONE") != "NONE":
                reasons.append(f"pii:{item.get('type')}")
        for item in sensitive.get("regexes", []):
            if item.get("action", "NONE") != "NONE":
                reasons.append(f"regex:{item.get('name')}")
        for item in assessment.get("contextualGroundingPolicy", {}).get("filters", []):
            if item.get("action", "NONE") != "NONE":
                reasons.append(f"grounding:{item.get('type')}:{float(item.get('score', 0)):.2f}")
    return sorted(set(reasons))
