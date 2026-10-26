from __future__ import annotations

from typing import Any

from visionagent.audit.navigator import LLMNavigator, NavAction
from visionagent.core.models import Rect, UiNode, UiTree
from visionagent.llm.vision import VisionModelError

TREE = UiTree(nodes=[
    UiNode(element_id=1, class_name="android.widget.EditText", text="Email", editable=True,
           role="text-field", bounds=Rect(left=0, top=0, right=100, bottom=50)),
    UiNode(element_id=2, class_name="android.widget.EditText", text="Password", editable=True,
           role="text-field", bounds=Rect(left=0, top=60, right=100, bottom=110)),
    UiNode(element_id=3, class_name="android.widget.Button", text="Log in", clickable=True,
           role="button", bounds=Rect(left=0, top=120, right=100, bottom=170)),
])


class FakeVision:
    model = "fake"

    def __init__(self, reply: dict[str, Any] | Exception) -> None:
        self.reply = reply
        self.calls: list[tuple[str, list[bytes], str]] = []

    async def generate_json(self, prompt: str, images: list[bytes], *, system: str = "") -> dict[str, Any]:
        self.calls.append((prompt, images, system))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


async def _plan(nav: LLMNavigator) -> list[NavAction]:
    return await nav.plan(screenshot=b"img", tree=TREE, situation="Sign in form here.",
                          credentials={"EMAIL": "a@b.c", "PASSWORD": "pw"}, instructions="Be gentle.")


async def test_prompt_contains_tree_situation_credentials_and_rules() -> None:
    vision = FakeVision({"actions": [], "reason": "nothing"})
    assert await _plan(LLMNavigator(vision)) == []
    prompt, images, system = vision.calls[0]
    assert images == [b"img"]
    assert "Sign in form here." in prompt
    assert '[3] Button (C) role=button "Log in"' in prompt
    assert "EMAIL: a@b.c" in prompt and "PASSWORD: pw" in prompt
    assert "Be gentle." in prompt
    assert "destructive" in prompt and "destructive" in system
    assert '"actions"' in prompt


async def test_invalid_actions_dropped_and_valid_kept() -> None:
    vision = FakeVision({"actions": [
        {"kind": "input", "element_id": 1, "text": "a@b.c"},
        {"kind": "input", "element_id": "2", "text": "pw"},  # string id coerced
        {"kind": "tap", "element_id": 99},  # unknown element
        {"kind": "swipe", "element_id": 3},  # unknown kind
        {"kind": "input", "element_id": 1, "text": ""},  # empty input
        {"kind": "tap"},  # missing id
        "garbage",
        {"kind": "scroll", "direction": "sideways"},
        {"kind": "back", "element_id": 42},
        {"kind": "tap", "element_id": 3, "text": "ignored"},
    ]})
    actions = await _plan(LLMNavigator(vision))
    assert actions == [
        NavAction(kind="input", element_id=1, text="a@b.c"),
        NavAction(kind="input", element_id=2, text="pw"),
        NavAction(kind="scroll", direction="down"),
        NavAction(kind="back"),
        NavAction(kind="tap", element_id=3),
    ]


async def test_capped_to_max_actions() -> None:
    vision = FakeVision({"actions": [{"kind": "tap", "element_id": 3}] * 10})
    assert len(await _plan(LLMNavigator(vision, max_actions=4))) == 4


async def test_model_error_or_bad_shape_returns_empty() -> None:
    assert await _plan(LLMNavigator(FakeVision(VisionModelError("down")))) == []
    assert await _plan(LLMNavigator(FakeVision({"actions": "tap 3"}))) == []
    assert await _plan(LLMNavigator(FakeVision({}))) == []


def _field(eid: int, text: str = "", rid: str = "", **kw: object) -> UiNode:
    return UiNode(element_id=eid, class_name="android.widget.EditText", text=text, editable=True,
                  role="text-field", resource_id=f"app:id/{rid}" if rid else "",
                  bounds=Rect(left=0, top=eid * 100, right=100, bottom=eid * 100 + 50), **kw)  # type: ignore[arg-type]


def _text(eid: int, text: str) -> UiNode:
    return UiNode(element_id=eid, class_name="android.widget.TextView", text=text, role="text",
                  bounds=Rect(left=0, top=eid * 100, right=100, bottom=eid * 100 + 50))


def test_detect_form_kinds() -> None:
    from visionagent.audit.navigator import detect_form

    assert detect_form(TREE) == "login"  # email + password
    # No password field, but the screen says "Sign in" and asks for a phone number (OTP flows).
    assert detect_form(UiTree(nodes=[_text(1, "Sign in to continue"), _field(2, "Mobile number")])) == "login"
    assert detect_form(UiTree(nodes=[_text(1, "Verify"), _field(2, "", rid="otp_input")])) == "login"
    # A search box isn't a sign-in form; a disabled field doesn't count at all.
    assert detect_form(UiTree(nodes=[_text(1, "Manage cities"), _field(2, "Enter location")])) == "form"
    assert detect_form(UiTree(nodes=[_field(1, "Email", enabled=False)])) is None
    assert detect_form(UiTree(nodes=[_text(1, "Passport number"), _field(2, "Passport number")])) == "form"
    assert detect_form(UiTree(nodes=[_text(1, "Hello")])) is None


async def test_scroll_direction_semantics_in_prompt() -> None:
    vision = FakeVision({"actions": []})
    await _plan(LLMNavigator(vision))
    assert '"down" reveals what is further down' in vision.calls[0][0]
