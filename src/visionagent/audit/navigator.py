from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from visionagent.core.models import UiNode, UiTree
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


# -- form detection --------------------------------------------------------------

FormKind = Literal["login", "form"]

_SECRET_FIELD = re.compile(
    r"password|passcode|passwd|\bpin\b|\botp\b|one[- ]?time|verification code|security code", re.IGNORECASE
)
_LOGIN_WORDS = re.compile(r"sign[ _-]?in|log[ _-]?in|signin|login|\botp\b|verification code|verify", re.IGNORECASE)
_IDENTITY_FIELD = re.compile(r"e-?mail|user|login|account|phone|mobile|member", re.IGNORECASE)


_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _field_texts(n: UiNode) -> str:
    """Text, content-desc and resource id, with ids split into words
    ("otp_input"/"etPassword" -> "otp input"/"et Password")."""
    rid = _CAMEL.sub(" ", n.resource_id.rsplit("/", 1)[-1]).replace("_", " ").replace("-", " ")
    return " ".join(t for t in (n.text, n.content_desc, rid) if t)


def detect_form(tree: UiTree) -> FormKind | None:
    """"login" for a sign-in form (a password/PIN/OTP field, or an
    email/username/phone field on a screen that says sign in / log in),
    "form" for any other screen with an enabled text field, else None."""
    fields = [n for n in tree.nodes if n.editable and n.enabled]
    if not fields:
        return None
    if any(_SECRET_FIELD.search(_field_texts(n)) for n in fields):
        return "login"
    says_login = any(
        _LOGIN_WORDS.search(_field_texts(n)) for n in tree.nodes if not n.editable
    )
    if says_login and any(_IDENTITY_FIELD.search(_field_texts(n)) for n in fields):
        return "login"
    return "form"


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
    'A scroll direction names where the content you want to see is: "down" reveals what is '
    "further down. An input action taps the field and types the text. Use element ids from the "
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
