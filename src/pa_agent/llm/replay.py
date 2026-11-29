"""Record model calls once, replay them for free in tests and CI.

Record mode sends each request to Bedrock and writes the request and response to
``tests/replays/<case_id>/<NN>-<step>.json``. Replay mode serves those responses without any
network call, so ``make check`` and the CI gates can run the full agent at zero cost.

**A stale replay fails loudly.** Each file stores the SHA-256 of the exact request. If a prompt,
a tool schema, the model id or any tool output changes, the request hash changes, and replay
raises ``StaleReplayError`` naming the file and how to re-record it. Without this check, a
test could keep passing on answers to a question the agent no longer asks.

Files are numbered in call order because one step (the evidence loop) calls the model several
times; the number and the step name must both match on replay.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pa_agent.config import REPO_ROOT
from pa_agent.llm.bedrock import ConverseClient

DEFAULT_REPLAY_DIR = REPO_ROOT / "tests" / "replays"

# Response keys worth keeping. ResponseMetadata holds request ids and dates: it would make
# every recording differ for no reason.
KEPT_RESPONSE_KEYS = ("output", "stopReason", "usage", "metrics")


class StaleReplayError(RuntimeError):
    """A recorded request no longer matches what the agent sends (or no recording exists)."""


def request_sha256(request: Mapping[str, Any]) -> str:
    """Hash of the request as canonical JSON (sorted keys), so key order never matters."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _file_name(seq: int, step: str) -> str:
    return f"{seq:02d}-{step}.json"


class RecordingTransport:
    """Calls Bedrock and writes every request and response for one case."""

    def __init__(self, client: ConverseClient, directory: Path) -> None:
        self._client = client
        self.directory = directory
        self._seq = 0
        # A new recording replaces the old one: a leftover file from a longer earlier run
        # would otherwise look like an unused replay.
        directory.mkdir(parents=True, exist_ok=True)
        for old in directory.glob("*.json"):
            old.unlink()

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        response = self._client.converse(**request)
        self._seq += 1
        kept = {key: response[key] for key in KEPT_RESPONSE_KEYS if key in response}
        record = {
            "seq": self._seq,
            "step": step,
            "request_sha256": request_sha256(request),
            "request": request,
            "response": kept,
        }
        path = self.directory / _file_name(self._seq, step)
        path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        return kept


class ReplayTransport:
    """Serves recorded responses in order and checks each request against its recording."""

    def __init__(self, directory: Path, rerecord_hint: str = "") -> None:
        self.directory = directory
        self._hint = rerecord_hint or f"re-record the case into {directory}"
        self._files = sorted(directory.glob("*.json")) if directory.exists() else []
        self._seq = 0

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self._seq += 1
        expected = self.directory / _file_name(self._seq, step)
        if not expected.exists():
            raise StaleReplayError(
                f"no recording {expected.name} in {self.directory} "
                f"(call {self._seq} is step {step!r}); {self._hint}"
            )
        record = json.loads(expected.read_text(encoding="utf-8"))
        if record["request_sha256"] != request_sha256(request):
            raise StaleReplayError(
                f"{expected}: the request changed since it was recorded "
                f"(prompt, tool schema, model or tool output); {self._hint}"
            )
        response: Mapping[str, Any] = record["response"]
        return response

    def unused(self) -> list[str]:
        """Recorded files the run never asked for: the agent now makes fewer calls."""
        return [path.name for path in self._files[self._seq :]]


class ResumeRecordingTransport(RecordingTransport):
    """Re-records a case from the first call that changed, reusing the calls before it.

    While each request still hashes the same as the old recording, the old response is served
    and copied into the new recording at no cost. From the first changed request on (a new
    extraction prompt, say), every call goes to Bedrock and is recorded. The evidence loop then
    replays exactly as before, so a before/after comparison sees the same documents, and only
    the changed steps are paid for.
    """

    def __init__(self, client: ConverseClient, directory: Path, previous: Path) -> None:
        super().__init__(client, directory)
        self._previous = previous
        self._replaying = previous.is_dir()
        self.replayed = 0

    def send(self, step: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._replaying:
            old = self._previous / _file_name(self._seq + 1, step)
            if old.exists():
                record = json.loads(old.read_text(encoding="utf-8"))
                if record["request_sha256"] == request_sha256(request):
                    self._seq += 1
                    (self.directory / old.name).write_text(
                        old.read_text(encoding="utf-8"), encoding="utf-8"
                    )
                    self.replayed += 1
                    response: Mapping[str, Any] = record["response"]
                    return response
            self._replaying = False  # from here on, the conversation is new
        return super().send(step, request)
