"""Load the agent's prompt files from ``src/pa_agent/prompts/``.

Every prompt file starts with a ``version:`` line. The version is stored on every case and
audit event, so an eval result can always be traced to the exact prompt wording that produced
it. Chat prompts have ``# System`` and ``# User`` sections; fact guides are a plain body.

Placeholders use ``string.Template`` (``${name}``), not ``str.format``, because prompts and the
documents they carry are full of braces. ``substitute`` raises on a missing placeholder, so a
typo fails loudly instead of sending a prompt with a hole in it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template

from pa_agent.config import REPO_ROOT

PROMPT_DIR = REPO_ROOT / "src" / "pa_agent" / "prompts"


@dataclass(frozen=True)
class ChatPrompt:
    version: str
    system: Template
    user: Template


@dataclass(frozen=True)
class TextPrompt:
    version: str
    body: str


def _split_version(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if not first.startswith("version:"):
        raise ValueError(f"{path} must start with a 'version:' line")
    return first.removeprefix("version:").strip(), rest


@lru_cache(maxsize=16)
def chat_prompt(name: str, directory: Path = PROMPT_DIR) -> ChatPrompt:
    path = directory / f"{name}.md"
    version, rest = _split_version(path)
    match = re.search(r"^# System\n(.*?)^# User\n(.*)\Z", rest, re.DOTALL | re.MULTILINE)
    if match is None:
        raise ValueError(f"{path} needs '# System' and '# User' sections")
    return ChatPrompt(
        version=version,
        system=Template(match.group(1).strip()),
        user=Template(match.group(2).strip()),
    )


@lru_cache(maxsize=16)
def text_prompt(name: str, directory: Path = PROMPT_DIR) -> TextPrompt:
    version, rest = _split_version(directory / f"{name}.md")
    return TextPrompt(version=version, body=rest.strip())


def fact_guide_name(policy_id: str) -> str:
    """``NCD-240.4`` -> ``facts_ncd_240_4``."""
    return "facts_" + re.sub(r"[^a-z0-9]+", "_", policy_id.lower())
