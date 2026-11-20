"""Smoke tests: the package imports, settings load, and the model table validates."""

from pathlib import Path

import pytest
from pydantic import ValidationError

import pa_agent
from pa_agent.config import Settings, load_models

SETTING_NAMES = [
    "AWS_PROFILE",
    "AWS_REGION",
    "PA_MODEL_DEFAULT",
    "PA_MODEL_JUDGE",
    "PA_LLM_MODE",
    "PA_MAX_TOOL_CALLS",
    "PA_MAX_TOKENS",
    "PA_TOOL_BACKEND",
]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove settings the developer's shell may export, so defaults are what we test."""
    for name in SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_package_imports() -> None:
    assert pa_agent.__version__


def test_settings_defaults(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    assert settings.aws_profile == "pa-dev"
    assert settings.aws_region == "us-east-1"
    assert settings.pa_model_default == "haiku"
    assert settings.pa_llm_mode == "live"
    assert settings.pa_max_tool_calls == 12
    assert settings.pa_tool_backend == "local"


def test_settings_read_environment(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("PA_MAX_TOOL_CALLS", "8")
    clean_env.setenv("PA_LLM_MODE", "replay")
    settings = Settings(_env_file=None)
    assert settings.pa_max_tool_calls == 8
    assert settings.pa_llm_mode == "replay"


def test_settings_reject_unknown_mode(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("PA_LLM_MODE", "yolo")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_models_yaml_loads() -> None:
    config = load_models()
    assert {"haiku", "sonnet", "nova-pro", "nova-lite"} <= config.models.keys()
    assert config.embeddings["titan-v2"].dimensions == 1024


def test_default_model_and_judge_differ_in_family(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    config = load_models()
    generator = config.models[settings.pa_model_default]
    judge = config.models[settings.pa_model_judge]
    assert generator.family != judge.family


def test_models_yaml_rejects_unknown_keys(tmp_path: Path) -> None:
    bad = tmp_path / "models.yaml"
    bad.write_text(
        "models:\n"
        "  haiku: {model_id: x, family: anthropic, input: 1, output: 1, inputt: 2}\n"
        "embeddings: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_models(bad)
