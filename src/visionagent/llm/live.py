from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Self

import websockets.exceptions
from google import genai
from google.genai import errors, types

from visionagent.llm.client import LLMRequestFailed, MessageDrain, ToolCall, ToolCallback, Turn

logger = logging.getLogger(__name__)

# Only transport/transient failures are worth retrying -- a 4xx (bad key,
# unknown model, rejected config) is deterministic and will fail identically.
_RETRYABLE_CONNECT_ERRORS = (
    errors.ServerError,
    websockets.exceptions.WebSocketException,
    ConnectionError,
    OSError,
)
_RETRY_BASE_DELAY_S = 0.5
_RETRY_MAX_DELAY_S = 15.0


def _function_declarations(tool_declarations: list[dict[str, Any]]) -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name=d["name"],
            description=d["description"],
            parameters_json_schema=d["parameters"],
        )
        for d in tool_declarations
    ]


def _wants_audio_output(model_id: str) -> bool:
    """Modality families, verified against the real API (each rejects the
    other with close code 1007): `*-live-*`/native-audio models are
    audio-to-audio -- they reject response_modalities=[TEXT] and speak their
    commentary, which reaches the agent loop as text via
    output_audio_transcription. Everything else on the bidi transport (e.g.
    gemini-robotics-er-2-streaming-preview) rejects [AUDIO] and wants plain
    TEXT out."""
    return "live" in model_id or "native-audio" in model_id


class LiveClient:
    """Owns one WebSocket session against the Gemini Live API
    (`client.aio.live.connect`, BidiGenerateContent). Duck-type-compatible
    with LLMClient/GeminiClient -- `core/session.py` talks only to this
    surface, never to the raw live session, so transport-recovery concerns
    stay out of the turn loop.

    Protocol notes that shape this class (Gemini 3.x Flash Live):
    - `send_client_content` is allowed ONLY to seed initial history, and only
      when the connect config sets history_config.initial_history_in_client_
      content=True. Everything after that (text notes, screenshots) goes
      through `send_realtime_input`.
    - Function results MUST go through `send_tool_response` (matched by call
      id); they can't carry binary parts, so each fresh post-action frame is
      sent as a realtime-input media chunk *before* the tool response that
      unblocks generation -- the screenshot is already in context when the
      model resumes.
    - Sessions are stateful and capped (~10 min by default);
      context_window_compression lifts the cap for long missions and
      session_resumption gives us a handle to rejoin with if the socket drops
      mid-run.
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        tool_declarations: list[dict[str, Any]],
        system_instruction: str,
        max_retry_attempts: int = 3,
        max_reconnects: int = 3,
    ) -> None:
        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._max_retry_attempts = max_retry_attempts
        self._max_reconnects = max_reconnects
        config_kwargs: dict[str, Any] = {
            "system_instruction": system_instruction,
            "tools": [types.Tool(function_declarations=_function_declarations(tool_declarations))],
            # Required for 3.x Live models: without it send_client_content is
            # rejected, so there'd be no way to seed the goal + first frame.
            "history_config": types.HistoryConfig(initial_history_in_client_content=True),
            # Long-horizon missions: sliding-window compression keeps the
            # session alive past the default ~10 min cap instead of dying
            # mid-run; resumption hands out handles we can reconnect with.
            "context_window_compression": types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            "session_resumption": types.SessionResumptionConfig(),
            # Injected text notes / screenshots must NOT count as barge-in
            # activity -- with the default START_OF_ACTIVITY_INTERRUPTS the
            # server cancels the very tool call we're responding to when a
            # [User note] rides along with it.
            "realtime_input_config": types.RealtimeInputConfig(
                activity_handling=types.ActivityHandling.NO_INTERRUPTION
            ),
        }
        if _wants_audio_output(model):
            config_kwargs["response_modalities"] = [types.Modality.AUDIO]
            config_kwargs["output_audio_transcription"] = types.AudioTranscriptionConfig()
        else:
            config_kwargs["response_modalities"] = [types.Modality.TEXT]
        self._base_config = types.LiveConnectConfig(**config_kwargs)
        self._session: Any = None
        self._session_cm: Any = None
        self._messages: Any = None  # async iterator of LiveServerMessage
        self._resumption_handle: str | None = None

    async def __aenter__(self) -> Self:
        await self._connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                logger.debug("Ignoring error while closing live session", exc_info=True)
            self._session = None
            self._messages = None
        if self._session_cm is not None:
            try:
                await self._session_cm.__aexit__(*exc_info)
            except Exception:
                logger.debug("Ignoring error while exiting live connect context", exc_info=True)
            self._session_cm = None
        await self._client.aio.aclose()

    async def _connect(self, handle: str | None = None) -> None:
        """Opens the websocket (retrying transient failures in place). With a
        resumption handle, the server restores the conversation from its last
        checkpoint instead of starting fresh."""
        config = self._base_config
        if handle:
            config = config.model_copy(
                update={"session_resumption": types.SessionResumptionConfig(handle=handle)}
            )
        attempts = 0
        while True:
            try:
                # live.connect() returns an async context manager, not a
                # coroutine -- enter it manually so reconnects can happen
                # outside of an `async with` block.
                self._session_cm = self._client.aio.live.connect(model=self._model, config=config)
                self._session = await self._session_cm.__aenter__()
                self._messages = self._session.receive().__aiter__()
                logger.info("Live API session open (model=%s, resumed=%s)", self._model, bool(handle))
                return
            except _RETRYABLE_CONNECT_ERRORS as e:
                attempts += 1
                if attempts > self._max_retry_attempts:
                    raise LLMRequestFailed(
                        f"Live API connection could not be established after {attempts} attempt(s)"
                    ) from e
                delay = min(_RETRY_BASE_DELAY_S * 2 ** (attempts - 1), _RETRY_MAX_DELAY_S)
                logger.warning(
                    "Live API connect failed (%s, attempt %d/%d); retrying in %.1fs",
                    type(e).__name__,
                    attempts,
                    self._max_retry_attempts,
                    delay,
                )
                await asyncio.sleep(delay)

    async def send_goal(self, goal: str, frame: bytes, hierarchy_text: str, brief: str | None = None) -> None:
        # Same brief folding as the other transports; this seeds initial
        # history via the one send_client_content the protocol allows.
        text = f"{brief}\n\nTHIS SESSION: {goal}" if brief else f"GOAL: {goal}"
        parts: list[types.Part] = [types.Part(text=f"{text}\n\nUI HIERARCHY:\n{hierarchy_text}")]
        if frame:
            parts.append(types.Part.from_bytes(data=frame, mime_type="image/jpeg"))
        await self._session.send_client_content(
            turns=types.Content(role="user", parts=parts),
            turn_complete=True,
        )

    async def run_turn(
        self,
        on_tool_call: ToolCallback,
        on_text_chunk: Callable[[str], None] | None = None,
        drain_messages: MessageDrain | None = None,
    ) -> Turn:
        """Runs one model generation turn to completion over the websocket.

        Unlike generateContent there is one long-lived receive loop: tool-call
        requests arrive as messages mid-turn, each batch is dispatched
        sequentially through `on_tool_call`, and generation resumes off the
        matching `send_tool_response`. Returns once the server reports
        turn_complete with nothing pending.
        """
        text_parts: list[str] = []
        all_calls: list[ToolCall] = []
        reconnects_left = self._max_reconnects

        while True:
            try:
                message = await self._messages.__anext__()
            except StopAsyncIteration:
                # receive() exhausted without an explicit turn_complete --
                # treat the exchange as finished with whatever we gathered.
                return Turn(text="".join(text_parts) or None, tool_calls=all_calls)
            except (*_RETRYABLE_CONNECT_ERRORS, errors.APIError) as e:
                # The websocket dropped mid-session (protocol-level kills can
                # surface as APIError, e.g. code 1007). Resume from the latest
                # checkpoint if the server gave us one; otherwise state is
                # unrecoverable and the run ends like any other LLM failure.
                if reconnects_left <= 0 or self._resumption_handle is None:
                    raise LLMRequestFailed(f"Live API session lost: {e}") from e
                reconnects_left -= 1
                logger.warning("Live API session dropped (%s); resuming from checkpoint", type(e).__name__)
                await self._connect(handle=self._resumption_handle)
                continue

            if message.tool_call is not None:
                calls = message.tool_call.function_calls or []
                function_responses: list[types.FunctionResponse] = []
                frames: list[bytes] = []
                for fc in calls:
                    call = ToolCall(id=fc.id or "", name=fc.name or "", args=dict(fc.args or {}))
                    all_calls.append(call)
                    payload, frame = await on_tool_call(call.name, call.args)
                    function_responses.append(
                        types.FunctionResponse(id=call.id, name=call.name, response=payload)
                    )
                    if frame is not None:
                        frames.append(frame)

                # Post-action screenshots ride ahead of the tool response
                # (realtime input can't interrupt anything here -- generation
                # is parked awaiting the response). NOTE: frames go via
                # `video=` -- `media=` serializes to realtime_input.
                # media_chunks, which current Live models reject outright
                # ("deprecated").
                for frame in frames:
                    await self._session.send_realtime_input(
                        video=types.Blob(data=frame, mime_type="image/jpeg")
                    )
                # Queued user notes fold into the first function response --
                # realtime-input TEXT still counts as user activity and cuts
                # off the model's in-flight reply even with NO_INTERRUPTION,
                # while the tool-response channel is transactional.
                if drain_messages is not None and function_responses:
                    notes = drain_messages()
                    if notes:
                        function_responses[0].response["user_note"] = " ".join(
                            f"[User note] {note}" for note in notes
                        )
                await self._session.send_tool_response(function_responses=function_responses)
                continue

            if message.tool_call_cancellation is not None:
                logger.warning("Live API cancelled tool calls: %s", message.tool_call_cancellation.ids)
                continue

            content = message.server_content
            if content is not None:
                if content.model_turn is not None:
                    for part in content.model_turn.parts or []:
                        if part.text:
                            text_parts.append(part.text)
                            if on_text_chunk is not None:
                                on_text_chunk(part.text)
                # Native-audio models emit their words here rather than as
                # model_turn text parts -- this is the usual commentary path.
                transcript = content.output_transcription
                if transcript is not None and transcript.text:
                    text_parts.append(transcript.text)
                    if on_text_chunk is not None:
                        on_text_chunk(transcript.text)
                if content.interrupted:
                    logger.info("Live API model turn was interrupted")
                if content.turn_complete:
                    return Turn(text="".join(text_parts) or None, tool_calls=all_calls)

            if message.go_away is not None:
                # Server warns the connection dies soon; keep working until it
                # actually drops, then the resume path above rejoins us.
                logger.warning("Live API GoAway received: %s", getattr(message.go_away, "time_left", None))

            update = message.session_resumption_update
            if update is not None and update.resumable and update.new_handle:
                self._resumption_handle = update.new_handle
