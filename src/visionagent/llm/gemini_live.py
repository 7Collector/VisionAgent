from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self

from google import genai
from google.genai import types
from google.genai.live import ConnectionClosed

logger = logging.getLogger(__name__)

# (response_payload, fresh_frame_jpeg_or_None)
ToolCallback = Callable[[str, dict[str, Any]], Awaitable[tuple[dict[str, Any], bytes | None]]]


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class Turn:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LiveSessionDropped(RuntimeError):
    """Raised when the Live session could not be recovered after exhausting
    reconnect attempts. Callers should end the run rather than retry forever."""


def _function_declarations(tool_declarations: list[dict[str, Any]]) -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name=d["name"],
            description=d["description"],
            parameters_json_schema=d["parameters"],
        )
        for d in tool_declarations
    ]


class GeminiLiveClient:
    """Owns one Live API connection's lifecycle -- connect, send, receive, and
    reconnect-with-context-replay if the websocket drops. `core/session.py`
    talks only to this class, never to the raw google.genai session, so the
    turn loop stays free of transport-recovery concerns.
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        tool_declarations: list[dict[str, Any]],
        system_instruction: str,
        max_reconnect_attempts: int = 3,
    ) -> None:
        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._config = types.LiveConnectConfig(
            # gemini-3.1-flash-live-preview rejects response_modalities=[TEXT]
            # outright (1007 "combination of response modalities not
            # supported"). AUDIO is the only modality it accepts; we discard
            # the audio itself and read the model's words back out of
            # output_audio_transcription instead.
            response_modalities=[types.Modality.AUDIO],
            output_audio_transcription=types.AudioTranscriptionConfig(),
            system_instruction=system_instruction,
            tools=[types.Tool(function_declarations=_function_declarations(tool_declarations))],
        )
        self._max_reconnect_attempts = max_reconnect_attempts
        self._session_cm: Any = None
        self._session: Any = None
        # Replay log of every Content turn we've sent, so a dropped connection
        # can be re-established with the model's context intact.
        self._history: list[types.Content] = []
        # Last state a tool response carried, so a reconnect mid-run can
        # re-anchor the model instead of resuming blind.
        self._last_frame: bytes | None = None
        self._last_hierarchy_text: str = ""

    async def __aenter__(self) -> Self:
        await self._connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session_cm is not None:
            await self._session_cm.__aexit__(*exc_info)

    async def _connect(self) -> None:
        self._session_cm = self._client.aio.live.connect(model=self._model, config=self._config)
        self._session = await self._session_cm.__aenter__()

    async def _reconnect(self) -> None:
        logger.warning("Live session dropped; reconnecting and replaying %d turn(s)", len(self._history))
        if self._session_cm is not None:
            try:
                await self._session_cm.__aexit__(None, None, None)
            except Exception:  # best-effort close of the dead connection
                logger.debug("Ignoring error while closing dropped Live session", exc_info=True)
        await self._connect()
        if self._history:
            await self._session.send_client_content(turns=list(self._history), turn_complete=False)
        if self._last_frame is not None:
            reanchor = types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=(
                            "The connection dropped and has been re-established. "
                            "Here is the current state -- continue the test from here.\n\n"
                            f"UI HIERARCHY:\n{self._last_hierarchy_text}"
                        )
                    ),
                    types.Part.from_bytes(data=self._last_frame, mime_type="image/jpeg"),
                ],
            )
            await self._session.send_client_content(turns=reanchor)

    def _record_state(self, frame: bytes | None, hierarchy_text: str) -> None:
        if frame is not None:
            self._last_frame = frame
        self._last_hierarchy_text = hierarchy_text

    async def send_goal(self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None) -> None:
        # `brief` (project mission/instructions/credentials/prior-session recap,
        # see core/projects.py's render_brief) is folded into this same Content
        # rather than sent as a separate turn, so it rides along in _history and
        # is automatically replayed by _reconnect -- no separate re-anchor logic
        # needed for it.
        text = f"{brief}\n\nTHIS SESSION: {goal}" if brief else f"GOAL: {goal}"
        content = types.Content(
            role="user",
            parts=[
                types.Part(text=f"{text}\n\nUI HIERARCHY:\n{hierarchy_text}"),
                types.Part.from_bytes(data=frame, mime_type="image/jpeg"),
            ],
        )
        self._history.append(content)
        self._record_state(frame, hierarchy_text)
        await self._send_with_reconnect(lambda: self._session.send_client_content(turns=content))

    async def _send_with_reconnect(self, send: Callable[[], Awaitable[None]]) -> None:
        attempts = 0
        while True:
            try:
                await send()
                return
            except ConnectionClosed:
                attempts += 1
                if attempts > self._max_reconnect_attempts:
                    raise LiveSessionDropped(
                        f"Live session could not be recovered after {attempts} attempt(s)"
                    )
                await self._reconnect()

    async def run_turn(
        self, on_tool_call: ToolCallback, on_text_chunk: Callable[[str], None] | None = None
    ) -> Turn:
        """Runs one model generation turn to completion. The model may call
        several tools in sequence within a single turn -- each is dispatched
        through `on_tool_call`, whose fresh frame/hierarchy is sent back before
        generation continues. Returns once the server signals turn_complete.

        `on_text_chunk`, if given, fires synchronously for each output
        transcription fragment as it streams in (not just the accumulated
        text in the returned Turn) -- used for live commentary in the web UI.
        """
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        attempts = 0
        while True:
            try:
                async for message in self._session.receive():
                    transcription = (
                        message.server_content.output_transcription if message.server_content else None
                    )
                    if transcription and transcription.text:
                        text_parts.append(transcription.text)
                        if on_text_chunk is not None:
                            on_text_chunk(transcription.text)
                    if message.tool_call and message.tool_call.function_calls:
                        for fc in message.tool_call.function_calls:
                            call_id = fc.id or ""
                            name = fc.name or ""
                            args = fc.args or {}
                            tool_calls.append(ToolCall(id=call_id, name=name, args=args))

                            response_payload, frame = await on_tool_call(name, args)
                            hierarchy_text = str(response_payload.get("ui_hierarchy", ""))
                            self._record_state(frame, hierarchy_text)

                            if frame is not None:
                                # `media=` serializes to the deprecated
                                # `realtime_input.media_chunks` wire field,
                                # which this model now rejects with a 1007.
                                # `video=` is the documented field for image
                                # frames sent this way.
                                await self._send_with_reconnect(
                                    lambda f=frame: self._session.send_realtime_input(
                                        video=types.Blob(data=f, mime_type="image/jpeg")
                                    )
                                )
                            await self._send_with_reconnect(
                                lambda cid=call_id, n=name, p=response_payload: self._session.send_tool_response(
                                    function_responses=types.FunctionResponse(id=cid, name=n, response=p)
                                )
                            )
                return Turn(text="".join(text_parts) or None, tool_calls=tool_calls)
            except ConnectionClosed:
                attempts += 1
                if attempts > self._max_reconnect_attempts:
                    raise LiveSessionDropped(
                        f"Live session could not be recovered after {attempts} attempt(s)"
                    )
                await self._reconnect()
