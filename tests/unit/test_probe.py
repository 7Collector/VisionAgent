from __future__ import annotations

import json
import socket
import struct
import subprocess
import threading
from collections.abc import Callable
from typing import Any

import pytest

from visionagent.audit.transition import capture_transition
from visionagent.core.device import SettledCapture
from visionagent.core.models import ActionResult, UiTree
from visionagent.drivers.android.adb import AdbClient, AdbError
from visionagent.drivers.android.driver import AndroidDriver
from visionagent.drivers.android.probe import (
    PROBE_APK,
    PROBE_COMPONENT,
    PROBE_PACKAGE,
    PROBE_VERSION_CODE,
    ProbeClient,
    ProbeError,
)

# The probe's transport boundary is the socket: these tests run the real
# ProbeClient wire code against a Python stand-in for the on-device probe
# over a socketpair, and the real AdbClient against a scripted Runner.

TOKEN = "ab" * 16
XML = (
    "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">"
    '<node index="0" text="Go" resource-id="" class="android.widget.Button" package="com.example.app" '
    'content-desc="" checkable="false" checked="false" clickable="true" enabled="true" focusable="true" '
    'focused="false" scrollable="false" long-clickable="false" password="false" selected="false" '
    'bounds="[0,0][100,50]" /></hierarchy>'
)


class FakeProbe:
    """Speaks the probe protocol on one end of a socketpair, in a thread.
    `handlers` maps cmd -> (header, blobs); `lens` is filled in."""

    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.requests: list[dict[str, Any]] = []
        self.handlers: dict[str, Callable[[dict[str, Any]], tuple[dict[str, Any], list[bytes]]]] = {
            "ping": lambda r: ({"version": PROBE_VERSION_CODE}, []),
            "hierarchy": lambda r: ({}, [XML.encode()]),
            "screenshot": lambda r: ({"width": 100, "height": 200}, [b"JPEG-full"]),
            "settle": lambda r: (
                {
                    "settle_ms": 180,
                    "timed_out": False,
                    "frame_times": [0, 90, 480],
                    "frames": 3,
                    "captured": 14,
                    "width": 100,
                    "height": 200,
                    "hierarchy": True,
                },
                [b"f0", b"f1", b"f2", b"JPEG-final", XML.encode()],
            ),
            "quit": lambda r: ({"bye": True}, []),
        }
        self.connections = 0

    def connect(self) -> socket.socket:
        host, dev = socket.socketpair()
        self.connections += 1
        threading.Thread(target=self._serve, args=(dev,), daemon=True).start()
        return host

    def _serve(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as reader:
            for line in reader:
                req = json.loads(line)
                self.requests.append(req)
                if req.get("token") != self.token:
                    self._send(conn, {"error": "unauthorized"}, [])
                    return
                handler = self.handlers.get(req["cmd"])
                if handler is None:
                    self._send(conn, {"error": "unknown command"}, [])
                    continue
                header, blobs = handler(req)
                self._send(conn, {**header, "lens": [len(b) for b in blobs]}, blobs)
                if req["cmd"] == "quit":
                    return

    @staticmethod
    def _send(conn: socket.socket, header: dict[str, Any], blobs: list[bytes]) -> None:
        raw = json.dumps(header).encode()
        conn.sendall(struct.pack(">I", len(raw)) + raw + b"".join(blobs))


# -- ProbeClient -----------------------------------------------------------------


class TestProbeClient:
    def test_commands_round_trip(self) -> None:
        probe = FakeProbe()
        client = ProbeClient(probe.connect, TOKEN)
        assert client.ping() == PROBE_VERSION_CODE
        assert client.hierarchy() == XML
        shot = client.screenshot(quality=80)
        assert (shot.image, shot.width, shot.height) == (b"JPEG-full", 100, 200)
        settled = client.settle(max_ms=4000, stable_ms=300, threshold=0.004, max_frames=12)
        assert settled.frames == [b"f0", b"f1", b"f2"]
        assert settled.settled_image == b"JPEG-final"
        assert settled.frame_times_ms == [0, 90, 480]
        assert (settled.settle_ms, settled.timed_out, settled.captured) == (180, False, 14)
        assert settled.hierarchy_xml == XML
        assert probe.connections == 1  # one persistent connection
        assert all(r["token"] == TOKEN for r in probe.requests)
        assert probe.requests[3]["max_frames"] == 12

    def test_error_response_raises_and_reconnects(self) -> None:
        probe = FakeProbe()
        probe.handlers["hierarchy"] = lambda r: ({"error": "hierarchy failed: no root"}, [])
        client = ProbeClient(probe.connect, TOKEN)
        with pytest.raises(ProbeError, match="no root"):
            client.hierarchy()
        assert client.ping() == PROBE_VERSION_CODE
        assert probe.connections == 2

    def test_wrong_token_is_rejected(self) -> None:
        client = ProbeClient(FakeProbe().connect, "cd" * 16)
        with pytest.raises(ProbeError, match="unauthorized"):
            client.ping()

    def test_connection_closed_mid_response(self) -> None:
        def connect() -> socket.socket:
            host, dev = socket.socketpair()

            def half_reply() -> None:
                dev.recv(4096)
                dev.sendall(struct.pack(">I", 100) + b"{")
                dev.close()

            threading.Thread(target=half_reply, daemon=True).start()
            return host

        with pytest.raises(ProbeError, match="closed"):
            ProbeClient(connect, TOKEN).ping()

    def test_connect_failure_is_a_probe_error(self) -> None:
        def connect() -> socket.socket:
            raise ConnectionRefusedError("nope")

        with pytest.raises(ProbeError, match="connect failed"):
            ProbeClient(connect, TOKEN).ping()

    def test_blob_count_mismatch_on_settle(self) -> None:
        probe = FakeProbe()
        probe.handlers["settle"] = lambda r: (
            {"settle_ms": 0, "timed_out": False, "frame_times": [0], "frames": 1, "hierarchy": True},
            [b"f0"],  # missing final frame + hierarchy
        )
        with pytest.raises(ProbeError, match="expected 3 blobs"):
            ProbeClient(probe.connect, TOKEN).settle(max_ms=100, stable_ms=0, threshold=0.0, max_frames=1)


# -- AdbClient probe methods -------------------------------------------------------


class ScriptedRunner:
    def __init__(self, outputs: dict[tuple[str, ...], str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.outputs = outputs or {}
        self.failing: set[tuple[str, ...]] = set()

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        argv = tuple(args[3:])
        self.calls.append(list(argv))
        if any(argv[: len(p)] == p for p in self.failing):
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"boom")
        key = _FORWARD_ARGV if argv[:2] == _FORWARD_ARGV[:2] else argv  # socket suffix is random per run
        return subprocess.CompletedProcess(args, 0, stdout=self.outputs.get(key, "").encode(), stderr=b"")


class FakeProcess:
    def __init__(self) -> None:
        self.terminated = False

    def poll(self) -> int | None:
        return 0 if self.terminated else None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


_VERSION_ARGV = ("shell", "pm", "list", "packages", "--show-versioncode", PROBE_PACKAGE)
_FORWARD_ARGV = ("forward", "tcp:0", "localabstract:visionagent_probe_<suffix>")
SUFFIX = "cd" * 8


class TestAdbProbeMethods:
    def test_version_code(self) -> None:
        runner = ScriptedRunner({_VERSION_ARGV: f"package:{PROBE_PACKAGE} versionCode:3\n"})
        assert AdbClient("x", runner=runner).probe_version_code() == 3

    def test_version_code_ignores_prefix_matches(self) -> None:
        runner = ScriptedRunner({_VERSION_ARGV: f"package:{PROBE_PACKAGE}.evil versionCode:1\n"})
        assert AdbClient("x", runner=runner).probe_version_code() is None

    def test_install_uses_only_the_bundled_apk(self) -> None:
        runner = ScriptedRunner({("install", "-r", "-t", str(PROBE_APK)): "Performing Streamed Install\nSuccess\n"})
        AdbClient("x", runner=runner).install_probe()
        assert runner.calls == [["install", "-r", "-t", str(PROBE_APK)]]

    def test_install_failure_text_raises(self) -> None:
        runner = ScriptedRunner({("install", "-r", "-t", str(PROBE_APK)): "Failure [INSTALL_FAILED_USER_RESTRICTED]"})
        with pytest.raises(AdbError, match="USER_RESTRICTED"):
            AdbClient("x", runner=runner).install_probe()

    def test_start_probe_argv(self) -> None:
        spawned: list[list[str]] = []
        adb = AdbClient("serial1", runner=ScriptedRunner(), spawner=lambda a: spawned.append(a) or FakeProcess())  # type: ignore[func-returns-value]
        adb.start_probe(TOKEN, SUFFIX)
        assert spawned == [
            [
                "adb", "-s", "serial1", "shell", "am", "instrument", "-w",
                "-e", "token", TOKEN, "-e", "socket", SUFFIX, PROBE_COMPONENT,
            ]
        ]

    @pytest.mark.parametrize(
        "token", ["short", "AB" * 16, TOKEN + "\n", TOKEN + "; reboot", "ab" * 16 + " x", "g" * 32, "ab" * 33]
    )
    def test_start_probe_rejects_bad_tokens(self, token: str) -> None:
        spawned: list[list[str]] = []
        adb = AdbClient("x", runner=ScriptedRunner(), spawner=lambda a: spawned.append(a) or FakeProcess())  # type: ignore[func-returns-value]
        with pytest.raises(AdbError):
            adb.start_probe(token, SUFFIX)
        assert spawned == []

    @pytest.mark.parametrize("suffix", ["", "cd" * 4, "CD" * 8, SUFFIX + ";id", SUFFIX + " x", "cd" * 33])
    def test_rejects_bad_socket_suffixes(self, suffix: str) -> None:
        spawned: list[list[str]] = []
        runner = ScriptedRunner()
        adb = AdbClient("x", runner=runner, spawner=lambda a: spawned.append(a) or FakeProcess())  # type: ignore[func-returns-value]
        with pytest.raises(AdbError):
            adb.start_probe(TOKEN, suffix)
        with pytest.raises(AdbError):
            adb.forward_probe(suffix)
        assert spawned == [] and runner.calls == []

    def test_forward_parses_port(self) -> None:
        runner = ScriptedRunner({_FORWARD_ARGV: "38411\n"})
        assert AdbClient("x", runner=runner).forward_probe(SUFFIX) == 38411
        assert runner.calls == [["forward", "tcp:0", f"localabstract:visionagent_probe_{SUFFIX}"]]

    @pytest.mark.parametrize("port", [0, 70000, "1234", -1])
    def test_remove_forward_validates_port(self, port: Any) -> None:
        runner = ScriptedRunner()
        with pytest.raises(AdbError):
            AdbClient("x", runner=runner).remove_forward(port)
        assert runner.calls == []


# -- AndroidDriver with the probe ---------------------------------------------------


class TokenLearningProbe(FakeProbe):
    """Accepts the first token each connection sends (the driver generates a
    random one per probe start, so a restarted probe means a new token)."""

    def __init__(self) -> None:
        super().__init__(token="")
        self.learned: str | None = None

    def _serve(self, conn: socket.socket) -> None:
        with conn, conn.makefile("rb") as reader:
            first = True
            for line in reader:
                req = json.loads(line)
                self.requests.append(req)
                if first:
                    self.learned, first = req["token"], False
                if req["token"] != self.learned:
                    self._send(conn, {"error": "unauthorized"}, [])
                    return
                handler = self.handlers.get(req["cmd"])
                assert handler is not None
                header, blobs = handler(req)
                self._send(conn, {**header, "lens": [len(b) for b in blobs]}, blobs)
                if req["cmd"] == "quit":
                    return


def make_probe_driver(
    probe: FakeProbe, *, installed: int | None = PROBE_VERSION_CODE
) -> tuple[AndroidDriver, ScriptedRunner, list[FakeProcess]]:
    outputs = {
        _FORWARD_ARGV: "38411\n",
        ("install", "-r", "-t", str(PROBE_APK)): "Success\n",
        ("exec-out", "screencap", "-p"): "PNG-fallback",
        ("shell", "wm", "size"): "Physical size: 100x200\n",
    }
    if installed is not None:
        outputs[_VERSION_ARGV] = f"package:{PROBE_PACKAGE} versionCode:{installed}\n"
    runner = ScriptedRunner(outputs)
    processes: list[FakeProcess] = []

    def spawner(args: list[str]) -> FakeProcess:
        processes.append(FakeProcess())
        return processes[-1]

    adb = AdbClient("x", runner=runner, spawner=spawner)  # type: ignore[arg-type]
    driver = AndroidDriver(adb, probe_connect=lambda port: probe.connect)
    return driver, runner, processes


_DUMP = (
    "exec-out",
    "sh",
    "-c",
    (
        "rm -f /sdcard/visionagent_dump.xml; uiautomator dump /sdcard/visionagent_dump.xml 2>&1; "
        "cat /sdcard/visionagent_dump.xml 2>&1"
    ),
)
_FORCE_STOP_PROBE = ["shell", "am", "force-stop", PROBE_PACKAGE]


class TestDriverProbe:
    def test_start_routes_tree_and_screenshot_through_probe(self) -> None:
        probe = TokenLearningProbe()
        driver, runner, processes = make_probe_driver(probe)
        assert driver.start_probe(sleep=lambda s: None)
        assert driver.probe_active
        assert [n.text for n in driver.ui_tree().nodes] == ["Go"]
        assert driver.screenshot() == b"JPEG-full"
        assert list(_DUMP) not in runner.calls
        assert ["exec-out", "screencap", "-p"] not in runner.calls
        # A leftover probe is force-stopped before starting; no install when current.
        assert runner.calls[0] == _FORCE_STOP_PROBE
        assert ["install", "-r", "-t", str(PROBE_APK)] not in runner.calls
        assert len(probe.learned or "") == 32

        driver.stop_probe()
        assert not driver.probe_active
        assert processes[0].terminated
        assert ["forward", "--remove", "tcp:38411"] in runner.calls
        assert runner.calls[-1] == _FORCE_STOP_PROBE
        assert probe.requests[-1]["cmd"] == "quit"

    def test_installs_when_missing_or_outdated(self) -> None:
        for installed in (None, PROBE_VERSION_CODE - 1):
            driver, runner, _ = make_probe_driver(TokenLearningProbe(), installed=installed)
            assert driver.start_probe(sleep=lambda s: None)
            assert ["install", "-r", "-t", str(PROBE_APK)] in runner.calls
            driver.stop_probe()

    def test_install_failure_falls_back(self) -> None:
        driver, runner, processes = make_probe_driver(TokenLearningProbe(), installed=None)
        runner.outputs[("install", "-r", "-t", str(PROBE_APK))] = "Failure [INSTALL_FAILED_USER_RESTRICTED]"
        assert not driver.start_probe(sleep=lambda s: None)
        assert not driver.probe_active
        assert processes == []
        assert driver.screenshot() == b"PNG-fallback"

    def test_unreachable_probe_times_out_and_cleans_up(self) -> None:
        driver, runner, processes = make_probe_driver(TokenLearningProbe())

        def refuse() -> socket.socket:
            raise ConnectionRefusedError

        driver._probe_connect = lambda port: refuse  # type: ignore[assignment,return-value]
        processes_seen = processes
        assert not driver.start_probe(timeout_s=0.0, sleep=lambda s: None)
        assert processes_seen[0].terminated
        assert ["forward", "--remove", "tcp:38411"] in runner.calls

    def test_version_mismatch_falls_back(self) -> None:
        probe = TokenLearningProbe()
        probe.handlers["ping"] = lambda r: ({"version": PROBE_VERSION_CODE - 1}, [])
        driver, _, processes = make_probe_driver(probe)
        assert not driver.start_probe(sleep=lambda s: None)
        assert processes[0].terminated

    def test_probe_restarts_after_a_transient_failure(self) -> None:
        probe = TokenLearningProbe()
        driver, runner, processes = make_probe_driver(probe)
        assert driver.start_probe(sleep=lambda s: None)
        failures = iter([True])
        ok = probe.handlers["screenshot"]
        probe.handlers["screenshot"] = lambda r: ({"error": "boom"}, []) if next(failures, False) else ok(r)
        assert driver.screenshot() == b"JPEG-full"
        assert driver.probe_active and len(processes) == 2
        assert ["exec-out", "screencap", "-p"] not in runner.calls

    def test_probe_failure_mid_run_stops_it_and_falls_back(self) -> None:
        probe = TokenLearningProbe()
        driver, runner, processes = make_probe_driver(probe)
        assert driver.start_probe(sleep=lambda s: None)
        probe.handlers["screenshot"] = lambda r: ({"error": "screenshot failed"}, [])
        assert driver.screenshot() == b"PNG-fallback"
        assert not driver.probe_active
        assert len(processes) == 3  # original + the bounded restarts, then give up
        # Stopped before the fallback, so uiautomator could get UiAutomation.
        stop_idx = max(i for i, c in enumerate(runner.calls) if c == _FORCE_STOP_PROBE)
        assert runner.calls.index(["exec-out", "screencap", "-p"]) > stop_idx

    def test_unparseable_probe_hierarchy_falls_back_to_uiautomator(self) -> None:
        probe = TokenLearningProbe()
        probe.handlers["hierarchy"] = lambda r: ({}, [b"<not xml"])
        driver, runner, _ = make_probe_driver(probe)
        runner.outputs[_DUMP] = XML
        assert driver.start_probe(sleep=lambda s: None)
        assert [n.text for n in driver.ui_tree().nodes] == ["Go"]
        assert list(_DUMP) in runner.calls
        assert not driver.probe_active

    def test_capture_settled(self) -> None:
        driver, _, _ = make_probe_driver(TokenLearningProbe())
        assert driver.capture_settled(max_wait_s=4, stable_ms=300, diff_threshold=0.004, max_frames=12) is None
        assert driver.start_probe(sleep=lambda s: None)
        cap = driver.capture_settled(max_wait_s=4, stable_ms=300, diff_threshold=0.004, max_frames=12)
        assert cap is not None
        assert cap.frames == [b"f0", b"f1", b"f2"]
        assert cap.settled_image == b"JPEG-final"
        assert [n.text for n in cap.tree.nodes] == ["Go"]
        assert cap.captured == 14
        driver.stop_probe()

    def test_stop_without_start_is_safe(self) -> None:
        driver, runner, _ = make_probe_driver(TokenLearningProbe())
        driver.stop_probe()
        assert runner.calls == [_FORCE_STOP_PROBE]


# -- capture_transition fast path ---------------------------------------------------


class FastDriver:
    """Only what capture_transition touches."""

    def __init__(self, settled: SettledCapture | None) -> None:
        self.settled = settled
        self.screenshots = 0
        self.settle_args: dict[str, Any] = {}

    def capture_settled(self, **kwargs: Any) -> SettledCapture | None:
        self.settle_args = kwargs
        return self.settled

    def screenshot(self) -> bytes:
        self.screenshots += 1
        return b"same"

    def ui_tree(self) -> UiTree:
        return UiTree(nodes=[])


class TestTransitionFastPath:
    def test_uses_device_settle_when_available(self) -> None:
        settled = SettledCapture(
            frames=[b"a", b"b"],
            frame_times_ms=[0, 400],
            settled_image=b"final",
            settle_ms=120,
            timed_out=False,
            tree=UiTree(nodes=[]),
            captured=9,
        )
        driver = FastDriver(settled)
        cap = capture_transition(driver, lambda: ActionResult(ok=True), stable_ms=250, max_frames=5)  # type: ignore[arg-type]
        assert driver.screenshots == 0
        assert (cap.frames, cap.settled_image, cap.settle_ms, cap.captured) == ([b"a", b"b"], b"final", 120, 9)
        assert driver.settle_args == {"max_wait_s": 4.0, "stable_ms": 250, "diff_threshold": 0.004, "max_frames": 5}

    def test_falls_back_to_polling(self) -> None:
        driver = FastDriver(None)
        cap = capture_transition(driver, lambda: ActionResult(ok=True), sleep=lambda s: None)  # type: ignore[arg-type]
        assert driver.screenshots == 3  # first frame + 2 stable
        assert cap.captured == 3

    def test_failed_action_skips_device_settle(self) -> None:
        driver = FastDriver(None)
        capture_transition(driver, lambda: ActionResult(ok=False, message="x"))  # type: ignore[arg-type]
        assert driver.settle_args == {}


def test_non_object_header_is_a_probe_error() -> None:
    host, dev = socket.socketpair()
    raw = b"[1, 2]"

    def serve() -> None:
        with dev:
            dev.recv(4096)
            dev.sendall(struct.pack(">I", len(raw)) + raw)

    threading.Thread(target=serve, daemon=True).start()
    with pytest.raises(ProbeError, match="not an object"):
        ProbeClient(lambda: host, TOKEN).ping()
