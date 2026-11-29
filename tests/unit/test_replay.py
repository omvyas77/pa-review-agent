"""Record and replay: responses come back for free, and a changed request fails loudly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pa_agent.config import load_models
from pa_agent.llm.bedrock import BedrockChat
from pa_agent.llm.replay import (
    RecordingTransport,
    ReplayTransport,
    StaleReplayError,
    request_sha256,
)
from tests.llm_fakes import ScriptedConverse, text_response


def haiku_chat(transport: object) -> BedrockChat:
    return BedrockChat(transport, load_models().models["haiku"])  # type: ignore[arg-type]


def record_two_calls(directory: Path) -> None:
    response = text_response("hello")
    response["ResponseMetadata"] = {"RequestId": "abc", "HTTPHeaders": {"date": "today"}}
    client = ScriptedConverse([response, text_response("again")])
    chat = haiku_chat(RecordingTransport(client, directory))
    chat.complete(system="s", prompt="one", max_tokens=5, step="explain_summary")
    chat.complete(system="s", prompt="two", max_tokens=5, step="explain_letter")


def test_recording_writes_numbered_files_without_response_metadata(tmp_path: Path) -> None:
    record_two_calls(tmp_path)
    names = sorted(p.name for p in tmp_path.glob("*.json"))
    assert names == ["01-explain_summary.json", "02-explain_letter.json"]
    record = json.loads((tmp_path / names[0]).read_text())
    assert record["step"] == "explain_summary"
    assert "ResponseMetadata" not in record["response"]
    assert record["request_sha256"] == request_sha256(record["request"])


def test_replay_serves_the_recorded_answers(tmp_path: Path) -> None:
    record_two_calls(tmp_path)
    replay = ReplayTransport(tmp_path)
    chat = haiku_chat(replay)
    assert chat.complete(system="s", prompt="one", max_tokens=5, step="explain_summary").text == (
        "hello"
    )
    assert replay.unused() == ["02-explain_letter.json"]
    assert chat.complete(system="s", prompt="two", max_tokens=5, step="explain_letter").text == (
        "again"
    )
    assert replay.unused() == []


def test_a_changed_prompt_makes_the_replay_stale(tmp_path: Path) -> None:
    record_two_calls(tmp_path)
    chat = haiku_chat(ReplayTransport(tmp_path, rerecord_hint="run with --record"))
    with pytest.raises(StaleReplayError, match="request changed.*--record"):
        chat.complete(system="s", prompt="one, edited", max_tokens=5, step="explain_summary")


def test_a_missing_or_reordered_call_makes_the_replay_stale(tmp_path: Path) -> None:
    record_two_calls(tmp_path)
    chat = haiku_chat(ReplayTransport(tmp_path))
    with pytest.raises(StaleReplayError, match="no recording 01-extract_facts.json"):
        chat.complete(system="s", prompt="one", max_tokens=5, step="extract_facts")
    with pytest.raises(StaleReplayError, match="no recording"):
        haiku_chat(ReplayTransport(tmp_path / "missing")).complete(
            system="s", prompt="x", max_tokens=5, step="x"
        )


def test_a_new_recording_replaces_the_old_files(tmp_path: Path) -> None:
    record_two_calls(tmp_path)
    client = ScriptedConverse([text_response("only")])
    haiku_chat(RecordingTransport(client, tmp_path)).complete(
        system="s", prompt="one", max_tokens=5, step="explain_summary"
    )
    assert [p.name for p in tmp_path.glob("*.json")] == ["01-explain_summary.json"]


def test_hash_ignores_key_order() -> None:
    assert request_sha256({"a": 1, "b": [1, 2]}) == request_sha256({"b": [1, 2], "a": 1})
    assert request_sha256({"a": 1}) != request_sha256({"a": 2})


def test_resume_reuses_matching_calls_and_records_from_the_first_change(tmp_path: Path) -> None:
    from pa_agent.llm.replay import RecordingTransport, ResumeRecordingTransport

    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    first = {"messages": ["evidence"]}
    second = {"messages": ["extract v1"]}

    class Model:
        def __init__(self) -> None:
            self.calls = 0

        def converse(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            return {"output": {"n": self.calls}}

    recorder = RecordingTransport(Model(), old_dir)
    recorder.send("evidence_loop", first)
    recorder.send("extract_facts", second)

    model = Model()
    resumed = ResumeRecordingTransport(model, new_dir, previous=old_dir)
    assert resumed.send("evidence_loop", first) == {"output": {"n": 1}}  # served from old
    assert resumed.send("extract_facts", {"messages": ["extract v2"]}) == {"output": {"n": 1}}
    assert model.calls == 1 and resumed.replayed == 1  # only the changed call was paid for
    assert sorted(p.name for p in new_dir.iterdir()) == [
        "01-evidence_loop.json",
        "02-extract_facts.json",
    ]
    replay = ReplayTransport(new_dir)
    replay.send("evidence_loop", first)
    replay.send("extract_facts", {"messages": ["extract v2"]})
    assert replay.unused() == []
