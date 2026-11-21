"""Content guardrails behind a protocol: a no-op for local runs, Bedrock in Phase 5.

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

from typing import Protocol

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
