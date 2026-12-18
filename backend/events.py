"""Event logging and SSE broadcast utilities (TRD Section 9)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class RunEvent:
    id: int
    ts: str
    type: str
    phase: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "type": self.type,
            "phase": self.phase,
            "message": self.message,
            "data": self.data,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


class EventBus:
    """Writes run events to events.jsonl and pushes them to live SSE subscribers."""

    def __init__(self, run_id: str, log_path: Path) -> None:
        self.run_id = run_id
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._counter = 0
        self._events: list[RunEvent] = []
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[RunEvent | None]]] = []

    @property
    def events(self) -> list[RunEvent]:
        return list(self._events)

    def emit(
        self,
        event_type: str,
        phase: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> RunEvent:
        self._counter += 1
        event = RunEvent(
            id=self._counter,
            ts=datetime.now(timezone.utc).isoformat(),
            type=event_type,
            phase=phase,
            message=message,
            data=data or {},
        )
        self._events.append(event)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(event.to_json() + "\n")

        for loop, queue in list(self._subscribers):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                pass
        return event

    def close(self) -> None:
        """Signal end-of-stream to all active subscribers."""
        for loop, queue in list(self._subscribers):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except RuntimeError:
                pass

    def subscribe(self) -> tuple[list[RunEvent], asyncio.Queue[RunEvent | None]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        self._subscribers.append((loop, queue))
        return list(self._events), queue

    def unsubscribe(self, queue: asyncio.Queue[RunEvent | None]) -> None:
        self._subscribers = [(l, q) for (l, q) in self._subscribers if q is not queue]


def load_events_from_file(log_path: Path) -> list[dict[str, Any]]:
    """Read stored events from a JSONL file for replay or inspection."""
    events: list[dict[str, Any]] = []
    if not log_path.exists():
        return events
    with log_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events
