from __future__ import annotations

import time
from collections.abc import Callable
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class RunEventType(str, Enum):
    RUN_STARTED = "run_started"
    MODEL_TEXT = "model_text"
    TOOL_CALL_STARTED = "tool_call_started"
    TOOL_CALL_FINISHED = "tool_call_finished"
    FINDING = "finding"
    PLAN_UPDATED = "plan_updated"
    RUN_FINISHED = "run_finished"
    USER_MESSAGE = "user_message"


class RunEvent(BaseModel):
    """One observable moment in a run. `data` is a loose dict per event type
    (mirrors how TraceEntry/RunOutcome are kept simple in core/models.py)
    rather than a rigid union -- consumers (the web layer) key off `type`."""

    type: RunEventType
    timestamp: float = Field(default_factory=time.time)
    data: dict[str, Any] = Field(default_factory=dict)


# Sync, non-blocking callback -- AgentSession calls this inline from its own
# async loop, so implementations must not block (e.g. Queue.put_nowait, not a
# network call). Defaults to None everywhere, so passing nothing is zero-cost.
EventSink = Callable[[RunEvent], None]
