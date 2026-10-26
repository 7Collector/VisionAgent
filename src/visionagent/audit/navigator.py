from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from visionagent.core.models import UiTree
from visionagent.llm.vision import VisionModel, VisionModelError

# Optional LLM help for the two things a deterministic crawler can't do on
# its own: fill a form (sign-in, onboarding) and get unstuck. It only
# *plans* -- returns a short list of actions against the current tree's
# element ids -- and the explorer executes them itself, through the same
# capture/transition path as every other action. The navigator never touches
# the device.

logger = logging.getLogger(__name__)

NavKind = Literal["tap", "input", "back", "scroll"]
_KINDS: frozenset[str] = frozenset({"tap", "input", "back", "scroll"})
_DIRECTIONS: frozenset[str] = frozenset({"up", "down", "left", "right"})


@dataclass
class NavAction:
    kind: NavKind
    element_id: int | None = None
    text: str = ""
    direction: str = ""


class Navigator(Protocol):
    async def plan(
        self,
        *,
        screenshot: bytes,
        tree: UiTree,
        situation: str,
        credentials: dict[str, str],
        instructions: str,
    ) -> list[NavAction]: ...


SYSTEM_PROMPT = (
    "You help an automated app explorer get past screens it can't handle on its own "
    "(forms, sign-in, dead ends). You return a short plan of UI actions as JSON. "
    "Never plan destructive or outward-facing actions: no signing out, deleting, "
    "paying/purchasing, sending messages, calling, reporting, blocking or resetting."
)

_SCHEMA_HINT = (
    'Reply with JSON only: {"actions": [{"kind": "tap" | "input" | "back" | "scroll", '
    '"element_id": <int, required for tap/input>, "text": "<input only>", '
    '"direction": "up|down|left|right (scroll only)"}], "reason": "<one sentence>"}. '
    "An input action taps the field and types the text. Use element ids from the "
    "hierarchy only. Return an empty actions list if there is nothing sensible to do."
)


def build_prompt(
    *, tree: UiTree, situation: str, credentials: dict[str, str], instructions: str
) -> str:
    parts = [f"Situation: {situation}", "", "UI hierarchy ([id] class (flags) role \"label\"):", tree.render()]
    if credentials:
        parts += ["", "Test credentials you may use (only where they obviously belong):"]
        parts += [f"{k}: {v}" for k, v in credentials.items()]
    if instructions.strip():
        parts += ["", "Standing instructions from the team:", instructions.strip()]
    parts += [
        "",
        (
            "Rule: avoid destructive or irreversible actions (sign out, delete, pay, purchase, "
            "send, call, report, block, reset). If the only way forward is one of those, "
            "return []."
        ),
        "",
        _SCHEMA_HINT,
    ]
    return "\n".join(parts)


def parse_actions(reply: dict[str, Any], tree: UiTree, max_actions: int) -> list[NavAction]:
    """Validates the model's plan against the live tree: unknown kinds,
    missing/unknown element ids and empty inputs are dropped; the rest is
    capped to max_actions."""
    raw = reply.get("actions") if isinstance(reply, dict) else None
    if not isinstance(raw, list):
        return []
    valid_ids = {n.element_id for n in tree.nodes}
    out: list[NavAction] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind", "")).strip().lower()
        if kind not in _KINDS:
            continue
        element_id: int | None = None
        raw_id = item.get("element_id")
        if raw_id is not None and raw_id != "":
            try:
                element_id = int(raw_id)
            except (TypeError, ValueError):
                element_id = None
            if element_id is not None and element_id not in valid_ids:
                if kind in ("tap", "input"):
                    continue
                element_id = None
        text = item.get("text") or ""
        text = text if isinstance(text, str) else str(text)
        direction = str(item.get("direction") or "").strip().lower()
        if kind in ("tap", "input") and element_id is None:
            continue
        if kind == "input" and not text:
            continue
        if kind == "scroll":
            direction = direction if direction in _DIRECTIONS else "down"
        else:
            direction = ""
        if kind != "input":
            text = ""
        out.append(NavAction(kind=kind, element_id=element_id, text=text, direction=direction))  # type: ignore[arg-type]
        if len(out) >= max_actions:
            break
    return out


class LLMNavigator:
    def __init__(self, vision: VisionModel, max_actions: int = 6) -> None:
        self.vision = vision
        self.max_actions = max_actions

    async def plan(
        self,
        *,
        screenshot: bytes,
        tree: UiTree,
        situation: str,
        credentials: dict[str, str],
        instructions: str,
    ) -> list[NavAction]:
        prompt = build_prompt(
            tree=tree, situation=situation, credentials=credentials, instructions=instructions
        )
        try:
            reply = await self.vision.generate_json(prompt, [screenshot], system=SYSTEM_PROMPT)
        except VisionModelError as exc:
            logger.warning("navigator request failed: %s", exc)
            return []
        actions = parse_actions(reply, tree, self.max_actions)
        if isinstance(reply, dict) and reply.get("reason"):
            logger.info("navigator plan (%d actions): %s", len(actions), reply.get("reason"))
        return actions
