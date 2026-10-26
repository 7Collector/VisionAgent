from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageStat

from visionagent.core.device import DeviceDriver
from visionagent.core.models import ActionResult, UiTree

# Act, then settle by watching screenshots rather than polling the hierarchy.
#
# A `uiautomator dump` costs ~1s+ and only says "the tree stopped changing";
# a screencap is cheaper, sees motion the tree can't (animations, image
# loads), and the frames it produces double as the burst the judge reviews
# for animation quality. Comparison runs on a tiny grayscale thumbnail with
# the status bar cropped off, so a ticking clock never counts as "changing".

logger = logging.getLogger(__name__)

THUMB_WIDTH = 64
STATUS_BAR_FRACTION = 0.04


@dataclass
class TransitionCapture:
    result: ActionResult
    frames: list[bytes]  # encoded images captured during the transition, in order
    frame_times_ms: list[int]  # ms since the action returned
    settled_image: bytes  # last frame (full-res, raw encoded bytes)
    settle_ms: int
    tree: UiTree  # one ui_tree() call after settling
    timed_out: bool  # never stopped changing within max_wait_s
    captured: int = 0  # frames captured before thinning (0 = same as len(frames))


def thumbnail(image_bytes: bytes) -> Image.Image | None:
    """Small grayscale thumbnail with the status-bar strip removed; None if
    the bytes don't decode (works for PNG and JPEG alike)."""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        img.draft("L", (THUMB_WIDTH * 2, THUMB_WIDTH * 4))  # JPEG fast path; no-op for PNG
        img = img.convert("L")
    except Exception:  # noqa: BLE001 -- caller falls back to byte equality
        return None
    w, h = img.size
    if w < 1 or h < 2:
        return img
    top = int(h * STATUS_BAR_FRACTION)
    img = img.crop((0, top, w, h))
    tw = min(THUMB_WIDTH, w)
    th = max(1, round(img.height * tw / w))
    return img.resize((tw, th), Image.BILINEAR)


def frame_diff(a: Image.Image | None, b: Image.Image | None, raw_a: bytes, raw_b: bytes) -> float:
    """Mean absolute pixel difference normalized to 0..1. Undecodable frames
    fall back to byte equality; a size change (rotation) is a full change."""
    if a is None or b is None:
        return 0.0 if raw_a == raw_b else 1.0
    if a.size != b.size:
        return 1.0
    diff = ImageChops.difference(a, b)
    return ImageStat.Stat(diff).mean[0] / 255.0


def thin_frames(n: int, max_frames: int) -> list[int]:
    """Indices of at most `max_frames` evenly spaced frames out of n, always
    including the first and the last."""
    if n <= max_frames:
        return list(range(n))
    if max_frames <= 1:
        return [n - 1]
    picked = sorted({round(i * (n - 1) / (max_frames - 1)) for i in range(max_frames)})
    return picked


def capture_transition(
    driver: DeviceDriver,
    act: Callable[[], ActionResult],
    *,
    max_wait_s: float = 4.0,
    stable_frames: int = 2,
    diff_threshold: float = 0.004,
    max_frames: int = 12,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_interval_s: float = 0.05,
    stable_ms: int = 300,
) -> TransitionCapture:
    """Runs `act`, then screenshots until `stable_frames` consecutive frame
    diffs are <= diff_threshold (or max_wait_s passes), then reads the
    hierarchy once. If `act` fails, returns a single-frame capture of the
    current screen. Screencap latency mostly paces the loop; poll_interval_s
    is a small extra pause so a very fast driver doesn't declare "settled"
    before a delayed animation has even started.

    If the driver has an on-device settle loop (DeviceDriver.capture_settled,
    e.g. the Android probe), that runs instead: same comparison, but frames
    are captured at device speed and there's no per-frame round trip, so
    "stable" is a duration (`stable_ms`) rather than a frame count."""
    result = act()
    if result.ok:
        fast = driver.capture_settled(
            max_wait_s=max_wait_s, stable_ms=stable_ms, diff_threshold=diff_threshold, max_frames=max_frames
        )
        if fast is not None:
            return TransitionCapture(
                result=result,
                frames=fast.frames,
                frame_times_ms=fast.frame_times_ms,
                settled_image=fast.settled_image,
                settle_ms=fast.settle_ms,
                tree=fast.tree,
                timed_out=fast.timed_out,
                captured=fast.captured,
            )
    start = clock()
    if not result.ok:
        image = driver.screenshot()
        return TransitionCapture(
            result=result,
            frames=[image],
            frame_times_ms=[int((clock() - start) * 1000)],
            settled_image=image,
            settle_ms=0,
            tree=driver.ui_tree(),
            timed_out=False,
        )

    frames: list[bytes] = []
    times: list[int] = []
    prev_thumb: Image.Image | None = None
    stable = 0
    last_change_ms = 0
    timed_out = False
    while True:
        image = driver.screenshot()
        now_ms = int((clock() - start) * 1000)
        thumb = thumbnail(image)
        if frames:
            d = frame_diff(prev_thumb, thumb, frames[-1], image)
            if d <= diff_threshold:
                stable += 1
            else:
                stable = 0
                last_change_ms = now_ms
        frames.append(image)
        times.append(now_ms)
        prev_thumb = thumb
        if stable >= stable_frames:
            break
        if clock() - start >= max_wait_s:
            timed_out = True
            last_change_ms = now_ms
            break
        if poll_interval_s > 0:
            sleep(poll_interval_s)

    keep = thin_frames(len(frames), max_frames)
    return TransitionCapture(
        result=result,
        frames=[frames[i] for i in keep],
        frame_times_ms=[times[i] for i in keep],
        settled_image=frames[-1],
        settle_ms=last_change_ms,
        tree=driver.ui_tree(),
        timed_out=timed_out,
        captured=len(frames),
    )


def observe_screen(driver: DeviceDriver, **kwargs: object) -> TransitionCapture:
    """capture_transition with no action -- the initial settle after a launch."""
    return capture_transition(driver, lambda: ActionResult(ok=True), **kwargs)  # type: ignore[arg-type]
