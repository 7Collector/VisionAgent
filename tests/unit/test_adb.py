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
