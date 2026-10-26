from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from visionagent.audit.appmap import AppMapBuilder, screen_fingerprint
from visionagent.audit.evidence import EvidenceStore
from visionagent.audit.explorer import Explorer, matches_avoid, redact
from visionagent.audit.models import ActionKind, AuditConfig
from visionagent.audit.navigator import NavAction
from visionagent.core.device import DeviceDriver
from visionagent.core.diagnostics import (
    CrashEvent,
    CrashKind,
    DeviceCondition,
    DeviceDiagnostics,
    FrameStats,
    MemorySample,
)
from visionagent.core.models import (
    ActionResult,
    DeviceInfo,
    NavKey,
    Rect,
    ScrollDirection,
    UiNode,
    UiTree,
)

PKG = "com.example.app"
BROWSER = "com.android.chrome"
LAUNCHER = "com.android.launcher"
W, H = 1080, 2400
EMAIL = "qa@example.com"
PASSWORD = "hunter2-secret"

PAGE_1 = ["Algebra", "Biology", "Chemistry"]
PAGE_2 = ["Drama", "Economics", "French"]


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class TreeBuilder:
    def __init__(self) -> None:
        self.nodes: list[UiNode] = []
        self.actions: dict[int, str] = {}

    def add(
        self,
        cls: str,
        bounds: tuple[int, int, int, int],
        *,
        text: str = "",
        rid: str = "",
        role: str = "view",
        parent: int | None = None,
        action: str | None = None,
        **flags: object,
    ) -> int:
        eid = len(self.nodes) + 1
        depth = 0
        if parent is not None:
            depth = next(n.depth for n in self.nodes if n.element_id == parent) + 1
        self.nodes.append(
            UiNode(
                element_id=eid,
                class_name=cls,
                text=text,
                resource_id=f"{PKG}:id/{rid}" if rid else "",
                bounds=Rect(left=bounds[0], top=bounds[1], right=bounds[2], bottom=bounds[3]),
                role=role,
                parent_id=parent,
                depth=depth,
                clickable=action is not None,
                **flags,  # type: ignore[arg-type]
            )
        )
        if action is not None:
            self.actions[eid] = action
        return eid

    def toolbar(self, title: str) -> None:
        bar = self.add("android.widget.Toolbar", (0, 100, W, 260), rid="toolbar", role="toolbar")
        self.add("android.widget.TextView", (40, 140, 700, 220), text=title, role="text", parent=bar)

    def button(self, label: str, y: int, action: str, rid: str = "") -> int:
        return self.add(
            "android.widget.Button", (100, y, 980, y + 140), text=label, role="button", rid=rid, action=action
        )

    def tree(self) -> UiTree:
        return UiTree(nodes=self.nodes)


@dataclass
class FakeApp:
    """A small app as a state machine. Screens are (name, arg) tuples on a
    back stack; render() builds the UiTree plus an element_id -> action map."""

    detail_back_stuck: bool = False
    stack: list[tuple[str, str]] = field(default_factory=lambda: [("home", "")])
    current: str = PKG
    logged_in: bool = False
    dark: bool = False
    list_page: int = 0
    login_error: bool = False
    fields: dict[str, str] = field(default_factory=dict)
    focused: str = ""
    crashed_pending: list[CrashEvent] = field(default_factory=list)
    anim_remaining: int = 0
    shots: int = 0
    taps: list[str] = field(default_factory=list)
    forbidden_taps: list[str] = field(default_factory=list)
    launches: int = 0
    stops: int = 0
    typed: list[str] = field(default_factory=list)

    def render(self) -> tuple[UiTree, dict[int, str]]:
        b = TreeBuilder()
        if self.current != PKG:
            b.add("android.widget.TextView", (0, 300, W, 400), text=f"{self.current} content", role="text")
            return b.tree(), b.actions
        name, arg = self.stack[-1]
        if name == "home":
            b.toolbar("Home")
            b.button("Assignments", 400, "push:assignments")
            b.button("Settings", 600, "push:settings")
            b.button("Help center", 800, "external")
            b.button("Profile", 1000, "profile")
        elif name == "assignments":
            b.toolbar("Assignments")
            lst = b.add(
                "androidx.recyclerview.widget.RecyclerView", (0, 300, W, H), rid="list", role="list",
                scrollable=True,
            )
            items = PAGE_1 if self.list_page == 0 else PAGE_2
            for i, subject in enumerate(items):
                top = 320 + i * 300
                row = b.add(
                    "android.widget.LinearLayout", (0, top, W, top + 280), rid="row", role="button",
                    parent=lst, action=f"push:detail:{subject}",
                )
                b.add("android.widget.TextView", (40, top + 20, 900, top + 120), text=subject,
                      rid="title", role="text", parent=row)
                b.add("android.widget.TextView", (40, top + 140, 900, top + 240),
                      text=f"Due in {i + 2} days", rid="due", role="text", parent=row)
        elif name == "detail":
            b.toolbar("Assignment")
            b.add("android.widget.TextView", (40, 400, 1000, 500), text=arg, rid="subject", role="text")
            b.add("android.widget.TextView", (40, 520, 1000, 600), text=f"Notes about {arg}",
                  rid="notes", role="text")
        elif name == "settings":
            b.toolbar("Settings")
            b.add("android.widget.Switch", (100, 400, 980, 540), text="Dark theme", role="switch",
                  action="toggle_dark", checkable=True, checked=self.dark)
            b.button("Crash me", 600, "crash")
            b.button("Sign out", 800, "signout", rid="btn_sign_out")
            b.button("About", 1000, "push:about")
        elif name == "about":
            b.toolbar("About")
            b.add("android.widget.TextView", (40, 400, 1000, 500), text="Version 1.2.3", role="text")
        elif name == "login":
            b.toolbar("Sign in")
            b.add("android.widget.EditText", (100, 400, 980, 540), text=self.fields.get("email", "Email"),
                  rid="email", role="text-field", editable=True, action="focus:email")
            b.add("android.widget.EditText", (100, 600, 980, 740),
                  text="•" * len(self.fields["password"]) if "password" in self.fields else "Password",
                  rid="password", role="text-field", editable=True, action="focus:password")
            b.button("Log in", 800, "login")
            if self.login_error:
                b.add("android.widget.TextView", (100, 960, 980, 1040), text="Invalid credentials",
                      role="text")
        elif name == "account":
            b.toolbar("Account")
            b.add("android.widget.TextView", (40, 400, 1000, 500), text=f"Signed in as {EMAIL}", role="text")
        return b.tree(), b.actions

    def push(self, name: str, arg: str = "") -> None:
        self.stack.append((name, arg))
        if name == "assignments":
            self.list_page = 0
        self.anim_remaining = 2

    def tap(self, x: int, y: int) -> None:
        tree, actions = self.render()
        hits = [
            n for n in tree.nodes
            if n.element_id in actions
            and n.bounds.left <= x <= n.bounds.right and n.bounds.top <= y <= n.bounds.bottom
        ]
        if not hits:
            return
        node = hits[-1]
        action = actions[node.element_id]
        self.taps.append(action)
        if action == "signout":
            self.forbidden_taps.append(action)
            return
        if action.startswith("push:"):
            _, name, *rest = action.split(":")
            self.push(name, rest[0] if rest else "")
        elif action == "external":
            self.current = BROWSER
            self.anim_remaining = 2
        elif action == "profile":
            self.push("account" if self.logged_in else "login")
        elif action == "toggle_dark":
            self.dark = not self.dark
        elif action == "crash":
            self.current = LAUNCHER
            self.crashed_pending.append(
                CrashEvent(kind=CrashKind.CRASH, package=PKG, timestamp=1.0,
                           headline="java.lang.IllegalStateException: boom")
            )
        elif action.startswith("focus:"):
            self.focused = action.split(":", 1)[1]
        elif action == "login":
            if self.fields.get("email") == EMAIL and self.fields.get("password") == PASSWORD:
                self.logged_in = True
                self.stack[-1] = ("account", "")
                self.anim_remaining = 2
            else:
                self.login_error = True

    def back(self) -> None:
        if self.current == BROWSER:
            self.current = PKG
            return
        if self.current != PKG:
            return
        if self.stack[-1][0] == "detail" and self.detail_back_stuck:
            return
        if len(self.stack) == 1:
            self.current = LAUNCHER
            return
        self.stack.pop()
        self.anim_remaining = 2

    def screen_key(self) -> str:
        if self.current != PKG:
            return self.current
        name, arg = self.stack[-1]
        return f"{name}:{arg}:{self.list_page}:{self.dark}:{self.login_error}:{len(self.fields)}"

    def screenshot(self) -> bytes:
        self.shots += 1
        digest = hashlib.sha1(self.screen_key().encode()).digest()
        img = Image.new("RGB", (108, 240), (digest[0], digest[1], digest[2]))
        draw = ImageDraw.Draw(img)
        draw.rectangle((10, 40, 98, 40 + digest[3] % 150), fill=(digest[4], digest[5], digest[6]))
        # Status-bar "clock": changes every frame, must be ignored by settling.
        draw.rectangle((0, 0, 107, 7), fill=(self.shots * 37 % 256, 0, 0))
        if self.anim_remaining > 0:
            draw.rectangle((0, 100, 108, 200), fill=(255, 255, 255) if self.anim_remaining % 2 else (0, 0, 0))
            self.anim_remaining -= 1
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


class FakeAppDriver(DeviceDriver):
    platform = "fake"

    def __init__(self, app: FakeApp, clock: FakeClock) -> None:
        self.app = app
        self.clock = clock

    def info(self) -> DeviceInfo:
        return DeviceInfo(serial="fake", platform="fake", screen_width=W, screen_height=H)

    def ui_tree(self) -> UiTree:
        return self.app.render()[0]

    def screenshot(self) -> bytes:
        self.clock.t += 0.05
        return self.app.screenshot()

    def tap(self, x: int, y: int) -> ActionResult:
        self.app.tap(x, y)
        return ActionResult(ok=True)

    def input_text(self, text: str) -> ActionResult:
        if self.app.focused:
            self.app.fields[self.app.focused] = text
            self.app.typed.append(text)
        return ActionResult(ok=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> ActionResult:
        return ActionResult(ok=True)

    def scroll(self, direction: ScrollDirection, x: int, y: int) -> ActionResult:
        if self.app.current == PKG and self.app.stack[-1][0] == "assignments" and direction == ScrollDirection.DOWN:
            self.app.list_page = 1
        return ActionResult(ok=True)

    def press(self, key: NavKey) -> ActionResult:
        if key == NavKey.BACK:
            self.app.back()
        return ActionResult(ok=True)

    def list_packages(self) -> list[str]:
        return [PKG]

    def launch_app(self, package: str) -> ActionResult:
        self.app.launches += 1
        if self.app.current != PKG or not self.app.stack:
            self.app.stack = [("home", "")]
            self.app.login_error = False
            self.app.fields = {}
        self.app.current = PKG
        return ActionResult(ok=True)

    def stop_app(self, package: str) -> ActionResult:
        self.app.stops += 1
        self.app.current = LAUNCHER
        return ActionResult(ok=True)

    def current_app(self) -> str:
        return self.app.current


class FakeDiagnostics(DeviceDiagnostics):
    def __init__(self, app: FakeApp) -> None:
        self.app = app
        self.pressure_calls = 0
        self.memory_calls = 0

    def density_dpi(self) -> int:
        return 420

    def cold_start_ms(self, package: str) -> int | None:
        return None

    def reset_frame_stats(self, package: str) -> None:
        raise NotImplementedError

    def frame_stats(self, package: str) -> FrameStats:
        return FrameStats(total_frames=30, janky_frames=2)

    def memory_sample(self, package: str) -> MemorySample | None:
        self.memory_calls += 1
        return MemorySample(timestamp=float(self.memory_calls), total_pss_kb=50_000 + self.memory_calls)

    def drain_crashes(self, package: str) -> list[CrashEvent]:
        out, self.app.crashed_pending = self.app.crashed_pending, []
        return out

    def apply_condition(self, condition: DeviceCondition, package: str) -> None:
        return None

    def restore_conditions(self, package: str) -> None:
        return None

    def memory_pressure(self, package: str) -> None:
        self.pressure_calls += 1


class FakeNavigator:
    """Fills the sign-in form: input email, input password, tap Log in."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.seen_credentials: dict[str, str] = {}

    async def plan(self, *, screenshot, tree, situation, credentials, instructions):
        self.calls.append(situation)
        self.seen_credentials = dict(credentials)
        by_rid = {n.resource_id.rsplit("/", 1)[-1]: n for n in tree.nodes if n.resource_id}
        if "email" not in by_rid:
            return []
        login = next(n for n in tree.nodes if n.text == "Log in")
        return [
            NavAction(kind="input", element_id=by_rid["email"].element_id, text=credentials["EMAIL"]),
            NavAction(kind="input", element_id=by_rid["password"].element_id, text=credentials["PASSWORD"]),
            NavAction(kind="tap", element_id=login.element_id),
        ]


@dataclass
class Harness:
    app: FakeApp
    driver: FakeAppDriver
    diag: FakeDiagnostics
    builder: AppMapBuilder
    explorer: Explorer
    evidence_dir: Path
    new_screens: list[str] = field(default_factory=list)
    transitions: list[tuple[int, int]] = field(default_factory=list)
    crashes: list[tuple[CrashEvent, str | None]] = field(default_factory=list)

    def screen_by_title(self, title: str) -> str:
        return next(s.id for s in self.builder.map.screens if s.title == title)

    def screen_named(self, title: str):
        return next(s for s in self.builder.map.screens if s.title == title)


def make_harness(
    tmp_path: Path,
    *,
    app: FakeApp | None = None,
    navigator: object | None = None,
    condition: DeviceCondition = DeviceCondition.DEFAULT,
    **config_kw: object,
) -> Harness:
    app = app or FakeApp()
    clock = FakeClock()
    driver = FakeAppDriver(app, clock)
    diag = FakeDiagnostics(app)
    builder = AppMapBuilder(PKG)
    config = AuditConfig(package=PKG, **config_kw)  # type: ignore[arg-type]
    h = Harness(app=app, driver=driver, diag=diag, builder=builder, explorer=None,  # type: ignore[arg-type]
                evidence_dir=tmp_path)
    h.explorer = Explorer(
        driver=driver,
        diagnostics=diag,
        config=config,
        condition=condition,
        app_map=builder,
        evidence=EvidenceStore(tmp_path),
        navigator=navigator,  # type: ignore[arg-type]
        credentials={"EMAIL": EMAIL, "PASSWORD": PASSWORD},
        on_screen=lambda s, tree, img: h.new_screens.append(s.id),
        on_transition=lambda t, frames: h.transitions.append((t.index, len(frames))),
        on_crash=lambda ev, sid: h.crashes.append((ev, sid)),
        clock=clock,
        sleep=clock.sleep,
    )
    return h


async def test_crawl_discovers_every_screen_once_and_respects_avoid_labels(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    result = await h.explorer.run()

    assert result.status == "completed", result.reason
    titles = sorted(s.title for s in h.builder.map.screens)
    # Without a navigator the login form is never filled, so no Account screen;
    # tapping "Log in" on the empty form shows an inline error, which is a
    # distinct (reviewable) state of the sign-in screen.
    assert titles == ["About", "Assignment", "Assignments", "Home", "Settings", "Sign in", "Sign in"]
    assert len({s.fingerprint for s in h.builder.map.screens}) == len(h.builder.map.screens)
    assert sorted(h.new_screens) == sorted(result.screens) == sorted(s.id for s in h.builder.map.screens)
    assert h.app.forbidden_taps == []
    assert "signout" not in h.app.taps
    # Same-template detail screens (different data) collapsed into one, and
    # after two rows led to the same template the rest of the list was skipped.
    detail_taps = [t for t in h.app.taps if t.startswith("push:detail:")]
    assert detail_taps == ["push:detail:Algebra", "push:detail:Biology"]
    assert h.screen_named("Assignment").visits >= 2


async def test_external_link_and_crash_are_handled(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    await h.explorer.run()

    external = [t for t in h.builder.map.transitions if t.to_screen == "external"]
    assert len(external) == 1
    assert external[0].action.element is not None and external[0].action.element.label == "Help center"
    assert len(h.crashes) == 1
    event, screen_id = h.crashes[0]
    assert event.headline.startswith("java.lang.IllegalStateException")
    assert screen_id == h.screen_by_title("Settings")
    # The app was relaunched after the crash and exploration carried on (About is
    # only reachable after Crash me in Settings' top-to-bottom order).
    assert "push:about" in h.app.taps


async def test_transitions_bursts_and_paths(tmp_path: Path) -> None:
    h = make_harness(tmp_path, allow_state_changes=True)
    await h.explorer.run()
    m = h.builder.map

    assert [i for i, _ in h.transitions] == [t.index for t in m.transitions] == list(range(len(m.transitions)))
    for t in m.transitions:
        assert t.frames, t
        assert len(t.frames) == len(t.frame_times_ms)
        for rel in t.frames:
            assert (h.evidence_dir / rel).is_file()
        assert t.frame_stats is not None and t.frame_stats.total_frames == 30
    for s in m.screens:
        assert (h.evidence_dir / s.screenshot).is_file()

    # Navigation transitions captured the animation frames before settling.
    nav = next(t for t in m.transitions if t.action.element and t.action.element.label == "Assignments")
    assert len(nav.frames) >= 4
    assert nav.settle_ms > 0

    detail = h.screen_by_title("Assignment")
    assert h.builder.repro_steps(detail) == [
        f"Launch {PKG}",
        'Tap "Assignments" (button)',
        'Tap "Algebra" (button)',
    ]
    assert h.builder.path_to(m.root_screen) == []
    assert m.root_screen == h.screen_by_title("Home")
    # Toggling the switch changed content but not the screen: a self-transition.
    toggle = [t for t in m.transitions if t.action.element and t.action.element.label == "Dark theme"]
    assert len(toggle) == 1 and toggle[0].from_screen == toggle[0].to_screen


async def test_switches_are_left_alone_by_default(tmp_path: Path) -> None:
    h = make_harness(tmp_path)
    await h.explorer.run()
    assert "toggle_dark" not in h.app.taps
    assert not h.app.dark
    assert not any(t.action.element and t.action.element.label == "Dark theme" for t in h.builder.map.transitions)
    # Everything else is still reached.
    assert {"Home", "Settings", "About"} <= {s.title for s in h.builder.map.screens}


async def test_replay_after_relaunch_when_back_is_stuck(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=FakeApp(detail_back_stuck=True))
    result = await h.explorer.run()

    assert result.status == "completed", result.reason
    titles = sorted(s.title for s in h.builder.map.screens)
    assert titles == ["About", "Assignment", "Assignments", "Home", "Settings", "Sign in", "Sign in"]
    # BACK from the detail screen did nothing, so the explorer relaunched and
    # replayed Home -> Assignments to tap the second row.
    assert h.app.stops >= 1
    assert h.app.taps.count("push:assignments") >= 2
    assert [t for t in h.app.taps if t.startswith("push:detail:")] == [
        "push:detail:Algebra",
        "push:detail:Biology",
    ]
    assert h.app.forbidden_taps == []


async def test_navigator_fills_login_and_credentials_are_redacted(tmp_path: Path) -> None:
    nav = FakeNavigator()
    h = make_harness(tmp_path, navigator=nav)
    result = await h.explorer.run()

    assert result.status == "completed", result.reason
    assert any(c.startswith("This screen has input fields") for c in nav.calls)
    assert nav.seen_credentials == {"EMAIL": EMAIL, "PASSWORD": PASSWORD}
    assert h.app.typed[:2] == [EMAIL, PASSWORD]  # the device got the real values
    assert h.app.logged_in
    assert "Account" in {s.title for s in h.builder.map.screens}

    inputs = [t for t in h.builder.map.transitions if t.action.kind == ActionKind.INPUT]
    assert len(inputs) == 2
    assert all(t.action.text == "***" for t in inputs)
    dumped = h.builder.map.model_dump_json()
    assert PASSWORD not in dumped and EMAIL not in json.dumps([t.action.model_dump() for t in inputs])

    login = h.screen_by_title("Sign in")
    account = h.screen_by_title("Account")
    assert any(
        t.from_screen == login and t.to_screen == account and t.action.element
        and t.action.element.label == "Log in"
        for t in h.builder.map.transitions
    )
    # Once signed in, Profile leads straight to Account -- the shortest path wins.
    assert h.builder.repro_steps(account) == [f"Launch {PKG}", 'Tap "Profile" (button)']
    assert h.builder.repro_steps(login, extra=inputs[0].action) == [
        f"Launch {PKG}",
        'Tap "Profile" (button)',
        'Type into "Email"',
    ]


async def test_action_budget(tmp_path: Path) -> None:
    h = make_harness(tmp_path, max_actions=3)
    result = await h.explorer.run()
    assert result.status == "budget"
    assert result.actions == 3
    assert "max_actions" in result.reason


async def test_screen_budget(tmp_path: Path) -> None:
    h = make_harness(tmp_path, max_screens=2)
    result = await h.explorer.run()
    assert result.status == "budget"
    assert len(result.screens) == 2


async def test_duration_budget(tmp_path: Path) -> None:
    h = make_harness(tmp_path, max_duration_s=2)
    result = await h.explorer.run()
    assert result.status == "budget"
    assert "max_duration_s" in result.reason
    assert result.duration_s < 4


async def test_memory_samples_and_low_memory_pressure(tmp_path: Path) -> None:
    h = make_harness(tmp_path, condition=DeviceCondition.LOW_MEMORY, max_actions=20)
    result = await h.explorer.run()
    assert h.diag.pressure_calls >= 1
    # start + every 15 actions + end
    assert len(result.memory) >= 3
    assert all(s.condition == DeviceCondition.LOW_MEMORY for s in h.builder.map.screens)


async def test_repeated_failures_abort_without_raising(tmp_path: Path) -> None:
    h = make_harness(tmp_path)

    calls = {"n": 0}
    original = h.driver.screenshot

    def flaky() -> bytes:
        calls["n"] += 1
        if calls["n"] > 4:
            raise RuntimeError("device went away")
        return original()

    h.driver.screenshot = flaky  # type: ignore[method-assign]
    result = await h.explorer.run()
    assert result.status == "aborted"
    assert "device went away" in result.reason


async def test_navigator_exception_does_not_escape(tmp_path: Path) -> None:
    class Broken:
        async def plan(self, **kwargs: object) -> list[NavAction]:
            raise RuntimeError("model down")

    h = make_harness(tmp_path, navigator=Broken())
    result = await h.explorer.run()
    assert result.status == "completed"


def test_avoid_matching_is_word_start_and_checks_resource_ids() -> None:
    avoid = AuditConfig(package=PKG).avoid_labels
    assert matches_avoid(["Sign out"], avoid)
    assert matches_avoid(["", "btnLogout"], avoid)
    assert matches_avoid(["btn_sign_out"], avoid)
    assert matches_avoid(["Pay now"], avoid)
    assert not matches_avoid(["Display settings"], avoid)
    assert not matches_avoid(["Assignments", "Help center"], avoid)


def test_redact_replaces_every_credential_value() -> None:
    assert redact(f"{EMAIL} / {PASSWORD}", {"E": EMAIL, "P": PASSWORD, "X": ""}) == "*** / ***"


def test_fake_detail_screens_share_a_fingerprint() -> None:
    a = FakeApp(stack=[("home", ""), ("detail", "Algebra")])
    b = FakeApp(stack=[("home", ""), ("detail", "Biology")])
    assert screen_fingerprint(a.render()[0], W, H) == screen_fingerprint(b.render()[0], W, H)


@pytest.mark.parametrize("page", [0, 1])
def test_fake_list_pages_share_a_fingerprint(page: int) -> None:
    base = FakeApp(stack=[("assignments", "")])
    other = FakeApp(stack=[("assignments", "")], list_page=page)
    assert screen_fingerprint(base.render()[0], W, H) == screen_fingerprint(other.render()[0], W, H)
