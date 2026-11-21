"""Single-prompt baseline (EVAL_SPEC experiment E2): the whole chart in, the outcome out.

This is what a naive LLM build looks like: one call, the NCD text and the entire chart in the
prompt, and the model's answer *is* the decision. There is no fact sheet, no citation check and
no engine, so there are no criterion, fact or citation metrics for it, only outcomes and costs.

It exists to be compared against, and is never used by the product. The outcome is limited to
the agent's three values so the two are scored on the same task; letting this baseline deny
would make it a different (and more dangerous) system.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import partial
from typing import Any

from pa_agent.agent.prompts import chat_prompt
from pa_agent.agent.structured import age_on
from pa_agent.fhir.pas import PasRequest
from pa_agent.llm.bedrock import BedrockChat, ToolSpec, Usage
from pa_agent.policies.loader import DEFAULT_POLICY_DIR, reason_code_statements, text_file_name
from pa_agent.policies.schema import Outcome, Policy
from pa_agent.tools.backend import ToolBackend
from pa_agent.tools.toolbox import wrap_document

PROMPT = "single_prompt"
TOOL_NAME = "record_outcome"
MAX_TOKENS = 600
# Long enough for every document in the test set (the longest is about 4,000 characters).
DOCUMENT_MAX_CHARS = 20000


@dataclass(frozen=True)
class SinglePromptOutcome:
    outcome: str
    reason_codes: list[str]
    rationale: str
    usage: list[Usage]
    prompt_version: str


def outcome_tool(codes: list[str]) -> ToolSpec:
    return ToolSpec(
        name=TOOL_NAME,
        description="Record the review outcome for this request.",
        input_schema={
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": [o.value for o in Outcome]},
                "reason_codes": {"type": "array", "items": {"type": "string", "enum": codes}},
                "rationale": {"type": "string", "description": "At most three sentences."},
            },
            "required": ["outcome", "reason_codes", "rationale"],
        },
    )


def parse_outcome(codes: set[str], raw: dict[str, Any]) -> tuple[str, list[str], str]:
    """Reject anything outside the tool contract; the error goes back for one repair."""
    outcome = raw.get("outcome")
    if outcome not in {o.value for o in Outcome}:
        raise ValueError(f"outcome must be one of {[o.value for o in Outcome]}, got {outcome!r}")
    reason_codes = raw.get("reason_codes", [])
    if not isinstance(reason_codes, list) or any(c not in codes for c in reason_codes):
        raise ValueError(f"reason_codes must come from the listed codes, got {reason_codes!r}")
    return str(outcome), sorted(set(reason_codes)), str(raw.get("rationale", ""))


def chart_text(request: PasRequest, backend: ToolBackend) -> str:
    """The whole chart as text: structured data first, then every document in full."""
    patient_id = request.patient_id
    lines: list[str] = []
    patient = backend.get_patient(patient_id)
    if patient is not None:
        age = age_on(
            date.fromisoformat(patient.birth_date[:10]), date.fromisoformat(request.created[:10])
        )
        lines.append(f"Patient: born {patient.birth_date[:10]}, sex {patient.sex}, age {age}")
    lines.append("\nConditions:")
    for c in backend.get_conditions(patient_id, active_only=False):
        lines.append(f"- {c.code} {c.display} (onset {c.onset}, {c.clinical_status})")
    lines.append("\nObservations:")
    for o in backend.get_observations(patient_id):
        value = f"{o.value_num:g} {o.value_unit or ''}" if o.value_num is not None else o.value_text
        lines.append(
            f"- {o.effective} {o.code} {o.display}: {value} "
            f"(performer {o.performer_type}, encounter {o.encounter_id})"
        )
    lines.append("\nEncounters:")
    for e in backend.get_encounters(patient_id):
        lines.append(
            f"- {e.encounter_id} {e.encounter_class} {e.start} to {e.end} {e.type_display}"
        )
    lines.append("\nDocuments:")
    for info in backend.list_documents(patient_id):
        document = backend.read_document(info.document_id)
        if document is not None:
            lines.append(wrap_document(info.document_id, document.text, DOCUMENT_MAX_CHARS))
    return "\n".join(lines)


def build_prompt(
    case_id: str, policy: Policy, request: PasRequest, backend: ToolBackend
) -> tuple[str, str, list[str]]:
    """(system, user, allowed codes). Also used offline to estimate the cost of a run."""
    prompt = chat_prompt(PROMPT)
    statements = reason_code_statements(policy.policy_id)
    policy_text = (DEFAULT_POLICY_DIR / "text" / text_file_name(policy.policy_id)).read_text(
        encoding="utf-8"
    )
    system = prompt.system.substitute(
        policy_text=policy_text,
        reason_codes="\n".join(f"- {code}: {text}" for code, text in sorted(statements.items())),
    )
    user = prompt.user.substitute(
        case_id=case_id,
        patient_id=request.patient_id,
        hcpcs=request.hcpcs,
        diagnoses=", ".join(request.icd10_codes),
        request_date=request.created[:10],
        chart=chart_text(request, backend),
    )
    return system, user, sorted(statements)


def run_single_prompt(
    chat: BedrockChat, case_id: str, policy: Policy, request: PasRequest, backend: ToolBackend
) -> SinglePromptOutcome:
    system, user, codes = build_prompt(case_id, policy, request, backend)
    result = chat.structured(
        system=system,
        prompt=user,
        tool=outcome_tool(codes),
        parse=partial(parse_outcome, set(codes)),
        max_tokens=MAX_TOKENS,
        step="single_prompt",
    )
    outcome, reason_codes, rationale = result.value
    return SinglePromptOutcome(
        outcome=outcome,
        reason_codes=reason_codes,
        rationale=rationale,
        usage=result.usage,
        prompt_version=chat_prompt(PROMPT).version,
    )
