from __future__ import annotations

import logging
import re
import secrets
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from lxml import etree

from visionagent.core.device import DeviceDriver, SettledCapture
from visionagent.core.diagnostics import (
    ConditionUnsupported,
    CrashEvent,
    CrashKind,
    DeviceCondition,
    DeviceDiagnostics,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import ActionResult, DeviceInfo, NavKey, ScrollDirection, UiTree
from visionagent.drivers.android.adb import (
    AdbClient,
    AdbError,
    DeviceSetting,
    HierarchyNotIdle,
    InvalidPackageName,
    PackageNotAllowed,
    is_valid_package_name,
)
from visionagent.drivers.android.hierarchy import parse_hierarchy
from visionagent.drivers.android.probe import (
    PROBE_VERSION_CODE,
    Connect,
    ProbeClient,
    ProbeError,
    tcp_connect,
)

logger = logging.getLogger(__name__)

_MAX_PROBE_RESTARTS = 2

# NavKey -> Android keycode. Kept private so callers can only ever reach a key
# through the validated NavKey enum, never a raw keycode string.
_KEYCODES: dict[NavKey, str] = {
    NavKey.BACK: "KEYCODE_BACK",
    NavKey.HOME: "KEYCODE_HOME",
    NavKey.ENTER: "KEYCODE_ENTER",
    NavKey.TAB: "KEYCODE_TAB",
    NavKey.DELETE: "KEYCODE_DEL",
    NavKey.APP_SWITCH: "KEYCODE_APP_SWITCH",
}

_SCROLL_FRACTION = 0.6  # of screen dimension, per swipe gesture


# -- fixed condition tables ---------------------------------------------------
# Every value a condition writes to the device comes from these tables, keyed
# by the DeviceCondition enum -- never from a caller-supplied string.

_FONT_SCALES: dict[DeviceCondition, str] = {
    DeviceCondition.FONT_LARGE: "1.3",
    DeviceCondition.FONT_HUGE: "2.0",
}
_DISPLAY_OVERRIDES: dict[DeviceCondition, tuple[int, int, int]] = {
    DeviceCondition.SMALL_SCREEN: (720, 1280, 320),
    DeviceCondition.TABLET: (1600, 2560, 320),
}
_APP_LOCALES: dict[DeviceCondition, str] = {
    DeviceCondition.LOCALE_DE: "de-DE",
    DeviceCondition.LOCALE_AR: "ar-EG",
}
_SLOW_NETWORK_SPEED, _SLOW_NETWORK_DELAY = "gsm", "gprs"
_FULL_NETWORK_SPEED, _NO_NETWORK_DELAY = "full", "none"
_RESTORABLE_NIGHT_MODES = frozenset({"yes", "no", "auto", "custom"})

_MAX_EXCERPT_LINES = 40
_MAX_HEADLINE_CHARS = 300


@dataclass
class _Restore:
    description: str
    undo: Callable[[], None]


# -- output parsers (pure, unit-tested against realistic fixtures) ------------


def parse_launch_time_ms(am_start_output: str) -> int | None:
    """`am start -W` report -> TotalTime (falling back to WaitTime)."""
    for key in ("TotalTime", "WaitTime"):
        match = re.search(rf"^\s*{key}:\s*(\d+)", am_start_output, re.MULTILINE)
        if match:
            return int(match.group(1))
    return None


def _first_int(pattern: str, text: str) -> int | None:
    match = re.search(pattern, text, re.MULTILINE)
    return int(match.group(1)) if match else None


def _first_float(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text, re.MULTILINE)
    return float(match.group(1)) if match else None


def parse_gfxinfo(output: str) -> FrameStats:
    """`dumpsys gfxinfo <pkg>` -> FrameStats. Only the first process
    section's summary is read; missing fields keep FrameStats' defaults.
    "Janky frames (legacy)" and "50th gpu percentile" are deliberately not
    matched."""
    return FrameStats(
        total_frames=_first_int(r"^\s*Total frames rendered:\s*(\d+)", output) or 0,
        janky_frames=_first_int(r"^\s*Janky frames:\s*(\d+)", output) or 0,
        p50_ms=_first_float(r"^\s*50th percentile:\s*([\d.]+)\s*ms", output),
        p90_ms=_first_float(r"^\s*90th percentile:\s*([\d.]+)\s*ms", output),
        p95_ms=_first_float(r"^\s*95th percentile:\s*([\d.]+)\s*ms", output),
        p99_ms=_first_float(r"^\s*99th percentile:\s*([\d.]+)\s*ms", output),
    )


def parse_total_pss_kb(output: str) -> int | None:
    """`dumpsys meminfo <pkg>` -> total PSS in KB. Handles the App Summary
    "TOTAL PSS: N" line (Android 10+), the legacy summary "TOTAL: N", and
    the TOTAL row of the main table (first column is Pss Total)."""
    for pattern in (r"TOTAL PSS:\s*(\d+)", r"^\s*TOTAL\s+(\d+)", r"^\s*TOTAL:\s*(\d+)"):
        value = _first_int(pattern, output)
        if value is not None:
            return value
    return None


# `logcat -v epoch`: "  1698765432.123  1234  1235 E Tag     : message"
_LOGCAT_LINE_RE = re.compile(r"^\s*(\d+\.\d+)\s+(\d+)\s+(\d+)\s+([VDIWEFS])\s+(.*?)\s*: ?(.*)$")


@dataclass
class _LogLine:
    timestamp: float
    pid: str
    tid: str
    tag: str
    message: str
    raw: str


@dataclass
class _Block:
    kind: CrashKind
    lines: list[_LogLine] = field(default_factory=list)


def _parse_logcat(output: str) -> list[_LogLine]:
    lines: list[_LogLine] = []
    for raw in output.splitlines():
        match = _LOGCAT_LINE_RE.match(raw)
        if match:
            ts, pid, tid, _prio, tag, message = match.groups()
            lines.append(_LogLine(float(ts), pid, tid, tag, message, raw.rstrip()))
    return lines


def _process_matches(process: str, package: str) -> bool:
    # Secondary processes are reported as "<pkg>:<name>".
    return process == package or process.startswith(package + ":")


def _excerpt(block: _Block) -> str:
    return "\n".join(line.raw for line in block.lines[:_MAX_EXCERPT_LINES])


def _clip(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _MAX_HEADLINE_CHARS else text[: _MAX_HEADLINE_CHARS - 3] + "..."


def parse_crash_buffer(output: str, package: str) -> list[CrashEvent]:
    """Java ("FATAL EXCEPTION" ... "Process: <pkg>") and native ("Fatal
    signal" + tombstone ">>> <pkg> <<<") crashes for `package` from the
    crash buffer. A native crash is only attributed once its tombstone
    header names the package (the libc "Fatal signal" line only carries a
    truncated thread/process name), so a native crash whose tombstone isn't
    written yet surfaces on a later poll instead."""
    blocks: list[_Block] = []
    current: _Block | None = None
    for line in _parse_logcat(output):
        msg = line.message
        if msg.startswith("FATAL EXCEPTION"):
            current = _Block(CrashKind.CRASH)
            blocks.append(current)
        elif msg.startswith("Fatal signal"):
            current = _Block(CrashKind.NATIVE_CRASH)
            blocks.append(current)
        elif msg.startswith("*** *** ***") and not (
            current is not None
            and current.kind is CrashKind.NATIVE_CRASH
            and not any(">>>" in ln.message for ln in current.lines)
        ):
            # A tombstone with no preceding "Fatal signal" line (or a second
            # tombstone) starts its own native block.
            current = _Block(CrashKind.NATIVE_CRASH)
            blocks.append(current)
        if current is None:
            continue
        if current.kind is CrashKind.CRASH and current.lines and line.pid != current.lines[0].pid:
            continue  # stray line from another process inside a Java block
        current.lines.append(line)

    events: list[CrashEvent] = []
    for block in blocks:
        if not block.lines:
            continue
        if block.kind is CrashKind.CRASH:
            event = _java_crash_event(block, package)
        else:
            event = _native_crash_event(block, package)
        if event is not None:
            events.append(event)
    return events


def _java_crash_event(block: _Block, package: str) -> CrashEvent | None:
    process = None
    headline = ""
    for i, line in enumerate(block.lines):
        match = re.match(r"Process:\s*([^,\s]+)", line.message)
        if match:
            process = match.group(1)
            for follow in block.lines[i + 1 :]:
                text = follow.message.strip()
                if text and not text.startswith("at "):
                    headline = text
                    break
            break
    if process is None or not _process_matches(process, package):
        return None
    return CrashEvent(
        kind=CrashKind.CRASH,
        package=package,
        timestamp=block.lines[0].timestamp,
        headline=_clip(headline or block.lines[0].message),
        log_excerpt=_excerpt(block),
    )


def _native_crash_event(block: _Block, package: str) -> CrashEvent | None:
    process = None
    for line in block.lines:
        match = re.search(r">>>\s*(\S+)\s*<<<", line.message)
        if match:
            process = match.group(1)
            break
    if process is None or not _process_matches(process, package):
        return None
    signal_line = next((ln.message for ln in block.lines if ln.message.startswith("Fatal signal")), None)
    if signal_line is None:
        signal_line = next(
            (ln.message for ln in block.lines if re.match(r"signal \d+", ln.message)), block.lines[0].message
        )
    return CrashEvent(
        kind=CrashKind.NATIVE_CRASH,
        package=package,
        timestamp=block.lines[0].timestamp,
        headline=_clip(signal_line),
        log_excerpt=_excerpt(block),
    )


def parse_anrs(output: str, package: str) -> list[CrashEvent]:
    """"ANR in <process> (...)" reports from ActivityManager error lines.
    A report's body is the run of following lines from the same pid/tid."""
    lines = _parse_logcat(output)
    events: list[CrashEvent] = []
    for i, line in enumerate(lines):
        match = re.match(r"ANR in\s+(\S+)", line.message)
        if not match or not _process_matches(match.group(1), package):
            continue
        body = [line]
        for follow in lines[i + 1 :]:
            if (follow.pid, follow.tid) != (line.pid, line.tid) or follow.message.startswith("ANR in"):
                break
            body.append(follow)
        reason = next(
            (ln.message.split(":", 1)[1].strip() for ln in body if ln.message.startswith("Reason:")), ""
        )
        headline = f"ANR in {match.group(1)} ({reason})" if reason else line.message
        events.append(
            CrashEvent(
                kind=CrashKind.ANR,
                package=package,
                timestamp=line.timestamp,
                headline=_clip(headline),
                log_excerpt=_excerpt(_Block(CrashKind.ANR, body)),
            )
        )
    return events


def _latest_timestamp(*outputs: str) -> float:
    return max((ln.timestamp for out in outputs for ln in _parse_logcat(out)), default=0.0)


def _parse_probe_xml(xml: str) -> UiTree:
    try:
        return parse_hierarchy(xml)
    except etree.LxmlError as e:
        raise ProbeError(f"unparseable hierarchy: {e}") from e


class AndroidDriver(DeviceDriver, DeviceDiagnostics):
    platform = "android"

    def __init__(self, adb: AdbClient, *, probe_connect: Callable[[int], Connect] = tcp_connect) -> None:
        self._adb = adb
        # On-device probe (see start_probe); None = uiautomator/screencap path.
        self._probe: ProbeClient | None = None
        self._probe_process: subprocess.Popen[bytes] | None = None
        self._probe_port: int | None = None
        self._probe_connect = probe_connect
        self._probe_restarts = 0
        self._screen_size: tuple[int, int] | None = None
        # Sticky: set once a dump fails with "could not get idle state" (see ui_tree).
        self._freeze_animators_for_dump = False
        # drain_crashes state: keys of every event already seen, and the
        # newest log timestamp at the first call (None = not baselined yet).
        self._seen_crashes: set[tuple[str, str, float, str]] = set()
        self._crash_baseline: float | None = None
        # apply_condition state: undo actions, run in reverse by restore.
        self._restore_stack: list[_Restore] = []

    def _size(self) -> tuple[int, int]:
        if self._screen_size is None:
            self._screen_size = self._adb.screen_size()
        return self._screen_size

    def info(self) -> DeviceInfo:
        width, height = self._size()
        return DeviceInfo(
            serial=self._adb.serial,
            platform=self.platform,
            screen_width=width,
            screen_height=height,
        )

    # -- on-device probe -----------------------------------------------------

    @property
    def probe_active(self) -> bool:
        return self._probe is not None

    def start_probe(self, *, timeout_s: float = 10.0, sleep: Callable[[float], None] = time.sleep) -> bool:
        """Installs (if needed) and starts the on-device probe, then routes
        ui_tree/screenshot/capture_settled through it. Returns False -- and
        leaves the uiautomator/screencap path in place -- if anything fails.
        Always pair with stop_probe(): while the probe runs it holds the
        device's single UiAutomation connection, which `uiautomator dump`
        also needs."""
        if self._probe is not None:
            return True
        try:
            # A probe left behind by a killed run would block both a new
            # probe's socket and uiautomator.
            self._adb.stop_probe()
            if self._adb.probe_version_code() != PROBE_VERSION_CODE:
                logger.info("installing VisionAgent probe")
                self._adb.install_probe()
            token, suffix = secrets.token_hex(16), secrets.token_hex(8)
            self._probe_process = self._adb.start_probe(token, suffix)
            self._probe_port = self._adb.forward_probe(suffix)
            client = ProbeClient(self._probe_connect(self._probe_port), token)
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    version = client.ping()
                    if version != PROBE_VERSION_CODE:
                        raise AdbError(f"probe speaks v{version}, expected v{PROBE_VERSION_CODE}")
                    break
                except ProbeError:
                    if time.monotonic() >= deadline or (
                        self._probe_process is not None and self._probe_process.poll() is not None
                    ):
                        raise
                    sleep(0.2)
        except (AdbError, ProbeError, OSError) as e:
            logger.warning("probe unavailable, using uiautomator/screencap: %s", e)
            self.stop_probe()
            return False
        self._probe = client
        logger.info("probe connected on tcp:%s", self._probe_port)
        return True

    def stop_probe(self) -> None:
        """Never raises; safe to call repeatedly."""
        client, self._probe = self._probe, None
        if client is not None:
            try:
                client.quit()
            except ProbeError:
                pass
        if self._probe_process is not None:
            try:
                self._probe_process.terminate()
                self._probe_process.wait(timeout=5)
            except Exception:  # best effort; the force-stop below covers it
                logger.debug("probe process didn't exit cleanly", exc_info=True)
            self._probe_process = None
        if self._probe_port is not None:
            try:
                self._adb.remove_forward(self._probe_port)
            except AdbError:
                logger.debug("failed to remove probe forward", exc_info=True)
            self._probe_port = None
        try:
            self._adb.stop_probe()
        except AdbError:
            logger.debug("failed to force-stop probe", exc_info=True)

    def _probe_failed(self, error: ProbeError) -> bool:
        """Tears the probe down (a half-alive one would still hold the
        UiAutomation connection the fallback dump needs), then restarts it --
        at most _MAX_PROBE_RESTARTS times per driver, so a probe that keeps
        dying degrades to uiautomator/screencap instead of flapping. True
        means a fresh probe is up and the caller should retry through it."""
        self.stop_probe()
        if self._probe_restarts < _MAX_PROBE_RESTARTS:
            self._probe_restarts += 1
            logger.warning("probe failed (%s); restarting (%d/%d)", error, self._probe_restarts, _MAX_PROBE_RESTARTS)
            if self.start_probe():
                return True
        logger.warning("probe failed, falling back to uiautomator/screencap: %s", error)
        return False

    # -- state ------------------------------------------------------------------

    def ui_tree(self) -> UiTree:
        while self._probe is not None:
            try:
                return _parse_probe_xml(self._probe.hierarchy())
            except ProbeError as e:
                self._probe_failed(e)
        return self._ui_tree_uiautomator()

    def _ui_tree_uiautomator(self) -> UiTree:
        """uiautomator only dumps once the UI is idle, so a screen with a
        never-ending animation (weather backdrops, Lottie loops, video)
        fails after ~10s. Recovery: freeze animator timing just for the dump
        and put it straight back. Screenshots/frame bursts are captured
        before this, so animation review still sees the real motion. Once an
        app has needed this, later dumps go straight to the frozen path
        instead of paying the doomed 10s attempt again."""
        if not self._freeze_animators_for_dump:
            try:
                return parse_hierarchy(self._adb.dump_hierarchy())
            except HierarchyNotIdle:
                logger.info("UI never went idle; dumping with animators frozen from now on")
                self._freeze_animators_for_dump = True
        previous = self._adb.get_setting(DeviceSetting.ANIMATOR_DURATION_SCALE)
        self._adb.put_setting(DeviceSetting.ANIMATOR_DURATION_SCALE, "0")
        try:
            return parse_hierarchy(self._adb.dump_hierarchy())
        finally:
            restore = previous if previous not in ("", "null") else "1"
            try:
                self._adb.put_setting(DeviceSetting.ANIMATOR_DURATION_SCALE, restore)
            except AdbError:
                logger.exception("failed to restore animator_duration_scale=%s", restore)

    def screenshot(self) -> bytes:
        """Encoded image bytes of the current screen: a full-resolution JPEG
        from the probe when it's running, else PNG straight from
        `screencap -p`."""
        while self._probe is not None:
            try:
                return self._probe.screenshot(quality=90).image
            except ProbeError as e:
                self._probe_failed(e)
        return self._adb.screencap()

    def capture_settled(
        self, *, max_wait_s: float, stable_ms: int, diff_threshold: float, max_frames: int
    ) -> SettledCapture | None:
        # No retry on a restarted probe: the transition being settled is
        # already over, so the caller's polling fallback is just as good.
        if self._probe is None:
            return None
        try:
            settled = self._probe.settle(
                max_ms=int(max_wait_s * 1000),
                stable_ms=stable_ms,
                threshold=diff_threshold,
                max_frames=max_frames,
            )
            tree = _parse_probe_xml(settled.hierarchy_xml or "")
        except ProbeError as e:
            self._probe_failed(e)
            return None
        return SettledCapture(
            frames=settled.frames,
            frame_times_ms=settled.frame_times_ms,
            settled_image=settled.settled_image,
            settle_ms=settled.settle_ms,
            timed_out=settled.timed_out,
            tree=tree,
            captured=settled.captured,
        )

    def tap(self, x: int, y: int) -> ActionResult:
        width, height = self._size()
        try:
            self._adb.tap(x, y, width, height)
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def input_text(self, text: str) -> ActionResult:
        try:
            self._adb.text(text)
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult:
        width, height = self._size()
        try:
            self._adb.swipe(x1, y1, x2, y2, width, height, duration_ms)
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult:
        width, height = self._size()
        dx = int(width * _SCROLL_FRACTION / 2)
        dy = int(height * _SCROLL_FRACTION / 2)
        offsets = {
            ScrollDirection.UP: (0, dy, 0, -dy),
            ScrollDirection.DOWN: (0, -dy, 0, dy),
            ScrollDirection.LEFT: (dx, 0, -dx, 0),
            ScrollDirection.RIGHT: (-dx, 0, dx, 0),
        }
        ox1, oy1, ox2, oy2 = offsets[direction]
        return self.swipe(x + ox1, y + oy1, x + ox2, y + oy2, duration_ms=250)

    def press(self, key: NavKey) -> ActionResult:
        try:
            self._adb.keyevent(_KEYCODES[key])
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def list_packages(self) -> list[str]:
        return self._adb.list_packages()

    def launch_app(self, package: str) -> ActionResult:
        try:
            self._adb.launch(package)
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def stop_app(self, package: str) -> ActionResult:
        try:
            self._adb.force_stop(package)
            return ActionResult(ok=True)
        except AdbError as e:
            return ActionResult(ok=False, message=str(e))

    def current_app(self) -> str:
        return self._adb.current_activity()

    # -- DeviceDiagnostics ----------------------------------------------------

    def density_dpi(self) -> int:
        return self._adb.display_density()

    def cold_start_ms(self, package: str) -> int | None:
        """Force-stop, then `am start -W` the launcher activity. Invalid
        package names raise; any device-side failure returns None."""
        self._check_package(package)
        try:
            component = self._adb.resolve_launcher_activity(package)
            self._adb.force_stop(package)
            output = self._adb.start_activity_wait(component)
        except (InvalidPackageName, PackageNotAllowed):
            raise
        except AdbError as e:
            logger.warning("cold start measurement failed for %s: %s", package, e)
            return None
        return parse_launch_time_ms(output)

    def reset_frame_stats(self, package: str) -> None:
        self._check_package(package)
        try:
            self._adb.reset_gfxinfo(package)
        except AdbError as e:
            logger.warning("gfxinfo reset failed for %s: %s", package, e)

    def frame_stats(self, package: str) -> FrameStats:
        self._check_package(package)
        try:
            return parse_gfxinfo(self._adb.gfxinfo(package))
        except AdbError as e:
            logger.warning("gfxinfo read failed for %s: %s", package, e)
            return FrameStats()

    def memory_sample(self, package: str) -> MemorySample | None:
        self._check_package(package)
        try:
            pss = parse_total_pss_kb(self._adb.meminfo(package))
        except AdbError as e:
            logger.warning("meminfo read failed for %s: %s", package, e)
            return None
        return MemorySample(timestamp=time.time(), total_pss_kb=pss) if pss is not None else None

    def drain_crashes(self, package: str) -> list[CrashEvent]:
        """New crashes/ANRs for `package` since the previous call.

        Reads (never clears -- no `logcat -c`) the tail of the crash buffer
        and ActivityManager's ANR lines. The first call on a driver instance
        only establishes a baseline: it records every event already in the
        logs plus the newest log timestamp, and returns []. Later calls
        return only events newer than that baseline that haven't been
        returned before, deduped on (kind, timestamp, headline), so each
        event surfaces exactly once per driver instance. A read failure
        yields [] for that poll rather than raising."""
        self._check_package(package)
        try:
            crash_out = self._adb.logcat_crash_buffer()
        except AdbError as e:
            logger.warning("crash buffer read failed: %s", e)
            crash_out = ""
        try:
            anr_out = self._adb.logcat_anr_lines()
        except AdbError as e:
            logger.warning("ANR log read failed: %s", e)
            anr_out = ""

        events = parse_crash_buffer(crash_out, package) + parse_anrs(anr_out, package)
        first_call = self._crash_baseline is None
        if first_call:
            self._crash_baseline = _latest_timestamp(crash_out, anr_out)

        fresh: list[CrashEvent] = []
        for event in sorted(events, key=lambda e: e.timestamp):
            key = (package, event.kind.value, event.timestamp, event.headline)
            if key in self._seen_crashes:
                continue
            self._seen_crashes.add(key)
            if first_call or event.timestamp <= (self._crash_baseline or 0.0):
                continue
            fresh.append(event)
        return fresh

    def apply_condition(self, condition: DeviceCondition, package: str) -> None:
        condition = DeviceCondition(condition)
        self._check_package(package)
        applied: list[_Restore] = []
        try:
            self._apply(condition, package, applied)
        except AdbError as e:
            for action in reversed(applied):
                self._run_restore(action)
            raise ConditionUnsupported(f"{condition.value}: {e}") from e
        self._restore_stack.extend(applied)

    def restore_conditions(self, package: str) -> None:
        """Runs every pending undo action newest-first. Individual failures
        are logged and skipped; this never raises."""
        while self._restore_stack:
            self._run_restore(self._restore_stack.pop())

    def memory_pressure(self, package: str) -> None:
        self._adb.send_trim_memory(package, "RUNNING_CRITICAL")

    # -- condition internals --------------------------------------------------

    def _check_package(self, package: str) -> None:
        if not is_valid_package_name(package):
            raise InvalidPackageName(f"invalid package name: {package!r}")

    def _run_restore(self, action: _Restore) -> None:
        try:
            action.undo()
        except Exception as e:  # noqa: BLE001 -- restore must never raise
            logger.warning("failed to restore %s: %s", action.description, e)

    def _invalidate_screen_size(self) -> None:
        self._screen_size = None

    def _apply(self, condition: DeviceCondition, package: str, applied: list[_Restore]) -> None:
        adb = self._adb
        if condition is DeviceCondition.DEFAULT:
            return
        if condition is DeviceCondition.DARK_MODE:
            previous = adb.night_mode()
            if previous not in _RESTORABLE_NIGHT_MODES:
                previous = "no"
            adb.set_night_mode("yes")
            applied.append(_Restore("night mode", lambda: adb.set_night_mode(previous)))
        elif condition in _FONT_SCALES:
            self._apply_setting(DeviceSetting.FONT_SCALE, _FONT_SCALES[condition], "1.0", applied)
        elif condition in _DISPLAY_OVERRIDES:
            width, height, dpi = _DISPLAY_OVERRIDES[condition]
            adb.set_display_size(width, height)
            self._invalidate_screen_size()

            def reset_size() -> None:
                try:
                    adb.reset_display_size()
                finally:
                    self._invalidate_screen_size()

            applied.append(_Restore("display size", reset_size))
            adb.set_display_density(dpi)
            applied.append(_Restore("display density", adb.reset_display_density))
        elif condition is DeviceCondition.RTL:
            self._apply_setting(DeviceSetting.FORCE_RTL, "1", "0", applied)
        elif condition in _APP_LOCALES:
            adb.set_app_locales(package, _APP_LOCALES[condition])
            applied.append(_Restore("app locale", lambda: adb.set_app_locales(package, None)))
        elif condition is DeviceCondition.SLOW_NETWORK:
            if not adb.is_emulator():
                raise ConditionUnsupported(
                    f"{condition.value}: network shaping needs an emulator, {adb.serial!r} is not one"
                )
            adb.emu_network_speed(_SLOW_NETWORK_SPEED)
            applied.append(_Restore("network speed", lambda: adb.emu_network_speed(_FULL_NETWORK_SPEED)))
            adb.emu_network_delay(_SLOW_NETWORK_DELAY)
            applied.append(_Restore("network delay", lambda: adb.emu_network_delay(_NO_NETWORK_DELAY)))
        elif condition is DeviceCondition.LOW_MEMORY:
            self._apply_setting(DeviceSetting.ALWAYS_FINISH_ACTIVITIES, "1", "0", applied)
        else:  # pragma: no cover -- every enum member is handled above
            raise ConditionUnsupported(f"{condition.value}: not implemented on Android")

    def _apply_setting(
        self, setting: DeviceSetting, value: str, unset_default: str, applied: list[_Restore]
    ) -> None:
        """Reads the current value, writes `value`, and queues a restore of
        the previous value ("null"/unset or unparseable -> `unset_default`)."""
        adb = self._adb
        previous = adb.get_setting(setting)
        if not re.match(r"^\d{1,4}(\.\d{1,4})?$", previous):
            previous = unset_default
        adb.put_setting(setting, value)
        applied.append(_Restore(setting.value, lambda: adb.put_setting(setting, previous)))
