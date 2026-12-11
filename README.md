# VisionAgent

An autonomous UI-testing agent for native Android apps. Give it a goal in plain
words and it uses the app on a real device until it can say whether the goal
passed or failed. Or point it at an app with no goal, and it explores every
screen it can reach and reports what's wrong.

- **Goal-driven runs.** Each turn, a vision model sees a live screenshot and a
  compact description of the screen, then taps, types or scrolls. It ends with a
  pass, fail or inconclusive verdict and a step-by-step report.
- **Audits.** A crawler maps the app without a model in the loop, while a
  separate judge checks every screen for layout, contrast, animation,
  consistency, speed and crash problems. It repeats this in dark mode, large
  text, right-to-left and other conditions.
- **Web UI.** Start a run in the browser, watch the device screen live, and read
  findings as they arrive.

## How it works

```
CLI ─┐
     ├─> runner ─> agent session ─> tools ─> device driver ─> Android (adb)
Web ─┘                  │
                        └─> model: Gemini Live, Gemini or OpenAI
```

Three decisions shape the code:

1. **The model never gets a shell.** It can only call a fixed set of checked
   operations. Package names are validated against the device and an optional
   allowlist, taps are clamped to the screen, and keys come from a closed list.
   [`adb.py`](src/visionagent/drivers/android/adb.py) is the only file that
   talks to `adb`, and
   [its tests](tests/unit/test_adb.py) show what it refuses.
2. **The agent doesn't know it's on Android.** Everything above the
   `DeviceDriver` interface is platform-independent, so a new kind of device
   plugs in without touching the agent loop.
3. **Exploring and judging are separate.** Exploring has to be fast and cheap;
   judging has to be slow and careful. Splitting them lets both be good.

A small helper app on the device
([source](android/probe/src/ai/visionagent/probe/ProbeInstrumentation.java))
reads the screen far faster than the stock tool: about 0.06 s instead of 2.5 s,
measured on a tablet.

[ARCHITECTURE.md](ARCHITECTURE.md) covers the design in depth.

## Try it

You need Python 3.12+, [uv](https://github.com/astral-sh/uv), `adb`, an Android
device or emulator, and a [Gemini](https://aistudio.google.com/apikey) or
[OpenAI](https://platform.openai.com/api-keys) API key.

```bash
uv sync
cp .env.example .env        # add your API key
```

The default model is an OpenAI one. To use Gemini Live, set
`VISIONAGENT_MODEL=gemini-3.1-flash-live-preview` in `.env`.

```bash
uv run visionagent devices                                        # list devices
uv run visionagent run "sign in and check the profile" --app com.example.app
uv run visionagent audit --app com.example.app
```

Each run writes its report to `runs/`, and each audit to `audits/`.

For the web UI:

```bash
(cd web/frontend && npm install && npm run build)
uv run visionagent-web      # then open http://127.0.0.1:8000
```

## Tests

```bash
uv run pytest               # 562 tests, no device or API key needed
uv run ruff check .
```

## Built with

Python, FastAPI, the Gemini Live API, `adb`, Java (device helper), React and
TypeScript.
