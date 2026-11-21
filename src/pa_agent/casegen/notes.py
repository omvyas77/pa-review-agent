"""Write clinical notes with an LLM, validate each draft, and retry with feedback.

The writer gets a ``DocumentSpec`` (facts, exact phrases, forbidden terms) and returns a body.
``generate_document`` wraps it with the deterministic header, runs ``validate_document``, and
on failure sends the problems back to the writer: up to 3 attempts, then it fails loudly.
Nothing unvalidated is ever saved.

The ``NoteWriter`` protocol keeps the model swappable: ``BedrockNoteWriter`` for the real run,
a deterministic fake in tests (no network, no spend).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from pa_agent.casegen.documents import PLACEHOLDER, DocumentSpec
from pa_agent.casegen.validate import validate_document
from pa_agent.config import REPO_ROOT
from pa_agent.llm.bedrock import BedrockChat, Usage

PROMPT_PATH = REPO_ROOT / "src" / "pa_agent" / "prompts" / "casegen_note.md"
MAX_ATTEMPTS = 3
TEMPERATURE = 0.7  # BUILD_PLAN Phase 2: variety across 135 documents
# 350 words is about 470 tokens. Bedrock reserves max_tokens against the per-minute token
# quota, so a tight cap also reduces throttling. Truncated drafts are rejected anyway.
MAX_TOKENS = 900

VERBATIM_WHERE = {
    "sleep_study_report": "as the very last line of the report, like a footer",
    "visit_note": "on its own line inside the note",
    "portal_message": "on its own line inside the message",
    "fax_cover": "in a comments section",
}


@dataclass(frozen=True)
class Prompt:
    version: str
    system: str
    user: Template


def load_prompt(path: Path = PROMPT_PATH) -> Prompt:
    """Parse a prompt file: a ``version:`` line, then ``# System`` and ``# User`` sections."""
    text = path.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if not first.startswith("version:"):
        raise ValueError(f"{path} must start with a 'version:' line")
    match = re.search(r"^# System\n(.*?)^# User\n(.*)\Z", rest, re.DOTALL | re.MULTILINE)
    if match is None:
        raise ValueError(f"{path} needs '# System' and '# User' sections")
    return Prompt(
        version=first.removeprefix("version:").strip(),
        system=match.group(1).strip(),
        user=Template(match.group(2).strip()),
    )


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- (none)"


def render_prompt(prompt: Prompt, spec: DocumentSpec, feedback: list[str]) -> tuple[str, str]:
    """System and user text for one document (and one retry, when ``feedback`` is set)."""
    guards = []
    for guard in spec.guards:
        if guard.allowed:
            values = ", ".join(f"{v:g}" for v in guard.allowed)
            guards.append(f"Any {guard.name} value you write must be one of: {values}.")
        else:
            guards.append(f"Write no {guard.name} values.")
    verbatim_block = ""
    if spec.verbatim is not None:
        where = VERBATIM_WHERE.get(spec.kind, "on its own line")
        verbatim_block = (
            f"\nFixed sentence: write the marker {PLACEHOLDER} exactly once, {where}. Code "
            f"replaces the marker with this sentence, so do not write the sentence yourself:\n"
            f'"{spec.verbatim}"\n'
        )
    feedback_block = ""
    if feedback:
        feedback_block = (
            "\nYour previous draft was rejected for these reasons. Fix every one:\n"
            + _bullets(feedback)
            + "\n"
        )
    user = prompt.user.substitute(
        title=spec.title,
        patient_line=spec.patient_line,
        date=spec.date.isoformat(),
        min_words=spec.min_words,
        max_words=spec.max_words,
        content=_bullets(spec.content),
        required=_bullets([f'"{phrase}"' for phrase in spec.required]),
        forbidden=", ".join(term.text for term in spec.forbidden) or "(none)",
        guards=_bullets(guards),
        dates=", ".join(day.isoformat() for day in spec.allowed_dates),
        verbatim_block=verbatim_block,
        feedback_block=feedback_block,
    )
    return prompt.system, user


def header(spec: DocumentSpec, patient_id: str) -> str:
    """The deterministic part of every document: dates and ids never come from the model."""
    return "\n".join(
        [
            spec.title,
            f"Date: {spec.date.isoformat()}",
            f"Patient: {patient_id} ({spec.patient_line})",
            f"Author: {spec.author}",
        ]
    )


_FENCE = re.compile(r"^```[a-z]*\n|\n```\s*$")


def render_document(spec: DocumentSpec, patient_id: str, body: str) -> str:
    """Header plus the cleaned body, with the fixed sentence put in place of the marker."""
    body = _FENCE.sub("", body.strip()).strip()
    if spec.verbatim is not None:
        if PLACEHOLDER in body:
            body = body.replace(PLACEHOLDER, spec.verbatim, 1)
        else:
            body = f"{body}\n\n{spec.verbatim}"
    return f"{header(spec, patient_id)}\n\n{body}\n"


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    body: str
    truncated: bool = False
    usage: Usage | None = None


class NoteWriter(Protocol):
    @property
    def model_id(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

    def write(self, spec: DocumentSpec, feedback: list[str]) -> Draft: ...


class BedrockNoteWriter:
    """Writes note bodies with a Bedrock model through ``BedrockChat``."""

    def __init__(self, chat: BedrockChat, prompt: Prompt) -> None:
        self._chat = chat
        self._prompt = prompt

    @property
    def model_id(self) -> str:
        return self._chat.model_id

    @property
    def prompt_version(self) -> str:
        return self._prompt.version

    def write(self, spec: DocumentSpec, feedback: list[str]) -> Draft:
        system, user = render_prompt(self._prompt, spec, feedback)
        result = self._chat.complete(
            system=system,
            prompt=user,
            max_tokens=MAX_TOKENS,
            temperature=TEMPERATURE,
            step="casegen_note",
        )
        return Draft(body=result.text, truncated=result.truncated, usage=result.usage)


class GeneratedDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: str
    text: str
    attempts: int
    spec_sha256: str
    model_id: str
    prompt_version: str
    cost_usd: float


class GenerationError(RuntimeError):
    """A document failed validation on every attempt."""


# Called after every attempt: (attempt number, usage or None, problems). Used for the cost log.
AttemptHook = Callable[[int, Usage | None, list[str]], None]


def generate_document(
    spec: DocumentSpec,
    patient_id: str,
    writer: NoteWriter,
    on_attempt: AttemptHook | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> GeneratedDocument:
    feedback: list[str] = []
    cost = 0.0
    for attempt in range(1, max_attempts + 1):
        draft = writer.write(spec, feedback)
        cost += draft.usage.cost_usd if draft.usage else 0.0
        text = render_document(spec, patient_id, draft.body)
        problems = validate_document(spec, text)
        if draft.truncated:
            problems.insert(0, "the draft was cut off; write a shorter document")
        if on_attempt is not None:
            on_attempt(attempt, draft.usage, problems)
        if not problems:
            return GeneratedDocument(
                document_id=spec.document_id,
                text=text,
                attempts=attempt,
                spec_sha256=spec.sha256(),
                model_id=writer.model_id,
                prompt_version=writer.prompt_version,
                cost_usd=cost,
            )
        feedback = problems
    raise GenerationError(
        f"{spec.document_id} failed validation {max_attempts} times; last problems: "
        + "; ".join(feedback)
    )
