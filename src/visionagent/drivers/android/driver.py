from __future__ import annotations

from visionagent.core.device import DeviceDriver
from visionagent.core.models import ActionResult, DeviceInfo, NavKey, ScrollDirection, UiTree
from visionagent.drivers.android.adb import AdbClient, AdbError
from visionagent.drivers.android.hierarchy import parse_hierarchy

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


class AndroidDriver(DeviceDriver):
    platform = "android"

    def __init__(self, adb: AdbClient) -> None:
        self._adb = adb
        self._screen_size: tuple[int, int] | None = None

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

    def ui_tree(self) -> UiTree:
        return parse_hierarchy(self._adb.dump_hierarchy())

    def screenshot(self) -> bytes:
        return self._adb.screencap()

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
