from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable
from enum import Enum

from visionagent.drivers.android.probe import (
    PROBE_APK,
    PROBE_COMPONENT,
    PROBE_PACKAGE,
    PROBE_SOCKET_PREFIX,
)

# argv-based subprocess calls only. No shell=True, no string-interpolated commands,
# anywhere in this file. This is the only place that talks to `adb`; every public
# method is a named, validated operation -- there is no pass-through "run this
# shell command" method on this class or on DeviceDriver above it.

_PACKAGE_RE = re.compile(r"^[a-zA-Z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")

Runner = Callable[[list[str]], "subprocess.CompletedProcess[bytes]"]
# Starts a long-running adb process (only ever the probe's `am instrument`);
# returns a handle with poll()/terminate()/wait() like subprocess.Popen.
Spawner = Callable[[list[str]], "subprocess.Popen[bytes]"]


class AdbError(RuntimeError):
    pass


class HierarchyNotIdle(AdbError):
    """`uiautomator dump` gave up waiting for the UI to go idle (~10s) --
    happens on screens with a never-ending animation."""


class InvalidPackageName(AdbError):
    pass


class PackageNotAllowed(AdbError):
    pass


class PackageNotInstalled(AdbError):
    pass


def is_valid_package_name(name: str) -> bool:
    return bool(_PACKAGE_RE.match(name)) and ".." not in name and len(name) <= 255


class AdbClient:
    """Thin, safety-boundary wrapper around `adb`. Every method maps to one
    specific adb invocation with validated, individually-argv'd arguments.
    """

    def __init__(
        self,
        serial: str,
        adb_path: str = "adb",
        allowed_packages: list[str] | None = None,
        timeout_s: int = 30,
        runner: Runner | None = None,
        spawner: Spawner | None = None,
    ) -> None:
        self.serial = serial
        self.adb_path = adb_path
        self.allowed_packages = set(allowed_packages) if allowed_packages else None
        self.timeout_s = timeout_s
        self._runner: Runner = runner or self._default_runner
        self._spawner: Spawner = spawner or self._default_spawner

    def _default_runner(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(args, capture_output=True, timeout=self.timeout_s, shell=False, check=False)

    @staticmethod
    def _default_spawner(args: list[str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False
        )

    def _run(self, *adb_args: str) -> bytes:
        args = [self.adb_path, "-s", self.serial, *adb_args]
        result = self._runner(args)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace") if result.stderr else ""
            raise AdbError(f"adb {' '.join(adb_args)} failed: {stderr.strip()}")
        return result.stdout

    def _validate_package(self, package: str, *, must_be_installed: bool = True) -> str:
        if not is_valid_package_name(package):
            raise InvalidPackageName(f"invalid package name: {package!r}")
        if self.allowed_packages is not None and package not in self.allowed_packages:
            raise PackageNotAllowed(f"package not in allowlist: {package!r}")
        if must_be_installed and package not in self.list_packages():
            raise PackageNotInstalled(f"package not installed on device: {package!r}")
        return package

    # -- state --------------------------------------------------------------

    def screen_size(self) -> tuple[int, int]:
        """Effective size: the override when one is set (conditions like
        SMALL_SCREEN/TABLET set one), else the physical size -- `wm size`
        prints both lines when overridden."""
        out = self._run("shell", "wm", "size").decode("utf-8", errors="replace")
        match = re.search(r"Override size:\s*(\d+)x(\d+)", out) or re.search(r"(\d+)x(\d+)", out)
        if not match:
            raise AdbError(f"could not parse `wm size` output: {out!r}")
        return int(match.group(1)), int(match.group(2))

    def screencap(self) -> bytes:
        """Raw PNG bytes of the current screen (`screencap -p`)."""
        return self._run("exec-out", "screencap", "-p")

    def dump_hierarchy(self) -> str:
        """Raw `uiautomator dump` XML. Raises HierarchyNotIdle when the screen
        never went idle (continuously animating UIs) -- see
        AndroidDriver.ui_tree for the recovery.

        One exec-out round trip via a hardcoded `sh -c` literal (no caller
        input reaches it). The old file is removed first so a failed dump can
        never return a stale hierarchy. exec-out merges stderr into stdout
        and doesn't carry a reliable exit code (uiautomator exits 0 even on
        failure anyway), so the output is treated as one stream: everything
        from the XML declaration on is the hierarchy; no XML means failure,
        and the text before it says why.
        """
        raw = self._run(
            "exec-out",
            "sh", "-c",
            "rm -f /sdcard/visionagent_dump.xml; "
            "uiautomator dump /sdcard/visionagent_dump.xml 2>&1; "
            "cat /sdcard/visionagent_dump.xml 2>&1",
        ).decode("utf-8", errors="replace")
        start = raw.find("<?xml")
        if start == -1:
            start = raw.find("<hierarchy")
        if start == -1:
            message = " ".join(raw.split())[:300]
            if "idle state" in raw:
                raise HierarchyNotIdle(f"uiautomator dump: {message}")
            raise AdbError(f"uiautomator dump returned no hierarchy: {message}")
        return raw[start:]

    def current_activity(self) -> str:
        """Package of the foreground app, or "" if it can't be determined --
        callers must treat "" as unknown, never as "still in the app".

        `dumpsys window windows` no longer prints mCurrentFocus on newer
        builds (seen on HyperOS / Android 15), so read plain `dumpsys window`
        and fall back to the resumed activity from the activity manager."""
        out = self._run("shell", "dumpsys", "window").decode("utf-8", errors="replace")
        match = _FOCUS_RE.search(out)
        if match is None:
            out = self._run("shell", "dumpsys", "activity", "activities").decode("utf-8", errors="replace")
            match = _RESUMED_RE.search(out)
        return match.group(1) if match else ""

    def list_packages(self, third_party: bool = False) -> list[str]:
        args = ["shell", "pm", "list", "packages"]
        if third_party:
            args.append("-3")  # only user-installed apps -- excludes the ~800 system packages
        out = self._run(*args).decode("utf-8", errors="replace")
        return sorted(
            line.split(":", 1)[1].strip()
            for line in out.splitlines()
            if line.startswith("package:")
        )

    _GENERIC_PACKAGE_SEGMENTS = frozenset(
        {"com", "org", "net", "io", "app", "android", "mobile", "inc", "co", "ltd", "the"}
    )

    def humanize_package(self, package: str) -> str:
        """Cheap, local (no adb call) stand-in for a real app label -- e.g.
        "com.acme.shop.android" -> "Shop". Good enough to make a package list
        scannable; resolve_label() gets the real label for whichever one is
        actually selected."""
        segments = [p for p in package.split(".") if p and p.lower() not in self._GENERIC_PACKAGE_SEGMENTS]
        if not segments:
            return package
        label = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", segments[-1])  # camelCase -> spaced words
        label = label.replace("_", " ").replace("-", " ").strip()
        return label.title() if label else package

    def resolve_label(self, package: str) -> str:
        """Best-effort real app label for one package: pulls its APK and
        reads the label with aapt2 if it's on PATH. Any failure (no aapt2,
        pull failure, unparseable badging output) degrades to
        humanize_package rather than raising -- this is a nice-to-have for
        the app-picker chip, not load-bearing on anything else."""
        if not is_valid_package_name(package):
            raise InvalidPackageName(f"invalid package name: {package!r}")

        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        aapt2 = shutil.which("aapt2")
        if aapt2 is None:
            return self.humanize_package(package)
        try:
            path_out = self._run("shell", "pm", "path", package).decode("utf-8", errors="replace")
            match = re.search(r"package:(\S+)", path_out)
            if not match:
                return self.humanize_package(package)
            remote_apk = match.group(1)
            with tempfile.TemporaryDirectory() as tmpdir:
                local_apk = Path(tmpdir) / "app.apk"
                self._run("pull", remote_apk, str(local_apk))
                if not local_apk.exists():
                    return self.humanize_package(package)
                badging = subprocess.run(
                    [aapt2, "dump", "badging", str(local_apk)],
                    capture_output=True,
                    timeout=self.timeout_s,
                    check=False,
                )
                label_match = re.search(
                    r"application-label:'([^']*)'", badging.stdout.decode("utf-8", errors="replace")
                )
                if label_match and label_match.group(1).strip():
                    return label_match.group(1).strip()
        except (AdbError, OSError, subprocess.TimeoutExpired):
            pass
        return self.humanize_package(package)

    # -- input ----------------------------------------------------------------

    def tap(self, x: int, y: int, width: int, height: int) -> None:
        x = max(0, min(int(x), width - 1))
        y = max(0, min(int(y), height - 1))
        self._run("shell", "input", "tap", str(x), str(y))

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, width: int, height: int, duration_ms: int = 300
    ) -> None:
        clamp_x = lambda v: max(0, min(int(v), width - 1))
        clamp_y = lambda v: max(0, min(int(v), height - 1))
        duration_ms = max(1, min(int(duration_ms), 10_000))
        self._run(
            "shell",
            "input",
            "swipe",
            str(clamp_x(x1)),
            str(clamp_y(y1)),
            str(clamp_x(x2)),
            str(clamp_y(y2)),
            str(duration_ms),
        )

    def text(self, value: str, max_length: int = 500) -> None:
        if len(value) > max_length:
            raise AdbError(f"text too long ({len(value)} > {max_length})")
        # `input text` treats spaces specially; %s is its escape for a literal
        # space (it decodes nothing else, so `%` itself goes through as-is).
        escaped = value.replace(" ", "%s")
        # `adb shell a b c` joins its args into ONE string that the device
        # runs through `sh -c`, so model/project-controlled text must be
        # shell-quoted or `;`, `$(...)`, backticks etc. execute on the device.
        self._run("shell", "input", "text", shlex.quote(escaped))

    def keyevent(self, android_keycode: str) -> None:
        # Callers pass a pre-validated NavKey -> keycode mapping; this method
        # itself still refuses to accept anything that isn't a bare keycode token.
        if not re.match(r"^[A-Z0-9_]+$", android_keycode):
            raise AdbError(f"invalid keycode: {android_keycode!r}")
        self._run("shell", "input", "keyevent", android_keycode)

    # -- app lifecycle --------------------------------------------------------

    def launch(self, package: str) -> None:
        self._validate_package(package)
        self._run(
            "shell",
            "monkey",
            "-p",
            package,
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
        )

    def force_stop(self, package: str) -> None:
        self._validate_package(package)
        self._run("shell", "am", "force-stop", package)

    # -- diagnostics (audit) --------------------------------------------------
    #
    # Same rules as everything above: one named adb invocation per method,
    # every variable argument validated against a regex or a closed set
    # before it reaches argv. Read-only diagnostics that take a package
    # regex/allowlist-check it but skip the installed check (it would cost a
    # `pm list packages` round trip on every poll, and the command fails
    # harmlessly for an unknown package anyway).

    def _shell_text(self, *args: str) -> str:
        return self._run("shell", *args).decode("utf-8", errors="replace")

    def display_density(self) -> int:
        """Effective display density: the override if one is set, else the
        physical density (`wm density` prints both lines when overridden)."""
        out = self._shell_text("wm", "density")
        override = re.search(r"Override density:\s*(\d+)", out)
        physical = re.search(r"Physical density:\s*(\d+)", out)
        match = override or physical
        if not match:
            raise AdbError(f"could not parse `wm density` output: {out!r}")
        return int(match.group(1))

    def resolve_launcher_activity(self, package: str) -> str:
        """The package's launcher component, e.g. "com.x/.MainActivity".
        The returned string is validated against a strict component regex
        (and must belong to `package`) before anyone can pass it on."""
        self._validate_package(package, must_be_installed=False)
        out = self._shell_text(
            "cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", package
        )
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        component = lines[-1] if lines else ""
        if not is_valid_component(component) or component.split("/", 1)[0] != package:
            raise AdbError(f"no launcher activity resolved for {package!r}: {out.strip()!r}")
        return component

    def start_activity_wait(self, component: str) -> str:
        """`am start -W` on a launcher component; returns am's raw report
        (TotalTime/WaitTime lines) for the caller to parse."""
        if not is_valid_component(component):
            raise AdbError(f"invalid component: {component!r}")
        self._validate_package(component.split("/", 1)[0], must_be_installed=False)
        return self._shell_text(
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.LAUNCHER",
            "-n",
            component,
        )

    def reset_gfxinfo(self, package: str) -> None:
        self._validate_package(package, must_be_installed=False)
        self._run("shell", "dumpsys", "gfxinfo", package, "reset")

    def gfxinfo(self, package: str) -> str:
        self._validate_package(package, must_be_installed=False)
        return self._shell_text("dumpsys", "gfxinfo", package)

    def meminfo(self, package: str) -> str:
        self._validate_package(package, must_be_installed=False)
        return self._shell_text("dumpsys", "meminfo", package)

    def logcat_crash_buffer(self) -> str:
        """Dumps (never clears) the last 2000 lines of the crash buffer."""
        return self._shell_text("logcat", "-d", "-b", "crash", "-v", "epoch", "-t", str(_LOGCAT_TAIL))

    def logcat_anr_lines(self) -> str:
        """Dumps (never clears) ActivityManager error lines -- where
        "ANR in <process>" is reported -- from the main+system buffers."""
        return self._shell_text(
            "logcat", "-d", "-b", "main,system", "-v", "epoch", "-t", str(_LOGCAT_TAIL), "-s", "ActivityManager:E"
        )

    def night_mode(self) -> str:
        """Current `cmd uimode night` value ("yes"/"no"/"auto"/"custom")."""
        out = self._shell_text("cmd", "uimode", "night")
        match = re.search(r"Night mode:\s*(\w+)", out)
        if not match:
            raise AdbError(f"could not parse `cmd uimode night` output: {out!r}")
        return match.group(1).lower()

    def set_night_mode(self, mode: str) -> None:
        if mode not in _NIGHT_MODES:
            raise AdbError(f"invalid night mode: {mode!r}")
        self._run("shell", "cmd", "uimode", "night", mode)

    def get_setting(self, setting: DeviceSetting) -> str:
        """Raw `settings get` value -- "null" when the key has never been set."""
        namespace, key = _SETTING_KEYS[DeviceSetting(setting)]
        return self._shell_text("settings", "get", namespace, key).strip()

    def put_setting(self, setting: DeviceSetting, value: str) -> None:
        namespace, key = _SETTING_KEYS[DeviceSetting(setting)]
        if not _NUMERIC_SETTING_RE.match(value):
            raise AdbError(f"invalid setting value: {value!r}")
        self._run("shell", "settings", "put", namespace, key, value)

    def set_display_size(self, width: int, height: int) -> None:
        width, height = int(width), int(height)
        if not (_MIN_DISPLAY_PX <= width <= _MAX_DISPLAY_PX and _MIN_DISPLAY_PX <= height <= _MAX_DISPLAY_PX):
            raise AdbError(f"display size out of range: {width}x{height}")
        self._run("shell", "wm", "size", f"{width}x{height}")

    def reset_display_size(self) -> None:
        self._run("shell", "wm", "size", "reset")

    def set_display_density(self, dpi: int) -> None:
        dpi = int(dpi)
        if not _MIN_DPI <= dpi <= _MAX_DPI:
            raise AdbError(f"density out of range: {dpi}")
        self._run("shell", "wm", "density", str(dpi))

    def reset_display_density(self) -> None:
        self._run("shell", "wm", "density", "reset")

    def set_app_locales(self, package: str, locale: str | None) -> None:
        """Per-app locale (Android 13+). `locale=None` clears the per-app
        override: `set-app-locales <pkg>` with no `--locales` sets the empty
        locale list, i.e. "follow the system locale"."""
        self._validate_package(package, must_be_installed=False)
        if locale is None:
            self._run("shell", "cmd", "locale", "set-app-locales", package)
            return
        if not _LOCALE_RE.match(locale):
            raise AdbError(f"invalid locale tag: {locale!r}")
        self._run("shell", "cmd", "locale", "set-app-locales", package, "--locales", locale)

    def is_emulator(self) -> bool:
        return self.serial.startswith("emulator-")

    def _emu(self, *args: str) -> None:
        if not self.is_emulator():
            raise AdbError(f"emulator console commands need an emulator serial, got {self.serial!r}")
        out = self._run("emu", *args).decode("utf-8", errors="replace")
        # The emulator console answers "KO: <reason>" (exit status 0) on error.
        if any(line.strip().startswith("KO") for line in out.splitlines()):
            raise AdbError(f"adb emu {' '.join(args)} failed: {out.strip()}")

    def emu_network_speed(self, profile: str) -> None:
        if profile not in _EMU_NETWORK_SPEEDS:
            raise AdbError(f"invalid network speed profile: {profile!r}")
        self._emu("network", "speed", profile)

    def emu_network_delay(self, profile: str) -> None:
        if profile not in _EMU_NETWORK_DELAYS:
            raise AdbError(f"invalid network delay profile: {profile!r}")
        self._emu("network", "delay", profile)

    def send_trim_memory(self, package: str, level: str) -> None:
        self._validate_package(package, must_be_installed=False)
        if level not in _TRIM_LEVELS:
            raise AdbError(f"invalid trim-memory level: {level!r}")
        self._run("shell", "am", "send-trim-memory", package, level)

    # -- on-device probe (see drivers/android/probe.py) ------------------------
    #
    # Every argument here is a module constant except the token (strict hex)
    # and the forwarded port (an int this client parsed itself). The APK path
    # is the one bundled with this package -- callers can't install anything
    # else through this class.

    def probe_version_code(self) -> int | None:
        """Installed probe versionCode, or None if it isn't installed."""
        out = self._shell_text("pm", "list", "packages", "--show-versioncode", PROBE_PACKAGE)
        for line in out.splitlines():
            match = re.match(r"^package:(\S+)\s+versionCode:(\d+)", line.strip())
            if match and match.group(1) == PROBE_PACKAGE:
                return int(match.group(2))
        return None

    def install_probe(self) -> None:
        if not PROBE_APK.is_file():
            raise AdbError(f"probe APK missing: {PROBE_APK} (run android/probe/build.sh)")
        out = self._run("install", "-r", "-t", str(PROBE_APK)).decode("utf-8", errors="replace")
        if "Success" not in out:
            raise AdbError(f"probe install failed: {' '.join(out.split())[:300]}")

    def start_probe(self, token: str, socket_suffix: str) -> subprocess.Popen[bytes]:
        """Spawns `am instrument -w` for the probe; it runs until the returned
        process is terminated or the probe is force-stopped."""
        if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
            raise AdbError("probe token must be 32-64 lowercase hex chars")
        _check_socket_suffix(socket_suffix)
        return self._spawner(
            [
                self.adb_path, "-s", self.serial, "shell", "am", "instrument", "-w",
                "-e", "token", token, "-e", "socket", socket_suffix, PROBE_COMPONENT,
            ]
        )

    def forward_probe(self, socket_suffix: str) -> int:
        """`adb forward tcp:0 localabstract:<probe socket>`; returns the host port adb picked."""
        _check_socket_suffix(socket_suffix)
        out = self._run("forward", "tcp:0", f"localabstract:{PROBE_SOCKET_PREFIX}{socket_suffix}").decode(
            "utf-8", errors="replace"
        )
        match = re.search(r"(\d+)", out)
        if not match:
            raise AdbError(f"could not parse `adb forward` output: {out!r}")
        return int(match.group(1))

    def remove_forward(self, port: int) -> None:
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise AdbError(f"invalid port: {port!r}")
        self._run("forward", "--remove", f"tcp:{port}")

    def stop_probe(self) -> None:
        self._run("shell", "am", "force-stop", PROBE_PACKAGE)


# "mCurrentFocus=Window{2ef0afd u0 com.pkg/com.pkg.Main}" (not "=null"), and
# "topResumedActivity=ActivityRecord{9604 u0 com.pkg/.Main t1188}".
_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z][\w.]*)/[^\s}]+")
_RESUMED_RE = re.compile(r"(?:topResumedActivity|mResumedActivity|ResumedActivity):?\s*=?\s*ActivityRecord\{[^}]*?\s([A-Za-z][\w.]*)/")


def _check_socket_suffix(suffix: str) -> None:
    if not isinstance(suffix, str) or not re.fullmatch(r"[0-9a-f]{16,64}", suffix):
        raise AdbError("probe socket suffix must be 16-64 lowercase hex chars")


# -- diagnostics validation tables --------------------------------------------

# "pkg/.Activity" or "pkg/fully.qualified.Activity". Deliberately no `$`
# (inner classes): adb joins shell argv into one device-side shell string,
# where `$` would expand.
_COMPONENT_RE = re.compile(
    r"^[a-zA-Z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+/\.?[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$"
)


def is_valid_component(component: str) -> bool:
    if not _COMPONENT_RE.match(component) or len(component) > 512:
        return False
    return is_valid_package_name(component.split("/", 1)[0])


class DeviceSetting(str, Enum):
    """The closed set of `settings` keys this client may read or write."""

    FONT_SCALE = "font_scale"
    FORCE_RTL = "force_rtl"
    ALWAYS_FINISH_ACTIVITIES = "always_finish_activities"
    ANIMATOR_DURATION_SCALE = "animator_duration_scale"


_SETTING_KEYS: dict[DeviceSetting, tuple[str, str]] = {
    DeviceSetting.FONT_SCALE: ("system", "font_scale"),
    DeviceSetting.FORCE_RTL: ("global", "debug.force_rtl"),
    DeviceSetting.ALWAYS_FINISH_ACTIVITIES: ("global", "always_finish_activities"),
    DeviceSetting.ANIMATOR_DURATION_SCALE: ("global", "animator_duration_scale"),
}

_NUMERIC_SETTING_RE = re.compile(r"^\d{1,4}(\.\d{1,4})?$")
_LOCALE_RE = re.compile(r"^[a-z]{2,3}(-[A-Z]{2})?$")
_NIGHT_MODES = frozenset({"yes", "no", "auto", "custom"})
_EMU_NETWORK_SPEEDS = frozenset({"gsm", "hscsd", "gprs", "edge", "umts", "hsdpa", "lte", "evdo", "full"})
_EMU_NETWORK_DELAYS = frozenset({"gsm", "gprs", "edge", "umts", "none"})
_TRIM_LEVELS = frozenset(
    {"HIDDEN", "RUNNING_MODERATE", "BACKGROUND", "RUNNING_LOW", "MODERATE", "RUNNING_CRITICAL", "COMPLETE"}
)
_MIN_DISPLAY_PX, _MAX_DISPLAY_PX = 240, 8192
_MIN_DPI, _MAX_DPI = 72, 1000
_LOGCAT_TAIL = 2000
_TOKEN_RE = re.compile(r"^[0-9a-f]{32,64}$")
