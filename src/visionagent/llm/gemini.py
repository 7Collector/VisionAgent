from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self

import httpx
from google import genai
from google.genai import errors, types

logger = logging.getLogger(__name__)

# (response_payload, fresh_frame_jpeg_or_None)
ToolCallback = Callable[[str, dict[str, Any]], Awaitable[tuple[dict[str, Any], bytes | None]]]
# Sync, non-blocking -- same contract as core.events.EventSink. Returns
# whatever queued user messages have arrived since it was last called.
MessageDrain = Callable[[], list[str]]


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Turn:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class GeminiRequestFailed(RuntimeError):
    """Raised when a generateContent request could not be completed after
    exhausting retry attempts. Callers should end the run rather than retry
    forever."""


def _function_declarations(tool_declarations: list[dict[str, Any]]) -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name=d["name"],
            description=d["description"],
            parameters_json_schema=d["parameters"],
        )
        for d in tool_declarations
    ]


class GeminiClient:
    """Owns one chat session against the standard generateContent API --
    builds each request, drives the manual (AFC-disabled) tool-calling loop,
    and retries a failed request in place. `core/session.py` talks only to
    this class, never to the raw google.genai chat, so transport-recovery
    concerns stay out of the turn loop.
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        tool_declarations: list[dict[str, Any]],
        system_instruction: str,
        max_retry_attempts: int = 3,
    ) -> None:
        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=[types.Tool(function_declarations=_function_declarations(tool_declarations))],
            # We drive tool dispatch ourselves through on_tool_call (device
            # actions, screenshots) -- the SDK has no callable to
            # auto-invoke anyway since we only pass declarative
            # FunctionDeclarations, but disabling AFC is documented and
            # deterministic rather than incidental.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        self._max_retry_attempts = max_retry_attempts
        self._chat: Any = None
        self._pending_parts: list[types.Part] = []

    async def __aenter__(self) -> Self:
        self._chat = self._client.aio.chats.create(model=self._model, config=self._config)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._client.aio.aclose()

    async def send_goal(self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None) -> None:
        # `brief` (project mission/instructions/credentials/prior-session
        # recap, see core/projects.py's render_brief) rides in the same
        # Content as the goal -- the SDK-managed chat history absorbs it like
        # any other turn, no separate re-anchor logic needed.
        text = f"{brief}\n\nTHIS SESSION: {goal}" if brief else f"GOAL: {goal}"
        self._pending_parts = [
            types.Part(text=f"{text}\n\nUI HIERARCHY:\n{hierarchy_text}"),
            types.Part.from_bytes(data=frame, mime_type="image/jpeg"),
        ]

    async def _send_with_retry(
        self, parts: list[types.Part], on_text_chunk: Callable[[str], None] | None
    ) -> list[types.Part]:
        """Sends one round trip and returns the accumulated response parts.
        Retries the same call in place -- there's no persistent connection to
        drop, and the SDK only commits a turn to chat history after a call
        fully completes (confirmed by reading AsyncChat.send_message_stream),
        so a failed attempt hasn't touched history and retrying is safe."""
        attempts = 0
        while True:
            try:
                response_parts: list[types.Part] = []
                stream = await self._chat.send_message_stream(parts)
                async for chunk in stream:
                    if not chunk.candidates or not chunk.candidates[0].content:
                        continue
                    for part in chunk.candidates[0].content.parts or []:
                        response_parts.append(part)
                        if part.text and on_text_chunk is not None:
                            on_text_chunk(part.text)
                return response_parts
            except (errors.ServerError, httpx.TransportError) as e:
                attempts += 1
                if attempts > self._max_retry_attempts:
                    raise GeminiRequestFailed(
                        f"Gemini request could not be completed after {attempts} attempt(s)"
                    ) from e
                logger.warning(
                    "Gemini request failed (attempt %d/%d); retrying", attempts, self._max_retry_attempts
                )

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: MessageDrain | None = None,
    ) -> Turn:
        """Runs one model generation turn to completion. The model may call
        several tools in sequence within a single turn -- each is dispatched
        through `on_tool_call`, whose fresh frame/hierarchy is sent back
        (along with anything `drain_messages` returns) before generation
        continues. Returns once a response comes back with no function calls.

        `on_text_chunk`, if given, fires synchronously for each streamed text
        delta as it arrives (not just the accumulated text in the returned
        Turn) -- used for live commentary in the web UI.
        """
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        parts = self._pending_parts
        while True:
            response_parts = await self._send_with_retry(parts, on_text_chunk)
            function_call_parts = [p for p in response_parts if p.function_call is not None]
            text_parts.extend(p.text for p in response_parts if p.text)

            if not function_call_parts:
                return Turn(text="".join(text_parts) or None, tool_calls=tool_calls)

            next_parts: list[types.Part] = []
            for part in function_call_parts:
                fc = part.function_call
                assert fc is not None
                call_id = fc.id or ""
                name = fc.name or ""
                args = fc.args or {}
                tool_calls.append(ToolCall(id=call_id, name=name, args=args))

                response_payload, frame = await on_tool_call(name, args)
                next_parts.append(
                    types.Part(
                        function_response=types.FunctionResponse(id=call_id, name=name, response=response_payload)
                    )
                )
                if frame is not None:
                    next_parts.append(types.Part.from_bytes(data=frame, mime_type="image/jpeg"))

            if drain_messages is not None:
                next_parts.extend(types.Part(text=f"[User note] {msg}") for msg in drain_messages())

            parts = next_parts
