from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from visionagent.core.diagnostics import CrashEvent, DeviceCondition, FrameStats, MemorySample
from visionagent.core.models import Rect, Severity

# Data model for an autonomous audit: an explorer maps the app (screens +
# transitions, with evidence), a judge turns that evidence into findings
# (deterministic checks, learned-consistency outliers, model review), and
# performance/crash signals ride along on the same run. Everything here is
# platform-agnostic and JSON-serialisable -- audit.json is a dump of
# AuditReport, and reporting/audit_report.py renders audit.html from it.
#
# Evidence images are referenced by path relative to the audit directory
# (`screens/<screen_id>.jpg`, `transitions/<n>/<i>.jpg`), never inlined into
# these models, mirroring how TraceEntry keeps frame bytes out of run.json.


# -- design rules ------------------------------------------------------------


class CheckKind(str, Enum):
    """Which deterministic checker a measurable rule maps to. `MODEL` means
    "not measurable -- give the description to the vision model". Params
    each kind understands are documented in audit/checks.py."""

    MODEL = "model"
    MIN_TOUCH_TARGET = "min_touch_target"  # params: min_dp (default 48)
    TEXT_CONTRAST = "text_contrast"  # params: min_ratio (default 4.5)
    TEXT_TRUNCATION = "text_truncation"  # no params
    OVERLAP = "overlap"  # params: min_overlap_px (default 4)
    OFFSCREEN = "offscreen"  # no params
    MISSING_LABEL = "missing_label"  # interactive node with no text/content-desc
    PALETTE = "palette"  # params: colors ["#RRGGBB", ...], tolerance (default 24), roles ["button", ...]
    SPACING_GRID = "spacing_grid"  # params: grid_dp (default 8), roles [...]
    MIN_TEXT_SIZE = "min_text_size"  # params: min_dp (default 12), approximated from text bounds height
    BUTTON_SIZE = "button_size"  # params: min_height_dp, max_height_dp, roles (default ["button"])
    JANK = "jank"  # params: max_jank_ratio (default 0.1), max_p90_ms (default 32)


class DesignRule(BaseModel):
    id: str  # stable, team-chosen, e.g. "DS-BTN-01"; cited by every finding
    title: str
    description: str = ""  # what the model reads for MODEL rules; shown in the report for all
    severity: Severity = Severity.MEDIUM
    check: CheckKind = CheckKind.MODEL
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


# -- app map -----------------------------------------------------------------


class ElementRef(BaseModel):
    """Identifies an element across visits to a screen. element_id is only
    stable within one observation, so replay/frontier tracking uses `key`
    (role + resource-id + label, or a quantised position when unlabelled),
    see audit/appmap.py's element_key()."""

    key: str
    label: str = ""
    role: str = ""
    bounds: Rect | None = None  # bounds as last observed; used only to tap


class ActionKind(str, Enum):
    TAP = "tap"
    BACK = "back"
    SCROLL = "scroll"
    INPUT = "input"
    LAUNCH = "launch"


class StepAction(BaseModel):
    kind: ActionKind
    element: ElementRef | None = None
    text: str = ""  # INPUT only; credential values are redacted before persisting
    # SCROLL only. The *content* direction, as a person would say it: "down"
    # = reveal what's further down the list (the finger swipes up).
    direction: str = ""
    # The element only became visible after scrolling the screen's list this
    # many times (forward) -- a repro hint ("Scroll down until X is
    # visible"); replay seeks the element by key rather than counting.
    scroll_before: int = 0
    # INPUT steps on the same screen that preceded this action in the same
    # visit (a sign-in form's fields before "Log in"), so a recorded path
    # can re-fill the form. Their text is redacted like any INPUT's.
    fill: list[StepAction] = Field(default_factory=list)


class Screen(BaseModel):
    id: str  # "s001", "s002", ... in discovery order
    fingerprint: str  # layout signature -- same template, different data => same fingerprint
    title: str = ""  # best-effort human label (toolbar/title text)
    activity: str = ""
    screenshot: str = ""  # relative path, full-res JPEG
    width: int = 0
    height: int = 0
    visits: int = 1
    first_seen_at: float = 0.0
    condition: DeviceCondition = DeviceCondition.DEFAULT
    # The observed UiTree at first visit, so checks can run offline/after the fact.
    tree: dict[str, Any] = Field(default_factory=dict)  # UiTree.model_dump()
    # Fingerprints of the same screen scrolled to a different position (a
    # scroll never navigates), so revisiting it mid-list isn't a new screen.
    alt_fingerprints: list[str] = Field(default_factory=list)
    # A sign-in form (password/OTP/email field + submit) was detected here.
    login_form: bool = False
    # How many forward scrolls the explorer did on this screen's lists, and
    # whether it reached the end of the main list.
    scrolls: int = 0
    scroll_end_reached: bool = False


class Transition(BaseModel):
    index: int
    from_screen: str
    to_screen: str  # screen id, or "external" when the action left the app
    action: StepAction
    frames: list[str] = Field(default_factory=list)  # relative paths of the burst, in order
    frame_times_ms: list[int] = Field(default_factory=list)  # ms since the action, per frame
    settle_ms: int = 0  # how long until the screen stopped changing
    frame_stats: FrameStats | None = None
    condition: DeviceCondition = DeviceCondition.DEFAULT
    # The action produced no meaningful visible change (e.g. a scroll at the
    # end of a list: at most an overscroll glow/stretch). The burst is not
    # an animation -- animation review should skip it.
    no_visible_change: bool = False


class AppMap(BaseModel):
    package: str
    root_screen: str = ""
    screens: list[Screen] = Field(default_factory=list)
    transitions: list[Transition] = Field(default_factory=list)


# -- findings ------------------------------------------------------------------


class FindingSource(str, Enum):
    DETERMINISTIC = "deterministic"
    LEARNED = "learned"
    MODEL = "model"
    ANIMATION = "animation"
    CONSISTENCY = "consistency"
    PERFORMANCE = "performance"
    CRASH = "crash"


class FindingLocation(BaseModel):
    """One place a (grouped) finding occurs. A finding's `locations` list
    always starts with its primary (worst) occurrence, whose evidence is also
    the finding's own `evidence`/`bbox`/`screen_id`."""

    screen_id: str | None = None
    transition_index: int | None = None
    bbox: Rect | None = None  # UI-tree coordinates, like AuditFinding.bbox
    evidence: str = ""  # relative path of this occurrence's screenshot (or first frame)
    condition: DeviceCondition = DeviceCondition.DEFAULT
    label: str = ""  # element label/text when known, e.g. "Units"
    detail: str = ""  # per-occurrence measurement, e.g. "3.82:1" or "22×24dp"
    occurrences: int = 1  # repeat visits / identical elements collapsed into this location


class AuditFinding(BaseModel):
    id: str  # "F001", ... assigned when added to the report
    source: FindingSource
    severity: Severity
    title: str
    detail: str = ""
    rule_id: str | None = None  # DesignRule.id (or built-in/learned rule id) this violates
    screen_id: str | None = None
    transition_index: int | None = None
    bbox: Rect | None = None  # problem area in screenshot pixel coordinates
    evidence: list[str] = Field(default_factory=list)  # relative paths (annotated screenshot first)
    repro_steps: list[str] = Field(default_factory=list)  # human-readable, from AppMap path
    condition: DeviceCondition = DeviceCondition.DEFAULT
    confidence: float | None = None  # model findings only, 0..1
    # De-dup key: the same rule failing on the same element across visits /
    # conditions collapses into one finding with `occurrences` counted.
    dedupe_key: str = ""
    occurrences: int = 1
    # -- root-cause grouping (audit/grouping.py) --
    # Same problem in many places (same rule + same element, or the same
    # text/background colour pair) becomes ONE finding: `occurrences` is the
    # total count, `locations` lists every place (primary first).
    group_key: str = ""
    locations: list[FindingLocation] = Field(default_factory=list)
    element_key: str = ""  # "role|resource-id|label" of the primary element, when known
    # Structured measurements from the check (contrast: ratio/limit/fg/bg/
    # large/role; touch target: w_dp/h_dp/min_dp/role) used for grouping/impact.
    metrics: dict[str, Any] = Field(default_factory=dict)
    # -- adversarial verification (audit/verify.py), MODEL/ANIMATION only --
    verified: bool | None = None  # True = second look confirmed; None = not verified
    verification_note: str = ""  # the verifier's short reason
    # -- impact ranking (audit/impact.py) --
    impact: float | None = None  # 0..1, higher = more user-visible harm; findings sorted by it
    impact_reason: str = ""  # short, human-readable explanation of the score
    base_severity: Severity | None = None  # severity before impact adjustment (None = unchanged)


class LearnedRule(BaseModel):
    """A convention inferred from the app itself (e.g. "92% of buttons are
    48dp tall") -- suggested to the team as a DesignRule they can adopt."""

    id: str  # "LRN-01", ...
    description: str
    role: str
    attribute: str  # "height_dp", "fill_color", "corner_radius_dp", "text_height_dp", ...
    majority_value: str
    support: float  # fraction of samples that follow the convention
    samples: int
    outliers: int
    suggested_rule: DesignRule


# -- performance -----------------------------------------------------------------


class PerfSummary(BaseModel):
    cold_start_ms: int | None = None
    memory: list[MemorySample] = Field(default_factory=list)
    memory_growth_kb: int | None = None  # last - first sample
    worst_transitions: list[int] = Field(default_factory=list)  # Transition.index, worst jank first
    median_settle_ms: int | None = None


# -- the audit as a whole -----------------------------------------------------------


class ConditionResult(BaseModel):
    condition: DeviceCondition
    status: str  # "completed" | "skipped" | "aborted"
    reason: str = ""
    screens: int = 0
    actions: int = 0
    duration_s: float = 0.0
    perf: PerfSummary = Field(default_factory=PerfSummary)


class AuditConfig(BaseModel):
    package: str
    conditions: list[DeviceCondition] = Field(default_factory=lambda: [DeviceCondition.DEFAULT])
    # Budgets per condition. An action costs ~1.5s with the on-device probe,
    # so 300 actions is ~8 minutes of crawling.
    max_actions: int = 300
    max_screens: int = 120
    max_duration_s: int = 1800
    # Forward scrolls per scrollable container on one screen (end-of-list
    # detection usually stops much sooner). 0 = never scroll to explore.
    max_scrolls_per_screen: int = 10
    judge_model: str | None = None  # None => no model review (deterministic + learned only)
    navigator_model: str | None = None  # None => no LLM help with forms / getting unstuck
    judge_concurrency: int = 2
    # Labels nobody may tap -- not the crawler, not the navigator (word-start,
    # case-insensitive; see audit/explorer.py's matches_avoid): irreversible
    # or outward-facing actions. Extended per project.
    avoid_labels: list[str] = Field(
        default_factory=lambda: [
            "log out", "logout", "log off", "sign out", "signout", "sign off", "switch account",
            "delete", "remove", "uninstall",
            "pay", "purchase", "buy", "place order", "subscribe", "unsubscribe", "block", "deactivate",
            "reset", "revoke", "withdraw", "erase", "clear data", "clear cache", "clear history",
            "clear all",
        ]
    )
    # Labels the blind crawler skips but the navigator may tap while it is
    # deliberately completing a form -- "Send OTP" / "Submit" on a sign-in
    # screen must work, but the crawler shouldn't fire every Send it sees.
    crawl_avoid_labels: list[str] = Field(
        default_factory=lambda: [
            "send", "submit", "report", "call", "checkout", "share", "invite",
            # Third-party sign-in would use whatever account is on the device.
            "sign in with", "log in with", "login with", "sign up with", "continue with google",
            "continue with facebook", "continue with apple",
        ]
    )
    # Off by default: the crawler skips anything with on/off or selected
    # state -- switches, checkboxes, radio/picker options, and rows that
    # contain one -- because tapping those changes the app's saved settings
    # (a real run flipped a weather app to °F and turned on a background
    # sync). Turn on for dedicated test devices/accounts, where exercising
    # every setting is the point.
    allow_state_changes: bool = False
    instructions: str = ""  # free-form standing instructions for navigator + judge


class AuditReport(BaseModel):
    audit_id: str
    project_id: str | None = None
    package: str
    device: dict[str, Any] = Field(default_factory=dict)
    config: AuditConfig
    started_at: float
    finished_at: float
    rules: list[DesignRule] = Field(default_factory=list)
    app_map: AppMap
    findings: list[AuditFinding] = Field(default_factory=list)
    learned_rules: list[LearnedRule] = Field(default_factory=list)
    crashes: list[CrashEvent] = Field(default_factory=list)
    conditions: list[ConditionResult] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)  # warnings: skipped signals, model failures, ...
