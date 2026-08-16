# iOS driver (not yet implemented)

Android is implemented first; iOS plugs in here later without touching
`core/`, `llm/`, or `cli.py`. Everything in this codebase above the driver
layer depends only on the `DeviceDriver` ABC (`src/visionagent/core/device.py`)
and the `FrameSource` ABC (`src/visionagent/core/frames.py`) -- neither
mentions Android or adb.

## What to build

A `drivers/ios/driver.py` with:

```python
class IosDriver(DeviceDriver):
    platform = "ios"
```

implementing every abstract method on `DeviceDriver`:

| Method | Android does this via | iOS equivalent |
|---|---|---|
| `info()` | `adb shell wm size` | WebDriverAgent `/status` or `idb describe` |
| `ui_tree()` | `uiautomator dump` + `hierarchy.py` parser | WDA `/source` (XCUITest accessibility tree) -- needs an equivalent compaction step |
| `screenshot()` | `adb exec-out screencap` | WDA `/screenshot` or `idb screenshot` |
| `tap/swipe/press` | `adb shell input ...` | WDA `/wda/tap`, `/wda/dragfromtoforduration`, `/wda/pressButton` |
| `input_text()` | `adb shell input text` | WDA `/wda/keys` (requires the target element focused first) |
| `list_packages/launch_app/stop_app` | `pm list packages`, `monkey`, `am force-stop` | `idb list-apps`, `idb launch`, `idb terminate` |

A `drivers/ios/frames.py` implementing `FrameSource` the same way
`drivers/android/frames.py` wraps `AdbClient.screencap()`.

## Design constraints carried over from the Android driver

These aren't optional extras -- they're why `core/` only ever talks to the
`DeviceDriver` ABC and never to a transport client directly:

1. **No raw shell/command execution exposed to the model.** Whatever iOS
   transport is used (WDA's HTTP API, `idb`, `xcrun simctl`), wrap it the same
   way `drivers/android/adb.py` wraps `adb`: a small client class with one
   named, validated method per operation, no pass-through "run this" method.
2. **Bundle ID validation before any launch/stop/restart**, mirroring
   `AdbClient._validate_package` (syntax check, then membership in
   `list_packages()`/`allowed_packages`).
3. **Coordinate/duration clamping** against the real screen bounds, mirroring
   `AdbClient.tap`/`swipe`.
4. **`ui_tree()` must return the same `UiTree`/`UiNode` shape** (`core/models.py`)
   with stable per-turn `element_id`s, so `core/tools/interaction.py` and the
   prompt format in `core/session.py`'s `SYSTEM_INSTRUCTION` don't need to
   know which platform they're driving.

Once `IosDriver` and an iOS `FrameSource` exist, wiring them into `cli.py` is a
matter of an if/else on a `--platform` flag choosing which driver to
construct -- `AgentSession`, the tool registry, and the Live API loop are
already platform-agnostic.
