from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from visionagent.core.models import ActionResult, DeviceInfo, NavKey, ScrollDirection, UiTree


@dataclass
class SettledCapture:
    """What a driver's on-device settle loop returns (see
    DeviceDriver.capture_settled)."""

    frames: list[bytes]  # encoded frames during the transition, in order, already thinned
    frame_times_ms: list[int]  # ms since capture started
    settled_image: bytes  # full-resolution final frame
    settle_ms: int  # time of the last visible change
    timed_out: bool  # never stopped changing within max_wait_s
    tree: UiTree  # hierarchy read right after settling
    captured: int  # frames captured before thinning


class DeviceDriver(ABC):
    """The platform seam. Android implements this over adb today; iOS implements
    it later (WebDriverAgent/idb) with zero changes to core/ or llm/.

    A driver is deliberately a closed set of named, validated operations -- there
    is no generic "run a shell command" escape hatch anywhere on this interface.
    """

    platform: str

    @abstractmethod
    def info(self) -> DeviceInfo: ...

    @abstractmethod
    def ui_tree(self) -> UiTree: ...

    @abstractmethod
    def screenshot(self) -> bytes:
        """Returns encoded image bytes of the current screen (PNG on Android;
        consumers decode with PIL rather than assuming a format)."""

    @abstractmethod
    def tap(self, x: int, y: int) -> ActionResult: ...

    @abstractmethod
    def input_text(self, text: str) -> ActionResult: ...

    @abstractmethod
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult: ...

    @abstractmethod
    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult: ...

    @abstractmethod
    def press(self, key: NavKey) -> ActionResult: ...

    @abstractmethod
    def list_packages(self) -> list[str]: ...

    @abstractmethod
    def launch_app(self, package: str) -> ActionResult: ...

    @abstractmethod
    def stop_app(self, package: str) -> ActionResult: ...

    @abstractmethod
    def current_app(self) -> str: ...

    def wait_for_settle(self, poll_interval_s: float = 0.3, max_wait_s: float = 5.0) -> UiTree:
        """Polls ui_tree() until two consecutive reads match (or the deadline hits),
        so callers don't capture state mid-animation/mid-transition."""
        import time

        deadline = time.monotonic() + max_wait_s
        previous = self.ui_tree()
        while time.monotonic() < deadline:
            time.sleep(poll_interval_s)
            current = self.ui_tree()
            if current.digest() == previous.digest():
                return current
            previous = current
        return previous

    def capture_settled(
        self, *, max_wait_s: float, stable_ms: int, diff_threshold: float, max_frames: int
    ) -> SettledCapture | None:
        """Optional fast path for audit/transition.py: capture frames on the
        device until the screen stops changing, then read the hierarchy, in
        one round trip. Return None when unavailable and the caller falls
        back to polling screenshot() itself. Same comparison contract as
        transition.thumbnail/frame_diff: grayscale 64px-wide thumbnail,
        status-bar strip cropped, mean abs diff / 255 vs diff_threshold."""
        return None
