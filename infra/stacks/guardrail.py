"""GuardrailStack: one Bedrock guardrail and a published version of it.

What it checks (``pa_agent.guardrails.BedrockGuardrails`` sends the text):

* **Inputs** (each clinical document before the model reads it): the prompt-attack filter only.
  PII masking is off for inputs on purpose: masking a name inside a note would make any quote
  containing it fail verbatim citation checks.
* **Outputs** (the reviewer summary and the provider letter): names, addresses, phone numbers,
  emails and ID-like numbers are masked, and the contextual grounding check scores the text
  against the verified evidence (grounding) and the question it answers (relevance). Both
  thresholds start at 0.7; Phase 7 tunes them with evals.

The agent does not depend on the guardrail for safety: code decides the outcome, and citation
checks catch an injected instruction's effect on extraction. The guardrail is an extra layer.

Versions are immutable snapshots. The version's description carries a hash of the guardrail's
configuration, so any configuration change replaces the version resource, which publishes a new
version, and the agent's ``PA_GUARDRAIL_VERSION`` moves with it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from aws_cdk import CfnOutput, Stack
from aws_cdk import aws_bedrock as bedrock
from constructs import Construct

GROUNDING_THRESHOLD = 0.7
RELEVANCE_THRESHOLD = 0.7
PII_TYPES = [
    "NAME",
    "ADDRESS",
    "PHONE",
    "EMAIL",
    "US_SOCIAL_SECURITY_NUMBER",
    "US_INDIVIDUAL_TAX_IDENTIFICATION_NUMBER",
    "US_PASSPORT_NUMBER",
    "DRIVER_ID",
]
# Member and medical-record numbers are "ID-like numbers" the built-in types don't cover.
RECORD_ID_PATTERN = r"\b(?:MRN|Member ID|Member #|Medicare ID)[:#\s]*[A-Z0-9-]{5,20}\b"

PROMPT_ATTACK_STRENGTH = "HIGH"


def config_hash() -> str:
    """A short hash of everything that defines the guardrail's behavior."""
    settings = {
        "prompt_attack": PROMPT_ATTACK_STRENGTH,
        "pii": PII_TYPES,
        "record_id": RECORD_ID_PATTERN,
        "grounding": GROUNDING_THRESHOLD,
        "relevance": RELEVANCE_THRESHOLD,
    }
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:12]


def _output_only(**fields: Any) -> dict[str, Any]:
    """Mask on outputs, never on inputs (see the module docstring)."""
    return {
        "action": "ANONYMIZE",
        "input_enabled": False,
        "output_enabled": True,
        "output_action": "ANONYMIZE",
        **fields,
    }


G = bedrock.CfnGuardrail


def guardrail_policies() -> dict[str, Any]:
    return {
        "content_policy_config": G.ContentPolicyConfigProperty(
            filters_config=[
                G.ContentFilterConfigProperty(
                    type="PROMPT_ATTACK",
                    input_strength=PROMPT_ATTACK_STRENGTH,
                    # The prompt-attack filter only runs on inputs.
                    output_strength="NONE",
                )
            ]
        ),
        "sensitive_information_policy_config": G.SensitiveInformationPolicyConfigProperty(
            pii_entities_config=[
                G.PiiEntityConfigProperty(**_output_only(type=pii_type)) for pii_type in PII_TYPES
            ],
            regexes_config=[
                G.RegexConfigProperty(
                    **_output_only(
                        name="record-id",
                        description="Member and medical record numbers",
                        pattern=RECORD_ID_PATTERN,
                    )
                )
            ],
        ),
        "contextual_grounding_policy_config": G.ContextualGroundingPolicyConfigProperty(
            filters_config=[
                G.ContextualGroundingFilterConfigProperty(
                    type="GROUNDING", threshold=GROUNDING_THRESHOLD
                ),
                G.ContextualGroundingFilterConfigProperty(
                    type="RELEVANCE", threshold=RELEVANCE_THRESHOLD
                ),
            ]
        ),
    }


class GuardrailStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        guardrail = bedrock.CfnGuardrail(
            self,
            "Guardrail",
            name="pa-review-agent",
            description="Prompt attacks in documents; PII and grounding on summaries and letters",
            blocked_input_messaging="[document withheld: the guardrail flagged it]",
            blocked_outputs_messaging="[text withheld by the guardrail]",
            **guardrail_policies(),
        )
        version = bedrock.CfnGuardrailVersion(
            self,
            "GuardrailVersion",
            guardrail_identifier=guardrail.attr_guardrail_id,
            description=f"config {config_hash()}",
        )
        self.guardrail_id = guardrail.attr_guardrail_id
        self.guardrail_arn = guardrail.attr_guardrail_arn
        self.guardrail_version = version.attr_version
        CfnOutput(self, "GuardrailIdOutput", value=self.guardrail_id)
        CfnOutput(self, "GuardrailVersionOutput", value=self.guardrail_version)
