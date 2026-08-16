from __future__ import annotations

import asyncio

from visionagent.core.events import RunEvent


class RunEventBus:
    """Fan-out of one run's RunEvents to every connected WS client. Each
    subscriber gets its own queue so a slow client can't block others -- or
    the run itself, since AgentSession's on_event callback is sync and must
    never block on delivery.
    """

    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue[RunEvent | None]] = []
        self._history: list[RunEvent] = []
        self._closed = False

    def publish(self, event: RunEvent) -> None:
        self._history.append(event)
        for queue in self._subscribers:
            queue.put_nowait(event)

    def subscribe(self) -> asyncio.Queue[RunEvent | None]:
        """A new subscriber gets replayed the full history first (so joining
        mid-run still shows everything so far), then live events."""
        queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        for event in self._history:
            queue.put_nowait(event)
        if self._closed:
            queue.put_nowait(None)
        else:
            self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[RunEvent | None]) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    def close(self) -> None:
        """Marks the run finished; every subscriber's queue gets a None
        sentinel so their WS handlers know to stop waiting."""
        self._closed = True
        for queue in self._subscribers:
            queue.put_nowait(None)
        self._subscribers.clear()
