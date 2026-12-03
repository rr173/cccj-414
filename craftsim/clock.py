"""Deterministic logical clock and ID allocator (simulation-friendly)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict

BASE = datetime(2026, 12, 3, 8, 0, 0, tzinfo=timezone.utc)


class Clock:
    """One tick per observation; deterministic across runs."""

    def __init__(self, start: datetime = BASE, step_seconds: int = 1):
        self._now = start
        self._step = timedelta(seconds=step_seconds)

    def tick(self) -> str:
        self._now = self._now + self._step
        return self._now.isoformat().replace("+00:00", "Z")

    def peek(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")


class IdAllocator:
    def __init__(self) -> None:
        self._counters: Dict[str, int] = {}

    def next(self, prefix: str) -> str:
        n = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = n
        return f"{prefix}-{n:04d}"
