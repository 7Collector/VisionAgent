"""Adversarial second look at model-judged findings.

A single vision-model review over-reports: it calls the system gesture bar
an app bug, a scroll at the end of a list "no movement", a popup menu "the
settings page never appeared". Before MODEL and ANIMATION findings reach
the report, each one gets a separate one-shot call that shows the same
evidence (the screenshot with the claimed area outlined, or the frame burst
with timings) and asks the model to try to REFUTE the claim. Rejected
findings are dropped (and counted in the report notes); confirmed ones are
marked `verified=True`; anything the verifier couldn't decide -- a failed
call, an unusable reply, missing evidence -- keeps the finding with
`verified=None`, so verification only ever removes findings it was asked
about and positively rejected.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from visionagent.audit.models import AuditFinding, FindingSource
from visionagent.llm.vision import VisionModel

logger = logging.getLogger(__name__)

VERIFY_SOURCES = frozenset({FindingSource.MODEL, FindingSource.ANIMATION})
MIN_REJECT_CONFIDENCE = 0.5

_CONFIRM = {"confirm", "confirmed", "valid", "real", "true", "yes", "accept", "accepted"}
_REJECT = {"reject", "rejected", "false_positive", "false positive", "invalid", "false", "no", "refuted"}

_SYSTEM = (
    "You are a meticulous, skeptical QA reviewer double-checking another reviewer's "
    "report about a native mobile app. Your job is to catch false positives: you confirm a "
    "reported problem only when you can clearly see it yourself in the evidence. "
    "Always answer with a single JSON object."
)

_FORMAT = """\
Answer with JSON exactly in this shape:
{"verdict": "confirmed" | "rejected",
 "reason": "one short sentence: what you see that confirms or refutes it",
 "confidence": 0.0-1.0}"""

_SCREEN_PITFALLS = """\
Reject the report if any of these apply:
- you cannot actually see the described problem in the screenshot
- it is system UI rather than the app: status bar, navigation / gesture bar, on-screen keyboard, \
system dialogs, or a screenshot/capture artifact
- the content is plausibly still loading, or intentionally sparse (e.g. a list with one item, an \
empty state that explains itself)
- it is a common, deliberate design choice rather than a defect
- the description does not match what is shown (wrong element, wrong count, misread text)
- it is too minor or subjective for a typical user to notice"""

_ANIMATION_PITFALLS = """\
These frames are sampled only a few times per second, so motion between frames is invisible and a \
frame caught mid-transition is normal. Reject the report if any of these apply:
- you cannot actually see the described problem across these frames
- the "problem" is an ordinary transition caught mid-way (a cross-fade, a sliding panel, a dialog \
scaling in) that resolves in later frames
- the action plausibly does what is shown by design (a menu button opening a popup menu instead of \
a new screen; a scroll at the end of the content not moving; a pull-to-refresh glow)
- the destination simply appears after the last captured frame
- it is system UI or a capture artifact rather than the app"""


@dataclass
class Evidence:
    images: list[bytes]
    context: str = ""  # extra lines for the prompt (frame list, settle time, element)


@dataclass
class VerificationResult:
    kept: list[AuditFinding] = field(default_factory=list)
    rejected: list[AuditFinding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_verdict(reply: Any) -> tuple[bool | None, str, float | None]:
    """(confirmed?, reason, confidence). None when the reply is unusable."""
    if not isinstance(reply, dict):
        return None, "", None
    reason = str(reply.get("reason") or "").strip()[:300]
    try:
        confidence: float | None = max(0.0, min(1.0, float(reply.get("confidence"))))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        confidence = None
    raw = reply.get("verdict", reply.get("confirmed"))
    if isinstance(raw, bool):
        return raw, reason, confidence
    word = str(raw or "").strip().lower()
    if word in _CONFIRM:
        return True, reason, confidence
    if word in _REJECT:
        return False, reason, confidence
    return None, reason, confidence


def build_prompt(f: AuditFinding, evidence: Evidence) -> str:
    claim = "\n".join(
        [
            f"Title: {f.title}",
            f"Detail: {f.detail or '(none)'}",
            f"Severity claimed: {f.severity.value}",
        ]
    )
    if f.source == FindingSource.ANIMATION:
        intro = (
            "Verify this reported animation problem. The attached images are frames recorded, in order, "
            f"after a user action on screen {f.screen_id or '?'} (condition: {f.condition.value})."
        )
        pitfalls = _ANIMATION_PITFALLS
    else:
        n = len(evidence.images)
        intro = (
            f"Verify this reported problem. The attached image{'s are' if n > 1 else ' is'} a screenshot "
            f"of screen {f.screen_id or '?'} of the app (condition: {f.condition.value})"
            + ("; the second copy outlines the area the report points at." if n > 1 else ".")
        )
        pitfalls = _SCREEN_PITFALLS
    parts = [intro, "The other reviewer reported:\n" + claim]
    if evidence.context:
        parts.append(evidence.context)
    parts += [pitfalls, "Try hard to refute the report before you confirm it.", _FORMAT]
    return "\n\n".join(parts)


async def verify_findings(
    findings: list[AuditFinding],
    *,
    vision: VisionModel,
    semaphore: asyncio.Semaphore,
    load_evidence: Callable[[AuditFinding], Awaitable[Evidence | None]],
) -> VerificationResult:
    """Verifies every MODEL/ANIMATION finding concurrently (bounded by
    `semaphore`); other findings pass through untouched, order preserved."""
    verdicts: dict[int, tuple[bool | None, str]] = {}
    notes: list[str] = []

    async def one(i: int, f: AuditFinding) -> None:
        try:
            evidence = await load_evidence(f)
        except Exception as e:  # noqa: BLE001
            evidence = None
            logger.debug("verification evidence for %r failed: %s", f.title, e)
        if evidence is None or not evidence.images:
            notes.append(f"couldn't verify \"{f.title[:80]}\": no evidence images available")
            return
        try:
            async with semaphore:
                reply = await vision.generate_json(build_prompt(f, evidence), evidence.images, system=_SYSTEM)
        except Exception as e:  # noqa: BLE001 -- verification is best-effort, never fatal
            notes.append(f"verification of \"{f.title[:80]}\" failed: {e}")
            return
        confirmed, reason, confidence = parse_verdict(reply)
        if confirmed is False and confidence is not None and confidence < MIN_REJECT_CONFIDENCE:
            confirmed = None  # an unsure rejection isn't enough to drop a finding
        if confirmed is None:
            notes.append(f"verification of \"{f.title[:80]}\" was inconclusive")
        verdicts[i] = (confirmed, reason)

    targets = [(i, f) for i, f in enumerate(findings) if f.source in VERIFY_SOURCES]
    await asyncio.gather(*(one(i, f) for i, f in targets))

    result = VerificationResult(notes=sorted(notes))
    for i, f in enumerate(findings):
        if i in verdicts:
            confirmed, reason = verdicts[i]
            f.verified = confirmed
            f.verification_note = reason
            if confirmed is False:
                result.rejected.append(f)
                continue
        result.kept.append(f)
    if targets:
        rejected = result.rejected
        summary = (
            f"Verification: {len(rejected)} of {len(targets)} model/animation findings were rejected "
            f"on a second look as likely false positives"
        )
        if rejected:
            summary += ": " + "; ".join(f"\"{f.title[:70]}\" ({f.verification_note or 'no reason given'})" for f in rejected)
        result.notes.insert(0, summary + ".")
    return result
