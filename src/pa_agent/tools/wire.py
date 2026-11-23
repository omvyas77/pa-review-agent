"""The tools as the AgentCore Gateway publishes them: names, schemas and the wire format.

One definition serves three places, so they can't drift apart:

* ``infra/stacks/agent.py`` turns ``READ_TOOLS`` and ``RECORD_TOOL`` into the Gateway's Lambda
  target tool schemas;
* the Cedar policy compares ``record_decision``'s arguments, whose Cedar types come from these
  JSON-schema types (``boolean`` -> ``Bool``, ``integer`` -> ``Long``; Cedar has no float);
* ``runtime.tool_lambdas`` validates what arrives with the matching Pydantic models.

Wire format (SPEC section 6): a Lambda returns ``{"result": <payload>}`` or
``{"error": "<message>"}``. ``payload`` is what the local backend's typed models dump to: an
object, a list of objects, or ``null`` (not found).

Tool names on the Gateway are ``<target>___<tool>`` (three underscores, AgentCore's tool
naming), e.g. ``tools___read_document`` and ``record___record_decision``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

TOOLS_TARGET = "tools"
RECORD_TARGET = "record"
TOOL_SEPARATOR = "___"


class WireProperty(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["string", "integer", "boolean", "array"]
    description: str
    items: Literal["string"] | None = None  # element type for arrays


class WireTool(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str
    properties: dict[str, WireProperty]
    required: list[str]

    def json_schema(self) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        for name, prop in self.properties.items():
            entry: dict[str, Any] = {"type": prop.type, "description": prop.description}
            if prop.items is not None:
                entry["items"] = {"type": prop.items}
            properties[name] = entry
        return {"type": "object", "properties": properties, "required": list(self.required)}


def _s(description: str) -> WireProperty:
    return WireProperty(type="string", description=description)


_PATIENT = {"patient_id": _s("The patient id from the request.")}

READ_TOOLS: list[WireTool] = [
    WireTool(
        name="get_patient",
        description="Birth date and sex of a patient.",
        properties=_PATIENT,
        required=["patient_id"],
    ),
    WireTool(
        name="get_conditions",
        description="Coded diagnoses on a patient's problem list.",
        properties={
            **_PATIENT,
            "active_only": WireProperty(type="boolean", description="Only active conditions."),
        },
        required=["patient_id"],
    ),
    WireTool(
        name="get_observations",
        description="Structured results with dates and encounter ids.",
        properties={
            **_PATIENT,
            "code": _s("Exact observation code."),
            "category": _s("Observation category, e.g. laboratory."),
            "since": _s("ISO date; only results on or after it."),
        },
        required=["patient_id"],
    ),
    WireTool(
        name="get_encounters",
        description="Visits and admissions with their class and dates.",
        properties=_PATIENT,
        required=["patient_id"],
    ),
    WireTool(
        name="list_documents",
        description="Every clinical document of a patient, without text.",
        properties=_PATIENT,
        required=["patient_id"],
    ),
    WireTool(
        name="read_document",
        description="The full stored text of one document and its patient id.",
        properties={"document_id": _s("The document id.")},
        required=["document_id"],
    ),
    WireTool(
        name="search_documents",
        description="Keyword search over a patient's documents.",
        properties={
            **_PATIENT,
            "query": _s("Keywords."),
            "k": WireProperty(type="integer", description="Number of hits, 1 to 10."),
        },
        required=["patient_id", "query"],
    ),
]

RECORD_TOOL = WireTool(
    name="record_decision",
    description="Record the engine's decision for a case. Only the agent's record step calls it.",
    properties={
        "case_id": _s("The case id."),
        "policy_id": _s("The coverage policy id; omitted when no policy applies."),
        "decision": _s("APPROVE, PEND_INFO or ROUTE_TO_CLINICIAN."),
        "all_criteria_met": WireProperty(
            type="boolean", description="True only when every criterion is met on verified facts."
        ),
        "unverified_facts": WireProperty(
            type="integer", description="How many facts failed citation verification."
        ),
        "reason_codes": WireProperty(
            type="array", items="string", description="CMS or engine reason codes."
        ),
        "summary": _s("The reviewer summary."),
        "prompt_version": _s("Prompt versions used, comma-separated."),
    },
    required=[
        "case_id",
        "decision",
        "all_criteria_met",
        "unverified_facts",
        "reason_codes",
        "summary",
        "prompt_version",
    ],
)


def gateway_tool_name(target: str, tool: str) -> str:
    return f"{target}{TOOL_SEPARATOR}{tool}"


def strip_target(full_name: str) -> str:
    """``tools___read_document`` -> ``read_document`` (a Lambda target receives the full name)."""
    return full_name.split(TOOL_SEPARATOR, 1)[-1]


def brief_validation_error(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in item['loc']) or 'input'}: {item['msg']}"
        for item in error.errors()
    )
