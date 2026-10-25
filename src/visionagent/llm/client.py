from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self

from openai import APIConnectionError, APIStatusError, AsyncOpenAI

logger = logging.getLogger(__name__)

# (response_payload, fresh_frame_jpeg_or_None)
ToolCallback = Callable[[str, dict[str, Any]], Awaitable[tuple[dict[str, Any], bytes | None]]]
# Sync, non-blocking -- same contract as core.events.EventSink. Returns
# whatever queued user messages have arrived since it was last called.
MessageDrain = Callable[[], list[str]]

# Screenshots dominate request size (~60KB JPEG each); keeping every frame in
# history makes later round trips slower and pricier on long runs. The last
# _IMAGE_HISTORY_KEEP images stay; older ones are replaced by a placeholder --
# the text hierarchy remains intact, so the model never loses UI state.
_IMAGE_HISTORY_KEEP = 2
_IMAGE_PLACEHOLDER = {"type": "text", "text": "[earlier screenshot omitted]"}

# Only transport/transient failures are worth retrying -- a 4xx is a
# deterministic rejection and will fail identically every attempt.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_RETRY_BASE_DELAY_S = 0.5
_RETRY_MAX_DELAY_S = 15.0


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]
    # Gemini 3.x "thought signature" (see ai.google.dev/gemini-api/docs/thought-
    # signatures): must be echoed back on the assistant message's tool_calls or
    # the next round trip is rejected with INVALID_ARGUMENT. Empty for providers
    # that don't emit one (OpenAI, non-thinking Gemini calls).
    thought_signature: str = ""


@dataclass
class Turn:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMRequestFailed(RuntimeError):
    """Raised when a chat completion request could not be completed after
    exhausting retry attempts. Callers should end the run rather than retry
    forever."""


def _is_retryable(e: Exception) -> bool:
    if isinstance(e, APIStatusError):
        return getattr(e, "status_code", 0) in _RETRYABLE_STATUS
    return isinstance(e, APIConnectionError)


class LLMClient:
    """OpenAI-compatible LLM client that works with both OpenAI and Gemini via
    their OpenAI-compatible endpoints. Manages conversation history manually,
    handles streaming tool calls, and retries failed requests."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str | None,  # None = OpenAI default; set for Gemini
        tool_declarations: list[dict[str, Any]],
        system_instruction: str,
        max_retry_attempts: int = 3,
    ) -> None:
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url)
        self._model = model
        self._base_url = base_url
        self._system_instruction = system_instruction
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": d["name"],
                    "description": d["description"],
                    "parameters": d["parameters"],
                },
            }
            for d in tool_declarations
        ]
        self._max_retry_attempts = max_retry_attempts
        self._messages: list[dict[str, Any]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.close()

    def _request_kwargs(self) -> dict[str, Any]:
        # GPT-5.x reasoning models reject function tools on /chat/completions
        # unless reasoning_effort is explicitly 'none' (their default is not).
        # 'none' is also the lowest-latency setting, which is what an act-on-a-
        # -device loop wants.
        if self._base_url is None:
            return {"reasoning_effort": "none"}
        return {}

    async def send_goal(
        self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None
    ) -> None:
        """Sends the initial goal message with system instruction, text, hierarchy, and screenshot."""
        self._messages = [{"role": "system", "content": self._system_instruction}]

        text = f"{brief}\n\nTHIS SESSION: {goal}" if brief else f"GOAL: {goal}"
        frame_b64 = base64.b64encode(frame).decode("ascii")

        self._messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"{text}\n\nUI HIERARCHY:\n{hierarchy_text}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"}},
                ],
            }
        )

    def _prune_old_images(self) -> None:
        """Replaces all but the newest _IMAGE_HISTORY_KEEP screenshots in
        history with placeholders, so request size stays flat no matter how
        many tool calls a run accumulates."""
        image_locs: list[tuple[int, int]] = []
        for mi, msg in enumerate(self._messages):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for pi, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "image_url":
                    image_locs.append((mi, pi))
        for mi, pi in image_locs[: -_IMAGE_HISTORY_KEEP]:
            self._messages[mi]["content"][pi] = dict(_IMAGE_PLACEHOLDER)

    async def _send_with_retry(
        self,
        on_text_chunk: Callable[[str], None] | None,
    ) -> tuple[str | None, list[ToolCall]]:
        """Sends one streaming completion request and returns (text, tool_calls).
        Retries transient failures (5xx/429/connection) with exponential backoff."""
        import time

        attempts = 0
        while True:
            try:
                request_start = time.time()
                logger.info(
                    "→ LLM request: model=%s, messages=%d, tools=%d",
                    self._model,
                    len(self._messages),
                    len(self._tools),
                )

                text_chunks: list[str] = []
                # Tool calls are accumulated as deltas arrive. Grouping is by
                # call id when the delta carries one, falling back to index,
                # falling back to "the slot we're already filling": OpenAI
                # streams one id + index-fragmented argument deltas, while
                # Gemini's OpenAI-compat layer sends each whole call as its
                # own delta with index=None -- so neither key alone suffices.
                slots: list[dict[str, Any]] = []
                slots_by_id: dict[str, dict[str, Any]] = {}
                slots_by_index: dict[int, dict[str, Any]] = {}
                last_slot: dict[str, Any] | None = None

                def new_slot() -> dict[str, Any]:
                    fresh: dict[str, Any] = {"id": "", "name": "", "args": "", "sig": ""}
                    return fresh

                stream = await self._client.chat.completions.create(
                    model=self._model,
                    messages=self._messages,
                    tools=self._tools,
                    stream=True,
                    **self._request_kwargs(),
                )

                async for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta

                    if delta.content:
                        text_chunks.append(delta.content)
                        if on_text_chunk is not None:
                            on_text_chunk(delta.content)

                    for tc_delta in delta.tool_calls or []:
                        if tc_delta.id and tc_delta.id in slots_by_id:
                            slot = slots_by_id[tc_delta.id]
                        elif tc_delta.index is not None and tc_delta.index in slots_by_index:
                            slot = slots_by_index[tc_delta.index]
                        elif last_slot is not None and not tc_delta.id:
                            slot = last_slot
                        else:
                            slot = new_slot()
                            slots.append(slot)
                        if tc_delta.id:
                            if not slot["id"]:
                                slot["id"] = tc_delta.id
                            slots_by_id.setdefault(tc_delta.id, slot)
                        if tc_delta.index is not None:
                            slots_by_index.setdefault(tc_delta.index, slot)
                        google_extra = (getattr(tc_delta, "model_extra", None) or {}).get("extra_content") or {}
                        sig = (google_extra.get("google") or {}).get("thought_signature")
                        if sig:
                            slot["sig"] = sig
                        if tc_delta.function:
                            if tc_delta.function.name:
                                slot["name"] += tc_delta.function.name
                            if tc_delta.function.arguments:
                                slot["args"] += tc_delta.function.arguments
                        last_slot = slot

                text = "".join(text_chunks) or None
                tool_calls: list[ToolCall] = []
                for tc in slots:
                    try:
                        args = json.loads(tc["args"]) if tc["args"] else {}
                    except json.JSONDecodeError:
                        raise LLMRequestFailed(
                            f"model emitted malformed tool-call JSON for {tc['name']!r}"
                        ) from None
                    tool_calls.append(
                        ToolCall(id=tc["id"], name=tc["name"], args=args, thought_signature=tc["sig"])
                    )

                elapsed = time.time() - request_start
                logger.info(
                    "← LLM response: %.2fs, text=%d chars, tool_calls=%d",
                    elapsed,
                    len(text or ""),
                    len(tool_calls),
                )
                return text, tool_calls

            except (APIStatusError, APIConnectionError) as e:
                if not _is_retryable(e) or attempts >= self._max_retry_attempts:
                    raise LLMRequestFailed(
                        f"LLM request failed: {e}"
                    ) from e
                attempts += 1
                delay = min(_RETRY_BASE_DELAY_S * 2 ** (attempts - 1), _RETRY_MAX_DELAY_S)
                logger.warning(
                    "LLM request failed (%s, attempt %d/%d); retrying in %.1fs",
                    type(e).__name__,
                    attempts,
                    self._max_retry_attempts,
                    delay,
                )
                await asyncio.sleep(delay)

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: MessageDrain | None = None,
    ) -> Turn:
        """Runs one model generation turn to completion. The model may call
        several tools in sequence within a single turn -- each is dispatched
        through `on_tool_call`, whose fresh frame/hierarchy is sent back
        before generation continues. Returns once a response comes back with
        no tool calls."""
        text_parts: list[str] = []
        all_tool_calls: list[ToolCall] = []

        while True:
            text, tool_calls = await self._send_with_retry(on_text_chunk)

            if text:
                text_parts.append(text)

            if not tool_calls:
                # Assistant message with just text (or empty) -- add to history and we're done
                final_text = "".join(text_parts) or None
                if final_text or not all_tool_calls:
                    self._messages.append({"role": "assistant", "content": final_text or ""})
                return Turn(text=final_text, tool_calls=all_tool_calls)

            # Assistant called tools -- add the assistant message with
            # tool_calls. Each call's thought_signature is echoed back via
            # extra_content (Gemini 3.x rejects replayed function calls that
            # lost it); providers without one simply never see this field.
            self._messages.append(
                {
                    "role": "assistant",
                    "content": text or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": json.dumps(tc.args)},
                            # Must come after the standard keys; harmless for
                            # OpenAI (ignored), meaningful for Gemini-compat.
                            **(
                                {"extra_content": {"google": {"thought_signature": tc.thought_signature}}}
                                if tc.thought_signature
                                else {}
                            ),
                        }
                        for tc in tool_calls
                    ],
                }
            )

            # Dispatch each tool call and collect responses. Tool messages
            # stay contiguous (no user messages interleaved) -- both OpenAI
            # and Gemini's compat layer expect every tool response to follow
            # its assistant tool_calls message directly.
            frames: list[bytes] = []
            for tc in tool_calls:
                all_tool_calls.append(tc)
                response_payload, frame = await on_tool_call(tc.name, tc.args)

                self._messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(response_payload),
                    }
                )
                if frame is not None:
                    frames.append(frame)

            # Fresh screenshots + queued user notes ride in ONE user message
            # after the contiguous tool responses.
            user_notes = drain_messages() if drain_messages is not None else []
            if frames or user_notes:
                content: list[dict[str, Any]] = [
                    {"type": "text", "text": f"[User note] {msg}"} for msg in user_notes
                ]
                for frame in frames:
                    frame_b64 = base64.b64encode(frame).decode("ascii")
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"},
                        }
                    )
                self._messages.append({"role": "user", "content": content})

            self._prune_old_images()
