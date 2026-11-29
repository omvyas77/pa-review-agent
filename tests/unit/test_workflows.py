"""The GitHub workflows' safety properties, read from the files (no GitHub calls)."""

from __future__ import annotations

import re
from typing import Any

import yaml

from pa_agent.config import REPO_ROOT

WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def workflow(name: str) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


def make_recipe(target: str) -> str:
    text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(rf"^{target}:\n((?:\t.*\n?|.*\\\n)+)", text, re.MULTILINE)
    assert match, target
    return match.group(1)


def test_the_nightly_eval_runs_on_a_schedule_and_by_hand_with_oidc_only() -> None:
    flow = workflow("eval-live.yml")
    triggers = flow[True]  # YAML 1.1 reads the key "on" as True
    assert set(triggers) == {"workflow_dispatch", "schedule"}  # never on pull requests
    assert triggers["schedule"][0]["cron"] == "17 8 * * *"
    assert flow["permissions"] == {"contents": "read", "id-token": "write"}
    steps = flow["jobs"]["smoke"]["steps"]
    [aws] = [s for s in steps if str(s.get("uses", "")).startswith("aws-actions/")]
    assert aws["with"]["role-to-assume"] == "${{ vars.PA_EVAL_ROLE_ARN }}"
    assert "aws-access-key-id" not in aws["with"]  # no stored keys, ever
    assert any(s.get("run") == "make eval-nightly" for s in steps)
    text = (WORKFLOWS / "eval-live.yml").read_text(encoding="utf-8")
    assert "secrets." not in text


def test_the_nightly_target_is_the_smoke_set_with_the_gates_and_a_cap() -> None:
    recipe = make_recipe("eval-nightly")
    for flag in ("--mode live", "--cases smoke", "--gates", "--max-usd 1", "--model haiku"):
        assert flag in recipe
