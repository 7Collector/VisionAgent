from __future__ import annotations

import subprocess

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

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        shell_args = args[4:]  # strip [adb_path, "-s", serial, "shell"]
        if shell_args[:2] == ["pm", "list"]:
            out = "\n".join(f"package:{p}" for p in self.packages).encode()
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
