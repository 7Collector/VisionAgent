# Architecture

How VisionAgent is put together, and why.

## What this is

VisionAgent is an autonomous QA agent and design reviewer for native apps,
aimed at enterprise teams. It has two modes:

- **Audit** (`visionagent audit`, `src/visionagent/audit/`) -- the primary
  product direction. No goal: a fast deterministic crawler maps every screen
  and transition of an app (with screenshots, frame bursts and repro steps),
  while a judge turns that evidence into findings -- deterministic
  design-rule checks, conventions learned from the app itself, vision-model
  review of screens/animations/cross-screen consistency, plus jank, cold
  start, memory and crash/ANR signals -- across a matrix of device
  conditions (dark mode, font scale, screen size, RTL, locales, slow
  network, low memory). See "Audit pipeline" below.
- **Goal-driven run** (`visionagent run "<goal>"`) -- the original loop: each
  turn the model (default `gpt-6-luna`; Gemini/Live transports too) receives a
  screenshot plus a compacted UI hierarchy and acts through tool calls until
  it calls `finish` with a pass/fail/inconclusive verdict.

A run can be a one-off (a bare goal, no project) or scoped to a persistent
**Project** (`core/projects.py`): a long-term goal + app + standing
instructions + credentials that many runs execute against over time, each one
seeded with what previous sessions established (plan, notes, findings) so the
mission accumulates instead of each session starting from zero.

Android is implemented first (M1, "walking skeleton"). Everything above the
driver layer (`core/`, `llm/`, `cli.py`) is platform-agnostic by design so iOS
can be added later — see `src/visionagent/drivers/ios/README.md` for the
contract a new driver must satisfy.

Two decisions shape everything in this codebase: the model never gets raw shell access (see Safety model below), and the
platform seam (`DeviceDriver`) is a hard boundary, not a convenience.

## Commands

```bash
uv sync                          # install/sync dependencies
cp .env.example .env             # then set GEMINI_API_KEY

uv run visionagent devices                                     # list attached adb devices/emulators
uv run visionagent run "<goal>" [--device SERIAL] [--app PKG]  # goal-driven run
uv run visionagent audit --app PKG [--conditions default,dark_mode,font_huge,rtl] \
    [--rules rules.json] [--project ID] [--judge-model ID|''] [--max-actions N]  # autonomous audit -> audits/<id>/audit.html
android/probe/build.sh            # rebuild the on-device probe APK (needs ~/Android/Sdk; output is checked in)

uv run visionagent-web            # web UI backend, http://127.0.0.1:8000
cd web/frontend && npm run dev    # web UI frontend dev server, http://localhost:5173 (proxies /api)

uv run pytest                                    # full offline unit test suite (no device/API key needed)
uv run pytest tests/unit/test_adb.py             # one file
uv run pytest tests/unit/test_adb.py::TestCoordinateClamping::test_tap_clamps_out_of_bounds_coordinates  # one test

uv run ruff check .               # lint (backend)
uv run ruff check . --fix         # lint, autofix what's safe
cd web/frontend && npm run build  # typecheck + production build (frontend)
cd web/frontend && npm run lint   # lint (frontend, oxlint)
```

All unit tests run offline — `AdbClient` takes an injectable `runner` (no real
`adb`/subprocess calls), and `AgentSession` takes an injectable `client` (no
real Gemini calls). Both the CLI and the web UI have since been verified
end-to-end against a real device + API key.

## Architecture

Data flows in one direction through four layers; each only knows about the
layer directly below it. `cli.py` and `web/` are two peer entrypoints that
both go through `core/runner.py` to stand up a run the same way:

```
cli.py ─┐
        ├─> core/runner.py (prepare_android_run: device discovery, --app launch, AgentSession construction)
web/  ──┘        -> core/session.py   (AgentSession: the turn loop)
                       -> core/tools/registry.py + core/tools/*.py  (tool dispatch)
                       -> llm/  (live.py | client.py | gemini.py -- transport picked by model id)
                       -> core/device.py (DeviceDriver ABC) / core/frames.py (FrameSource ABC)
                            -> drivers/android/*                     (the only Android-specific code)
```

`core/projects.py`'s `Project`/`ProjectStore` sit beside this chain rather than
in it: `web/runs.py` (and, for the CLI, nothing yet) loads a `Project` and
passes it into `prepare_android_run()` → `AgentSession`, which is the only
consumer.

**`drivers/android/adb.py`** is the safety boundary and the only file that
shells out to `adb`. Every public method is one named, validated operation
(`tap`, `swipe`, `text`, `launch`, `force_stop`, ...) — there is no
pass-through "run this shell command" method anywhere on this class or on
`DeviceDriver` above it. Package names are regex-validated, checked against
`list_packages()`, and optionally checked against a configured allowlist;
coordinates are clamped to real screen bounds; keys come from the `NavKey`
enum, never a raw keycode string. `tests/unit/test_adb.py` documents exactly
what it's expected to reject (shell metacharacters, path traversal, OOB
coordinates, arbitrary keycodes). When touching this file, preserve that
property — anything reachable from a tool call must stay a closed, validated
operation set.

**`drivers/android/hierarchy.py`** parses a raw `uiautomator dump` XML string
into a compacted `UiTree` (`core/models.py`). Pure layout wrappers are
dropped; only clickable/scrollable/checkable/editable nodes or nodes carrying
text/content-desc survive, each assigned a stable-per-turn `element_id`. This
compaction is the main lever on model accuracy and token cost — the model
acts via `element_id`, resolved to the node's bounds center by the tool
handlers in `core/tools/interaction.py`, with raw x,y as a fallback for
canvas/game surfaces with no hierarchy.

**`core/tools/registry.py`** decouples tool declaration from the Gemini SDK:
`Tool.parameters` is a plain JSON-Schema dict, and `llm/gemini.py` is the
only place that converts it into `types.FunctionDeclaration`
(`parameters_json_schema=...`). A `ToolContext` (driver, current `UiTree`,
shared `findings`/`finished`/`notes`/`plan` lists) is passed into every
handler; `finish`/`report_finding`/`remember`/`update_plan`
(`core/tools/control.py`) mutate those shared lists rather than returning a
special value, since `AgentSession` needs to observe them after the turn loop
ends regardless of how it ended. `notes`/`plan` are the two tools a
long-horizon mission uses to leave state for its *next* session — see
`SessionResult.plan`/`.notes` in `core/session.py` and `RunRecord` in
`core/projects.py` for where that state goes after the run ends.

**`llm/gemini.py`** wraps `google.genai`'s async chat session
(`client.aio.chats.create`), a standard `generateContent`/streaming client,
not the Live API. `GeminiClient.run_turn()` drives one whole model
generation to completion, and a single "turn" can contain many sequential
tool calls: each `send_message_stream` round trip either comes back with no
function calls (turn done) or with one or more, which are dispatched
sequentially through the caller-supplied async `on_tool_call` callback (so
this file has no knowledge of `ToolRegistry` or `DeviceDriver`) before the
next round trip is sent with the accumulated `FunctionResponse` parts (plus a
fresh screenshot part per call). Automatic function calling is explicitly
disabled (`AutomaticFunctionCallingConfig(disable=True)`) since tool dispatch
is driven manually. There's no persistent connection to reconnect — a failed
`send_message_stream` call is simply retried in place (default 3 attempts,
raising `GeminiRequestFailed` after exhausting them), safe because the SDK
only commits a turn to its internal chat history *after* a call fully
completes, so a failed attempt never corrupts history. `send_goal()` takes an
optional `brief` (the project's mission/instructions/credentials/
prior-session recap, rendered by `core/projects.py`'s `render_brief()`) and
folds it into the same first `Content` as the goal rather than sending it as
a separate turn, so it rides along in the SDK-managed history for free.
`run_turn()` also takes an optional `drain_messages` callback (sync,
non-blocking, same contract as `EventSink`) — the web UI's message-queue hook
(see `core/session.py`/`web/runs.py`): called once per round trip, right
before the next `send_message_stream`, and anything it returns is appended as
extra text parts alongside that round's function responses, at no extra
request cost.

There are now three interchangeable LLM transports behind `AgentSession`'s
duck-typed client surface (`__aenter__`/`send_goal`/`run_turn`, all raising
`LLMRequestFailed` on unrecoverable transport failure); `core/runner.py`
picks by `config.uses_live_transport(model_id)` (ids containing "live",
"native-audio", or "streaming") → **`llm/live.py`** (`LiveClient`, Gemini
Live API over `client.aio.live.connect` — covers e.g.
`gemini-3.1-flash-live-preview` and
`gemini-robotics-er-2-streaming-preview`), other `gemini-*` →
**`llm/client.py`** (`LLMClient`, OpenAI-compatible endpoint), everything
else → OpenAI. `LiveClient` exists because its protocol differs enough to
need its own loop: `send_client_content` is only allowed once, to seed the
goal (requires `history_config.initial_history_in_client_content=True`);
post-action screenshots go as `send_realtime_input(video=...)` — never
`media=`, whose `media_chunks` wire format these models reject; queued user
notes are folded into the first function response's payload because realtime
text input counts as barge-in activity and cuts off the model mid-reply
(`realtime_input_config.activity_handling=NO_INTERRUPTION` keeps a stray
activity burst from cancelling the in-flight tool call outright). Response
modalities split by family (each rejects the other with close code 1007):
`*-live-*`/native-audio models are audio-to-audio — they reject TEXT, audio
chunks are discarded, and commentary arrives via `output_audio_transcription`
— while e.g. the robotics streaming model rejects AUDIO and wants plain TEXT.
Sessions are stateful websockets: sliding-window context compression lifts
the ~10min default session cap for long missions, and `session_resumption`
handles are tracked so a dropped socket resumes from checkpoint instead of
aborting (bounded by `max_reconnects`). Tests fake the session boundary the
same way as the other transports — see `tests/unit/test_live_client.py`.

**`core/session.py`**'s `AgentSession` is where the loop guards live:
`max_turns` (default 120, counted in tool calls, not model turns, since one
turn can contain many), a wall-clock `turn_timeout_s` (default 1800s) via
`asyncio.wait_for`, and no-progress detection (`_track_progress`) that
hashes the post-action `UiTree` plus the exact tool name+args — repeating the
identical action with an unchanged hierarchy warns the model after 3 repeats
and force-aborts the run after 6. Both defaults went up (from 40/600) once
sessions started being expected to make real progress on a mission in one
sitting rather than finish a short goal. `AgentSession.__init__` accepts an
optional pre-built `client` specifically so tests can inject a fake
`GeminiClient`-shaped object and exercise the whole loop (`_on_tool_call`,
guards, outcome determination) without a real network call — see
`tests/unit/test_session.py`'s `ScriptedClient` for the pattern. It also
accepts an optional `project: Project | None`; when set, `run()` sends
`render_brief(project)` alongside the goal, and `_redact()` strips any
argument value that exactly matches one of the project's credential values
out of every `TraceEntry` before it's appended — the model still receives the
real value from Gemini, but it never reaches `run.json` or `report.html`.
It also accepts an optional `message_queue: asyncio.Queue[str] | None` (web
UI only, `None` for the CLI): when set, `_drain_messages()` is passed to
`client.run_turn()` as its `drain_messages` hook, so a message queued via
`POST /api/runs/{run_id}/messages` (see `web/runs.py`) gets folded into the
next tool-response round trip without costing a turn or a tool-call-budget
slot.

**`reporting/`** — `trace.py` writes `runs/<run_id>/run.json` (the
machine-readable source of truth: every `TraceEntry` plus a relative path to
its frame JPEG) and the frame files themselves; `html.py` reads that same
`run.json` back and inlines every frame as a base64 data URI so
`report.html` is a single file, shareable with no dependency on the
`frames/` directory next to it.

**`core/runner.py`** is the shared setup path for both entrypoints:
`prepare_android_run()` does device discovery, the optional `--app`
pre-launch, and `AgentSession` construction, returning a `PreparedRun`
(session + driver + serial). `cli.py` and `web/runs.py` both call it instead
of duplicating that sequence — if you add a step here (e.g. a new pre-run
check), both entrypoints get it for free.

**`core/projects.py`** is the only persistence besides `reporting/trace.py`'s
`runs/`: one JSON file per `Project` under `settings.projects_dir` (default
`projects/`, gitignored — it can hold plaintext credentials). `ProjectStore`
is plain CRUD plus `append_run_record()`, which caps `Project.memory` to the
last 10 `RunRecord`s so `render_brief()`'s output stays bounded no matter how
long a mission runs. `web/runs.py`'s `RunManager` is the only place that
calls `append_run_record` — it does so after `TraceWriter.write()`, from
`SessionResult.plan`/`.notes`/`.findings`/`.outcome`, so a project's memory
only grows once a session has actually finished and been persisted.

**`core/events.py`** defines `RunEvent`/`RunEventType`, the observability
seam `AgentSession` emits through. `AgentSession.__init__` takes an optional
`on_event: EventSink` (a sync, non-blocking callback) — `None` everywhere in
the CLI path, so it's zero-cost there. Events fire at run start, each
tool-call start/finish (finish carries the result + a base64 frame, same
technique `reporting/html.py` uses for its own images), each `report_finding`
call, each `update_plan` call (`PLAN_UPDATED`, carrying the full current
plan — the frontend's `PlanPanel` just reads the latest one), and run end.
`llm/gemini.py`'s `run_turn()` separately takes an `on_text_chunk` callback
fired per streamed text delta, so live commentary doesn't wait for a whole
turn to accumulate.

**`web/`** is the FastAPI+WebSocket product surface (`visionagent-web`
entrypoint). `runs.py`'s `RunManager` allows exactly one active run at a time
(409 if you try to start a second) and only tracks that run in memory — once
it finishes, `TraceWriter`/`render_html` write it to disk exactly like the
CLI does, and it's read back from there (`list_run_summaries`), not kept in a
parallel in-memory history. `events.py`'s `RunEventBus` fans one run's
`RunEvent`s out to every connected WS client via per-subscriber queues (a
slow client can't block others or the run itself). `video.py`'s
`ScreencapPoller` is a *separate* producer from `AgentSession`'s own
post-action screenshots — it polls `adb screencap` on a timer (~8-10fps,
only while ≥1 client is watching) for the continuous device mirror; see the
README's "Video pipeline" section for why this isn't true scrcpy streaming.
`app.py` also exposes full CRUD over `core/projects.py`'s `ProjectStore`
(`/api/projects`) and `GET /api/packages?serial=` (backed by `AdbClient.
list_packages()`) for the frontend's app picker; `POST /api/runs` accepts an
optional `project_id`, in which case `RunManager.start()` loads the `Project`
and defaults the run's goal to `project.long_term_goal` if none is given.

**Audits in the web UI**: `web/audits.py`'s `AuditManager` is the web
counterpart of `cli audit` (same prepare -> start_probe -> run_audit ->
stop_probe sequence, as a background task); one audit at a time, progress
fanned out over a `RunEventBus` (`/api/audits/{id}/events`, MODEL_TEXT per
progress line, RUN_FINISHED with status). Finished audits are read back from
`audits_dir` (`list_audit_summaries`/`read_audit`), and evidence files are
served by the `/audits` static mount (proxied by Vite like `/runs`). Runs
and audits veto each other per device: `RunManager.is_device_busy` /
`AuditManager(is_device_busy=...)` are wired together in `app.py`.
`PATCH /api/projects/{id}` accepts `design_rules`/`avoid_labels`.

`web/frontend/` is a standalone Vite+React+TS project (`npm install`/`npm run
dev`/`npm run build` inside it) — the Vite dev server proxies `/api` to the
FastAPI backend (`vite.config.ts`); `npm run build`'s output is served
directly by `visionagent-web` in production (no separate frontend process;
`app.py` adds a 404→`index.html` fallback so client-side routes survive a
hard refresh). It's a `react-router-dom` app: `/` is a marketing landing
page, `/app` is the audits home (`AuditsHome`), `/app/audits/:id` is an
audit (`AuditView`: live progress + device mirror while running, then a
findings browser with evidence/filmstrips/repro steps, screens, performance
and rules tabs), `/app/projects` is the projects list, `/app/projects/:id`
is a project with Audits / Design rules (`DesignRulesEditor`) / Goal
workflows / Settings tabs, and `/app/runs/:id` is the
live run view (`LiveScreen` + `Timeline`, both event-stream-driven via
`useRunEvents`, plus `PlanPanel` reading the latest `plan_updated` event).
Styling follows the Linear design tokens in `index.css` (`--canvas`,
`--surface-1..4`, `--accent` as the sole chromatic color) rather than a
component library — there isn't one in `package.json` by design.

## Audit pipeline

`src/visionagent/audit/` is platform-agnostic (only `core.device.DeviceDriver`
+ `core.diagnostics.DeviceDiagnostics`, never `drivers/*`). Module map is in
`audit/__init__.py`; the data contract is `audit/models.py` (`audit.json` is
a dump of `AuditReport`). The design splits *exploring* from *judging*
because they pull opposite ways -- navigation must be fast and cheap,
judgement slow and thorough:

- **Explorer** (`explorer.py`) is a deterministic depth-first crawler -- no
  model call in the common path. Screens are de-duplicated by
  `appmap.screen_fingerprint()` (layout signature + toolbar/selected-tab
  text, so "same template, different data" collapses); frontier elements are
  tracked by `appmap.element_key()` across visits. It relaunches + replays
  `AppMapBuilder.path_to()` when BACK gets stuck. `navigator.py`'s
  `LLMNavigator` is consulted only for forms (sign-in) or when stuck.
  Two avoid lists in `AuditConfig`: `avoid_labels` (nobody taps -- log
  out/delete/pay...) and `crawl_avoid_labels` (crawler skips, navigator may
  tap while completing a form -- "Send OTP", "Submit").
- **Settling** (`transition.py`) polls screenshots, not `uiautomator dump`
  (the old ~6s/action cost), ignoring the status-bar strip, and keeps the
  frames as the transition's burst for animation review. One hierarchy dump
  per action, after settling. If the driver implements
  `DeviceDriver.capture_settled()` (the Android probe does), the whole loop
  runs on the device instead -- "stable" is then `stable_ms`, not a frame count.
- **On-device probe** (`android/probe/` → bundled
  `drivers/android/assets/visionagent-probe.apk`; host side
  `drivers/android/probe.py`): an instrumentation APK holding one long-lived
  `UiAutomation`, serving `ping`/`hierarchy`/`screenshot`/`settle` over a
  token-protected abstract socket (`visionagent_probe_<random suffix>`, new
  per start, so nothing can squat it) reached through `adb forward`. Measured on
  a real tablet: hierarchy ~2.5s → ~0.06s, screenshot ~0.85s+ (PNG) → ~0.11s
  (JPEG), settle bursts at ~13fps. `cli audit` starts it (`--no-probe` to
  skip) and stops it in `finally`. While it runs it owns the device's single
  UiAutomation connection, so `uiautomator dump` can't run alongside it --
  `AndroidDriver` therefore *stops* the probe on any probe error, restarts it
  at most twice per driver, then falls back for good; `start_probe()`
  force-stops leftovers first and rejects a probe whose `ping` version !=
  `PROBE_VERSION_CODE`. Its command
  set is closed and read-only (no shell, no input, no files); keep it that
  way. Bump `versionCode` in the manifest, `VERSION` in the Java **and**
  `PROBE_VERSION_CODE` together when
  changing it, so existing installs get replaced. Xiaomi/HyperOS needs
  Developer options → "Install via USB" for the install.
- **Judge** (`judge.py`) consumes the explorer's callbacks as asyncio tasks
  (bounded by a semaphore) so judging never blocks exploring. Deterministic
  checks live in `checks.py` (`BUILTIN_RULES` = `BASE-*`; team rules are
  `DesignRule`s on `Project.design_rules` or `--rules`, same id overrides);
  `learn.py` infers conventions (LRN-*) from DEFAULT-condition screens and
  flags outliers; model review/animation/consistency go through
  `llm/vision.py`'s one-shot `VisionModel.generate_json()` (not the
  tool-calling transports). Every finding cites a rule id, an annotated
  screenshot (`annotate.py`), and repro steps. **All bboxes are in UI-tree
  coordinates**; images are resampled into tree space for checks and boxes
  scaled back for drawing -- don't mix image-pixel and tree coordinates.
- **Orchestrator** (`orchestrator.py`'s `run_audit`) runs the condition
  matrix: `apply_condition` -> cold start -> explore -> `restore_conditions`
  in `finally` (always, even on Ctrl-C, which still writes a partial
  report). `redact_report` scrubs credential values from the whole report
  before it's written.
- **Device side**: `AndroidDriver` implements `DeviceDiagnostics`; every
  condition maps to fixed values in internal tables keyed by
  `DeviceCondition` -- callers can't pass raw settings. `drain_crashes` never
  clears log buffers (first call only records a baseline).
- `reporting/audit_report.py` writes `audit.json` + a self-contained
  `audit.html`. CLI exit code 1 = a CRITICAL finding (CI gate), 2 = setup error.
- `tests/unit/test_audit_e2e.py` wires the real explorer/judge/checks/report
  together against a fake app + scripted vision model; the per-module tests
  fake their neighbours.

## Conventions specific to this repo

- **No raw shell/process execution reachable from a tool call, ever.** This is
  the property the whole safety story rests on. If you add a new Android
  capability, add a named method to `AdbClient` with the same validate-first
  pattern, not a generic escape hatch.
- **Tests fake the transport boundary, not the logic above it.** `AdbClient`
  tests inject a `Runner` (`Callable[[list[str]], CompletedProcess]`);
  `AgentSession` tests inject a fake `GeminiClient`; `RunManager` tests
  inject a fake `prepare_android_run` that builds a real `AgentSession` around
  a fake driver/client. Prefer this over mocking internal methods when adding
  tests. `tests/unit/test_web_runs.py`'s `GatedClient` is the pattern for
  testing anything background-task-shaped: it lets `on_tool_call` run (so the
  session's outcome is decided) but blocks `run_turn` from *returning* until
  the test calls `release()`, so "a run is active" is a deterministic state to
  assert on rather than a race against a real background task.
- **`DeviceDriver`/`FrameSource` are the only platform-specific surface.**
  Anything added to `core/`, `core/tools/`, `llm/`, or `cli.py` must not
  import from `drivers/android/*` directly, or the iOS driver won't be a
  drop-in later.
- **A project's credential values reach the model, never disk.** They're
  rendered into the goal brief (`render_brief()`) so the model can act on
  them, but `AgentSession._redact()` strips exact matches out of every
  `TraceEntry` before it's persisted. If you add another place tool args get
  written out (a new report format, a log line, ...), redact there too —
  don't assume `run.json`/`report.html` are the only leak paths.
