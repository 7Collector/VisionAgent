from __future__ import annotations

from visionagent.core.frames import FrameSource
from visionagent.drivers.android.adb import AdbClient


class AdbScreencapSource(FrameSource):
    """One still frame per call via `adb exec-out screencap`. The only
    implementation for M1 -- a continuous scrcpy-backed stream can implement
    FrameSource later without touching anything in core/ or llm/."""

    def __init__(self, adb: AdbClient) -> None:
        self._adb = adb

    def capture(self) -> bytes:
        return self._adb.screencap()
