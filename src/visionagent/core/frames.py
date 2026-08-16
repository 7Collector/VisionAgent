from __future__ import annotations

from abc import ABC, abstractmethod


class FrameSource(ABC):
    """Visual capture seam. M1 ships AdbScreencapSource (one still per action).
    A continuous scrcpy-backed streaming source can implement this later without
    touching core/session.py.
    """

    @abstractmethod
    def capture(self) -> bytes:
        """Returns a single JPEG frame of the current screen."""
