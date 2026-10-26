from __future__ import annotations

import json
import socket
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

# Host side of the on-device probe (android/probe/): a long-lived
# UiAutomation session inside an instrumentation APK that answers a closed
# set of read-only commands -- ping, hierarchy, screenshot, settle -- over a
# local socket reached through `adb forward`. It replaces `uiautomator dump`
# (~1-2.5s: process start + idle wait) and `screencap -p` (~0.85s full-res
# PNG) with in-process calls, and lets the settle loop run on the device at
# capture speed instead of one adb round trip per frame.
#
# This file only speaks the socket protocol. Installing, starting, forwarding
# and stopping the probe are named AdbClient methods (adb.py stays the only
# file that shells out); AndroidDriver owns the lifecycle and falls back to
# uiautomator/screencap whenever the probe is unavailable.

PROBE_PACKAGE = "ai.visionagent.probe"
PROBE_COMPONENT = f"{PROBE_PACKAGE}/.ProbeInstrumentation"
# Abstract socket = PROBE_SOCKET_PREFIX + a per-run random suffix, so another
# app can't squat a well-known name and receive the token / feed fake UI.
PROBE_SOCKET_PREFIX = "visionagent_probe_"
PROBE_VERSION_CODE = 2  # keep in sync with android/probe/AndroidManifest.xml (and VERSION in the Java)
PROBE_APK = Path(__file__).parent / "assets" / "visionagent-probe.apk"

_MAX_HEADER_BYTES = 1 << 20
_MAX_BLOB_BYTES = 64 << 20


class ProbeError(RuntimeError):
    pass


class Connection(Protocol):
    def sendall(self, data: bytes, /) -> None: ...
    def recv(self, bufsize: int, /) -> bytes: ...
    def close(self) -> None: ...


Connect = Callable[[], Connection]


@dataclass
class ProbeScreenshot:
    image: bytes  # JPEG
    width: int
    height: int


@dataclass
class ProbeSettle:
    frames: list[bytes]  # downscaled JPEGs, already thinned on the device
    frame_times_ms: list[int]  # ms since the settle request started
    settled_image: bytes  # full-resolution JPEG of the final frame
    settle_ms: int
    timed_out: bool
    hierarchy_xml: str | None
    captured: int  # frames captured before thinning (for fps reporting)


def tcp_connect(port: int, timeout_s: float = 20.0) -> Connect:
    """Connection factory for an `adb forward tcp:<port>` endpoint."""

    def connect() -> Connection:
        return socket.create_connection(("127.0.0.1", port), timeout=timeout_s)

    return connect


class ProbeClient:
    """One persistent connection; reconnects lazily after a failure. Not
    thread-safe -- AndroidDriver calls it from one thread at a time."""

    def __init__(self, connect: Connect, token: str) -> None:
        self._connect = connect
        self._token = token
        self._conn: Connection | None = None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    # -- commands -------------------------------------------------------------

    def ping(self) -> int:
        header, _ = self._request("ping")
        return int(header.get("version", 0))

    def hierarchy(self) -> str:
        _, blobs = self._request("hierarchy")
        return blobs[0].decode("utf-8", errors="replace")

    def screenshot(self, *, quality: int = 90, max_dim: int = 0) -> ProbeScreenshot:
        header, blobs = self._request("screenshot", quality=quality, max_dim=max_dim)
        return ProbeScreenshot(image=blobs[0], width=int(header["width"]), height=int(header["height"]))

    def settle(
        self,
        *,
        max_ms: int,
        stable_ms: int,
        threshold: float,
        max_frames: int,
        frame_max_dim: int = 960,
        frame_quality: int = 70,
        final_quality: int = 90,
        hierarchy: bool = True,
    ) -> ProbeSettle:
        header, blobs = self._request(
            "settle",
            max_ms=max_ms,
            stable_ms=stable_ms,
            threshold=threshold,
            max_frames=max_frames,
            frame_max_dim=frame_max_dim,
            frame_quality=frame_quality,
            final_quality=final_quality,
            hierarchy=hierarchy,
        )
        n = int(header["frames"])
        expected = n + 1 + (1 if header.get("hierarchy") else 0)
        if len(blobs) != expected:
            raise ProbeError(f"settle: expected {expected} blobs, got {len(blobs)}")
        return ProbeSettle(
            frames=blobs[:n],
            frame_times_ms=[int(t) for t in header["frame_times"]],
            settled_image=blobs[n],
            settle_ms=int(header["settle_ms"]),
            timed_out=bool(header["timed_out"]),
            hierarchy_xml=blobs[n + 1].decode("utf-8", errors="replace") if header.get("hierarchy") else None,
            captured=int(header.get("captured", n)),
        )

    def quit(self) -> None:
        try:
            self._request("quit")
        finally:
            self.close()

    # -- wire -------------------------------------------------------------------

    def _request(self, cmd: str, **params: Any) -> tuple[dict[str, Any], list[bytes]]:
        if self._conn is None:
            try:
                self._conn = self._connect()
            except OSError as e:
                raise ProbeError(f"connect failed: {e}") from e
        line = json.dumps({"token": self._token, "cmd": cmd, **params}).encode() + b"\n"
        try:
            self._conn.sendall(line)
            (header_len,) = struct.unpack(">I", self._read(4))
            if header_len > _MAX_HEADER_BYTES:
                raise ProbeError(f"oversized header ({header_len} bytes)")
            header = json.loads(self._read(header_len))
            if not isinstance(header, dict):
                raise TypeError(f"header is not an object: {type(header).__name__}")
            if "error" in header:
                raise ProbeError(f"{cmd}: {header['error']}")
            blobs = []
            for size in header.get("lens", []):
                if not 0 <= int(size) <= _MAX_BLOB_BYTES:
                    raise ProbeError(f"bad blob size {size}")
                blobs.append(self._read(int(size)))
            return header, blobs
        except (OSError, ValueError, KeyError, TypeError, struct.error) as e:
            # The stream is in an unknown state -- drop it; the next call reconnects.
            self.close()
            raise ProbeError(f"{cmd}: {e}") from e
        except ProbeError:
            # A protocol-level error response leaves the stream aligned, but
            # an "unauthorized" one means the probe dropped us; reconnecting
            # is always safe.
            self.close()
            raise

    def _read(self, n: int) -> bytes:
        assert self._conn is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._conn.recv(min(n - len(buf), 1 << 20))
            if not chunk:
                raise ProbeError("connection closed by probe")
            buf.extend(chunk)
        return bytes(buf)
