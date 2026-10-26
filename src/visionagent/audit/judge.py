from __future__ import annotations

import asyncio
import io
import itertools
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PIL import Image

from visionagent.audit.evidence import EvidenceStore, to_jpeg
from visionagent.audit.grouping import group_findings
from visionagent.audit.impact import apply_impact, rank_key
from visionagent.audit.models import (
    AuditFinding,
    CheckKind,
    DesignRule,
    FindingSource,
    LearnedRule,
    Screen,
    Transition,
)
from visionagent.audit.verify import Evidence, verify_findings
from visionagent.core.diagnostics import CrashEvent, CrashKind, DeviceCondition, FrameStats
from visionagent.core.models import Rect, Severity, UiNode, UiTree
from visionagent.llm.vision import VisionModel, VisionModelError

if TYPE_CHECKING:
    from visionagent.audit.appmap import AppMapBuilder

logger = logging.getLogger(__name__)

# The judge turns explorer evidence into AuditFindings while the crawl is
# still running: every new screen / transition / crash is handed over through
# a non-blocking submit_* call (the explorer's callbacks may only enqueue),
# and the actual work -- deterministic checks in a worker thread, model
# review behind a semaphore -- runs as background tasks. finalize() waits for
# all of it, then does the whole-app passes that need every screen at once
# (learned conventions, cross-screen consistency), then turns the raw list
# into the report's: root-cause grouping (audit/grouping.py), an adversarial
# verification pass over model/animation findings (audit/verify.py), impact
# scoring + ranking (audit/impact.py), and finally ids F001.. and annotation.
#
# Model review is strictly additive and best-effort: every failed call
# becomes a note, never an exception, and the prompts push hard for "report
# nothing when it's fine" -- a noisy report is one nobody reads twice.

_SOURCE_ORDER = [
    FindingSource.CRASH,
    FindingSource.DETERMINISTIC,
    FindingSource.MODEL,
    FindingSource.PERFORMANCE,
    FindingSource.ANIMATION,
    FindingSource.CONSISTENCY,
    FindingSource.LEARNED,
]
_SOURCE_RANK = {s: i for i, s in enumerate(_SOURCE_ORDER)}
VERIFY_MAX_DIM = 1280

MIN_CONFIDENCE = 0.5
MAX_MODEL_FINDINGS_PER_SCREEN = 8
MAX_ANIMATION_FRAMES = 12
MAX_CONSISTENCY_SCREENS = 12
CONSISTENCY_MAX_DIM = 768
ANIMATION_MAX_DIM = 720
SLOW_SETTLE_MS = 1500


# -- seams onto sibling audit modules -----------------------------------------
# Thin wrappers so tests can monkeypatch one function instead of faking whole
# modules, and so this file only touches the parts of their interfaces it uses.


def _run_checks(
    tree: UiTree, image: Image.Image | None, density_dpi: int, width: int, height: int, rules: list[DesignRule]
) -> list[Any]:
    from visionagent.audit.checks import CheckContext, run_checks

    ctx = CheckContext(tree=tree, image=image, density_dpi=density_dpi, screen_w=width, screen_h=height)
    return run_checks(ctx, rules)


def _check_jank(stats: FrameStats, rule: DesignRule) -> Any | None:
    from visionagent.audit.checks import check_jank

    return check_jank(stats, rule)


def _learn_conventions(
    samples: list[tuple[str, UiTree, Image.Image | None]], density_dpi: int
) -> tuple[list[LearnedRule], list[Any]]:
    from visionagent.audit.learn import learn_conventions

    return learn_conventions(samples, density_dpi)


def _to_image_space(bbox: Rect, screen: Screen, image_bytes: bytes) -> Rect:
    """Findings carry UI-tree coordinates; the saved screenshot may be at a
    different resolution (see Judge._deterministic). Scale for drawing."""
    if not screen.width or not screen.height:
        return bbox
    with Image.open(io.BytesIO(image_bytes)) as img:
        sx, sy = img.width / screen.width, img.height / screen.height
    if abs(sx - 1) < 1e-3 and abs(sy - 1) < 1e-3:
        return bbox
    return Rect(left=round(bbox.left * sx), top=round(bbox.top * sy),
                right=round(bbox.right * sx), bottom=round(bbox.bottom * sy))


def _annotate(image_bytes: bytes, boxes: list[tuple[Rect, str]]) -> bytes:
    from visionagent.audit.annotate import annotate

    return annotate(image_bytes, boxes)


def _element_key(node: UiNode, width: int, height: int) -> str:
    from visionagent.audit.appmap import element_key

    return element_key(node, width, height)


# -- prompts -------------------------------------------------------------------

_SYSTEM = (
    "You are a senior product designer and QA lead reviewing a native mobile app. "
    "You report only concrete, visible problems a user would notice, each tied to a "
    "specific place on screen. You never speculate about things not visible, never "
    "pad the list, and return an empty findings list when nothing is wrong. "
    "Always answer with a single JSON object."
)

_UX_HEURISTICS = """\
General heuristics (only report a clear, visible violation):
- weak or confusing visual hierarchy; competing primary actions
- misaligned elements, uneven or cramped spacing
- inconsistent styling within the screen (mixed button styles, fonts, colours)
- unclear affordances (tappable things that don't look tappable, or vice versa)
- empty or error states without guidance or a way forward
- placeholder / lorem ipsum / debug text, raw keys like "label_title", "null", "undefined", "NaN"
- clipped, cut-off or overlapping content; text running off-screen
- broken or missing images / icons
- misleading or ambiguous labels"""

_SCREEN_FORMAT = """\
Answer with JSON exactly in this shape:
{"findings": [{"title": "short problem statement",
               "detail": "what is wrong, where, and why it matters",
               "severity": "low" | "medium" | "high" | "critical",
               "rule_id": "<one of the listed rule ids>" or null,
               "element_ids": [<ids from the UI hierarchy that show the problem>],
               "box_2d": [ymin, xmin, ymax, xmax] normalised to 0-1000, or null,
               "confidence": 0.0-1.0}]}
Prefer element_ids when the problem is on a listed element; use box_2d only for
problems the hierarchy doesn't cover. Return {"findings": []} if the screen is fine."""

_ANIMATION_FORMAT = """\
Answer with JSON exactly in this shape:
{"findings": [{"title": "short problem statement",
               "detail": "what goes wrong, in which frames",
               "severity": "low" | "medium" | "high" | "critical",
               "confidence": 0.0-1.0}]}
Return {"findings": []} if the transition looks fine."""

_CONSISTENCY_FORMAT = """\
Answer with JSON exactly in this shape:
{"findings": [{"title": "short problem statement",
               "detail": "what differs between which screens",
               "severity": "low" | "medium" | "high" | "critical",
               "screen_ids": ["<screen ids as labelled>"],
               "confidence": 0.0-1.0}]}
Return {"findings": []} if the screens are consistent."""


@dataclass
class _ScreenRecord:
    screen: Screen
    tree: UiTree
    screenshot: str  # relative path in the EvidenceStore


def _parse_severity(value: Any, default: Severity = Severity.MEDIUM) -> Severity:
    if isinstance(value, Severity):
        return value
    try:
        return Severity(str(value).lower())
    except ValueError:
        return default


def _parse_confidence(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _union(rects: list[Rect]) -> Rect:
    return Rect(
        left=min(r.left for r in rects),
        top=min(r.top for r in rects),
        right=max(r.right for r in rects),
        bottom=max(r.bottom for r in rects),
    )


def _box_2d_to_rect(box: Any, width: int, height: int) -> Rect | None:
    if not isinstance(box, (list, tuple)) or len(box) != 4 or width <= 0 or height <= 0:
        return None
    try:
        ymin, xmin, ymax, xmax = (max(0.0, min(1000.0, float(v))) for v in box)
    except (TypeError, ValueError):
        return None
    if ymax <= ymin or xmax <= xmin:
        return None
    return Rect(
        left=round(xmin / 1000 * width),
        top=round(ymin / 1000 * height),
        right=round(xmax / 1000 * width),
        bottom=round(ymax / 1000 * height),
    )


def _quantize(rect: Rect | None, step: int = 24) -> str:
    if rect is None:
        return "-"
    return f"{rect.left // step},{rect.top // step},{rect.right // step},{rect.bottom // step}"


def _model_items(reply: dict[str, Any]) -> list[dict[str, Any]]:
    items = reply.get("findings")
    if not isinstance(items, list):
        return []
    return [i for i in items if isinstance(i, dict) and str(i.get("title") or "").strip()]


class Judge:
    def __init__(
        self,
        *,
        rules: list[DesignRule],
        evidence: EvidenceStore,
        density_dpi: int,
        app_map: AppMapBuilder,
        vision: VisionModel | None = None,
        concurrency: int = 2,
        instructions: str = "",
    ) -> None:
        self.rules = rules
        self.evidence = evidence
        self.density_dpi = density_dpi
        self.app_map = app_map
        self.vision = vision
        self.instructions = instructions.strip()
        # Set by the orchestrator per condition; used for crashes that can't
        # be pinned to a screen.
        self.current_condition: DeviceCondition = DeviceCondition.DEFAULT

        self.findings: list[AuditFinding] = []
        self.learned_rules: list[LearnedRule] = []
        self.notes: list[str] = []

        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._tasks: set[asyncio.Task[None]] = set()
        self._screens: dict[str, _ScreenRecord] = {}
        self._model_rule_ids = {r.id for r in rules if r.enabled and r.check == CheckKind.MODEL}
        self._finalized = False
        # Frames (already downscaled) + prompt lines of transitions that
        # produced animation findings, kept for the verification pass.
        self._animation_evidence: dict[int, Evidence] = {}
        self.rejected: list[AuditFinding] = []  # dropped by verification

    # -- submission (event-loop thread, non-blocking) ---------------------------

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def submit_screen(self, screen: Screen, tree: UiTree, image: bytes) -> None:
        screenshot = screen.screenshot
        if not screenshot:
            screenshot = self.evidence.save_screen(screen.id, image)
        self._screens[screen.id] = _ScreenRecord(screen=screen, tree=tree, screenshot=screenshot)
        self._spawn(self._screen_task(screen, tree, image, screenshot))

    def submit_transition(self, transition: Transition, frames: list[bytes]) -> None:
        self._spawn(self._transition_task(transition, frames))

    def submit_crash(self, event: CrashEvent, screen_id: str | None) -> None:
        severity = Severity.HIGH if event.kind == CrashKind.ANR else Severity.CRITICAL
        label = {CrashKind.CRASH: "Crash", CrashKind.ANR: "ANR", CrashKind.NATIVE_CRASH: "Native crash"}[event.kind]
        record = self._screens.get(screen_id) if screen_id else None
        condition = record.screen.condition if record else self.current_condition
        detail = event.headline
        if event.log_excerpt:
            detail = f"{event.headline}\n\n{event.log_excerpt}"
        self._add(
            AuditFinding(
                id="",
                source=FindingSource.CRASH,
                severity=severity,
                title=f"{label}: {event.headline[:140]}",
                detail=detail,
                screen_id=screen_id,
                repro_steps=self._repro(screen_id),
                evidence=[record.screenshot] if record else [],
                condition=condition,
                dedupe_key=f"crash|{event.kind.value}|{event.headline}|{condition.value}",
            )
        )

    # -- helpers -----------------------------------------------------------------

    def _note(self, message: str) -> None:
        logger.warning("judge: %s", message)
        self.notes.append(message)

    def _repro(self, screen_id: str | None, extra: Any | None = None) -> list[str]:
        if not screen_id:
            return []
        try:
            return list(self.app_map.repro_steps(screen_id, extra) if extra else self.app_map.repro_steps(screen_id))
        except Exception as e:  # noqa: BLE001 -- repro steps are a nicety, never fatal
            logger.debug("repro_steps(%s) failed: %s", screen_id, e)
            return []

    def _fingerprint(self, screen_id: str | None) -> str:
        if screen_id and screen_id in self._screens:
            return self._screens[screen_id].screen.fingerprint
        for screen in getattr(getattr(self.app_map, "map", None), "screens", []) or []:
            if screen.id == screen_id:
                return screen.fingerprint
        return screen_id or "-"

    def _add(self, finding: AuditFinding) -> None:
        key = finding.dedupe_key
        if not key:
            key = "|".join(
                [
                    finding.rule_id or finding.title.lower(),
                    self._fingerprint(finding.screen_id),
                    _quantize(finding.bbox),
                    finding.condition.value,
                ]
            )
            finding.dedupe_key = key
        # Repeats (same key) are kept: group_findings() in finalize collapses
        # them -- deterministically, whatever order the tasks finished in --
        # counting occurrences and recording every place it was seen.
        self.findings.append(finding)

    def _screen_key(self, rule_or_title: str, screen: Screen, element: str | None, bbox: Rect | None) -> str:
        return "|".join([rule_or_title, screen.fingerprint, element or _quantize(bbox), screen.condition.value])

    # -- per-screen work ---------------------------------------------------------

    async def _screen_task(self, screen: Screen, tree: UiTree, image: bytes, screenshot: str) -> None:
        width, height = screen.width, screen.height
        try:
            violations, (width, height) = await asyncio.to_thread(self._deterministic, tree, image, screen)
        except Exception as e:  # noqa: BLE001
            self._note(f"deterministic checks failed on {screen.id}: {e}")
            violations = []
        for v in violations:
            rule_id = getattr(v, "rule_id", None)
            title = str(getattr(v, "title", "") or rule_id or "Design rule violation")
            bbox = getattr(v, "bbox", None)
            element = getattr(v, "element_key", None)
            self._add(
                AuditFinding(
                    id="",
                    source=FindingSource.DETERMINISTIC,
                    severity=_parse_severity(getattr(v, "severity", None)),
                    title=title,
                    detail=str(getattr(v, "detail", "") or ""),
                    rule_id=rule_id,
                    screen_id=screen.id,
                    bbox=bbox,
                    evidence=[screenshot],
                    repro_steps=self._repro(screen.id),
                    condition=screen.condition,
                    dedupe_key=self._screen_key(rule_id or title.lower(), screen, element, bbox),
                    element_key=str(element or ""),
                    metrics=dict(getattr(v, "metrics", None) or {}),
                )
            )
        if self.vision is not None:
            await self._model_review(screen, tree, image, screenshot, width, height)

    def _deterministic(self, tree: UiTree, image: bytes, screen: Screen) -> tuple[list[Any], tuple[int, int]]:
        # Every bbox in the audit lives in UI-tree coordinates (screen.width x
        # screen.height). If the capture came back at a different resolution
        # (a scaled screenshot, another platform's points-vs-pixels), resample
        # it into tree space so pixel checks sample the right region.
        img = Image.open(io.BytesIO(image)).convert("RGB")
        width, height = screen.width or img.width, screen.height or img.height
        if img.size != (width, height):
            img = img.resize((width, height), Image.BILINEAR)
        return _run_checks(tree, img, self.density_dpi, width, height, self.rules), (width, height)

    def _model_rules_text(self) -> str:
        rules = [r for r in self.rules if r.enabled and r.check == CheckKind.MODEL]
        if not rules:
            return "Team design rules: none provided."
        lines = [f"- {r.id} [{r.severity.value}] {r.title}: {r.description}".rstrip(": ") for r in rules]
        return "Team design rules (cite rule_id when a finding violates one):\n" + "\n".join(lines)

    async def _model_review(
        self, screen: Screen, tree: UiTree, image: bytes, screenshot: str, width: int, height: int
    ) -> None:
        assert self.vision is not None
        parts = [
            f"Review this screen of the app (screen {screen.id}"
            + (f', "{screen.title}"' if screen.title else "")
            + f", {width}x{height}px, condition: {screen.condition.value}).",
            self._model_rules_text(),
            _UX_HEURISTICS,
        ]
        if self.instructions:
            parts.append(f"Team instructions:\n{self.instructions}")
        parts.append(f"UI hierarchy ([id] class (flags) role label):\n{tree.render()}")
        parts.append(
            "Report only concrete, visible problems you are confident about -- at most "
            f"{MAX_MODEL_FINDINGS_PER_SCREEN}. Noise destroys trust in this report.\n\n" + _SCREEN_FORMAT
        )
        try:
            async with self._sem:
                reply = await self.vision.generate_json("\n\n".join(parts), [image], system=_SYSTEM)
        except VisionModelError as e:
            self._note(f"model review of {screen.id} failed: {e}")
            return
        except Exception as e:  # noqa: BLE001 -- a judge call must never take the audit down
            self._note(f"model review of {screen.id} failed unexpectedly: {e}")
            return

        kept = 0
        for item in _model_items(reply):
            if kept >= MAX_MODEL_FINDINGS_PER_SCREEN:
                break
            confidence = _parse_confidence(item.get("confidence"))
            if confidence < MIN_CONFIDENCE:
                continue
            rule_id = item.get("rule_id")
            rule_id = rule_id if isinstance(rule_id, str) and rule_id in self._model_rule_ids else None

            nodes: list[UiNode] = []
            for raw_id in item.get("element_ids") or []:
                try:
                    node = tree.find(int(raw_id))
                except (TypeError, ValueError):
                    node = None
                if node is not None:
                    nodes.append(node)
            element = None
            if nodes:
                bbox: Rect | None = _union([n.bounds for n in nodes])
                try:
                    element = _element_key(nodes[0], width, height)
                except Exception:  # noqa: BLE001
                    element = None
            else:
                bbox = _box_2d_to_rect(item.get("box_2d"), width, height)

            title = str(item["title"]).strip()[:160]
            self._add(
                AuditFinding(
                    id="",
                    source=FindingSource.MODEL,
                    severity=_parse_severity(item.get("severity")),
                    title=title,
                    detail=str(item.get("detail") or "").strip(),
                    rule_id=rule_id,
                    screen_id=screen.id,
                    bbox=bbox,
                    evidence=[screenshot],
                    repro_steps=self._repro(screen.id),
                    condition=screen.condition,
                    confidence=confidence,
                    dedupe_key=self._screen_key(rule_id or title.lower(), screen, element, bbox),
                    element_key=element or "",
                )
            )
            kept += 1

    # -- per-transition work -----------------------------------------------------

    def _transition_key(self, rule_or_title: str, transition: Transition) -> str:
        action = transition.action
        target = action.element.key if action.element else action.direction or "-"
        return "|".join(
            [
                rule_or_title,
                self._fingerprint(transition.from_screen),
                f"{action.kind.value}:{target}",
                transition.condition.value,
            ]
        )

    async def _transition_task(self, transition: Transition, frames: list[bytes]) -> None:
        if transition.frame_stats is not None:
            for rule in self.rules:
                if not rule.enabled or rule.check != CheckKind.JANK:
                    continue
                try:
                    v = _check_jank(transition.frame_stats, rule)
                except Exception as e:  # noqa: BLE001
                    self._note(f"jank check {rule.id} failed on transition {transition.index}: {e}")
                    continue
                if v is None:
                    continue
                rule_id = getattr(v, "rule_id", None) or rule.id
                self._add(
                    AuditFinding(
                        id="",
                        source=FindingSource.PERFORMANCE,
                        severity=_parse_severity(getattr(v, "severity", None), rule.severity),
                        title=str(getattr(v, "title", "") or rule.title),
                        detail=str(getattr(v, "detail", "") or ""),
                        rule_id=rule_id,
                        screen_id=transition.from_screen,
                        transition_index=transition.index,
                        evidence=list(transition.frames),
                        repro_steps=self._repro(transition.from_screen, transition.action),
                        condition=transition.condition,
                        dedupe_key=self._transition_key(rule_id, transition),
                        metrics=dict(getattr(v, "metrics", None) or {}),
                    )
                )
        # A burst with no visible change (a scroll at the end of a list) is
        # not an animation; reviewing it only invites "nothing moved" reports.
        if getattr(transition, "no_visible_change", False):
            return
        if self.vision is not None and len(frames) >= 3:
            await self._animation_review(transition, frames)

    async def _animation_review(self, transition: Transition, frames: list[bytes]) -> None:
        assert self.vision is not None
        indices = list(range(len(frames)))
        if len(indices) > MAX_ANIMATION_FRAMES:
            step = (len(frames) - 1) / (MAX_ANIMATION_FRAMES - 1)
            indices = sorted({round(i * step) for i in range(MAX_ANIMATION_FRAMES)})
        try:
            images = await asyncio.to_thread(
                lambda: [to_jpeg(frames[i], max_dim=ANIMATION_MAX_DIM, quality=75) for i in indices]
            )
        except Exception as e:  # noqa: BLE001
            self._note(f"couldn't prepare frames for transition {transition.index}: {e}")
            return
        times = transition.frame_times_ms if len(transition.frame_times_ms) == len(frames) else []
        frame_lines = [
            f"image {n + 1}: frame {i + 1}" + (f" at +{times[i]}ms" if times else "")
            for n, i in enumerate(indices)
        ]
        action = transition.action
        what = action.kind.value + (f' on "{action.element.label}"' if action.element and action.element.label else "")
        # The settle time can only be measured to within the capture
        # interval (settling = two unchanged frames in a row), and on a big
        # screen one capture can take ~0.85s -- so a 1.4s "settle" may just
        # be the sampling. Only call it slow when it clears the threshold by
        # more than that resolution, and otherwise tell the model plainly
        # that durations aren't judgeable, or it reports every transition.
        gaps = sorted(b - a for a, b in itertools.pairwise(times) if b > a)
        interval = gaps[len(gaps) // 2] if gaps else 0
        resolution = 2 * interval
        slow = transition.settle_ms > SLOW_SETTLE_MS + resolution
        settle = f"The screen settled after {transition.settle_ms}ms"
        if interval:
            settle += f" (measured to within ~{resolution}ms: frames are ~{interval}ms apart)"
        if slow:
            settle += f" -- notably slow, beyond the {SLOW_SETTLE_MS}ms limit even allowing for that"
        else:
            settle += (
                ". That is within measurement resolution: do NOT report slowness, duration or "
                "settle time for this transition"
            )
        prompt = "\n\n".join(
            [
                f"These images are frames captured after a user action ({what}) moved the app from "
                f"screen {transition.from_screen} to {transition.to_screen}, in order:\n"
                + "\n".join(frame_lines),
                settle + ".",
                (
                    "Frames are sampled at only a few per second, so smooth motion between frames "
                    "is invisible to you -- judge only what is actually visible in these frames."
                ),
                (
                    "Look for broken motion: flicker or blank/black frames, layout jumps or content "
                    "shifting after load, elements popping in without transition, stuttering or "
                    "frozen progress indicators, motion in the wrong direction, content overlapping "
                    "mid-transition"
                    + (", and the slow settle noted above." if slow else ".")
                ),
                (f"Team instructions:\n{self.instructions}" if self.instructions else ""),
                _ANIMATION_FORMAT,
            ]
        )
        try:
            async with self._sem:
                reply = await self.vision.generate_json(prompt, images, system=_SYSTEM)
        except Exception as e:  # noqa: BLE001
            self._note(f"animation review of transition {transition.index} failed: {e}")
            return
        context = "\n\n".join(
            [f"The action was: {what}. Frames:\n" + "\n".join(frame_lines), settle + "."]
        )
        for item in _model_items(reply)[:MAX_MODEL_FINDINGS_PER_SCREEN]:
            confidence = _parse_confidence(item.get("confidence"))
            if confidence < MIN_CONFIDENCE:
                continue
            title = str(item["title"]).strip()[:160]
            self._animation_evidence[transition.index] = Evidence(images=images, context=context)
            self._add(
                AuditFinding(
                    id="",
                    source=FindingSource.ANIMATION,
                    severity=_parse_severity(item.get("severity")),
                    title=title,
                    detail=str(item.get("detail") or "").strip(),
                    screen_id=transition.from_screen,
                    transition_index=transition.index,
                    evidence=list(transition.frames),
                    repro_steps=self._repro(transition.from_screen, transition.action),
                    condition=transition.condition,
                    confidence=confidence,
                    dedupe_key=self._transition_key(title.lower(), transition),
                )
            )

    # -- whole-app passes ----------------------------------------------------------

    async def drain(self) -> None:
        """Waits for every submitted task (including ones submitted while waiting)."""
        # Filter on done() rather than looping on `self._tasks` emptiness: the
        # discard done-callback only runs on a later loop iteration, and
        # awaiting gather() over already-finished tasks doesn't yield -- so
        # `while self._tasks` could spin forever without the loop ever
        # getting to remove them.
        while pending := [t for t in self._tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def finalize(self, *, model_passes: bool = True) -> None:
        """Waits for pending work, runs the whole-app passes, dedupes and
        assigns ids. `model_passes=False` skips the cross-screen model call
        (partial reports after an interrupt)."""
        if self._finalized:
            return
        self._finalized = True
        await self.drain()
        try:
            await self._learn()
        except Exception as e:  # noqa: BLE001
            self._note(f"convention learning failed: {e}")
        if model_passes and self.vision is not None and len(self._screens) >= 3:
            await self._consistency_review()
        screens = self._all_screens()
        self.findings = group_findings(self.findings, screens)
        if model_passes and self.vision is not None:
            await self._verify()
        apply_impact(self.findings, screens, self._root_screen())
        self._assign_ids()
        await asyncio.to_thread(self._annotate_all)

    def finalize_fast(self) -> None:
        """Interrupted *during* finalize(): no more awaiting, no model calls,
        no annotation -- just group, rank and number what's already been
        found so a partial report can still be written. Findings that
        finalize() had already processed are fine to process again."""
        self.cancel_pending()
        screens = self._all_screens()
        self.findings = group_findings(self.findings, screens)
        apply_impact(self.findings, screens, self._root_screen())
        self._assign_ids()

    def cancel_pending(self) -> None:
        for task in list(self._tasks):
            task.cancel()

    def _learning_screens(self) -> list[_ScreenRecord]:
        records = list(self._screens.values())
        if not records:
            return []
        # Conventions are learned from one condition only -- dark mode or a
        # 2x font would otherwise look like "inconsistency" against default.
        conditions = [r.screen.condition for r in records]
        canonical = DeviceCondition.DEFAULT if DeviceCondition.DEFAULT in conditions else conditions[0]
        return [r for r in records if r.screen.condition == canonical]

    async def _learn(self) -> None:
        records = self._learning_screens()
        if not records:
            return

        def load_and_learn() -> tuple[list[LearnedRule], list[Any]]:
            samples: list[tuple[str, UiTree, Image.Image | None]] = []
            for r in records:
                try:
                    # Image.open is lazy: pixels are only decoded if the
                    # learner actually samples colours.
                    img: Image.Image | None = Image.open(io.BytesIO(self.evidence.read(r.screenshot)))
                except Exception:  # noqa: BLE001
                    img = None
                samples.append((r.screen.id, r.tree, img))
            return _learn_conventions(samples, self.density_dpi)

        learned, outliers = await asyncio.to_thread(load_and_learn)
        self.learned_rules = list(learned)
        by_id = {lr.id: lr for lr in self.learned_rules}
        for o in outliers:
            record = self._screens.get(o.screen_id)
            if record is None:
                continue
            lr = by_id.get(o.learned_rule_id)
            title = f"Breaks app convention: {lr.description}" if lr else "Breaks a convention learned from this app"
            self._add(
                AuditFinding(
                    id="",
                    source=FindingSource.LEARNED,
                    severity=Severity.LOW,
                    title=title[:160],
                    detail=str(o.detail or ""),
                    rule_id=o.learned_rule_id,
                    screen_id=o.screen_id,
                    bbox=o.bbox,
                    evidence=[record.screenshot],
                    repro_steps=self._repro(o.screen_id),
                    condition=record.screen.condition,
                    dedupe_key=self._screen_key(o.learned_rule_id, record.screen, o.element_key, o.bbox),
                    element_key=str(o.element_key or ""),
                )
            )

    async def _consistency_review(self) -> None:
        assert self.vision is not None
        records = self._learning_screens()
        seen: set[str] = set()
        chosen: list[_ScreenRecord] = []
        for r in records:  # one representative per layout
            if r.screen.fingerprint in seen:
                continue
            seen.add(r.screen.fingerprint)
            chosen.append(r)
            if len(chosen) >= MAX_CONSISTENCY_SCREENS:
                break
        if len(chosen) < 3:
            return
        try:
            images = await asyncio.to_thread(
                lambda: [
                    to_jpeg(self.evidence.read(r.screenshot), max_dim=CONSISTENCY_MAX_DIM, quality=75)
                    for r in chosen
                ]
            )
        except Exception as e:  # noqa: BLE001
            self._note(f"couldn't load screenshots for the consistency review: {e}")
            return
        labels = "\n".join(
            f"image {i + 1} = {r.screen.id}: {r.screen.title or '(untitled)'}" for i, r in enumerate(chosen)
        )
        prompt = "\n\n".join(
            [
                "These are different screens of the same app, labelled:\n" + labels,
                (
                    "Find inconsistencies ACROSS screens that a design system would forbid: "
                    "different header/toolbar styles, different button styles for the same role, "
                    "inconsistent spacing or margins, mixed icon sets, inconsistent terminology for "
                    "the same thing. Reference screens by their ids. Ignore differences that are "
                    "clearly intentional (e.g. a full-bleed onboarding screen vs. a settings list)."
                ),
                (f"Team instructions:\n{self.instructions}" if self.instructions else ""),
                _CONSISTENCY_FORMAT,
            ]
        )
        try:
            async with self._sem:
                reply = await self.vision.generate_json(prompt, images, system=_SYSTEM)
        except Exception as e:  # noqa: BLE001
            self._note(f"cross-screen consistency review failed: {e}")
            return
        known = {r.screen.id.lower(): r for r in chosen}
        for item in _model_items(reply)[:MAX_MODEL_FINDINGS_PER_SCREEN]:
            confidence = _parse_confidence(item.get("confidence"))
            if confidence < MIN_CONFIDENCE:
                continue
            refs = [
                known[str(s).lower()] for s in item.get("screen_ids") or [] if str(s).lower() in known
            ]
            refs = list({r.screen.id: r for r in refs}.values())
            title = str(item["title"]).strip()[:160]
            detail = str(item.get("detail") or "").strip()
            if refs:
                detail = (detail + "\n\n" if detail else "") + "Screens: " + ", ".join(r.screen.id for r in refs)
            first = refs[0] if refs else None
            self._add(
                AuditFinding(
                    id="",
                    source=FindingSource.CONSISTENCY,
                    severity=_parse_severity(item.get("severity"), Severity.LOW),
                    title=title,
                    detail=detail,
                    screen_id=first.screen.id if first else None,
                    evidence=[r.screenshot for r in refs[:4]],
                    repro_steps=self._repro(first.screen.id) if first else [],
                    condition=first.screen.condition if first else DeviceCondition.DEFAULT,
                    confidence=confidence,
                    dedupe_key=f"consistency|{title.lower()}",
                )
            )

    def _all_screens(self) -> dict[str, Screen]:
        screens = {s.id: s for s in getattr(getattr(self.app_map, "map", None), "screens", None) or []}
        for sid, record in self._screens.items():
            screens.setdefault(sid, record.screen)
        return screens

    def _root_screen(self) -> str | None:
        return getattr(getattr(self.app_map, "map", None), "root_screen", None) or None

    async def _verify(self) -> None:
        assert self.vision is not None
        result = await verify_findings(
            self.findings, vision=self.vision, semaphore=self._sem, load_evidence=self._verification_evidence
        )
        self.findings = result.kept
        self.rejected = result.rejected
        for n in result.notes:
            self._note(n)

    async def _verification_evidence(self, f: AuditFinding) -> Evidence | None:
        if f.source == FindingSource.ANIMATION:
            return self._animation_evidence.get(f.transition_index) if f.transition_index is not None else None
        record = self._screens.get(f.screen_id or "")
        if record is None:
            return None

        def load() -> Evidence:
            raw = self.evidence.read(record.screenshot)
            images = [to_jpeg(raw, max_dim=VERIFY_MAX_DIM, quality=85)]
            context = ""
            if f.bbox is not None:
                box = _to_image_space(f.bbox, record.screen, raw)
                try:
                    images.append(
                        to_jpeg(_annotate(raw, [(box, "reported")]), max_dim=VERIFY_MAX_DIM, quality=85)
                    )
                except Exception as e:  # noqa: BLE001 -- the plain screenshot still lets it verify
                    logger.debug("couldn't outline %r for verification: %s", f.title, e)
                context = (
                    f"The reported area is [{f.bbox.left},{f.bbox.top}]-[{f.bbox.right},{f.bbox.bottom}] "
                    f"in a {record.screen.width}x{record.screen.height} screen."
                )
            return Evidence(images=images, context=context)

        return await asyncio.to_thread(load)

    def _assign_ids(self) -> None:
        self.findings.sort(key=lambda f: (*rank_key(f)[:2], _SOURCE_RANK[f.source], *rank_key(f)[2:]))
        for i, f in enumerate(self.findings, start=1):
            f.id = f"F{i:03d}"

    def _annotate_all(self) -> None:
        cache: dict[str, bytes] = {}
        for f in self.findings:
            if f.bbox is None or not f.screen_id or f.screen_id not in self._screens:
                continue
            screenshot = self._screens[f.screen_id].screenshot
            try:
                if screenshot not in cache:
                    cache = {screenshot: self.evidence.read(screenshot)}  # one screen at a time
                label = f"{f.id} {f.rule_id or f.title}"[:60]
                screen = self._screens[f.screen_id].screen
                boxes = [(_to_image_space(f.bbox, screen, cache[screenshot]), label)]
                # Other occurrences on the same screen (one text style failing
                # on several rows) are outlined too, labelled with the id only.
                for loc in f.locations[1:]:
                    if loc.screen_id == f.screen_id and loc.bbox is not None and loc.bbox != f.bbox:
                        boxes.append((_to_image_space(loc.bbox, screen, cache[screenshot]), f.id))
                rel = self.evidence.save_annotated(f.id, _annotate(cache[screenshot], boxes))
            except Exception as e:  # noqa: BLE001
                self._note(f"couldn't annotate {f.id}: {e}")
                continue
            f.evidence = [rel, *[e for e in f.evidence if e != rel]]
