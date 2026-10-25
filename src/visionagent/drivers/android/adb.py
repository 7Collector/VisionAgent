from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

# argv-based subprocess calls only. No shell=True, no string-interpolated commands,
# anywhere in this file. This is the only place that talks to `adb`; every public
# method is a named, validated operation -- there is no pass-through "run this
# shell command" method on this class or on DeviceDriver above it.

_PACKAGE_RE = re.compile(r"^[a-zA-Z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")

Runner = Callable[[list[str]], "subprocess.CompletedProcess[bytes]"]


class AdbError(RuntimeError):
    pass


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
    ) -> None:
        self.serial = serial
        self.adb_path = adb_path
        self.allowed_packages = set(allowed_packages) if allowed_packages else None
        self.timeout_s = timeout_s
        self._runner: Runner = runner or self._default_runner

    def _default_runner(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(args, capture_output=True, timeout=self.timeout_s, shell=False, check=False)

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
        out = self._run("shell", "wm", "size").decode("utf-8", errors="replace")
        match = re.search(r"(\d+)x(\d+)", out)
        if not match:
            raise AdbError(f"could not parse `wm size` output: {out!r}")
        return int(match.group(1)), int(match.group(2))

    def screencap(self) -> bytes:
        return self._run("exec-out", "screencap", "-p")

    def dump_hierarchy(self) -> str:
        # Combine dump + cat into one exec-out call via shell pipeline.
        # The sh -c argument is a hardcoded literal (no user input), safe per
        # the no-shell-injection constraint. Stderr redirect ensures only XML
        # reaches stdout.
        raw = self._run(
            "exec-out",
            "sh", "-c",
            "uiautomator dump /sdcard/visionagent_dump.xml >/dev/null 2>&1 && cat /sdcard/visionagent_dump.xml"
        )
        return raw.decode("utf-8", errors="replace")

    def current_activity(self) -> str:
        out = self._run(
            "shell", "dumpsys", "window", "windows"
        ).decode("utf-8", errors="replace")
        match = re.search(r"mCurrentFocus=.*?\{.*?\s([\w.]+)/([\w.$]+)\}", out)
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
        # `input text` treats spaces specially; %s is its escape for a literal space.
        escaped = value.replace("%", "%25").replace(" ", "%s")
        self._run("shell", "input", "text", escaped)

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
