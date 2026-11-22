"""Structured JSON logs (SPEC section 11).

One JSON object per line, so CloudWatch Logs Insights (and ``jq`` locally) can filter by
``case_id`` or sum ``cost_usd`` without parsing free text. Document text is never logged:
pass document ids and lengths instead.

Usage::

    log = logging.getLogger(__name__)
    log_event(log, "note_generated", case_id="C-A2-01", tokens_in=812, cost_usd=0.0031)
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

# The fields SPEC section 11 names, in a stable order; anything else follows them.
KNOWN_FIELDS = (
    "case_id",
    "step",
    "event",
    "model_id",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "latency_ms",
    "prompt_version",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, Any] = getattr(record, "fields", {})
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        for key in KNOWN_FIELDS:
            if key in fields:
                payload[key] = fields[key]
        payload.update({k: v for k, v in fields.items() if k not in payload})
        return json.dumps(payload, default=str)


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Log one structured event; ``fields`` become top-level JSON keys."""
    logger.log(level, event, extra={"fields": fields})


def configure_json_logging(level: int = logging.INFO) -> None:
    """For CLI entry points only; library code never configures logging."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
