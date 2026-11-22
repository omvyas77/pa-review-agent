"""Structured JSON logs carry the SPEC section 11 fields, in a stable order."""

from __future__ import annotations

import json
import logging

from pa_agent.logs import JsonFormatter, configure_json_logging, log_event


def test_log_line_is_json_with_known_fields_first() -> None:
    record = logging.LogRecord("pa", logging.INFO, __file__, 1, "note_written", None, None)
    record.fields = {"document_id": "doc-1", "cost_usd": 0.002, "case_id": "C-A2-01"}
    line = json.loads(JsonFormatter().format(record))
    assert list(line)[:6] == ["ts", "level", "logger", "event", "case_id", "cost_usd"]
    assert line["event"] == "note_written" and line["document_id"] == "doc-1"


def test_log_event_passes_fields_through(caplog: object) -> None:
    logger = logging.getLogger("pa.test")
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger.addHandler(Keep())
    logger.setLevel(logging.INFO)
    log_event(logger, "step_done", case_id="X-1-01", tokens_in=10)
    assert records[0].fields == {"case_id": "X-1-01", "tokens_in": 10}  # type: ignore[attr-defined]


def test_configure_installs_one_json_handler() -> None:
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        configure_json_logging()
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
    finally:
        root.handlers[:], _ = saved
        root.setLevel(saved[1])
