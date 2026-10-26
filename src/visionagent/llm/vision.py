from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Protocol

from openai import APIConnectionError, APIStatusError, AsyncOpenAI

from visionagent.config import uses_live_transport

# One-shot "look at these images, answer in JSON" calls -- what the audit's
# judge and navigator need, as opposed to the tool-calling turn loop the
# AgentSession transports (client.py / gemini.py / live.py) implement.


class VisionModelError(RuntimeError):
    """The request failed after retries, or the reply wasn't usable JSON.
    Audit code catches this per call and records a note -- one failed model
    review must never abort the audit."""


class VisionModel(Protocol):
    model: str

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        """Sends `prompt` plus `images` (JPEG/PNG bytes, in order) and returns
        the reply parsed as a JSON object. Raises VisionModelError."""
        ...


# -- implementation ------------------------------------------------------------

logger = logging.getLogger(__name__)

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# Same policy as llm/client.py: only transient failures are retried -- a 4xx
# is a deterministic rejection that would fail identically every attempt.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_RETRY_BASE_DELAY_S = 1.0
_RETRY_MAX_DELAY_S = 30.0
_sleep = asyncio.sleep  # seam for tests


def _image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg"


def _image_part(data: bytes) -> dict[str, Any]:
    b64 = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{_image_mime(data)};base64,{b64}"}}


def parse_json_object(text: str) -> dict[str, Any]:
    """Tolerant JSON-object extraction: models wrap replies in ``` fences or
    add a sentence before/after despite json_object mode. Takes the outermost
    {...} span. Raises VisionModelError if nothing parses to a dict."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else ""
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise VisionModelError(f"model reply contained no JSON object: {text[:200]!r}")
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as e:
        raise VisionModelError(f"model reply was not valid JSON ({e}): {text[:200]!r}") from e
    if not isinstance(parsed, dict):
        raise VisionModelError("model reply JSON was not an object")
    return parsed


def _retry_hint_s(e: Exception) -> float | None:
    response = getattr(e, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        value = headers.get("retry-after")
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_retryable(e: Exception) -> bool:
    if isinstance(e, APIStatusError):
        return getattr(e, "status_code", 0) in _RETRYABLE_STATUS
    return isinstance(e, APIConnectionError)


class OpenAICompatVisionModel:
    """VisionModel over an OpenAI-compatible chat-completions endpoint
    (OpenAI itself, or Gemini's compat layer when base_url is set) --
    non-streaming, one request per call, JSON-object response format."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str | None,
        max_retries: int = 3,
        timeout_s: float = 120,
        *,
        client: Any | None = None,  # injectable AsyncOpenAI-shaped object (tests)
    ) -> None:
        self.model = model
        self._base_url = base_url
        self._max_retries = max_retries
        self._client = client or AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s)

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        content.extend(_image_part(img) for img in images)
        messages.append({"role": "user", "content": content})

        # Unlike llm/client.py, no reasoning_effort override: that client
        # forces 'none' only because GPT-5.x rejects function tools otherwise.
        # There are no tools here, and judgement quality is the point, so the
        # provider default stands.
        attempts = 0
        while True:
            try:
                response = await self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    response_format={"type": "json_object"},
                )
                break
            except (APIStatusError, APIConnectionError) as e:
                if not _is_retryable(e) or attempts >= self._max_retries:
                    raise VisionModelError(f"vision request to {self.model} failed: {e}") from e
                attempts += 1
                delay = min(_RETRY_BASE_DELAY_S * 2 ** (attempts - 1), _RETRY_MAX_DELAY_S)
                hint = _retry_hint_s(e)
                if hint is not None:
                    delay = min(max(delay, hint), _RETRY_MAX_DELAY_S)
                logger.warning(
                    "vision request failed (%s, attempt %d/%d); retrying in %.1fs",
                    type(e).__name__, attempts, self._max_retries, delay,
                )
                await _sleep(delay)

        choices = getattr(response, "choices", None) or []
        text = choices[0].message.content if choices else None
        if not text:
            raise VisionModelError(f"{self.model} returned an empty reply")
        return parse_json_object(text)

    async def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is not None:
            await close()


def make_vision_model(model_id: str, *, gemini_api_key: str, openai_api_key: str) -> VisionModel:
    """Routes a model id the same way core/runner.py does for the agent
    loop, minus the Live transport (a websocket session can't do a one-shot
    JSON review)."""
    if uses_live_transport(model_id):
        raise ValueError(f"{model_id}: live/streaming models can't do one-shot JSON review")
    if model_id.startswith("gemini"):
        if not gemini_api_key:
            raise ValueError(f"GEMINI_API_KEY is not set but model {model_id} needs it (see .env.example).")
        return OpenAICompatVisionModel(api_key=gemini_api_key, model=model_id, base_url=GEMINI_OPENAI_BASE_URL)
    if not openai_api_key:
        raise ValueError(f"OPENAI_API_KEY is not set but model {model_id} needs it (see .env.example).")
    return OpenAICompatVisionModel(api_key=openai_api_key, model=model_id, base_url=None)
