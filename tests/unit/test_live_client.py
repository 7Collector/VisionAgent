from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import websockets.exceptions
from google.genai import errors as genai_errors

from visionagent.llm.client import LLMRequestFailed
from visionagent.llm.live import LiveClient


class _FakeConnectCm:
    """live.connect() returns an async context manager, not a coroutine."""

    def __init__(self, session: FakeLiveSession) -> None:
        self.session = session

    async def __aenter__(self) -> FakeLiveSession:
        return self.session

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def make_client(**kwargs: Any) -> LiveClient:
    defaults: dict[str, Any] = {
        "api_key": "unused",
        "model": "gemini-3.1-flash-live-preview",
        "tool_declarations": [{"name": "tap", "description": "Tap", "parameters": {"type": "object"}}],
        "system_instruction": "be a good agent",
    }
    defaults.update(kwargs)
    return LiveClient(**defaults)


def _server_content(
    model_turn: Any = None, turn_complete: bool = False, output_transcription: Any = None
) -> SimpleNamespace:
    return SimpleNamespace(
        model_turn=model_turn,
        turn_complete=turn_complete,
        interrupted=False,
        output_transcription=output_transcription,
    )


def _message(**overrides: Any) -> SimpleNamespace:
    # Mirrors LiveServerMessage's field set -- every attribute is always
    # present on the real object (None unless that message kind fired), so
    # the fake must be equally total.
    base: dict[str, Any] = {
        "setup_complete": None,
        "server_content": None,
        "tool_call": None,
        "tool_call_cancellation": None,
        "usage_metadata": None,
        "go_away": None,
        "session_resumption_update": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _text_message(text: str) -> SimpleNamespace:
    part = SimpleNamespace(text=text)
    return _message(server_content=_server_content(model_turn=SimpleNamespace(parts=[part])))


def _turn_complete() -> SimpleNamespace:
    return _message(server_content=_server_content(turn_complete=True))


def _tool_call_message(calls: list[SimpleNamespace]) -> SimpleNamespace:
    return _message(tool_call=SimpleNamespace(function_calls=calls))


def _function_call(call_id: str, name: str, args: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(id=call_id, name=name, args=args)


class FakeLiveSession:
    """Stands in for google.genai live.AsyncSession -- only the surface
    LiveClient touches is faked (send_client_content / send_realtime_input /
    send_tool_response / receive / close), same injectable-transport pattern
    as AdbClient's Runner and GeminiClient's FakeChat in this repo."""

    def __init__(self, messages: list[SimpleNamespace]) -> None:
        self._messages = list(messages)
        self.client_contents: list[dict[str, Any]] = []
        self.realtime_inputs: list[dict[str, Any]] = []
        self.tool_responses: list[list[dict[str, Any]]] = []
        self.closed = False

    async def send_client_content(self, *, turns: Any, turn_complete: bool) -> None:
        self.client_contents.append({"turns": turns, "turn_complete": turn_complete})

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.realtime_inputs.append(kwargs)

    async def send_tool_response(self, *, function_responses: Any) -> None:
        self.tool_responses.append(list(function_responses))

    async def receive(self) -> Any:
        for message in self._messages:
            yield message

    async def close(self) -> None:
        self.closed = True


class TestRunTurn:
    async def test_text_only_turn_returns_on_turn_complete(self) -> None:
        client = make_client()
        session = FakeLiveSession([_text_message("hello "), _text_message("world"), _turn_complete()])
        client._session = session
        client._messages = session.receive().__aiter__()

        chunks: list[str] = []
        turn = await client.run_turn(on_tool_call=None, on_text_chunk=chunks.append)

        assert turn.text == "hello world"
        assert turn.tool_calls == []
        assert chunks == ["hello ", "world"]

    async def test_output_transcription_streams_as_commentary(self) -> None:
        # Native-audio models deliver their words via output_transcription,
        # not model_turn text parts -- that's the path on_text_chunk relies on.
        client = make_client()
        session = FakeLiveSession(
            [
                _message(
                    server_content=_server_content(output_transcription=SimpleNamespace(text="Tapping Go. "))
                ),
                _message(server_content=_server_content(turn_complete=True)),
            ]
        )
        client._session = session
        client._messages = session.receive().__aiter__()

        chunks: list[str] = []
        turn = await client.run_turn(on_tool_call=None, on_text_chunk=chunks.append)

        assert turn.text == "Tapping Go. "
        assert chunks == ["Tapping Go. "]

    async def test_tool_call_dispatches_and_responds_with_screenshot_before_result(self) -> None:
        client = make_client()
        session = FakeLiveSession(
            [
                _tool_call_message([_function_call("call-1", "tap", {"element_id": 3})]),
                _turn_complete(),
            ]
        )
        client._session = session
        client._messages = session.receive().__aiter__()
        calls: list[tuple[str, dict[str, Any]]] = []

        async def on_tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            calls.append((name, args))
            return {"ok": True}, b"fresh-frame"

        turn = await client.run_turn(on_tool_call=on_tool_call)

        assert calls == [("tap", {"element_id": 3})]
        # Screenshot rides realtime input (video= -- media_chunks is
        # rejected by current Live models)...
        media = [r["video"] for r in session.realtime_inputs if "video" in r]
        assert len(media) == 1 and media[0].data == b"fresh-frame"
        # ...and the function response carries the payload matched by id.
        assert len(session.tool_responses) == 1
        fr = session.tool_responses[0][0]
        assert (fr.id, fr.name, fr.response) == ("call-1", "tap", {"ok": True})
        assert turn.tool_calls[0].id == "call-1"
        assert turn.tool_calls[0].name == "tap"

    async def test_batched_tool_calls_get_one_tool_response(self) -> None:
        client = make_client()
        batch = [_function_call("a", "tap", {}), _function_call("b", "scroll", {"direction": "down"})]
        session = FakeLiveSession([_tool_call_message(batch), _turn_complete()])
        client._session = session
        client._messages = session.receive().__aiter__()

        dispatched: list[str] = []

        async def on_tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            dispatched.append(name)
            return {"ok": True}, None

        await client.run_turn(on_tool_call=on_tool_call)

        assert dispatched == ["tap", "scroll"]
        assert len(session.tool_responses) == 1
        assert [fr.id for fr in session.tool_responses[0]] == ["a", "b"]

    async def test_drain_messages_fold_into_first_function_response(self) -> None:
        # Realtime-input TEXT counts as user activity and interrupts the
        # model's in-flight reply, so notes must ride the tool-response
        # channel instead -- folded into the first response payload.
        client = make_client()
        batch = [_function_call("a", "tap", {}), _function_call("b", "scroll", {})]
        session = FakeLiveSession([_tool_call_message(batch), _turn_complete()])
        client._session = session
        client._messages = session.receive().__aiter__()

        async def on_tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            return {"ok": True}, None

        await client.run_turn(on_tool_call=on_tool_call, drain_messages=lambda: ["look at the nav bar"])

        assert not any("text" in r for r in session.realtime_inputs)
        first = session.tool_responses[0][0]
        second = session.tool_responses[0][1]
        assert first.response["user_note"] == "[User note] look at the nav bar"
        assert "user_note" not in second.response

    async def test_cancellation_is_ignored_not_fatal(self) -> None:
        cancel = _message(tool_call_cancellation=SimpleNamespace(ids=["gone"]))
        client = make_client()
        session = FakeLiveSession([cancel, _turn_complete()])
        client._session = session
        client._messages = session.receive().__aiter__()

        turn = await client.run_turn(on_tool_call=None)
        assert turn.text is None


class TestResumption:
    async def test_resumable_updates_are_tracked(self) -> None:
        update = _message(session_resumption_update=SimpleNamespace(resumable=True, new_handle="handle-7"))
        stale = _message(session_resumption_update=SimpleNamespace(resumable=False, new_handle=""))
        client = make_client()
        session = FakeLiveSession([update, stale, _turn_complete()])
        client._session = session
        client._messages = session.receive().__aiter__()

        await client.run_turn(on_tool_call=None)

        assert client._resumption_handle == "handle-7"

    async def test_dropped_socket_resumes_from_checkpoint_and_continues(self) -> None:
        session = FakeLiveSession([_turn_complete()])

        class FakeConnect:
            def __init__(self) -> None:
                self.handles: list[str | None] = []

            def connect(self, *, model: Any, config: Any) -> _FakeConnectCm:
                self.handles.append(config.session_resumption.handle)
                return _FakeConnectCm(session)

        fake_connect = FakeConnect()
        client = make_client(max_reconnects=2)
        client._resumption_handle = "handle-1"
        client._client = SimpleNamespace(aio=SimpleNamespace(live=fake_connect))

        class DyingIterator:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.used = False

            def __anext__(self) -> Any:
                if not self.used:
                    self.used = True
                    raise websockets.exceptions.ConnectionClosed(None, None)
                return self._inner.__anext__()

        # First receive dies mid-stream; after resume, _connect installs a
        # fresh iterator from the same scripted session.
        client._messages = DyingIterator(session.receive().__aiter__())

        turn = await client.run_turn(on_tool_call=None)

        assert fake_connect.handles == ["handle-1"]
        assert turn.tool_calls == []

    async def test_drop_without_handle_raises_llm_request_failed(self) -> None:
        client = make_client()

        class DyingIterator:
            def __anext__(self) -> Any:
                raise websockets.exceptions.ConnectionClosed(None, None)

        client._messages = DyingIterator()

        with pytest.raises(LLMRequestFailed):
            await client.run_turn(on_tool_call=None)


class TestConnect:
    async def test_audio_family_gets_audio_modality_plus_transcription(self) -> None:
        client = make_client(model="gemini-3.1-flash-live-preview")
        assert client._base_config.response_modalities == ["AUDIO"]
        assert client._base_config.output_audio_transcription is not None

    async def test_text_out_streaming_family_gets_text_modality(self) -> None:
        # gemini-robotics-er-2-streaming-preview rejects AUDIO (close 1007);
        # its words arrive via output_transcription regardless.
        client = make_client(model="gemini-robotics-er-2-streaming-preview")
        assert client._base_config.response_modalities == ["TEXT"]
        assert client._base_config.output_audio_transcription is None

    async def test_native_audio_alias_counts_as_audio_family(self) -> None:
        client = make_client(model="gemini-2.5-flash-native-audio-latest")
        assert client._base_config.response_modalities == ["AUDIO"]

    async def test_connect_retries_transient_failure_then_opens(self) -> None:
        client = make_client(max_retry_attempts=3)
        attempts = 0

        class FlakyConnect:
            def connect(self, *args: Any, **kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise ConnectionError("boom")
                return _FakeConnectCm(FakeLiveSession([]))

        class FakeAio:
            live = FlakyConnect()

        client._client = SimpleNamespace(aio=FakeAio())

        await client._connect()

        assert attempts == 3

    async def test_connect_exhausting_retries_raises(self) -> None:
        client = make_client(max_retry_attempts=1)

        class DeadConnect:
            def connect(self, *args: Any, **kwargs: Any) -> Any:
                raise genai_errors.ServerError(500, {})

        class FakeAio:
            live = DeadConnect()

        client._client = SimpleNamespace(aio=FakeAio())

        with pytest.raises(LLMRequestFailed):
            await client._connect()


class TestSendGoal:
    async def test_goal_seeds_history_with_brief_hierarchy_and_frame(self) -> None:
        client = make_client()
        session = FakeLiveSession([])
        client._session = session

        await client.send_goal("log in", b"frame-bytes", "[1] Button", brief="MISSION: test the app")

        assert len(session.client_contents) == 1
        sent = session.client_contents[0]
        assert sent["turn_complete"] is True
        content = sent["turns"]
        text_part = content.parts[0].text
        image_part = content.parts[1]
        assert "MISSION: test the app" in text_part
        assert "THIS SESSION: log in" in text_part
        assert "UI HIERARCHY:" in text_part and "[1] Button" in text_part
        assert image_part.inline_data.data == b"frame-bytes"

    async def test_close_is_tolerant_of_already_dead_socket(self) -> None:
        client = make_client()
        session = FakeLiveSession([])

        async def broken_close() -> None:
            raise websockets.exceptions.ConnectionClosed(None, None)

        session.close = broken_close  # type: ignore[method-assign]
        client._session = session

        await client.__aexit__(None, None, None)

        assert client._session is None
