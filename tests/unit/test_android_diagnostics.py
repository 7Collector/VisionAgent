from __future__ import annotations

import subprocess

import pytest

from visionagent.core.diagnostics import (
    ConditionUnsupported,
    CrashKind,
    DeviceCondition,
    DeviceDiagnostics,
    FrameStats,
)
from visionagent.drivers.android.adb import AdbClient, InvalidPackageName
from visionagent.drivers.android.driver import (
    AndroidDriver,
    parse_anrs,
    parse_crash_buffer,
    parse_gfxinfo,
    parse_launch_time_ms,
    parse_total_pss_kb,
)

PKG = "com.example.app"

# -- realistic device output fixtures -----------------------------------------

GFXINFO = """\
Applications Graphics Acceleration Info:
Uptime: 4567890 Realtime: 4567890

** Graphics info for pid 12345 [com.example.app] **

Stats since: 4512345678901ns
Total frames rendered: 523
Janky frames: 37 (7.07%)
Janky frames (legacy): 51 (9.75%)
50th percentile: 8ms
90th percentile: 14ms
95th percentile: 19ms
99th percentile: 42ms
Number Missed Vsync: 5
Number High input latency: 120
Number Slow UI thread: 20
Number Slow bitmap uploads: 1
Number Slow issue draw commands: 9
Number Frame deadline missed: 37
Number Frame deadline missed (legacy): 12
HISTOGRAM: 5ms=200 6ms=80 7ms=40 8ms=30
50th gpu percentile: 3ms
90th gpu percentile: 6ms
95th gpu percentile: 8ms
99th gpu percentile: 15ms
GPU HISTOGRAM: 1ms=100 2ms=200

Pipeline=Skia (OpenGL)
"""

MEMINFO_MODERN = """\
Applications Memory Usage (in Kilobytes):
Uptime: 4567890 Realtime: 4567890

** MEMINFO in pid 12345 [com.example.app] **
                   Pss  Private  Private  SwapPss      Rss     Heap     Heap     Heap
                 Total    Dirty    Clean    Dirty    Total     Size    Alloc     Free
                ------   ------   ------   ------   ------   ------   ------   ------
  Native Heap    12345    12300        0       10    14000    20480    15000     5480
  Dalvik Heap     8200     8100        0        5    12000    16384     9000     7384
        Unknown    1200     1200        0        0     1500
          TOTAL    85432    60000    10000      200   120000    36864    24000    12864

 App Summary
                       Pss(KB)                        Rss(KB)
                        ------                         ------
           Java Heap:    10000                          20000
         Native Heap:    12300                          14000
               TOTAL PSS:    85432            TOTAL RSS:   120000       TOTAL SWAP PSS:      200
"""

MEMINFO_TABLE_ONLY = """\
** MEMINFO in pid 999 [com.example.app] **
                   Pss  Private  Private  Swapped     Heap     Heap     Heap
                 Total    Dirty    Clean    Dirty     Size    Alloc     Free
                ------   ------   ------   ------   ------   ------   ------
  Native Heap     5000     4900        0        0     8192     6000     2192
          TOTAL    40960    30000     5000        0    16384    12000     4384
"""

MEMINFO_NO_PROCESS = "No process found for: com.example.app\n"

RESOLVE_ACTIVITY = """\
priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true
com.example.app/.MainActivity
"""

AM_START_W = """\
Starting: Intent { act=android.intent.action.MAIN cat=[android.intent.category.LAUNCHER] cmp=com.example.app/.MainActivity }
Status: ok
LaunchState: COLD
Activity: com.example.app/.MainActivity
TotalTime: 812
WaitTime: 815
Complete
"""

CRASH_BUFFER = """\
--------- beginning of crash
1698765432.100  4321  4321 E AndroidRuntime: FATAL EXCEPTION: main
1698765432.100  4321  4321 E AndroidRuntime: Process: com.other.app, PID: 4321
1698765432.100  4321  4321 E AndroidRuntime: java.lang.IllegalStateException: other app
1698765440.123 12345 12345 E AndroidRuntime: FATAL EXCEPTION: main
1698765440.123 12345 12345 E AndroidRuntime: Process: com.example.app, PID: 12345
1698765440.123 12345 12345 E AndroidRuntime: java.lang.NullPointerException: Attempt to invoke virtual method 'int java.lang.String.length()' on a null object reference
1698765440.123 12345 12345 E AndroidRuntime: \tat com.example.app.MainActivity.onCreate(MainActivity.java:42)
1698765440.123 12345 12345 E AndroidRuntime: \tat android.app.Activity.performCreate(Activity.java:8051)
1698765500.456 12400 12400 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0 in tid 12400 (example.app), pid 12400 (example.app)
1698765500.789 12450 12450 F DEBUG   : *** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***
1698765500.789 12450 12450 F DEBUG   : Build fingerprint: 'google/sdk_gphone64_x86_64/emu64x:14/UE1A/1:userdebug/dev-keys'
1698765500.789 12450 12450 F DEBUG   : pid: 12400, tid: 12400, name: example.app  >>> com.example.app <<<
1698765500.789 12450 12450 F DEBUG   : signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0000000000000000
1698765500.789 12450 12450 F DEBUG   :       #00 pc 000000000004a1b0  /data/app/com.example.app/lib/x86_64/libnative.so
"""

ANR_LINES = """\
--------- beginning of system
1698765600.111  1500  1620 E ActivityManager: ANR in com.example.app (com.example.app/.MainActivity)
1698765600.111  1500  1620 E ActivityManager: PID: 12345
1698765600.111  1500  1620 E ActivityManager: Reason: Input dispatching timed out (Waiting to send non-key event)
1698765600.111  1500  1620 E ActivityManager: Parent: com.example.app/.MainActivity
1698765600.111  1500  1620 E ActivityManager: Load: 2.5 / 2.1 / 1.9
1698765600.111  1500  1620 E ActivityManager: CPU usage from 0ms to 5000ms later:
1698765601.000  1500  1500 E ActivityManager: Some unrelated error
1698765700.222  1500  1620 E ActivityManager: ANR in com.other.app
"""


# -- fake device ---------------------------------------------------------------


class ScriptedDevice:
    """Fake `Runner`: canned stdout keyed by the argv after the serial, plus a
    set of argv prefixes that fail. Records every call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.outputs: dict[tuple[str, ...], str] = {
            ("shell", "pm", "list", "packages"): f"package:{PKG}\npackage:com.android.settings\n",
            ("shell", "wm", "size"): "Physical size: 1080x2400\n",
            ("shell", "cmd", "uimode", "night"): "Night mode: no\n",
            ("shell", "settings", "get", "system", "font_scale"): "1.15\n",
            ("shell", "settings", "get", "global", "debug.force_rtl"): "null\n",
            ("shell", "settings", "get", "global", "always_finish_activities"): "0\n",
        }
        self.failing: set[tuple[str, ...]] = set()

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        argv = tuple(args[3:])
        self.calls.append(list(argv))
        if any(argv[: len(p)] == p for p in self.failing):
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"boom")
        return subprocess.CompletedProcess(args, 0, stdout=self.outputs.get(argv, "").encode(), stderr=b"")

    def writes(self) -> list[list[str]]:
        """Only the state-changing calls, in order."""
        return [
            c
            for c in self.calls
            if not (
                c[:3] == ["shell", "settings", "get"]
                or c == ["shell", "cmd", "uimode", "night"]
                or c == ["shell", "wm", "size"]
            )
        ]


@pytest.fixture
def device() -> ScriptedDevice:
    return ScriptedDevice()


def make_driver(device: ScriptedDevice, serial: str = "emulator-5554") -> AndroidDriver:
    return AndroidDriver(AdbClient(serial=serial, runner=device))


def test_android_driver_implements_device_diagnostics(device: ScriptedDevice) -> None:
    assert isinstance(make_driver(device), DeviceDiagnostics)


def test_screenshot_returns_raw_screencap_bytes(device: ScriptedDevice) -> None:
    device.outputs[("exec-out", "screencap", "-p")] = "PNG-bytes"
    assert make_driver(device).screenshot() == b"PNG-bytes"


# -- parsers -------------------------------------------------------------------


class TestParsers:
    def test_gfxinfo(self) -> None:
        stats = parse_gfxinfo(GFXINFO)
        assert stats == FrameStats(
            total_frames=523, janky_frames=37, p50_ms=8.0, p90_ms=14.0, p95_ms=19.0, p99_ms=42.0
        )
        assert stats.jank_ratio == pytest.approx(37 / 523)

    def test_gfxinfo_missing_fields_default(self) -> None:
        assert parse_gfxinfo("No process found for: com.example.app\n") == FrameStats()

    def test_meminfo_prefers_total_pss_summary(self) -> None:
        assert parse_total_pss_kb(MEMINFO_MODERN) == 85432

    def test_meminfo_falls_back_to_total_row(self) -> None:
        assert parse_total_pss_kb(MEMINFO_TABLE_ONLY) == 40960

    def test_meminfo_legacy_total_colon(self) -> None:
        assert parse_total_pss_kb(" App Summary\n           TOTAL:    51234       TOTAL SWAP (KB):        0\n") == 51234

    def test_meminfo_no_process(self) -> None:
        assert parse_total_pss_kb(MEMINFO_NO_PROCESS) is None

    def test_launch_time_total_then_wait(self) -> None:
        assert parse_launch_time_ms(AM_START_W) == 812
        assert parse_launch_time_ms("Status: ok\nWaitTime: 900\nComplete\n") == 900
        assert parse_launch_time_ms("Error: Activity not started\n") is None

    def test_crash_buffer_java_and_native_for_package_only(self) -> None:
        events = parse_crash_buffer(CRASH_BUFFER, PKG)
        assert [e.kind for e in events] == [CrashKind.CRASH, CrashKind.NATIVE_CRASH]
        java, native = events
        assert java.timestamp == pytest.approx(1698765440.123)
        assert java.headline.startswith("java.lang.NullPointerException: Attempt to invoke")
        assert "MainActivity.java:42" in java.log_excerpt
        assert "com.other.app" not in java.log_excerpt
        assert native.headline.startswith("Fatal signal 11 (SIGSEGV)")
        assert ">>> com.example.app <<<" in native.log_excerpt
        assert native.timestamp == pytest.approx(1698765500.456)

    def test_crash_from_secondary_process_matches(self) -> None:
        log = (
            "1.000 7 7 E AndroidRuntime: FATAL EXCEPTION: worker\n"
            "1.000 7 7 E AndroidRuntime: Process: com.example.app:remote, PID: 7\n"
            "1.000 7 7 E AndroidRuntime: java.lang.OutOfMemoryError\n"
        )
        (event,) = parse_crash_buffer(log, PKG)
        assert event.headline == "java.lang.OutOfMemoryError"
        assert parse_crash_buffer(log, "com.example") == []  # prefix of another package isn't a match

    def test_native_crash_without_tombstone_is_not_attributed_yet(self) -> None:
        partial = "\n".join(CRASH_BUFFER.splitlines()[:10])  # stops after the libc line
        assert [e.kind for e in parse_crash_buffer(partial, PKG)] == [CrashKind.CRASH]

    def test_log_excerpt_is_bounded(self) -> None:
        head = (
            "1.000 7 7 E AndroidRuntime: FATAL EXCEPTION: main\n"
            "1.000 7 7 E AndroidRuntime: Process: com.example.app, PID: 7\n"
            "1.000 7 7 E AndroidRuntime: java.lang.StackOverflowError\n"
        )
        frames = "".join(f"1.000 7 7 E AndroidRuntime: \tat a.b.C.m{i}(C.java:{i})\n" for i in range(200))
        (event,) = parse_crash_buffer(head + frames, PKG)
        assert len(event.log_excerpt.splitlines()) == 40

    def test_anrs(self) -> None:
        (event,) = parse_anrs(ANR_LINES, PKG)
        assert event.kind is CrashKind.ANR
        assert event.headline == (
            "ANR in com.example.app (Input dispatching timed out (Waiting to send non-key event))"
        )
        assert "Load: 2.5" in event.log_excerpt
        assert "unrelated" not in event.log_excerpt


# -- driver diagnostics ---------------------------------------------------------


class TestMeasurements:
    def test_density_prefers_override(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "wm", "density")] = "Physical density: 420\nOverride density: 320\n"
        assert make_driver(device).density_dpi() == 320

    def test_density_physical(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "wm", "density")] = "Physical density: 420\n"
        assert make_driver(device).density_dpi() == 420

    def test_cold_start_sequence_and_parse(self, device: ScriptedDevice) -> None:
        resolve = ("shell", "cmd", "package", "resolve-activity", "--brief", "-c",
                   "android.intent.category.LAUNCHER", PKG)
        start = ("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN", "-c",
                 "android.intent.category.LAUNCHER", "-n", "com.example.app/.MainActivity")
        device.outputs[resolve] = RESOLVE_ACTIVITY
        device.outputs[start] = AM_START_W
        assert make_driver(device).cold_start_ms(PKG) == 812
        sequence = [tuple(c) for c in device.calls if c[:3] != ["shell", "pm", "list"]]
        assert sequence == [resolve, ("shell", "am", "force-stop", PKG), start]

    def test_cold_start_unresolvable_activity_returns_none(self, device: ScriptedDevice) -> None:
        resolve = ("shell", "cmd", "package", "resolve-activity", "--brief", "-c",
                   "android.intent.category.LAUNCHER", PKG)
        device.outputs[resolve] = "No activity found\n"
        assert make_driver(device).cold_start_ms(PKG) is None
        assert not any(c[:3] == ["shell", "am", "start"] for c in device.calls)

    def test_cold_start_rejects_spoofed_component(self, device: ScriptedDevice) -> None:
        resolve = ("shell", "cmd", "package", "resolve-activity", "--brief", "-c",
                   "android.intent.category.LAUNCHER", PKG)
        device.outputs[resolve] = "priority=0\ncom.evil.app/.Main;reboot\n"
        assert make_driver(device).cold_start_ms(PKG) is None
        assert not any(c[:3] == ["shell", "am", "start"] for c in device.calls)

    def test_cold_start_device_failure_returns_none(self, device: ScriptedDevice) -> None:
        device.failing.add(("shell", "cmd", "package"))
        assert make_driver(device).cold_start_ms(PKG) is None

    def test_cold_start_invalid_package_raises_without_device_call(self, device: ScriptedDevice) -> None:
        with pytest.raises(InvalidPackageName):
            make_driver(device).cold_start_ms("com.x; reboot")
        assert device.calls == []

    def test_frame_stats_and_reset(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "dumpsys", "gfxinfo", PKG)] = GFXINFO
        driver = make_driver(device)
        driver.reset_frame_stats(PKG)
        assert driver.frame_stats(PKG).total_frames == 523
        assert device.calls == [
            ["shell", "dumpsys", "gfxinfo", PKG, "reset"],
            ["shell", "dumpsys", "gfxinfo", PKG],
        ]

    def test_frame_stats_device_failure_defaults(self, device: ScriptedDevice) -> None:
        device.failing.add(("shell", "dumpsys", "gfxinfo"))
        driver = make_driver(device)
        driver.reset_frame_stats(PKG)  # swallowed
        assert driver.frame_stats(PKG) == FrameStats()

    def test_memory_sample(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "dumpsys", "meminfo", PKG)] = MEMINFO_MODERN
        sample = make_driver(device).memory_sample(PKG)
        assert sample is not None and sample.total_pss_kb == 85432 and sample.timestamp > 0

    def test_memory_sample_none_when_not_running(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "dumpsys", "meminfo", PKG)] = MEMINFO_NO_PROCESS
        assert make_driver(device).memory_sample(PKG) is None

    def test_memory_pressure_argv(self, device: ScriptedDevice) -> None:
        make_driver(device).memory_pressure(PKG)
        assert device.calls == [["shell", "am", "send-trim-memory", PKG, "RUNNING_CRITICAL"]]


CRASH_KEY = ("shell", "logcat", "-d", "-b", "crash", "-v", "epoch", "-t", "2000")
ANR_KEY = ("shell", "logcat", "-d", "-b", "main,system", "-v", "epoch", "-t", "2000", "-s", "ActivityManager:E")

NEW_JAVA_CRASH = (
    "1698766000.500 13000 13000 E AndroidRuntime: FATAL EXCEPTION: main\n"
    "1698766000.500 13000 13000 E AndroidRuntime: Process: com.example.app, PID: 13000\n"
    "1698766000.500 13000 13000 E AndroidRuntime: java.lang.IllegalArgumentException: bad arg\n"
)
NEW_ANR = (
    "1698766100.000  1500  1620 E ActivityManager: ANR in com.example.app\n"
    "1698766100.000  1500  1620 E ActivityManager: Reason: Broadcast of Intent { act=X }\n"
)


class TestDrainCrashes:
    def test_first_call_baselines_and_later_calls_return_each_event_once(self, device: ScriptedDevice) -> None:
        device.outputs[CRASH_KEY] = CRASH_BUFFER
        device.outputs[ANR_KEY] = ANR_LINES
        driver = make_driver(device)

        assert driver.drain_crashes(PKG) == []  # pre-existing events are the baseline
        assert driver.drain_crashes(PKG) == []  # nothing new

        device.outputs[CRASH_KEY] = CRASH_BUFFER + NEW_JAVA_CRASH
        device.outputs[ANR_KEY] = ANR_LINES + NEW_ANR
        events = driver.drain_crashes(PKG)
        assert [(e.kind, e.headline) for e in events] == [
            (CrashKind.CRASH, "java.lang.IllegalArgumentException: bad arg"),
            (CrashKind.ANR, "ANR in com.example.app (Broadcast of Intent { act=X })"),
        ]
        assert driver.drain_crashes(PKG) == []  # deduped on the next poll

    def test_late_tombstone_for_pre_baseline_crash_is_not_reported(self, device: ScriptedDevice) -> None:
        lines = CRASH_BUFFER.splitlines()
        device.outputs[CRASH_KEY] = "\n".join(lines[:10]) + "\n"  # native crash, tombstone not written yet
        driver = make_driver(device)
        assert driver.drain_crashes(PKG) == []
        device.outputs[CRASH_KEY] = CRASH_BUFFER  # tombstone lands after the baseline
        assert driver.drain_crashes(PKG) == []

    def test_never_clears_log_buffers(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.drain_crashes(PKG)
        driver.drain_crashes(PKG)
        assert device.calls == [list(CRASH_KEY), list(ANR_KEY)] * 2
        assert not any("-c" in c for c in device.calls)

    def test_read_failure_yields_empty(self, device: ScriptedDevice) -> None:
        device.failing.add(("shell", "logcat"))
        driver = make_driver(device)
        assert driver.drain_crashes(PKG) == []
        assert driver.drain_crashes(PKG) == []


# -- conditions -----------------------------------------------------------------


class TestConditions:
    def test_default_is_noop(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.DEFAULT, PKG)
        driver.restore_conditions(PKG)
        assert device.calls == []

    def test_restore_with_nothing_applied_is_noop(self, device: ScriptedDevice) -> None:
        make_driver(device).restore_conditions(PKG)
        assert device.calls == []

    def test_dark_mode_restores_previous(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.DARK_MODE, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "cmd", "uimode", "night", "yes"],
            ["shell", "cmd", "uimode", "night", "no"],
        ]

    @pytest.mark.parametrize(("condition", "scale"), [(DeviceCondition.FONT_LARGE, "1.3"), (DeviceCondition.FONT_HUGE, "2.0")])
    def test_font_scale_restores_previous_value(
        self, device: ScriptedDevice, condition: DeviceCondition, scale: str
    ) -> None:
        driver = make_driver(device)
        driver.apply_condition(condition, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "settings", "put", "system", "font_scale", scale],
            ["shell", "settings", "put", "system", "font_scale", "1.15"],
        ]

    def test_font_scale_null_restores_one(self, device: ScriptedDevice) -> None:
        device.outputs[("shell", "settings", "get", "system", "font_scale")] = "null\n"
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.FONT_LARGE, PKG)
        driver.restore_conditions(PKG)
        assert device.writes()[-1] == ["shell", "settings", "put", "system", "font_scale", "1.0"]

    def test_tablet_sets_size_and_density_and_invalidates_cached_size(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        assert driver.info().screen_width == 1080  # caches 1080x2400
        driver.apply_condition(DeviceCondition.TABLET, PKG)
        device.outputs[("shell", "wm", "size")] = "Physical size: 1080x2400\nOverride size: 1600x2560\n"
        # screen_size() parses the first WxH; what matters is that it's re-read.
        before = sum(1 for c in device.calls if c == ["shell", "wm", "size"])
        driver.info()
        assert sum(1 for c in device.calls if c == ["shell", "wm", "size"]) == before + 1
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "wm", "size", "1600x2560"],
            ["shell", "wm", "density", "320"],
            ["shell", "wm", "density", "reset"],
            ["shell", "wm", "size", "reset"],
        ]
        assert driver._screen_size is None

    def test_small_screen_values(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.SMALL_SCREEN, PKG)
        assert device.writes() == [["shell", "wm", "size", "720x1280"], ["shell", "wm", "density", "320"]]

    def test_rtl_restores_unset_as_zero(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.RTL, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "settings", "put", "global", "debug.force_rtl", "1"],
            ["shell", "settings", "put", "global", "debug.force_rtl", "0"],
        ]

    @pytest.mark.parametrize(("condition", "tag"), [(DeviceCondition.LOCALE_DE, "de-DE"), (DeviceCondition.LOCALE_AR, "ar-EG")])
    def test_app_locale_and_reset(self, device: ScriptedDevice, condition: DeviceCondition, tag: str) -> None:
        driver = make_driver(device)
        driver.apply_condition(condition, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "cmd", "locale", "set-app-locales", PKG, "--locales", tag],
            ["shell", "cmd", "locale", "set-app-locales", PKG],
        ]

    def test_slow_network_on_emulator(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.SLOW_NETWORK, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["emu", "network", "speed", "gsm"],
            ["emu", "network", "delay", "gprs"],
            ["emu", "network", "delay", "none"],
            ["emu", "network", "speed", "full"],
        ]

    def test_slow_network_unsupported_on_physical_device(self, device: ScriptedDevice) -> None:
        driver = make_driver(device, serial="R58M12345ABC")
        with pytest.raises(ConditionUnsupported, match="emulator"):
            driver.apply_condition(DeviceCondition.SLOW_NETWORK, PKG)
        assert device.calls == []
        driver.restore_conditions(PKG)
        assert device.calls == []

    def test_low_memory_restores_previous(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.LOW_MEMORY, PKG)
        driver.restore_conditions(PKG)
        assert device.writes() == [
            ["shell", "settings", "put", "global", "always_finish_activities", "1"],
            ["shell", "settings", "put", "global", "always_finish_activities", "0"],
        ]

    def test_stacked_conditions_restore_in_reverse_order_once(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.DARK_MODE, PKG)
        driver.apply_condition(DeviceCondition.FONT_HUGE, PKG)
        driver.apply_condition(DeviceCondition.RTL, PKG)
        applied = len(device.writes())
        driver.restore_conditions(PKG)
        assert device.writes()[applied:] == [
            ["shell", "settings", "put", "global", "debug.force_rtl", "0"],
            ["shell", "settings", "put", "system", "font_scale", "1.15"],
            ["shell", "cmd", "uimode", "night", "no"],
        ]
        calls = len(device.calls)
        driver.restore_conditions(PKG)  # stack drained -> no-op
        assert len(device.calls) == calls

    def test_restore_never_raises_and_continues_past_failures(self, device: ScriptedDevice) -> None:
        driver = make_driver(device)
        driver.apply_condition(DeviceCondition.DARK_MODE, PKG)
        driver.apply_condition(DeviceCondition.FONT_LARGE, PKG)
        device.failing.add(("shell", "settings", "put"))
        driver.restore_conditions(PKG)  # must not raise
        assert device.calls[-1] == ["shell", "cmd", "uimode", "night", "no"]

    def test_failed_apply_undoes_partial_changes_and_raises_unsupported(self, device: ScriptedDevice) -> None:
        device.failing.add(("shell", "wm", "density"))
        driver = make_driver(device)
        with pytest.raises(ConditionUnsupported, match="tablet"):
            driver.apply_condition(DeviceCondition.TABLET, PKG)
        assert device.writes() == [
            ["shell", "wm", "size", "1600x2560"],
            ["shell", "wm", "density", "320"],  # the failing write
            ["shell", "wm", "size", "reset"],  # undo of what this call already applied
        ]
        calls = len(device.calls)
        driver.restore_conditions(PKG)  # nothing left pending
        assert len(device.calls) == calls

    def test_locale_failure_is_unsupported(self, device: ScriptedDevice) -> None:
        device.failing.add(("shell", "cmd", "locale"))
        with pytest.raises(ConditionUnsupported):
            make_driver(device).apply_condition(DeviceCondition.LOCALE_DE, PKG)

    def test_apply_rejects_invalid_package(self, device: ScriptedDevice) -> None:
        with pytest.raises(InvalidPackageName):
            make_driver(device).apply_condition(DeviceCondition.LOCALE_DE, "com.x && reboot")
        assert device.calls == []

    def test_apply_rejects_non_enum_condition(self, device: ScriptedDevice) -> None:
        with pytest.raises(ValueError):
            make_driver(device).apply_condition("settings put secure x", PKG)  # type: ignore[arg-type]
        assert device.calls == []


# -- hierarchy dumps on never-idle screens ---------------------------------------------

_DUMP = (
    "exec-out", "sh", "-c",
    (
        "rm -f /sdcard/visionagent_dump.xml; "
        "uiautomator dump /sdcard/visionagent_dump.xml 2>&1; "
        "cat /sdcard/visionagent_dump.xml 2>&1"
    ),
)
_XML = '<?xml version="1.0"?><hierarchy><node class="android.widget.Button" text="Go" clickable="true" bounds="[0,0][100,100]"/></hierarchy>'


class IdleFailingDevice(ScriptedDevice):
    """The dump fails with uiautomator's idle error unless animator scale is 0."""

    def __init__(self) -> None:
        super().__init__()
        self.outputs[("shell", "settings", "get", "global", "animator_duration_scale")] = "1.0\n"
        self.animator = "1.0"

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        argv = tuple(args[3:])
        if argv[:5] == ("shell", "settings", "put", "global", "animator_duration_scale"):
            self.animator = argv[5]
        if argv == _DUMP:
            self.calls.append(list(argv))
            # exec-out: everything arrives on stdout, exit code 0 regardless.
            if self.animator != "0":
                out = b"ERROR: could not get idle state.\ncat: /sdcard/visionagent_dump.xml: No such file or directory\n"
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
            out = b"UI hierchary dumped to: /sdcard/visionagent_dump.xml\n" + _XML.encode()
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
        return super().__call__(args)


class TestNeverIdleHierarchy:
    def test_dump_removes_stale_file_and_raises_not_idle(self) -> None:
        from visionagent.drivers.android.adb import HierarchyNotIdle

        dev = IdleFailingDevice()
        with pytest.raises(HierarchyNotIdle):
            AdbClient(serial="x", runner=dev).dump_hierarchy()

    def test_ui_tree_freezes_animators_for_the_dump_and_restores(self) -> None:
        dev = IdleFailingDevice()
        driver = make_driver(dev)
        tree = driver.ui_tree()
        assert [n.text for n in tree.nodes] == ["Go"]
        assert dev.animator == "1.0"  # restored
        puts = [c for c in dev.calls if c[:3] == ["shell", "settings", "put"]]
        assert puts == [
            ["shell", "settings", "put", "global", "animator_duration_scale", "0"],
            ["shell", "settings", "put", "global", "animator_duration_scale", "1.0"],
        ]

    def test_later_dumps_skip_the_doomed_idle_attempt(self) -> None:
        dev = IdleFailingDevice()
        driver = make_driver(dev)
        driver.ui_tree()
        dumps_before = sum(1 for c in dev.calls if tuple(c) == _DUMP)
        driver.ui_tree()
        assert sum(1 for c in dev.calls if tuple(c) == _DUMP) == dumps_before + 1
        assert dev.animator == "1.0"

    def test_status_line_before_xml_is_stripped(self) -> None:
        dev = ScriptedDevice()
        dev.outputs[_DUMP] = "UI hierchary dumped to: /sdcard/visionagent_dump.xml\n" + _XML
        assert AdbClient(serial="x", runner=dev).dump_hierarchy() == _XML

    def test_no_xml_and_no_idle_message_is_an_adb_error(self) -> None:
        from visionagent.drivers.android.adb import AdbError, HierarchyNotIdle

        dev = ScriptedDevice()
        dev.outputs[_DUMP] = "ERROR: null root node returned by UiTestAutomationBridge.\n"
        with pytest.raises(AdbError) as exc:
            AdbClient(serial="x", runner=dev).dump_hierarchy()
        assert not isinstance(exc.value, HierarchyNotIdle)

    def test_idle_screen_never_touches_animator_setting(self) -> None:
        dev = ScriptedDevice()
        dev.outputs[_DUMP] = _XML
        make_driver(dev).ui_tree()
        assert not any("animator_duration_scale" in c for c in dev.calls)
