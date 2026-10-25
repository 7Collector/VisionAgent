from __future__ import annotations

from visionagent.config import uses_live_transport


def test_live_family_routes_to_live_transport() -> None:
    assert uses_live_transport("gemini-3.1-flash-live-preview")
    assert uses_live_transport("gemini-2.5-flash-native-audio-latest")


def test_robotics_streaming_routes_to_live_transport() -> None:
    # Speaks BidiGenerateContent but has no "live" in its id.
    assert uses_live_transport("gemini-robotics-er-2-streaming-preview")


def test_generate_content_models_do_not() -> None:
    assert not uses_live_transport("gemini-3.7-flash")
    assert not uses_live_transport("gemini-3-flash-preview")
    assert not uses_live_transport("gpt-5.6-luna")
