from __future__ import annotations

from visionagent.audit.appmap import (
    AppMapBuilder,
    element_key,
    screen_fingerprint,
    screen_title,
)
from visionagent.audit.models import ActionKind, ElementRef, StepAction
from visionagent.core.diagnostics import DeviceCondition
from visionagent.core.models import Rect, UiNode, UiTree

W, H = 1080, 2400


def node(eid: int, cls: str, bounds: tuple[int, int, int, int], *, parent: int | None = None,
         depth: int = 0, **kw: object) -> UiNode:
    return UiNode(
        element_id=eid,
        class_name=cls,
        bounds=Rect(left=bounds[0], top=bounds[1], right=bounds[2], bottom=bounds[3]),
        parent_id=parent,
        depth=depth,
        **kw,  # type: ignore[arg-type]
    )


def list_screen(title: str, items: list[str], *, with_ids: bool = True) -> UiTree:
    rid = (lambda r: f"app:id/{r}") if with_ids else (lambda r: "")
    nodes = [
        node(1, "android.widget.TextView", (40, 140, 700, 220), text=title, role="text"),
        node(2, "androidx.recyclerview.widget.RecyclerView", (0, 300, W, H), scrollable=True,
             role="list", resource_id=rid("list")),
    ]
    eid = 3
    for i, label in enumerate(items):
        top = 320 + i * 200
        row = eid
        nodes.append(node(row, "android.widget.LinearLayout", (0, top, W, top + 180), parent=2, depth=1,
                          clickable=True, role="button", resource_id=rid("row")))
        nodes.append(node(row + 1, "android.widget.TextView", (40, top + 10, 900, top + 90), parent=row,
                          depth=2, text=label, role="text", resource_id=rid("title")))
        nodes.append(node(row + 2, "android.widget.TextView", (40, top + 100, 900, top + 170), parent=row,
                          depth=2, text=f"{i + 1} comments", role="text", resource_id=rid("meta")))
        eid += 3
    return UiTree(nodes=nodes)


class TestElementKey:
    def test_label_normalized_and_digits_collapsed(self) -> None:
        a = node(1, "android.widget.Button", (0, 0, 10, 10), text="  3 New   Messages ", role="button")
        b = node(9, "android.widget.Button", (500, 500, 600, 600), text="12 new messages", role="button")
        assert element_key(a, W, H) == element_key(b, W, H) == "button||# new messages"

    def test_resource_id_without_package_and_label_trimmed(self) -> None:
        n = node(1, "android.widget.TextView", (0, 0, 10, 10), resource_id="com.x:id/title",
                 content_desc="x" * 100, role="text")
        key = element_key(n, W, H)
        assert key == "text|title|" + "x" * 40

    def test_unlabelled_uses_quantized_center(self) -> None:
        a = node(1, "android.widget.ImageView", (0, 0, 90, 90), role="image")
        b = node(2, "android.widget.ImageView", (10, 10, 80, 80), role="image")  # same 1/12 cell
        c = node(3, "android.widget.ImageView", (980, 2300, 1080, 2400), role="image")
        assert element_key(a, W, H) == element_key(b, W, H) == "image|@0,0"
        assert element_key(c, W, H) == "image|@11,11"


class TestFingerprint:
    def test_same_template_different_data_and_count(self) -> None:
        a = list_screen("Inbox", ["Alice", "Bob", "Carol"])
        b = list_screen("Inbox", ["Dave", "Eve"])
        assert screen_fingerprint(a, W, H) == screen_fingerprint(b, W, H)

    def test_chrome_title_separates_screens_without_resource_ids(self) -> None:
        a = list_screen("Inbox", ["Alice"], with_ids=False)
        b = list_screen("Archive", ["Alice"], with_ids=False)
        assert screen_fingerprint(a, W, H) != screen_fingerprint(b, W, H)

    def test_digits_in_title_ignored(self) -> None:
        a = list_screen("Inbox (3)", ["Alice"])
        b = list_screen("Inbox (12)", ["Alice"])
        assert screen_fingerprint(a, W, H) == screen_fingerprint(b, W, H)

    def test_structure_change_changes_fingerprint(self) -> None:
        a = list_screen("Inbox", ["Alice"])
        b = UiTree(nodes=[*a.nodes, node(99, "android.widget.Button", (0, 2200, W, 2300), text="Compose",
                                          role="button", clickable=True)])
        assert screen_fingerprint(a, W, H) != screen_fingerprint(b, W, H)

    def test_selected_tab_label_counts(self) -> None:
        def tabs(selected: int) -> UiTree:
            return UiTree(nodes=[
                node(i + 1, "android.view.View", (i * 360, 2200, (i + 1) * 360, 2400), role="tab",
                     text=label, selected=(i == selected), clickable=True)
                for i, label in enumerate(["Home", "Search", "Me"])
            ])

        assert screen_fingerprint(tabs(0), W, H) != screen_fingerprint(tabs(1), W, H)

    def test_works_without_parent_ids(self) -> None:
        # Hand-built trees with depth only: nesting is inferred from document order.
        a = list_screen("Inbox", ["Alice", "Bob"])
        flat = UiTree(nodes=[n.model_copy(update={"parent_id": None}) for n in a.nodes])
        b = list_screen("Inbox", ["Carol"])
        flat_b = UiTree(nodes=[n.model_copy(update={"parent_id": None}) for n in b.nodes])
        assert screen_fingerprint(flat, W, H) == screen_fingerprint(flat_b, W, H)


def test_screen_title_prefers_toolbar_over_list_content() -> None:
    assert screen_title(list_screen("Inbox", ["A much taller row title"]), H) == "Inbox"
    assert screen_title(UiTree(nodes=[]), H) == ""


def _tap(label: str, role: str = "button") -> StepAction:
    return StepAction(kind=ActionKind.TAP, element=ElementRef(key=f"{role}||{label.lower()}", label=label,
                                                             role=role))


def _builder_with_screens(n: int, condition: DeviceCondition = DeviceCondition.DEFAULT) -> AppMapBuilder:
    b = AppMapBuilder("com.example")
    for i in range(n):
        b.add_screen(fingerprint=f"fp{i}", title=f"S{i}", activity="", screenshot="", width=W, height=H,
                     condition=condition, tree=UiTree(nodes=[]))
    return b


def _link(b: AppMapBuilder, src: str, dst: str, action: StepAction,
          condition: DeviceCondition = DeviceCondition.DEFAULT) -> None:
    b.add_transition(from_screen=src, to_screen=dst, action=action, frames=[], frame_times_ms=[],
                     settle_ms=0, frame_stats=None, condition=condition)


class TestAppMapBuilder:
    def test_ids_roots_find_and_visits(self) -> None:
        b = _builder_with_screens(2)
        dark = b.add_screen(fingerprint="fp0", title="S0", activity="", screenshot="", width=W, height=H,
                            condition=DeviceCondition.DARK_MODE, tree=UiTree(nodes=[]))
        assert [s.id for s in b.map.screens] == ["s001", "s002", "s003"]
        assert b.map.root_screen == "s001"
        assert b.roots == {DeviceCondition.DEFAULT: "s001", DeviceCondition.DARK_MODE: dark.id}
        assert b.find_screen("fp0", DeviceCondition.DARK_MODE) is dark
        assert b.find_screen("fp0", DeviceCondition.DEFAULT).id == "s001"  # type: ignore[union-attr]
        assert b.find_screen("nope", DeviceCondition.DEFAULT) is None
        b.note_visit("s002")
        assert b.map.screens[1].visits == 2

    def test_path_to_shortest_and_skips_back_and_external(self) -> None:
        b = _builder_with_screens(4)
        _link(b, "s001", "s002", _tap("Inbox"))
        _link(b, "s002", "s003", _tap("Message"))
        _link(b, "s001", "external", _tap("Help"))
        _link(b, "s003", "s001", StepAction(kind=ActionKind.BACK))
        _link(b, "s001", "s003", StepAction(kind=ActionKind.SCROLL, direction="down"))
        _link(b, "s003", "s004", StepAction(kind=ActionKind.INPUT, text="***",
                                             element=ElementRef(key="k", label="Phone")))
        assert [t.index for t in b.map.transitions] == list(range(6))
        assert b.path_to("s001") == []
        assert [s.kind for s in b.path_to("s003")] == [ActionKind.SCROLL]
        assert b.repro_steps("s004", extra=_tap("Save")) == [
            "Launch com.example",
            "Scroll down",
            'Type into "Phone"',
            'Tap "Save" (button)',
        ]

    def test_back_edges_not_used_and_unreachable_is_empty(self) -> None:
        b = _builder_with_screens(3)
        _link(b, "s002", "s001", StepAction(kind=ActionKind.BACK))
        _link(b, "s003", "s002", _tap("Go"))
        assert b.path_to("s002") == []
        assert b.repro_steps("s002") == ["Launch com.example"]

    def test_paths_are_per_condition(self) -> None:
        b = _builder_with_screens(2)
        dark_root = b.add_screen(fingerprint="fp0", title="", activity="", screenshot="", width=W, height=H,
                                 condition=DeviceCondition.DARK_MODE, tree=UiTree(nodes=[]))
        dark_child = b.add_screen(fingerprint="fp1", title="", activity="", screenshot="", width=W, height=H,
                                  condition=DeviceCondition.DARK_MODE, tree=UiTree(nodes=[]))
        _link(b, "s001", "s002", _tap("A"))
        _link(b, dark_root.id, dark_child.id, _tap("B"), DeviceCondition.DARK_MODE)
        assert b.repro_steps("s002") == ["Launch com.example", 'Tap "A" (button)']
        assert b.repro_steps(dark_child.id) == ["Launch com.example", 'Tap "B" (button)']

    def test_unlabelled_tap_described_by_position(self) -> None:
        b = _builder_with_screens(2)
        step = StepAction(kind=ActionKind.TAP, element=ElementRef(
            key="image|@1,1", role="image", bounds=Rect(left=0, top=0, right=100, bottom=200)))
        _link(b, "s001", "s002", step)
        assert b.repro_steps("s002") == ["Launch com.example", "Tap image at (50, 100)"]
