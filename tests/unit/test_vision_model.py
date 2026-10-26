from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import APIConnectionError, APIStatusError
from PIL import Image

from visionagent.llm import vision
from visionagent.llm.vision import (
    GEMINI_OPENAI_BASE_URL,
    OpenAICompatVisionModel,
    VisionModelError,
    make_vision_model,
    parse_json_object,
)

_REQ = httpx.Request("POST", "https://example.test/v1/chat/completions")


def _status_error(code: int, headers: dict[str, str] | None = None) -> APIStatusError:
    return APIStatusError(
        f"HTTP {code}", response=httpx.Response(code, request=_REQ, headers=headers or {}), body=None
    )


def _reply(text: str | None) -> Any:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


class FakeCompletions:
    """Pops one scripted outcome per create() call: an Exception is raised,
    anything else is returned as the response text."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self.script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _reply(outcome)


class FakeClient:
    def __init__(self, script: list[Any]) -> None:
        self.completions = FakeCompletions(script)
        self.chat = SimpleNamespace(completions=self.completions)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(vision, "_sleep", fake_sleep)
    return recorded


def _model(script: list[Any], base_url: str | None = None) -> tuple[OpenAICompatVisionModel, FakeClient]:
    client = FakeClient(script)
    return OpenAICompatVisionModel("key", "test-model", base_url, client=client), client


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (0, 0, 255)).save(buf, format="JPEG")
    return buf.getvalue()


class TestParseJson:
    def test_plain_object(self) -> None:
        assert parse_json_object('{"a": 1}') == {"a": 1}

    def test_strips_code_fences(self) -> None:
        assert parse_json_object('```json\n{"findings": []}\n```') == {"findings": []}

    def test_takes_outermost_object_from_prose(self) -> None:
        text = 'Sure! Here you go: {"findings": [{"title": "x", "meta": {"k": 1}}]} Hope that helps.'
        assert parse_json_object(text) == {"findings": [{"title": "x", "meta": {"k": 1}}]}

    def test_no_object_raises(self) -> None:
        with pytest.raises(VisionModelError):
            parse_json_object("no json here")

    def test_invalid_json_raises(self) -> None:
        with pytest.raises(VisionModelError):
            parse_json_object("{not: valid}")


class TestGenerateJson:
    async def test_request_shape_and_image_encoding(self, sleeps: list[float]) -> None:
        model, client = _model(['{"ok": true}'])
        png, jpeg = _png(), _jpeg()
        result = await model.generate_json("look", [png, jpeg], system="be strict")

        assert result == {"ok": True}
        call = client.completions.calls[0]
        assert call["model"] == "test-model"
        assert call["response_format"] == {"type": "json_object"}
        assert "reasoning_effort" not in call  # judgement quality: provider default
        assert call["messages"][0] == {"role": "system", "content": "be strict"}
        content = call["messages"][1]["content"]
        assert content[0] == {"type": "text", "text": "look"}
        png_url = content[1]["image_url"]["url"]
        jpeg_url = content[2]["image_url"]["url"]
        assert png_url.startswith("data:image/png;base64,")
        assert jpeg_url.startswith("data:image/jpeg;base64,")
        assert base64.b64decode(png_url.split(",", 1)[1]) == png

    async def test_no_system_message_when_empty(self, sleeps: list[float]) -> None:
        model, client = _model(['{"a": 1}'])
        await model.generate_json("p", [])
        assert [m["role"] for m in client.completions.calls[0]["messages"]] == ["user"]

    async def test_fenced_reply_parsed(self, sleeps: list[float]) -> None:
        model, _ = _model(['```json\n{"findings": [1]}\n```'])
        assert await model.generate_json("p", []) == {"findings": [1]}

    async def test_retries_transient_errors_then_succeeds(self, sleeps: list[float]) -> None:
        model, client = _model([_status_error(503), APIConnectionError(request=_REQ), '{"a": 1}'])
        assert await model.generate_json("p", []) == {"a": 1}
        assert len(client.completions.calls) == 3
        assert len(sleeps) == 2
        assert sleeps[1] > sleeps[0]  # exponential backoff

    async def test_honours_numeric_retry_after(self, sleeps: list[float]) -> None:
        model, _ = _model([_status_error(429, {"retry-after": "7"}), '{"a": 1}'])
        await model.generate_json("p", [])
        assert sleeps == [7.0]

    async def test_gives_up_after_max_retries(self, sleeps: list[float]) -> None:
        model, client = _model([_status_error(500)] * 4)
        with pytest.raises(VisionModelError):
            await model.generate_json("p", [])
        assert len(client.completions.calls) == 4  # 1 + 3 retries

    async def test_non_retryable_error_fails_immediately(self, sleeps: list[float]) -> None:
        model, client = _model([_status_error(400), '{"a": 1}'])
        with pytest.raises(VisionModelError):
            await model.generate_json("p", [])
        assert len(client.completions.calls) == 1
        assert sleeps == []

    async def test_empty_reply_raises(self, sleeps: list[float]) -> None:
        model, _ = _model([None])
        with pytest.raises(VisionModelError):
            await model.generate_json("p", [])

    async def test_close_closes_client(self) -> None:
        model, client = _model([])
        await model.close()
        assert client.closed


class TestMakeVisionModel:
    def test_gemini_routes_to_compat_endpoint(self) -> None:
        m = make_vision_model("gemini-3.7-flash", gemini_api_key="g", openai_api_key="")
        assert isinstance(m, OpenAICompatVisionModel)
        assert m.model == "gemini-3.7-flash"
        assert m._base_url == GEMINI_OPENAI_BASE_URL

    def test_other_ids_route_to_openai(self) -> None:
        m = make_vision_model("gpt-5.6-luna", gemini_api_key="", openai_api_key="o")
        assert isinstance(m, OpenAICompatVisionModel)
        assert m._base_url is None

    def test_live_models_rejected(self) -> None:
        with pytest.raises(ValueError, match="one-shot"):
            make_vision_model("gemini-3.1-flash-live-preview", gemini_api_key="g", openai_api_key="o")

    def test_missing_gemini_key(self) -> None:
        with pytest.raises(ValueError, match="GEMINI_API_KEY"):
            make_vision_model("gemini-3.7-flash", gemini_api_key="", openai_api_key="o")

    def test_missing_openai_key(self) -> None:
        with pytest.raises(ValueError, match="OPENAI_API_KEY"):
            make_vision_model("gpt-5.6-luna", gemini_api_key="g", openai_api_key="")
