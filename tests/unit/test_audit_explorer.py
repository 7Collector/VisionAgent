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
FOREIGN = "com.miui.bugreport"
W, H = 1080, 2400
EMAIL = "qa@example.com"
PASSWORD = "hunter2-secret"

PAGE_1 = ["Algebra", "Biology", "Chemistry"]
PAGE_2 = ["Drama", "Economics", "French"]
PAGE_3 = ["Geography", "History"]
# Marker on a page: instead of a subject row, a distinct "Archived" button
# (its own template) that leads to a new screen -- only reachable by scrolling.
ARCHIVED = "<archived>"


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
    pages: list[list[str]] = field(default_factory=lambda: [PAGE_1, PAGE_2])
    # The whole app sits behind a sign-in screen until logged in.
    gated: bool = False
    # Relaunching keeps the session (like most apps); False = signed out on launch.
    session_persists: bool = True
    oldies_back_stuck: bool = False
    end_toast: bool = False  # "No more items" after scrolling past the end
    foreign_taps: list[str] = field(default_factory=list)  # taps that landed on another app's screen
    with_feedback: bool = False  # Home has "Feedback", which opens another package's activity

    def render(self) -> tuple[UiTree, dict[int, str]]:
        b = TreeBuilder()
        if self.current != PKG:
            b.add("android.widget.TextView", (0, 300, W, 400), text=f"{self.current} content", role="text")
            # Something tappable, so a crawler that wrongly acts here is caught.
            b.button("Withdraw", 600, "foreign:withdraw")
            b.button("Every time", 800, "foreign:every-time")
            return b.tree(), b.actions
        name, arg = self.stack[-1]
        if name == "home":
            b.toolbar("Home")
            b.button("Assignments", 400, "push:assignments")
            b.button("Settings", 600, "push:settings")
            b.button("Help center", 800, "external")
            if self.with_feedback:
                b.button("Feedback", 1200, "foreign")
            b.button("Profile", 1000, "profile")
        elif name == "assignments":
            b.toolbar("Assignments")
            lst = b.add(
                "androidx.recyclerview.widget.RecyclerView", (0, 300, W, H), rid="list", role="list",
                scrollable=True,
            )
            items = self.pages[self.list_page]
            for i, subject in enumerate(items):
                top = 320 + i * 300
                if subject == ARCHIVED:
                    b.add("android.widget.Button", (100, top + 40, 980, top + 200), text="Archived",
                          rid="archive_btn", role="button", parent=lst, action="push:archive")
                    continue
                row = b.add(
                    "android.widget.LinearLayout", (0, top, W, top + 280), rid="row", role="button",
                    parent=lst, action=f"push:detail:{subject}",
                )
                b.add("android.widget.TextView", (40, top + 20, 900, top + 120), text=subject,
                      rid="title", role="text", parent=row)
                b.add("android.widget.TextView", (40, top + 140, 900, top + 240),
                      text=f"Due in {i + 2} days", rid="due", role="text", parent=row)
            if self.end_toast:
                b.add("android.widget.TextView", (200, 2250, 880, 2330), text="No more items", role="text")
        elif name == "archive":
            b.toolbar("Archive")
            b.button("Old items", 400, "push:oldies")
            b.button("Trash bin", 600, "push:trash")
        elif name == "oldies":
            b.toolbar("Old items")
            b.add("android.widget.TextView", (40, 400, 1000, 500), text="Nothing here", role="text")
        elif name == "trash":
            b.toolbar("Trash")
            b.add("android.widget.TextView", (40, 400, 1000, 500), text="Trash is empty", role="text")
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
            b.add("android.widget.ImageButton", (0, 120, 100, 240), role="image-button", action="back_btn",
                  content_desc="Navigate up")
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
            b.button("Sign out", 600, "signout", rid="btn_sign_out")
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
        if self.current != PKG:
            self.foreign_taps.append(action)
            return
        self.taps.append(action)
        self.end_toast = False
        if action == "signout":
            self.forbidden_taps.append(action)
            return
        if action.startswith("push:"):
            _, name, *rest = action.split(":")
            self.push(name, rest[0] if rest else "")
        elif action == "external":
            self.current = BROWSER
            self.anim_remaining = 2
        elif action == "foreign":
            # Like Weather -> com.miui.bugreport: another package's activity
            # on top; BACK returns to the app.
            self.current = FOREIGN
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
        elif action == "back_btn":
            self.back()
        elif action.startswith("focus:"):
            self.focused = action.split(":", 1)[1]
        elif action == "login":
            if self.fields.get("email") == EMAIL and self.fields.get("password") == PASSWORD:
                self.logged_in = True
                self.stack[-1] = ("home", "") if self.gated else ("account", "")
                self.fields = {}
                self.focused = ""
                self.anim_remaining = 2
            else:
                self.login_error = True

    def back(self) -> None:
        if self.current in (BROWSER, FOREIGN):
            self.current = PKG
            return
        if self.current != PKG:
            return
        if self.stack[-1][0] == "detail" and self.detail_back_stuck:
            return
        if self.stack[-1][0] == "oldies" and self.oldies_back_stuck:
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
        return f"{name}:{arg}:{self.list_page}:{self.dark}:{self.login_error}:{len(self.fields)}:{self.end_toast}"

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
        self.scrolls: list[ScrollDirection] = []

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
        # Like the real driver, `direction` is the finger's: UP swipes up and
        # reveals what's further down the list.
        self.scrolls.append(direction)
        self.app.end_toast = False
        if self.app.current == PKG and self.app.stack[-1][0] == "assignments":
            last = len(self.app.pages) - 1
            if direction == ScrollDirection.UP:
                self.app.end_toast = self.app.list_page == last
                self.app.list_page = min(self.app.list_page + 1, last)
            elif direction == ScrollDirection.DOWN:
                self.app.list_page = max(self.app.list_page - 1, 0)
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
            if not self.app.session_persists:
                self.app.logged_in = False
            gate = self.app.gated and not self.app.logged_in
            self.app.stack = [("login", "")] if gate else [("home", "")]
            self.app.login_error = False
            self.app.fields = {}
            self.app.end_toast = False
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
    credentials: dict[str, str] | None = None,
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
        credentials={"EMAIL": EMAIL, "PASSWORD": PASSWORD} if credentials is None else credentials,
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
    assert any(c.startswith("This is a sign-in screen") for c in nav.calls)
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


# -- scrolling ---------------------------------------------------------------------


def _scroll_app(**kw: object) -> FakeApp:
    return FakeApp(pages=[PAGE_1, PAGE_2, [*PAGE_3, ARCHIVED]], **kw)  # type: ignore[arg-type]


async def test_scrolling_reveals_offscreen_candidates_without_new_screens(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=_scroll_app())
    result = await h.explorer.run()
    assert result.status == "completed", result.reason

    titles = [s.title for s in h.builder.map.screens]
    # "Archived" is only on the third page of the list: scrolling found it.
    assert "Archive" in titles and "push:archive" in h.app.taps
    # Scrolling the list never created a second "Assignments" screen.
    assert titles.count("Assignments") == 1
    assignments = h.screen_named("Assignments")
    scrolls = [t for t in h.builder.map.transitions if t.action.kind == ActionKind.SCROLL]
    assert scrolls and all(t.from_screen == t.to_screen == assignments.id for t in scrolls)
    assert {t.action.direction for t in scrolls} <= {"down", "up"}
    # The driver got finger-direction gestures: UP reveals what's below.
    assert h.driver.scrolls[0] == ScrollDirection.UP
    # End of the list detected: Assignments scrolled at most a page past the
    # end (the toast-only "scroll" that didn't move the list).
    assert assignments.scroll_end_reached
    assert assignments.scrolls == 2
    # One scroll transition per screen+direction is kept as evidence; it moved
    # the list, so it's a real animation.
    assert not any(t.no_visible_change for t in h.builder.map.transitions)
    # Scrolling to the end also showed the same row template (Drama...), which
    # the group skip still applies to.
    assert [t for t in h.app.taps if t.startswith("push:detail:")] == ["push:detail:Algebra", "push:detail:Biology"]


async def test_scroll_at_end_of_list_is_flagged_no_visible_change(tmp_path: Path) -> None:
    # A one-page list: the first scroll can't move it, only a toast outside
    # the list appears. The transition is recorded but flagged so the judge
    # doesn't review an overscroll as an animation.
    h = make_harness(tmp_path, app=FakeApp(pages=[PAGE_1]))
    await h.explorer.run()
    assignments = h.screen_named("Assignments")
    scrolls = [t for t in h.builder.map.transitions if t.action.kind == ActionKind.SCROLL]
    assert len(scrolls) == 1 and scrolls[0].no_visible_change
    assert scrolls[0].from_screen == scrolls[0].to_screen == assignments.id
    assert assignments.scroll_end_reached and assignments.scrolls == 0
    # Only one scroll was spent finding that out.
    assert h.driver.scrolls == [ScrollDirection.UP]


async def test_scroll_repro_steps_and_replay_after_relaunch(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=_scroll_app(oldies_back_stuck=True))
    result = await h.explorer.run()
    assert result.status == "completed", result.reason

    archive = h.screen_by_title("Archive")
    assert h.builder.repro_steps(archive) == [
        f"Launch {PKG}",
        'Tap "Assignments" (button)',
        'Scroll down until "Archived" is visible',
        'Tap "Archived" (button)',
    ]
    # BACK was stuck on "Old items": the explorer relaunched, replayed
    # Home -> Assignments -> (scroll to find "Archived") -> Archive, and went
    # on to the second Archive button.
    assert h.app.stops >= 1
    assert h.app.taps.count("push:archive") >= 2
    assert {"Old items", "Trash"} <= {s.title for s in h.builder.map.screens}


async def test_max_scrolls_zero_disables_exploratory_scrolling(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=_scroll_app(), max_scrolls_per_screen=0)
    result = await h.explorer.run()
    assert result.status == "completed", result.reason
    assert "Archive" not in {s.title for s in h.builder.map.screens}
    assert not h.driver.scrolls


def test_scrolled_states_alias_to_one_screen(tmp_path: Path) -> None:
    from visionagent.audit.appmap import AppMapBuilder as Builder

    b = Builder(PKG)
    t0 = _scroll_app(stack=[("assignments", "")]).render()[0]
    s = b.add_screen(fingerprint="fp0", title="Assignments", activity="", screenshot="", width=W, height=H,
                     condition=DeviceCondition.DEFAULT, tree=t0)
    b.add_alias(s.id, "fp1")
    assert b.find_screen("fp1", DeviceCondition.DEFAULT) is s
    assert b.find_screen("fp1", DeviceCondition.DARK_MODE) is None
    assert s.alt_fingerprints == ["fp1"]


# -- sign-in -------------------------------------------------------------------------


def _gated_app(**kw: object) -> FakeApp:
    return FakeApp(gated=True, stack=[("login", "")], **kw)  # type: ignore[arg-type]


def _assert_no_credentials_persisted(h: Harness) -> None:
    dumped = h.builder.map.model_dump_json()
    assert EMAIL not in dumped and PASSWORD not in dumped
    for s in h.builder.map.screens:
        assert EMAIL not in json.dumps(s.tree) and PASSWORD not in json.dumps(s.tree)
        steps = "\n".join(h.builder.repro_steps(s.id))
        assert EMAIL not in steps and PASSWORD not in steps
    for f in h.evidence_dir.rglob("*"):
        if f.is_file() and f.suffix in (".json", ".txt", ".html"):
            text = f.read_text()
            assert EMAIL not in text and PASSWORD not in text


async def test_login_wall_is_passed_with_credentials_and_crawl_continues_inside(tmp_path: Path) -> None:
    nav = FakeNavigator()
    h = make_harness(tmp_path, app=_gated_app(), navigator=nav)
    result = await h.explorer.run()

    assert result.status == "completed", result.reason
    assert result.login_walls == [] and "sign-in wall" not in result.reason
    assert h.app.logged_in
    assert nav.calls and nav.calls[0].startswith("This is a sign-in screen")
    titles = {s.title for s in h.builder.map.screens}
    assert {"Sign in", "Home", "Assignments", "Settings", "About", "Account"} <= titles
    login = h.screen_named("Sign in")
    assert login.login_form and login.id == h.builder.map.root_screen
    # Never signed itself out (Settings and Account both have "Sign out"),
    # and never tapped the in-app "Navigate up" (BACK does that).
    assert h.app.forbidden_taps == [] and "signout" not in h.app.taps
    assert "back_btn" not in h.app.taps
    # The repro path into the app re-fills the form before "Log in".
    assert h.builder.repro_steps(h.screen_by_title("Home")) == [
        f"Launch {PKG}",
        'Type into "Email"',
        'Type into "Password"',
        'Tap "Log in" (button)',
    ]
    _assert_no_credentials_persisted(h)


async def test_login_replayed_from_recorded_fill_when_session_is_lost(tmp_path: Path) -> None:
    nav = FakeNavigator()
    app = _gated_app(session_persists=False, detail_back_stuck=True)
    h = make_harness(tmp_path, app=app, navigator=nav)
    result = await h.explorer.run()

    assert result.status == "completed", result.reason
    # Relaunching signed the app out; replay re-typed the real credentials
    # (from memory, not from the redacted map) without asking the model again.
    assert len([c for c in nav.calls if c.startswith("This is a sign-in screen")]) == 1
    assert h.app.typed.count(EMAIL) >= 2 and h.app.typed.count(PASSWORD) >= 2
    assert [t for t in h.app.taps if t.startswith("push:detail:")] == [
        "push:detail:Algebra",
        "push:detail:Biology",
    ]
    assert result.login_walls == []
    _assert_no_credentials_persisted(h)


async def test_login_wall_without_navigator_is_reported(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=_gated_app())
    result = await h.explorer.run()

    assert result.status == "completed"
    login = h.screen_named("Sign in")
    assert login.login_form
    assert result.login_walls and result.login_walls[0] == login.id
    assert "sign-in wall" in result.reason and "no navigator model" in result.reason
    assert result.notes and "sign-in wall" in result.notes[0]
    assert "Home" not in {s.title for s in h.builder.map.screens}
    assert not h.app.logged_in and h.app.typed == []


async def test_login_wall_without_credentials_is_reported(tmp_path: Path) -> None:
    nav = FakeNavigator()
    h = make_harness(tmp_path, app=_gated_app(), navigator=nav, credentials={})
    result = await h.explorer.run()
    assert "no credentials" in result.reason
    assert nav.calls == []  # never asked to sign in with nothing
    assert not h.app.logged_in


async def test_failed_sign_in_is_reported_and_attempts_are_capped(tmp_path: Path) -> None:
    nav = FakeNavigator()
    h = make_harness(tmp_path, app=_gated_app(), navigator=nav,
                     credentials={"EMAIL": EMAIL, "PASSWORD": "wrong-password"})
    result = await h.explorer.run()
    assert not h.app.logged_in
    assert "didn't get past it" in result.reason
    assert len([c for c in nav.calls if c.startswith("This is a sign-in screen")]) <= 2


# -- prioritisation ------------------------------------------------------------------


def _explorer_for_tree(tmp_path: Path) -> Explorer:
    return make_harness(tmp_path).explorer


def test_candidates_prefer_navigation_skip_back_and_defer_dismiss(tmp_path: Path) -> None:
    from visionagent.audit.explorer import _Frontier

    ex = _explorer_for_tree(tmp_path)
    ex._screen_w, ex._screen_h = W, H
    b = TreeBuilder()
    b.add("android.widget.ImageButton", (0, 120, 100, 240), role="image-button", action="x",
          content_desc="Navigate up")
    b.button("Close", 300, "x")
    for i, label in enumerate(["First row", "Second row", "Third row"]):
        b.add("android.widget.LinearLayout", (0, 500 + i * 200, W, 680 + i * 200), text=label,
              role="button", rid=f"row{i + 1}", action="x")
    for i, tab in enumerate(["Home", "Search", "Inbox"]):
        b.add("android.widget.FrameLayout", (i * 360, 2200, (i + 1) * 360, 2380), text=tab,
              role="button", rid="bottom_item", action="x")
    tree = b.tree()
    labels = [c.label for c in ex._candidates(tree)]
    assert "Navigate up" not in labels

    fr = _Frontier()
    order = []
    for _ in range(len(labels)):
        c = ex._next_candidate(fr, tree, "s001")
        assert c is not None
        order.append(c.label)
        fr.tried.add(c.key)
        fr.group_tried[c.group] = fr.group_tried.get(c.group, 0) + 1
        fr.group_dests.setdefault(c.group, []).append(f"dest-{c.label}" if c.nav_rank == 0 else "same")
    # Bottom-bar tabs first (navigation), then one row per row-group before
    # its siblings (row1/row2/row3 resource ids are one group), "Close" last.
    assert order[:3] == ["Home", "Search", "Inbox"]
    assert order[3] == "First row"
    assert order[-1] == "Close"


def test_globally_known_navigation_is_not_retapped_everywhere(tmp_path: Path) -> None:
    ex = _explorer_for_tree(tmp_path)
    ex._global_dests["button|bottom_item|inbox"] = {("s001", "s009"), ("s002", "s009")}
    assert ex._globally_known("button|bottom_item|inbox", "s003") == (True, True)
    # One other screen isn't proof of global navigation: deprioritise only.
    ex._global_dests["button||edit"] = {("s001", "s004")}
    assert ex._globally_known("button||edit", "s003") == (False, True)
    assert ex._globally_known("button||edit", "s001") == (False, False)


async def test_no_back_chains_through_exhausted_screens(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=_scroll_app())
    await h.explorer.run()
    backs = [t for t in h.builder.map.transitions if t.action.kind == ActionKind.BACK]
    by_id = {s.id: s for s in h.builder.map.screens}
    # Every recorded BACK went somewhere that still had work to do at the time,
    # so no BACK ever lands on a leaf screen like About/Trash.
    assert not any(by_id[t.to_screen].title in ("About", "Trash", "Assignment") for t in backs if t.to_screen in by_id)


# -- staying inside the target app ----------------------------------------------------


async def test_unknown_foreground_app_never_counts_as_in_app(tmp_path: Path) -> None:
    # Some devices' window dumps don't name the focused app. "" is unknown,
    # not "still in the app": nothing is tapped, scrolled or registered, and
    # the crawl stops with a clear reason.
    h = make_harness(tmp_path)
    h.driver.current_app = lambda: ""  # type: ignore[method-assign]
    result = await h.explorer.run()
    assert result.status == "aborted"
    assert "not verifiably in the foreground" in result.reason
    assert any("didn't report the foreground app" in n for n in result.notes)
    assert h.builder.map.screens == [] and h.new_screens == []
    assert h.app.taps == [] and h.driver.scrolls == []


async def test_foreign_package_screens_are_never_crawled(tmp_path: Path) -> None:
    h = make_harness(tmp_path, app=FakeApp(with_feedback=True), navigator=FakeNavigator())
    result = await h.explorer.run()
    assert result.status == "completed", result.reason
    assert h.app.foreign_taps == []
    assert not any(f"{FOREIGN} content" in json.dumps(s.tree) for s in h.builder.map.screens)
    feedback = [t for t in h.builder.map.transitions if t.action.element and t.action.element.label == "Feedback"]
    assert len(feedback) == 1 and feedback[0].to_screen == "external"
    # ...and the crawl carried on inside the app afterwards.
    assert {"Settings", "About"} <= {s.title for s in h.builder.map.screens}


async def test_redirect_between_actions_is_caught_before_acting(tmp_path: Path) -> None:
    # Another package comes to the front *after* a screen was checked and
    # registered (a delayed intent): the check before the next action must
    # catch it -- the tap must never land on the foreign screen.
    h = make_harness(tmp_path)
    original = h.explorer._on_screen
    fired = {"done": False}

    def on_screen(screen, tree, image) -> None:  # type: ignore[no-untyped-def]
        assert original is not None
        original(screen, tree, image)
        if screen.title == "Settings" and not fired["done"]:
            fired["done"] = True
            h.app.current = FOREIGN

    h.explorer._on_screen = on_screen
    result = await h.explorer.run()
    assert fired["done"]
    assert result.status == "completed", result.reason
    assert h.app.foreign_taps == []
    assert not any(f"{FOREIGN} content" in json.dumps(s.tree) for s in h.builder.map.screens)
    assert "About" in {s.title for s in h.builder.map.screens}


def test_container_whose_tap_point_hits_an_avoided_child_is_skipped(tmp_path: Path) -> None:
    # A popup menu row: an unlabelled clickable container around a clickable
    # "Withdrawal of consent" text. The container has no label of its own,
    # but tapping its center taps the avoided child -- skip both.
    ex = _explorer_for_tree(tmp_path)
    ex._screen_w, ex._screen_h = W, H
    b = TreeBuilder()
    row1 = b.add("android.widget.LinearLayout", (700, 200, 1000, 300), role="button", action="x")
    b.add("android.widget.TextView", (720, 220, 980, 280), text="Privacy policy", role="text", parent=row1,
          action="x")
    row2 = b.add("android.widget.LinearLayout", (700, 300, 1000, 400), role="button", action="x")
    b.add("android.widget.TextView", (720, 320, 980, 380), text="Withdrawal of consent", role="text",
          parent=row2, action="x")
    labels = {c.label for c in ex._candidates(b.tree())}
    assert "Privacy policy" in labels
    assert "Withdrawal of consent" not in labels
    assert not any(c.node.element_id == row2 for c in ex._candidates(b.tree()))
