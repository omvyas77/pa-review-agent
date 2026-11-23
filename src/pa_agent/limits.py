"""Daily caps: at most N agent runs (and N policy questions) per UTC day (BUILD_PLAN Phase 6).

The API Gateway stage throttle (5 requests per second, burst 10) stops a burst; this stops a
slow, steady drain of the model budget. Every run costs about $0.02, so the default cap of 200
bounds the agent's model spend near $4 a day however the URL leaks.

The counter is one DynamoDB item per name and day (``cases#2026-11-23``) in ``pa_counters``,
incremented with a single conditional ``UpdateItem``:

    ADD #count :one   IF attribute_not_exists(#count) OR #count < :cap

DynamoDB applies the condition and the increment atomically, so 50 concurrent submits can
never take 201 slots: the 201st update fails its condition. A refused request doesn't
increment anything. Items carry an ``expires_at`` time (two days later), and the table's TTL
deletes old days by itself.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

CASES = "cases"
QUESTIONS = "questions"


def utc_today() -> date:
    return datetime.now(UTC).date()


class DailyCounter(Protocol):
    def take(self, name: str, cap: int) -> bool:
        """Count one use of ``name`` today; False (and nothing counted) if ``cap`` is reached."""
        ...

    def used(self, name: str) -> int: ...


class UpdateTable(Protocol):
    def update_item(self, **kwargs: Any) -> Any: ...

    def get_item(self, **kwargs: Any) -> Any: ...


class DynamoDailyCounter:
    def __init__(self, table: UpdateTable, today: Callable[[], date] = utc_today) -> None:
        self._table = table
        self._today = today

    def _key(self, name: str) -> dict[str, str]:
        return {"counter_id": f"{name}#{self._today().isoformat()}"}

    def take(self, name: str, cap: int) -> bool:
        from botocore.exceptions import ClientError

        if cap <= 0:
            return False
        expires = datetime.combine(self._today() + timedelta(days=2), datetime.min.time(), UTC)
        try:
            self._table.update_item(
                Key=self._key(name),
                UpdateExpression="ADD #count :one SET #expires = if_not_exists(#expires, :expires)",
                ConditionExpression="attribute_not_exists(#count) OR #count < :cap",
                ExpressionAttributeNames={"#count": "count", "#expires": "expires_at"},
                ExpressionAttributeValues={
                    ":one": 1,
                    ":cap": cap,
                    ":expires": int(expires.timestamp()),
                },
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def used(self, name: str) -> int:
        item = self._table.get_item(Key=self._key(name), ConsistentRead=True).get("Item")
        return 0 if item is None else int(item["count"])


class MemoryDailyCounter:
    """The same rule in a dict, for ``make api`` and tests."""

    def __init__(self, today: Callable[[], date] = utc_today) -> None:
        self._today = today
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def take(self, name: str, cap: int) -> bool:
        key = f"{name}#{self._today().isoformat()}"
        with self._lock:
            if self._counts.get(key, 0) >= cap:
                return False
            self._counts[key] = self._counts.get(key, 0) + 1
            return True

    def used(self, name: str) -> int:
        with self._lock:
            return self._counts.get(f"{name}#{self._today().isoformat()}", 0)
