from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from visionagent.drivers.android.adb import (
    AdbClient,
    AdbError,
    InvalidPackageName,
    PackageNotAllowed,
    PackageNotInstalled,
    is_valid_package_name,
)


class FakeRunner:
    """Records every argv list it's called with and returns a canned response,
    keyed by matching the leading args. Lets tests assert exactly what reached
    the subprocess boundary without touching a real shell."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.packages = ["com.example.app", "com.android.settings"]
        self.pm_paths: dict[str, str] = {}

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        if args[3] == "pull":
            # `adb -s <serial> pull <remote> <local>` -- not a `shell` command,
            # so it doesn't go through the shell_args branch below. Actually
            # write the local destination so callers' Path.exists() checks
            # see a real (fake) pulled file.
            Path(args[5]).write_bytes(b"fake-apk-bytes")
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")
        shell_args = args[4:]  # strip [adb_path, "-s", serial, "shell"]
        if shell_args[:2] == ["pm", "list"]:
            out = "\n".join(f"package:{p}" for p in self.packages).encode()
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
        if shell_args[:2] == ["pm", "path"]:
            package = shell_args[2]
            remote = self.pm_paths.get(package)
            out = f"package:{remote}".encode() if remote else b""
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr=b"")
        if shell_args[:2] == ["wm", "size"]:
            return subprocess.CompletedProcess(args, 0, stdout=b"Physical size: 1080x2400", stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def client(runner: FakeRunner) -> AdbClient:
    return AdbClient(serial="emulator-5554", runner=runner)


class TestPackageNameValidation:
    @pytest.mark.parametrize(
        "name",
        [
            "com.example.app",
            "com.example.app.debug",
            "a.b",
        ],
    )
    def test_valid_names_accepted(self, name: str) -> None:
        assert is_valid_package_name(name)

    @pytest.mark.parametrize(
        "name",
        [
            "com.x; rm -rf /",
            "com.x && echo pwned",
            "../../etc/passwd",
            "com.x/../../y",
            "com.x`whoami`",
            "com.x$(whoami)",
            "com.x|cat",
            "",
            "com",  # no dot -> not a package
            "1com.example",  # can't start with digit
            "com.example ",  # trailing space
        ],
    )
    def test_malicious_or_malformed_names_rejected(self, name: str) -> None:
        assert not is_valid_package_name(name)

    def test_launch_rejects_invalid_package_before_touching_subprocess(
        self, client: AdbClient, runner: FakeRunner
    ) -> None:
        with pytest.raises(InvalidPackageName):
            client.launch("com.x; rm -rf /")
        assert runner.calls == []  # never reached the subprocess boundary

    def test_launch_rejects_package_not_installed(self, client: AdbClient) -> None:
        with pytest.raises(PackageNotInstalled):
            client.launch("com.notinstalled.app")

    def test_launch_accepts_installed_package(self, client: AdbClient, runner: FakeRunner) -> None:
        client.launch("com.example.app")
        assert any(c[4:6] == ["monkey", "-p"] for c in runner.calls)

    def test_force_stop_rejects_disallowed_package(self, runner: FakeRunner) -> None:
        client = AdbClient(serial="s", runner=runner, allowed_packages=["com.example.app"])
        with pytest.raises(PackageNotAllowed):
            client.force_stop("com.android.settings")

    def test_force_stop_allows_allowlisted_package(self, runner: FakeRunner) -> None:
        client = AdbClient(serial="s", runner=runner, allowed_packages=["com.example.app"])
        client.force_stop("com.example.app")
        assert any(c[4:6] == ["am", "force-stop"] for c in runner.calls)


class TestCoordinateClamping:
    def test_tap_clamps_out_of_bounds_coordinates(self, client: AdbClient, runner: FakeRunner) -> None:
        client.tap(-50, 999999, width=1080, height=2400)
        call = next(c for c in runner.calls if c[4:6] == ["input", "tap"])
        assert call[6:8] == ["0", "2399"]

    def test_swipe_clamps_both_endpoints(self, client: AdbClient, runner: FakeRunner) -> None:
        client.swipe(-10, -10, 5000, 5000, width=1080, height=2400)
        call = next(c for c in runner.calls if c[4:6] == ["input", "swipe"])
        assert call[6:10] == ["0", "0", "1079", "2399"]

    def test_swipe_duration_is_capped(self, client: AdbClient, runner: FakeRunner) -> None:
        client.swipe(0, 0, 10, 10, width=1080, height=2400, duration_ms=999_999)
        call = next(c for c in runner.calls if c[4:6] == ["input", "swipe"])
        assert call[10] == "10000"


class TestKeyevent:
    def test_rejects_non_keycode_token(self, client: AdbClient) -> None:
        with pytest.raises(AdbError):
            client.keyevent("BACK; reboot")

    def test_accepts_valid_keycode(self, client: AdbClient, runner: FakeRunner) -> None:
        client.keyevent("KEYCODE_BACK")
        call = next(c for c in runner.calls if c[4:6] == ["input", "keyevent"])
        assert call[6] == "KEYCODE_BACK"


class TestText:
    def test_rejects_text_over_max_length(self, client: AdbClient) -> None:
        with pytest.raises(AdbError):
            client.text("x" * 1000, max_length=500)

    def test_escapes_spaces(self, client: AdbClient, runner: FakeRunner) -> None:
        client.text("hello world")
        call = next(c for c in runner.calls if c[4:6] == ["input", "text"])
        assert call[6] == "hello%sworld"


class TestNoShellEscapeHatch:
    def test_subprocess_never_invoked_with_shell_true(self) -> None:
        client = AdbClient(serial="emulator-5554")
        # inspect the real default runner's closure for a shell=True footgun
        import inspect

        src = inspect.getsource(client._default_runner)
        assert "shell=True" not in src

    def test_public_surface_has_no_generic_shell_method(self) -> None:
        public_methods = {name for name in dir(AdbClient) if not name.startswith("_")}
        assert "shell" not in public_methods
        assert "run" not in public_methods
        assert "execute" not in public_methods

    def test_adb_error_surfaces_stderr(self, runner: FakeRunner) -> None:
        def failing(args: list[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"device offline")

        client = AdbClient(serial="s", runner=failing)
        with pytest.raises(AdbError, match="device offline"):
            client.screencap()


class TestPackagesForAppPicker:
    def test_list_packages_third_party_adds_dash_3_flag(self, client: AdbClient, runner: FakeRunner) -> None:
        client.list_packages(third_party=True)
        call = next(c for c in runner.calls if c[4:6] == ["pm", "list"])
        assert call[4:7] == ["pm", "list", "packages"]
        assert "-3" in call

    def test_list_packages_default_omits_dash_3_flag(self, client: AdbClient, runner: FakeRunner) -> None:
        client.list_packages()
        call = next(c for c in runner.calls if c[4:6] == ["pm", "list"])
        assert "-3" not in call

    @pytest.mark.parametrize(
        ("package", "expected"),
        [
            ("com.acme.shop", "Shop"),
            ("com.acme.shopping.android", "Shopping"),
            ("org.mycompany.fancyApp", "Fancy App"),
            ("io.example.my_cool_app", "My Cool App"),
        ],
    )
    def test_humanize_package(self, client: AdbClient, package: str, expected: str) -> None:
        assert client.humanize_package(package) == expected

    def test_humanize_package_falls_back_to_raw_id_when_everything_is_generic(self, client: AdbClient) -> None:
        assert client.humanize_package("com.app") == "com.app"

    def test_resolve_label_rejects_invalid_package_before_touching_subprocess(
        self, client: AdbClient, runner: FakeRunner
    ) -> None:
        with pytest.raises(InvalidPackageName):
            client.resolve_label("com.x; rm -rf /")
        assert runner.calls == []

    def test_resolve_label_falls_back_when_aapt2_not_on_path(
        self, client: AdbClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name: None)
        assert client.resolve_label("com.acme.shop") == client.humanize_package("com.acme.shop")

    def test_resolve_label_falls_back_when_pm_path_has_no_match(
        self, client: AdbClient, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/aapt2")
        # runner.pm_paths has no entry for this package -> `pm path` returns empty
        assert client.resolve_label("com.acme.shop") == client.humanize_package("com.acme.shop")

    def test_resolve_label_reads_real_label_from_aapt2_badging(
        self, client: AdbClient, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runner.pm_paths["com.acme.shop"] = "/data/app/com.acme.shop/base.apk"
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/aapt2")
        monkeypatch.setattr(
            "subprocess.run",
            lambda *a, **k: subprocess.CompletedProcess(
                a[0], 0, stdout=b"application-label:'Acme Shop'\n", stderr=b""
            ),
        )
        assert client.resolve_label("com.acme.shop") == "Acme Shop"


class TestDiagnosticsCommands:
    """Exact argv + validate-first behaviour for the audit-facing methods."""

    def _last(self, runner: FakeRunner) -> list[str]:
        return runner.calls[-1][3:]  # strip [adb_path, "-s", serial]

    def test_display_density_argv(self, client: AdbClient, runner: FakeRunner) -> None:
        with pytest.raises(AdbError):  # FakeRunner returns empty output -> unparseable
            client.display_density()
        assert self._last(runner) == ["shell", "wm", "density"]

    def test_gfxinfo_and_reset_argv(self, client: AdbClient, runner: FakeRunner) -> None:
        client.reset_gfxinfo("com.example.app")
        assert self._last(runner) == ["shell", "dumpsys", "gfxinfo", "com.example.app", "reset"]
        client.gfxinfo("com.example.app")
        assert self._last(runner) == ["shell", "dumpsys", "gfxinfo", "com.example.app"]

    def test_read_only_diagnostics_skip_installed_check(self, client: AdbClient, runner: FakeRunner) -> None:
        client.meminfo("com.notinstalled.app")
        assert runner.calls == [
            ["adb", "-s", "emulator-5554", "shell", "dumpsys", "meminfo", "com.notinstalled.app"]
        ]

    def test_logcat_reads_never_clear(self, client: AdbClient, runner: FakeRunner) -> None:
        client.logcat_crash_buffer()
        assert self._last(runner) == ["shell", "logcat", "-d", "-b", "crash", "-v", "epoch", "-t", "2000"]
        client.logcat_anr_lines()
        assert self._last(runner) == [
            "shell", "logcat", "-d", "-b", "main,system", "-v", "epoch", "-t", "2000", "-s", "ActivityManager:E",
        ]
        assert not any("-c" in call for call in runner.calls)

    @pytest.mark.parametrize(
        "method",
        ["reset_gfxinfo", "gfxinfo", "meminfo", "resolve_launcher_activity"],
    )
    def test_diagnostics_reject_invalid_package_before_subprocess(
        self, client: AdbClient, runner: FakeRunner, method: str
    ) -> None:
        with pytest.raises(InvalidPackageName):
            getattr(client, method)("com.x; reboot")
        assert runner.calls == []

    def test_diagnostics_respect_allowlist(self, runner: FakeRunner) -> None:
        client = AdbClient(serial="s", runner=runner, allowed_packages=["com.example.app"])
        with pytest.raises(PackageNotAllowed):
            client.meminfo("com.android.settings")
        assert runner.calls == []

    def test_start_activity_wait_argv(self, client: AdbClient, runner: FakeRunner) -> None:
        client.start_activity_wait("com.example.app/.MainActivity")
        assert self._last(runner) == [
            "shell", "am", "start", "-W", "-a", "android.intent.action.MAIN",
            "-c", "android.intent.category.LAUNCHER", "-n", "com.example.app/.MainActivity",
        ]

    @pytest.mark.parametrize(
        "component",
        [
            "com.example.app/.Main;reboot",
            "com.example.app/.Main$Inner",
            "com.example.app/../x",
            "com.example.app",
            "com.example.app/",
            "com.example.app/.Main Activity",
            "/.Main",
        ],
    )
    def test_start_activity_wait_rejects_bad_components(
        self, client: AdbClient, runner: FakeRunner, component: str
    ) -> None:
        with pytest.raises(AdbError):
            client.start_activity_wait(component)
        assert runner.calls == []

    def test_night_mode_set_only_accepts_closed_set(self, client: AdbClient, runner: FakeRunner) -> None:
        client.set_night_mode("yes")
        assert self._last(runner) == ["shell", "cmd", "uimode", "night", "yes"]
        with pytest.raises(AdbError):
            client.set_night_mode("yes; reboot")
        assert len(runner.calls) == 1

    def test_settings_argv_maps_enum_to_namespace_and_key(self, client: AdbClient, runner: FakeRunner) -> None:
        from visionagent.drivers.android.adb import DeviceSetting

        client.put_setting(DeviceSetting.FONT_SCALE, "1.3")
        assert self._last(runner) == ["shell", "settings", "put", "system", "font_scale", "1.3"]
        client.put_setting(DeviceSetting.FORCE_RTL, "1")
        assert self._last(runner) == ["shell", "settings", "put", "global", "debug.force_rtl", "1"]
        client.get_setting(DeviceSetting.ALWAYS_FINISH_ACTIVITIES)
        assert self._last(runner) == ["shell", "settings", "get", "global", "always_finish_activities"]

    def test_settings_reject_unknown_key_and_non_numeric_value(self, client: AdbClient, runner: FakeRunner) -> None:
        from visionagent.drivers.android.adb import DeviceSetting

        with pytest.raises(ValueError):
            client.get_setting("adb_enabled")  # type: ignore[arg-type]
        with pytest.raises(AdbError):
            client.put_setting(DeviceSetting.FONT_SCALE, "1; reboot")
        assert runner.calls == []

    def test_display_size_and_density_bounds(self, client: AdbClient, runner: FakeRunner) -> None:
        client.set_display_size(720, 1280)
        assert self._last(runner) == ["shell", "wm", "size", "720x1280"]
        client.set_display_density(320)
        assert self._last(runner) == ["shell", "wm", "density", "320"]
        client.reset_display_size()
        assert self._last(runner) == ["shell", "wm", "size", "reset"]
        client.reset_display_density()
        assert self._last(runner) == ["shell", "wm", "density", "reset"]
        calls = len(runner.calls)
        with pytest.raises(AdbError):
            client.set_display_size(10, 99999)
        with pytest.raises(AdbError):
            client.set_display_density(5)
        assert len(runner.calls) == calls

    def test_app_locales_argv_and_validation(self, client: AdbClient, runner: FakeRunner) -> None:
        client.set_app_locales("com.example.app", "de-DE")
        assert self._last(runner) == [
            "shell", "cmd", "locale", "set-app-locales", "com.example.app", "--locales", "de-DE",
        ]
        client.set_app_locales("com.example.app", None)
        assert self._last(runner) == ["shell", "cmd", "locale", "set-app-locales", "com.example.app"]
        calls = len(runner.calls)
        with pytest.raises(AdbError):
            client.set_app_locales("com.example.app", "de;reboot")
        with pytest.raises(InvalidPackageName):
            client.set_app_locales("com.x|cat", "de-DE")
        assert len(runner.calls) == calls

    def test_emu_network_argv_on_emulator(self, client: AdbClient, runner: FakeRunner) -> None:
        client.emu_network_speed("gsm")
        assert self._last(runner) == ["emu", "network", "speed", "gsm"]
        client.emu_network_delay("gprs")
        assert self._last(runner) == ["emu", "network", "delay", "gprs"]
        with pytest.raises(AdbError):
            client.emu_network_speed("fast; kill")

    def test_emu_refused_for_physical_serial(self, runner: FakeRunner) -> None:
        client = AdbClient(serial="R58M12345", runner=runner)
        with pytest.raises(AdbError):
            client.emu_network_speed("gsm")
        assert runner.calls == []

    def test_emu_ko_reply_raises(self) -> None:
        def ko(args: list[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(args, 0, stdout=b"KO: bad speed\r\n", stderr=b"")

        with pytest.raises(AdbError, match="KO"):
            AdbClient(serial="emulator-5554", runner=ko).emu_network_speed("gsm")

    def test_send_trim_memory_argv_and_level_validation(self, client: AdbClient, runner: FakeRunner) -> None:
        client.send_trim_memory("com.example.app", "RUNNING_CRITICAL")
        assert self._last(runner) == ["shell", "am", "send-trim-memory", "com.example.app", "RUNNING_CRITICAL"]
        with pytest.raises(AdbError):
            client.send_trim_memory("com.example.app", "80")
        assert len(runner.calls) == 1

    def test_public_surface_still_has_no_generic_shell_method(self) -> None:
        public_methods = {name for name in dir(AdbClient) if not name.startswith("_")}
        assert not public_methods & {"shell", "run", "execute", "emu", "logcat", "settings"}


class TestTextIsShellSafe:
    """`adb shell` joins argv into one string the device runs via `sh -c`;
    text() is reachable from the model (input_text tool) and from project
    credentials, so it must reach the device as exactly one literal word."""

    @pytest.mark.parametrize(
        "value",
        [
            "x;am force-stop com.foo",
            "$(reboot)",
            "`id`",
            "a && b || c | d",
            "p@ss'w\"o<r>d&",
            "50% off",
            "line1\nline2",
            "${IFS}",
        ],
    )
    def test_metacharacters_arrive_as_one_literal_argument(self, value: str) -> None:
        import shlex

        calls: list[list[str]] = []

        def runner(args: list[str]) -> subprocess.CompletedProcess[bytes]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

        AdbClient(serial="x", runner=runner).text(value)
        device_command = " ".join(calls[0][4:])  # what adbd hands to `sh -c`
        assert shlex.split(device_command) == ["input", "text", value.replace(" ", "%s")]


def test_screen_size_prefers_override() -> None:
    def runner(args: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args, 0, stdout=b"Physical size: 1080x2400\nOverride size: 720x1280\n", stderr=b""
        )

    assert AdbClient(serial="x", runner=runner).screen_size() == (720, 1280)


class TestCurrentActivity:
    FOCUS = "  mCurrentFocus=Window{2ef0afd u0 com.miui.weather2/com.miui.weather2.ActivitySet}\n"
    RESUMED = "    topResumedActivity=ActivityRecord{96042431 u0 com.miui.bugreport/.ui.FeedbackActivity t1188}\n"

    @staticmethod
    def _client(outputs: dict[tuple[str, ...], str]) -> tuple[AdbClient, list[list[str]]]:
        calls: list[list[str]] = []

        def runner(args: list[str]) -> subprocess.CompletedProcess[bytes]:
            calls.append(args[3:])
            return subprocess.CompletedProcess(args, 0, stdout=outputs.get(tuple(args[3:]), "").encode(), stderr=b"")

        return AdbClient(serial="x", runner=runner), calls

    def test_reads_focus_from_dumpsys_window(self) -> None:
        client, calls = self._client({("shell", "dumpsys", "window"): self.FOCUS})
        assert client.current_activity() == "com.miui.weather2"
        assert len(calls) == 1

    def test_falls_back_to_resumed_activity(self) -> None:
        # HyperOS: no mCurrentFocus line at all (or "=null" mid-transition).
        client, _ = self._client(
            {
                ("shell", "dumpsys", "window"): "  mCurrentFocus=null\n",
                ("shell", "dumpsys", "activity", "activities"): self.RESUMED,
            }
        )
        assert client.current_activity() == "com.miui.bugreport"

    def test_unknown_is_empty(self) -> None:
        client, _ = self._client({})
        assert client.current_activity() == ""
