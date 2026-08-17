from __future__ import annotations

import asyncio
import subprocess
import time
from dataclasses import dataclass

from visionagent.config import Settings
from visionagent.core.events import EventSink
from visionagent.core.projects import Project, Workflow
from visionagent.core.session import AgentSession
from visionagent.drivers.android.adb import AdbClient, AdbError
from visionagent.drivers.android.driver import AndroidDriver
from visionagent.drivers.android.frames import AdbScreencapSource

# Shared by cli.py and web/runs.py so both entrypoints stand up a run the same
# way instead of two device-setup paths that can drift.


class DeviceDiscoveryError(RuntimeError):
    pass


class MissingApiKeyError(RuntimeError):
    pass


class AppLaunchError(RuntimeError):
    pass


def list_device_serials(adb_path: str) -> list[str]:
    result = subprocess.run([adb_path, "devices"], capture_output=True, text=True, timeout=10, check=False)
    return [
        line.split("\t")[0]
        for line in result.stdout.splitlines()[1:]
        if line.strip() and "\tdevice" in line
    ]


def discover_device(adb_path: str, requested_serial: str | None) -> str:
    if requested_serial:
        return requested_serial
    serials = list_device_serials(adb_path)
    if not serials:
        raise DeviceDiscoveryError("No devices/emulators attached. Connect one or start an emulator.")
    if len(serials) > 1:
        raise DeviceDiscoveryError(
            f"Multiple devices attached ({', '.join(serials)}); specify which one to use."
        )
    return serials[0]


@dataclass
class PreparedRun:
    session: AgentSession
    driver: AndroidDriver
    serial: str


def prepare_android_run(
    settings: Settings,
    api_key: str,
    device: str | None,
    app_package: str | None,
    max_turns: int | None,
    on_event: EventSink | None = None,
    project: Project | None = None,
    workflow: Workflow | None = None,
    message_queue: asyncio.Queue[str] | None = None,
) -> PreparedRun:
    if not api_key:
        raise MissingApiKeyError("GEMINI_API_KEY is not set (see .env.example).")

    serial = discover_device(settings.adb_path, device or (project.device_serial if project else None))

    # A project's app_package is a default, not an override -- an explicit
    # --app/app param always wins.
    app_package = app_package or (project.app_package if project else None)

    allowed = settings.allowed_packages_list
    if app_package and allowed and app_package not in allowed:
        allowed = [*allowed, app_package]

    adb = AdbClient(
        serial=serial,
        adb_path=settings.adb_path,
        allowed_packages=allowed or None,
        timeout_s=settings.action_timeout_s,
    )
    driver = AndroidDriver(adb)
    frame_source = AdbScreencapSource(adb)

    if app_package:
        try:
            launch_result = driver.launch_app(app_package)
        except AdbError as e:
            raise AppLaunchError(f"Failed to launch {app_package}: {e}") from e
        if not launch_result.ok:
            raise AppLaunchError(f"Failed to launch {app_package}: {launch_result.message}")
        time.sleep(1.5)  # let the app settle before the first observation

    effective_max_turns = max_turns or (project.max_turns if project else None) or settings.max_turns

    session = AgentSession(
        driver=driver,
        frame_source=frame_source,
        api_key=api_key,
        model=settings.model,
        max_turns=effective_max_turns,
        turn_timeout_s=settings.turn_timeout_s,
        settle_poll_interval_s=settings.settle_poll_interval_s,
        settle_max_wait_s=settings.settle_max_wait_s,
        on_event=on_event,
        project=project,
        workflow=workflow,
        message_queue=message_queue,
    )

    return PreparedRun(session=session, driver=driver, serial=serial)
