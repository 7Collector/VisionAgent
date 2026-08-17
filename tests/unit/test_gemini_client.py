from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors

from visionagent.llm.gemini import GeminiClient, GeminiRequestFailed, _function_declarations


def test_function_declarations_builds_json_schema_functions() -> None:
    decls = _function_declarations(
        [
            {
                "name": "tap",
                "description": "Tap an element",
                "parameters": {"type": "object", "properties": {"element_id": {"type": "integer"}}},
            }
        ]
    )
    assert len(decls) == 1
    assert decls[0].name == "tap"
    assert decls[0].description == "Tap an element"
    assert decls[0].parameters_json_schema == {
        "type": "object",
        "properties": {"element_id": {"type": "integer"}},
    }


def _text_part(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, function_call=None)


def _function_call_part(call_id: str, name: str, args: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(text=None, function_call=SimpleNamespace(id=call_id, name=name, args=args))


def _chunk(parts: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts))])


class FakeStream:
    """Stands in for the async iterator AsyncChat.send_message_stream yields."""

    def __init__(self, chunks: list[SimpleNamespace]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> Any:
        return self._gen()

    async def _gen(self) -> Any:
        for chunk in self._chunks:
            yield chunk


class FakeChat:
    """Stands in for AsyncChat -- only the surface GeminiClient calls
    (send_message_stream) is faked, same boundary AdbClient's injectable
    Runner and AgentSession's fake client fake in the rest of this repo."""

    def __init__(self, responses: list[list[SimpleNamespace]]) -> None:
        self._responses = responses
        self.received_parts: list[Any] = []

    async def send_message_stream(self, parts: Any) -> FakeStream:
        self.received_parts.append(parts)
        return FakeStream(self._responses.pop(0))


class FlakyChat:
    """Fails send_message_stream `fail_times` times with `exc`, then succeeds."""

    def __init__(self, fail_times: int, exc: Exception, final_chunks: list[SimpleNamespace]) -> None:
        self.fail_times = fail_times
        self.exc = exc
        self.final_chunks = final_chunks
        self.attempts = 0

    async def send_message_stream(self, parts: Any) -> FakeStream:
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise self.exc
        return FakeStream(self.final_chunks)


def make_client() -> GeminiClient:
    return GeminiClient(
        api_key="unused",
        model="gemini-3.6-flash",
        tool_declarations=[{"name": "tap", "description": "Tap", "parameters": {"type": "object"}}],
        system_instruction="be a good agent",
    )


class TestRunTurn:
    async def test_no_function_calls_returns_immediately(self) -> None:
        client = make_client()
        client._chat = FakeChat([[_chunk([_text_part("all done")])]])
        await client.send_goal("goal", b"frame", "hierarchy")

        turn = await client.run_turn(on_tool_call=None)

        assert turn.text == "all done"
        assert turn.tool_calls == []

    async def test_function_call_round_trips_through_on_tool_call(self) -> None:
        client = make_client()
        client._chat = FakeChat(
            [
                [_chunk([_function_call_part("call-1", "tap", {"element_id": 3})])],
                [_chunk([_text_part("tapped, done")])],
            ]
        )
        await client.send_goal("goal", b"frame", "hierarchy")

        calls: list[tuple[str, dict[str, Any]]] = []

        async def on_tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            calls.append((name, args))
            return {"ok": True}, b"new-frame"

        turn = await client.run_turn(on_tool_call=on_tool_call)

        assert calls == [("tap", {"element_id": 3})]
        assert turn.text == "tapped, done"
        assert turn.tool_calls[0].id == "call-1"
        assert turn.tool_calls[0].name == "tap"

    async def test_drain_messages_appended_to_next_round_trip(self) -> None:
        client = make_client()
        fake_chat = FakeChat(
            [
                [_chunk([_function_call_part("call-1", "tap", {})])],
                [_chunk([_text_part("done")])],
            ]
        )
        client._chat = fake_chat
        await client.send_goal("goal", b"frame", "hierarchy")

        async def on_tool_call(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            return {"ok": True}, None

        def drain_messages() -> list[str]:
            return ["hello from the user"]

        await client.run_turn(on_tool_call=on_tool_call, drain_messages=drain_messages)

        second_round_parts = fake_chat.received_parts[1]
        texts = [p.text for p in second_round_parts if getattr(p, "text", None)]
        assert any("hello from the user" in t for t in texts)


class TestRetry:
    async def test_retries_transient_server_error_then_succeeds(self) -> None:
        client = make_client()
        client._chat = FlakyChat(
            fail_times=2, exc=errors.ServerError(500, {}), final_chunks=[_chunk([_text_part("recovered")])]
        )
        await client.send_goal("goal", b"frame", "hierarchy")

        turn = await client.run_turn(on_tool_call=None)

        assert turn.text == "recovered"
        assert client._chat.attempts == 3

    async def test_exhausting_retries_raises_gemini_request_failed(self) -> None:
        client = GeminiClient(
            api_key="unused",
            model="gemini-3.6-flash",
            tool_declarations=[],
            system_instruction="be a good agent",
            max_retry_attempts=2,
        )
        client._chat = FlakyChat(
            fail_times=10, exc=errors.ServerError(500, {}), final_chunks=[_chunk([_text_part("unreachable")])]
        )
        await client.send_goal("goal", b"frame", "hierarchy")

        with pytest.raises(GeminiRequestFailed):
            await client.run_turn(on_tool_call=None)
