from __future__ import annotations

import asyncio
from typing import Any

import pytest

from visionagent.audit.models import AuditFinding, FindingSource
from visionagent.audit.verify import Evidence, build_prompt, parse_verdict, verify_findings
from visionagent.core.models import Severity
from visionagent.llm.vision import VisionModelError


class ScriptedVerifier:
    """Fake VisionModel: replies by matching a substring of the prompt."""

    model = "fake"

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, int]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        self.calls.append((prompt, len(images)))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            for needle, reply in self.replies.items():
                if needle in prompt:
                    if isinstance(reply, BaseException):
                        raise reply
                    return reply
            return {"verdict": "confirmed", "reason": "ok", "confidence": 0.9}
        finally:
            self.in_flight -= 1


def _f(title: str, source: FindingSource = FindingSource.MODEL) -> AuditFinding:
    return AuditFinding(id="", source=source, severity=Severity.MEDIUM, title=title, screen_id="s001",
                        transition_index=3 if source == FindingSource.ANIMATION else None)


async def _evidence(f: AuditFinding) -> Evidence | None:
    if "no evidence" in f.title:
        return None
    return Evidence(images=[b"img"] * (5 if f.source == FindingSource.ANIMATION else 2), context="frame 1 at +0ms")


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"verdict": "confirmed", "reason": "r", "confidence": 0.8}, (True, "r", 0.8)),
        ({"verdict": "REJECTED", "reason": "nav bar"}, (False, "nav bar", None)),
        ({"confirmed": False, "confidence": 2}, (False, "", 1.0)),
        ({"verdict": "maybe"}, (None, "", None)),
        ({"findings": []}, (None, "", None)),
        ("nope", (None, "", None)),
    ],
)
def test_parse_verdict(reply: Any, expected: tuple) -> None:
    assert parse_verdict(reply) == expected


def test_prompts_are_adversarial_and_carry_the_claim() -> None:
    screen = build_prompt(_f("Black bar overlays cards"), Evidence(images=[b"a", b"b"]))
    assert screen.startswith("Verify this reported problem")
    assert "Black bar overlays cards" in screen and "navigation / gesture bar" in screen
    assert "outlines the area" in screen
    anim = build_prompt(_f("Settings never appears", FindingSource.ANIMATION), Evidence(images=[b"a"], context="frame 1 at +0ms"))
    assert "popup menu" in anim and "frame 1 at +0ms" in anim
    assert "UI hierarchy" not in screen + anim  # not to be confused with a screen review


async def test_rejections_are_dropped_and_counted() -> None:
    findings = [
        _f("Popular cities list is missing"),
        _f("Gesture bar overlaps cards"),
        _f("Settings destination never appears", FindingSource.ANIMATION),
        _f("Text contrast 3.8:1", FindingSource.DETERMINISTIC),
    ]
    vision = ScriptedVerifier({
        "Gesture bar": {"verdict": "rejected", "reason": "system navigation bar", "confidence": 0.9},
        "Settings destination": {"verdict": "rejected", "reason": "a popup menu opened, by design", "confidence": 0.8},
    })
    result = await verify_findings(findings, vision=vision, semaphore=asyncio.Semaphore(2), load_evidence=_evidence)

    assert [f.title for f in result.kept] == ["Popular cities list is missing", "Text contrast 3.8:1"]
    assert result.kept[0].verified is True and result.kept[0].verification_note == "ok"
    assert result.kept[1].verified is None  # deterministic findings aren't verified
    assert {f.title for f in result.rejected} == {"Gesture bar overlaps cards", "Settings destination never appears"}
    assert all(f.verified is False for f in result.rejected)
    assert result.notes[0].startswith("Verification: 2 of 3 model/animation findings were rejected")
    assert "system navigation bar" in result.notes[0]
    assert len(vision.calls) == 3
    assert sorted(n for _, n in vision.calls) == [2, 2, 5]
    assert vision.max_in_flight <= 2


async def test_failures_and_unsure_rejections_keep_the_finding() -> None:
    findings = [_f("call fails"), _f("unsure"), _f("garbage"), _f("no evidence here")]
    vision = ScriptedVerifier({
        "call fails": VisionModelError("503"),
        "unsure": {"verdict": "rejected", "reason": "hmm", "confidence": 0.3},
        "garbage": {"findings": []},
    })
    result = await verify_findings(findings, vision=vision, semaphore=asyncio.Semaphore(1), load_evidence=_evidence)
    assert [f.title for f in result.kept] == ["call fails", "unsure", "garbage", "no evidence here"]
    assert all(f.verified is None for f in result.kept)
    assert result.rejected == []
    joined = " ".join(result.notes)
    assert "503" in joined and "inconclusive" in joined and "no evidence" in joined
    assert len(vision.calls) == 3  # no call without evidence


async def test_nothing_to_verify_adds_no_notes() -> None:
    findings = [_f("contrast", FindingSource.DETERMINISTIC)]
    vision = ScriptedVerifier({})
    result = await verify_findings(findings, vision=vision, semaphore=asyncio.Semaphore(1), load_evidence=_evidence)
    assert result.kept == findings and result.notes == [] and vision.calls == []
