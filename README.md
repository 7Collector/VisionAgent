# VisionAgent

An autonomous UI-testing agent for native apps. It drives a real device
through a live vision model (Gemini Live API): each turn the model sees a
screenshot plus a compacted UI hierarchy, and acts through tool calls (tap,
type, scroll, launch/stop an app, ...) until it reports a pass/fail/inconclusive
verdict for a free-form natural-language goal.

Android is implemented first. The device layer is behind an interface
(`DeviceDriver`) so iOS can be added later without touching the agent loop --
see `src/visionagent/drivers/ios/README.md`.

## Requirements

- Python >= 3.12, [uv](https://github.com/astral-sh/uv)
- `adb` on PATH, with exactly one device/emulator attached (or pass `--device`)
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)

## Setup

```bash
uv sync
cp .env.example .env   # then fill in GEMINI_API_KEY
```

## Usage

```bash
uv run visionagent devices                                    # list attached adb devices
uv run visionagent run "sign in and check the profile screen" --app com.example.app
```

`--device` picks a specific adb serial if more than one is attached.
`--app` launches that package before testing begins (the model can also
`launch_app`/`stop_app`/`restart_app` itself mid-run).

Every run writes `runs/<run_id>/run.json` (the machine-readable trace: every
tool call, result, and UI-hierarchy digest) and `runs/<run_id>/report.html` (a
self-contained screenshot timeline for human review).

## Web UI

A live control surface: start a run from the browser, watch the device
screen mirror continuously, and watch tool calls/model commentary/findings
stream in as they happen.

```bash
uv run visionagent-web        # backend on http://127.0.0.1:8000

cd web/frontend
npm install                   # first time only
npm run dev                   # frontend dev server on http://localhost:5173, proxies /api to :8000
```

Open `http://localhost:5173`. Pick a device, enter a goal (and optionally an
app package), and start the run. The device mirror polls `adb screencap` at
~8-10fps (not true scrcpy streaming -- see "Video pipeline" below); the
timeline streams live via a per-run WebSocket. Finished runs land in the
sidebar with a link to the same `report.html` the CLI produces.

For a one-process production-style deploy: `cd web/frontend && npm run build`,
then `uv run visionagent-web` serves the built assets directly (no separate
dev server/proxy needed).

**Video pipeline:** true scrcpy→browser streaming needs `sudo modprobe
v4l2loopback` plus an ffmpeg transcode process per run. The web UI instead
polls `adb screencap` on a timer (`web/video.py`) -- no extra system
dependencies, and plenty smooth for watching UI (not fast-motion)
interactions live.

## Safety model

The model never gets shell access. `drivers/android/adb.py` is the only place
that shells out to `adb`, and it exposes a fixed set of named, validated
operations only -- package names are regex- and allowlist-checked, coordinates
are clamped to the real screen bounds, and navigation keys come from a closed
enum. See that file's tests (`tests/unit/test_adb.py`) for the exact injection
cases it's expected to reject.

Set `VISIONAGENT_ALLOWED_PACKAGES` (comma-separated) to restrict which
packages the agent may launch/stop/restart; `--app` is added to that list
automatically for the run.

## Development

```bash
uv run pytest              # offline unit tests -- no device or API key needed
uv run ruff check .
```

See `ARCHITECTURE.md` for architecture notes.
