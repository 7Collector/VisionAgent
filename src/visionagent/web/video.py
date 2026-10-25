from __future__ import annotations

import asyncio
import contextlib
import logging

from visionagent.drivers.android.adb import AdbClient
from visionagent.drivers.android.frames import png_bytes_to_jpeg

logger = logging.getLogger(__name__)


class ScreencapPoller:
    """Broadcasts JPEG frames from one device to every connected WS client by
    polling `adb exec-out screencap` on a timer. Only polls while at least one
    client is subscribed. Not true scrcpy streaming -- see the plan/README for
    why: no v4l2loopback/ffmpeg dependency, and ~8-10fps is plenty for
    watching UI (not fast-motion) interactions live.

    Frames are downscaled+JPEG-encoded before broadcast: a raw screencap PNG
    is ~1.4MB, which is several MB/s over the WS at poll rate and visibly
    stutters the mirror; a small JPEG keeps it smooth.
    """

    def __init__(self, adb: AdbClient, interval_s: float = 0.12, jpeg_quality: int = 55) -> None:
        self._adb = adb
        self._interval_s = interval_s
        self._jpeg_quality = jpeg_quality
        self._subscribers: list[asyncio.Queue[bytes]] = []
        self._task: asyncio.Task[None] | None = None

    def subscribe(self) -> asyncio.Queue[bytes]:
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)
        self._subscribers.append(queue)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll_loop())
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bytes]) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)
        if not self._subscribers and self._task is not None:
            self._task.cancel()
            self._task = None

    async def _poll_loop(self) -> None:
        loop = asyncio.get_event_loop()
        while self._subscribers:
            try:
                raw = await loop.run_in_executor(None, self._adb.screencap)
            except Exception:
                logger.warning("screencap poll failed", exc_info=True)
                await asyncio.sleep(self._interval_s)
                continue
            try:
                frame = png_bytes_to_jpeg(raw, quality=self._jpeg_quality)
            except Exception:
                logger.warning("frame encode failed", exc_info=True)
                await asyncio.sleep(self._interval_s)
                continue
            for queue in list(self._subscribers):
                if queue.full():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()  # drop the stale frame, keep the feed live
                queue.put_nowait(frame)
            await asyncio.sleep(self._interval_s)


class VideoRegistry:
    """One ScreencapPoller per device serial, shared across however many WS
    clients are watching that device."""

    # Short timeout: at ~8fps a single stalled poll shouldn't block the whole
    # feed for the default 30s action timeout -- fail fast and let the next
    # loop iteration retry instead.
    _POLL_TIMEOUT_S = 5

    def __init__(self, adb_path: str) -> None:
        self._adb_path = adb_path
        self._pollers: dict[str, ScreencapPoller] = {}

    def get(self, serial: str) -> ScreencapPoller:
        if serial not in self._pollers:
            adb = AdbClient(serial=serial, adb_path=self._adb_path, timeout_s=self._POLL_TIMEOUT_S)
            self._pollers[serial] = ScreencapPoller(adb)
        return self._pollers[serial]
